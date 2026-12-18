"""OC-18: testes mockados do monitoramento minimo (sem rede real).

Cobrem:
- sem configuracao nada e coletado nem enviado;
- provedor em erro/preso gera alerta pelos canais configurados;
- provedor saudavel nao gera alerta;
- assinaturas vencendo/inadimplentes e Pix expirando sem confirmacao;
- saude do nucleo (banco e URL opcional de health);
- fiscal fora do escopo nesta sprint;
- worker nao inicia sem configuracao.
"""

from __future__ import annotations

import json
import os
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import monitoring


class FakeResponse:
    def __init__(self, data):
        self.data = data


class FakeQuery:
    def __init__(self, db, table):
        self.db = db
        self.table = table
        self.filters = []
        self.operation = "select"
        self.order_by = None
        self.order_desc = False
        self.limit_value = None

    def select(self, *args, **kwargs):
        return self

    def eq(self, field, value):
        self.filters.append(lambda row, f=field, v=value: row.get(f) == v)
        return self

    def gte(self, field, value):
        self.filters.append(
            lambda row, f=field, v=value: row.get(f) is not None
            and row.get(f) >= v
        )
        return self

    def lt(self, field, value):
        self.filters.append(
            lambda row, f=field, v=value: row.get(f) is not None
            and row.get(f) < v
        )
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

    def execute(self):
        if self.table in self.db.fail_tables:
            raise RuntimeError("relation does not exist (database detail)")
        rows = self.db.tables.setdefault(self.table, [])
        result = [
            deepcopy(row)
            for row in rows
            if all(check(row) for check in self.filters)
        ]
        if self.order_by:
            result.sort(
                key=lambda row: str(row.get(self.order_by) or ""),
                reverse=self.order_desc,
            )
        if self.limit_value is not None:
            result = result[: self.limit_value]
        return FakeResponse(result)


class FakeDB:
    def __init__(self, tables=None, fail_tables=()):
        self.tables = deepcopy(tables or {})
        self.fail_tables = set(fail_tables)
        self.queried_tables = []

    def from_(self, table):
        self.queried_tables.append(table)
        return FakeQuery(self, table)


class FakeSMTP:
    instances = []

    def __init__(self, host, port, timeout=None):
        self.host = host
        self.port = port
        self.timeout = timeout
        self.started_tls = False
        self.logged_in = None
        self.sent = []
        FakeSMTP.instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def ehlo(self):
        return None

    def starttls(self):
        self.started_tls = True

    def login(self, username, password):
        self.logged_in = (username, password)

    def send_message(self, message):
        self.sent.append(message)


class FakeHTTPResponse:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        return self._payload


NOW = datetime(2026, 12, 18, 12, 0, tzinfo=UTC)


def iso(delta_minutes=0, delta_days=0):
    return (NOW + timedelta(minutes=delta_minutes, days=delta_days)).isoformat()


def base_tables():
    return {
        "restaurants": [{"id": "restaurant-1"}],
        "external_events": [],
        "restaurant_subscriptions": [],
        "payment_charges": [],
    }


def webhook_env(**extra):
    env = {
        "MONITORING_ALERT_WEBHOOK_URL": "https://alerts.example.invalid/hook",
        "MONITORING_EVENT_STALE_MINUTES": "15",
        "MONITORING_EVENT_ERROR_WINDOW_MINUTES": "1440",
        "MONITORING_SUBSCRIPTION_EXPIRING_DAYS": "3",
        "MONITORING_PIX_EXPIRING_MINUTES": "15",
    }
    env.update(extra)
    return env


def event(provider, status="erro", minutes_ago=5, **extra):
    row = {
        "id": f"evt-{provider}-{status}",
        "provedor": provider,
        "tipo_evento": "payment.updated",
        "identificador_externo": f"ext-{provider}",
        "status": status,
        "payload": {"secret_marker": "MUST_NOT_LEAK"},
        "recebido_em": (NOW - timedelta(minutes=minutes_ago)).isoformat(),
        "atualizado_em": (NOW - timedelta(minutes=minutes_ago)).isoformat(),
    }
    row.update(extra)
    return row


def test_without_configuration_nothing_is_collected_or_sent(monkeypatch):
    monkeypatch.setattr(
        monitoring.httpx,
        "post",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("no network")),
    )
    monkeypatch.setattr(
        monitoring.smtplib,
        "SMTP",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("no network")),
    )
    db = FakeDB(base_tables())

    result = monitoring.run_monitoring_once(db=db, now=NOW, env={})

    assert result == {
        "enabled": False,
        "findings": [],
        "delivery": {},
        "alert_sent": False,
    }
    assert db.queried_tables == []

    # Ligar explicitamente sem canal tambem nao envia nada.
    result = monitoring.run_monitoring_once(
        db=db, now=NOW, env={"MONITORING_ENABLED": "true"}
    )
    assert result["enabled"] is False
    assert db.queried_tables == []


def test_monitoring_enabled_requires_channel_and_respects_flag():
    assert monitoring.monitoring_enabled({}) is False
    assert (
        monitoring.monitoring_enabled(
            {"MONITORING_ALERT_WEBHOOK_URL": "https://alerts.example.invalid/h"}
        )
        is True
    )
    assert (
        monitoring.monitoring_enabled(
            {
                "MONITORING_ALERT_WEBHOOK_URL": "https://alerts.example.invalid/h",
                "MONITORING_ENABLED": "false",
            }
        )
        is False
    )
    assert (
        monitoring.monitoring_enabled(
            {
                "MONITORING_ALERT_EMAIL_TO": "ops@example.invalid",
                "MONITORING_SMTP_HOST": "smtp.example.invalid",
                "MONITORING_SMTP_FROM": "app@example.invalid",
            }
        )
        is True
    )
    assert (
        monitoring.monitoring_enabled({"MONITORING_ENABLED": "true", "MONITORING_ALERT_WEBHOOK_URL": ""})
        is False
    )


def test_provider_error_generates_webhook_alert_without_payload(monkeypatch):
    captured = {}

    def fake_post(url, json=None, headers=None, timeout=None):
        captured.update(
            {"url": url, "json": json, "headers": headers, "timeout": timeout}
        )
        return FakeHTTPResponse(status_code=204)

    monkeypatch.setattr(monitoring.httpx, "post", fake_post)
    tables = base_tables()
    tables["external_events"] = [
        event("mercado_pago", status="erro", minutes_ago=5),
        event("stripe", status="processado", minutes_ago=1),
        event("ifood", status="processado", minutes_ago=1),
        event("meta", status="processado", minutes_ago=1),
    ]
    db = FakeDB(tables)
    env = webhook_env(MONITORING_ALERT_WEBHOOK_TOKEN="dummy-token")

    result = monitoring.run_monitoring_once(db=db, now=NOW, env=env)

    assert result["enabled"] is True
    assert result["alert_sent"] is True
    assert result["delivery"] == {"webhook": "enviado"}
    assert captured["url"] == "https://alerts.example.invalid/hook"
    assert captured["headers"]["Authorization"] == "Bearer dummy-token"
    alert = captured["json"]
    assert alert["event"] == "appetito_monitoring_alert"
    assert alert["total_findings"] == 1
    finding = alert["findings"][0]
    assert finding["tipo"] == "evento_externo"
    assert finding["codigo"] == "evento_erro"
    assert finding["provedor"] == "mercado_pago"
    assert finding["eventos"][0]["id"] == "evt-mercado_pago-erro"
    serialized = json.dumps(alert)
    assert "MUST_NOT_LEAK" not in serialized
    assert "payload" not in serialized


def test_healthy_providers_do_not_generate_alert(monkeypatch):
    def fail_post(*args, **kwargs):
        raise AssertionError("healthy monitoring must not send alert")

    monkeypatch.setattr(monitoring.httpx, "post", fail_post)
    tables = base_tables()
    tables["external_events"] = [
        event(provider, status="processado", minutes_ago=1)
        for provider in monitoring.MONITORED_EVENT_PROVIDERS
    ]
    tables["restaurant_subscriptions"] = [
        {
            "restaurant_id": "restaurant-1",
            "status": "active",
            "current_period_end": iso(delta_days=30),
            "trial_end": None,
            "past_due_since": None,
        }
    ]
    tables["payment_charges"] = [
        {
            "id": "charge-paid",
            "order_id": "order-1",
            "restaurant_id": "restaurant-1",
            "status": "paid",
            "expires_at": iso(delta_minutes=5),
        },
        {
            "id": "charge-ok",
            "order_id": "order-2",
            "restaurant_id": "restaurant-1",
            "status": "pending",
            "expires_at": iso(delta_minutes=60),
        },
    ]

    result = monitoring.run_monitoring_once(
        db=FakeDB(tables), now=NOW, env=webhook_env()
    )

    assert result["enabled"] is True
    assert result["findings"] == []
    assert result["alert_sent"] is False
    assert result["delivery"] == {}


def test_stale_received_event_generates_alert():
    tables = base_tables()
    tables["external_events"] = [
        event("ifood", status="recebido", minutes_ago=30)
    ]
    captured = []
    result = monitoring.run_monitoring_once(
        db=FakeDB(tables),
        now=NOW,
        env=webhook_env(),
        sender=lambda alert: captured.append(alert) or {"webhook": "enviado"},
    )

    assert result["alert_sent"] is True
    finding = result["findings"][0]
    assert finding["codigo"] == "evento_preso"
    assert finding["provedor"] == "ifood"
    assert captured[0]["total_findings"] == 1


def test_fiscal_events_are_out_of_scope_this_sprint():
    tables = base_tables()
    tables["external_events"] = [
        event("fiscal", status="erro", minutes_ago=5),
        event("fiscal", status="recebido", minutes_ago=120),
    ]
    sent = []
    result = monitoring.run_monitoring_once(
        db=FakeDB(tables),
        now=NOW,
        env=webhook_env(),
        sender=lambda alert: sent.append(alert) or {"webhook": "enviado"},
    )

    assert "fiscal" not in monitoring.MONITORED_EVENT_PROVIDERS
    assert result["findings"] == []
    assert sent == []


def test_email_channel_sends_alert_with_mocked_smtp(monkeypatch):
    FakeSMTP.instances.clear()
    monkeypatch.setattr(monitoring.smtplib, "SMTP", FakeSMTP)
    tables = base_tables()
    tables["external_events"] = [event("stripe", status="erro", minutes_ago=2)]
    env = {
        "MONITORING_ENABLED": "true",
        "MONITORING_ALERT_EMAIL_TO": "ops1@example.invalid, ops2@example.invalid",
        "MONITORING_SMTP_HOST": "smtp.example.invalid",
        "MONITORING_SMTP_PORT": "2525",
        "MONITORING_SMTP_USERNAME": "smtp-user",
        "MONITORING_SMTP_PASSWORD": "smtp-password-dummy",
        "MONITORING_SMTP_FROM": "app@example.invalid",
    }

    result = monitoring.run_monitoring_once(
        db=FakeDB(tables), now=NOW, env=env
    )

    assert result["alert_sent"] is True
    assert result["delivery"] == {"email": "enviado"}
    smtp = FakeSMTP.instances[0]
    assert (smtp.host, smtp.port) == ("smtp.example.invalid", 2525)
    assert smtp.started_tls is True
    assert smtp.logged_in == ("smtp-user", "smtp-password-dummy")
    message = smtp.sent[0]
    assert message["To"] == "ops1@example.invalid, ops2@example.invalid"
    body = message.get_content()
    assert "stripe" in body
    assert "MUST_NOT_LEAK" not in body


def test_subscriptions_expiring_and_past_due_generate_findings():
    tables = base_tables()
    tables["restaurant_subscriptions"] = [
        {
            "restaurant_id": "expiring-soon",
            "status": "active",
            "current_period_end": iso(delta_days=2),
            "trial_end": None,
            "past_due_since": None,
        },
        {
            "restaurant_id": "already-expired",
            "status": "trialing",
            "current_period_end": None,
            "trial_end": iso(delta_days=-1),
            "past_due_since": None,
        },
        {
            "restaurant_id": "past-due",
            "status": "past_due",
            "current_period_end": iso(delta_days=10),
            "trial_end": None,
            "past_due_since": iso(delta_days=-2),
        },
        {
            "restaurant_id": "healthy",
            "status": "active",
            "current_period_end": iso(delta_days=30),
            "trial_end": None,
            "past_due_since": None,
        },
        {
            "restaurant_id": "canceled",
            "status": "canceled",
            "current_period_end": iso(delta_days=-5),
            "trial_end": None,
            "past_due_since": None,
        },
        {
            "restaurant_id": "suspended",
            "status": "suspended",
            "current_period_end": iso(delta_days=-3),
            "trial_end": None,
            "past_due_since": iso(delta_days=-8),
        },
    ]

    result = monitoring.run_monitoring_once(
        db=FakeDB(tables),
        now=NOW,
        env=webhook_env(),
        sender=lambda alert: {"webhook": "enviado"},
    )

    by_restaurant = {
        finding.get("restaurant_id"): finding
        for finding in result["findings"]
        if finding["tipo"] == "assinatura"
    }
    assert by_restaurant["expiring-soon"]["codigo"] == "assinatura_vencendo"
    assert by_restaurant["already-expired"]["codigo"] == "assinatura_vencida"
    assert by_restaurant["past-due"]["codigo"] == "assinatura_inadimplente"
    assert by_restaurant["suspended"]["codigo"] == "assinatura_inadimplente"
    assert "healthy" not in by_restaurant
    assert "canceled" not in by_restaurant


def test_pix_expiring_without_confirmation_generates_finding():
    tables = base_tables()
    tables["payment_charges"] = [
        {
            "id": "charge-expiring",
            "order_id": "order-1",
            "restaurant_id": "restaurant-1",
            "status": "pending",
            "expires_at": iso(delta_minutes=5),
        },
        {
            "id": "charge-expired-stuck",
            "order_id": "order-2",
            "restaurant_id": "restaurant-1",
            "status": "creating",
            "expires_at": iso(delta_minutes=-2),
        },
        {
            "id": "charge-later",
            "order_id": "order-3",
            "restaurant_id": "restaurant-1",
            "status": "pending",
            "expires_at": iso(delta_minutes=60),
        },
        {
            "id": "charge-paid",
            "order_id": "order-4",
            "restaurant_id": "restaurant-1",
            "status": "paid",
            "expires_at": iso(delta_minutes=1),
        },
    ]

    result = monitoring.run_monitoring_once(
        db=FakeDB(tables),
        now=NOW,
        env=webhook_env(),
        sender=lambda alert: {"webhook": "enviado"},
    )

    pix_findings = [f for f in result["findings"] if f["tipo"] == "pix"]
    assert len(pix_findings) == 1
    finding = pix_findings[0]
    assert finding["codigo"] == "pix_expirando_sem_confirmacao"
    assert finding["quantidade"] == 2
    ids = {item["id"] for item in finding["cobrancas"]}
    assert ids == {"charge-expiring", "charge-expired-stuck"}


def test_core_db_failure_generates_alert(monkeypatch):
    captured = []

    def fake_post(url, json=None, headers=None, timeout=None):
        captured.append(json)
        return FakeHTTPResponse(status_code=200)

    monkeypatch.setattr(monitoring.httpx, "post", fake_post)
    db = FakeDB(base_tables(), fail_tables={"restaurants"})

    result = monitoring.run_monitoring_once(db=db, now=NOW, env=webhook_env())

    assert result["alert_sent"] is True
    assert result["findings"] == [
        {
            "tipo": "saude_nucleo",
            "codigo": "banco_indisponivel",
            "severidade": "critica",
        }
    ]
    assert captured[0]["findings"][0]["codigo"] == "banco_indisponivel"
    # Sem ping do banco, as demais consultas nem sao tentadas.
    assert db.queried_tables == ["restaurants"]


def test_core_health_url_failure_generates_alert_and_success_is_silent():
    def fail_get(url, timeout=None):
        return FakeHTTPResponse(status_code=503, payload={"status": "down"})

    env = webhook_env(MONITORING_CORE_HEALTH_URL="https://core.example.invalid/health")
    result = monitoring.run_monitoring_once(
        db=FakeDB(base_tables()),
        now=NOW,
        env=env,
        http_get=fail_get,
        sender=lambda alert: {"webhook": "enviado"},
    )
    assert result["findings"][0]["codigo"] == "health_url_falhou"

    def ok_get(url, timeout=None):
        return FakeHTTPResponse(status_code=200, payload={"status": "ok"})

    result = monitoring.run_monitoring_once(
        db=FakeDB(base_tables()),
        now=NOW,
        env=env,
        http_get=ok_get,
        sender=lambda alert: {"webhook": "enviado"},
    )
    assert result["findings"] == []
    assert result["alert_sent"] is False


def test_webhook_failure_is_reported_without_raising(monkeypatch):
    def broken_post(*args, **kwargs):
        raise RuntimeError("network down with secret detail")

    monkeypatch.setattr(monitoring.httpx, "post", broken_post)
    tables = base_tables()
    tables["external_events"] = [event("meta", status="erro", minutes_ago=1)]

    result = monitoring.run_monitoring_once(
        db=FakeDB(tables), now=NOW, env=webhook_env()
    )

    assert result["delivery"] == {"webhook": "falhou"}
    assert result["alert_sent"] is False


def test_worker_does_not_start_without_configuration(monkeypatch):
    for name in list(os.environ):
        if name.startswith("MONITORING_"):
            monkeypatch.delenv(name, raising=False)
    monitoring.stop_monitoring_worker()

    with patch.object(monitoring.threading, "Thread") as thread_cls:
        monitoring.start_monitoring_worker()
        thread_cls.assert_not_called()
