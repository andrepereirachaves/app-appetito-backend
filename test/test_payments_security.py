"""Security item 3: payment amount is bound to the stored order.

Payable states: payment_status in {None, "", "pending", "unpaid"}
and status not in {cancelled, canceled, completed,
delivered}, with total > 0. Everything else is rejected before any
provider call. Signed webhooks whose amount/currency/order do not match
are acknowledged with HTTP 200 (no provider retry loop) but never mark
the order paid.
"""

from copy import deepcopy
from unittest.mock import AsyncMock, patch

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

    def neq(self, field, value):
        self.filters.append(lambda row, f=field, v=value: row.get(f) != v)
        return self

    def is_(self, field, value):
        if value == "null":
            self.filters.append(lambda row, f=field: row.get(f) is None)
        else:
            self.filters.append(lambda row, f=field, v=value: row.get(f) == v)
        return self

    def limit(self, value):
        self.limit_value = value
        return self

    def update(self, data):
        self.operation = "update"
        self.payload = data
        return self

    def _filtered(self):
        rows = self.db.tables.setdefault(self.table, [])
        return [row for row in rows if all(check(row) for check in self.filters)]

    def execute(self):
        if self.operation == "update":
            updated = []
            for row in self._filtered():
                row.update(deepcopy(self.payload))
                updated.append(deepcopy(row))
            self.db.updates.append((self.table, deepcopy(self.payload), len(updated)))
            return MockResponse(updated)
        result = [deepcopy(row) for row in self._filtered()]
        if self.limit_value is not None:
            result = result[: self.limit_value]
        return MockResponse(result)


class FakeDB:
    def __init__(self, orders):
        self.tables = {"orders": deepcopy(orders)}
        self.updates = []

    def from_(self, table):
        return FakeQuery(self, table)


def make_order(**overrides):
    order = {
        "id": "order-1",
        "restaurant_id": "rest-1",
        "total": 87.50,
        "payment_status": None,
        "status": "new",
        "deleted_at": None,
    }
    order.update(overrides)
    return order


@pytest.fixture(autouse=True)
def tracking_token_ok():
    # /payments/create exige o token de acompanhamento (BDD S5);
    # estes testes cobrem o valor, o token tem teste próprio.
    with patch("router._require_order_tracking_token", return_value=None):
        yield


@pytest.fixture
def payment_db():
    db = FakeDB([make_order()])
    with (
        patch("router.get_admin_db", return_value=db),
        patch("router.dedupe", return_value=False),
    ):
        yield db


@pytest.fixture
def stripe_create():
    mock = AsyncMock(
        return_value={
            "provider": "stripe",
            "session_id": "cs_test_1",
            "checkout_url": "https://example.invalid/checkout",
            "status": "pending",
        }
    )
    with patch("router.create_stripe_checkout_session", mock):
        yield mock


@pytest.fixture
def mp_create():
    mock = AsyncMock(
        return_value={
            "provider": "mercadopago",
            "preference_id": "pref-1",
            "init_point": "https://example.invalid/pay",
            "status": "pending",
        }
    )
    with patch("router.create_mercadopago_payment", mock):
        yield mock


class TestCreatePayment:
    def test_tampered_amount_is_ignored_and_order_total_wins(
        self, client, payment_db, stripe_create
    ):
        response = client.post(
            "/payments/create",
            json={"provider": "stripe", "order_id": "order-1", "amount_cents": 1},
        )

        assert response.status_code == 200, response.text
        assert stripe_create.await_args.kwargs["amount_cents"] == 8750
        assert stripe_create.await_args.kwargs["order_id"] == "order-1"
        assert response.json()["amount_cents"] == 8750
        assert response.json()["currency"] == "BRL"

    def test_mercadopago_also_uses_order_total(self, client, payment_db, mp_create):
        response = client.post(
            "/payments/create",
            json={
                "provider": "mercadopago",
                "order_id": "order-1",
                "amount_cents": 999999,
            },
        )

        assert response.status_code == 200, response.text
        assert mp_create.await_args.kwargs["amount_cents"] == 8750

    def test_missing_order_never_calls_provider(self, client, payment_db, stripe_create):
        response = client.post(
            "/payments/create",
            json={"provider": "stripe", "order_id": "order-missing", "amount_cents": 8750},
        )

        assert response.status_code == 404
        stripe_create.assert_not_awaited()

    @pytest.mark.parametrize(
        "overrides",
        [
            {"payment_status": "paid"},
            {"payment_status": "refunded"},
            {"status": "cancelled"},
            {"status": "completed"},
            {"total": 0},
            {"deleted_at": "2026-12-15T00:00:00Z"},
        ],
    )
    def test_non_payable_order_rejects_without_provider(
        self, client, stripe_create, overrides
    ):
        db = FakeDB([make_order(**overrides)])
        with patch("router.get_admin_db", return_value=db):
            response = client.post(
                "/payments/create",
                json={"provider": "stripe", "order_id": "order-1"},
            )

        assert response.status_code in (404, 409)
        stripe_create.assert_not_awaited()

    @pytest.mark.parametrize("payment_status", [None, "pending", "unpaid"])
    def test_payable_payment_statuses_are_accepted(
        self, client, stripe_create, payment_status
    ):
        db = FakeDB([make_order(payment_status=payment_status)])
        with patch("router.get_admin_db", return_value=db):
            response = client.post(
                "/payments/create",
                json={"provider": "stripe", "order_id": "order-1"},
            )

        assert response.status_code == 200, response.text

    def test_invalid_provider_rejects(self, client, payment_db, stripe_create):
        response = client.post(
            "/payments/create",
            json={"provider": "pix-direto", "order_id": "order-1", "amount_cents": 1},
        )

        assert response.status_code == 422
        stripe_create.assert_not_awaited()

    def test_provider_error_is_generic(self, client, payment_db):
        failing = AsyncMock(
            return_value={"error": "secret provider detail", "provider": "stripe"}
        )
        with patch("router.create_stripe_checkout_session", failing):
            response = client.post(
                "/payments/create",
                json={"provider": "stripe", "order_id": "order-1"},
            )

        assert response.status_code == 502
        assert "secret provider detail" not in response.text


def stripe_event(amount=8750, currency="brl", order_id="order-1"):
    return {
        "type": "payment_intent.succeeded",
        "data": {
            "object": {
                "amount_received": amount,
                "amount": amount,
                "currency": currency,
                "metadata": {"order_id": order_id},
            }
        },
    }


class TestStripeWebhook:
    def post_event(self, client, event):
        with patch(
            "payments.verify_stripe_webhook",
            new=AsyncMock(return_value=event),
        ):
            return client.post(
                "/webhook/stripe",
                content=b"{}",
                headers={"stripe-signature": "test"},
            )

    def test_correct_amount_and_currency_marks_paid(self, client, payment_db):
        response = self.post_event(client, stripe_event())

        assert response.status_code == 200, response.text
        order = payment_db.tables["orders"][0]
        assert order["payment_status"] == "paid"
        assert order["status"] == "preparing"

    @pytest.mark.parametrize(
        "event",
        [
            stripe_event(amount=100),
            stripe_event(amount=999999),
            stripe_event(currency="usd"),
            stripe_event(order_id="order-missing"),
        ],
    )
    def test_mismatch_never_marks_paid(self, client, payment_db, event):
        response = self.post_event(client, event)

        # Signed but non-matching events are acked to avoid retry loops.
        assert response.status_code == 200, response.text
        order = payment_db.tables["orders"][0]
        assert order["payment_status"] is None
        assert order["status"] == "new"
        assert payment_db.updates == []

    def test_repeated_webhook_for_paid_order_is_safe(self, client, payment_db):
        first = self.post_event(client, stripe_event())
        second = self.post_event(client, stripe_event())

        assert first.status_code == 200
        assert second.status_code == 200
        order = payment_db.tables["orders"][0]
        assert order["payment_status"] == "paid"
        assert len(payment_db.updates) == 1

    def test_cancelled_order_is_not_marked_paid(self, client):
        db = FakeDB([make_order(status="cancelled")])
        with (
            patch("router.get_admin_db", return_value=db),
            patch("router.dedupe", return_value=False),
        ):
            response = self.post_event(client, stripe_event())

        assert response.status_code == 200
        assert db.tables["orders"][0]["payment_status"] is None
        assert db.updates == []


class FakeMPResponse:
    status_code = 200

    def __init__(self, payment):
        self._payment = payment

    def json(self):
        return self._payment


def mp_client(payment):
    class FakeAsyncClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url, headers=None):
            return FakeMPResponse(payment)

    return FakeAsyncClient


def mp_payment(amount=87.50, currency="BRL", order_id="order-1", status="approved"):
    return {
        "status": status,
        "external_reference": order_id,
        "transaction_amount": amount,
        "currency_id": currency,
    }


class TestMercadoPagoWebhook:
    def post_payment(self, client, payment):
        with (
            patch(
                "payments.verify_mercadopago_webhook",
                new=AsyncMock(return_value=True),
            ),
            patch("router.httpx.AsyncClient", mp_client(payment)),
        ):
            return client.post(
                "/webhook/mercadopago",
                json={"topic": "payment", "resource": "pay-1"},
                headers={"x-signature": "test", "x-request-id": "req-1"},
            )

    def test_correct_amount_and_currency_marks_paid(self, client, payment_db):
        response = self.post_payment(client, mp_payment())

        assert response.status_code == 200, response.text
        order = payment_db.tables["orders"][0]
        assert order["payment_status"] == "paid"
        assert order["status"] == "preparing"

    @pytest.mark.parametrize(
        "payment",
        [
            mp_payment(amount=1.00),
            mp_payment(currency="USD"),
            mp_payment(order_id="order-missing"),
            mp_payment(status="pending"),
        ],
    )
    def test_mismatch_never_marks_paid(self, client, payment_db, payment):
        response = self.post_payment(client, payment)

        assert response.status_code == 200, response.text
        order = payment_db.tables["orders"][0]
        assert order["payment_status"] is None
        assert order["status"] == "new"
        assert payment_db.updates == []

    def test_repeated_webhook_for_paid_order_is_safe(self, client, payment_db):
        first = self.post_payment(client, mp_payment())
        second = self.post_payment(client, mp_payment())

        assert first.status_code == 200
        assert second.status_code == 200
        assert payment_db.tables["orders"][0]["payment_status"] == "paid"
        assert len(payment_db.updates) == 1
