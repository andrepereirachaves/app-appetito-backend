"""Security item 5: GET /orders/{id} requires a signed tracking token."""

import base64
import hashlib
import hmac
import time
from copy import deepcopy
from unittest.mock import patch

import pytest

SECRET = "test-tracking-secret-not-a-real-key"


class MockResponse:
    def __init__(self, data):
        self.data = data


class FakeQuery:
    def __init__(self, db, table):
        self.db = db
        self.table = table
        self.filters = []
        self.operation = "select"
        self.payload = None
        self.limit_value = None

    def select(self, *args, **kwargs):
        return self

    def eq(self, field, value):
        self.filters.append(lambda row, f=field, v=value: row.get(f) == v)
        return self

    def is_(self, field, value):
        if value == "null":
            self.filters.append(lambda row, f=field: row.get(f) is None)
        else:
            self.filters.append(lambda row, f=field, v=value: row.get(f) == v)
        return self

    def in_(self, field, values):
        allowed = set(values)
        self.filters.append(lambda row, f=field, allowed=allowed: row.get(f) in allowed)
        return self

    def order(self, *args, **kwargs):
        return self

    def limit(self, value):
        self.limit_value = value
        return self

    def insert(self, data):
        self.operation = "insert"
        self.payload = data
        return self

    def upsert(self, data, on_conflict=None):
        self.operation = "upsert"
        self.payload = data
        return self

    def update(self, data):
        self.operation = "update"
        self.payload = data
        return self

    def delete(self):
        self.operation = "delete"
        return self

    def _filtered(self):
        rows = self.db.tables.setdefault(self.table, [])
        return [row for row in rows if all(check(row) for check in self.filters)]

    def execute(self):
        rows = self.db.tables.setdefault(self.table, [])
        if self.operation in ("insert", "upsert"):
            entries = self.payload if isinstance(self.payload, list) else [self.payload]
            inserted = []
            for entry in entries:
                row = deepcopy(entry)
                row.setdefault("id", f"{self.table}-{len(rows) + 1}")
                rows.append(row)
                inserted.append(deepcopy(row))
            return MockResponse(inserted)
        if self.operation == "update":
            updated = []
            for row in self._filtered():
                row.update(deepcopy(self.payload))
                updated.append(deepcopy(row))
            return MockResponse(updated)
        if self.operation == "delete":
            doomed = {id(row) for row in self._filtered()}
            self.db.tables[self.table] = [row for row in rows if id(row) not in doomed]
            return MockResponse([])
        result = [deepcopy(row) for row in self._filtered()]
        if self.limit_value is not None:
            result = result[: self.limit_value]
        return MockResponse(result)


class FakeDB:
    def __init__(self, tables):
        self.tables = deepcopy(tables)

    def from_(self, table):
        return FakeQuery(self, table)


def make_db():
    return FakeDB(
        {
            "restaurants": [
                {
                    "id": "rest-1",
                    "name": "Casa Um",
                    "slug": "casa-um",
                    "active": True,
                    "deleted_at": None,
                    "config_json": {"delivery_fee": 7.5, "min_order_value": 20},
                }
            ],
            "products": [
                {
                    "id": "prod-1",
                    "restaurant_id": "rest-1",
                    "name": "Burger da Casa",
                    "price": 50,
                    "promotional_price": 40,
                    "active": True,
                    "deleted_at": None,
                }
            ],
            "product_option_groups": [],
            "product_options": [],
            "menu_item_sizes": [],
            "tables": [],
            "coupons": [],
            "customers": [],
            "orders": [
                {
                    "id": "order-1",
                    "restaurant_id": "rest-1",
                    "customer_id": "cust-1",
                    "customer_cpf": "12345678901",
                    "type": "delivery",
                    "status": "preparing",
                    "subtotal": 80.0,
                    "delivery_fee": 7.5,
                    "discount_amount": 0.0,
                    "total": 87.5,
                    "payment_method": "pix",
                    "payment_status": "paid",
                    "notes": "Cliente: Maria | Tel: 5511999998888",
                    "delivery_address": "Rua Secreta, 123",
                    "delivery_neighborhood": "Centro",
                    "delivery_city": "São Luís",
                    "created_at": "2026-12-15T12:00:00Z",
                    "deleted_at": None,
                }
            ],
            "order_items": [
                {
                    "id": "item-1",
                    "order_id": "order-1",
                    "product_id": "prod-1",
                    "product_name": "Burger da Casa",
                    "quantity": 2,
                    "unit_price": 40.0,
                    "total_price": 80.0,
                    "notes": "sem cebola",
                    "options": {"option_ids": ["opt-cheese"]},
                }
            ],
        }
    )


def craft_token(order_id, secret=SECRET, expires_at=None):
    if expires_at is None:
        expires_at = int(time.time()) + 3600
    message = f"order-tracking:v1:{order_id}:{expires_at}".encode()
    digest = hmac.new(secret.encode(), message, hashlib.sha256).digest()
    signature = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
    return f"v1.{expires_at}.{signature}"


@pytest.fixture
def order_db():
    db = make_db()
    with patch("router.get_admin_db", return_value=db):
        yield db


@pytest.fixture
def tracking_secret(monkeypatch):
    monkeypatch.setenv("ORDER_TRACKING_SECRET", SECRET)


def create_payload():
    return {
        "restaurant_slug": "casa-um",
        "customer_name": "Maria",
        "customer_phone": "5511999998888",
        "type": "pickup",
        "payment_method": "pix",
        "items": [{"product_id": "prod-1", "quantity": 1, "unit_price": 40}],
    }


class TestOrderTrackingToken:
    def test_create_order_emits_token_and_it_opens_tracking(
        self, client, order_db, tracking_secret
    ):
        created = client.post("/orders/create", json=create_payload())
        assert created.status_code == 200, created.text
        token = created.json()["tracking_token"]
        order_id = created.json()["order"]["id"]
        assert token and token.startswith("v1.")

        tracked = client.get(
            f"/orders/{order_id}", headers={"X-Order-Tracking-Token": token}
        )
        assert tracked.status_code == 200, tracked.text
        assert tracked.json()["id"] == order_id

    def test_create_order_without_secret_still_works_with_null_token(
        self, client, order_db, monkeypatch
    ):
        monkeypatch.delenv("ORDER_TRACKING_SECRET", raising=False)
        created = client.post("/orders/create", json=create_payload())
        assert created.status_code == 200, created.text
        assert created.json()["tracking_token"] is None

    def test_get_without_token_is_rejected(self, client, order_db, tracking_secret):
        response = client.get("/orders/order-1")
        assert response.status_code == 401
        assert "Maria" not in response.text
        assert "Rua Secreta" not in response.text

    def test_valid_token_returns_only_minimized_fields(
        self, client, order_db, tracking_secret
    ):
        response = client.get(
            "/orders/order-1",
            headers={"X-Order-Tracking-Token": craft_token("order-1")},
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["status"] == "preparing"
        assert body["total"] == 87.5
        assert body["items"][0]["product_name"] == "Burger da Casa"
        for forbidden in (
            "notes",
            "delivery_address",
            "delivery_neighborhood",
            "delivery_city",
            "customer_id",
            "customer_cpf",
            "restaurant_id",
        ):
            assert forbidden not in body
        assert "product_id" not in body["items"][0]
        assert "options" not in body["items"][0]
        assert "5511999998888" not in response.text
        assert "12345678901" not in response.text

    def test_token_for_another_order_is_rejected(
        self, client, order_db, tracking_secret
    ):
        response = client.get(
            "/orders/order-1",
            headers={"X-Order-Tracking-Token": craft_token("order-2")},
        )
        assert response.status_code == 401

    def test_tampered_token_is_rejected(self, client, order_db, tracking_secret):
        token = craft_token("order-1")
        tampered = token[:-1] + ("A" if token[-1] != "A" else "B")
        response = client.get(
            "/orders/order-1", headers={"X-Order-Tracking-Token": tampered}
        )
        assert response.status_code == 401

    def test_expired_token_is_rejected(self, client, order_db, tracking_secret):
        expired = craft_token("order-1", expires_at=int(time.time()) - 10)
        response = client.get(
            "/orders/order-1", headers={"X-Order-Tracking-Token": expired}
        )
        assert response.status_code == 401

    def test_token_signed_with_wrong_secret_is_rejected(
        self, client, order_db, tracking_secret
    ):
        forged = craft_token("order-1", secret="attacker-secret")
        response = client.get(
            "/orders/order-1", headers={"X-Order-Tracking-Token": forged}
        )
        assert response.status_code == 401

    def test_without_secret_get_fails_closed(self, client, order_db, monkeypatch):
        monkeypatch.delenv("ORDER_TRACKING_SECRET", raising=False)
        response = client.get(
            "/orders/order-1",
            headers={"X-Order-Tracking-Token": craft_token("order-1")},
        )
        assert response.status_code == 503
        assert "Maria" not in response.text

    def test_token_in_query_string_is_not_accepted(
        self, client, order_db, tracking_secret
    ):
        token = craft_token("order-1")
        response = client.get(f"/orders/order-1?tracking_token={token}")
        assert response.status_code == 401
        response = client.get(f"/orders/order-1?token={token}")
        assert response.status_code == 401

    def test_nonexistent_order_with_other_token_does_not_leak_existence(
        self, client, order_db, tracking_secret
    ):
        # Same generic 401 as a wrong token for a real order.
        missing = client.get(
            "/orders/order-missing",
            headers={"X-Order-Tracking-Token": craft_token("order-1")},
        )
        wrong = client.get(
            "/orders/order-1",
            headers={"X-Order-Tracking-Token": craft_token("order-2")},
        )
        assert missing.status_code == wrong.status_code == 401
        assert missing.json() == wrong.json()

    def test_malformed_order_id_and_token_are_rejected(
        self, client, order_db, tracking_secret
    ):
        response = client.get(
            "/orders/" + "x" * 200,
            headers={"X-Order-Tracking-Token": craft_token("order-1")},
        )
        assert response.status_code == 401
        response = client.get(
            "/orders/order-1", headers={"X-Order-Tracking-Token": "not-a-token"}
        )
        assert response.status_code == 401
