"""Security item 2: POST /orders/create recalculates money on the server."""

from copy import deepcopy
from unittest.mock import patch

import pytest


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
        if self.operation == "insert":
            entries = self.payload if isinstance(self.payload, list) else [self.payload]
            inserted = []
            for entry in entries:
                row = deepcopy(entry)
                row.setdefault("id", f"{self.table}-{len(rows) + 1}")
                rows.append(row)
                inserted.append(deepcopy(row))
            return MockResponse(inserted)
        if self.operation == "upsert":
            row = deepcopy(self.payload)
            row.setdefault("id", f"{self.table}-{len(rows) + 1}")
            rows.append(row)
            return MockResponse([deepcopy(row)])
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


def make_db(**overrides):
    tables = {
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
            },
            {
                "id": "prod-other",
                "restaurant_id": "rest-2",
                "name": "Produto Alheio",
                "price": 10,
                "promotional_price": None,
                "active": True,
                "deleted_at": None,
            },
            {
                "id": "prod-inactive",
                "restaurant_id": "rest-1",
                "name": "Produto Inativo",
                "price": 10,
                "promotional_price": None,
                "active": False,
                "deleted_at": None,
            },
        ],
        "product_option_groups": [
            {
                "id": "group-1",
                "product_id": "prod-1",
                "name": "Extras",
                "min_selections": 0,
                "max_selections": 2,
            }
        ],
        "product_options": [
            {"id": "opt-cheese", "group_id": "group-1", "name": "Queijo", "price_addition": 5}
        ],
        "menu_item_sizes": [],
        "tables": [
            {"id": "table-1", "restaurant_id": "rest-1", "status": "free"},
            {"id": "table-other", "restaurant_id": "rest-2", "status": "free"},
        ],
        "coupons": [
            {
                "id": "coupon-10",
                "code": "DEZ",
                "restaurant_id": "rest-1",
                "active": True,
                "expires_at": None,
                "max_uses": 10,
                "current_uses": 0,
                "min_order_value": 30,
                "discount_type": "percentage",
                "discount_value": 10,
                "deleted_at": None,
            },
            {
                "id": "coupon-fixed",
                "code": "QUINZE",
                "restaurant_id": "rest-1",
                "active": True,
                "expires_at": None,
                "max_uses": None,
                "current_uses": 0,
                "min_order_value": 0,
                "discount_type": "fixed",
                "discount_value": 15,
                "deleted_at": None,
            },
            {
                "id": "coupon-expired",
                "code": "VELHO",
                "restaurant_id": "rest-1",
                "active": True,
                "expires_at": "2020-01-01T00:00:00Z",
                "max_uses": None,
                "current_uses": 0,
                "min_order_value": 0,
                "discount_type": "percentage",
                "discount_value": 50,
                "deleted_at": None,
            },
        ],
        "customers": [],
        "orders": [],
        "order_items": [],
    }
    tables.update(overrides)
    return FakeDB(tables)


def payload(**overrides):
    data = {
        "restaurant_slug": "casa-um",
        "customer_name": "Cliente Teste",
        "customer_phone": "5511999998888",
        "type": "pickup",
        "payment_method": "pix",
        "items": [
            {
                "product_id": "prod-1",
                "product_name": "Nome adulterado",
                "quantity": 2,
                "unit_price": 0.01,
                "total_price": 0.02,
            }
        ],
        "subttotal": 0.02,
        "delivery_fee": 999,
        "discount_amount": 999,
    }
    data.update(overrides)
    return data


@pytest.fixture
def order_db():
    db = make_db()
    with patch("router.get_admin_db", return_value=db):
        yield db


class TestCreateOrderPricing:
    def test_tampered_prices_are_ignored_and_catalog_wins(self, client, order_db):
        response = client.post("/orders/create", json=payload())

        assert response.status_code == 200, response.text
        order = response.json()["order"]
        assert order["subtotal"] == 80.0  # promotional 40 x 2
        assert order["delivery_fee"] == 0.0  # pickup
        assert order["discount_amount"] == 0.0
        assert order["total"] == 80.0
        item = order_db.tables["order_items"][0]
        assert item["product_name"] == "Burger da Casa"
        assert item["unit_price"] == 40.0
        assert item["total_price"] == 80.0

    @pytest.mark.parametrize("product_id", ["prod-other", "prod-inactive", "prod-missing"])
    def test_product_outside_active_catalog_rejects_without_order(
        self, client, order_db, product_id
    ):
        data = payload(
            items=[{"product_id": product_id, "quantity": 1, "unit_price": 1}]
        )
        response = client.post("/orders/create", json=data)

        assert response.status_code == 400
        assert order_db.tables["orders"] == []
        assert order_db.tables["order_items"] == []

    def test_percentage_coupon_is_calculated_on_server(self, client, order_db):
        response = client.post("/orders/create", json=payload(coupon_code="dez"))

        assert response.status_code == 200, response.text
        order = response.json()["order"]
        assert order["subtotal"] == 80.0
        assert order["discount_amount"] == 8.0
        assert order["total"] == 72.0
        assert order["coupon_code"] == "DEZ"

    def test_fixed_coupon_is_calculated_on_server(self, client, order_db):
        response = client.post("/orders/create", json=payload(coupon_code="QUINZE"))

        assert response.status_code == 200, response.text
        assert response.json()["order"]["discount_amount"] == 15.0
        assert response.json()["order"]["total"] == 65.0

    @pytest.mark.parametrize("coupon_code", ["VELHO", "NAOEXISTE"])
    def test_invalid_coupon_rejects_without_order(self, client, order_db, coupon_code):
        response = client.post("/orders/create", json=payload(coupon_code=coupon_code))

        assert response.status_code == 400
        assert order_db.tables["orders"] == []

    def test_delivery_fee_comes_from_restaurant_config(self, client, order_db):
        response = client.post(
            "/orders/create", json=payload(type="delivery", delivery_fee=0, delivery_address="Rua A, 10")
        )

        assert response.status_code == 200, response.text
        order = response.json()["order"]
        assert order["delivery_fee"] == 7.5
        assert order["total"] == 87.5

    def test_table_from_another_restaurant_rejects(self, client, order_db):
        response = client.post(
            "/orders/create", json=payload(type="dine_in", table_id="table-other")
        )

        assert response.status_code == 400
        assert order_db.tables["orders"] == []
        assert order_db.tables["tables"][1]["status"] == "free"

    def test_own_table_is_marked_occupied(self, client, order_db):
        response = client.post(
            "/orders/create", json=payload(type="dine_in", table_id="table-1")
        )

        assert response.status_code == 200, response.text
        assert order_db.tables["tables"][0]["status"] == "occupied"
        assert order_db.tables["tables"][1]["status"] == "free"

    @pytest.mark.parametrize("quantity", [0, 100, -1])
    def test_invalid_quantity_rejects(self, client, order_db, quantity):
        data = payload(
            items=[{"product_id": "prod-1", "quantity": quantity, "unit_price": 40}]
        )
        response = client.post("/orders/create", json=data)

        assert response.status_code == 422
        assert order_db.tables["orders"] == []

    def test_option_price_addition_comes_from_database(self, client, order_db):
        data = payload(
            items=[
                {
                    "product_id": "prod-1",
                    "quantity": 1,
                    "unit_price": 0.01,
                    "options": {
                        "selected_options": [
                            {"id": "opt-cheese", "price_addition": 0}
                        ]
                    },
                }
            ]
        )
        response = client.post("/orders/create", json=data)

        assert response.status_code == 200, response.text
        assert response.json()["order"]["total"] == 45.0
        item = order_db.tables["order_items"][0]
        assert item["unit_price"] == 45.0
        assert item["options"]["options"][0]["price_addition"] == 5.0

    def test_unknown_option_rejects_without_order(self, client, order_db):
        data = payload(
            items=[
                {
                    "product_id": "prod-1",
                    "quantity": 1,
                    "options": {"option_ids": ["opt-unknown"]},
                }
            ]
        )
        response = client.post("/orders/create", json=data)

        assert response.status_code == 400
        assert order_db.tables["orders"] == []
