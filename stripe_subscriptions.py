"""Assinatura SaaS só pelo Stripe (decisão de André, 22/12/2026).

Cartão/boleto: assinatura recorrente automática (Stripe Billing).
Pix: conta Stripe brasileira aceita Pix só em pagamento único — Pix
Automático recorrente não está disponível para contas BR (suporte
oficial do Stripe, "Accepted payment methods in Brazil": Pix,
"Recurring payments not supported"). Por isso o Pix da assinatura é
cobrança mensal avulsa: Checkout Pix de pagamento único a cada ciclo,
confirmação por webhook, período renovado e tolerância antes de
suspender. Não é débito automático e nada aqui promete isso.
Se um dia o Pix Automático abrir para a conta, basta ligar
STRIPE_PIX_AUTOMATICO_ENABLED=true: o checkout de assinatura passa a
oferecer Pix com mandate_options (docs.stripe.com/billing/subscriptions/pix).

Pix de pedidos do cardápio continua Mercado Pago (pix_payments.py);
este módulo é só a assinatura do restaurante com o Appetito.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
from datetime import UTC, datetime, timedelta
from typing import Any

import stripe

from external_events import mark_error, mark_ignored, mark_processed

logger = logging.getLogger(__name__)

SUBSCRIPTIONS_TABLE = "restaurant_subscriptions"
INVOICES_TABLE = "subscription_invoices"
CHANGES_TABLE = "subscription_changes"


class SubscriptionError(RuntimeError):
    """Safe billing error without provider response details."""


def plan_catalog() -> dict[str, dict]:
    raw = os.environ.get("STRIPE_SUBSCRIPTION_PLANS_JSON", "").strip()
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    if not isinstance(value, dict):
        return {}
    plans = {}
    for code, plan in value.items():
        if not isinstance(code, str) or not code.strip() or not isinstance(plan, dict):
            continue
        name = str(plan.get("name") or "").strip()
        price_id = str(plan.get("stripe_price_id") or "").strip()
        currency = str(plan.get("currency") or "brl").strip().lower()
        try:
            amount_cents = int(plan.get("amount_cents"))
        except (TypeError, ValueError):
            continue
        if name and price_id and amount_cents > 0 and currency == "brl":
            plans[code] = {
                "code": code,
                "name": name,
                "amount_cents": amount_cents,
                "currency": currency,
                "stripe_price_id": price_id,
                "active": plan.get("active", True) is not False,
            }
    return plans


def _positive_env_int(name: str, default: int) -> int:
    try:
        value = int(os.environ.get(name, "") or default)
    except (TypeError, ValueError):
        return default
    return max(0, value)


def trial_days() -> int:
    return _positive_env_int("STRIPE_SUBSCRIPTION_TRIAL_DAYS", 14)


def grace_days() -> int:
    # Nome genérico da troca para o Mercado Pago; o nome Stripe segue
    # aceito para não quebrar o ambiente já configurado.
    if os.environ.get("SUBSCRIPTION_GRACE_DAYS", "").strip():
        return _positive_env_int("SUBSCRIPTION_GRACE_DAYS", 7)
    return _positive_env_int("STRIPE_SUBSCRIPTION_GRACE_DAYS", 7)


def pix_period_days() -> int:
    """Dias de acesso que cada Pix mensal avulso compra (padrão 30)."""
    value = _positive_env_int("STRIPE_PIX_PERIOD_DAYS", 30)
    return value if value > 0 else 30


def pix_automatico_enabled() -> bool:
    return os.environ.get("STRIPE_PIX_AUTOMATICO_ENABLED", "").strip().lower() in {
        "1", "true", "yes", "on",
    }


def subscription_payment_methods() -> list[str]:
    """Métodos do checkout RECORRENTE. Pix só entra com Pix Automático
    ligado explicitamente; numa conta BR ele falharia na recorrência."""
    raw = os.environ.get("STRIPE_SUBSCRIPTION_PAYMENT_METHODS", "card,boleto")
    methods = [m.strip().lower() for m in raw.split(",") if m.strip()]
    allowed = {"card", "boleto", "pix"}
    methods = [m for m in methods if m in allowed]
    if "pix" in methods and not pix_automatico_enabled():
        logger.warning(
            "pix removido do checkout recorrente: Pix Automático não "
            "disponível para conta BR; use o Pix mensal avulso"
        )
        methods.remove("pix")
    return methods or ["card"]


def _parse_dt(value) -> datetime | None:
    if not value:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def access_blocked(status, *, past_due_since=None, current_period_end=None,
                   now: datetime | None = None) -> bool:
    """S8: suspenso/cancelado não usa; inadimplente só dentro da
    tolerância. Sem assinatura (pending/None) não bloqueia: onboarding
    e fundadores ainda sem checkout não podem travar."""
    now = now or _utc_now()
    status = str(status or "").strip().lower()
    if status in {"suspended", "canceled"}:
        return True
    if status == "past_due":
        since = _parse_dt(past_due_since)
        return bool(since and now > since + timedelta(days=grace_days()))
    if status in {"active", "trialing"}:
        # Pix avulso vencido além da tolerância bloqueia mesmo se o
        # worker de suspensão ainda não rodou. Assinatura recorrente
        # Stripe tem current_period_end futuro enquanto paga; o
        # past_due dela chega por invoice.payment_failed.
        end = _parse_dt(current_period_end)
        return bool(end and now > end + timedelta(days=grace_days()))
    return False


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _stripe_datetime(value: Any) -> str | None:
    if value in (None, ""):
        return None
    try:
        return datetime.fromtimestamp(int(value), UTC).isoformat()
    except (TypeError, ValueError, OSError):
        return None


def _get(row: Any, key: str, default=None):
    if isinstance(row, dict):
        return row.get(key, default)
    getter = getattr(row, "get", None)
    return getter(key, default) if getter else default


def _stripe_api_key() -> str:
    key = os.environ.get("STRIPE_SECRET_KEY", "").strip()
    if not key:
        raise SubscriptionError("stripe_not_configured")
    stripe.api_key = key
    return key


class StripeSubscriptionProvider:
    """Thin provider adapter; production calls only Stripe's hosted APIs."""

    def create_checkout_session(self, *, params: dict, idempotency_key: str) -> Any:
        _stripe_api_key()
        try:
            return stripe.checkout.Session.create(
                **params, idempotency_key=idempotency_key
            )
        except stripe.StripeError:
            raise SubscriptionError("stripe_checkout_failed") from None

    def validate_plan_price(self, plan: dict) -> None:
        _stripe_api_key()
        try:
            price = stripe.Price.retrieve(plan["stripe_price_id"])
            recurring = _get(price, "recurring", {}) or {}
            if (
                not _get(price, "active", False)
                or int(_get(price, "unit_amount", -1)) != int(plan["amount_cents"])
                or str(_get(price, "currency", "")).lower() != plan["currency"]
                or _get(recurring, "interval") != "month"
            ):
                raise SubscriptionError("plan_configuration_mismatch")
        except SubscriptionError:
            raise
        except stripe.StripeError:
            raise SubscriptionError("plan_configuration_unavailable") from None

    def change_plan(self, subscription_id: str, price_id: str, *, idempotency_key: str) -> Any:
        _stripe_api_key()
        try:
            subscription = stripe.Subscription.retrieve(subscription_id)
            items = _get(_get(subscription, "items", {}), "data", []) or []
            if not items or not _get(items[0], "id"):
                raise SubscriptionError("stripe_subscription_item_missing")
            return stripe.Subscription.modify(
                subscription_id,
                items=[{"id": _get(items[0], "id"), "price": price_id}],
                proration_behavior="create_prorations",
                idempotency_key=idempotency_key,
            )
        except SubscriptionError:
            raise
        except stripe.StripeError:
            raise SubscriptionError("stripe_plan_change_failed") from None

    def schedule_cancellation(self, subscription_id: str, *, idempotency_key: str) -> Any:
        _stripe_api_key()
        try:
            return stripe.Subscription.modify(
                subscription_id,
                cancel_at_period_end=True,
                idempotency_key=idempotency_key,
            )
        except stripe.StripeError:
            raise SubscriptionError("stripe_cancel_failed") from None


def _restaurant_subscription(db, restaurant_id: str) -> dict | None:
    response = (db.from_(SUBSCRIPTIONS_TABLE).select("*")
                .eq("restaurant_id", restaurant_id).limit(1).execute())
    rows = getattr(response, "data", None) or []
    return rows[0] if rows else None


def create_checkout(
    db,
    provider: StripeSubscriptionProvider,
    *,
    restaurant_id: str,
    email: str | None,
    plan_code: str,
    app_domain: str,
) -> dict:
    plans = plan_catalog()
    plan = plans.get(plan_code)
    if not plan or not plan["active"]:
        raise SubscriptionError("plan_unavailable")
    current = _restaurant_subscription(db, restaurant_id)
    if current and current.get("status") in {"trialing", "active"}:
        raise SubscriptionError("subscription_already_exists")
    # past_due/suspended/canceled: checkout novo é o caminho de
    # reativação (ex.: mandato Pix revogado, cartão trocado).
    if not _stripe_api_key():
        raise SubscriptionError("stripe_not_configured")
    provider.validate_plan_price(plan)
    days = trial_days()
    methods = subscription_payment_methods()
    params = {
        "mode": "subscription",
        "payment_method_types": methods,
        "locale": "pt-BR",
        "line_items": [{"price": plan["stripe_price_id"], "quantity": 1}],
        "client_reference_id": restaurant_id,
        "metadata": {"restaurant_id": restaurant_id, "plan_code": plan_code},
        "subscription_data": {
            "metadata": {"restaurant_id": restaurant_id, "plan_code": plan_code},
            **({"trial_period_days": days} if days else {}),
        },
        "success_url": f"{app_domain.rstrip('/')}/admin/assinatura?checkout=success",
        "cancel_url": f"{app_domain.rstrip('/')}/admin/assinatura?checkout=cancelled",
    }
    if "pix" in methods:
        # Pix Automático (só quando habilitado para a conta): mandato
        # mensal autorizado no app do banco, pré-débito de 3 dias.
        params["payment_method_options"] = {
            "pix": {
                "mandate_options": {
                    "amount": plan["amount_cents"],
                    "amount_type": "maximum",
                    "currency": "brl",
                    "payment_schedule": "monthly",
                    "reference": f"Appetito {plan['name']}"[:80],
                }
            }
        }
    if email:
        params["customer_email"] = email
    idem = "appetito-subscription-checkout-" + hashlib.sha256(
        f"{restaurant_id}:{plan_code}:{int(time.time() // 300)}".encode()
    ).hexdigest()
    try:
        session = provider.create_checkout_session(params=params, idempotency_key=idem)
    except SubscriptionError:
        raise
    except Exception:
        raise SubscriptionError("stripe_checkout_failed") from None
    return {"checkout_url": _get(session, "url"), "session_id": _get(session, "id")}


def create_pix_checkout(
    db,
    provider: StripeSubscriptionProvider,
    *,
    restaurant_id: str,
    email: str | None,
    plan_code: str,
    app_domain: str,
) -> dict:
    """Pix mensal avulso da assinatura (conta BR: sem Pix Automático).

    Checkout de pagamento único, só Pix, valor do plano vindo da
    configuração do servidor. O acesso só renova no webhook pago
    (checkout.session.completed/async_payment_succeeded), nunca no
    retorno do navegador. Link do Checkout expira em no máximo 24h;
    vencido, o painel gera outro chamando este endpoint de novo.
    """
    plans = plan_catalog()
    plan = plans.get(plan_code)
    if not plan or not plan["active"]:
        raise SubscriptionError("plan_unavailable")
    if not _stripe_api_key():
        raise SubscriptionError("stripe_not_configured")
    metadata = {
        "restaurant_id": restaurant_id,
        "plan_code": plan_code,
        "purpose": "subscription_pix",
    }
    params = {
        "mode": "payment",
        "payment_method_types": ["pix"],
        "locale": "pt-BR",
        "client_reference_id": restaurant_id,
        "metadata": metadata,
        "payment_intent_data": {"metadata": metadata},
        "line_items": [{
            "quantity": 1,
            "price_data": {
                "currency": "brl",
                "unit_amount": plan["amount_cents"],
                "product_data": {
                    "name": f"Appetito {plan['name']} — 1 mês (Pix)",
                },
            },
        }],
        "success_url": f"{app_domain.rstrip('/')}/admin/assinatura?checkout=success",
        "cancel_url": f"{app_domain.rstrip('/')}/admin/assinatura?checkout=cancelled",
    }
    if email:
        params["customer_email"] = email
    idem = "appetito-subscription-pix-" + hashlib.sha256(
        f"{restaurant_id}:{plan_code}:{int(time.time() // 300)}".encode()
    ).hexdigest()
    try:
        session = provider.create_checkout_session(params=params, idempotency_key=idem)
    except SubscriptionError:
        raise
    except Exception:
        raise SubscriptionError("stripe_checkout_failed") from None
    return {
        "checkout_url": _get(session, "url"),
        "session_id": _get(session, "id"),
        "payment_method": "pix",
        "recurring": False,
        "period_days": pix_period_days(),
    }


def change_plan(
    db,
    provider: StripeSubscriptionProvider,
    *,
    restaurant_id: str,
    plan_code: str,
) -> dict:
    plan = plan_catalog().get(plan_code)
    if not plan or not plan["active"]:
        raise SubscriptionError("plan_unavailable")
    provider.validate_plan_price(plan)
    current = _restaurant_subscription(db, restaurant_id)
    if not current or not current.get("stripe_subscription_id"):
        raise SubscriptionError("subscription_not_found")
    if current.get("status") not in {"trialing", "active", "past_due"}:
        raise SubscriptionError("subscription_state_conflict")
    if current.get("plan_code") == plan_code:
        return {"status": "unchanged", "plan_code": plan_code}
    now = _utc_now().isoformat()
    idem = "appetito-plan-change-" + hashlib.sha256(
        f"{restaurant_id}:{current['stripe_subscription_id']}:{plan_code}:{int(time.time() // 60)}".encode()
    ).hexdigest()
    updated = provider.change_plan(
        current["stripe_subscription_id"], plan["stripe_price_id"], idempotency_key=idem
    )
    effective_at = now
    db.from_(CHANGES_TABLE).insert({
        "restaurant_id": restaurant_id,
        "stripe_subscription_id": current["stripe_subscription_id"],
        "change_type": "plan_change",
        "from_plan_code": current.get("plan_code"),
        "to_plan_code": plan_code,
        "status": "applied",
        "requested_at": now,
        "effective_at": effective_at,
    }).execute()
    db.from_(SUBSCRIPTIONS_TABLE).update({
        "plan_code": plan_code,
        "updated_at": now,
    }).eq("restaurant_id", restaurant_id).execute()
    db.from_("restaurants").update({"subscription_plan_code": plan_code}).eq(
        "id", restaurant_id
    ).execute()
    return {"status": "changed", "plan_code": plan_code, "effective_at": effective_at}


def cancel_subscription(
    db,
    provider: StripeSubscriptionProvider,
    *,
    restaurant_id: str,
) -> dict:
    current = _restaurant_subscription(db, restaurant_id)
    if not current or not current.get("stripe_subscription_id"):
        raise SubscriptionError("subscription_not_found")
    if current.get("cancel_at_period_end"):
        return {
            "status": "already_scheduled",
            "effective_at": current.get("cancellation_effective_at"),
        }
    if current.get("status") not in {"trialing", "active", "past_due"}:
        raise SubscriptionError("subscription_state_conflict")
    now = _utc_now().isoformat()
    idem = "appetito-cancel-" + hashlib.sha256(
        f"{restaurant_id}:{current['stripe_subscription_id']}".encode()
    ).hexdigest()
    updated = provider.schedule_cancellation(
        current["stripe_subscription_id"], idempotency_key=idem
    )
    effective_at = _stripe_datetime(_get(updated, "cancel_at")) or _stripe_datetime(
        _get(updated, "current_period_end")
    ) or current.get("current_period_end")
    db.from_(CHANGES_TABLE).insert({
        "restaurant_id": restaurant_id,
        "stripe_subscription_id": current["stripe_subscription_id"],
        "change_type": "cancellation",
        "from_plan_code": current.get("plan_code"),
        "to_plan_code": None,
        "status": "scheduled",
        "requested_at": now,
        "effective_at": effective_at,
    }).execute()
    db.from_(SUBSCRIPTIONS_TABLE).update({
        "cancel_at_period_end": True,
        "cancellation_requested_at": now,
        "cancellation_effective_at": effective_at,
        "updated_at": now,
    }).eq("restaurant_id", restaurant_id).execute()
    return {"status": "scheduled", "effective_at": effective_at}


def _find_subscription(db, *, subscription_id: str | None = None,
                       customer_id: str | None = None) -> dict | None:
    query = db.from_(SUBSCRIPTIONS_TABLE).select("*")
    if subscription_id:
        query = query.eq("stripe_subscription_id", subscription_id)
    elif customer_id:
        query = query.eq("stripe_customer_id", customer_id)
    else:
        return None
    rows = getattr(query.limit(1).execute(), "data", None) or []
    return rows[0] if rows else None


def _price_id(subscription: dict) -> str | None:
    items = _get(_get(subscription, "items", {}), "data", []) or []
    if not items:
        return None
    price = _get(items[0], "price", {}) or {}
    return _get(price, "id")


def _plan_code_for_price(price_id: str | None) -> str | None:
    if not price_id:
        return None
    return next((code for code, plan in plan_catalog().items()
                 if plan["stripe_price_id"] == price_id), None)


def _restaurant_id_for_event(db, obj: dict, subscription_id: str | None,
                             customer_id: str | None) -> tuple[str | None, dict | None]:
    metadata = _get(obj, "metadata", {}) or {}
    restaurant_id = _get(metadata, "restaurant_id") or _get(obj, "client_reference_id")
    current = _find_subscription(
        db, subscription_id=subscription_id, customer_id=customer_id
    )
    if not restaurant_id and current:
        restaurant_id = current.get("restaurant_id")
    return (str(restaurant_id) if restaurant_id else None), current


def _write_subscription(db, *, restaurant_id: str, obj: dict,
                        current: dict | None, forced_status: str | None = None,
                        plan_code: str | None = None) -> dict:
    subscription_id = _get(obj, "id") or (current or {}).get("stripe_subscription_id")
    if not subscription_id:
        raise SubscriptionError("stripe_subscription_id_missing")
    stripe_status = _get(obj, "status") or "incomplete"
    old_status = (current or {}).get("status")
    if forced_status:
        status = forced_status
    elif stripe_status == "trialing":
        status = "trialing"
    elif stripe_status in {"past_due", "unpaid"}:
        status = "past_due"
    elif stripe_status in {"canceled", "incomplete_expired"}:
        status = "canceled"
    elif stripe_status == "incomplete":
        status = "incomplete"
    elif stripe_status == "active":
        # A Stripe subscription status alone is not proof that the local
        # invoice amount/currency passed verification.
        status = old_status if old_status in {"active", "trialing", "past_due", "suspended"} else "pending"
    else:
        status = old_status or "pending"
    metadata = _get(obj, "metadata", {}) or {}
    plan_code = plan_code or _plan_code_for_price(_price_id(obj)) or _get(metadata, "plan_code")
    now = _utc_now().isoformat()
    row = {
        "restaurant_id": restaurant_id,
        "stripe_subscription_id": str(subscription_id),
        "stripe_customer_id": _get(obj, "customer") or (current or {}).get("stripe_customer_id"),
        "plan_code": plan_code or (current or {}).get("plan_code"),
        "status": status,
        "stripe_status": stripe_status,
        "current_period_start": _stripe_datetime(_get(obj, "current_period_start")) or (current or {}).get("current_period_start"),
        "current_period_end": _stripe_datetime(_get(obj, "current_period_end")) or (current or {}).get("current_period_end"),
        "trial_end": _stripe_datetime(_get(obj, "trial_end")) or (current or {}).get("trial_end"),
        "cancel_at_period_end": bool(_get(obj, "cancel_at_period_end", (current or {}).get("cancel_at_period_end", False))),
        "cancellation_effective_at": _stripe_datetime(_get(obj, "cancel_at")) or (current or {}).get("cancellation_effective_at"),
        "past_due_since": (current or {}).get("past_due_since"),
        "updated_at": now,
    }
    if status == "past_due" and not row["past_due_since"]:
        row["past_due_since"] = now
    if status in {"active", "trialing"}:
        row["past_due_since"] = None
    db.from_(SUBSCRIPTIONS_TABLE).upsert(row, on_conflict="restaurant_id").execute()
    db.from_("restaurants").update({
        "subscription_status": status,
        "subscription_plan_code": row["plan_code"],
        "subscription_past_due_since": row["past_due_since"],
    }).eq("id", restaurant_id).execute()
    return row


def _invoice_subscription_id(invoice: dict) -> str | None:
    direct = _get(invoice, "subscription")
    if direct:
        return str(direct)
    parent = _get(invoice, "parent", {}) or {}
    details = _get(parent, "subscription_details", {}) or {}
    value = _get(details, "subscription")
    return str(value) if value else None


def _invoice_plan_code(invoice: dict, current: dict) -> str | None:
    lines = _get(_get(invoice, "lines", {}), "data", []) or []
    for line in lines:
        price = _get(line, "price", {}) or {}
        price_id = _get(price, "id")
        if not price_id:
            pricing = _get(line, "pricing", {}) or {}
            details = _get(pricing, "price_details", {}) or {}
            price_id = _get(details, "price")
        code = _plan_code_for_price(str(price_id) if price_id else None)
        if code:
            return code
    return current.get("plan_code")


def process_webhook(db, event: dict, registration) -> str:
    """Handle subscription and invoice events after signature + envelope checks."""
    event_type = str(_get(event, "type", ""))
    data = _get(event, "data", {}) or {}
    obj = _get(data, "object", {}) or {}
    event_id = str(_get(event, "id", ""))
    try:
        metadata = _get(obj, "metadata", {}) or {}
        if (
            event_type in {
                "checkout.session.completed",
                "checkout.session.async_payment_succeeded",
                "checkout.session.async_payment_failed",
            }
            and _get(metadata, "purpose") == "subscription_pix"
        ):
            return _process_pix_checkout_event(db, event_type, obj, registration)

        if event_type == "mandate.updated":
            # Pix Automático revogado no app do banco: inadimplente com
            # tolerância; reativação é checkout novo (novo mandato).
            status_value = str(_get(obj, "status", "") or "").lower()
            if status_value in {"active", "pending"}:
                mark_processed(db, registration)
                return "processed"
            payment_method = _get(obj, "payment_method")
            current = None
            if payment_method:
                rows = getattr(
                    db.from_(SUBSCRIPTIONS_TABLE).select("*")
                    .eq("stripe_customer_id", str(_get(obj, "customer") or ""))
                    .limit(1).execute(), "data", None,
                ) or []
                current = rows[0] if rows else None
            if not current:
                mark_ignored(db, registration, reason="mandate_restaurant_unlinked")
                return "ignored"
            restaurant_id = str(current["restaurant_id"])
            now = _utc_now().isoformat()
            db.from_(SUBSCRIPTIONS_TABLE).update({
                "status": "past_due",
                "past_due_since": current.get("past_due_since") or now,
                "updated_at": now,
            }).eq("restaurant_id", restaurant_id).execute()
            db.from_("restaurants").update({
                "subscription_status": "past_due",
                "subscription_past_due_since": current.get("past_due_since") or now,
            }).eq("id", restaurant_id).execute()
            mark_processed(db, registration, restaurant_id=restaurant_id)
            return "processed"

        if event_type == "checkout.session.completed":
            if _get(obj, "mode") != "subscription":
                return "not_subscription"
            restaurant_id = str(_get(obj, "client_reference_id") or
                                _get(_get(obj, "metadata", {}) or {}, "restaurant_id") or "")
            subscription_id = _get(obj, "subscription")
            if not restaurant_id or not subscription_id:
                mark_ignored(db, registration, reason="subscription_checkout_unlinked")
                return "ignored"
            current = _find_subscription(db, subscription_id=str(subscription_id))
            _write_subscription(db, restaurant_id=restaurant_id,
                                obj={"id": subscription_id, "customer": _get(obj, "customer"),
                                     "status": "incomplete",
                                     "metadata": _get(obj, "metadata", {}) or {}},
                                current=current, forced_status="pending")
            mark_processed(db, registration, restaurant_id=restaurant_id)
            return "processed"

        if event_type.startswith("customer.subscription."):
            subscription_id = str(_get(obj, "id") or "")
            customer_id = str(_get(obj, "customer") or "")
            restaurant_id, current = _restaurant_id_for_event(
                db, obj, subscription_id, customer_id
            )
            if not restaurant_id:
                mark_ignored(db, registration, reason="subscription_restaurant_unlinked")
                return "ignored"
            if (
                current
                and current.get("stripe_subscription_id")
                and str(current["stripe_subscription_id"]) != subscription_id
                and current.get("status") in {"active", "trialing"}
            ):
                # Evento de assinatura antiga após reativação com
                # checkout novo: não derruba a assinatura vigente.
                mark_ignored(db, registration, restaurant_id=restaurant_id,
                             reason="superseded_subscription")
                return "ignored"
            status = "canceled" if event_type == "customer.subscription.deleted" else None
            row = _write_subscription(db, restaurant_id=restaurant_id, obj=obj,
                                      current=current, forced_status=status)
            if event_type == "customer.subscription.deleted":
                db.from_(CHANGES_TABLE).update({
                    "status": "completed", "effective_at": _utc_now().isoformat()
                }).eq("restaurant_id", restaurant_id).eq(
                    "stripe_subscription_id", subscription_id
                ).eq("change_type", "cancellation").eq("status", "scheduled").execute()
            mark_processed(db, registration, restaurant_id=restaurant_id)
            return "processed"

        if event_type.startswith("invoice."):
            subscription_id = _invoice_subscription_id(obj)
            customer_id = str(_get(obj, "customer") or "")
            current = _find_subscription(
                db, subscription_id=subscription_id, customer_id=customer_id
            )
            if not current:
                mark_ignored(db, registration, reason="subscription_not_found")
                return "ignored"
            restaurant_id = str(current["restaurant_id"])
            plan_code = _invoice_plan_code(obj, current)
            plan = plan_catalog().get(plan_code or "")
            amount_due = int(_get(obj, "amount_due", 0) or 0)
            amount_paid = int(_get(obj, "amount_paid", 0) or 0)
            currency = str(_get(obj, "currency", "") or "").lower()
            status_by_event = {
                "invoice.created": "draft",
                "invoice.paid": "paid",
                "invoice.payment_failed": "past_due",
                "invoice.finalized": "open",
                "invoice.payment_action_required": "open",
                "invoice.voided": "void",
                "invoice.marked_uncollectible": "uncollectible",
            }
            invoice_status = status_by_event.get(event_type)
            if event_type == "invoice.updated":
                invoice_status = {
                    "draft": "draft", "open": "open", "paid": "unverified",
                    "void": "void", "uncollectible": "uncollectible",
                }.get(str(_get(obj, "status", "")))
            if not invoice_status:
                return "not_subscription"
            mismatch = False
            if event_type == "invoice.paid":
                mismatch = not plan or currency != plan["currency"] or amount_paid != amount_due
                billing_reason = str(_get(obj, "billing_reason", "") or "")
                is_zero_trial_invoice = (
                    amount_due == 0 and amount_paid == 0
                    and current.get("status") == "trialing"
                )
                if plan and billing_reason in {"subscription_create", "subscription_cycle"}:
                    mismatch = mismatch or (amount_due != plan["amount_cents"] and not is_zero_trial_invoice)
                if mismatch:
                    invoice_status = "unverified"
            invoice_row = {
                "stripe_invoice_id": str(_get(obj, "id") or event_id),
                "restaurant_id": restaurant_id,
                "stripe_subscription_id": subscription_id,
                "amount_due": amount_due,
                "amount_paid": amount_paid,
                "currency": currency,
                "status": invoice_status,
                "billing_reason": _get(obj, "billing_reason"),
                "due_at": _stripe_datetime(_get(obj, "due_date")),
                "paid_at": _stripe_datetime(_get(_get(obj, "status_transitions", {}) or {}, "paid_at")),
                "hosted_invoice_url": _get(obj, "hosted_invoice_url"),
                "period_start": _stripe_datetime(_get(obj, "period_start")),
                "period_end": _stripe_datetime(_get(obj, "period_end")),
                "updated_at": _utc_now().isoformat(),
            }
            db.from_(INVOICES_TABLE).upsert(invoice_row, on_conflict="stripe_invoice_id").execute()
            if mismatch:
                mark_ignored(db, registration, restaurant_id=restaurant_id,
                             reason="invoice_amount_or_currency_mismatch")
                return "ignored"
            if event_type == "invoice.paid":
                zero_trial = amount_paid == 0 and current.get("status") == "trialing"
                if not zero_trial:
                    _write_subscription(db, restaurant_id=restaurant_id,
                                        obj={"id": subscription_id,
                                             "customer": customer_id,
                                             "status": "active",
                                             "current_period_end": _get(obj, "period_end"),
                                             "current_period_start": _get(obj, "period_start"),
                                             "metadata": {"plan_code": plan_code}},
                                        current=current, forced_status="active",
                                        plan_code=plan_code)
            elif event_type == "invoice.payment_failed":
                _write_subscription(db, restaurant_id=restaurant_id,
                                    obj={"id": subscription_id,
                                         "customer": customer_id,
                                         "status": "past_due",
                                         "metadata": {"plan_code": plan_code}},
                                    current=current, forced_status="past_due",
                                    plan_code=plan_code)
            mark_processed(db, registration, restaurant_id=restaurant_id)
            return "processed"

        return "not_subscription"
    except Exception as exc:
        mark_error(db, registration, type(exc).__name__)
        logger.warning("Stripe subscription event failed event=%s error=%s",
                       event_id, type(exc).__name__)
        return "error"


def _process_pix_checkout_event(db, event_type: str, obj: dict, registration) -> str:
    """Pix mensal avulso: só ativa/renova com pagamento confirmado e
    valor/moeda conferidos contra o plano configurado no servidor."""
    metadata = _get(obj, "metadata", {}) or {}
    restaurant_id = str(
        _get(metadata, "restaurant_id") or _get(obj, "client_reference_id") or ""
    )
    plan_code = str(_get(metadata, "plan_code") or "")
    plan = plan_catalog().get(plan_code)
    session_id = str(_get(obj, "id") or "")
    if not restaurant_id or not session_id:
        mark_ignored(db, registration, reason="subscription_pix_unlinked")
        return "ignored"
    if event_type == "checkout.session.async_payment_failed":
        mark_processed(db, registration, restaurant_id=restaurant_id)
        return "processed"
    if _get(obj, "payment_status") != "paid":
        # Checkout concluído sem pagamento (Pix ainda não pago): nada
        # ativa; async_payment_succeeded confirma depois.
        mark_processed(db, registration, restaurant_id=restaurant_id)
        return "processed"
    amount_total = int(_get(obj, "amount_total", 0) or 0)
    currency = str(_get(obj, "currency", "") or "").lower()
    if not plan or currency != "brl" or amount_total != int(plan["amount_cents"]):
        db.from_(INVOICES_TABLE).upsert({
            "stripe_invoice_id": session_id,
            "restaurant_id": restaurant_id,
            "stripe_subscription_id": None,
            "amount_due": amount_total,
            "amount_paid": amount_total,
            "currency": currency,
            "status": "unverified",
            "billing_reason": "pix_one_time",
            "updated_at": _utc_now().isoformat(),
        }, on_conflict="stripe_invoice_id").execute()
        mark_ignored(db, registration, restaurant_id=restaurant_id,
                     reason="pix_amount_or_currency_mismatch")
        return "ignored"

    current = _restaurant_subscription(db, restaurant_id)
    now = _utc_now()
    period_start = now
    current_end = _parse_dt((current or {}).get("current_period_end"))
    if (
        current
        and current.get("status") in {"active", "trialing", "past_due"}
        and current_end
        and current_end > now
    ):
        # Pagou adiantado: empilha a partir do fim do período vigente.
        period_start = current_end
    period_end = period_start + timedelta(days=pix_period_days())
    db.from_(INVOICES_TABLE).upsert({
        "stripe_invoice_id": session_id,
        "restaurant_id": restaurant_id,
        "stripe_subscription_id": None,
        "amount_due": amount_total,
        "amount_paid": amount_total,
        "currency": currency,
        "status": "paid",
        "billing_reason": "pix_one_time",
        "paid_at": now.isoformat(),
        "period_start": period_start.isoformat(),
        "period_end": period_end.isoformat(),
        "updated_at": now.isoformat(),
    }, on_conflict="stripe_invoice_id").execute()
    db.from_(SUBSCRIPTIONS_TABLE).upsert({
        "restaurant_id": restaurant_id,
        "stripe_customer_id": _get(obj, "customer") or (current or {}).get("stripe_customer_id"),
        "stripe_subscription_id": (current or {}).get("stripe_subscription_id"),
        "plan_code": plan_code,
        "status": "active",
        "stripe_status": "pix_one_time",
        "current_period_start": period_start.isoformat(),
        "current_period_end": period_end.isoformat(),
        "past_due_since": None,
        "cancel_at_period_end": False,
        "updated_at": now.isoformat(),
    }, on_conflict="restaurant_id").execute()
    db.from_("restaurants").update({
        "subscription_status": "active",
        "subscription_plan_code": plan_code,
        "subscription_past_due_since": None,
    }).eq("id", restaurant_id).execute()
    mark_processed(db, registration, restaurant_id=restaurant_id)
    return "processed"


def suspend_past_due_subscriptions(db, *, now: datetime | None = None) -> int:
    """Suspend restaurants only after the configured payment grace interval.

    Pix mensal avulso (sem assinatura recorrente no provedor) vencido
    vira past_due a partir do fim do período pago; depois da
    tolerância, suspended — e access_blocked() barra catálogo/pedidos
    (S8). Assinatura recorrente (Stripe ou Mercado Pago) quem manda é
    a fatura. Cancelamento agendado vence no fim do período pago.
    """
    now = now or _utc_now()
    try:
        expired = (db.from_(SUBSCRIPTIONS_TABLE)
                   .select("restaurant_id, status, current_period_end, "
                           "stripe_subscription_id, provider_subscription_id, "
                           "cancel_at_period_end, cancellation_effective_at")
                   .eq("status", "active")
                   .lt("current_period_end", now.isoformat()).execute())
    except Exception:
        # Antes da migration provider_*: só colunas Stripe existem.
        expired = (db.from_(SUBSCRIPTIONS_TABLE)
                   .select("restaurant_id, status, current_period_end, "
                           "stripe_subscription_id, cancel_at_period_end, "
                           "cancellation_effective_at")
                   .eq("status", "active")
                   .lt("current_period_end", now.isoformat()).execute())
    for row in getattr(expired, "data", None) or []:
        restaurant_id = row.get("restaurant_id")
        if not restaurant_id:
            continue
        if row.get("cancel_at_period_end"):
            db.from_(SUBSCRIPTIONS_TABLE).update({
                "status": "canceled",
                "updated_at": now.isoformat(),
            }).eq("restaurant_id", restaurant_id).eq("status", "active").execute()
            db.from_("restaurants").update({
                "subscription_status": "canceled",
            }).eq("id", restaurant_id).execute()
            continue
        if row.get("stripe_subscription_id") or row.get("provider_subscription_id"):
            continue  # recorrente: quem manda é a fatura do provedor
        db.from_(SUBSCRIPTIONS_TABLE).update({
            "status": "past_due",
            "past_due_since": row.get("current_period_end"),
            "updated_at": now.isoformat(),
        }).eq("restaurant_id", restaurant_id).eq("status", "active").execute()
        db.from_("restaurants").update({
            "subscription_status": "past_due",
            "subscription_past_due_since": row.get("current_period_end"),
        }).eq("id", restaurant_id).execute()
    cutoff = (now - timedelta(days=grace_days())).isoformat()
    response = (db.from_(SUBSCRIPTIONS_TABLE).select("restaurant_id, past_due_since, status")
                .eq("status", "past_due").lt("past_due_since", cutoff).execute())
    rows = getattr(response, "data", None) or []
    count = 0
    for row in rows:
        restaurant_id = row.get("restaurant_id")
        if not restaurant_id:
            continue
        db.from_(SUBSCRIPTIONS_TABLE).update({
            "status": "suspended", "updated_at": now.isoformat()
        }).eq("restaurant_id", restaurant_id).eq("status", "past_due").execute()
        db.from_("restaurants").update({"subscription_status": "suspended"}).eq(
            "id", restaurant_id
        ).eq("subscription_status", "past_due").execute()
        count += 1
    return count


_suspension_worker_started = False
_suspension_lock = threading.Lock()


def start_suspension_worker() -> None:
    global _suspension_worker_started
    with _suspension_lock:
        if _suspension_worker_started:
            return
        _suspension_worker_started = True

    def run():
        from database import get_admin_db
        while True:
            try:
                suspend_past_due_subscriptions(get_admin_db())
            except Exception as exc:
                logger.warning("Subscription suspension job failed error=%s",
                               type(exc).__name__)
            time.sleep(3600)

    threading.Thread(target=run, name="subscription-suspension", daemon=True).start()
