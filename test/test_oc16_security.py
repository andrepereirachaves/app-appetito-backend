"""OC-16 backend: merchant_id, rate limit, headers, cupom e consentimento.

Mocks sem rede real. Cada teste cobre uma correção da revisão de segurança
e falharia sem ela.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import security


class FakeQuery:
    def __init__(self, db, table):
        self.db, self.table = db, table
        self.filters = []
        self.mode = "select"
        self.payload = None
        self.on_conflict = None
        self.limit_value = None

    def select(self, *args, **kwargs):
        return self

    def eq(self, field, value):
        self.filters.append((field, value))
        return self

    def is_(self, field, value):
        if value == "null":
            self.filters.append((field, None))
        return self

    def limit(self, value):
        self.limit_value = value
        return self

    def order(self, *args, **kwargs):
        return self

    def upsert(self, payload, on_conflict=None):
        self.mode, self.payload, self.on_conflict = "upsert", payload, on_conflict
        return self

    def _rows(self):
        rows = self.db.tables.get(self.table, [])
        return [r for r in rows if all(r.get(f) == v for f, v in self.filters)]

    def execute(self):
        if self.db.fail_tables and self.table in self.db.fail_tables:
            raise RuntimeError("table missing")
        if self.mode == "upsert":
            row = dict(self.payload)
            row.setdefault("accepted_at", "2026-12-21T12:00:00+00:00")
            self.db.tables.setdefault(self.table, []).append(row)
            self.db.upserts.append((self.table, dict(row), self.on_conflict))
            return SimpleNamespace(data=[row])
        rows = self._rows()
        if self.limit_value is not None:
            rows = rows[: self.limit_value]
        return SimpleNamespace(data=[dict(r) for r in rows])


class FakeDb:
    def __init__(self, tables=None, fail_tables=None):
        self.tables = tables or {}
        self.fail_tables = fail_tables or set()
        self.upserts = []

    def from_(self, table):
        return FakeQuery(self, table)


ADMIN = {"id": "user-1", "email": "a@b.com", "restaurant_id": "rest-1", "role": "admin"}


def test_ifood_status_returns_merchant_id_without_secrets(client):
    db = FakeDb({
        "ifood_restaurant_settings": [
            {"restaurant_id": "rest-1", "merchant_id": "merchant-123", "order_mode": "centralized"}
        ],
        "external_events": [],
    })
    summary = [{"provedor": "ifood", "ultimo_evento": None, "ultimo_erro": None}]
    with patch("router.require_user", new=AsyncMock(return_value=ADMIN)), \
            patch("router.get_admin_db", return_value=db), \
            patch("router.summarize_providers", return_value=summary):
        resp = client.get("/internal/ifood/status", headers={"Authorization": "Bearer x"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["merchant_id"] == "merchant-123"
    assert body["order_mode"] == "centralized"
    assert not any("token" in k or "secret" in k for k in body)


def test_ifood_status_merchant_id_null_when_unconfigured(client):
    db = FakeDb({"ifood_restaurant_settings": [], "external_events": []})
    summary = [{"provedor": "ifood", "ultimo_evento": None, "ultimo_erro": None}]
    with patch("router.require_user", new=AsyncMock(return_value=ADMIN)), \
            patch("router.get_admin_db", return_value=db), \
            patch("router.summarize_providers", return_value=summary):
        resp = client.get("/internal/ifood/status", headers={"Authorization": "Bearer x"})
    assert resp.status_code == 200
    assert resp.json()["merchant_id"] is None


def test_rate_limit_ignores_spoofed_forwarded_for(client, monkeypatch):
    monkeypatch.delenv("TRUST_PROXY_HEADERS", raising=False)
    monkeypatch.setattr(security, "RATE_LIMIT_SENSITIVE_REQUESTS", 3)
    security._HITS.clear()
    codes = []
    for i in range(5):
        resp = client.post(
            "/auth/login",
            json={"email": "a@b.com", "password": "whatever123"},
            headers={"X-Forwarded-For": f"203.0.113.{i}"},
        )
        codes.append(resp.status_code)
    # Rotating a spoofed X-Forwarded-For must not reset the bucket.
    assert codes[-1] == 429
    security._HITS.clear()


def test_security_headers_and_hsts_only_in_production(client, monkeypatch):
    monkeypatch.delenv("APP_ENV", raising=False)
    resp = client.get("/health")
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert resp.headers["x-frame-options"] == "DENY"
    assert "strict-transport-security" not in resp.headers
    monkeypatch.setenv("APP_ENV", "production")
    resp = client.get("/health")
    assert resp.headers["strict-transport-security"].startswith("max-age=31536000")


def test_coupon_validate_generic_answer_and_no_column_leak(client):
    db = FakeDb({"coupons": []})
    with patch("router.get_admin_db", return_value=db):
        missing = client.post("/coupons/validate", json={
            "code": "NOPE", "restaurant_id": "rest-1", "order_value": 50,
        })
    db = FakeDb({"coupons": [{
        "restaurant_id": "rest-1", "code": "OFF10", "active": False,
        "expires_at": None, "max_uses": None, "current_uses": 0,
        "min_order_value": None, "discount_type": "percentage",
        "discount_value": 10, "deleted_at": None,
    }]})
    with patch("router.get_admin_db", return_value=db):
        inactive = client.post("/coupons/validate", json={
            "code": "OFF10", "restaurant_id": "rest-1", "order_value": 50,
        })
    # Missing and inactive are indistinguishable to a prober.
    assert missing.status_code == inactive.status_code == 400
    assert missing.json() == inactive.json() == {"detail": "Invalid coupon"}


def test_coupon_validate_rejects_bad_discount_and_extra_fields(client):
    db = FakeDb({"coupons": [{
        "restaurant_id": "rest-1", "code": "BAD", "active": True,
        "expires_at": "not-a-date", "max_uses": None, "current_uses": 0,
        "min_order_value": None, "discount_type": "percentage",
        "discount_value": 150, "deleted_at": None,
    }]})
    with patch("router.get_admin_db", return_value=db):
        resp = client.post("/coupons/validate", json={
            "code": "BAD", "restaurant_id": "rest-1", "order_value": 50,
        })
        extra = client.post("/coupons/validate", json={
            "code": "BAD", "restaurant_id": "rest-1", "order_value": 50,
            "discount_value": 100,
        })
    assert resp.status_code == 400
    assert resp.json() == {"detail": "Invalid coupon"}
    assert extra.status_code == 422


def test_record_consent_uses_jwt_identity_and_upserts(client):
    import auth_router
    from main import app

    db = FakeDb()
    app.dependency_overrides[auth_router.require_user] = lambda: ADMIN
    try:
        with patch("auth_router.get_admin_db", return_value=db):
            resp = client.post("/auth/consents", json={
                "document_type": "terms", "document_version": "1.0",
                "source": "register",
            })
            forged = client.post("/auth/consents", json={
                "document_type": "terms", "document_version": "1.0",
                "user_id": "someone-else",
            })
    finally:
        app.dependency_overrides = {}
    assert resp.status_code == 201
    assert resp.json()["status"] == "recorded"
    table, row, on_conflict = db.upserts[0]
    assert table == "legal_consents"
    assert row["user_id"] == "user-1" and row["restaurant_id"] == "rest-1"
    assert on_conflict == "user_id,document_type,document_version"
    assert forged.status_code == 422


def test_record_consent_fails_closed_without_migration(client):
    import auth_router
    from main import app

    db = FakeDb(fail_tables={"legal_consents"})
    app.dependency_overrides[auth_router.require_user] = lambda: ADMIN
    try:
        with patch("auth_router.get_admin_db", return_value=db):
            resp = client.post("/auth/consents", json={
                "document_type": "privacy", "document_version": "1.0",
            })
    finally:
        app.dependency_overrides = {}
    assert resp.status_code == 503
    assert resp.json()["detail"]["code"] == "consent_unavailable"
