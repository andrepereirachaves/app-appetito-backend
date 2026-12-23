"""Preparo do webhook Mercado Pago para URL pública (Cloudflare Tunnel).

Tudo mockado: sem rede, sem credencial real, sem cobrança. Cobre o
manifest oficial do x-signature (data.id da query, minúsculas em id
alfanumérico, parte ausente fora do manifest, falha fechada sem secret)
e o readiness booleano do GET /health usado antes de apontar o painel
do Mercado Pago para a URL pública.
"""

import hashlib
import hmac
import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import router
from webhooks import verify_mercadopago_signature

SECRET = "segredo-de-teste-webhook"


def sign(manifest: str, secret: str = SECRET) -> str:
    return hmac.new(
        secret.encode("utf-8"), manifest.encode("utf-8"), hashlib.sha256
    ).hexdigest()


def header(manifest: str, ts: str = "1704908010") -> str:
    return f"ts={ts},v1={sign(manifest)}"


@pytest.fixture(autouse=True)
def webhook_secret(monkeypatch):
    monkeypatch.setenv("MERCADO_PAGO_WEBHOOK_SECRET", SECRET)


def test_query_data_id_wins_over_body_and_is_lowercased():
    # Validador oficial: data.id vem da query; id alfanumérico em
    # minúsculas no manifest, mesmo se o corpo trouxer outro valor.
    payload = json.dumps(
        {"type": "subscription_preapproval", "data": {"id": "OUTRO"}}
    ).encode()
    manifest = "id:abc123;request-id:req-1;ts:1704908010;"
    assert verify_mercadopago_signature(
        payload, header(manifest), "req-1", data_id_query="ABC123"
    )


def test_body_data_id_fallback_without_query():
    payload = json.dumps({"type": "payment", "data": {"id": "999999999"}}).encode()
    manifest = "id:999999999;request-id:req-2;ts:1704908010;"
    assert verify_mercadopago_signature(payload, header(manifest), "req-2")


def test_missing_request_id_is_left_out_of_manifest():
    payload = json.dumps({"type": "payment", "data": {"id": "123"}}).encode()
    manifest = "id:123;ts:1704908010;"
    assert verify_mercadopago_signature(payload, header(manifest), "")


def test_wrong_signature_and_missing_secret_fail_closed(monkeypatch):
    payload = json.dumps({"type": "payment", "data": {"id": "123"}}).encode()
    manifest = "id:123;request-id:req-3;ts:1704908010;"
    assert not verify_mercadopago_signature(
        payload, header(manifest), "req-3", data_id_query="456"
    )
    monkeypatch.delenv("MERCADO_PAGO_WEBHOOK_SECRET", raising=False)
    assert not verify_mercadopago_signature(payload, header(manifest), "req-3")


def test_health_reports_readiness_booleans_without_values(monkeypatch):
    monkeypatch.setenv("MERCADO_PAGO_ACCESS_TOKEN", "token-de-teste")
    monkeypatch.setenv(
        "MERCADO_PAGO_SUBSCRIPTION_PLANS_JSON",
        json.dumps(
            {
                "essencial": {
                    "name": "Essencial",
                    "amount_cents": 5900,
                    "currency": "brl",
                }
            }
        ),
    )
    app = FastAPI()
    app.include_router(router.router)
    body = TestClient(app).get("/health").json()
    assert body["status"] == "ok"
    assert body["subscription_provider"] == "mercado_pago"
    assert body["mercado_pago_webhook_configured"] is True
    assert body["mercado_pago_subscription_configured"] is True
    assert body["mercado_pago_plan_catalog_configured"] is True
    assert SECRET not in json.dumps(body)
    assert "token-de-teste" not in json.dumps(body)


def test_health_unconfigured_is_false_not_error(monkeypatch):
    monkeypatch.delenv("MERCADO_PAGO_WEBHOOK_SECRET", raising=False)
    monkeypatch.delenv("MERCADO_PAGO_ACCESS_TOKEN", raising=False)
    monkeypatch.delenv("MERCADO_PAGO_SUBSCRIPTION_PLANS_JSON", raising=False)
    monkeypatch.delenv("STRIPE_SUBSCRIPTION_PLANS_JSON", raising=False)
    app = FastAPI()
    app.include_router(router.router)
    response = TestClient(app).get("/health")
    assert response.status_code == 200
    body = response.json()
    assert body["mercado_pago_webhook_configured"] is False
    assert body["mercado_pago_subscription_configured"] is False
    assert body["mercado_pago_plan_catalog_configured"] is False
