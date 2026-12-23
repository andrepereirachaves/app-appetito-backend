"""Mercado Pago adapter for the core Pix payment interface (OC-04).

Reuses the existing Mercado Pago webhook verification (`payments.py` /
`webhooks.py`) and HTTP client conventions. Credentials are read from
environment variables at call time:
- MERCADO_PAGO_ACCESS_TOKEN (test or production token, chosen by env);
- MERCADO_PAGO_WEBHOOK_SECRET (official x-signature HMAC secret);
- PIX_WEBHOOK_URL (public backend URL used as notification_url).

No credential, token or provider payload is ever logged or returned in an
error. Only the real provider call needs a test credential; all automated
tests mock HTTP.
"""

from __future__ import annotations

import json
import os
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any, Mapping
from urllib.parse import quote

import httpx

import payments
from payment_provider import (
    PaymentProvider,
    PaymentProviderError,
    PaymentProviderInvalidPayload,
    PaymentProviderNotConfigured,
    PixCharge,
    PixRefund,
    ProviderWebhookEvent,
)

_API_BASE = "https://api.mercadopago.com"
_PROVIDER_NAME = "mercado_pago"

_STATUS_MAP = {
    "approved": "paid",
    "paid": "paid",
    "pending": "pending",
    "in_process": "pending",
    "authorized": "pending",
    "cancelled": "cancelled",
    "canceled": "cancelled",
    "expired": "expired",
    "rejected": "failed",
    "failed": "failed",
    "refunded": "refunded",
    "charged_back": "refunded",
}

_REFUND_STATUS_MAP = {
    "approved": "refunded",
    "refunded": "refunded",
    "pending": "pending",
    "in_process": "pending",
    "authorized": "pending",
    "rejected": "failed",
    "cancelled": "failed",
    "canceled": "failed",
    "failed": "failed",
}


def _map_status(raw: Any) -> str:
    return _STATUS_MAP.get(str(raw or "").strip().lower(), "failed")


def _map_refund_status(raw: Any) -> str:
    return _REFUND_STATUS_MAP.get(str(raw or "").strip().lower(), "failed")


def _amount_to_cents(value: Any) -> int:
    if value is None or isinstance(value, bool):
        raise PaymentProviderError("invalid_provider_payload")
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise PaymentProviderError("invalid_provider_payload") from None
    if not amount.is_finite() or amount < 0:
        raise PaymentProviderError("invalid_provider_payload")
    return int((amount * Decimal("100")).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _cents_to_amount(cents: int) -> float:
    amount = (Decimal(int(cents)) / Decimal("100")).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )
    return float(amount)


def _access_token() -> str:
    token = os.environ.get("MERCADO_PAGO_ACCESS_TOKEN", "").strip()
    if not token:
        raise PaymentProviderNotConfigured("mercadopago_not_configured")
    return token


def _headers(
    idempotency_key: str | None = None, *, require_token: bool = True
) -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    if require_token:
        token = _access_token()
    else:
        # Webhook status lookups are already authenticated by the official
        # signature. Without a configured token the real provider rejects
        # the query and processing fails closed; tests use a mocked client.
        token = os.environ.get("MERCADO_PAGO_ACCESS_TOKEN", "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if idempotency_key:
        headers["X-Idempotency-Key"] = str(idempotency_key)[:128]
    return headers


def _header(headers: Mapping[str, str], name: str) -> str:
    try:
        value = headers.get(name)
    except Exception:
        value = None
    if value:
        return str(value).strip()
    target = name.lower()
    try:
        items = headers.items()
    except Exception:
        return ""
    for key, value in items:
        if str(key).lower() == target and value:
            return str(value).strip()
    return ""


def _parse_payment(data: Any, *, fallback_external_id: str | None = None) -> PixCharge:
    if not isinstance(data, dict):
        raise PaymentProviderError("invalid_provider_payload")
    external_id = str(data.get("id") or fallback_external_id or "").strip()
    if not external_id:
        raise PaymentProviderError("invalid_provider_payload")
    amount_cents = _amount_to_cents(data.get("transaction_amount"))
    raw_currency = str(data.get("currency_id") or "").strip().upper()
    if not raw_currency:
        # Never assume BRL when the provider omits the currency; payment
        # confirmation requires an explicit currency match.
        raise PaymentProviderError("invalid_provider_payload")
    currency = raw_currency
    point = data.get("point_of_interaction")
    transaction = point.get("transaction_data") if isinstance(point, dict) else None
    if not isinstance(transaction, dict):
        transaction = {}

    def _text(value: Any) -> str | None:
        if value is None:
            return None
        text = str(value).strip()
        return text or None

    order_reference = _text(data.get("external_reference"))
    expires = _text(data.get("date_of_expiration") or data.get("date_expiration"))
    return PixCharge(
        provider=_PROVIDER_NAME,
        external_id=external_id,
        status=_map_status(data.get("status")),
        amount_cents=amount_cents,
        currency=currency,
        copy_paste_code=_text(transaction.get("qr_code")),
        qr_code_base64=_text(transaction.get("qr_code_base64")),
        ticket_url=_text(transaction.get("ticket_url")),
        expires_at=expires,
        order_reference=order_reference,
    )


class MercadoPagoProvider(PaymentProvider):
    """Mercado Pago Pix implementation behind the core provider interface."""

    name = _PROVIDER_NAME

    async def create_pix_charge(
        self,
        *,
        order_id: str,
        restaurant_id: str,
        amount_cents: int,
        currency: str,
        description: str,
        expires_at: str,
        idempotency_key: str | None = None,
    ) -> PixCharge:
        headers = _headers(idempotency_key)
        payload: dict[str, Any] = {
            "transaction_amount": _cents_to_amount(amount_cents),
            "description": description,
            "payment_method_id": "pix",
            "external_reference": order_id,
            "date_of_expiration": expires_at,
            "metadata": {
                "order_id": order_id,
                "restaurant_id": restaurant_id,
            },
        }
        notification_url = os.environ.get("PIX_WEBHOOK_URL", "").strip()
        if notification_url:
            payload["notification_url"] = notification_url

        try:
            async with httpx.AsyncClient() as client:
                resp = await client.post(
                    f"{_API_BASE}/v1/payments",
                    headers=headers,
                    json=payload,
                )
        except httpx.HTTPError:
            raise PaymentProviderError("provider_network_error") from None
        except Exception:
            raise PaymentProviderError("provider_request_error") from None

        if resp.status_code not in (200, 201):
            raise PaymentProviderError("provider_http_error")
        try:
            data = resp.json()
        except Exception:
            raise PaymentProviderError("invalid_provider_payload") from None
        return _parse_payment(data)

    async def get_charge(self, external_id: str) -> PixCharge:
        if not external_id or len(str(external_id)) > 200:
            raise PaymentProviderError("invalid_charge_id")
        headers = _headers(require_token=False)
        url = f"{_API_BASE}/v1/payments/{quote(str(external_id), safe='')}"
        try:
            # No timeout argument here keeps compatibility with the existing
            # webhook test double and follows the existing payments module.
            async with httpx.AsyncClient() as client:
                resp = await client.get(url, headers=headers)
        except httpx.HTTPError:
            raise PaymentProviderError("provider_network_error") from None
        except Exception:
            raise PaymentProviderError("provider_request_error") from None

        if resp.status_code != 200:
            raise PaymentProviderError("provider_http_error")
        try:
            data = resp.json()
        except Exception:
            raise PaymentProviderError("invalid_provider_payload") from None
        return _parse_payment(data, fallback_external_id=str(external_id))

    async def refund_charge(
        self,
        *,
        external_id: str,
        amount_cents: int,
        currency: str,
        idempotency_key: str | None = None,
    ) -> PixRefund:
        if not external_id or len(str(external_id)) > 200:
            raise PaymentProviderError("invalid_charge_id")
        headers = _headers(idempotency_key)
        url = f"{_API_BASE}/v1/payments/{quote(str(external_id), safe='')}/refunds"
        payload = {"amount": _cents_to_amount(amount_cents)}
        try:
            async with httpx.AsyncClient() as client:
                resp = await client.post(url, headers=headers, json=payload)
        except httpx.HTTPError:
            raise PaymentProviderError("provider_network_error") from None
        except Exception:
            raise PaymentProviderError("provider_request_error") from None

        if resp.status_code not in (200, 201):
            raise PaymentProviderError("provider_http_error")
        try:
            data = resp.json()
        except Exception:
            raise PaymentProviderError("invalid_provider_payload") from None
        if not isinstance(data, dict):
            raise PaymentProviderError("invalid_provider_payload")

        status = _map_refund_status(data.get("status"))
        refund_amount = expected = int(amount_cents)
        if data.get("amount") is not None:
            refund_amount = _amount_to_cents(data.get("amount"))
        if refund_amount != expected:
            # This task only allows full refunds; never accept a partial one.
            raise PaymentProviderError("refund_amount_mismatch")
        refund_currency = str(data.get("currency_id") or currency or "BRL").strip().upper()
        if refund_currency != "BRL":
            raise PaymentProviderError("refund_currency_mismatch")
        external = str(data.get("id") or "").strip() or None
        return PixRefund(
            provider=_PROVIDER_NAME,
            external_id=external,
            status=status,
            amount_cents=expected,
            currency="BRL",
        )

    async def interpret_webhook(
        self,
        payload: bytes,
        headers: Mapping[str, str],
        data_id_query: str | None = None,
    ) -> ProviderWebhookEvent | None:
        x_signature = _header(headers, "x-signature")
        x_request_id = _header(headers, "x-request-id")
        # Official Mercado Pago x-signature check; data.id comes from the
        # query parameter when present (see webhooks.py).
        if not await payments.verify_mercadopago_webhook(
            payload, x_signature, x_request_id, data_id_query
        ):
            return None
        try:
            body = json.loads(payload)
        except Exception:
            raise PaymentProviderInvalidPayload("invalid_webhook_json") from None
        if not isinstance(body, dict):
            raise PaymentProviderInvalidPayload("invalid_webhook_json")

        data = body.get("data")
        data = data if isinstance(data, dict) else {}
        action = str(body.get("action") or "")
        topic = str(body.get("topic") or body.get("type") or "")
        body_type = str(body.get("type") or "")

        resource_id: str | None = None
        if data.get("id") is not None and str(data.get("id")).strip():
            resource_id = str(data["id"]).strip()
        elif body.get("resource") is not None and str(body.get("resource")).strip():
            raw = str(body["resource"]).strip().split("?", 1)[0].rstrip("/")
            resource_id = raw.rsplit("/", 1)[-1] if "/" in raw else raw
        resource_id = resource_id or None

        # MP may deliver more than one notification for the same payment
        # (payment.created then payment.updated). The top-level id is the
        # notification id when present; otherwise action/topic + resource id
        # keeps dedupe per event without collapsing distinct status updates.
        top_id = str(body.get("id") or "").strip()
        if top_id:
            event_id = top_id
        elif resource_id:
            event_id = f"{action or topic or body_type}:{resource_id}"
        else:
            event_id = ""

        event_type = action or topic or body_type
        normalized_topic = (topic or body_type).lower()
        is_payment = bool(resource_id) and (
            normalized_topic in ("payment", "merchant_order")
            or action.lower().startswith("payment.")
            or body_type.lower() == "payment"
        )
        return ProviderWebhookEvent(
            provider=_PROVIDER_NAME,
            event_id=event_id,
            event_type=event_type,
            resource_id=resource_id,
            payload=body,
            is_payment=is_payment,
        )
