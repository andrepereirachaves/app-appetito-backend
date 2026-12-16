"""Server-side helpers for order payment state.

Shared by the legacy payment endpoints and the OC-04 Pix charge service so
there is a single source of truth for what makes an order payable and for
marking it paid only after amount/currency checks.
"""

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

_CENT = Decimal("0.01")

# Legacy rows may have missing/empty payment_status.
_PAYABLE_PAYMENT_STATUSES = {None, "", "pending", "unpaid", "awaiting_payment"}
_NON_PAYABLE_ORDER_STATUSES = {"cancelled", "canceled", "completed", "delivered"}


def decimal_money(value) -> Decimal | None:
    """Parse a catalog/config/money value as Decimal reais, or None."""
    if value is None or isinstance(value, bool):
        return None
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    if not amount.is_finite():
        return None
    return amount.quantize(_CENT, rounding=ROUND_HALF_UP)


def order_total_cents(order: dict) -> int | None:
    total = decimal_money(order.get("total"))
    if total is None or total <= 0:
        return None
    return int((total * Decimal("100")).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def fetch_order(db, order_id: str) -> dict | None:
    if not order_id or len(str(order_id)) > 100:
        return None
    resp = (
        db.from_("orders")
        .select("id, restaurant_id, total, payment_status, status, deleted_at")
        .eq("id", order_id)
        .is_("deleted_at", "null")
        .limit(1)
        .execute()
    )
    return resp.data[0] if resp.data else None


def order_restaurant_id(db, order_id: str | None) -> str | None:
    """Resolve restaurant_id for observability without changing payment rules."""
    if not order_id:
        return None
    try:
        order = fetch_order(db, order_id)
    except Exception:
        return None
    return order.get("restaurant_id") if order else None


def is_payable_order(order: dict) -> bool:
    if order_total_cents(order) is None:
        return False
    if order.get("payment_status") not in _PAYABLE_PAYMENT_STATUSES:
        return False
    if str(order.get("status") or "").lower() in _NON_PAYABLE_ORDER_STATUSES:
        return False
    return True


def mark_order_paid_if_matches(
    db, order_id: str, amount_cents, currency: str | None
) -> str:
    """Mark an order paid only when amount and currency match the stored total.

    Returns one of: paid, already_paid, mismatch, not_payable, not_found.
    Signed webhook events that do not match are acknowledged by the caller
    with HTTP 200 so the provider does not retry a valid event forever;
    they never change the order.
    """
    order = fetch_order(db, order_id)
    if not order:
        return "not_found"
    if order.get("payment_status") == "paid":
        return "already_paid"
    if not is_payable_order(order):
        return "not_payable"
    try:
        received_cents = int(amount_cents)
    except (TypeError, ValueError):
        return "mismatch"
    if str(currency or "").lower() != "brl":
        return "mismatch"
    if received_cents != order_total_cents(order):
        return "mismatch"

    query = (
        db.from_("orders")
        .update({"payment_status": "paid", "status": "preparing"})
        .eq("id", order_id)
    )
    # Scope the transition to the status we just read, so a concurrent
    # cancellation/completion is not overwritten blindly.
    if order.get("status") is not None:
        query = query.eq("status", order["status"])
    query.execute()
    return "paid"
