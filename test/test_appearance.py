"""Backend de aparência: contrato consumido por painel, cardápio e totem.

Mocks sem rede real. Migration restaurant_appearance escrita e não
aplicada: sem a tabela, leitura devolve padrão persisted=false e a
escrita falha fechada com 503, sem fingir salvamento.
"""

from types import SimpleNamespace
from unittest.mock import patch

import appearance
from auth_router import require_user
from main import app

ADMIN = {"id": "user-1", "email": "dono@loja.com", "restaurant_id": "rest-1", "role": "admin"}


class FakeQuery:
    def __init__(self, db, table):
        self.db, self.table = db, table
        self.filters, self.mode, self.payload, self.on_conflict = [], "select", None, None
        self.limit_value = None

    def select(self, *a, **k):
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

    def upsert(self, payload, on_conflict=None):
        self.mode, self.payload, self.on_conflict = "upsert", payload, on_conflict
        return self

    def execute(self):
        if self.table in self.db.fail_tables:
            raise RuntimeError("table missing")
        if self.mode == "upsert":
            rows = self.payload if isinstance(self.payload, list) else [self.payload]
            for row in rows:
                existing = [r for r in self.db.tables.setdefault(self.table, [])
                            if r.get("restaurant_id") == row.get("restaurant_id")
                            and r.get("channel") == row.get("channel")]
                if existing:
                    existing[0].update(row)
                else:
                    self.db.tables[self.table].append(dict(row))
            self.db.upserts.append((self.table, rows, self.on_conflict))
            return SimpleNamespace(data=rows)
        rows = [r for r in self.db.tables.get(self.table, [])
                if all(r.get(f) == v for f, v in self.filters)]
        if self.limit_value is not None:
            rows = rows[: self.limit_value]
        return SimpleNamespace(data=rows)


class FakeDB:
    def __init__(self, tables=None, fail_tables=()):
        # S3: admin dos testes já consentiu termos+privacidade.
        self.tables = {"legal_consents": [
            {"user_id": "user-1", "document_type": "terms", "document_version": "1.0"},
            {"user_id": "user-1", "document_type": "privacy", "document_version": "1.0"},
        ], **(tables or {})}
        self.fail_tables = set(fail_tables)
        self.upserts = []

    def from_(self, table):
        return FakeQuery(self, table)


def _client(client, identity=ADMIN):
    app.dependency_overrides[require_user] = lambda: identity
    return client


def test_get_defaults_when_table_missing(client):
    _client(client)
    db = FakeDB(fail_tables={"restaurant_appearance"})
    with patch.object(appearance, "get_admin_db", return_value=db):
        res = client.get("/appearance")
    assert res.status_code == 200
    body = res.json()
    assert body["version"] == 1 and body["persisted"] is False
    assert body["channels"]["cardapio"] == {"layout": "layout-01", "theme": "claro", "custom": None}
    assert body["channels"]["aplicacao"]["layout"] == "painel-lateral"


def test_put_saves_channel_with_custom_colors(client):
    _client(client)
    db = FakeDB()
    with patch.object(appearance, "get_admin_db", return_value=db):
        res = client.put("/appearance/totem", json={
            "layout": "layout-02", "theme": "preto-laranja",
            "custom": {"primary_color": "#FF6600", "header_color": "#111111"},
        })
    assert res.status_code == 200
    body = res.json()
    assert body["persisted"] is True
    assert body["channels"]["totem"]["custom"] == {
        "primary_color": "#ff6600", "header_color": "#111111"}
    assert body["channels"]["cardapio"]["layout"] == "layout-01"
    table, rows, conflict = db.upserts[0]
    assert (table, conflict) == ("restaurant_appearance", "restaurant_id,channel")
    assert rows[0]["restaurant_id"] == "rest-1" and rows[0]["updated_by"] == "user-1"


def test_put_rejects_invalid_layout_theme_and_color(client):
    _client(client)
    db = FakeDB()
    with patch.object(appearance, "get_admin_db", return_value=db):
        assert client.put("/appearance/cardapio", json={
            "layout": "painel-lateral", "theme": "claro"}).status_code == 422
        assert client.put("/appearance/aplicacao", json={
            "layout": "layout-02", "theme": "claro"}).status_code == 422
        assert client.put("/appearance/totem", json={
            "layout": "layout-02", "theme": "inventado"}).status_code == 422
        assert client.put("/appearance/totem", json={
            "layout": "layout-02", "theme": "claro",
            "custom": {"primary_color": "laranja"}}).status_code == 422
        assert client.put("/appearance/totem", json={
            "layout": "layout-02", "theme": "claro",
            "custom": {"cor_inventada": "#000000"}}).status_code == 422
    assert db.upserts == []


def test_write_fails_closed_503_without_table(client):
    _client(client)
    db = FakeDB(fail_tables={"restaurant_appearance"})
    with patch.object(appearance, "get_admin_db", return_value=db):
        res = client.put("/appearance/cardapio", json={"layout": "layout-02", "theme": "brasa"})
        res2 = client.post("/appearance/apply-all", json={"layout": "layout-02", "theme": "brasa"})
    assert res.status_code == 503 and res2.status_code == 503


def test_apply_all_keeps_panel_layout(client):
    _client(client)
    db = FakeDB(tables={"restaurant_appearance": [
        {"restaurant_id": "rest-1", "channel": "aplicacao",
         "layout_id": "painel-topo", "theme_id": "claro", "custom": {}},
    ]})
    with patch.object(appearance, "get_admin_db", return_value=db):
        res = client.post("/appearance/apply-all", json={
            "layout": "layout-09", "theme": "promocoes",
            "custom": {"accent_color": "#B45309"}})
    assert res.status_code == 200
    channels = res.json()["channels"]
    assert channels["cardapio"]["layout"] == "layout-09"
    assert channels["totem"]["layout"] == "layout-09"
    assert channels["aplicacao"] == {
        "layout": "painel-topo", "theme": "promocoes",
        "custom": {"accent_color": "#b45309"}}


def test_non_admin_forbidden(client):
    _client(client, {**ADMIN, "role": "staff"})
    db = FakeDB()
    with patch.object(appearance, "get_admin_db", return_value=db):
        assert client.get("/appearance").status_code == 403
        assert client.put("/appearance/totem", json={
            "layout": "layout-02", "theme": "claro"}).status_code == 403


def test_public_appearance_by_slug(client):
    db = FakeDB(tables={
        "restaurants": [{"id": "rest-1", "name": "Loja Teste", "slug": "loja-teste",
                         "deleted_at": None}],
        "restaurant_appearance": [
            {"restaurant_id": "rest-1", "channel": "cardapio",
             "layout_id": "layout-04", "theme_id": "azul-marca",
             "custom": {"primary_color": "#123456", "lixo": "#000000"}},
            {"restaurant_id": "rest-1", "channel": "totem",
             "layout_id": "layout-99", "theme_id": "tema-removido", "custom": {}},
        ],
    })
    with patch.object(appearance, "get_admin_db", return_value=db):
        res = client.get("/public/appearance/loja-teste")
        missing = client.get("/public/appearance/nao-existe")
    assert res.status_code == 200
    body = res.json()
    assert body["restaurant"] == {"name": "Loja Teste", "slug": "loja-teste"}
    assert body["channels"]["cardapio"]["custom"] == {"primary_color": "#123456"}
    # Configuração inválida/removida cai no padrão, nunca quebra o canal.
    assert body["channels"]["totem"] == {"layout": "layout-01", "theme": "claro", "custom": None}
    assert missing.status_code == 404
