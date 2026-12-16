"""OC-10 recurring billing tests; Stripe and Supabase are always mocked."""
from copy import deepcopy
from datetime import UTC, datetime, timedelta
import json
from unittest.mock import AsyncMock, patch

import stripe_subscriptions as billing
from external_events import register_event


class Response:
    def __init__(self, data):
        self.data = data


class Query:
    def __init__(self, db, table):
        self.db, self.table = db, table
        self.filters, self.action, self.payload = [], "select", None
        self.limit_value, self.lt_filter = None, None

    def select(self, *args, **kwargs): return self
    def eq(self, key, value):
        self.filters.append(lambda row, k=key, v=value: row.get(k) == v); return self
    def lt(self, key, value):
        self.filters.append(lambda row, k=key, v=value: (row.get(k) or "") < v); return self
    def limit(self, value): self.limit_value = value; return self
    def order(self, *args, **kwargs): return self
    def insert(self, payload): self.action, self.payload = "insert", payload; return self
    def update(self, payload): self.action, self.payload = "update", payload; return self
    def upsert(self, payload, on_conflict="id", **kwargs):
        self.action, self.payload, self.conflict = "upsert", payload, on_conflict
        return self

    def _matching(self):
        rows = self.db.tables.setdefault(self.table, [])
        return [row for row in rows if all(check(row) for check in self.filters)]

    def execute(self):
        rows = self._matching()
        if self.action == "insert":
            batch = self.payload if isinstance(self.payload, list) else [self.payload]
            created = []
            for item in batch:
                if self.table == "external_events" and any(
                    row.get("provedor") == item.get("provedor") and
                    row.get("identificador_externo") == item.get("identificador_externo")
                    for row in self.db.tables[self.table]
                ):
                    raise RuntimeError("unique external event")
                row = {"id": f"{self.table}-{len(self.db.tables[self.table]) + 1}", **deepcopy(item)}
                self.db.tables[self.table].append(row)
                created.append(deepcopy(row))
            return Response(created)
        if self.action == "upsert":
            key = self.conflict
            values = {field: self.payload.get(field) for field in key.split(",")}
            found = next((row for row in self.db.tables.setdefault(self.table, [])
                          if all(row.get(field) == value for field, value in values.items())), None)
            if found:
                found.update(deepcopy(self.payload))
                return Response([deepcopy(found)])
            row = {"id": f"{self.table}-{len(self.db.tables[self.table]) + 1}", **deepcopy(self.payload)}
            self.db.tables[self.table].append(row)
            return Response([deepcopy(row)])
        if self.action == "update":
            for row in rows:
                row.update(deepcopy(self.payload))
            return Response([deepcopy(row) for row in rows])
        if self.limit_value is not None:
            rows = rows[:self.limit_value]
        return Response([deepcopy(row) for row in rows])


class FakeDB:
    def __init__(self, tables=None):
        self.tables = deepcopy(tables or {})
    def from_(self, table): return Query(self, table)


class FakeStripe:
    def __init__(self):
        self.checkout = None
        self.changed = []
        self.cancellations = []
    def validate_plan_price(self, plan):
        assert plan["stripe_price_id"].startswith("price_test_")
    def create_checkout_session(self, *, params, idempotency_key):
        self.checkout = (params, idempotency_key)
        return {"id": "cs_test_fake", "url": "https://checkout.example.invalid/session"}
    def change_plan(self, sub_id, price_id, *, idempotency_key):
        self.changed.append((sub_id, price_id, idempotency_key))
        return {"current_period_start": 1797465600}
    def schedule_cancellation(self, sub_id, *, idempotency_key):
        self.cancellations.append((sub_id, idempotency_key))
        return {"cancel_at": 1800057600, "current_period_end": 1800057600}


def catalog():
    return {
        "basico": {"name": "Plano Básico", "amount_cents": 5900,
                   "currency": "brl", "stripe_price_id": "price_test_basic"},
        "completo": {"name": "Plano Completo", "amount_cents": 17900,
                     "currency": "brl", "stripe_price_id": "price_test_full"},
    }


def seed_db(status="trialing"):
    return FakeDB({
        "restaurant_subscriptions": [{
            "restaurant_id": "restaurant-1", "stripe_customer_id": "cus_test_1",
            "stripe_subscription_id": "sub_test_1", "plan_code": "basico",
            "status": status, "past_due_since": None,
            "current_period_end": "2027-01-15T00:00:00+00:00",
            "cancel_at_period_end": False,
        }],
        "restaurants": [{"id": "restaurant-1", "subscription_status": status,
                         "subscription_plan_code": "basico"}],
        "subscription_invoices": [], "subscription_changes": [], "external_events": [],
    })


def subscription_event(event_id="evt_sub_create", status="trialing"):
    return {"id": event_id, "type": "customer.subscription.created", "data": {"object": {
        "id": "sub_test_1", "customer": "cus_test_1", "status": status,
        "current_period_start": 1797465600, "current_period_end": 1800144000,
        "trial_end": 1798675200, "metadata": {"restaurant_id": "restaurant-1", "plan_code": "basico"},
        "items": {"data": [{"price": {"id": "price_test_basic"}}]},
    }}}


def invoice_event(event_id, event_type, *, invoice_id="in_test_1", amount=5900,
                  paid=5900, currency="brl", billing_reason="subscription_create"):
    return {"id": event_id, "type": event_type, "data": {"object": {
        "id": invoice_id, "subscription": "sub_test_1", "customer": "cus_test_1",
        "amount_due": amount, "amount_paid": paid, "currency": currency,
        "billing_reason": billing_reason, "status_transitions": {"paid_at": 1797465600},
        "period_start": 1797465600, "period_end": 1800144000,
        "lines": {"data": [{"price": {"id": "price_test_basic"}}]},
    }}}


def handle(db, event):
    registration = register_event(
        db, provider="stripe", event_type=event["type"],
        external_id=event["id"], payload=event,
    )
    if registration.duplicate:
        return "duplicate"
    return billing.process_webhook(db, event, registration)


def set_config(monkeypatch):
    monkeypatch.setenv("STRIPE_SUBSCRIPTION_PLANS_JSON", json.dumps(catalog()))
    monkeypatch.setenv("STRIPE_SUBSCRIPTION_TRIAL_DAYS", "21")
    monkeypatch.setenv("STRIPE_SUBSCRIPTION_GRACE_DAYS", "3")


def test_checkout_creates_recurring_hosted_session_with_configured_trial(monkeypatch):
    set_config(monkeypatch)
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_fake_only")
    db, provider = FakeDB({"restaurant_subscriptions": []}), FakeStripe()
    result = billing.create_checkout(db, provider, restaurant_id="restaurant-1",
        email="admin@example.invalid", plan_code="basico", app_domain="https://app.example.invalid")
    params, _ = provider.checkout
    assert result["checkout_url"].startswith("https://checkout.example.invalid")
    assert params["mode"] == "subscription"
    assert params["line_items"][0]["price"] == "price_test_basic"
    assert params["subscription_data"]["trial_period_days"] == 21
    assert params["subscription_data"]["metadata"]["restaurant_id"] == "restaurant-1"
    assert "payment_method_data" not in params


def test_first_invoice_is_recorded_and_valid_payment_activates_restaurant(monkeypatch):
    set_config(monkeypatch)
    db = seed_db()
    assert handle(db, subscription_event()) == "processed"
    assert db.tables["restaurant_subscriptions"][0]["status"] == "trialing"
    assert handle(db, invoice_event("evt_invoice_created", "invoice.created")) == "processed"
    assert db.tables["subscription_invoices"][0]["status"] == "draft"
    assert handle(db, invoice_event("evt_invoice_paid", "invoice.paid")) == "processed"
    assert db.tables["subscription_invoices"][0]["status"] == "paid"
    assert db.tables["restaurant_subscriptions"][0]["status"] == "active"
    assert db.tables["restaurants"][0]["subscription_status"] == "active"


def test_amount_or_currency_mismatch_is_recorded_but_never_activates(monkeypatch):
    set_config(monkeypatch)
    db = seed_db()
    assert handle(db, invoice_event("evt_invoice_bad", "invoice.paid", amount=5800)) == "ignored"
    assert db.tables["subscription_invoices"][0]["status"] == "unverified"
    assert db.tables["restaurant_subscriptions"][0]["status"] == "trialing"
    db2 = seed_db()
    assert handle(db2, invoice_event("evt_invoice_bad_currency", "invoice.paid", currency="usd")) == "ignored"
    assert db2.tables["subscription_invoices"][0]["status"] == "unverified"


def test_past_due_suspends_after_grace_and_valid_payment_reactivates(monkeypatch):
    set_config(monkeypatch)
    db = seed_db(status="active")
    failed = invoice_event("evt_failed", "invoice.payment_failed")
    assert handle(db, failed) == "processed"
    assert db.tables["restaurants"][0]["subscription_status"] == "past_due"
    past_due_since = datetime.now(UTC) - timedelta(days=4)
    db.tables["restaurant_subscriptions"][0]["past_due_since"] = past_due_since.isoformat()
    db.tables["restaurants"][0]["subscription_past_due_since"] = past_due_since.isoformat()
    assert billing.suspend_past_due_subscriptions(db, now=datetime.now(UTC)) == 1
    assert db.tables["restaurant_subscriptions"][0]["status"] == "suspended"
    assert db.tables["restaurants"][0]["subscription_status"] == "suspended"
    assert handle(db, invoice_event("evt_reactivated", "invoice.paid",
                                    invoice_id="in_reactivation")) == "processed"
    assert db.tables["restaurant_subscriptions"][0]["status"] == "active"
    assert db.tables["restaurants"][0]["subscription_status"] == "active"
    assert db.tables["restaurant_subscriptions"][0]["past_due_since"] is None


def test_repeated_stripe_event_is_idempotent(monkeypatch):
    set_config(monkeypatch)
    db = seed_db()
    paid = invoice_event("evt_duplicate", "invoice.paid")
    assert handle(db, paid) == "processed"
    assert handle(db, paid) == "duplicate"
    assert len(db.tables["subscription_invoices"]) == 1
    assert len(db.tables["external_events"]) == 1


def test_existing_stripe_webhook_routes_subscription_events_through_external_events(client):
    db = FakeDB({"restaurant_subscriptions": [], "restaurants": [],
                 "external_events": [], "subscription_invoices": [],
                 "subscription_changes": []})
    event = {"id": "evt_checkout_subscription", "type": "checkout.session.completed",
             "data": {"object": {"id": "cs_test_fake", "mode": "subscription",
                 "client_reference_id": "restaurant-1", "subscription": "sub_test_1",
                 "customer": "cus_test_1", "metadata": {"plan_code": "basico"}}}}
    raw = json.dumps(event)
    with patch("payments.verify_stripe_webhook", new=AsyncMock(return_value=event)), \
         patch("router.get_admin_db", return_value=db):
        first = client.post("/webhook/stripe", content=raw,
                            headers={"stripe-signature": "mock-signature"})
        duplicate = client.post("/webhook/stripe", content=raw,
                                headers={"stripe-signature": "mock-signature"})
    assert first.status_code == 200 and first.json() == {"status": "processed"}
    assert duplicate.status_code == 200 and duplicate.json() == {"status": "duplicate"}
    assert db.tables["restaurant_subscriptions"][0]["stripe_subscription_id"] == "sub_test_1"
    assert len(db.tables["external_events"]) == 1


def test_plan_change_and_cancellation_record_effect_dates(monkeypatch):
    set_config(monkeypatch)
    db, provider = seed_db(status="active"), FakeStripe()
    changed = billing.change_plan(db, provider, restaurant_id="restaurant-1", plan_code="completo")
    assert changed["status"] == "changed"
    assert db.tables["restaurant_subscriptions"][0]["plan_code"] == "completo"
    assert db.tables["subscription_changes"][0]["effective_at"]
    cancelled = billing.cancel_subscription(db, provider, restaurant_id="restaurant-1")
    assert cancelled["status"] == "scheduled"
    assert db.tables["subscription_changes"][1]["effective_at"]
    assert db.tables["restaurant_subscriptions"][0]["cancel_at_period_end"] is True
