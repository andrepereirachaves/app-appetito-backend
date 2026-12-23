"""OC-04: Pix via Mercado Pago, always priced by the stored order.

All tests are mocked: no real network, no real credential. They cover the
provider interface, charge creation, webhook idempotency/signature, amount
and currency divergence, expiration/replacement, refunds and the tracking
token protection on the status endpoint.
"""

import asyncio
import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest

import payment_provider
import pix_payments
import router
from mercado_pago_provider import MercadoPagoProvider
from payment_provider import (
    PaymentProviderError,
    PaymentProviderNotConfigured,
    PixCharge,
    PixRefund,
    ProviderWebhookEvent,
)

SECRET = "test-tracking-secret-not-a-real-key"


class FakeResponse:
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
        self.order_by = None
        self.order_desc = False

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

    def in_(self, field, values):
        allowed = set(values)
        self.filters.append(lambda row, f=field, a=allowed: row.get(f) in a)
        return self

    def order(self, field, desc=False, **kwargs):
        self.order_by = field
        self.order_desc = bool(kwargs.get("desc", desc))
        return self

    def limit(self, value):
        self.limit_value = value
        return self

    def insert(self, data):
        self.operation = "insert"
        self.payload = data
        return self

    def update(self, data):
        self.operation = "update"
        self.payload = data
        return self

    def delete(self):
        self.operation = "delete"
        return self

    def _rows(self):
        return self.db.tables.setdefault(self.table, [])

    def _filtered(self, rows):
        return [row for row in rows if all(check(row) for check in self.filters)]

    def _check_insert_constraints(self, rows, row):
        if self.table == "external_events":
            for existing in rows:
                if (
                    existing.get("provedor") == row.get("provedor")
                    and existing.get("identificador_externo")
                    == row.get("identificador_externo")
                ):
                    raise RuntimeError("duplicate key external_events")
        if self.table == "payment_charges" and row.get("status") in (
            "creating",
            "pending",
        ):
            for existing in rows:
                if (
                    existing.get("order_id") == row.get("order_id")
                    and existing.get("status") in ("creating", "pending")
                ):
                    raise RuntimeError("duplicate active charge")
        if self.table == "payment_refunds":
            for existing in rows:
                if existing.get("charge_id") == row.get("charge_id"):
                    raise RuntimeError("duplicate refund")

    def execute(self):
        rows = self._rows()
        if self.operation == "insert":
            entries = self.payload if isinstance(self.payload, list) else [self.payload]
            inserted = []
            for entry in entries:
                row = deepcopy(entry)
                row.setdefault("id", f"{self.table}-{len(rows) + 1}")
                self._check_insert_constraints(rows, row)
                rows.append(row)
                inserted.append(deepcopy(row))
            return FakeResponse(inserted)
        if self.operation == "update":
            updated = []
            for row in self._filtered(rows):
                row.update(deepcopy(self.payload))
                updated.append(deepcopy(row))
            self.db.updates.append((self.table, deepcopy(self.payload), len(updated)))
            return FakeResponse(updated)
        if self.operation == "delete":
            doomed = {id(row) for row in self._filtered(rows)}
            self.db.tables[self.table] = [row for row in rows if id(row) not in doomed]
            return FakeResponse([])

        result = [deepcopy(row) for row in self._filtered(rows)]
        if self.order_by:
            result.sort(
                key=lambda row: row.get(self.order_by) or "",
                reverse=self.order_desc,
            )
        if self.limit_value is not None:
            result = result[: self.limit_value]
        return FakeResponse(result)


class FakeDB:
    def __init__(self, tables=None):
        self.tables = deepcopy(tables or {})
        self.updates = []

    def from_(self, table):
        return FakeQuery(self, table)


class FakeProvider:
    name = "mercado_pago"

    def __init__(self, *, remote=None, event=None, refund=None, create=None):
        self.remote = remote
        self.event = event
        self.refund = refund
        self.create = create
        self.create_calls = []
        self.get_calls = []
        self.refund_calls = []

    async def create_pix_charge(self, **kwargs):
        self.create_calls.append(kwargs)
        if self.create is not None:
            return self.create
        return PixCharge(
            provider=self.name,
            external_id="mp-new",
            status="pending",
            amount_cents=kwargs["amount_cents"],
            currency=kwargs["currency"],
            copy_paste_code="000201TEST",
            qr_code_base64="ZmFrZS1xcg==",
            ticket_url="https://example.invalid/ticket",
            expires_at=kwargs["expires_at"],
            order_reference=kwargs["order_id"],
        )

    async def get_charge(self, external_id):
        self.get_calls.append(external_id)
        return self.remote

    async def refund_charge(self, **kwargs):
        self.refund_calls.append(kwargs)
        return self.refund

    async def interpret_webhook(self, payload, headers, data_id_query=None):
        return self.event


def now_iso(offset_seconds=0):
    return (datetime.now(UTC) + timedelta(seconds=offset_seconds)).isoformat().replace(
        "+00:00", "Z"
    )


def order_row(**overrides):
    row = {
        "id": "order-1",
        "restaurant_id": "rest-1",
        "total": 87.50,
        "payment_status": None,
        "status": "new",
        "deleted_at": None,
    }
    row.update(overrides)
    return row


def charge_row(**overrides):
    row = {
        "id": "charge-1",
        "order_id": "order-1",
        "restaurant_id": "rest-1",
        "provider": "mercado_pago",
        "external_id": "mp-1",
        "status": "pending",
        "amount_cents": 8750,
        "currency": "BRL",
        "description": "Pedido Appetito",
        "copy_paste_code": "000201TEST",
        "qr_code_base64": "ZmFrZS1xcg==",
        "ticket_url": "https://example.invalid/ticket",
        "expires_at": now_iso(900),
        "paid_at": None,
        "refunded_at": None,
        "failure_reason": None,
        "created_at": now_iso(-10),
        "updated_at": now_iso(-10),
    }
    row.update(overrides)
    return row


def token_for(order_id="order-1"):
    return router._issue_order_tracking_token(order_id)


def tracking_headers(order_id="order-1"):
    return {"X-Order-Tracking-Token": token_for(order_id)}


def webhook_event(event_id="notif-1", resource_id="mp-1"):
    body = {"type": "payment", "action": "payment.updated", "data": {"id": resource_id}}
    return ProviderWebhookEvent(
        provider="mercado_pago",
        event_id=event_id,
        event_type="payment.updated",
        resource_id=resource_id,
        payload=body,
        is_payment=True,
    )


@pytest.fixture
def tracking_env(monkeypatch):
    monkeypatch.setenv("ORDER_TRACKING_SECRET", SECRET)
    return SECRET


class TestProviderInterface:
    def test_factory_selects_mercado_pago_and_fails_closed_for_unknown(
        self, monkeypatch
    ):
        monkeypatch.delenv("PIX_PROVIDER", raising=False)
        assert isinstance(
            payment_provider.get_payment_provider(), MercadoPagoProvider
        )

        monkeypatch.setenv("PIX_PROVIDER", "pix-direto")
        with pytest.raises(PaymentProviderNotConfigured):
            payment_provider.get_payment_provider()

    def test_adapter_sends_order_amount_and_pix_fields(self, monkeypatch):
        monkeypatch.setenv("MERCADO_PAGO_ACCESS_TOKEN", "test-token-not-real")
        monkeypatch.setenv("PIX_WEBHOOK_URL", "https://backend.example/webhook/mercadopago")
        captured = {}

        class FakeHTTPResponse:
            status_code = 201

            def json(self):
                return {
                    "id": "mp-1",
                    "status": "pending",
                    "transaction_amount": 87.5,
                    "currency_id": "BRL",
                    "external_reference": "order-1",
                    "date_of_expiration": "2026-12-16T15:30:00.000Z",
                    "point_of_interaction": {
                        "transaction_data": {
                            "qr_code": "000201TEST",
                            "qr_code_base64": "ZmFrZS1xcg==",
                            "ticket_url": "https://example.invalid/ticket",
                        }
                    },
                }

        class FakeAsyncClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def post(self, url, headers=None, json=None):
                captured["url"] = url
                captured["headers"] = headers
                captured["json"] = json
                return FakeHTTPResponse()

        with patch(
            "mercado_pago_provider.httpx.AsyncClient", FakeAsyncClient
        ):
            charge = asyncio.run(
                MercadoPagoProvider().create_pix_charge(
                    order_id="order-1",
                    restaurant_id="rest-1",
                    amount_cents=8750,
                    currency="BRL",
                    description="Pedido Appetito",
                    expires_at="2026-12-16T15:30:00Z",
                    idempotency_key="pix-charge-1",
                )
            )

        assert charge.external_id == "mp-1"
        assert charge.amount_cents == 8750
        assert charge.copy_paste_code == "000201TEST"
        assert captured["json"]["transaction_amount"] == 87.5
        assert captured["json"]["payment_method_id"] == "pix"
        assert captured["json"]["external_reference"] == "order-1"
        assert captured["json"]["metadata"] == {
            "order_id": "order-1",
            "restaurant_id": "rest-1",
        }
        assert captured["json"]["notification_url"] == (
            "https://backend.example/webhook/mercadopago"
        )
        assert captured["headers"]["X-Idempotency-Key"] == "pix-charge-1"

    def test_adapter_webhook_normalizes_payment_notification(self):
        raw = json.dumps(
            {
                "id": "notif-1",
                "action": "payment.updated",
                "type": "payment",
                "data": {"id": "mp-1"},
            }
        ).encode()

        with patch(
            "payments.verify_mercadopago_webhook",
            new=AsyncMock(return_value=True),
        ):
            event = asyncio.run(
                MercadoPagoProvider().interpret_webhook(
                    raw, {"x-signature": "sig", "x-request-id": "req"}
                )
            )

        assert event is not None
        assert event.event_id == "notif-1"
        assert event.resource_id == "mp-1"
        assert event.is_payment is True
        assert event.payload["type"] == "payment"


class TestPixChargeCreation:
    def test_uses_stored_order_total_and_ignores_no_client_value(
        self, client, tracking_env
    ):
        db = FakeDB(
            {
                "orders": [order_row()],
                "payment_charges": [],
                "payment_refunds": [],
                "external_events": [],
                "legal_consents": [
                    {"user_id": "user-1", "document_type": "terms", "document_version": "1.0"},
                    {"user_id": "user-1", "document_type": "privacy", "document_version": "1.0"},
                ],
            }
        )
        provider = FakeProvider()
        with (
            patch("router.get_admin_db", return_value=db),
            patch(
                "payment_provider.get_payment_provider", return_value=provider
            ),
        ):
            response = client.post(
                "/payments/pix",
                json={"order_id": "order-1"},
                headers=tracking_headers(),
            )

        assert response.status_code == 200, response.text
        assert provider.create_calls[0]["amount_cents"] == 8750
        assert provider.create_calls[0]["currency"] == "BRL"
        assert db.tables["payment_charges"][0]["amount_cents"] == 8750
        assert response.json()["copy_paste_code"] == "000201TEST"
        assert response.json()["status"] == "pending"

    def test_client_amount_or_discount_is_rejected(self, client, tracking_env):
        provider = FakeProvider()
        with (
            patch("router.get_admin_db") as get_db,
            patch(
                "payment_provider.get_payment_provider", return_value=provider
            ),
        ):
            response = client.post(
                "/payments/pix",
                json={
                    "order_id": "order-1",
                    "amount_cents": 1,
                    "discount_cents": 100,
                },
                headers=tracking_headers(),
            )

        assert response.status_code == 422
        get_db.assert_not_called()
        assert provider.create_calls == []

    @pytest.mark.parametrize(
        "overrides,hint,expected",
        [
            ({"payment_status": "paid"}, None, 409),
            ({"status": "cancelled"}, None, 409),
            ({}, "rest-2", 409),
        ],
    )
    def test_non_payable_or_other_restaurant_never_calls_provider(
        self, client, tracking_env, overrides, hint, expected
    ):
        db = FakeDB(
            {
                "orders": [order_row(**overrides)],
                "payment_charges": [],
                "payment_refunds": [],
                "external_events": [],
                "legal_consents": [
                    {"user_id": "user-1", "document_type": "terms", "document_version": "1.0"},
                    {"user_id": "user-1", "document_type": "privacy", "document_version": "1.0"},
                ],
            }
        )
        provider = FakeProvider()
        body = {"order_id": "order-1"}
        if hint:
            body["restaurant_id"] = hint
        with (
            patch("router.get_admin_db", return_value=db),
            patch(
                "payment_provider.get_payment_provider", return_value=provider
            ),
        ):
            response = client.post(
                "/payments/pix", json=body, headers=tracking_headers()
            )

        assert response.status_code == expected
        assert provider.create_calls == []
        assert db.tables["payment_charges"] == []

    def test_expired_charge_is_replaced_without_duplicating_active_charge(
        self, client, tracking_env
    ):
        expired = charge_row(
            id="charge-old", status="pending", expires_at=now_iso(-60)
        )
        db = FakeDB(
            {
                "orders": [order_row()],
                "payment_charges": [expired],
                "payment_refunds": [],
                "external_events": [],
                "legal_consents": [
                    {"user_id": "user-1", "document_type": "terms", "document_version": "1.0"},
                    {"user_id": "user-1", "document_type": "privacy", "document_version": "1.0"},
                ],
            }
        )
        provider = FakeProvider()
        with (
            patch("router.get_admin_db", return_value=db),
            patch(
                "payment_provider.get_payment_provider", return_value=provider
            ),
        ):
            response = client.post(
                "/payments/pix",
                json={"order_id": "order-1"},
                headers=tracking_headers(),
            )

        assert response.status_code == 200, response.text
        charges = db.tables["payment_charges"]
        assert len(charges) == 2
        assert {row["status"] for row in charges} == {"expired", "pending"}
        assert len(provider.create_calls) == 1
        assert response.json()["charge_id"] != "charge-old"

    def test_existing_pending_charge_is_returned_without_new_provider_call(
        self, client, tracking_env
    ):
        db = FakeDB(
            {
                "orders": [order_row()],
                "payment_charges": [charge_row()],
                "payment_refunds": [],
                "external_events": [],
                "legal_consents": [
                    {"user_id": "user-1", "document_type": "terms", "document_version": "1.0"},
                    {"user_id": "user-1", "document_type": "privacy", "document_version": "1.0"},
                ],
            }
        )
        provider = FakeProvider()
        with (
            patch("router.get_admin_db", return_value=db),
            patch(
                "payment_provider.get_payment_provider", return_value=provider
            ),
        ):
            response = client.post(
                "/payments/pix",
                json={"order_id": "order-1"},
                headers=tracking_headers(),
            )

        assert response.status_code == 200, response.text
        assert response.json()["charge_id"] == "charge-1"
        assert provider.create_calls == []


class TestMercadoPagoWebhook:
    def post(self, client, body=None, headers=None):
        return client.post(
            "/webhook/mercadopago",
            json=body or {"type": "payment", "data": {"id": "mp-1"}},
            headers=headers or {"x-signature": "sig", "x-request-id": "req"},
        )

    def test_paid_webhook_marks_order_and_charge_paid(self, client, tracking_env):
        db = FakeDB(
            {
                "orders": [order_row()],
                "payment_charges": [charge_row()],
                "payment_refunds": [],
                "external_events": [],
                "legal_consents": [
                    {"user_id": "user-1", "document_type": "terms", "document_version": "1.0"},
                    {"user_id": "user-1", "document_type": "privacy", "document_version": "1.0"},
                ],
            }
        )
        remote = PixCharge(
            provider="mercado_pago",
            external_id="mp-1",
            status="paid",
            amount_cents=8750,
            currency="BRL",
            order_reference="order-1",
        )
        provider = FakeProvider(remote=remote, event=webhook_event())
        with (
            patch("router.get_admin_db", return_value=db),
            patch(
                "payment_provider.get_payment_provider", return_value=provider
            ),
        ):
            response = self.post(client)

        assert response.status_code == 200, response.text
        assert response.json() == {"status": "ok"}
        assert db.tables["orders"][0]["payment_status"] == "paid"
        assert db.tables["orders"][0]["status"] == "preparing"
        assert db.tables["payment_charges"][0]["status"] == "paid"
        event = db.tables["external_events"][0]
        assert event["status"] == "processado"
        assert event["restaurant_id"] == "rest-1"

    def test_repeated_webhook_does_not_duplicate_effect(self, client, tracking_env):
        db = FakeDB(
            {
                "orders": [order_row()],
                "payment_charges": [charge_row()],
                "payment_refunds": [],
                "external_events": [],
                "legal_consents": [
                    {"user_id": "user-1", "document_type": "terms", "document_version": "1.0"},
                    {"user_id": "user-1", "document_type": "privacy", "document_version": "1.0"},
                ],
            }
        )
        remote = PixCharge(
            provider="mercado_pago",
            external_id="mp-1",
            status="paid",
            amount_cents=8750,
            currency="BRL",
            order_reference="order-1",
        )
        provider = FakeProvider(remote=remote, event=webhook_event())
        with (
            patch("router.get_admin_db", return_value=db),
            patch(
                "payment_provider.get_payment_provider", return_value=provider
            ),
        ):
            first = self.post(client)
            second = self.post(client)

        assert first.status_code == 200
        assert first.json() == {"status": "ok"}
        assert second.status_code == 200
        assert second.json() == {"status": "duplicate"}
        order_updates = [u for u in db.updates if u[0] == "orders"]
        assert len(order_updates) == 1
        assert len(provider.get_calls) == 1
        assert len(db.tables["external_events"]) == 1

    def test_invalid_signature_rejects_before_db_or_processing(self, client):
        with (
            patch(
                "payments.verify_mercadopago_webhook",
                new=AsyncMock(return_value=False),
            ),
            patch("router.get_admin_db") as get_db,
        ):
            response = self.post(client)

        assert response.status_code == 400
        assert response.json() == {"detail": "Invalid signature"}
        get_db.assert_not_called()

    @pytest.mark.parametrize(
        "remote,reason",
        [
            (
                PixCharge(
                    provider="mercado_pago",
                    external_id="mp-1",
                    status="paid",
                    amount_cents=100,
                    currency="BRL",
                    order_reference="order-1",
                ),
                "amount_mismatch",
            ),
            (
                PixCharge(
                    provider="mercado_pago",
                    external_id="mp-1",
                    status="paid",
                    amount_cents=8750,
                    currency="USD",
                    order_reference="order-1",
                ),
                "currency_mismatch",
            ),
        ],
    )
    def test_amount_or_currency_divergence_never_marks_paid(
        self, client, tracking_env, remote, reason
    ):
        db = FakeDB(
            {
                "orders": [order_row()],
                "payment_charges": [charge_row()],
                "payment_refunds": [],
                "external_events": [],
                "legal_consents": [
                    {"user_id": "user-1", "document_type": "terms", "document_version": "1.0"},
                    {"user_id": "user-1", "document_type": "privacy", "document_version": "1.0"},
                ],
            }
        )
        provider = FakeProvider(remote=remote, event=webhook_event())
        with (
            patch("router.get_admin_db", return_value=db),
            patch(
                "payment_provider.get_payment_provider", return_value=provider
            ),
        ):
            response = self.post(client)

        assert response.status_code == 200, response.text
        assert response.json() == {"status": "ignored"}
        assert db.tables["orders"][0]["payment_status"] is None
        assert db.tables["orders"][0]["status"] == "new"
        assert not [u for u in db.updates if u[0] == "orders"]
        assert db.tables["payment_charges"][0]["status"] == "failed"
        assert db.tables["payment_charges"][0]["failure_reason"] == reason
        event = db.tables["external_events"][0]
        assert event["status"] == "ignorado"
        assert event["mensagem_erro"] == reason

    def test_provider_failure_marks_event_error_and_returns_generic_500(
        self, client, tracking_env, caplog
    ):
        db = FakeDB(
            {
                "orders": [order_row()],
                "payment_charges": [charge_row()],
                "payment_refunds": [],
                "external_events": [],
                "legal_consents": [
                    {"user_id": "user-1", "document_type": "terms", "document_version": "1.0"},
                    {"user_id": "user-1", "document_type": "privacy", "document_version": "1.0"},
                ],
            }
        )

        class FailingProvider(FakeProvider):
            async def get_charge(self, external_id):
                self.get_calls.append(external_id)
                raise PaymentProviderError("provider_network_error")

        provider = FailingProvider(event=webhook_event())
        with (
            patch("router.get_admin_db", return_value=db),
            patch(
                "payment_provider.get_payment_provider", return_value=provider
            ),
        ):
            response = self.post(client)

        assert response.status_code == 500
        assert response.json() == {"detail": "Internal server error"}
        assert "provider_network_error" not in response.text
        assert db.tables["orders"][0]["payment_status"] is None
        event = db.tables["external_events"][0]
        assert event["status"] == "erro"
        assert event["mensagem_erro"] == "provider_network_error"


class TestPixStatus:
    def test_wrong_tracking_token_does_not_expose_order(self, client, tracking_env):
        with patch("router.get_admin_db") as get_db:
            response = client.get(
                "/payments/pix/order-1",
                headers=tracking_headers("order-2"),
            )

        assert response.status_code == 401
        assert response.json() == {"detail": "Unauthorized"}
        get_db.assert_not_called()
        assert "87.5" not in response.text

    def test_valid_token_returns_only_charge_fields(self, client, tracking_env):
        db = FakeDB(
            {
                "orders": [order_row(payment_status="paid", status="preparing")],
                "payment_charges": [
                    charge_row(status="paid", paid_at=now_iso(-5))
                ],
                "payment_refunds": [],
                "external_events": [],
                "legal_consents": [
                    {"user_id": "user-1", "document_type": "terms", "document_version": "1.0"},
                    {"user_id": "user-1", "document_type": "privacy", "document_version": "1.0"},
                ],
            }
        )
        with patch("router.get_admin_db", return_value=db):
            response = client.get(
                "/payments/pix/order-1", headers=tracking_headers()
            )

        assert response.status_code == 200, response.text
        body = response.json()
        assert body["status"] == "paid"
        assert body["amount_cents"] == 8750
        assert body["copy_paste_code"] == "000201TEST"
        for forbidden in (
            "customer_cpf",
            "delivery_address",
            "notes",
            "restaurant_id",
            "external_id",
        ):
            assert forbidden not in body


class TestPixRefund:
    def test_refund_is_logged_and_reflected_in_order(self, client, tracking_env):
        db = FakeDB(
            {
                "orders": [order_row(payment_status="paid", status="preparing")],
                "payment_charges": [charge_row(status="paid")],
                "payment_refunds": [],
                "external_events": [],
                "legal_consents": [
                    {"user_id": "user-1", "document_type": "terms", "document_version": "1.0"},
                    {"user_id": "user-1", "document_type": "privacy", "document_version": "1.0"},
                ],
            }
        )
        refund = PixRefund(
            provider="mercado_pago",
            external_id="refund-1",
            status="refunded",
            amount_cents=8750,
            currency="BRL",
        )
        provider = FakeProvider(refund=refund)
        with (
            patch("router.get_admin_db", return_value=db),
            patch(
                "router.require_user",
                new=AsyncMock(
                    return_value={
                        "id": "user-1",
                        "email": "admin@example.invalid",
                        "restaurant_id": "rest-1",
                        "role": "admin",
                    }
                ),
            ),
            patch(
                "payment_provider.get_payment_provider", return_value=provider
            ),
        ):
            response = client.post(
                "/payments/pix/refund",
                json={"charge_id": "charge-1"},
                headers={"Authorization": "Bearer test"},
            )

        assert response.status_code == 200, response.text
        assert response.json()["status"] == "refunded"
        assert db.tables["orders"][0]["payment_status"] == "refunded"
        assert db.tables["payment_charges"][0]["status"] == "refunded"
        assert len(db.tables["payment_refunds"]) == 1
        assert provider.refund_calls[0]["amount_cents"] == 8750

        with (
            patch("router.get_admin_db", return_value=db),
            patch(
                "router.require_user",
                new=AsyncMock(
                    return_value={
                        "id": "user-1",
                        "email": "admin@example.invalid",
                        "restaurant_id": "rest-1",
                        "role": "admin",
                    }
                ),
            ),
            patch(
                "payment_provider.get_payment_provider", return_value=provider
            ),
        ):
            second = client.post(
                "/payments/pix/refund",
                json={"charge_id": "charge-1"},
                headers={"Authorization": "Bearer test"},
            )

        assert second.status_code == 200, second.text
        assert len(provider.refund_calls) == 1

    def test_partial_refund_amount_is_rejected(self, client, tracking_env):
        with patch("router.get_admin_db") as get_db:
            response = client.post(
                "/payments/pix/refund",
                json={"charge_id": "charge-1", "amount_cents": 100},
                headers={"Authorization": "Bearer test"},
            )

        assert response.status_code == 422
        get_db.assert_not_called()
