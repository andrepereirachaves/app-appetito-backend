"""Pix charge service (OC-04) for the core backend.

Business rules implemented here:
- the charged amount always comes from the stored order total;
- one active (pending/creating) charge per order, enforced by the DB partial
  unique index and by this service;
- an expired charge has its own state and a new charge may be created;
- an order is marked paid only after provider confirmation AND an amount /
  currency match against the stored order total;
- refunds are full, idempotent, linked to the order and the original charge,
  and reflected in the order payment status.

The service receives the Supabase admin client from the router (so existing
tests can keep patching ``router.get_admin_db``) and talks to providers only
through ``payment_provider``. No provider payload, credential or customer
data is logged here; only reason codes and internal ids.
"""

from __future__ import annotations

import logging
import os
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import order_payments
import payment_provider
from payment_provider import PaymentProvider, PaymentProviderError, ProviderWebhookEvent

logger = logging.getLogger(__name__)

CHARGE_TABLE = "payment_charges"
REFUND_TABLE = "payment_refunds"

CHARGE_COLUMNS = (
    "id,order_id,restaurant_id,provider,external_id,status,amount_cents,"
    "currency,description,copy_paste_code,qr_code_base64,ticket_url,expires_at,"
    "paid_at,refunded_at,failure_reason,created_at,updated_at"
)
REFUND_COLUMNS = (
    "id,order_id,charge_id,restaurant_id,provider,external_id,status,"
    "amount_cents,currency,idempotency_key,failure_reason,created_at,"
    "updated_at,refunded_at"
)

DEFAULT_EXPIRATION_SECONDS = 900
MIN_EXPIRATION_SECONDS = 60
MAX_EXPIRATION_SECONDS = 24 * 3600
# A row stuck in ``creating`` for longer than this is considered abandoned
# (process crash) and may be retried by a new charge request.
_CREATING_STALE_AFTER = timedelta(minutes=2)
_ACTIVE_STATUSES = ("creating", "pending")


class PixPaymentError(Exception):
    """Domain error with a short, non-sensitive reason code."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class WebhookOutcome:
    kind: str  # processed | ignored
    reason: str | None
    restaurant_id: str | None


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _parse_iso(value: Any) -> datetime | None:
    if not value:
        return None
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _expiration_seconds() -> int:
    raw = os.environ.get("PIX_CHARGE_EXPIRATION_SECONDS", "").strip()
    try:
        value = int(raw) if raw else DEFAULT_EXPIRATION_SECONDS
    except (TypeError, ValueError):
        return DEFAULT_EXPIRATION_SECONDS
    return max(MIN_EXPIRATION_SECONDS, min(MAX_EXPIRATION_SECONDS, value))


def _expired(charge: dict, now: datetime) -> bool:
    expires_at = _parse_iso(charge.get("expires_at"))
    return expires_at is None or expires_at <= now


def _serialize_charge(row: dict) -> dict:
    """Project only public charge fields; no provider/order internals."""
    return {
        "charge_id": row.get("id"),
        "order_id": row.get("order_id"),
        "status": "pending" if row.get("status") == "creating" else row.get("status"),
        "amount_cents": row.get("amount_cents"),
        "currency": row.get("currency"),
        "copy_paste_code": row.get("copy_paste_code"),
        "qr_code_base64": row.get("qr_code_base64"),
        "ticket_url": row.get("ticket_url"),
        "expires_at": row.get("expires_at"),
        "paid_at": row.get("paid_at"),
        "refunded_at": row.get("refunded_at"),
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
    }


def _serialize_refund(row: dict) -> dict:
    return {
        "refund_id": row.get("id"),
        "charge_id": row.get("charge_id"),
        "order_id": row.get("order_id"),
        "status": row.get("status"),
        "amount_cents": row.get("amount_cents"),
        "currency": row.get("currency"),
        "created_at": row.get("created_at"),
        "refunded_at": row.get("refunded_at"),
    }


def _rows(response: Any) -> list[dict]:
    return list(getattr(response, "data", None) or [])


def _fetch_charge(db, charge_id: str) -> dict | None:
    resp = (
        db.from_(CHARGE_TABLE)
        .select(CHARGE_COLUMNS)
        .eq("id", charge_id)
        .limit(1)
        .execute()
    )
    rows = _rows(resp)
    return rows[0] if rows else None


def _fetch_latest_charge(db, order_id: str) -> dict | None:
    resp = (
        db.from_(CHARGE_TABLE)
        .select(CHARGE_COLUMNS)
        .eq("order_id", order_id)
        .order("created_at", desc=True)
        .limit(1)
        .execute()
    )
    rows = _rows(resp)
    return rows[0] if rows else None


def _fetch_active_charge(db, order_id: str) -> dict | None:
    resp = (
        db.from_(CHARGE_TABLE)
        .select(CHARGE_COLUMNS)
        .eq("order_id", order_id)
        .in_("status", list(_ACTIVE_STATUSES))
        .order("created_at", desc=True)
        .limit(1)
        .execute()
    )
    rows = _rows(resp)
    return rows[0] if rows else None


def _fetch_charge_by_external_id(db, provider: str, external_id: str) -> dict | None:
    resp = (
        db.from_(CHARGE_TABLE)
        .select(CHARGE_COLUMNS)
        .eq("provider", provider)
        .eq("external_id", external_id)
        .limit(1)
        .execute()
    )
    rows = _rows(resp)
    return rows[0] if rows else None


def _fetch_refund_by_charge(db, charge_id: str) -> dict | None:
    resp = (
        db.from_(REFUND_TABLE)
        .select(REFUND_COLUMNS)
        .eq("charge_id", charge_id)
        .limit(1)
        .execute()
    )
    rows = _rows(resp)
    return rows[0] if rows else None


def _update_charge(db, charge: dict, data: dict, now: datetime) -> dict:
    payload = dict(data)
    payload["updated_at"] = _iso(now)
    resp = db.from_(CHARGE_TABLE).update(payload).eq("id", charge["id"]).execute()
    rows = _rows(resp)
    updated = rows[0] if rows else {**charge, **payload}
    # Fake clients may return a partial row; merge to keep all known fields.
    return {**charge, **updated}


def _update_refund(db, refund: dict, data: dict, now: datetime) -> dict:
    payload = dict(data)
    payload["updated_at"] = _iso(now)
    resp = db.from_(REFUND_TABLE).update(payload).eq("id", refund["id"]).execute()
    rows = _rows(resp)
    updated = rows[0] if rows else {**refund, **payload}
    return {**refund, **updated}


def _not_payable_reason(order: dict) -> str:
    payment_status = str(order.get("payment_status") or "").strip().lower()
    if payment_status == "paid":
        return "already_paid"
    if payment_status == "refunded":
        return "refunded"
    if str(order.get("status") or "").lower() in ("cancelled", "canceled"):
        return "cancelled"
    if str(order.get("status") or "").lower() in ("completed", "delivered"):
        return "completed"
    if order_payments.order_total_cents(order) is None:
        return "invalid_total"
    return "not_payable"


def _divergence_reason(order: dict, charge: dict, remote) -> str | None:
    """Return a reason when provider amount/currency do not match storage."""
    if str(remote.currency or "").strip().upper() != "BRL":
        return "currency_mismatch"
    try:
        received_cents = int(remote.amount_cents)
    except (TypeError, ValueError):
        return "amount_mismatch"
    stored_total = order_payments.order_total_cents(order)
    if stored_total is None or received_cents != stored_total:
        return "amount_mismatch"
    try:
        charge_cents = int(charge.get("amount_cents"))
    except (TypeError, ValueError):
        return "charge_amount_mismatch"
    if received_cents != charge_cents:
        return "charge_amount_mismatch"
    if str(charge.get("currency") or "BRL").strip().upper() != "BRL":
        return "currency_mismatch"
    return None


def _evaluate_remote_charge(
    db,
    order: dict,
    charge: dict,
    remote,
    now: datetime,
    *,
    source: str,
) -> tuple[dict, str, str | None]:
    """Reconcile a provider charge with local storage.

    Returns ``(updated_charge, outcome, reason)`` where outcome is
    ``processed`` or ``ignored``. The order is only marked paid after a
    provider-confirmed paid status and amount/currency match.
    """
    if remote.status == "paid":
        reason = _divergence_reason(order, charge, remote)
        if reason:
            updated = _update_charge(
                db,
                charge,
                {"status": "failed", "failure_reason": reason},
                now,
            )
            logger.warning(
                "pix payment divergence source=%s order_id=%s charge_id=%s reason=%s",
                source,
                order.get("id"),
                charge.get("id"),
                reason,
            )
            return updated, "ignored", reason

        outcome = order_payments.mark_order_paid_if_matches(
            db, order["id"], remote.amount_cents, remote.currency
        )
        if outcome in ("paid", "already_paid"):
            updated = _update_charge(
                db,
                charge,
                {
                    "status": "paid",
                    "paid_at": charge.get("paid_at") or _iso(now),
                    "failure_reason": None,
                },
                now,
            )
            if outcome == "paid":
                logger.info(
                    "pix payment confirmed source=%s order_id=%s charge_id=%s",
                    source,
                    order.get("id"),
                    charge.get("id"),
                )
            return updated, "processed", None

        reason = {
            "not_payable": "order_not_payable",
            "not_found": "order_not_found",
        }.get(outcome, "amount_or_currency_mismatch")
        updated = _update_charge(
            db,
            charge,
            {"status": "failed", "failure_reason": reason},
            now,
        )
        logger.warning(
            "pix payment not applied source=%s order_id=%s charge_id=%s reason=%s",
            source,
            order.get("id"),
            charge.get("id"),
            reason,
        )
        return updated, "ignored", reason

    if remote.status == "pending":
        # A pending notification is not a payment confirmation. Keep the
        # charge pending (or creating) and record the reason in the event.
        return charge, "ignored", "payment_not_approved"

    if remote.status in ("expired", "cancelled", "failed"):
        reason = f"payment_{remote.status}"
        updated = _update_charge(
            db,
            charge,
            {"status": remote.status, "failure_reason": reason},
            now,
        )
        logger.info(
            "pix payment status updated source=%s order_id=%s charge_id=%s status=%s",
            source,
            order.get("id"),
            charge.get("id"),
            remote.status,
        )
        return updated, "ignored", reason

    if remote.status == "refunded":
        # Refunds must go through the logged refund operation. Never mark
        # an order paid from a refunded notification.
        updated = _update_charge(
            db,
            charge,
            {"status": "refunded", "refunded_at": charge.get("refunded_at") or _iso(now)},
            now,
        )
        return updated, "ignored", "payment_refunded"

    return charge, "ignored", "payment_not_approved"


async def create_pix_charge(
    db,
    order_id: str,
    *,
    restaurant_id: str | None = None,
) -> dict:
    """Create (or return the active) Pix charge for an existing order."""
    order = order_payments.fetch_order(db, order_id)
    if not order:
        raise PixPaymentError("order_not_found")

    if restaurant_id and str(restaurant_id) != str(order.get("restaurant_id")):
        # The order is authoritative; a caller-provided restaurant context
        # is never trusted to change the charge owner.
        logger.warning(
            "pix charge denied reason=restaurant_mismatch order_id=%s", order_id
        )
        raise PixPaymentError("order_not_payable")

    if not order_payments.is_payable_order(order):
        logger.info(
            "pix charge denied reason=%s order_id=%s",
            _not_payable_reason(order),
            order_id,
        )
        raise PixPaymentError("order_not_payable")

    amount_cents = order_payments.order_total_cents(order)
    if amount_cents is None:
        logger.warning("pix charge denied reason=invalid_total order_id=%s", order_id)
        raise PixPaymentError("order_not_payable")

    now = _utc_now()
    active = _fetch_active_charge(db, order_id)
    if active:
        if active.get("status") == "pending":
            if _expired(active, now):
                _update_charge(
                    db,
                    active,
                    {"status": "expired", "failure_reason": "expired"},
                    now,
                )
            else:
                return _serialize_charge(active)
        elif active.get("status") == "creating":
            created_at = _parse_iso(active.get("created_at"))
            if created_at and now - created_at < _CREATING_STALE_AFTER:
                raise PixPaymentError("charge_in_progress")
            _update_charge(
                db,
                active,
                {"status": "failed", "failure_reason": "creation_timeout"},
                now,
            )

    try:
        provider = payment_provider.get_payment_provider()
    except PaymentProviderError:
        raise
    except Exception as exc:
        logger.error("pix provider setup failed error=%s", type(exc).__name__)
        raise PaymentProviderError("provider_not_configured") from None

    expiration_seconds = _expiration_seconds()
    expires_at = now + timedelta(seconds=expiration_seconds)
    charge_id = str(uuid.uuid4())
    created_at = _iso(now)
    row = {
        "id": charge_id,
        "order_id": order_id,
        "restaurant_id": order.get("restaurant_id"),
        "provider": provider.name,
        "external_id": None,
        "status": "creating",
        "amount_cents": amount_cents,
        "currency": "BRL",
        "description": "Pedido Appetito",
        "copy_paste_code": None,
        "qr_code_base64": None,
        "ticket_url": None,
        "expires_at": _iso(expires_at),
        "paid_at": None,
        "refunded_at": None,
        "failure_reason": None,
        "created_at": created_at,
        "updated_at": created_at,
    }

    try:
        db.from_(CHARGE_TABLE).insert(row).execute()
    except Exception as exc:
        # A concurrent request may have inserted the active charge first
        # (partial unique index). Return it instead of creating a duplicate.
        try:
            concurrent = _fetch_active_charge(db, order_id)
        except Exception:
            concurrent = None
        if concurrent and concurrent.get("status") == "pending":
            return _serialize_charge(concurrent)
        if concurrent and concurrent.get("status") == "creating":
            raise PixPaymentError("charge_in_progress") from None
        logger.error(
            "pix charge insert failed order_id=%s error=%s",
            order_id,
            type(exc).__name__,
        )
        raise PixPaymentError("storage_error") from None

    try:
        remote = await provider.create_pix_charge(
            order_id=order_id,
            restaurant_id=str(order.get("restaurant_id") or ""),
            amount_cents=amount_cents,
            currency="BRL",
            description=row["description"],
            expires_at=row["expires_at"],
            idempotency_key=f"pix-charge-{charge_id}",
        )
        if (
            not remote.external_id
            or int(remote.amount_cents) != amount_cents
            or str(remote.currency or "").strip().upper() != "BRL"
            or (
                remote.order_reference
                and str(remote.order_reference) != str(order_id)
            )
        ):
            raise PaymentProviderError("provider_response_mismatch")
        if remote.status in ("cancelled", "failed", "expired"):
            raise PaymentProviderError("charge_not_created")

        update = {
            "external_id": remote.external_id,
            # A newly created Pix charge is pending until the provider
            # confirms payment through webhook/status query. We never mark
            # the order paid from the creation response.
            "status": "pending",
            "amount_cents": amount_cents,
            "currency": "BRL",
            "copy_paste_code": remote.copy_paste_code,
            "qr_code_base64": remote.qr_code_base64,
            "ticket_url": remote.ticket_url,
            "expires_at": remote.expires_at or row["expires_at"],
        }
        updated = _update_charge(db, row, update, _utc_now())
        return _serialize_charge(updated)
    except PixPaymentError:
        raise
    except PaymentProviderError as exc:
        _update_charge(
            db,
            row,
            {"status": "failed", "failure_reason": exc.code},
            _utc_now(),
        )
        logger.warning(
            "pix charge provider failed order_id=%s charge_id=%s error=%s",
            order_id,
            charge_id,
            getattr(exc, "code", "provider_error"),
        )
        raise
    except Exception as exc:
        _update_charge(
            db,
            row,
            {"status": "failed", "failure_reason": "provider_error"},
            _utc_now(),
        )
        logger.warning(
            "pix charge provider failed order_id=%s charge_id=%s error=%s",
            order_id,
            charge_id,
            type(exc).__name__,
        )
        raise PaymentProviderError("provider_error") from None


async def get_pix_status(db, order_id: str) -> dict:
    """Return the latest charge for an order, reconciling with the provider.

    This is the fallback when the webhook is delayed. It only returns charge
    fields (the route already required the order tracking token).
    """
    order = order_payments.fetch_order(db, order_id)
    if not order:
        raise PixPaymentError("order_not_found")
    charge = _fetch_latest_charge(db, order_id)
    if not charge:
        raise PixPaymentError("charge_not_found")

    now = _utc_now()
    if charge.get("status") == "pending":
        if _expired(charge, now):
            charge = _update_charge(
                db,
                charge,
                {"status": "expired", "failure_reason": "expired"},
                now,
            )
        elif charge.get("external_id"):
            try:
                provider = payment_provider.get_payment_provider()
                remote = await provider.get_charge(str(charge["external_id"]))
                charge, _outcome, _reason = _evaluate_remote_charge(
                    db, order, charge, remote, now, source="status"
                )
            except Exception as exc:
                # Local state remains available when the provider is down.
                code = getattr(exc, "code", type(exc).__name__)
                logger.warning(
                    "pix status provider query failed order_id=%s charge_id=%s error=%s",
                    order_id,
                    charge.get("id"),
                    code,
                )

    return _serialize_charge(charge)


async def process_payment_webhook(
    db,
    provider: PaymentProvider,
    event: ProviderWebhookEvent,
) -> WebhookOutcome:
    """Idempotently process a verified Pix payment webhook."""
    if not event.is_payment or not event.resource_id:
        return WebhookOutcome("ignored", "unsupported_event", None)

    now = _utc_now()
    charge = _fetch_charge_by_external_id(db, provider.name, event.resource_id)

    if charge:
        order = order_payments.fetch_order(db, charge.get("order_id"))
        restaurant_id = charge.get("restaurant_id") or (
            order.get("restaurant_id") if order else None
        )
        if not order:
            logger.warning(
                "pix webhook order not found charge_id=%s", charge.get("id")
            )
            return WebhookOutcome("ignored", "order_not_found", restaurant_id)
        if charge.get("status") == "refunded":
            return WebhookOutcome("ignored", "payment_refunded", restaurant_id)
        if (
            charge.get("status") == "paid"
            and order.get("payment_status") == "paid"
        ):
            # Another notification for an already settled charge: no
            # provider call and no duplicate side effect.
            return WebhookOutcome("processed", None, restaurant_id)

        try:
            remote = await provider.get_charge(event.resource_id)
        except PaymentProviderError:
            raise
        except Exception as exc:
            logger.warning(
                "pix webhook provider query failed order_id=%s charge_id=%s error=%s",
                order.get("id"),
                charge.get("id"),
                type(exc).__name__,
            )
            raise PaymentProviderError("provider_query_failed") from None

        _updated, outcome, reason = _evaluate_remote_charge(
            db, order, charge, remote, now, source="webhook"
        )
        if outcome == "processed":
            return WebhookOutcome("processed", None, restaurant_id)
        return WebhookOutcome("ignored", reason or "payment_not_approved", restaurant_id)

    # Backwards compatibility with the legacy Mercado Pago Preference flow:
    # no local charge row exists, so the signed provider confirmation plus
    # external_reference/amount/currency checks remain the source of truth.
    try:
        remote = await provider.get_charge(event.resource_id)
    except PaymentProviderError:
        raise
    except Exception as exc:
        logger.warning(
            "pix webhook provider query failed charge_external_id=%s error=%s",
            event.resource_id,
            type(exc).__name__,
        )
        raise PaymentProviderError("provider_query_failed") from None

    if remote.status != "paid":
        return WebhookOutcome("ignored", "payment_not_approved", None)

    order_id = remote.order_reference
    if not order_id:
        return WebhookOutcome("ignored", "order_reference_missing", None)
    order = order_payments.fetch_order(db, order_id)
    if not order:
        return WebhookOutcome("ignored", "order_not_found", None)
    restaurant_id = order.get("restaurant_id")

    if str(remote.currency or "").strip().upper() != "BRL":
        reason = "currency_mismatch"
    else:
        stored_total = order_payments.order_total_cents(order)
        try:
            received_cents = int(remote.amount_cents)
        except (TypeError, ValueError):
            received_cents = None
        reason = (
            "amount_mismatch"
            if stored_total is None or received_cents != stored_total
            else None
        )
    if reason:
        logger.warning(
            "pix webhook payment not applied order_id=%s reason=%s", order_id, reason
        )
        return WebhookOutcome("ignored", reason, restaurant_id)

    outcome = order_payments.mark_order_paid_if_matches(
        db, order_id, remote.amount_cents, remote.currency
    )
    if outcome in ("paid", "already_paid"):
        if outcome == "paid":
            logger.info("Mercado Pago payment approved for order %s", order_id)
        return WebhookOutcome("processed", None, restaurant_id)

    reason = {
        "not_payable": "order_not_payable",
        "not_found": "order_not_found",
    }.get(outcome, "amount_or_currency_mismatch")
    logger.warning(
        "pix webhook payment not applied order_id=%s reason=%s", order_id, reason
    )
    return WebhookOutcome("ignored", reason, restaurant_id)


async def refund_pix_charge(
    db,
    charge_id: str,
    *,
    actor_restaurant_id: str | None = None,
    allow_any_restaurant: bool = False,
) -> dict:
    """Fully refund a paid charge, idempotently.

    Only full refunds exist in this task: the amount always comes from the
    stored original charge, never from the caller.
    """
    charge = _fetch_charge(db, charge_id)
    if not charge:
        raise PixPaymentError("charge_not_found")
    if not allow_any_restaurant:
        if (
            not actor_restaurant_id
            or str(actor_restaurant_id) != str(charge.get("restaurant_id"))
        ):
            logger.warning(
                "pix refund denied reason=restaurant_mismatch charge_id=%s",
                charge_id,
            )
            raise PixPaymentError("charge_not_found")

    existing_refund = _fetch_refund_by_charge(db, charge_id)
    if existing_refund and existing_refund.get("status") == "refunded":
        return _serialize_refund(existing_refund)

    order = order_payments.fetch_order(db, charge.get("order_id"))
    if not order:
        raise PixPaymentError("order_not_found")
    if charge.get("status") != "paid":
        raise PixPaymentError("charge_not_refundable")
    if str(order.get("payment_status") or "").lower() != "paid":
        raise PixPaymentError("charge_not_refundable")

    external_id = str(charge.get("external_id") or "").strip()
    if not external_id:
        raise PixPaymentError("charge_not_refundable")

    try:
        provider = payment_provider.get_payment_provider()
    except PaymentProviderError:
        raise
    except Exception as exc:
        logger.error("pix refund provider setup failed error=%s", type(exc).__name__)
        raise PaymentProviderError("provider_not_configured") from None

    now = _utc_now()
    refund = existing_refund
    if not refund:
        refund_id = str(uuid.uuid4())
        created_at = _iso(now)
        refund = {
            "id": refund_id,
            "order_id": charge.get("order_id"),
            "charge_id": charge_id,
            "restaurant_id": charge.get("restaurant_id"),
            "provider": charge.get("provider") or provider.name,
            "external_id": None,
            "status": "pending",
            "amount_cents": int(charge.get("amount_cents") or 0),
            "currency": "BRL",
            "idempotency_key": f"pix-refund-{refund_id}",
            "created_at": created_at,
            "updated_at": created_at,
            "refunded_at": None,
        }
        try:
            db.from_(REFUND_TABLE).insert(refund).execute()
        except Exception as exc:
            logger.error(
                "pix refund insert failed charge_id=%s error=%s",
                charge_id,
                type(exc).__name__,
            )
            raise PixPaymentError("storage_error") from None

    amount_cents = int(charge.get("amount_cents") or 0)
    if amount_cents <= 0:
        raise PixPaymentError("charge_not_refundable")

    try:
        remote = await provider.refund_charge(
            external_id=external_id,
            amount_cents=amount_cents,
            currency="BRL",
            idempotency_key=refund.get("idempotency_key"),
        )
        if int(remote.amount_cents) != amount_cents or str(
            remote.currency or ""
        ).strip().upper() != "BRL":
            raise PaymentProviderError("refund_response_mismatch")
    except PaymentProviderError as exc:
        _update_refund(
            db,
            refund,
            {"status": "failed", "failure_reason": exc.code},
            _utc_now(),
        )
        logger.warning(
            "pix refund provider failed charge_id=%s refund_id=%s error=%s",
            charge_id,
            refund.get("id"),
            getattr(exc, "code", "provider_error"),
        )
        raise
    except Exception as exc:
        _update_refund(
            db,
            refund,
            {"status": "failed", "failure_reason": "provider_error"},
            _utc_now(),
        )
        logger.warning(
            "pix refund provider failed charge_id=%s refund_id=%s error=%s",
            charge_id,
            refund.get("id"),
            type(exc).__name__,
        )
        raise PaymentProviderError("provider_error") from None

    if remote.status == "refunded":
        refunded_at = _iso(now)
        updated_refund = _update_refund(
            db,
            refund,
            {
                "status": "refunded",
                "external_id": remote.external_id,
                "refunded_at": refunded_at,
                "failure_reason": None,
            },
            now,
        )
        _update_charge(
            db,
            charge,
            {"status": "refunded", "refunded_at": refunded_at},
            now,
        )
        db.from_("orders").update({"payment_status": "refunded"}).eq(
            "id", charge.get("order_id")
        ).eq("payment_status", "paid").execute()
        logger.info(
            "pix charge refunded order_id=%s charge_id=%s refund_id=%s",
            charge.get("order_id"),
            charge_id,
            refund.get("id"),
        )
        return _serialize_refund(updated_refund)

    if remote.status == "pending":
        updated_refund = _update_refund(
            db,
            refund,
            {"status": "pending", "external_id": remote.external_id},
            now,
        )
        logger.info(
            "pix refund pending order_id=%s charge_id=%s refund_id=%s",
            charge.get("order_id"),
            charge_id,
            refund.get("id"),
        )
        return _serialize_refund(updated_refund)

    _update_refund(
        db,
        refund,
        {"status": "failed", "failure_reason": "refund_failed"},
        now,
    )
    logger.warning(
        "pix refund rejected charge_id=%s refund_id=%s", charge_id, refund.get("id")
    )
    raise PaymentProviderError("refund_failed")
