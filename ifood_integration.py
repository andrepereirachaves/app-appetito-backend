"""Centralized iFood Orders/Events adapter.

This module owns iFood HTTP details. Callers use its small client interface;
no frontend or other backend module talks to iFood directly.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import os
import threading
import time
from typing import Any

import httpx

logger = logging.getLogger(__name__)

BASE_URL = "https://merchant-api.ifood.com.br"


class IfoodError(RuntimeError):
    """Safe integration error; never includes response bodies or credentials."""


class IfoodClient:
    def __init__(self, *, http: Any = None, clock=time.time, sleeper=time.sleep):
        self._http = http or httpx.Client(timeout=10.0)
        self._clock = clock
        self._sleep = sleeper
        self._token: str | None = None
        self._token_expires = 0.0
        self._lock = threading.Lock()

    def _get_token(self, *, force: bool = False) -> str:
        with self._lock:
            if not force and self._token and self._clock() < self._token_expires - 300:
                return self._token
            client_id = os.environ.get("IFOOD_CLIENT_ID", "").strip()
            client_secret = os.environ.get("IFOOD_CLIENT_SECRET", "").strip()
            if not client_id or not client_secret:
                raise IfoodError("credentials_unavailable")
            try:
                response = self._http.post(
                    f"{BASE_URL}/authentication/v1.0/oauth/token",
                    data={
                        "grantType": "client_credentials",
                        "clientId": client_id,
                        "clientSecret": client_secret,
                    },
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                )
                response.raise_for_status()
                data = response.json()
                token = data["accessToken"]
                expires = int(data.get("expiresIn", 21600))
                if not token or expires <= 0:
                    raise ValueError("invalid token response")
            except Exception as exc:
                raise IfoodError("authentication_failed") from None
            self._token = str(token)
            self._token_expires = self._clock() + expires
            return self._token

    def _request(self, method: str, path: str, *, retry_auth: bool = True, **kwargs):
        request_headers = dict(kwargs.pop("headers", {}))
        for attempt in range(4):
            token = self._get_token()
            try:
                response = self._http.request(
                    method,
                    f"{BASE_URL}{path}",
                    headers={**request_headers, "Authorization": f"Bearer {token}"},
                    **kwargs,
                )
            except Exception:
                raise IfoodError("provider_unavailable") from None
            if response.status_code == 401 and retry_auth:
                self._get_token(force=True)
                return self._request(method, path, retry_auth=False,
                                     headers=request_headers, **kwargs)
            if response.status_code == 429 or response.status_code >= 500:
                if attempt < 3:
                    retry_after = response.headers.get("Retry-After", "")
                    try:
                        delay = min(8.0, max(0.0, float(retry_after)))
                    except ValueError:
                        delay = min(8.0, 0.5 * (2**attempt))
                    self._sleep(delay)
                    continue
            if response.status_code >= 400:
                raise IfoodError(f"provider_http_{response.status_code}")
            return response
        raise IfoodError("rate_limited")

    def poll_events(self, merchant_ids: list[str]) -> list[dict]:
        response = self._request(
            "GET", "/order/v1.0/orders:polling",
            headers={"x-polling-merchants": ",".join(merchant_ids)},
        )
        result = response.json()
        return result if isinstance(result, list) else result.get("events", [])

    def acknowledge(self, event_ids: list[str]) -> None:
        self._request("POST", "/order/v1.0/orders:acknowledgment",
                      json={"acknowledgedEventIds": event_ids})

    def get_order(self, order_id: str) -> dict:
        return self._request("GET", f"/order/v1.0/orders/{order_id}").json()

    def confirm(self, order_id: str) -> None:
        self._request("POST", f"/order/v1.0/orders/{order_id}/confirm")

    def cancellation_reasons(self, order_id: str) -> list[dict]:
        result = self._request(
            "GET", f"/order/v1.0/orders/{order_id}/cancellationReasons"
        ).json()
        return result if isinstance(result, list) else result.get("reasons", [])

    def cancel(self, order_id: str, reason_code: str) -> None:
        self._request("POST", f"/order/v1.0/orders/{order_id}/requestCancellation",
                      json={"reason": reason_code})

    def ready_to_pickup(self, order_id: str) -> None:
        self._request("POST", f"/order/v1.0/orders/{order_id}/readyToPickup")

    def dispatch(self, order_id: str) -> None:
        self._request("POST", f"/order/v1.0/orders/{order_id}/dispatch",
                      json={"deliveredBy": "MERCHANT"})


def verify_signature(raw: bytes, signature: str | None, secret: str | None = None) -> bool:
    key = (secret if secret is not None else os.environ.get("IFOOD_CLIENT_SECRET", ""))
    if not key or not signature:
        return False
    expected = hmac.new(key.encode(), raw, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature.strip().lower())


def amount(value: Any) -> float:
    """Read iFood money without guessing units or replacing missing values."""
    if isinstance(value, dict):
        value = value.get("value", value.get("amount"))
    if value is None:
        raise IfoodError("order_amount_missing")
    return float(value)


def event_id(event: dict) -> str:
    return str(event.get("id") or "").strip()


def event_type(event: dict) -> str:
    return str(event.get("fullCode") or event.get("code") or "unknown")[:120]


def event_order_id(event: dict) -> str:
    return str(event.get("orderId") or event.get("metadata", {}).get("orderId") or "").strip()


def event_merchant_id(event: dict) -> str:
    return str(event.get("merchantId") or event.get("metadata", {}).get("merchantId") or "").strip()


def _blocked_restaurant_ids(db) -> set[str]:
    """S8: suspenso além da tolerância não processa evento iFood."""
    try:
        from operating_rules import restaurant_blocked

        response = (db.from_("restaurants")
                    .select("id, subscription_status, subscription_past_due_since")
                    .execute())
        rows = getattr(response, "data", None) or []
        return {str(r["id"]) for r in rows
                if isinstance(r, dict) and r.get("id") and restaurant_blocked(db, r)}
    except Exception:
        return set()


def _settings(db) -> list[dict]:
    response = (db.from_("ifood_restaurant_settings")
                .select("restaurant_id, merchant_id, order_mode").execute())
    return getattr(response, "data", None) or []


def process_event(db, client: IfoodClient, event: dict, registration) -> str:
    """Persist one event effect once; returns processed/ignored/config_error."""
    merchant = event_merchant_id(event)
    setting = next((row for row in _settings(db) if row.get("merchant_id") == merchant), None)
    if setting and str(setting.get("order_mode") or "centralized").lower() != "centralized":
        # S7b: loja em modo local é comandada só pelo app local.
        # O núcleo não processa nem confirma evento dela.
        from external_events import mark_ignored
        mark_ignored(db, registration, restaurant_id=setting.get("restaurant_id"),
                     reason="local_mode_managed_by_local_app")
        return "ignored"
    if setting and str(setting.get("restaurant_id")) in _blocked_restaurant_ids(db):
        from external_events import mark_ignored
        mark_ignored(db, registration, restaurant_id=setting.get("restaurant_id"),
                     reason="subscription_suspended")
        return "ignored"
    if not setting:
        from external_events import mark_error
        mark_error(db, registration, "merchant_configuration_missing")
        return "config_error"
    restaurant_id = setting["restaurant_id"]
    code = event_type(event).upper()
    ext_order = event_order_id(event)
    if not ext_order:
        from external_events import mark_ignored
        mark_ignored(db, registration, restaurant_id=restaurant_id)
        return "ignored"
    try:
        if code in {"PLC", "PLACED", "ORDER_PLACED"}:
            order = client.get_order(ext_order)
            # Re-validate the merchant on the detailed order response.
            if str(order.get("merchant", {}).get("id") or order.get("merchantId") or "") != merchant:
                raise IfoodError("merchant_mismatch")
            existing = (db.from_("orders").select("id")
                        .eq("restaurant_id", restaurant_id)
                        .eq("external_order_id", ext_order).limit(1).execute())
            if not getattr(existing, "data", None):
                items = order.get("items") or []
                item_total = sum(
                    amount(i.get("totalPrice")) if i.get("totalPrice") is not None
                    else amount(i.get("unitPrice")) * int(i.get("quantity") or 1)
                    for i in items
                )
                total = amount(order.get("total", order.get("totalPrice")))
                subtotal = amount(order.get("subTotal", order.get("subtotal", total)))
                delivery = amount(order.get("deliveryFee", 0))
                discount = (
                    amount(order.get("benefits", {}).get("discount", 0))
                    if isinstance(order.get("benefits"), dict) else 0
                )
                payment = order.get("payments") or {}
                methods = payment.get("methods") or [] if isinstance(payment, dict) else []
                method = methods[0] if methods else {}
                payment_name = method.get("method") or method.get("type") or "ifood"
                card = method.get("card") or {}
                cash = method.get("cash") or {}
                change_for = method.get("cashChangeFor", cash.get("changeFor"))
                customer = order.get("customer") or {}
                order_data = {
                    "restaurant_id": restaurant_id,
                    "order_source": "ifood",
                    "external_order_id": ext_order,
                    "status": "new",
                    "type": "delivery" if order.get("delivery") else "pickup",
                    "payment_method": str(payment_name)[:80],
                    "subtotal": subtotal,
                    "delivery_fee": delivery,
                    "discount_amount": discount,
                    "total": total,
                    "customer_name": customer.get("name"),
                    "ifood_customer": customer,
                    "ifood_address": order.get("delivery", {}).get("deliveryAddress") if isinstance(order.get("delivery"), dict) else order.get("deliveryAddress"),
                    "ifood_payment": payment,
                    "ifood_card_brand": str(method.get("brand") or method.get("cardBrand") or card.get("brand") or "") or None,
                    "ifood_change_for": amount(change_for) if change_for is not None else None,
                    "ifood_delivery_by": str((order.get("delivery") or {}).get("deliveredBy") or order.get("deliveredBy") or "").upper() or None,
                    "ifood_payload": order,
                    "ifood_amounts_match": (
                        abs(item_total - subtotal) < 0.01
                        and abs(subtotal + delivery - discount - total) < 0.01
                    ),
                }
                inserted = db.from_("orders").insert(order_data).execute()
                rows = getattr(inserted, "data", None) or []
                if not rows:
                    raise IfoodError("order_insert_failed")
                local_id = rows[0]["id"]
                if items:
                    line_rows = []
                    for item in items:
                        quantity = int(item.get("quantity") or 1)
                        unit = amount(item.get("unitPrice", item.get("totalPrice")))
                        line = amount(item.get("totalPrice", unit * quantity))
                        line_rows.append({
                            "order_id": local_id, "product_id": None,
                            "product_name": str(item.get("name") or "Item iFood")[:200],
                            "quantity": quantity, "unit_price": unit,
                            "total_price": line, "notes": item.get("observations"),
                            "ifood_payload": item,
                        })
                    db.from_("order_items").insert(line_rows).execute()
        else:
            status_map = {
                "CAN": "cancelled", "CANCELLED": "cancelled", "CON": "completed",
                "CONCLUDED": "completed", "CFM": "preparing", "CONFIRMED": "preparing",
                "RTP": "ready", "READY_TO_PICKUP": "ready", "SPE": "ready",
                "DSP": "dispatched", "DISPATCHED": "dispatched",
            }
            local_status = status_map.get(code)
            if local_status:
                db.from_("orders").update({"status": local_status})\
                    .eq("restaurant_id", restaurant_id).eq("external_order_id", ext_order).execute()
        from external_events import mark_processed
        mark_processed(db, registration, restaurant_id=restaurant_id)
        return "processed"
    except Exception as exc:
        from external_events import mark_error
        mark_error(db, registration, type(exc).__name__, restaurant_id=restaurant_id)
        logger.warning("iFood event processing failed event=%s error=%s", event_id(event), type(exc).__name__)
        return "error"


def poll_once(db, client: IfoodClient) -> int:
    settings = _settings(db)
    # S7b: polling centralizado só das lojas centralizadas. Loja em
    # modo local nunca entra no x-polling-merchants, então o núcleo
    # não consome nem confirma (ack) eventos do aplicativo local.
    blocked = _blocked_restaurant_ids(db)
    merchants = sorted({
        row["merchant_id"] for row in settings
        if row.get("merchant_id")
        and str(row.get("order_mode") or "centralized").lower() == "centralized"
        and str(row.get("restaurant_id")) not in blocked
    })
    if not merchants:
        return 0
    events = client.poll_events(merchants)
    from external_events import register_event
    acknowledged = []
    for event in events:
        identifier = event_id(event)
        if not identifier:
            continue
        if event_merchant_id(event) not in merchants:
            # Evento de loja local/fora do polling: não registra, não
            # processa e NÃO confirma — fica para o app local.
            continue
        registration = register_event(
            db, provider="ifood", event_type=event_type(event),
            external_id=identifier, payload=event,
        )
        # Durable raw envelope before acknowledgment; errors remain visible and retryable.
        if registration.available:
            if not registration.duplicate:
                process_event(db, client, event, registration)
            acknowledged.append(identifier)
    if acknowledged:
        client.acknowledge(acknowledged)
    return len(events)


_worker_started = False
_worker_lock = threading.Lock()


def start_polling_worker() -> None:
    global _worker_started
    if os.environ.get("IFOOD_POLLING_ENABLED", "false").strip().lower() not in {"1", "true", "yes", "on"}:
        return
    with _worker_lock:
        if _worker_started:
            return
        _worker_started = True
    def run():
        from database import get_admin_db
        client = IfoodClient()
        while True:
            try:
                poll_once(get_admin_db(), client)
            except Exception as exc:
                # Polling failures never affect the API's own order intake.
                logger.warning("iFood polling unavailable error=%s", type(exc).__name__)
            time.sleep(30)
    threading.Thread(target=run, name="ifood-polling", daemon=True).start()
