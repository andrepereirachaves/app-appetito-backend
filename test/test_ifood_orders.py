"""OC-08: iFood integration remains mock-only in the test suite."""
from copy import deepcopy
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

import ifood_integration as ifood
from external_events import register_event


class Response:
    def __init__(self, data=None, status=200, headers=None):
        self.data = data or {}
        self.status_code = status
        self.headers = headers or {}

    def json(self):
        return self.data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError("http error")


class Http:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def post(self, url, **kwargs):
        self.calls.append(("POST", url, kwargs))
        return self.responses.pop(0)

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        return self.responses.pop(0)


class DbResponse:
    def __init__(self, data):
        self.data = data


class Query:
    def __init__(self, db, table):
        self.db, self.table = db, table
        self.filters, self.action, self.data = [], "select", None
        self.limit_value = None

    def select(self, *args, **kwargs): return self
    def eq(self, key, value):
        self.filters.append(lambda row: row.get(key) == value); return self
    def lt(self, key, value):
        self.filters.append(lambda row: (row.get(key) or "") < value); return self
    def limit(self, value): self.limit_value = value; return self
    def insert(self, data): self.action, self.data = "insert", data; return self
    def update(self, data): self.action, self.data = "update", data; return self
    def upsert(self, data, **kwargs): self.action, self.data = "upsert", data; return self
    def _rows(self):
        rows = self.db.tables.setdefault(self.table, [])
        return [row for row in rows if all(f(row) for f in self.filters)]
    def execute(self):
        rows = self._rows()
        if self.action == "insert":
            batch = self.data if isinstance(self.data, list) else [self.data]
            inserted_rows = []
            for entry in batch:
                if self.table == "external_events" and any(
                    row.get("provedor") == entry.get("provedor") and
                    row.get("identificador_externo") == entry.get("identificador_externo")
                    for row in self.db.tables[self.table]
                ):
                    raise RuntimeError("unique")
                row = {"id": f"{self.table}-{len(self.db.tables[self.table]) + 1}", **deepcopy(entry)}
                self.db.tables[self.table].append(row)
                inserted_rows.append(deepcopy(row))
            return DbResponse(inserted_rows)
        if self.action == "upsert":
            row = deepcopy(self.data)
            rows[:] = [r for r in rows if r.get("restaurant_id") != row.get("restaurant_id")]
            rows.append(row)
            return DbResponse([row])
        if self.action == "update":
            for row in rows: row.update(deepcopy(self.data))
            return DbResponse(rows)
        if self.limit_value is not None: rows = rows[:self.limit_value]
        return DbResponse(rows)


class Db:
    def __init__(self, tables=None):
        self.tables = deepcopy(tables or {})
    def from_(self, table): return Query(self, table)


class FakeIfood:
    def __init__(self, *, events=None, order=None, reasons=None):
        self.events, self.order, self.reasons = events or [], order or {}, reasons or []
        self.acknowledged, self.actions = [], []
    def poll_events(self, merchants):
        self.actions.append(("poll", merchants)); return self.events
    def acknowledge(self, ids): self.acknowledged += ids
    def get_order(self, order_id): self.actions.append(("get", order_id)); return self.order
    def cancellation_reasons(self, order_id): return self.reasons
    def confirm(self, order_id): self.actions.append(("confirm", order_id))
    def cancel(self, order_id, reason): self.actions.append(("cancel", order_id, reason))
    def ready_to_pickup(self, order_id): self.actions.append(("ready", order_id))
    def dispatch(self, order_id): self.actions.append(("dispatch", order_id))


def event(**updates):
    return {"id": "event-1", "fullCode": "PLACED", "orderId": "ifood-order-1",
            "merchantId": "merchant-1", **updates}


def settings_db(mode="centralized"):
    return Db({"ifood_restaurant_settings": [{"restaurant_id": "rest-1",
        "merchant_id": "merchant-1", "order_mode": mode}], "external_events": [],
        "orders": [], "order_items": []})


def test_token_is_reused_and_renewed_near_expiration(monkeypatch):
    monkeypatch.setenv("IFOOD_CLIENT_ID", "test-id")
    monkeypatch.setenv("IFOOD_CLIENT_SECRET", "test-secret")
    now = [1000]
    http = Http([Response({"accessToken": "token-a", "expiresIn": 3600}),
                 Response({"accessToken": "token-b", "expiresIn": 3600})])
    client = ifood.IfoodClient(http=http, clock=lambda: now[0])
    assert client._get_token() == client._get_token() == "token-a"
    now[0] += 3301
    assert client._get_token() == "token-b"
    assert len(http.calls) == 2


def test_rate_limit_uses_backoff_and_retries(monkeypatch):
    monkeypatch.setenv("IFOOD_CLIENT_ID", "test-id")
    monkeypatch.setenv("IFOOD_CLIENT_SECRET", "test-secret")
    http = Http([Response({"accessToken": "token", "expiresIn": 3600}),
                 Response(status=429), Response({"events": []})])
    delays = []
    client = ifood.IfoodClient(http=http, sleeper=delays.append)
    assert client.poll_events(["merchant-1"]) == []
    assert delays == [0.5]


def test_order_is_created_for_bound_merchant_and_amount_difference_is_retained():
    db, client = settings_db(), FakeIfood(order={
        "merchantId": "merchant-1", "total": 12, "subTotal": 10,
        "deliveryFee": 2, "customer": {"name": "Cliente"},
        "payments": {"methods": [{"method": "CREDIT"}]},
        "items": [{"name": "Produto", "quantity": 1, "unitPrice": 8, "totalPrice": 8}],
    })
    registration = register_event(db, provider="ifood", external_id="event-1", payload=event())
    assert ifood.process_event(db, client, event(), registration) == "processed"
    order = db.tables["orders"][0]
    assert order["restaurant_id"] == "rest-1"
    assert order["external_order_id"] == "ifood-order-1"
    assert order["total"] == 12 and order["ifood_amounts_match"] is False
    assert db.tables["order_items"][0]["product_name"] == "Produto"
    assert order["ifood_payload"]["customer"]["name"] == "Cliente"


def test_unbound_merchant_does_not_create_order_and_records_error():
    db = settings_db()
    body = event(merchantId="unknown-store")
    registration = register_event(db, provider="ifood", external_id="event-1", payload=body)
    assert ifood.process_event(db, FakeIfood(), body, registration) == "config_error"
    assert db.tables["orders"] == []
    assert db.tables["external_events"][0]["status"] == "erro"


def test_polling_acknowledges_persisted_events_and_duplicates_have_no_second_effect():
    db = settings_db()
    first = event(fullCode="UNKNOWN")
    client = FakeIfood(events=[first])
    assert ifood.poll_once(db, client) == 1
    assert client.acknowledged == ["event-1"]
    client.events = [first]
    assert ifood.poll_once(db, client) == 1
    assert len(db.tables["external_events"]) == 1
    assert client.acknowledged == ["event-1", "event-1"]


def test_signature_is_checked_over_exact_raw_body(monkeypatch):
    secret, raw = "fake-secret", b'{"id":"event-1"}'
    import hashlib, hmac
    signature = hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    assert ifood.verify_signature(raw, signature, secret)
    assert not ifood.verify_signature(raw + b" ", signature, secret)


def test_invalid_webhook_signature_is_rejected(client, monkeypatch):
    monkeypatch.setenv("IFOOD_CLIENT_SECRET", "test-secret")
    response = client.post("/webhook/ifood", content=b'{"id":"event-1"}',
                           headers={"X-IFood-Signature": "invalid"})
    assert response.status_code == 401


def test_all_order_commands_use_provider_adapter_and_cancel_reason_is_official(client):
    db = Db({"legal_consents": [
                 {"user_id": "user-1", "document_type": "terms", "document_version": "1.0"},
                 {"user_id": "user-1", "document_type": "privacy", "document_version": "1.0"}],
             "ifood_restaurant_settings": [{"restaurant_id": "rest-1", "order_mode": "centralized"}],
             "orders": [{"id": "local-1", "restaurant_id": "rest-1", "status": "new",
                         "ifood_delivery_by": "MERCHANT", "external_order_id": "ifood-order-1", "order_source": "ifood"}]})
    fake = FakeIfood(reasons=[{"code": "OUT_OF_STOCK", "label": "Indisponível"}])
    with patch("router.require_user", new=AsyncMock(return_value={"id": "user-1", "restaurant_id": "rest-1", "role": "admin"})), \
         patch("router.get_admin_db", return_value=db), patch("router.IfoodClient", return_value=fake):
        response = client.post("/internal/ifood/orders/ifood-order-1/confirm", json={})
        assert response.status_code == 200
        repeated = client.post("/internal/ifood/orders/ifood-order-1/confirm", json={})
        assert repeated.json() == {"status": "already_requested"}
        db.tables["orders"][0]["status"] = "preparing"
        response = client.post("/internal/ifood/orders/ifood-order-1/ready", json={})
        assert response.status_code == 200
        db.tables["orders"][0]["status"] = "ready"
        response = client.post("/internal/ifood/orders/ifood-order-1/dispatch", json={})
        assert response.status_code == 200
        response = client.post("/internal/ifood/orders/ifood-order-1/cancel",
                               json={"reason_code": "INVALID"})
        assert response.status_code == 422
        db.tables["orders"][0]["status"] = "new"
        response = client.post("/internal/ifood/orders/ifood-order-1/cancel",
                               json={"reason_code": "OUT_OF_STOCK"})
        assert response.status_code == 200
    assert fake.actions == [("get", "ifood-order-1"), ("confirm", "ifood-order-1"),
                            ("ready", "ifood-order-1"), ("dispatch", "ifood-order-1"),
                            ("cancel", "ifood-order-1", "OUT_OF_STOCK")]


def test_local_mode_does_not_allow_core_actions(client):
    db = Db({"legal_consents": [
                 {"user_id": "user-1", "document_type": "terms", "document_version": "1.0"},
                 {"user_id": "user-1", "document_type": "privacy", "document_version": "1.0"}],
             "ifood_restaurant_settings": [{"restaurant_id": "rest-1", "order_mode": "local"}],
             "orders": [{"id": "local-1", "restaurant_id": "rest-1",
                         "external_order_id": "ifood-order-1", "order_source": "ifood"}]})
    fake = FakeIfood()
    with patch("router.require_user", new=AsyncMock(return_value={"id": "user-1", "restaurant_id": "rest-1", "role": "admin"})), \
         patch("router.get_admin_db", return_value=db), patch("router.IfoodClient", return_value=fake):
        response = client.post("/internal/ifood/orders/ifood-order-1/confirm", json={})
    assert response.status_code == 409
    assert fake.actions == []
