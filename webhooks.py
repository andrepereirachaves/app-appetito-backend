"""Webhook signature verification and idempotency helpers.

Every provider webhook must be verified before being trusted and deduplicated
so retries from the provider do not double-apply side effects.  We never log
request bodies here — only provider/event ids.
"""

import hashlib
import hmac
import json
import logging
import os
from typing import Any

logger = logging.getLogger(__name__)


def _constant_time_equals(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


def _hash_sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _hmac_sha256_hex(secret: str, data: bytes) -> str:
    return hmac.new(secret.encode("utf-8"), data, hashlib.sha256).hexdigest()


# ---------------------------------------------------------------------------
# Signature verification (fail closed — a missing secret rejects the event)
# ---------------------------------------------------------------------------


def verify_meta_signature(payload: bytes, signature_header: str) -> bool:
    """Verify Meta (Facebook/Instagram) ``X-Hub-Signature-256`` header."""
    secret = os.environ.get("META_WEBHOOK_SECRET", "")
    if not secret:
        logger.warning("META_WEBHOOK_SECRET not set — rejecting Meta webhook")
        return False
    prefix = "sha256="
    if not signature_header.startswith(prefix):
        return False
    expected = signature_header[len(prefix):]
    return _constant_time_equals(expected, _hmac_sha256_hex(secret, payload))


def verify_telegram_signature(token_header: str) -> bool:
    """Verify Telegram ``X-Telegram-Bot-Api-Secret-Token`` header."""
    secret = os.environ.get("TELEGRAM_WEBHOOK_SECRET", "")
    if not secret:
        logger.warning("TELEGRAM_WEBHOOK_SECRET not set — rejecting Telegram webhook")
        return False
    return _constant_time_equals(token_header, secret)


def verify_whatsapp_signature(header_secret: str | None, query_secret: str | None) -> bool:
    """Verify WhatsApp provider webhook secret (Z-API / Evolution)."""
    secret = os.environ.get("WHATSAPP_WEBHOOK_SECRET", "")
    if not secret:
        logger.warning("WHATSAPP_WEBHOOK_SECRET not set — rejecting WhatsApp webhook")
        return False
    return bool(
        (header_secret and _constant_time_equals(header_secret, secret))
        or (query_secret and _constant_time_equals(query_secret, secret))
    )


def verify_ubereats_signature(query_secret: str | None) -> bool:
    """Verify Uber Eats webhook secret (passed as a query param)."""
    secret = os.environ.get("UBEREATS_WEBHOOK_SECRET", "")
    if not secret:
        logger.warning("UBEREATS_WEBHOOK_SECRET not set — rejecting Uber Eats webhook")
        return False
    return bool(query_secret and _constant_time_equals(query_secret, secret))


def verify_mercadopago_signature(
    payload: bytes,
    x_signature: str,
    x_request_id: str,
    data_id_query: str | None = None,
) -> bool:
    """Verify Mercado Pago webhook signature (official x-signature HMAC).

    Mercado Pago signs notifications with an ``x-signature`` header of the
    form ``ts=<unix-ts>,v1=<hex-hmac>``.  The signed manifest is::

        id:<data.id>;request-id:<x-request-id>;ts:<ts>;

    Per the official validator, ``data.id`` comes from the ``data.id``
    query parameter (the body ``data.id`` is only a fallback when the
    query parameter is absent), alphanumeric ids are lowercased before
    signing, and any missing part is left out of the manifest entirely.
    """
    secret = os.environ.get("MERCADO_PAGO_WEBHOOK_SECRET", "")
    if not secret:
        logger.warning("MERCADO_PAGO_WEBHOOK_SECRET not set — rejecting Mercado Pago webhook")
        return False
    parts: dict[str, str] = {}
    for piece in x_signature.split(","):
        if "=" in piece:
            k, _, v = piece.partition("=")
            parts[k.strip()] = v.strip()
    ts = parts.get("ts", "")
    v1 = parts.get("v1", "")
    if not (ts and v1):
        return False
    data_id = str(data_id_query or "").strip()
    if not data_id:
        try:
            body = json.loads(payload)
            data_id = str((body.get("data") or {}).get("id", "")).strip()
        except (ValueError, TypeError, AttributeError):
            data_id = ""
    if data_id.isalnum():
        data_id = data_id.lower()
    manifest = ""
    if data_id:
        manifest += f"id:{data_id};"
    if x_request_id:
        manifest += f"request-id:{x_request_id};"
    manifest += f"ts:{ts};"
    return _constant_time_equals(v1, _hmac_sha256_hex(secret, manifest.encode("utf-8")))


# ---------------------------------------------------------------------------
# Idempotency wrapper (external_events table — see external_events.py)
# ---------------------------------------------------------------------------


def _fallback_external_id(payload: bytes) -> str:
    return _hash_sha256(payload)


def extract_event_id(provider: str, body: Any) -> str:
    """Return a stable external event id for the provider, or '' if unknown."""
    if not isinstance(body, dict):
        return ""
    provider = (provider or "").strip().lower()
    if provider == "stripe":
        return str(body.get("id") or "")
    if provider in ("mercadopago", "mercado_pago"):
        data = body.get("data")
        if isinstance(data, dict):
            return str(data.get("id") or "")
        return ""
    if provider == "pix":
        data = body.get("data")
        if isinstance(data, dict) and data.get("id"):
            return str(data["id"])
        return str(body.get("pix_id") or body.get("id") or "")
    if provider == "fiscal":
        return str(body.get("id") or body.get("event_id") or "")
    if provider == "ifood":
        return str(
            body.get("id")
            or body.get("eventId")
            or body.get("orderId")
            or ""
        )
    if provider == "telegram":
        return str(body.get("update_id") or "")
    if provider == "whatsapp":
        # Z-API: messageId / message_id ; Evolution: data.key.id
        msg_id = body.get("messageId") or body.get("message_id") or body.get("id")
        if msg_id:
            return str(msg_id)
        data = body.get("data")
        if isinstance(data, dict):
            key = data.get("key")
            if isinstance(key, dict) and key.get("id"):
                return str(key["id"])
        return ""
    if provider in ("meta", "facebook", "instagram"):
        entries = body.get("entry") or []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            for ev in entry.get("messaging") or []:
                if isinstance(ev, dict) and ev.get("message", {}).get("mid"):
                    return str(ev["message"]["mid"])
        return ""
    if provider == "ubereats":
        return str(body.get("order_id") or body.get("id") or "")
    return ""


def extract_event_type(provider: str, body: Any) -> str:
    """Return the provider's event type/name for observability (not business logic)."""
    if not isinstance(body, dict):
        return ""
    provider = (provider or "").strip().lower()
    if provider == "stripe":
        return str(body.get("type") or "")
    if provider in ("mercadopago", "mercado_pago"):
        return str(body.get("action") or body.get("topic") or body.get("type") or "")
    if provider == "pix":
        return str(body.get("action") or body.get("event") or body.get("type") or "")
    if provider == "fiscal":
        return str(body.get("event") or body.get("type") or "")
    if provider == "ifood":
        return str(
            body.get("eventType")
            or body.get("type")
            or body.get("event")
            or ""
        )
    if provider == "telegram":
        for key in body:
            if key != "update_id":
                return str(key)
        return ""
    if provider == "whatsapp":
        return str(body.get("type") or body.get("event") or "message")
    if provider in ("meta", "facebook", "instagram"):
        return str(body.get("object") or "")
    if provider == "ubereats":
        return str(body.get("event") or body.get("event_type") or "")
    return str(body.get("type") or body.get("event") or "")


def dedupe(db, provider: str, payload: bytes, event_id: str) -> bool:
    """Compatibility wrapper over the single external_events layer.

    New webhook code calls ``external_events.register_event`` directly; this
    wrapper no longer reads the legacy ``webhook_events`` table.
    """
    from external_events import register_event

    body: Any
    try:
        body = json.loads(payload) if isinstance(payload, (bytes, bytearray)) else payload
    except (TypeError, ValueError):
        body = {}
    registration = register_event(
        db,
        provider=provider,
        event_type=extract_event_type(provider, body),
        external_id=event_id,
        payload=body,
    )
    return registration.duplicate
