"""OC-03: base de eventos externos, idempotencia e saude das integracoes.

Todos os testes sao mockados (sem rede real). Cobrem:
- registro unico/idempotente e tabela ausente sem derrubar webhook;
- assinatura invalida rejeita antes de registrar/processar;
- payload malformado responde erro generico sem vazar detalhe;
- erro de processamento marca o evento como erro e responde 500 generico;
- evento repetido nao duplica efeito (pagamento, mensagem, pedido);
- endpoint interno de saude: 401 sem auth, resumo por provedor autenticado.
"""

import hashlib
import hmac
import json
import logging
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import external_events
import router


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

    def gte(self, field, value):
        self.filters.append(
            lambda row, f=field, v=value: row.get(f) is not None and row.get(f) >= v
        )
        return self

    def lt(self, field, value):
        self.filters.append(
            lambda row, f=field, v=value: row.get(f) is not None and row.get(f) < v
        )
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

    def execute(self):
        if self.table in self.db.fail_tables:
            raise RuntimeError(
                f"relation public.{self.table} does not exist (database detail)"
            )
        rows = self._rows()
        if self.operation == "insert":
            entries = self.payload if isinstance(self.payload, list) else [self.payload]
            inserted = []
            for entry in entries:
                row = deepcopy(entry)
                self.db.seq += 1
                row.setdefault("id", f"{self.table}-{self.db.seq}")
                if self.table == "external_events":
                    key = (row.get("provedor"), row.get("identificador_externo"))
                    if any(
                        (r.get("provedor"), r.get("identificador_externo")) == key
                        for r in rows
                    ):
                        raise RuntimeError(
                            "duplicate key value violates unique constraint "
                            "external_events_provedor_external_unique"
                        )
                rows.append(row)
                inserted.append(deepcopy(row))
            self.db.inserts.append((self.table, deepcopy(inserted)))
            return FakeResponse(inserted)
        if self.operation == "update":
            updated = []
            for row in self._filtered(rows):
                row.update(deepcopy(self.payload))
                updated.append(deepcopy(row))
            self.db.updates.append((self.table, deepcopy(self.payload), len(updated)))
            return FakeResponse(updated)
        result = [deepcopy(row) for row in self._filtered(rows)]
        if self.order_by:
            result.sort(
                key=lambda row: str(row.get(self.order_by) or ""),
                reverse=self.order_desc,
            )
        if self.limit_value is not None:
            result = result[: self.limit_value]
        return FakeResponse(result)


class FakeDB:
    def __init__(self, tables=None, fail_tables=(), fail_first_order_insert=False):
        self.tables = deepcopy(tables or {})
        self.fail_tables = set(fail_tables)
        self.fail_first_order_insert = fail_first_order_insert
        self.seq = 0
        self.inserts = []
        self.updates = []

    def from_(self, table):
        query = FakeQuery(self, table)
        if table == "orders" and self.fail_first_order_insert:
            original_execute = query.execute

            def execute():
                if query.operation == "insert" and self.fail_first_order_insert:
                    self.fail_first_order_insert = False
                    raise RuntimeError("orders insert failed with database detail")
                return original_execute()

            query.execute = execute
        return query


class RaceLostDB(FakeDB):
    """Simula outra entrega ganhando a corrida na atualizacao condicional."""

    def from_(self, table):
        query = super().from_(table)
        if table == "external_events":
            original_execute = query.execute

            def execute():
                if query.operation == "update":
                    return FakeResponse([])
                return original_execute()

            query.execute = execute
        return query


def now_iso(minutes_ago=0):
    return (
        datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)
    ).isoformat()


def restaurant(**config):
    base = {
        "whatsapp": "5511888888888",
        "telegram_chat_id": "456",
        "facebook": {"page_id": "page-1", "page_token": "page-token"},
        "uber_eats": {"store_id": "store-1"},
    }
    base.update(config)
    return {
        "id": "rest-1",
        "name": "Casa Um",
        "slug": "casa-um",
        "active": True,
        "deleted_at": None,
        "config_json": {"whatsapp": "5511888888888", "integrations": base},
    }


def whatsapp_body(message_id="msg-1", text="Ola"):
    return {
        "phone": "5511999999999",
        "text": text,
        "instancePhone": "5511888888888",
        "instanceId": "inst-1",
        "messageId": message_id,
    }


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


def meta_signature(secret, payload):
    digest = hmac.new(secret.encode(), payload, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


class TestExternalEventsLayer:
    def test_register_is_idempotent_and_stores_raw_payload(self):
        db = FakeDB({"external_events": []})
        payload = {"phone": "5511999999999", "text": "oi", "messageId": "msg-1"}

        first = external_events.register_event(
            db,
            provider="mercadopago",
            event_type="payment",
            external_id="evt-1",
            payload=payload,
        )
        second = external_events.register_event(
            db,
            provider="mercado_pago",
            event_type="payment",
            external_id="evt-1",
            payload=payload,
        )

        assert first.available and not first.duplicate
        assert first.provider == "mercado_pago"
        assert first.event_id
        assert second.duplicate and second.event_id == first.event_id
        rows = db.tables["external_events"]
        assert len(rows) == 1
        assert rows[0]["provedor"] == "mercado_pago"
        assert rows[0]["status"] == "recebido"
        assert rows[0]["payload"] == payload

    def test_missing_table_logs_and_does_not_raise(self, caplog):
        db = FakeDB({"external_events": []}, fail_tables={"external_events"})
        caplog.set_level(logging.WARNING)

        registration = external_events.register_event(
            db,
            provider="whatsapp",
            event_type="message",
            external_id="evt-missing-1",
            payload={"secret": "payload-secret"},
        )

        assert registration.available is False
        assert registration.duplicate is False
        assert "external_events unavailable" in caplog.text
        assert "whatsapp" in caplog.text
        assert "evt-missing-1" in caplog.text
        assert "RuntimeError" in caplog.text
        assert "payload-secret" not in caplog.text
        assert external_events.mark_processed(db, registration) is False
        assert external_events.mark_error(db, registration, RuntimeError("x")) is False
        assert external_events.mark_ignored(db, registration) is False

    def test_mark_functions_update_status_without_leaking_detail(self):
        db = FakeDB({"external_events": []})
        registration = external_events.register_event(
            db,
            provider="stripe",
            event_type="payment_intent.succeeded",
            external_id="evt-2",
            payload={"id": "evt-2"},
        )

        assert external_events.mark_error(
            db, registration, RuntimeError("secret internal detail")
        )
        row = db.tables["external_events"][0]
        assert row["status"] == "erro"
        assert row["mensagem_erro"] == "RuntimeError"
        assert "secret internal detail" not in str(row)
        assert row["tentativas"] == 1

        assert external_events.mark_processed(
            db, registration, restaurant_id="rest-1"
        )
        assert row["status"] == "processado"
        assert row["mensagem_erro"] is None
        assert row["restaurant_id"] == "rest-1"

        assert external_events.mark_ignored(db, registration)
        assert row["status"] == "ignorado"


class TestWebhookEnvelope:
    def test_stripe_repeated_event_does_not_duplicate_effect(self):
        event = {
            "id": "evt_stripe_1",
            "type": "payment_intent.succeeded",
            "data": {
                "object": {
                    "amount_received": 8750,
                    "currency": "brl",
                    "metadata": {"order_id": "order-1"},
                }
            },
        }
        raw = json.dumps(event).encode()
        db = FakeDB({"orders": [order_row()], "external_events": []})

        with (
            patch(
                "payments.verify_stripe_webhook",
                new=AsyncMock(return_value=event),
            ),
            patch("router.get_admin_db", return_value=db),
        ):
            first = router_test_client().post(
                "/webhook/stripe",
                content=raw,
                headers={"stripe-signature": "sig"},
            )
            second = router_test_client().post(
                "/webhook/stripe",
                content=raw,
                headers={"stripe-signature": "sig"},
            )

        assert first.status_code == 200, first.text
        assert first.json() == {"status": "ok"}
        assert second.status_code == 200, second.text
        assert second.json() == {"status": "duplicate"}

        order_updates = [u for u in db.updates if u[0] == "orders"]
        assert len(order_updates) == 1
        assert db.tables["orders"][0]["payment_status"] == "paid"

        events = db.tables["external_events"]
        assert len(events) == 1
        assert events[0]["provedor"] == "stripe"
        assert events[0]["identificador_externo"] == "evt_stripe_1"
        assert events[0]["tipo_evento"] == "payment_intent.succeeded"
        assert events[0]["payload"] == event
        assert events[0]["status"] == "processado"
        assert events[0]["restaurant_id"] == "rest-1"

    def test_stripe_invalid_signature_rejects_before_db_or_processing(self):
        with (
            patch(
                "payments.verify_stripe_webhook",
                new=AsyncMock(return_value=None),
            ),
            patch("router.get_admin_db") as get_db,
        ):
            response = router_test_client().post(
                "/webhook/stripe",
                content=b'{"id":"evt-1"}',
                headers={"stripe-signature": "bad"},
            )

        assert response.status_code == 400
        assert response.json() == {"detail": "Invalid signature"}
        get_db.assert_not_called()

    def test_mercadopago_invalid_signature_rejects_before_db(self):
        with (
            patch(
                "payments.verify_mercadopago_webhook",
                new=AsyncMock(return_value=False),
            ),
            patch("router.get_admin_db") as get_db,
        ):
            response = router_test_client().post(
                "/webhook/mercadopago",
                json={"topic": "payment", "resource": "pay-1"},
                headers={"x-signature": "bad", "x-request-id": "req-1"},
            )

        assert response.status_code == 400
        assert "Invalid signature" in response.text
        get_db.assert_not_called()

    def test_whatsapp_invalid_signature_rejects_without_processing(
        self, monkeypatch
    ):
        monkeypatch.setenv("WHATSAPP_WEBHOOK_SECRET", "wa-secret")
        db = FakeDB(
            {"restaurants": [restaurant()], "external_events": []}
        )
        send = AsyncMock()
        with (
            patch("router.get_admin_db", return_value=db),
            patch("router.send_wa_menu_link", send),
        ):
            response = router_test_client().post(
                "/webhook/whatsapp",
                json=whatsapp_body(),
                headers={"x-webhook-secret": "wrong"},
            )

        assert response.status_code == 401
        send.assert_not_awaited()
        assert db.tables["external_events"] == []

    def test_malformed_payload_returns_generic_error_without_detail(
        self, monkeypatch
    ):
        monkeypatch.setenv("WHATSAPP_WEBHOOK_SECRET", "wa-secret")
        with patch("router.get_admin_db") as get_db:
            response = router_test_client().post(
                "/webhook/whatsapp",
                content=b'{"broken": ',
                headers={
                    "x-webhook-secret": "wa-secret",
                    "content-type": "application/json",
                },
            )

        assert response.status_code == 400
        assert response.json() == {"detail": "Invalid JSON body"}
        assert "JSONDecodeError" not in response.text
        assert "Expecting" not in response.text
        assert "line" not in response.text.lower()
        get_db.assert_not_called()

    def test_processing_error_marks_event_error_and_returns_generic_500(
        self, monkeypatch, caplog
    ):
        monkeypatch.setenv("WHATSAPP_WEBHOOK_SECRET", "wa-secret")
        caplog.set_level(logging.ERROR)
        db = FakeDB(
            {
                "restaurants": [restaurant()],
                "external_events": [],
            }
        )
        send = AsyncMock(side_effect=RuntimeError("secret internal detail"))
        with (
            patch("router.get_admin_db", return_value=db),
            patch("router.send_wa_menu_link", send),
        ):
            response = router_test_client().post(
                "/webhook/whatsapp",
                json=whatsapp_body(message_id="msg-err-1"),
                headers={"x-webhook-secret": "wa-secret"},
            )

        assert response.status_code == 500
        assert response.json() == {"detail": "Internal server error"}
        assert "secret internal detail" not in response.text
        assert "secret internal detail" not in caplog.text
        event = db.tables["external_events"][0]
        assert event["identificador_externo"] == "msg-err-1"
        assert event["status"] == "erro"
        assert event["mensagem_erro"] == "RuntimeError"
        assert event["restaurant_id"] == "rest-1"
        assert event["payload"] == whatsapp_body(message_id="msg-err-1")

    def test_webhook_continues_when_events_table_is_missing(
        self, monkeypatch, caplog
    ):
        monkeypatch.setenv("WHATSAPP_WEBHOOK_SECRET", "wa-secret")
        caplog.set_level(logging.WARNING)
        db = FakeDB(
            {"restaurants": [restaurant()], "external_events": []},
            fail_tables={"external_events"},
        )
        send = AsyncMock()
        payload = whatsapp_body(message_id="msg-no-table", text="segredo-do-cliente")
        with (
            patch("router.get_admin_db", return_value=db),
            patch("router.send_wa_menu_link", send),
        ):
            response = router_test_client().post(
                "/webhook/whatsapp",
                json=payload,
                headers={"x-webhook-secret": "wa-secret"},
            )

        assert response.status_code == 200, response.text
        assert response.json()["status"] == "sent"
        send.assert_awaited_once()
        assert "external_events unavailable" in caplog.text
        assert "msg-no-table" in caplog.text
        assert "RuntimeError" in caplog.text
        assert "segredo-do-cliente" not in caplog.text

    def test_whatsapp_repeated_event_does_not_send_twice(self, monkeypatch):
        monkeypatch.setenv("WHATSAPP_WEBHOOK_SECRET", "wa-secret")
        db = FakeDB(
            {"restaurants": [restaurant()], "external_events": []}
        )
        send = AsyncMock()
        body = whatsapp_body(message_id="msg-repeat")
        with (
            patch("router.get_admin_db", return_value=db),
            patch("router.send_wa_menu_link", send),
        ):
            first = router_test_client().post(
                "/webhook/whatsapp",
                json=body,
                headers={"x-webhook-secret": "wa-secret"},
            )
            second = router_test_client().post(
                "/webhook/whatsapp",
                json=body,
                headers={"x-webhook-secret": "wa-secret"},
            )

        assert first.status_code == 200, first.text
        assert first.json()["status"] == "sent"
        assert second.status_code == 200, second.text
        assert second.json() == {"status": "duplicate"}
        assert send.await_count == 1
        events = db.tables["external_events"]
        assert len(events) == 1
        assert events[0]["provedor"] == "whatsapp"
        assert events[0]["tipo_evento"] == "message"
        assert events[0]["status"] == "processado"
        assert events[0]["restaurant_id"] == "rest-1"

    def test_telegram_registers_and_dedupes(self, monkeypatch):
        monkeypatch.setenv("TELEGRAM_WEBHOOK_SECRET", "tg-secret")
        db = FakeDB(
            {"restaurants": [restaurant()], "external_events": []}
        )
        send = AsyncMock()
        body = {
            "update_id": 123,
            "message": {"chat": {"id": 456}, "text": "Oi"},
        }
        headers = {"x-telegram-bot-api-secret-token": "tg-secret"}
        with (
            patch("router.get_admin_db", return_value=db),
            patch("router.send_tg_menu_link", send),
        ):
            first = router_test_client().post(
                "/webhook/telegram", json=body, headers=headers
            )
            second = router_test_client().post(
                "/webhook/telegram", json=body, headers=headers
            )

        assert first.status_code == 200, first.text
        assert first.json()["status"] == "sent"
        assert second.json() == {"status": "duplicate"}
        assert send.await_count == 1
        event = db.tables["external_events"][0]
        assert event["provedor"] == "telegram"
        assert event["identificador_externo"] == "123"
        assert event["tipo_evento"] == "message"
        assert event["status"] == "processado"
        assert event["restaurant_id"] == "rest-1"

    def test_meta_webhook_verifies_signature_and_dedupes(self, monkeypatch):
        secret = "meta-secret"
        monkeypatch.setenv("META_WEBHOOK_SECRET", secret)
        db = FakeDB(
            {"restaurants": [restaurant()], "external_events": []}
        )
        send = AsyncMock()
        body = {
            "object": "page",
            "entry": [
                {
                    "id": "page-1",
                    "messaging": [
                        {
                            "sender": {"id": "psid-1"},
                            "message": {"mid": "mid-1", "text": "Oi"},
                        }
                    ],
                }
            ],
        }
        raw = json.dumps(body).encode()
        headers = {
            "x-hub-signature-256": meta_signature(secret, raw),
            "content-type": "application/json",
        }
        with (
            patch("router.get_admin_db", return_value=db),
            patch("router.send_facebook_menu_link", send),
        ):
            first = router_test_client().post(
                "/webhook/facebook", content=raw, headers=headers
            )
            second = router_test_client().post(
                "/webhook/facebook", content=raw, headers=headers
            )

        assert first.status_code == 200, first.text
        assert first.json() == {"status": "ok"}
        assert second.json() == {"status": "duplicate"}
        assert send.await_count == 1
        event = db.tables["external_events"][0]
        assert event["provedor"] == "meta"
        assert event["identificador_externo"] == "mid-1"
        assert event["tipo_evento"] == "page"
        assert event["status"] == "processado"
        assert event["restaurant_id"] == "rest-1"

    def test_meta_invalid_signature_rejects_before_db(self, monkeypatch):
        monkeypatch.setenv("META_WEBHOOK_SECRET", "meta-secret")
        raw = b'{"object":"page","entry":[]}'
        with patch("router.get_admin_db") as get_db:
            response = router_test_client().post(
                "/webhook/facebook",
                content=raw,
                headers={"x-hub-signature-256": "sha256=deadbeef"},
            )

        assert response.status_code == 401
        get_db.assert_not_called()

    def test_ubereats_repeated_event_does_not_duplicate_order(self, monkeypatch):
        monkeypatch.setenv("UBEREATS_WEBHOOK_SECRET", "ue-secret")
        db = FakeDB(
            {
                "restaurants": [restaurant()],
                "orders": [],
                "external_events": [],
            }
        )
        body = {
            "event": "order.created",
            "store_id": "store-1",
            "data": {
                "order_id": "ue-1",
                "total": 10,
                "customer": {"name": "Ana"},
            },
        }
        with patch("router.get_admin_db", return_value=db):
            first = router_test_client().post(
                "/webhook/ubereats?secret=ue-secret", json=body
            )
            second = router_test_client().post(
                "/webhook/ubereats?secret=ue-secret", json=body
            )

        assert first.status_code == 200, first.text
        assert first.json() == {"status": "ok"}
        assert second.json() == {"status": "duplicate"}
        assert len(db.tables["orders"]) == 1
        event = db.tables["external_events"][0]
        assert event["provedor"] == "ubereats"
        assert event["status"] == "processado"
        assert event["restaurant_id"] == "rest-1"

    def test_retry_after_error_reprocesses_and_effect_happens_once(
        self, monkeypatch
    ):
        monkeypatch.setenv("UBEREATS_WEBHOOK_SECRET", "ue-secret")
        db = FakeDB(
            {
                "restaurants": [restaurant()],
                "orders": [],
                "external_events": [],
            },
            fail_first_order_insert=True,
        )
        body = {
            "event": "order.created",
            "store_id": "store-1",
            "data": {
                "order_id": "ue-retry-1",
                "total": 10,
                "customer": {"name": "Ana"},
            },
        }
        with patch("router.get_admin_db", return_value=db):
            first = router_test_client().post(
                "/webhook/ubereats?secret=ue-secret", json=body
            )
            event = db.tables["external_events"][0]
            assert event["status"] == "erro"
            assert event["tentativas"] == 1
            assert event["mensagem_erro"] == "RuntimeError"
            assert db.tables["orders"] == []

            second = router_test_client().post(
                "/webhook/ubereats?secret=ue-secret", json=body
            )

        assert first.status_code == 500
        assert first.json() == {"detail": "Internal server error"}
        assert "database detail" not in first.text
        assert second.status_code == 200, second.text
        assert second.json() == {"status": "ok"}

        assert len(db.tables["orders"]) == 1
        assert db.tables["orders"][0]["external_id"] == "ue-retry-1"
        event = db.tables["external_events"][0]
        assert event["status"] == "processado"
        assert event["tentativas"] == 2
        assert event["mensagem_erro"] is None
        assert event["processado_em"] is not None
        assert event["restaurant_id"] == "rest-1"

    def test_retry_after_processed_returns_duplicate_without_effect(
        self, monkeypatch
    ):
        monkeypatch.setenv("WHATSAPP_WEBHOOK_SECRET", "wa-secret")
        db = FakeDB(
            {"restaurants": [restaurant()], "external_events": []}
        )
        send = AsyncMock()
        body = whatsapp_body(message_id="msg-processed-1")
        with (
            patch("router.get_admin_db", return_value=db),
            patch("router.send_wa_menu_link", send),
        ):
            first = router_test_client().post(
                "/webhook/whatsapp",
                json=body,
                headers={"x-webhook-secret": "wa-secret"},
            )
            event_before = deepcopy(db.tables["external_events"][0])
            second = router_test_client().post(
                "/webhook/whatsapp",
                json=body,
                headers={"x-webhook-secret": "wa-secret"},
            )

        assert first.status_code == 200, first.text
        assert first.json()["status"] == "sent"
        assert second.status_code == 200, second.text
        assert second.json() == {"status": "duplicate"}
        assert send.await_count == 1
        event = db.tables["external_events"][0]
        assert event["status"] == "processado"
        assert event["tentativas"] == event_before["tentativas"]
        assert event["recebido_em"] == event_before["recebido_em"]

    def test_retry_after_ignored_returns_duplicate(self, monkeypatch):
        monkeypatch.setenv("TELEGRAM_WEBHOOK_SECRET", "tg-secret")
        db = FakeDB(
            {"restaurants": [restaurant()], "external_events": []}
        )
        send = AsyncMock()
        body = {
            "update_id": 999,
            "message": {"chat": {"id": 777}, "text": "Oi"},
        }
        headers = {"x-telegram-bot-api-secret-token": "tg-secret"}
        with (
            patch("router.get_admin_db", return_value=db),
            patch("router.send_tg_menu_link", send),
        ):
            first = router_test_client().post(
                "/webhook/telegram", json=body, headers=headers
            )
            second = router_test_client().post(
                "/webhook/telegram", json=body, headers=headers
            )

        assert first.status_code == 200, first.text
        assert first.json()["status"] == "ignored"
        assert second.status_code == 200, second.text
        assert second.json() == {"status": "duplicate"}
        assert send.await_count == 0
        event = db.tables["external_events"][0]
        assert event["status"] == "ignorado"
        assert event["tentativas"] == 0

    def test_recent_received_event_returns_duplicate_without_reprocessing(
        self, monkeypatch
    ):
        monkeypatch.setenv("WHATSAPP_WEBHOOK_SECRET", "wa-secret")
        body = whatsapp_body(message_id="msg-recent")
        db = FakeDB(
            {
                "restaurants": [restaurant()],
                "external_events": [
                    {
                        "id": "seed-recent",
                        "provedor": "whatsapp",
                        "tipo_evento": "message",
                        "identificador_externo": "msg-recent",
                        "restaurant_id": None,
                        "payload": {"old": True},
                        "status": "recebido",
                        "mensagem_erro": None,
                        "tentativas": 0,
                        "recebido_em": now_iso(1),
                        "processado_em": None,
                        "atualizado_em": now_iso(1),
                    }
                ],
            }
        )
        send = AsyncMock()
        with (
            patch("router.get_admin_db", return_value=db),
            patch("router.send_wa_menu_link", send),
        ):
            response = router_test_client().post(
                "/webhook/whatsapp",
                json=body,
                headers={"x-webhook-secret": "wa-secret"},
            )

        assert response.status_code == 200, response.text
        assert response.json() == {"status": "duplicate"}
        assert send.await_count == 0
        event = db.tables["external_events"][0]
        assert event["status"] == "recebido"
        assert event["tentativas"] == 0
        assert event["payload"] == {"old": True}

    def test_stale_received_event_is_reprocessed(self, monkeypatch):
        monkeypatch.setenv("WHATSAPP_WEBHOOK_SECRET", "wa-secret")
        body = whatsapp_body(message_id="msg-stale", text="novo texto")
        old_time = now_iso(6)
        db = FakeDB(
            {
                "restaurants": [restaurant()],
                "external_events": [
                    {
                        "id": "seed-stale",
                        "provedor": "whatsapp",
                        "tipo_evento": "message",
                        "identificador_externo": "msg-stale",
                        "restaurant_id": None,
                        "payload": {"old": True},
                        "status": "recebido",
                        "mensagem_erro": None,
                        "tentativas": 0,
                        "recebido_em": old_time,
                        "processado_em": None,
                        "atualizado_em": old_time,
                    }
                ],
            }
        )
        send = AsyncMock()
        with (
            patch("router.get_admin_db", return_value=db),
            patch("router.send_wa_menu_link", send),
        ):
            response = router_test_client().post(
                "/webhook/whatsapp",
                json=body,
                headers={"x-webhook-secret": "wa-secret"},
            )

        assert response.status_code == 200, response.text
        assert response.json()["status"] == "sent"
        assert send.await_count == 1
        event = db.tables["external_events"][0]
        assert event["id"] == "seed-stale"
        assert event["status"] == "processado"
        assert event["tentativas"] == 1
        assert event["mensagem_erro"] is None
        assert event["payload"] == body
        assert event["recebido_em"] > old_time
        assert event["restaurant_id"] == "rest-1"

    def test_repeated_failure_increments_tentativas_each_retry(
        self, monkeypatch, caplog
    ):
        monkeypatch.setenv("WHATSAPP_WEBHOOK_SECRET", "wa-secret")
        caplog.set_level(logging.ERROR)
        db = FakeDB(
            {"restaurants": [restaurant()], "external_events": []}
        )
        send = AsyncMock(side_effect=RuntimeError("secret internal detail"))
        body = whatsapp_body(message_id="msg-fail-repeat")
        responses = []
        attempts_after = []
        with (
            patch("router.get_admin_db", return_value=db),
            patch("router.send_wa_menu_link", send),
        ):
            for _ in range(3):
                responses.append(
                    router_test_client().post(
                        "/webhook/whatsapp",
                        json=body,
                        headers={"x-webhook-secret": "wa-secret"},
                    )
                )
                event = db.tables["external_events"][0]
                attempts_after.append(
                    (
                        event["status"],
                        event["tentativas"],
                        event["mensagem_erro"],
                    )
                )

        for expected_attempts, response in enumerate(responses, start=1):
            assert response.status_code == 500
            assert response.json() == {"detail": "Internal server error"}
            assert "secret internal detail" not in response.text
        assert attempts_after == [
            ("erro", 1, "RuntimeError"),
            ("erro", 2, "RuntimeError"),
            ("erro", 3, "RuntimeError"),
        ]
        assert len(db.tables["external_events"]) == 1
        assert send.await_count == 3
        assert "secret internal detail" not in caplog.text

    def test_retry_claim_race_lost_returns_duplicate(self):
        db = RaceLostDB(
            {
                "external_events": [
                    {
                        "id": "event-error",
                        "provedor": "whatsapp",
                        "tipo_evento": "message",
                        "identificador_externo": "msg-race",
                        "restaurant_id": "rest-1",
                        "payload": {"old": True},
                        "status": "erro",
                        "mensagem_erro": "RuntimeError",
                        "tentativas": 1,
                        "recebido_em": now_iso(2),
                        "processado_em": now_iso(2),
                        "atualizado_em": now_iso(2),
                    }
                ]
            }
        )

        registration = external_events.register_event(
            db,
            provider="whatsapp",
            event_type="message",
            external_id="msg-race",
            payload={"new": True},
        )

        assert registration.duplicate is True
        assert registration.available is True
        assert registration.tentativas == 1
        row = db.tables["external_events"][0]
        assert row["status"] == "erro"
        assert row["tentativas"] == 1
        assert row["payload"] == {"old": True}


class TestIntegrationHealth:
    def _events(self):
        return [
            {
                "id": "e1",
                "provedor": "whatsapp",
                "tipo_evento": "message",
                "identificador_externo": "m1",
                "restaurant_id": "rest-1",
                "payload": {"text": "oi"},
                "status": "processado",
                "mensagem_erro": None,
                "tentativas": 0,
                "recebido_em": now_iso(180),
                "processado_em": now_iso(179),
                "atualizado_em": now_iso(179),
            },
            {
                "id": "e2",
                "provedor": "whatsapp",
                "tipo_evento": "message",
                "identificador_externo": "m2",
                "restaurant_id": "rest-1",
                "payload": {"text": "oi 2"},
                "status": "erro",
                "mensagem_erro": "RuntimeError",
                "tentativas": 1,
                "recebido_em": now_iso(60),
                "processado_em": now_iso(60),
                "atualizado_em": now_iso(60),
            },
            {
                "id": "e3",
                "provedor": "stripe",
                "tipo_evento": "payment_intent.succeeded",
                "identificador_externo": "evt-old",
                "restaurant_id": "rest-1",
                "payload": {"secret": "raw-stripe-payload"},
                "status": "recebido",
                "mensagem_erro": None,
                "tentativas": 0,
                "recebido_em": now_iso(60 * 48),
                "processado_em": None,
                "atualizado_em": now_iso(60 * 48),
            },
            {
                "id": "e4",
                "provedor": "whatsapp",
                "tipo_evento": "message",
                "identificador_externo": "m4",
                "restaurant_id": "rest-2",
                "payload": {"text": "outro restaurante"},
                "status": "processado",
                "mensagem_erro": None,
                "tentativas": 0,
                "recebido_em": now_iso(1),
                "processado_em": now_iso(1),
                "atualizado_em": now_iso(1),
            },
            {
                "id": "e5",
                "provedor": "fiscal",
                "tipo_evento": "nfce",
                "identificador_externo": "f1",
                "restaurant_id": "rest-1",
                "payload": {"secret": "raw-fiscal-payload"},
                "status": "processado",
                "mensagem_erro": None,
                "tentativas": 0,
                "recebido_em": now_iso(30),
                "processado_em": now_iso(29),
                "atualizado_em": now_iso(29),
            },
        ]

    def test_health_without_authentication_is_401(self, monkeypatch):
        monkeypatch.delenv("INTEGRATIONS_HEALTH_API_KEY", raising=False)
        with patch("router.get_admin_db") as get_db:
            no_auth = router_test_client().get("/internal/integrations/health")
            wrong_key = router_test_client().get(
                "/internal/integrations/health",
                headers={"X-Internal-Api-Key": "wrong"},
            )

        assert no_auth.status_code == 401
        assert wrong_key.status_code == 401
        get_db.assert_not_called()

    def test_health_with_internal_key_returns_summary_without_payload(
        self, monkeypatch
    ):
        monkeypatch.setenv("INTEGRATIONS_HEALTH_API_KEY", "health-key")
        db = FakeDB({"external_events": self._events()})
        with patch("router.get_admin_db", return_value=db):
            response = router_test_client().get(
                "/internal/integrations/health",
                headers={"X-Internal-Api-Key": "health-key"},
            )

        assert response.status_code == 200, response.text
        body = response.json()
        assert body["window_hours"] == 24
        providers = {p["provedor"]: p for p in body["provedores"]}
        assert set(providers) == set(external_events.PROVIDERS)

        whatsapp = providers["whatsapp"]
        assert whatsapp["total_24h"] == 3
        assert whatsapp["contagem_24h"] == {
            "recebido": 0,
            "processado": 2,
            "erro": 1,
            "ignorado": 0,
        }
        assert whatsapp["ultimo_evento"]["evento_id"] == "e4"
        assert whatsapp["ultimo_erro"]["evento_id"] == "e2"
        assert whatsapp["ultimo_erro"]["mensagem_erro"] == "RuntimeError"

        stripe = providers["stripe"]
        assert stripe["total_24h"] == 0
        assert stripe["ultimo_evento"]["evento_id"] == "e3"
        assert stripe["ultimo_erro"] is None

        assert "payload" not in response.text
        assert "raw-stripe-payload" not in response.text
        assert "raw-fiscal-payload" not in response.text

    def test_health_with_admin_jwt_is_scoped_to_admin_restaurant(
        self, monkeypatch
    ):
        monkeypatch.delenv("INTEGRATIONS_HEALTH_API_KEY", raising=False)
        db = FakeDB({"external_events": self._events()})
        identity = {
            "id": "user-1",
            "email": "admin@example.com",
            "restaurant_id": "rest-1",
            "role": "admin",
        }
        with (
            patch("router.get_admin_db", return_value=db),
            patch(
                "router.require_user",
                new=AsyncMock(return_value=identity),
            ),
        ):
            response = router_test_client().get(
                "/internal/integrations/health",
                headers={"Authorization": "Bearer test-token"},
            )

        assert response.status_code == 200, response.text
        providers = {p["provedor"]: p for p in response.json()["provedores"]}
        assert providers["whatsapp"]["total_24h"] == 2
        assert providers["whatsapp"]["ultimo_evento"]["evento_id"] == "e2"
        assert providers["whatsapp"]["contagem_24h"] == {
            "recebido": 0,
            "processado": 1,
            "erro": 1,
            "ignorado": 0,
        }

    def test_health_with_non_admin_identity_is_403(self, monkeypatch):
        monkeypatch.delenv("INTEGRATIONS_HEALTH_API_KEY", raising=False)
        identity = {
            "id": "user-2",
            "email": "waiter@example.com",
            "restaurant_id": "rest-1",
            "role": "waiter",
        }
        with (
            patch("router.get_admin_db") as get_db,
            patch("router.require_user", new=AsyncMock(return_value=identity)),
        ):
            response = router_test_client().get(
                "/internal/integrations/health",
                headers={"Authorization": "Bearer test-token"},
            )

        assert response.status_code == 403
        get_db.assert_not_called()

    def test_health_table_unavailable_returns_generic_503(
        self, monkeypatch, caplog
    ):
        monkeypatch.setenv("INTEGRATIONS_HEALTH_API_KEY", "health-key")
        caplog.set_level(logging.WARNING)
        db = FakeDB(
            {"external_events": []}, fail_tables={"external_events"}
        )
        with patch("router.get_admin_db", return_value=db):
            response = router_test_client().get(
                "/internal/integrations/health",
                headers={"X-Internal-Api-Key": "health-key"},
            )

        assert response.status_code == 503
        assert response.json() == {
            "detail": "Integration events unavailable"
        }
        assert "does not exist" not in response.text
        assert "external_events summary unavailable" in caplog.text
        assert "RuntimeError" in caplog.text


def router_test_client():
    from fastapi.testclient import TestClient

    from main import app

    app.dependency_overrides = {}
    return TestClient(app)
