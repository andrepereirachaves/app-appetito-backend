"""Assinatura Mercado Pago: API e banco sempre mockados, sem cobrança."""
import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta

import pytest

import mercado_pago_subscriptions as billing
from external_events import register_event
from stripe_subscriptions import SubscriptionError


class Response:
    def __init__(self, data):
        self.data = data


class Query:
    def __init__(self, db, table):
        self.db, self.table = db, table
        self.filters, self.action, self.payload = [], "select", None
        self.limit_value = None

    def select(self, *args, **kwargs):
        return self

    def eq(self, key, value):
        self.filters.append(lambda row, k=key, v=value: row.get(k) == v)
        return self

    def lt(self, key, value):
        self.filters.append(lambda row, k=key, v=value: (row.get(k) or "") < v)
        return self

    def limit(self, value):
        self.limit_value = value
        return self

    def order(self, *args, **kwargs):
        return self

    def insert(self, payload):
        self.action, self.payload = "insert", payload
        return self

    def update(self, payload):
        self.action, self.payload = "update", payload
        return self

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
                    row.get("provedor") == item.get("provedor")
                    and row.get("identificador_externo")
                    == item.get("identificador_externo")
                    for row in self.db.tables[self.table]
                ):
                    raise RuntimeError("unique external event")
                row = {"id": f"{self.table}-{len(self.db.tables[self.table]) + 1}",
                       **deepcopy(item)}
                self.db.tables[self.table].append(row)
                created.append(deepcopy(row))
            return Response(created)
        if self.action == "upsert":
            key = self.conflict
            values = {field: self.payload.get(field) for field in key.split(",")}
            found = next(
                (row for row in self.db.tables.setdefault(self.table, [])
                 if all(row.get(field) == value for field, value in values.items())),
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
            return Response([deepcopy(row) for row in rows])
        if self.limit_value is not None:
            rows = rows[: self.limit_value]
        return Response([deepcopy(row) for row in rows])


class FakeDB:
    def __init__(self, tables=None):
        self.tables = deepcopy(tables or {})

    def from_(self, table):
        return Query(self, table)


class FakeMP:
    def __init__(self):
        self.preapprovals = {}
        self.invoices = {}
        self.payments = {}
        self.created = []
        self.updated = []
        self.validated = []

    def validate_plan(self, plan):
        self.validated.append(plan["code"])

    def create_preapproval(self, *, payload, idempotency_key):
        self.created.append((payload, idempotency_key))
        return {"id": "preapproval-1", "status": "pending",
                "init_point": "https://checkout.example.invalid/preapproval-1"}

    def get_preapproval(self, preapproval_id):
        return deepcopy(self.preapprovals[preapproval_id])

    def update_preapproval(self, preapproval_id, *, payload, idempotency_key):
        self.updated.append((preapproval_id, payload, idempotency_key))
        return {"id": preapproval_id, **payload}

    def get_authorized_payment(self, invoice_id):
        return deepcopy(self.invoices[str(invoice_id)])

    def create_pix_payment(self, *, payload, idempotency_key):
        self.created.append((payload, idempotency_key))
        return {
            "id": 123456,
            "status": "pending",
            "point_of_interaction": {"transaction_data": {
                "qr_code": "pix-copia-e-cola",
                "qr_code_base64": "base64",
                "ticket_url": "https://checkout.example.invalid/pix/123456",
            }},
        }

    def get_payment(self, payment_id):
        return deepcopy(self.payments[str(payment_id)])


def catalog():
    return {
        "essencial": {"name": "Essencial", "amount_cents": 7700, "currency": "brl"},
        "atendimento-ia": {"name": "Atendimento IA", "amount_cents": 15700,
                           "currency": "brl"},
        "completo": {"name": "Completo", "amount_cents": 25700, "currency": "brl"},
    }


def set_config(monkeypatch):
    monkeypatch.setenv("MERCADO_PAGO_SUBSCRIPTION_PLANS_JSON", json.dumps(catalog()))
    monkeypatch.setenv("MERCADO_PAGO_ACCESS_TOKEN", "TEST-fake-only")
    monkeypatch.setenv("SUBSCRIPTION_TRIAL_DAYS", "14")
    monkeypatch.setenv("SUBSCRIPTION_GRACE_DAYS", "7")
    monkeypatch.delenv("SUBSCRIPTION_PROVIDER", raising=False)


def seed_db(status="pending", plan_code="essencial"):
    return FakeDB({
        "restaurant_subscriptions": [{
            "restaurant_id": "restaurant-1", "provider": "mercado_pago",
            "provider_customer_id": "999", "provider_subscription_id": "preapproval-1",
            "provider_status": "authorized", "stripe_customer_id": None,
            "stripe_subscription_id": None, "plan_code": plan_code,
            "status": status, "past_due_since": None,
            "current_period_end": "2027-01-15T00:00:00+00:00",
            "cancel_at_period_end": False,
        }],
        "restaurants": [{"id": "restaurant-1", "subscription_status": status,
                         "subscription_plan_code": plan_code}],
        "subscription_invoices": [], "subscription_changes": [],
        "external_events": [],
    })


def preapproval(status="authorized", amount=77.0, plan_code="essencial", **extra):
    data = {
        "id": "preapproval-1", "status": status, "payer_id": 999,
        "external_reference": f"appetito-sub:restaurant-1:{plan_code}",
        "auto_recurring": {
            "frequency": 1, "frequency_type": "months",
            "transaction_amount": amount, "currency_id": "BRL",
        },
        "next_payment_date": "2027-01-15T00:00:00+00:00",
    }
    data.update(extra)
    return data


def handle(db, provider, topic, resource_id, event_id):
    registration = register_event(
        db, provider="mercado_pago", event_type=topic,
        external_id=event_id, payload={"type": topic, "data": {"id": resource_id}},
    )
    if registration.duplicate:
        return "duplicate", None
    return billing.process_webhook(
        db, provider, topic=topic, resource_id=resource_id,
        registration=registration,
    )


def test_provider_padrao_e_mercado_pago_e_reversao_stripe(monkeypatch):
    monkeypatch.delenv("SUBSCRIPTION_PROVIDER", raising=False)
    assert billing.subscription_provider_name() == "mercado_pago"
    monkeypatch.setenv("SUBSCRIPTION_PROVIDER", "stripe")
    assert billing.subscription_provider_name() == "stripe"
    monkeypatch.setenv("SUBSCRIPTION_PROVIDER", "outro")
    with pytest.raises(SubscriptionError):
        billing.subscription_provider_name()


def test_catalogo_reaproveita_valores_do_stripe_sem_price_id(monkeypatch):
    monkeypatch.delenv("MERCADO_PAGO_SUBSCRIPTION_PLANS_JSON", raising=False)
    monkeypatch.setenv("STRIPE_SUBSCRIPTION_PLANS_JSON", json.dumps({
        "essencial": {"name": "Essencial", "amount_cents": 7700,
                      "currency": "brl", "stripe_price_id": "price_fake"},
    }))
    plans = billing.plan_catalog()
    assert plans["essencial"]["amount_cents"] == 7700
    assert plans["essencial"]["mercado_pago_plan_id"] is None


def test_checkout_cria_preapproval_pendente_com_valor_do_servidor(monkeypatch):
    set_config(monkeypatch)
    db = FakeDB({"restaurant_subscriptions": []})
    provider = FakeMP()
    result = billing.create_checkout(
        db, provider, restaurant_id="restaurant-1",
        email="admin@example.invalid", plan_code="completo",
        app_domain="https://app.example.invalid",
    )
    payload, _idem = provider.created[0]
    assert result["checkout_url"].endswith("/preapproval-1")
    assert result["provider"] == "mercado_pago" and result["recurring"] is True
    assert payload["status"] == "pending"
    assert payload["payer_email"] == "admin@example.invalid"
    assert payload["external_reference"] == "appetito-sub:restaurant-1:completo"
    assert payload["auto_recurring"]["transaction_amount"] == 257.0
    assert payload["auto_recurring"]["currency_id"] == "BRL"
    assert payload["auto_recurring"]["free_trial"] == {
        "frequency": 14, "frequency_type": "days"}
    assert "card_token_id" not in payload and "preapproval_plan_id" not in payload


def test_checkout_sem_token_ou_sem_email_falha_fechado(monkeypatch):
    set_config(monkeypatch)
    monkeypatch.delenv("MERCADO_PAGO_ACCESS_TOKEN")
    with pytest.raises(SubscriptionError, match="mercadopago_not_configured"):
        billing.create_checkout(
            FakeDB({"restaurant_subscriptions": []}), FakeMP(),
            restaurant_id="restaurant-1", email="a@example.invalid",
            plan_code="essencial", app_domain="https://app.example.invalid",
        )
    set_config(monkeypatch)
    with pytest.raises(SubscriptionError, match="payer_email_required"):
        billing.create_checkout(
            FakeDB({"restaurant_subscriptions": []}), FakeMP(),
            restaurant_id="restaurant-1", email=None,
            plan_code="essencial", app_domain="https://app.example.invalid",
        )


def test_autorizado_sem_pagar_nao_ativa_mas_trial_ativa(monkeypatch):
    set_config(monkeypatch)
    db, provider = seed_db(status="pending"), FakeMP()
    provider.preapprovals["preapproval-1"] = preapproval()
    result, _ = handle(db, provider, "subscription_preapproval",
                       "preapproval-1", "evt-1")
    assert result == "processed"
    assert db.tables["restaurant_subscriptions"][0]["status"] == "incomplete"

    db2, provider2 = seed_db(status="pending"), FakeMP()
    trial = preapproval()
    trial["auto_recurring"]["free_trial"] = {"frequency": 14,
                                             "frequency_type": "days"}
    trial["next_payment_date"] = (
        datetime.now(UTC) + timedelta(days=14)).isoformat()
    provider2.preapprovals["preapproval-1"] = trial
    handle(db2, provider2, "subscription_preapproval", "preapproval-1", "evt-2")
    assert db2.tables["restaurant_subscriptions"][0]["status"] == "trialing"


def test_fatura_aprovada_ativa_e_registra_e_repetida_e_idempotente(monkeypatch):
    set_config(monkeypatch)
    db, provider = seed_db(status="incomplete"), FakeMP()
    provider.preapprovals["preapproval-1"] = preapproval()
    provider.invoices["777"] = {
        "id": 777, "preapproval_id": "preapproval-1", "status": "processed",
        "transaction_amount": "77.00", "currency_id": "BRL",
        "debit_date": "2026-12-22T00:00:00+00:00",
        "payment": {"id": 555, "status": "approved"},
    }
    result, restaurant_id = handle(
        db, provider, "subscription_authorized_payment", "777", "evt-inv-1")
    assert (result, restaurant_id) == ("processed", "restaurant-1")
    sub = db.tables["restaurant_subscriptions"][0]
    assert sub["status"] == "active" and sub["provider"] == "mercado_pago"
    assert sub["stripe_subscription_id"] is None
    invoice = db.tables["subscription_invoices"][0]
    assert invoice["status"] == "paid" and invoice["amount_paid"] == 7700
    assert invoice["provider_invoice_id"] == "777"
    assert db.tables["restaurants"][0]["subscription_status"] == "active"
    assert handle(db, provider, "subscription_authorized_payment",
                  "777", "evt-inv-1")[0] == "duplicate"
    assert len(db.tables["subscription_invoices"]) == 1


def test_fatura_valor_divergente_nunca_ativa(monkeypatch):
    set_config(monkeypatch)
    db, provider = seed_db(status="incomplete"), FakeMP()
    provider.invoices["778"] = {
        "id": 778, "preapproval_id": "preapproval-1", "status": "processed",
        "transaction_amount": 1.0, "currency_id": "BRL",
        "payment": {"id": 556, "status": "approved"},
    }
    result, _ = handle(db, provider, "subscription_authorized_payment",
                       "778", "evt-inv-2")
    assert result == "ignored"
    assert db.tables["restaurant_subscriptions"][0]["status"] == "incomplete"
    assert db.tables["subscription_invoices"][0]["status"] == "unverified"


def test_fatura_recusada_vira_inadimplente(monkeypatch):
    set_config(monkeypatch)
    db, provider = seed_db(status="active"), FakeMP()
    provider.invoices["779"] = {
        "id": 779, "preapproval_id": "preapproval-1", "status": "recycling",
        "transaction_amount": 77.0, "currency_id": "BRL",
        "debit_date": "2027-01-15T00:00:00+00:00",
        "payment": {"id": 557, "status": "rejected"},
    }
    handle(db, provider, "subscription_authorized_payment", "779", "evt-inv-3")
    sub = db.tables["restaurant_subscriptions"][0]
    assert sub["status"] == "past_due" and sub["past_due_since"]
    assert db.tables["subscription_invoices"][0]["status"] == "past_due"


def test_pix_avulso_gera_qr_e_pago_renova_30_dias_uma_vez(monkeypatch):
    set_config(monkeypatch)
    db, provider = seed_db(status="pending"), FakeMP()
    db.tables["restaurant_subscriptions"] = []
    result = billing.create_pix_checkout(
        db, provider, restaurant_id="restaurant-1",
        email="admin@example.invalid", plan_code="essencial",
        app_domain="https://app.example.invalid",
    )
    payload, _ = provider.created[0]
    assert result["payment_method"] == "pix" and result["recurring"] is False
    assert result["copy_paste_code"] == "pix-copia-e-cola"
    assert payload["payment_method_id"] == "pix"
    assert payload["external_reference"] == "appetito-sub-pix:restaurant-1:essencial"
    assert payload["transaction_amount"] == 77.0

    provider.payments["123456"] = {
        "id": 123456, "status": "approved", "transaction_amount": 77.0,
        "currency_id": "BRL",
        "external_reference": "appetito-sub-pix:restaurant-1:essencial",
        "payer": {"id": 999},
    }
    result, _ = handle(db, provider, "payment", "123456", "evt-pix-1")
    assert result == "processed"
    sub = db.tables["restaurant_subscriptions"][0]
    assert sub["status"] == "active" and sub["provider_status"] == "pix_one_time"
    end = datetime.fromisoformat(sub["current_period_end"])
    assert 29 <= (end - datetime.now(UTC)).days <= 30
    # Reentrega com outro id de notificação não empilha período.
    handle(db, provider, "payment", "123456", "evt-pix-2")
    assert db.tables["restaurant_subscriptions"][0]["current_period_end"] == \
        sub["current_period_end"]


def test_pix_de_pedido_nao_e_assinatura(monkeypatch):
    set_config(monkeypatch)
    db, provider = seed_db(), FakeMP()
    provider.payments["42"] = {
        "id": 42, "status": "approved", "transaction_amount": 10.0,
        "currency_id": "BRL", "external_reference": "order-1",
    }
    result, _ = handle(db, provider, "payment", "42", "evt-order-1")
    assert result == "not_subscription"


def test_troca_de_plano_agenda_e_fatura_nova_aplica(monkeypatch):
    set_config(monkeypatch)
    db, provider = seed_db(status="active"), FakeMP()
    result = billing.change_plan(
        db, provider, restaurant_id="restaurant-1", plan_code="completo")
    assert result["status"] == "scheduled"
    _id, payload, _idem = provider.updated[0]
    assert payload["auto_recurring"]["transaction_amount"] == 257.0
    # Plano local ainda é o antigo até pagar a fatura nova.
    assert db.tables["restaurant_subscriptions"][0]["plan_code"] == "essencial"

    provider.preapprovals["preapproval-1"] = preapproval(amount=257.0)
    provider.invoices["780"] = {
        "id": 780, "preapproval_id": "preapproval-1", "status": "processed",
        "transaction_amount": 257.0, "currency_id": "BRL",
        "payment": {"id": 558, "status": "approved"},
    }
    handle(db, provider, "subscription_authorized_payment", "780", "evt-inv-4")
    assert db.tables["restaurant_subscriptions"][0]["plan_code"] == "completo"
    assert db.tables["subscription_changes"][0]["status"] == "completed"


def test_cancelamento_cancela_no_mp_e_acesso_vai_ate_fim_do_periodo(monkeypatch):
    set_config(monkeypatch)
    db, provider = seed_db(status="active"), FakeMP()
    result = billing.cancel_subscription(
        db, provider, restaurant_id="restaurant-1")
    assert provider.updated[0][1] == {"status": "cancelled"}
    assert result["effective_at"] == "2027-01-15T00:00:00+00:00"
    sub = db.tables["restaurant_subscriptions"][0]
    assert sub["status"] == "active" and sub["cancel_at_period_end"] is True
    # Webhook de cancelamento não derruba o período já pago.
    provider.preapprovals["preapproval-1"] = preapproval(status="cancelled")
    handle(db, provider, "subscription_preapproval", "preapproval-1", "evt-c-1")
    assert db.tables["restaurant_subscriptions"][0]["status"] == "active"
