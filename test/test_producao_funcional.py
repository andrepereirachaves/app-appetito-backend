"""Produção funcional (22/12/2026): defeitos do BDD + assinatura Stripe/Pix.

Tudo mockado: nenhum teste chama Stripe, Supabase ou iFood de verdade.
Pix da assinatura em conta BR é mensal avulso (sem Pix Automático);
cartão/boleto é recorrente. Ver docs/assinatura-stripe-pix.md.
"""
import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import stripe_subscriptions as billing
from external_events import register_event


class Response:
    def __init__(self, data):
        self.data = data


class Query:
    def __init__(self, db, table):
        self.db, self.table = db, table
        self.filters, self.action, self.payload = [], "select", None
        self.limit_value = None

    def select(self, *a, **k):
        return self

    def eq(self, key, value):
        self.filters.append(lambda r, k=key, v=value: r.get(k) == v)
        return self

    def is_(self, key, value):
        if value == "null":
            self.filters.append(lambda r, k=key: r.get(k) is None)
        return self

    def in_(self, key, values):
        allowed = set(values)
        self.filters.append(lambda r, k=key, a=allowed: r.get(k) in a)
        return self

    def lt(self, key, value):
        self.filters.append(lambda r, k=key, v=value: (r.get(k) or "") < v)
        return self

    def order(self, *a, **k):
        return self

    def limit(self, value):
        self.limit_value = value
        return self

    def insert(self, payload):
        self.action, self.payload = "insert", payload
        return self

    def update(self, payload):
        self.action, self.payload = "update", payload
        return self

    def upsert(self, payload, on_conflict="id", **k):
        self.action, self.payload, self.conflict = "upsert", payload, on_conflict
        return self

    def delete(self):
        self.action = "delete"
        return self

    def _matching(self):
        rows = self.db.tables.setdefault(self.table, [])
        return [r for r in rows if all(c(r) for c in self.filters)]

    def execute(self):
        rows = self._matching()
        if self.action == "insert":
            batch = self.payload if isinstance(self.payload, list) else [self.payload]
            created = []
            for item in batch:
                if self.table == "external_events" and any(
                    r.get("provedor") == item.get("provedor")
                    and r.get("identificador_externo") == item.get("identificador_externo")
                    for r in self.db.tables[self.table]
                ):
                    raise RuntimeError("unique external event")
                row = {"id": f"{self.table}-{len(self.db.tables[self.table]) + 1}",
                       **deepcopy(item)}
                self.db.tables[self.table].append(row)
                created.append(deepcopy(row))
            return Response(created)
        if self.action == "upsert":
            keys = self.conflict.split(",")
            found = next(
                (r for r in self.db.tables.setdefault(self.table, [])
                 if all(r.get(k) == self.payload.get(k) for k in keys)),
                None,
            )
            if found:
                found.update(deepcopy(self.payload))
                return Response([deepcopy(found)])
            row = {"id": f"{self.table}-{len(self.db.tables[self.table]) + 1}",
                   **deepcopy(self.payload)}
            self.db.tables[self.table].append(row)
            return Response([deepcopy(row)])
        if self.action == "update":
            for row in rows:
                row.update(deepcopy(self.payload))
            return Response([deepcopy(r) for r in rows])
        if self.action == "delete":
            doomed = {id(r) for r in rows}
            self.db.tables[self.table] = [
                r for r in self.db.tables[self.table] if id(r) not in doomed
            ]
            return Response([])
        if self.limit_value is not None:
            rows = rows[: self.limit_value]
        return Response([deepcopy(r) for r in rows])


class FakeDB:
    def __init__(self, tables=None):
        self.tables = deepcopy(tables or {})

    def from_(self, table):
        return Query(self, table)


# ---------------------------------------------------------------- auth

class AuthError(Exception):
    def __init__(self, message, code=None, status=None):
        super().__init__(message)
        self.message, self.code, self.status = message, code, status


def auth_client_raising(exc):
    def sign_up(_credentials):
        raise exc

    return SimpleNamespace(auth=SimpleNamespace(sign_up=sign_up))


@pytest.mark.parametrize("password", ["12345678", "password", "senha123", "11111111"])
def test_register_rejects_weak_password(client, password):
    with patch("auth_router.get_auth_client", return_value=auth_client_raising(AssertionError)):
        res = client.post("/auth/register",
                          json={"email": "novo@teste.local", "password": password})
    assert res.status_code == 422


def test_register_invalid_email_422(client):
    res = client.post("/auth/register",
                      json={"email": "sem-arroba", "password": "senha-forte-1"})
    assert res.status_code == 422


def test_register_email_rate_limit_is_honest_429_not_masked(client):
    exc = AuthError("email rate limit exceeded", code="over_email_send_rate_limit", status=429)
    with patch("auth_router.get_auth_client", return_value=auth_client_raising(exc)):
        res = client.post("/auth/register",
                          json={"email": "novo@teste.local", "password": "senha-forte-1"})
    assert res.status_code == 429
    assert res.json()["detail"]["code"] == "register_rate_limited"


def test_register_auth_outage_is_503_not_confirmation_pending(client):
    exc = AuthError("upstream unavailable", status=503)
    with patch("auth_router.get_auth_client", return_value=auth_client_raising(exc)):
        res = client.post("/auth/register",
                          json={"email": "novo@teste.local", "password": "senha-forte-1"})
    assert res.status_code == 503
    assert "confirmation_pending" not in res.text


def test_logout_without_token_401(client):
    assert client.post("/auth/logout").status_code == 401


def _identity():
    return {"id": "user-1", "email": "dono@teste.local",
            "restaurant_id": None, "role": None}


@pytest.mark.parametrize("body", [
    {},
    {"name": "Loja", "document": "123", "phone": "123"},
    {"name": "Loja", "document": "11222333000182"},  # CNPJ dígito errado
    {"name": "Loja", "phone": "123"},
    {"name": "Loja", "cep": "123", "state": "XX"},
])
def test_onboarding_invalid_document_phone_422(client, body):
    async def fake_user():
        return _identity()

    from main import app
    from auth_router import require_user
    app.dependency_overrides[require_user] = fake_user
    try:
        res = client.post("/auth/onboarding", json=body,
                          headers={"Authorization": "Bearer x"})
    finally:
        app.dependency_overrides = {}
    assert res.status_code == 422


# ---------------------------------------------------------------- pedido

def order_tables(**restaurant_overrides):
    restaurant = {
        "id": "rest-1", "name": "Casa Um", "slug": "casa-um", "active": True,
        "deleted_at": None, "config_json": {"delivery_fee": 5},
        "subscription_status": "active", "subscription_past_due_since": None,
    }
    restaurant.update(restaurant_overrides)
    return {
        "restaurants": [restaurant],
        "products": [{"id": "prod-1", "restaurant_id": "rest-1", "name": "Burger",
                      "price": 30, "promotional_price": None, "active": True,
                      "deleted_at": None}],
        "product_option_groups": [{"id": "group-1", "product_id": "prod-1",
                                   "name": "Extras", "min_selections": 0,
                                   "max_selections": 3}],
        "product_options": [{"id": "opt-1", "group_id": "group-1",
                             "name": "Queijo", "price_addition": 4}],
        "menu_item_sizes": [{"id": "size-g", "product_id": "prod-1",
                             "size_name": "Grande", "price": 40, "max_flavors": None}],
        "tables": [], "customers": [], "orders": [], "order_items": [],
        "coupons": [{"id": "coupon-1", "code": "DEZ", "restaurant_id": "rest-1",
                     "active": True, "expires_at": None, "max_uses": 1,
                     "current_uses": 0, "min_order_value": 0,
                     "discount_type": "percentage", "discount_value": 10,
                     "deleted_at": None}],
        "categories": [],
    }


def delivery_payload(**overrides):
    data = {
        "restaurant_slug": "casa-um",
        "customer_name": "Maria",
        "customer_phone": "(98) 99999-0000",
        "type": "delivery",
        "payment_method": "money",  # formato real do cardápio
        "change_for": 100,
        "delivery_address": "Rua A, 10",
        "delivery_neighborhood": "Centro",
        "delivery_city": "São Luís",
        "delivery_zip_code": "65000-000",
        "delivery_complement": "Apto 2",
        "items": [{
            "product_id": "prod-1", "quantity": 1,
            "size_id": "size-g",
            # formato real do cardápio: {group_id: [opções]}
            "options": {"group-1": [{"id": "opt-1", "name": "Queijo",
                                     "price_addition": 999}]},
        }],
    }
    data.update(overrides)
    return data


def test_delivery_cash_order_keeps_address_change_options_size(client):
    db = FakeDB(order_tables())
    with patch("router.get_admin_db", return_value=db):
        res = client.post("/orders/create", json=delivery_payload())
    assert res.status_code == 200, res.text
    order = db.tables["orders"][0]
    assert order["payment_method"] == "cash"
    assert order["delivery_address"] == "Rua A, 10"
    assert order["delivery_neighborhood"] == "Centro"
    assert order["delivery_city"] == "São Luís"
    assert order["delivery_zipcode"] == "65000000"
    assert order["delivery_complement"] == "Apto 2"
    assert order["change_for"] == 100.0
    assert "Troco para: R$ 100.00" in order["notes"]
    # tamanho 40 + acompanhamento 4 (preço do catálogo, não 999) + taxa 5
    assert order["total"] == 49.0
    item = db.tables["order_items"][0]
    assert item["options"]["size_id"] == "size-g"
    assert item["options"]["option_ids"] == ["opt-1"]


def test_delivery_without_address_or_customer_422(client):
    db = FakeDB(order_tables())
    with patch("router.get_admin_db", return_value=db):
        assert client.post("/orders/create", json=delivery_payload(
            delivery_address="")).status_code == 422
        assert client.post("/orders/create", json=delivery_payload(
            customer_name="", customer_phone="")).status_code == 422
        assert client.post("/orders/create", json=delivery_payload(
            customer_phone="123")).status_code == 422
    assert db.tables["orders"] == []


def test_change_for_below_total_rejected(client):
    db = FakeDB(order_tables())
    with patch("router.get_admin_db", return_value=db):
        res = client.post("/orders/create", json=delivery_payload(change_for=10))
    assert res.status_code == 400
    assert db.tables["orders"] == []


def test_coupon_use_is_consumed_and_exhausts(client):
    db = FakeDB(order_tables())
    payload = delivery_payload(coupon_code="DEZ", change_for=None,
                               payment_method="pix")
    with patch("router.get_admin_db", return_value=db):
        first = client.post("/orders/create", json=payload)
        assert first.status_code == 200, first.text
        assert db.tables["coupons"][0]["current_uses"] == 1
        second = client.post("/orders/create", json=payload)
    assert second.status_code == 400
    assert len(db.tables["orders"]) == 1


def test_suspended_restaurant_blocks_order_and_catalog(client):
    db = FakeDB(order_tables(subscription_status="suspended"))
    with patch("router.get_admin_db", return_value=db):
        assert client.post("/orders/create",
                           json=delivery_payload()).status_code == 402
        assert client.get("/catalog/casa-um").status_code == 402
    assert db.tables["orders"] == []


def test_payments_create_requires_tracking_token(client, monkeypatch):
    monkeypatch.setenv("ORDER_TRACKING_SECRET", "segredo-de-teste")
    res = client.post("/payments/create",
                      json={"provider": "stripe", "order_id": "order-1"})
    assert res.status_code == 401


# ---------------------------------------------------------------- iFood S7b

def test_ifood_polling_skips_local_mode_stores():
    from ifood_integration import poll_once

    db = FakeDB({"ifood_restaurant_settings": [
        {"restaurant_id": "r1", "merchant_id": "m-central", "order_mode": "centralized"},
        {"restaurant_id": "r2", "merchant_id": "m-local", "order_mode": "local"},
    ], "external_events": [], "orders": [], "order_items": []})
    calls = {}

    class FakeClient:
        def poll_events(self, merchant_ids):
            calls["merchants"] = merchant_ids
            return [
                {"id": "evt-local", "merchantId": "m-local", "code": "PLC",
                 "orderId": "o-local"},
                {"id": "evt-central", "merchantId": "m-central", "code": "XXX",
                 "orderId": "o-central"},
            ]

        def acknowledge(self, event_ids):
            calls["ack"] = event_ids

    poll_once(db, FakeClient())
    assert calls["merchants"] == ["m-central"]
    assert calls["ack"] == ["evt-central"]  # evento local nunca confirmado
    assert [e["identificador_externo"] for e in db.tables["external_events"]] == ["evt-central"]


def test_ifood_process_event_local_mode_ignored():
    from ifood_integration import process_event

    db = FakeDB({"ifood_restaurant_settings": [
        {"restaurant_id": "r2", "merchant_id": "m-local", "order_mode": "local"},
    ], "external_events": [], "orders": []})
    event = {"id": "evt-1", "merchantId": "m-local", "code": "PLC", "orderId": "o1"}
    registration = register_event(db, provider="ifood", event_type="PLC",
                                  external_id="evt-1", payload=event)
    assert process_event(db, SimpleNamespace(), event, registration) == "ignored"
    assert db.tables["orders"] == []


# ---------------------------------------------------------------- Stripe/Pix

def set_plans(monkeypatch):
    monkeypatch.setenv("STRIPE_SUBSCRIPTION_PLANS_JSON", json.dumps({
        "basico": {"name": "Essencial", "amount_cents": 5900, "currency": "brl",
                   "stripe_price_id": "price_test_basic"},
    }))
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_fake_only")
    monkeypatch.delenv("STRIPE_PIX_AUTOMATICO_ENABLED", raising=False)
    monkeypatch.delenv("STRIPE_SUBSCRIPTION_PAYMENT_METHODS", raising=False)


class FakeStripe:
    def __init__(self):
        self.checkout = None

    def validate_plan_price(self, plan):
        assert plan["stripe_price_id"].startswith("price_test_")

    def create_checkout_session(self, *, params, idempotency_key):
        self.checkout = (params, idempotency_key)
        return {"id": "cs_test_fake", "url": "https://checkout.example.invalid/s"}


def billing_db(status="pending", **sub_overrides):
    sub = {"restaurant_id": "rest-1", "stripe_customer_id": None,
           "stripe_subscription_id": None, "plan_code": "basico",
           "status": status, "past_due_since": None,
           "current_period_end": None, "cancel_at_period_end": False}
    sub.update(sub_overrides)
    return FakeDB({
        "restaurant_subscriptions": [sub] if status else [],
        "restaurants": [{"id": "rest-1", "subscription_status": status or "pending",
                         "subscription_plan_code": "basico"}],
        "subscription_invoices": [], "subscription_changes": [],
        "external_events": [],
    })


def test_recurring_checkout_is_card_boleto_without_pix(monkeypatch):
    set_plans(monkeypatch)
    provider = FakeStripe()
    billing.create_checkout(billing_db(status=None), provider,
                            restaurant_id="rest-1", email="a@b.local",
                            plan_code="basico", app_domain="https://app.example.invalid")
    params, _ = provider.checkout
    assert params["mode"] == "subscription"
    assert params["payment_method_types"] == ["card", "boleto"]
    assert "payment_method_options" not in params


def test_pix_automatico_only_when_explicitly_enabled(monkeypatch):
    set_plans(monkeypatch)
    monkeypatch.setenv("STRIPE_PIX_AUTOMATICO_ENABLED", "true")
    monkeypatch.setenv("STRIPE_SUBSCRIPTION_PAYMENT_METHODS", "card,pix")
    provider = FakeStripe()
    billing.create_checkout(billing_db(status=None), provider,
                            restaurant_id="rest-1", email=None,
                            plan_code="basico", app_domain="https://app.example.invalid")
    params, _ = provider.checkout
    assert params["payment_method_types"] == ["card", "pix"]
    mandate = params["payment_method_options"]["pix"]["mandate_options"]
    assert mandate["amount"] == 5900
    assert mandate["payment_schedule"] == "monthly"


def test_pix_monthly_one_time_checkout(monkeypatch):
    set_plans(monkeypatch)
    provider = FakeStripe()
    result = billing.create_pix_checkout(
        billing_db(), provider, restaurant_id="rest-1", email="a@b.local",
        plan_code="basico", app_domain="https://app.example.invalid")
    params, _ = provider.checkout
    assert params["mode"] == "payment"
    assert params["payment_method_types"] == ["pix"]
    assert params["line_items"][0]["price_data"]["unit_amount"] == 5900
    assert params["metadata"]["purpose"] == "subscription_pix"
    assert result["recurring"] is False


def pix_event(event_id="evt_pix_1", amount=5900, currency="brl",
              payment_status="paid", session_id="cs_pix_1",
              event_type="checkout.session.completed"):
    return {"id": event_id, "type": event_type, "data": {"object": {
        "id": session_id, "mode": "payment", "payment_status": payment_status,
        "amount_total": amount, "currency": currency, "customer": "cus_1",
        "client_reference_id": "rest-1",
        "metadata": {"restaurant_id": "rest-1", "plan_code": "basico",
                     "purpose": "subscription_pix"},
    }}}


def handle(db, event):
    registration = register_event(db, provider="stripe", event_type=event["type"],
                                  external_id=event["id"], payload=event)
    if registration.duplicate:
        return "duplicate"
    return billing.process_webhook(db, event, registration)


def test_pix_paid_activates_30_days_and_duplicate_is_idempotent(monkeypatch):
    set_plans(monkeypatch)
    db = billing_db(status="suspended")
    assert handle(db, pix_event()) == "processed"
    sub = db.tables["restaurant_subscriptions"][0]
    assert sub["status"] == "active"
    assert db.tables["restaurants"][0]["subscription_status"] == "active"
    end = datetime.fromisoformat(sub["current_period_end"])
    assert timedelta(days=29) < end - datetime.now(UTC) <= timedelta(days=30)
    assert handle(db, pix_event()) == "duplicate"
    assert len(db.tables["subscription_invoices"]) == 1


def test_pix_unpaid_or_wrong_amount_never_activates(monkeypatch):
    set_plans(monkeypatch)
    db = billing_db(status="pending")
    assert handle(db, pix_event(payment_status="unpaid")) == "processed"
    assert db.tables["restaurant_subscriptions"][0]["status"] == "pending"
    db2 = billing_db(status="pending")
    assert handle(db2, pix_event(amount=100)) == "ignored"
    assert db2.tables["restaurant_subscriptions"][0]["status"] == "pending"
    assert db2.tables["subscription_invoices"][0]["status"] == "unverified"


def test_pix_renewal_stacks_on_current_period(monkeypatch):
    set_plans(monkeypatch)
    future = (datetime.now(UTC) + timedelta(days=10)).isoformat()
    db = billing_db(status="active", current_period_end=future)
    assert handle(db, pix_event()) == "processed"
    end = datetime.fromisoformat(db.tables["restaurant_subscriptions"][0]["current_period_end"])
    assert timedelta(days=39) < end - datetime.now(UTC) <= timedelta(days=40)


def test_pix_expired_period_past_due_then_suspended_and_blocked(monkeypatch):
    set_plans(monkeypatch)
    monkeypatch.setenv("STRIPE_SUBSCRIPTION_GRACE_DAYS", "5")
    ended = (datetime.now(UTC) - timedelta(days=10)).isoformat()
    db = billing_db(status="active", current_period_end=ended)
    billing.suspend_past_due_subscriptions(db)
    sub = db.tables["restaurant_subscriptions"][0]
    assert sub["status"] == "suspended"
    assert db.tables["restaurants"][0]["subscription_status"] == "suspended"
    assert billing.access_blocked("suspended") is True
    assert billing.access_blocked("past_due",
                                  past_due_since=(datetime.now(UTC) - timedelta(days=6)).isoformat()) is True
    assert billing.access_blocked("past_due",
                                  past_due_since=datetime.now(UTC).isoformat()) is False
    assert billing.access_blocked("pending") is False
    assert billing.access_blocked(None) is False


def test_suspended_can_reactivate_with_new_checkout(monkeypatch):
    set_plans(monkeypatch)
    provider = FakeStripe()
    result = billing.create_checkout(
        billing_db(status="suspended"), provider, restaurant_id="rest-1",
        email=None, plan_code="basico", app_domain="https://app.example.invalid")
    assert result["checkout_url"]


# ---------------------------------------------------------------- aparência

@pytest.mark.parametrize("channel,payload", [
    ("cardapio", {"layout": "layout-99", "theme": "claro"}),
    ("cardapio", {"layout": "layout-01", "theme": "tema-invalido"}),
    ("aplicacao", {"layout": "layout-01", "theme": "claro"}),  # vitrine no painel
    ("cardapio", {"layout": "layout-01", "theme": "claro",
                  "custom": {"primary_color": "vermelho"}}),
    ("canal-invalido", {"layout": "layout-01", "theme": "claro"}),
])
def test_appearance_validation_422(client, channel, payload):
    async def fake_user():
        return {"id": "u1", "email": "a@b.local", "restaurant_id": "rest-1",
                "role": "admin"}

    from main import app
    from auth_router import require_user
    db = FakeDB({"restaurants": [{"id": "rest-1", "subscription_status": "active"}],
                 "legal_consents": [
                     {"user_id": "u1", "document_type": "terms", "document_version": "1.0"},
                     {"user_id": "u1", "document_type": "privacy", "document_version": "1.0"}],
                 "restaurant_appearance": []})
    app.dependency_overrides[require_user] = fake_user
    try:
        with patch("appearance.get_admin_db", return_value=db):
            res = client.put(f"/appearance/{channel}", json=payload,
                             headers={"Authorization": "Bearer x"})
    finally:
        app.dependency_overrides = {}
    assert res.status_code == 422
