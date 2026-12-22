"""Regras restantes do BDD (S3 consentimento, S8 suspensão, horário).

Complementa test_producao_funcional: suspenso não opera em nenhuma
rota de operação, mas login/status/checkout da assinatura seguem
abertos para pagar e reativar; consentimento é exigido para operar;
horário estruturado bloqueia pedido fora do horário.
"""
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from operating_rules import is_open_now
from test_producao_funcional import FakeDB, delivery_payload, order_tables

ADMIN = {"id": "user-1", "email": "dono@teste.local",
         "restaurant_id": "rest-1", "role": "admin"}
CONSENTS = [
    {"user_id": "user-1", "document_type": "terms", "document_version": "1.0"},
    {"user_id": "user-1", "document_type": "privacy", "document_version": "1.0"},
]
AUTH = {"Authorization": "Bearer token-de-teste"}


def tables(**overrides):
    data = order_tables(**overrides)
    data["legal_consents"] = list(CONSENTS)
    data["restaurant_subscriptions"] = []
    data["subscription_invoices"] = []
    data["restaurant_appearance"] = []
    data["ifood_restaurant_settings"] = [
        {"restaurant_id": "rest-1", "merchant_id": "m-1", "order_mode": "centralized"}
    ]
    return data


# ---------------------------------------------------------------- S8

def test_suspended_blocks_coupon_and_appearance_write(client):
    from auth_router import require_user
    from main import app

    db = FakeDB(tables(subscription_status="suspended"))
    app.dependency_overrides[require_user] = lambda: ADMIN
    try:
        with patch("router.get_admin_db", return_value=db), \
                patch("appearance.get_admin_db", return_value=db):
            coupon = client.post("/coupons/validate", json={
                "code": "DEZ", "restaurant_id": "rest-1", "order_value": 40})
            appearance = client.put("/appearance/cardapio", json={
                "layout": "layout-02", "theme": "claro"}, headers=AUTH)
    finally:
        app.dependency_overrides = {}
    assert coupon.status_code == 402
    assert appearance.status_code == 402
    assert db.tables["restaurant_appearance"] == []


def test_suspended_blocks_ifood_settings_and_action(client):
    db = FakeDB(tables(subscription_status="suspended"))
    db.tables["orders"] = [{
        "id": "local-1", "restaurant_id": "rest-1", "status": "new",
        "external_order_id": "ifood-1", "order_source": "ifood",
        "ifood_delivery_by": "MERCHANT",
    }]
    with patch("router.require_user", new=AsyncMock(return_value=ADMIN)), \
            patch("router.get_admin_db", return_value=db):
        settings = client.put("/internal/ifood/settings", json={
            "merchant_id": "m-2", "order_mode": "centralized"}, headers=AUTH)
        action = client.post("/internal/ifood/orders/ifood-1/confirm",
                             json={}, headers=AUTH)
    assert settings.status_code == 402
    assert action.status_code == 402


def test_suspended_blocks_payment_checkout_and_pix(client, monkeypatch):
    monkeypatch.setenv("ORDER_TRACKING_SECRET", "segredo-de-teste")
    from router import _issue_order_tracking_token

    data = tables(subscription_status="suspended")
    data["orders"] = [{
        "id": "order-1", "restaurant_id": "rest-1", "total": 49.0,
        "payment_status": "pending", "status": "new", "deleted_at": None,
    }]
    db = FakeDB(data)
    headers = {"X-Order-Tracking-Token": _issue_order_tracking_token("order-1")}
    with patch("router.get_admin_db", return_value=db):
        payment = client.post("/payments/create", json={
            "provider": "stripe", "order_id": "order-1"}, headers=headers)
        pix = client.post("/payments/pix", json={
            "order_id": "order-1", "restaurant_id": "rest-1"}, headers=headers)
    assert payment.status_code == 402
    assert pix.status_code == 402


def test_suspended_still_sees_status_and_can_start_reactivation(client):
    """Login/status/checkout da assinatura abertos: é o caminho de pagar."""
    db = FakeDB(tables(subscription_status="suspended"))
    with patch("router.require_user", new=AsyncMock(return_value=ADMIN)), \
            patch("router.get_admin_db", return_value=db):
        status = client.get("/subscriptions/status", headers=AUTH)
        checkout = client.post("/subscriptions/checkout", json={
            "plan_code": "essencial", "payment_method": "pix"}, headers=AUTH)
    assert status.status_code == 200
    assert status.json()["access_blocked"] is True
    # Sem plano/Stripe configurado: erro honesto, nunca 402 (bloqueio).
    assert checkout.status_code in {422, 503}


def test_past_due_within_grace_operates_beyond_grace_blocks(client):
    recent = (datetime.now(UTC) - timedelta(days=3)).isoformat()
    old = (datetime.now(UTC) - timedelta(days=8)).isoformat()
    db = FakeDB(tables(subscription_status="past_due",
                       subscription_past_due_since=recent))
    with patch("router.get_admin_db", return_value=db):
        assert client.get("/catalog/casa-um").status_code == 200
    db = FakeDB(tables(subscription_status="past_due",
                       subscription_past_due_since=old))
    with patch("router.get_admin_db", return_value=db):
        assert client.get("/catalog/casa-um").status_code == 402
        assert client.post("/orders/create",
                           json=delivery_payload()).status_code == 402


def test_pix_period_expired_beyond_grace_blocks_even_if_active(client):
    """Pix mensal avulso vencido há mais que a tolerância (7 dias)."""
    data = tables(subscription_status="active")
    data["restaurant_subscriptions"] = [{
        "restaurant_id": "rest-1", "status": "active",
        "current_period_end": (datetime.now(UTC) - timedelta(days=8)).isoformat(),
    }]
    db = FakeDB(data)
    with patch("router.get_admin_db", return_value=db):
        assert client.get("/catalog/casa-um").status_code == 402
        assert client.post("/orders/create",
                           json=delivery_payload()).status_code == 402
    data["restaurant_subscriptions"][0]["current_period_end"] = (
        datetime.now(UTC) - timedelta(days=3)).isoformat()
    db = FakeDB(data)
    with patch("router.get_admin_db", return_value=db):
        assert client.get("/catalog/casa-um").status_code == 200


def test_ifood_polling_skips_suspended_and_local_stores():
    from ifood_integration import poll_once

    data = tables(subscription_status="suspended")
    data["ifood_restaurant_settings"] = [
        {"restaurant_id": "rest-1", "merchant_id": "m-suspensa",
         "order_mode": "centralized"},
        {"restaurant_id": "rest-2", "merchant_id": "m-local",
         "order_mode": "local"},
        {"restaurant_id": "rest-3", "merchant_id": "m-ok",
         "order_mode": "centralized"},
    ]
    data["restaurants"].append({
        "id": "rest-3", "subscription_status": "active",
        "subscription_past_due_since": None})
    db = FakeDB(data)
    polled = []
    client_ifood = SimpleNamespace(
        poll_events=lambda merchants: polled.append(merchants) or [],
        acknowledge=lambda ids: None,
    )
    assert poll_once(db, client_ifood) == 0
    assert polled == [["m-ok"]]


# ---------------------------------------------------------------- S3

def test_operating_write_requires_terms_and_privacy_consent(client):
    from auth_router import require_user
    from main import app

    from test_appearance import FakeDB as AppearanceDB

    db = AppearanceDB(tables={
        "legal_consents": [dict(CONSENTS[0])],  # só termos
        "restaurants": [{"id": "rest-1", "subscription_status": "active",
                         "subscription_past_due_since": None}],
    })
    app.dependency_overrides[require_user] = lambda: ADMIN
    try:
        with patch("appearance.get_admin_db", return_value=db):
            res = client.put("/appearance/cardapio", json={
                "layout": "layout-02", "theme": "claro"}, headers=AUTH)
            assert res.status_code == 403
            assert res.json()["detail"]["code"] == "consent_required"
            assert res.json()["detail"]["missing"] == ["privacy"]
            # Gravando o que falta, a mesma escrita passa.
            db.tables["legal_consents"].append(CONSENTS[1])
            res = client.put("/appearance/cardapio", json={
                "layout": "layout-02", "theme": "claro"}, headers=AUTH)
            assert res.status_code == 200
    finally:
        app.dependency_overrides = {}


def test_subscription_checkout_requires_consent_but_status_does_not(client):
    data = tables()
    data["legal_consents"] = []
    db = FakeDB(data)
    with patch("router.require_user", new=AsyncMock(return_value=ADMIN)), \
            patch("router.get_admin_db", return_value=db):
        assert client.get("/subscriptions/status", headers=AUTH).status_code == 200
        checkout = client.post("/subscriptions/checkout", json={
            "plan_code": "essencial", "payment_method": "card"}, headers=AUTH)
    assert checkout.status_code == 403
    assert checkout.json()["detail"]["missing"] == ["terms", "privacy"]


# ---------------------------------------------------------------- horário

ALL_DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


def test_opening_hours_unit_overnight_and_unconfigured():
    # 2026-12-22 é terça; 01:00 em São Paulo = 04:00 UTC.
    madrugada = datetime(2026, 12, 22, 4, 0, tzinfo=UTC)
    cfg = {"business_hours": {"mon": {"open": "18:00", "close": "02:00"},
                              "tue": {"open": "18:00", "close": "23:00"}}}
    assert is_open_now(cfg, now=madrugada) is True  # virada da segunda
    meio_dia = datetime(2026, 12, 22, 15, 0, tzinfo=UTC)  # 12:00 SP
    assert is_open_now(cfg, now=meio_dia) is False
    assert is_open_now({}, now=meio_dia) is None  # sem horário, não bloqueia
    assert is_open_now({"working_hours": "18h às 23h"}, now=meio_dia) is None


def test_catalog_exposes_opening_hours_and_is_open(client):
    hours = {day: {"open": "00:00", "close": "23:59"} for day in ALL_DAYS}
    db = FakeDB(tables(config_json={"delivery_fee": 5, "business_hours": hours}))
    with patch("router.get_admin_db", return_value=db):
        res = client.get("/catalog/casa-um")
    assert res.status_code == 200
    restaurant = res.json()["restaurant"]
    assert restaurant["opening_hours"] == hours
    assert restaurant["is_open"] is True


def test_order_blocked_when_restaurant_closed(client):
    hours = {day: {"closed": True} for day in ALL_DAYS}
    db = FakeDB(tables(config_json={"delivery_fee": 5, "business_hours": hours}))
    with patch("router.get_admin_db", return_value=db):
        catalog = client.get("/catalog/casa-um")
        order = client.post("/orders/create", json=delivery_payload())
    assert catalog.status_code == 200
    assert catalog.json()["restaurant"]["is_open"] is False
    assert order.status_code == 409
    assert "fechado" in order.json()["detail"]
    assert db.tables["orders"] == []


def test_order_without_configured_hours_is_not_blocked(client):
    db = FakeDB(tables())
    with patch("router.get_admin_db", return_value=db):
        res = client.post("/orders/create", json=delivery_payload())
    assert res.status_code == 200, res.text
