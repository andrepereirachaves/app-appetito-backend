"""Assinatura SaaS pelo Mercado Pago (decisão de André, 22/12/2026).

Troca do Stripe pelo Mercado Pago atrás da mesma interface que o painel já
consome (``/subscriptions/plans|checkout|change-plan|cancel|status``):

- Cartão/saldo: assinatura recorrente do Mercado Pago criada com
  ``POST /preapproval`` em ``status: pending`` (sem plano associado) e
  checkout hospedado no ``init_point`` retornado. O vínculo com o
  restaurante vai no ``external_reference`` e o valor sai sempre do
  catálogo do servidor — o cliente só escolhe o ``plan_code``.
  Com plano associado (``preapproval_plan_id``) a API exige
  ``card_token_id`` (tokenização no painel); sem isso não há checkout
  hospedado vinculado ao restaurante, por isso os planos criados na
  conta entram aqui só como conferência de valor/frequência quando o
  ``mercado_pago_plan_id`` está no catálogo, e não como vínculo.
- Pix: o checkout hospedado de Assinaturas no Brasil oferece cartão de
  crédito e saldo em conta; Pix Automático não é oferecido em
  Assinaturas (documentação oficial de meios de pagamento por país).
  Então o Pix da assinatura continua mensal avulso, agora como cobrança
  Pix do Mercado Pago (``POST /v1/payments``), renovando o período só
  com pagamento confirmado por webhook. Nada aqui promete débito
  automático no Pix.
- Webhook: tópicos ``subscription_preapproval``,
  ``subscription_authorized_payment`` e ``payment`` (Pix avulso) no
  mesmo ``POST /webhook/mercadopago`` já verificado por x-signature e
  deduplicado em ``external_events``. O payload nunca é fonte da
  verdade: o recurso é relido na API (``GET /preapproval/{id}``,
  ``GET /authorized_payments/{id}``, ``GET /v1/payments/{id}``) e
  valor/moeda são conferidos contra o plano antes de ativar.

Nenhuma cobrança é criada sem ``MERCADO_PAGO_ACCESS_TOKEN`` e catálogo
de planos configurados no ambiente; sem isso os endpoints falham
fechados (503). Testes são todos mockados.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any
from urllib.parse import quote

import httpx

from external_events import mark_error, mark_ignored, mark_processed
from stripe_subscriptions import SubscriptionError

logger = logging.getLogger(__name__)

PROVIDER_NAME = "mercado_pago"
SUBSCRIPTIONS_TABLE = "restaurant_subscriptions"
INVOICES_TABLE = "subscription_invoices"
CHANGES_TABLE = "subscription_changes"

_API_BASE = "https://api.mercadopago.com"
_EXTERNAL_PREFIX = "appetito-sub"
_PIX_EXTERNAL_PREFIX = "appetito-sub-pix"


def _env_int(*names: str, default: int) -> int:
    for name in names:
        raw = os.environ.get(name, "").strip()
        if raw:
            try:
                return max(0, int(raw))
            except ValueError:
                return default
    return default


def trial_days() -> int:
    return _env_int(
        "SUBSCRIPTION_TRIAL_DAYS", "STRIPE_SUBSCRIPTION_TRIAL_DAYS", default=14
    )


def grace_days() -> int:
    return _env_int(
        "SUBSCRIPTION_GRACE_DAYS", "STRIPE_SUBSCRIPTION_GRACE_DAYS", default=7
    )


def pix_period_days() -> int:
    value = _env_int(
        "SUBSCRIPTION_PIX_PERIOD_DAYS", "STRIPE_PIX_PERIOD_DAYS", default=30
    )
    return value if value > 0 else 30


def subscription_provider_name() -> str:
    """Provedor da assinatura SaaS; padrão Mercado Pago (decisão vigente).

    ``SUBSCRIPTION_PROVIDER=stripe`` é a rota de reversão enquanto o
    código Stripe existir; qualquer outro valor falha fechado.
    """
    raw = os.environ.get("SUBSCRIPTION_PROVIDER", "").strip().lower()
    if raw in {"", "mercado_pago", "mercadopago", "mercado-pago"}:
        return PROVIDER_NAME
    if raw == "stripe":
        return "stripe"
    raise SubscriptionError("subscription_provider_unavailable")


def _parse_catalog(raw: str) -> dict[str, dict]:
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    if not isinstance(value, dict):
        return {}
    plans: dict[str, dict] = {}
    for code, plan in value.items():
        if not isinstance(code, str) or not code.strip() or not isinstance(plan, dict):
            continue
        name = str(plan.get("name") or "").strip()
        currency = str(plan.get("currency") or "brl").strip().lower()
        try:
            amount_cents = int(plan.get("amount_cents"))
        except (TypeError, ValueError):
            continue
        if name and amount_cents > 0 and currency == "brl":
            plan_id = str(
                plan.get("mercado_pago_plan_id")
                or plan.get("preapproval_plan_id")
                or ""
            ).strip()
            plans[code] = {
                "code": code,
                "name": name,
                "amount_cents": amount_cents,
                "currency": currency,
                "mercado_pago_plan_id": plan_id or None,
                "active": plan.get("active", True) is not False,
            }
    return plans


def plan_catalog() -> dict[str, dict]:
    """Catálogo do servidor; ids de provedor nunca vão para o painel.

    Sem ``MERCADO_PAGO_SUBSCRIPTION_PLANS_JSON``, reaproveita nomes e
    valores do catálogo Stripe anterior (o ``stripe_price_id`` é
    ignorado) para a troca não exigir recadastro dos preços.
    """
    plans = _parse_catalog(
        os.environ.get("MERCADO_PAGO_SUBSCRIPTION_PLANS_JSON", "").strip()
    )
    if plans:
        return plans
    return _parse_catalog(
        os.environ.get("STRIPE_SUBSCRIPTION_PLANS_JSON", "").strip()
    )


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _parse_dt(value: Any) -> datetime | None:
    if not value:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _amount_cents(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    if not amount.is_finite() or amount < 0:
        return None
    return int((amount * Decimal("100")).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _cents_amount(cents: int) -> float:
    return float(
        (Decimal(int(cents)) / Decimal("100")).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
    )


def external_reference(restaurant_id: str, plan_code: str, *, pix: bool = False) -> str:
    prefix = _PIX_EXTERNAL_PREFIX if pix else _EXTERNAL_PREFIX
    return f"{prefix}:{restaurant_id}:{plan_code}"[:255]


def parse_external_reference(value: Any) -> tuple[str, str, bool] | None:
    """``(restaurant_id, plan_code, is_pix)`` ou ``None`` se não é nosso."""
    text = str(value or "").strip()
    for prefix, is_pix in ((_PIX_EXTERNAL_PREFIX, True), (_EXTERNAL_PREFIX, False)):
        if text.startswith(prefix + ":"):
            parts = text[len(prefix) + 1:].split(":", 1)
            if len(parts) == 2 and parts[0] and parts[1]:
                return parts[0], parts[1], is_pix
            return None
    return None


def configured() -> bool:
    """Token + catálogo presentes (sem expor valor nenhum)."""
    return bool(os.environ.get("MERCADO_PAGO_ACCESS_TOKEN", "").strip()) and bool(
        plan_catalog()
    )


def _access_token() -> str:
    token = os.environ.get("MERCADO_PAGO_ACCESS_TOKEN", "").strip()
    if not token:
        raise SubscriptionError("mercadopago_not_configured")
    return token


class MercadoPagoSubscriptionProvider:
    """Adaptador HTTP fino; erros viram códigos curtos, sem payload."""

    def _request(
        self,
        method: str,
        path: str,
        *,
        payload: dict | None = None,
        idempotency_key: str | None = None,
        error_code: str,
    ) -> dict:
        headers = {
            "Authorization": f"Bearer {_access_token()}",
            "Content-Type": "application/json",
        }
        if idempotency_key:
            headers["X-Idempotency-Key"] = str(idempotency_key)[:128]
        try:
            with httpx.Client(timeout=15) as client:
                resp = client.request(
                    method, f"{_API_BASE}{path}", headers=headers, json=payload
                )
        except httpx.HTTPError:
            raise SubscriptionError(error_code) from None
        if resp.status_code not in (200, 201):
            raise SubscriptionError(error_code)
        try:
            data = resp.json()
        except Exception:
            raise SubscriptionError(error_code) from None
        if not isinstance(data, dict):
            raise SubscriptionError(error_code)
        return data

    def validate_plan(self, plan: dict) -> None:
        """Confere o plano da conta (se houver id) contra o catálogo."""
        plan_id = plan.get("mercado_pago_plan_id")
        if not plan_id:
            return
        data = self._request(
            "GET",
            f"/preapproval_plan/{quote(str(plan_id), safe='')}",
            error_code="plan_configuration_unavailable",
        )
        recurring = data.get("auto_recurring") or {}
        if (
            str(data.get("status") or "").lower() not in {"active", "authorized"}
            or _amount_cents(recurring.get("transaction_amount"))
            != int(plan["amount_cents"])
            or str(recurring.get("currency_id") or "").upper() != "BRL"
            or int(recurring.get("frequency") or 0) != 1
            or str(recurring.get("frequency_type") or "").lower() != "months"
        ):
            raise SubscriptionError("plan_configuration_mismatch")

    def create_preapproval(self, *, payload: dict, idempotency_key: str) -> dict:
        return self._request(
            "POST",
            "/preapproval",
            payload=payload,
            idempotency_key=idempotency_key,
            error_code="mercadopago_checkout_failed",
        )

    def get_preapproval(self, preapproval_id: str) -> dict:
        return self._request(
            "GET",
            f"/preapproval/{quote(str(preapproval_id), safe='')}",
            error_code="mercadopago_subscription_unavailable",
        )

    def update_preapproval(
        self, preapproval_id: str, *, payload: dict, idempotency_key: str
    ) -> dict:
        return self._request(
            "PUT",
            f"/preapproval/{quote(str(preapproval_id), safe='')}",
            payload=payload,
            idempotency_key=idempotency_key,
            error_code="mercadopago_subscription_update_failed",
        )

    def get_authorized_payment(self, invoice_id: str) -> dict:
        return self._request(
            "GET",
            f"/authorized_payments/{quote(str(invoice_id), safe='')}",
            error_code="mercadopago_invoice_unavailable",
        )

    def create_pix_payment(self, *, payload: dict, idempotency_key: str) -> dict:
        return self._request(
            "POST",
            "/v1/payments",
            payload=payload,
            idempotency_key=idempotency_key,
            error_code="mercadopago_checkout_failed",
        )

    def get_payment(self, payment_id: str) -> dict:
        return self._request(
            "GET",
            f"/v1/payments/{quote(str(payment_id), safe='')}",
            error_code="mercadopago_payment_unavailable",
        )


def _restaurant_subscription(db, restaurant_id: str) -> dict | None:
    response = (
        db.from_(SUBSCRIPTIONS_TABLE)
        .select("*")
        .eq("restaurant_id", restaurant_id)
        .limit(1)
        .execute()
    )
    rows = getattr(response, "data", None) or []
    return rows[0] if rows else None


def _find_by_provider_subscription(db, provider_subscription_id: str) -> dict | None:
    response = (
        db.from_(SUBSCRIPTIONS_TABLE)
        .select("*")
        .eq("provider_subscription_id", str(provider_subscription_id))
        .limit(1)
        .execute()
    )
    rows = getattr(response, "data", None) or []
    return rows[0] if rows else None


def _plan_or_raise(plan_code: str) -> dict:
    plan = plan_catalog().get(plan_code)
    if not plan or not plan["active"]:
        raise SubscriptionError("plan_unavailable")
    return plan


def _idem(*parts: str) -> str:
    return "appetito-mp-" + hashlib.sha256(":".join(parts).encode()).hexdigest()


def create_checkout(
    db,
    provider: MercadoPagoSubscriptionProvider,
    *,
    restaurant_id: str,
    email: str | None,
    plan_code: str,
    app_domain: str,
) -> dict:
    """Checkout hospedado recorrente (cartão/saldo) via preapproval pendente."""
    plan = _plan_or_raise(plan_code)
    current = _restaurant_subscription(db, restaurant_id)
    if current and current.get("status") in {"trialing", "active"}:
        raise SubscriptionError("subscription_already_exists")
    if not email:
        # payer_email é obrigatório no Mercado Pago e é validado contra
        # o pagador no checkout; sem e-mail do admin não há vínculo.
        raise SubscriptionError("payer_email_required")
    _access_token()
    provider.validate_plan(plan)
    recurring: dict[str, Any] = {
        "frequency": 1,
        "frequency_type": "months",
        "transaction_amount": _cents_amount(plan["amount_cents"]),
        "currency_id": "BRL",
    }
    days = trial_days()
    if days:
        recurring["free_trial"] = {"frequency": days, "frequency_type": "days"}
    payload = {
        "reason": f"Appetito {plan['name']}"[:60],
        "external_reference": external_reference(restaurant_id, plan_code),
        "payer_email": email,
        "auto_recurring": recurring,
        "back_url": f"{app_domain.rstrip('/')}/admin/assinatura?checkout=success",
        "status": "pending",
    }
    created = provider.create_preapproval(
        payload=payload,
        idempotency_key=_idem(
            "checkout", restaurant_id, plan_code, str(int(time.time() // 300))
        ),
    )
    checkout_url = str(created.get("init_point") or "").strip()
    if not checkout_url or not created.get("id"):
        raise SubscriptionError("mercadopago_checkout_failed")
    return {
        "checkout_url": checkout_url,
        "session_id": str(created["id"]),
        "provider": PROVIDER_NAME,
        "payment_method": "card",
        "recurring": True,
    }


def create_pix_checkout(
    db,
    provider: MercadoPagoSubscriptionProvider,
    *,
    restaurant_id: str,
    email: str | None,
    plan_code: str,
    app_domain: str,
) -> dict:
    """Pix mensal avulso da assinatura (sem débito automático)."""
    plan = _plan_or_raise(plan_code)
    _access_token()
    provider.validate_plan(plan)
    expiration = _env_int("SUBSCRIPTION_PIX_EXPIRATION_SECONDS", default=86400)
    expiration = min(max(expiration, 300), 7 * 86400)
    expires_at = _utc_now() + timedelta(seconds=expiration)
    payload: dict[str, Any] = {
        "transaction_amount": _cents_amount(plan["amount_cents"]),
        "description": f"Appetito {plan['name']} — 1 mês (Pix)"[:255],
        "payment_method_id": "pix",
        "external_reference": external_reference(restaurant_id, plan_code, pix=True),
        "date_of_expiration": expires_at.isoformat(),
        "metadata": {
            "purpose": "subscription_pix",
            "restaurant_id": restaurant_id,
            "plan_code": plan_code,
        },
    }
    if email:
        payload["payer"] = {"email": email}
    notification_url = (
        os.environ.get("MERCADO_PAGO_SUBSCRIPTION_WEBHOOK_URL", "").strip()
        or os.environ.get("PIX_WEBHOOK_URL", "").strip()
    )
    if notification_url:
        payload["notification_url"] = notification_url
    created = provider.create_pix_payment(
        payload=payload,
        idempotency_key=_idem(
            "pix", restaurant_id, plan_code, str(int(time.time() // 300))
        ),
    )
    point = created.get("point_of_interaction") or {}
    transaction = point.get("transaction_data") or {} if isinstance(point, dict) else {}
    ticket_url = str(transaction.get("ticket_url") or "").strip()
    if not created.get("id") or not (
        ticket_url or transaction.get("qr_code")
    ):
        raise SubscriptionError("mercadopago_checkout_failed")
    return {
        "checkout_url": ticket_url or None,
        "session_id": str(created["id"]),
        "provider": PROVIDER_NAME,
        "payment_method": "pix",
        "recurring": False,
        "period_days": pix_period_days(),
        "copy_paste_code": transaction.get("qr_code"),
        "qr_code_base64": transaction.get("qr_code_base64"),
        "expires_at": created.get("date_of_expiration") or expires_at.isoformat(),
    }


def _current_mp_subscription(db, restaurant_id: str) -> dict:
    current = _restaurant_subscription(db, restaurant_id)
    if not current or not current.get("provider_subscription_id"):
        raise SubscriptionError("subscription_not_found")
    if (current.get("provider") or PROVIDER_NAME) != PROVIDER_NAME:
        raise SubscriptionError("subscription_state_conflict")
    return current


def change_plan(
    db,
    provider: MercadoPagoSubscriptionProvider,
    *,
    restaurant_id: str,
    plan_code: str,
) -> dict:
    """Troca o valor recorrente; vale da próxima cobrança (sem rateio).

    O plano local só muda quando a fatura do novo valor é paga, para o
    restaurante não ganhar/perder recurso antes de pagar a diferença.
    """
    plan = _plan_or_raise(plan_code)
    provider.validate_plan(plan)
    current = _current_mp_subscription(db, restaurant_id)
    if current.get("status") not in {"trialing", "active", "past_due"}:
        raise SubscriptionError("subscription_state_conflict")
    if current.get("plan_code") == plan_code:
        return {"status": "unchanged", "plan_code": plan_code}
    subscription_id = str(current["provider_subscription_id"])
    provider.update_preapproval(
        subscription_id,
        payload={
            "auto_recurring": {
                "frequency": 1,
                "frequency_type": "months",
                "transaction_amount": _cents_amount(plan["amount_cents"]),
                "currency_id": "BRL",
            }
        },
        idempotency_key=_idem(
            "plan-change", restaurant_id, subscription_id, plan_code,
            str(int(time.time() // 60)),
        ),
    )
    now = _utc_now().isoformat()
    effective_at = current.get("current_period_end") or now
    db.from_(CHANGES_TABLE).insert({
        "restaurant_id": restaurant_id,
        "provider": PROVIDER_NAME,
        "provider_subscription_id": subscription_id,
        "change_type": "plan_change",
        "from_plan_code": current.get("plan_code"),
        "to_plan_code": plan_code,
        "status": "scheduled",
        "requested_at": now,
        "effective_at": effective_at,
    }).execute()
    return {"status": "scheduled", "plan_code": plan_code, "effective_at": effective_at}


def cancel_subscription(
    db,
    provider: MercadoPagoSubscriptionProvider,
    *,
    restaurant_id: str,
) -> dict:
    """Cancela no Mercado Pago já; o acesso vai até o fim do período pago."""
    current = _current_mp_subscription(db, restaurant_id)
    if current.get("cancel_at_period_end"):
        return {
            "status": "already_scheduled",
            "effective_at": current.get("cancellation_effective_at"),
        }
    if current.get("status") not in {"trialing", "active", "past_due"}:
        raise SubscriptionError("subscription_state_conflict")
    subscription_id = str(current["provider_subscription_id"])
    provider.update_preapproval(
        subscription_id,
        payload={"status": "cancelled"},
        idempotency_key=_idem("cancel", restaurant_id, subscription_id),
    )
    now_dt = _utc_now()
    now = now_dt.isoformat()
    period_end = _parse_dt(current.get("current_period_end"))
    effective_at = (
        period_end.isoformat() if period_end and period_end > now_dt else now
    )
    db.from_(CHANGES_TABLE).insert({
        "restaurant_id": restaurant_id,
        "provider": PROVIDER_NAME,
        "provider_subscription_id": subscription_id,
        "change_type": "cancellation",
        "from_plan_code": current.get("plan_code"),
        "to_plan_code": None,
        "status": "scheduled" if effective_at != now else "completed",
        "requested_at": now,
        "effective_at": effective_at,
    }).execute()
    update: dict[str, Any] = {
        "provider_status": "cancelled",
        "cancel_at_period_end": True,
        "cancellation_requested_at": now,
        "cancellation_effective_at": effective_at,
        "updated_at": now,
    }
    if effective_at == now:
        update["status"] = "canceled"
    db.from_(SUBSCRIPTIONS_TABLE).update(update).eq(
        "restaurant_id", restaurant_id
    ).execute()
    if effective_at == now:
        db.from_("restaurants").update(
            {"subscription_status": "canceled"}
        ).eq("id", restaurant_id).execute()
    return {"status": "scheduled", "effective_at": effective_at}


def _write_subscription(
    db,
    *,
    restaurant_id: str,
    plan_code: str | None,
    status: str,
    provider_status: str | None,
    provider_subscription_id: str | None,
    provider_customer_id: Any = None,
    current_period_start: str | None = None,
    current_period_end: str | None = None,
    trial_end: str | None = None,
    past_due_since: str | None = None,
    current: dict | None = None,
) -> dict:
    now = _utc_now().isoformat()
    current = current or {}
    row = {
        "restaurant_id": restaurant_id,
        "provider": PROVIDER_NAME,
        "provider_customer_id": (
            str(provider_customer_id)
            if provider_customer_id
            else current.get("provider_customer_id")
        ),
        "provider_subscription_id": (
            provider_subscription_id or current.get("provider_subscription_id")
        ),
        "provider_status": provider_status,
        # Colunas Stripe ficam nulas numa assinatura Mercado Pago; o
        # histórico Stripe anterior não é apagado em outro lugar.
        "stripe_customer_id": None,
        "stripe_subscription_id": None,
        "stripe_status": None,
        "plan_code": plan_code or current.get("plan_code"),
        "status": status,
        "current_period_start": current_period_start
        or current.get("current_period_start"),
        "current_period_end": current_period_end
        or current.get("current_period_end"),
        "trial_end": trial_end or current.get("trial_end"),
        "past_due_since": past_due_since,
        "cancel_at_period_end": bool(current.get("cancel_at_period_end", False)),
        "cancellation_requested_at": current.get("cancellation_requested_at"),
        "cancellation_effective_at": current.get("cancellation_effective_at"),
        "updated_at": now,
    }
    if status in {"active", "trialing"}:
        row["past_due_since"] = None
    new_subscription = bool(
        provider_subscription_id
        and current.get("provider_subscription_id") not in (None, provider_subscription_id)
    )
    if status == "active" and (new_subscription or provider_status == "pix_one_time"):
        # Reativação paga depois de cancelamento: o agendamento antigo
        # não pode derrubar o período novo.
        row["cancel_at_period_end"] = False
        row["cancellation_requested_at"] = None
        row["cancellation_effective_at"] = None
    if status == "past_due" and not row["past_due_since"]:
        row["past_due_since"] = current.get("past_due_since") or now
    db.from_(SUBSCRIPTIONS_TABLE).upsert(row, on_conflict="restaurant_id").execute()
    db.from_("restaurants").update({
        "subscription_status": status,
        "subscription_plan_code": row["plan_code"],
        "subscription_past_due_since": row["past_due_since"],
    }).eq("id", restaurant_id).execute()
    return row


def _record_invoice(
    db,
    *,
    provider_invoice_id: str,
    restaurant_id: str,
    provider_subscription_id: str | None,
    amount_due: int,
    amount_paid: int,
    currency: str,
    status: str,
    billing_reason: str,
    due_at: str | None = None,
    paid_at: str | None = None,
    period_start: str | None = None,
    period_end: str | None = None,
) -> None:
    db.from_(INVOICES_TABLE).upsert({
        "provider": PROVIDER_NAME,
        "provider_invoice_id": str(provider_invoice_id),
        "provider_subscription_id": provider_subscription_id,
        "stripe_invoice_id": None,
        "stripe_subscription_id": None,
        "restaurant_id": restaurant_id,
        "amount_due": amount_due,
        "amount_paid": amount_paid,
        "currency": currency.lower(),
        "status": status,
        "billing_reason": billing_reason,
        "due_at": due_at,
        "paid_at": paid_at,
        "hosted_invoice_url": None,
        "period_start": period_start,
        "period_end": period_end,
        "updated_at": _utc_now().isoformat(),
    }, on_conflict="provider_invoice_id").execute()


def _plan_code_for_amount(amount_cents: int | None) -> str | None:
    if amount_cents is None:
        return None
    matches = [
        code
        for code, plan in plan_catalog().items()
        if plan["active"] and plan["amount_cents"] == amount_cents
    ]
    return matches[0] if len(matches) == 1 else None


def _scheduled_plan_change(db, restaurant_id: str) -> dict | None:
    response = (
        db.from_(CHANGES_TABLE)
        .select("*")
        .eq("restaurant_id", restaurant_id)
        .eq("change_type", "plan_change")
        .eq("status", "scheduled")
        .limit(1)
        .execute()
    )
    rows = getattr(response, "data", None) or []
    return rows[0] if rows else None


def _process_preapproval(db, provider, resource_id: str, registration):
    remote = provider.get_preapproval(resource_id)
    parsed = parse_external_reference(remote.get("external_reference"))
    if not parsed or parsed[2]:
        mark_ignored(db, registration, reason="subscription_restaurant_unlinked")
        return "ignored", None
    restaurant_id, plan_code, _ = parsed
    if plan_code not in plan_catalog():
        mark_ignored(db, registration, restaurant_id=restaurant_id,
                     reason="subscription_plan_unlinked")
        return "ignored", restaurant_id
    current = _restaurant_subscription(db, restaurant_id)
    if (
        current
        and current.get("provider_subscription_id")
        and str(current["provider_subscription_id"]) != str(resource_id)
        and current.get("status") in {"active", "trialing"}
    ):
        mark_ignored(db, registration, restaurant_id=restaurant_id,
                     reason="superseded_subscription")
        return "ignored", restaurant_id
    if (
        current
        and current.get("status") in {"active", "trialing"}
        and (current.get("provider") or "stripe") != PROVIDER_NAME
    ):
        mark_ignored(db, registration, restaurant_id=restaurant_id,
                     reason="superseded_subscription")
        return "ignored", restaurant_id
    remote_status = str(remote.get("status") or "").strip().lower()
    recurring = remote.get("auto_recurring") or {}
    amount_cents = _amount_cents(recurring.get("transaction_amount"))
    plan = plan_catalog()[plan_code]
    # Troca de plano agendada muda o valor antes da próxima fatura;
    # nesse caso o valor remoto é o do plano de destino.
    scheduled = _scheduled_plan_change(db, restaurant_id)
    expected = {plan["amount_cents"]}
    if scheduled:
        target = plan_catalog().get(scheduled.get("to_plan_code") or "")
        if target:
            expected.add(target["amount_cents"])
    if amount_cents not in expected or str(
        recurring.get("currency_id") or ""
    ).upper() != "BRL":
        mark_ignored(db, registration, restaurant_id=restaurant_id,
                     reason="subscription_amount_or_currency_mismatch")
        return "ignored", restaurant_id

    next_payment = _parse_dt(remote.get("next_payment_date"))
    now = _utc_now()
    current_status = (current or {}).get("status")
    if remote_status == "pending":
        status = current_status if current_status in {"active", "trialing"} else "pending"
    elif remote_status == "authorized":
        if current_status in {"active", "past_due", "suspended"}:
            # Autorizado sozinho não prova pagamento; quem ativa é a
            # fatura aprovada. Não rebaixa quem já pagou.
            status = current_status
        elif recurring.get("free_trial") and next_payment and next_payment > now:
            status = "trialing"
        else:
            status = "incomplete"
    elif remote_status == "paused":
        status = "past_due"
    elif remote_status in {"cancelled", "canceled"}:
        period_end = _parse_dt((current or {}).get("current_period_end"))
        if (
            current
            and current.get("cancel_at_period_end")
            and period_end
            and period_end > now
            and current_status in {"active", "trialing", "past_due"}
        ):
            status = current_status
        else:
            status = "canceled"
    else:
        mark_ignored(db, registration, restaurant_id=restaurant_id,
                     reason="subscription_status_unknown")
        return "ignored", restaurant_id

    _write_subscription(
        db,
        restaurant_id=restaurant_id,
        plan_code=plan_code,
        status=status,
        provider_status=remote_status,
        provider_subscription_id=str(resource_id),
        provider_customer_id=remote.get("payer_id"),
        current_period_end=(
            next_payment.isoformat()
            if next_payment and status in {"trialing", "active"}
            else None
        ),
        trial_end=(
            next_payment.isoformat()
            if status == "trialing" and next_payment
            else None
        ),
        past_due_since=(current or {}).get("past_due_since"),
        current=current,
    )
    mark_processed(db, registration, restaurant_id=restaurant_id)
    return "processed", restaurant_id


def _process_authorized_payment(db, provider, resource_id: str, registration):
    invoice = provider.get_authorized_payment(resource_id)
    preapproval_id = str(invoice.get("preapproval_id") or "").strip()
    if not preapproval_id:
        mark_ignored(db, registration, reason="subscription_invoice_unlinked")
        return "ignored", None
    current = _find_by_provider_subscription(db, preapproval_id)
    restaurant_id = (current or {}).get("restaurant_id")
    plan_code = (current or {}).get("plan_code")
    remote_preapproval = None
    if not restaurant_id:
        remote_preapproval = provider.get_preapproval(preapproval_id)
        parsed = parse_external_reference(
            remote_preapproval.get("external_reference")
        )
        if not parsed or parsed[2]:
            mark_ignored(db, registration,
                         reason="subscription_restaurant_unlinked")
            return "ignored", None
        restaurant_id, plan_code, _ = parsed
        current = _restaurant_subscription(db, restaurant_id)

    amount_cents = _amount_cents(invoice.get("transaction_amount"))
    currency = str(invoice.get("currency_id") or "").strip().upper()
    payment = invoice.get("payment") or {}
    payment_status = str(payment.get("status") or "").strip().lower()
    invoice_status = str(invoice.get("status") or "").strip().lower()
    debit_date = _parse_dt(invoice.get("debit_date"))
    now = _utc_now()

    # O plano cobrado é o do valor da fatura quando ele identifica um
    # plano único (troca agendada) ou o plano vigente.
    amount_plan_code = _plan_code_for_amount(amount_cents)
    charged_plan_code = amount_plan_code or plan_code
    plan = plan_catalog().get(charged_plan_code or "")
    mismatch = (
        plan is None
        or amount_cents != plan["amount_cents"]
        or currency != "BRL"
    )
    if mismatch:
        _record_invoice(
            db,
            provider_invoice_id=str(resource_id),
            restaurant_id=str(restaurant_id),
            provider_subscription_id=preapproval_id,
            amount_due=amount_cents or 0,
            amount_paid=amount_cents or 0 if payment_status == "approved" else 0,
            currency=currency.lower() or "brl",
            status="unverified",
            billing_reason="subscription_cycle",
            due_at=debit_date.isoformat() if debit_date else None,
        )
        mark_ignored(db, registration, restaurant_id=str(restaurant_id),
                     reason="invoice_amount_or_currency_mismatch")
        return "ignored", str(restaurant_id)

    if payment_status == "approved":
        if remote_preapproval is None:
            try:
                remote_preapproval = provider.get_preapproval(preapproval_id)
            except SubscriptionError:
                remote_preapproval = {}
        next_payment = _parse_dt(remote_preapproval.get("next_payment_date"))
        period_start = debit_date or now
        period_end = next_payment or (period_start + timedelta(days=30))
        _record_invoice(
            db,
            provider_invoice_id=str(resource_id),
            restaurant_id=str(restaurant_id),
            provider_subscription_id=preapproval_id,
            amount_due=amount_cents,
            amount_paid=amount_cents,
            currency="brl",
            status="paid",
            billing_reason="subscription_cycle",
            due_at=debit_date.isoformat() if debit_date else None,
            paid_at=now.isoformat(),
            period_start=period_start.isoformat(),
            period_end=period_end.isoformat(),
        )
        _write_subscription(
            db,
            restaurant_id=str(restaurant_id),
            plan_code=charged_plan_code,
            status="active",
            provider_status=str(remote_preapproval.get("status") or "authorized"),
            provider_subscription_id=preapproval_id,
            provider_customer_id=remote_preapproval.get("payer_id"),
            current_period_start=period_start.isoformat(),
            current_period_end=period_end.isoformat(),
            current=current,
        )
        scheduled = _scheduled_plan_change(db, str(restaurant_id))
        if scheduled and scheduled.get("to_plan_code") == charged_plan_code:
            db.from_(CHANGES_TABLE).update({
                "status": "completed",
                "effective_at": now.isoformat(),
            }).eq("restaurant_id", str(restaurant_id)).eq(
                "change_type", "plan_change"
            ).eq("status", "scheduled").execute()
    elif invoice_status in {"recycling"} or payment_status in {
        "rejected", "cancelled", "canceled"
    } and invoice_status == "processed":
        # Cobrança recusada: Mercado Pago retenta (recycling); aqui vira
        # inadimplência com a tolerância já existente antes de suspender.
        _record_invoice(
            db,
            provider_invoice_id=str(resource_id),
            restaurant_id=str(restaurant_id),
            provider_subscription_id=preapproval_id,
            amount_due=amount_cents,
            amount_paid=0,
            currency="brl",
            status="past_due",
            billing_reason="subscription_cycle",
            due_at=debit_date.isoformat() if debit_date else None,
        )
        _write_subscription(
            db,
            restaurant_id=str(restaurant_id),
            plan_code=plan_code,
            status="past_due",
            provider_status="authorized",
            provider_subscription_id=preapproval_id,
            past_due_since=(current or {}).get("past_due_since")
            or (debit_date.isoformat() if debit_date else now.isoformat()),
            current=current,
        )
    elif invoice_status in {"cancelled", "canceled"}:
        _record_invoice(
            db,
            provider_invoice_id=str(resource_id),
            restaurant_id=str(restaurant_id),
            provider_subscription_id=preapproval_id,
            amount_due=amount_cents,
            amount_paid=0,
            currency="brl",
            status="void",
            billing_reason="subscription_cycle",
            due_at=debit_date.isoformat() if debit_date else None,
        )
    else:  # scheduled / aguardando tentativa
        _record_invoice(
            db,
            provider_invoice_id=str(resource_id),
            restaurant_id=str(restaurant_id),
            provider_subscription_id=preapproval_id,
            amount_due=amount_cents,
            amount_paid=0,
            currency="brl",
            status="open",
            billing_reason="subscription_cycle",
            due_at=debit_date.isoformat() if debit_date else None,
        )
    mark_processed(db, registration, restaurant_id=str(restaurant_id))
    return "processed", str(restaurant_id)


def _process_pix_payment(db, provider, resource_id: str, registration):
    payment = provider.get_payment(resource_id)
    parsed = parse_external_reference(payment.get("external_reference"))
    if not parsed or not parsed[2]:
        return "not_subscription", None
    restaurant_id, plan_code, _ = parsed
    plan = plan_catalog().get(plan_code)
    amount_cents = _amount_cents(payment.get("transaction_amount"))
    currency = str(payment.get("currency_id") or "").strip().upper()
    status = str(payment.get("status") or "").strip().lower()
    if status != "approved":
        # Pix gerado e ainda não pago não ativa nada.
        mark_processed(db, registration, restaurant_id=restaurant_id)
        return "processed", restaurant_id
    if not plan or currency != "BRL" or amount_cents != plan["amount_cents"]:
        _record_invoice(
            db,
            provider_invoice_id=f"pix:{resource_id}",
            restaurant_id=restaurant_id,
            provider_subscription_id=None,
            amount_due=amount_cents or 0,
            amount_paid=amount_cents or 0,
            currency=currency.lower() or "brl",
            status="unverified",
            billing_reason="pix_one_time",
        )
        mark_ignored(db, registration, restaurant_id=restaurant_id,
                     reason="pix_amount_or_currency_mismatch")
        return "ignored", restaurant_id

    current = _restaurant_subscription(db, restaurant_id)
    # Idempotência além do external_events: a mesma cobrança Pix paga
    # não empilha período duas vezes.
    existing = (
        db.from_(INVOICES_TABLE)
        .select("*")
        .eq("provider_invoice_id", f"pix:{resource_id}")
        .limit(1)
        .execute()
    )
    existing_rows = getattr(existing, "data", None) or []
    if existing_rows and existing_rows[0].get("status") == "paid":
        mark_processed(db, registration, restaurant_id=restaurant_id)
        return "processed", restaurant_id

    now = _utc_now()
    period_start = now
    current_end = _parse_dt((current or {}).get("current_period_end"))
    if (
        current
        and current.get("status") in {"active", "trialing", "past_due"}
        and current_end
        and current_end > now
    ):
        period_start = current_end
    period_end = period_start + timedelta(days=pix_period_days())
    _record_invoice(
        db,
        provider_invoice_id=f"pix:{resource_id}",
        restaurant_id=restaurant_id,
        provider_subscription_id=None,
        amount_due=amount_cents,
        amount_paid=amount_cents,
        currency="brl",
        status="paid",
        billing_reason="pix_one_time",
        paid_at=now.isoformat(),
        period_start=period_start.isoformat(),
        period_end=period_end.isoformat(),
    )
    _write_subscription(
        db,
        restaurant_id=restaurant_id,
        plan_code=plan_code,
        status="active",
        provider_status="pix_one_time",
        provider_subscription_id=None,
        provider_customer_id=(payment.get("payer") or {}).get("id"),
        current_period_start=period_start.isoformat(),
        current_period_end=period_end.isoformat(),
        current=current,
    )
    mark_processed(db, registration, restaurant_id=restaurant_id)
    return "processed", restaurant_id


def process_webhook(db, provider, *, topic: str, resource_id: str | None, registration):
    """Processa tópico de assinatura já verificado e deduplicado.

    Retorna ``(resultado, restaurant_id)`` com resultado em
    ``processed``/``ignored``/``not_subscription``/``error``.
    """
    if not resource_id:
        mark_ignored(db, registration, reason="subscription_resource_missing")
        return "ignored", None
    try:
        if topic == "subscription_preapproval":
            return _process_preapproval(db, provider, str(resource_id), registration)
        if topic == "subscription_authorized_payment":
            return _process_authorized_payment(
                db, provider, str(resource_id), registration
            )
        if topic == "payment":
            return _process_pix_payment(db, provider, str(resource_id), registration)
        return "not_subscription", None
    except SubscriptionError as exc:
        # Falha ao reler o recurso: erro para o Mercado Pago reentregar.
        mark_error(db, registration, str(exc))
        logger.warning("Mercado Pago subscription webhook failed code=%s", exc)
        return "error", None
    except Exception as exc:
        mark_error(db, registration, type(exc).__name__)
        logger.warning(
            "Mercado Pago subscription webhook failed error=%s",
            type(exc).__name__,
        )
        return "error", None
