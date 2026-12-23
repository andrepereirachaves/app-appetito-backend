"""Fila de pedidos do painel: GET /orders(/) e PATCH /orders/{id}/status.

Escopo pela membership (users.restaurant_id), formato que as telas
consomem (quadro/KDS/mesas/fiscal), transições válidas, consentimento
(S3) e bloqueio de suspenso (S8) na escrita. Banco falso em memória;
nenhuma rede.
"""

import copy
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from auth_router import require_user
from main import app


class Resp:
    def __init__(self, data):
        self.data = data


class FakeQuery:
    def __init__(self, db, table):
        self.db = db
        self.table = table
        self.filters = []
        self._update = None
        self._limit = None
        self._order = None

    def select(self, *args):
        return self

    def eq(self, field, value):
        self.filters.append(lambda r, f=field, v=value: r.get(f) == v)
        return self

    def is_(self, field, value):
        assert value == "null"
        self.filters.append(lambda r, f=field: r.get(f) is None)
        return self

    def in_(self, field, values):
        wanted = set(values)
        self.filters.append(lambda r, f=field, w=wanted: r.get(f) in w)
        return self

    def order(self, field, desc=False):
        self._order = (field, desc)
        return self

    def limit(self, count):
        self._limit = count
        return self

    def update(self, values):
        self._update = values
        return self

    def _rows(self):
        rows = [r for r in self.db.tables.get(self.table, [])
                if all(f(r) for f in self.filters)]
        if self._order:
            field, desc = self._order
            rows.sort(key=lambda r: str(r.get(field) or ""), reverse=desc)
        if self._limit is not None:
            rows = rows[: self._limit]
        return rows

    def execute(self):
        rows = self._rows()
        if self._update is not None:
            for row in rows:
                row.update(self._update)
        return Resp(copy.deepcopy(rows))


class FakeDb:
    def __init__(self, tables):
        self.tables = tables

    def from_(self, table):
        return FakeQuery(self, table)


def _order(order_id, restaurant_id="r1", status="new", **extra):
    row = {
        "id": order_id, "restaurant_id": restaurant_id, "customer_id": "cli1",
        "table_id": None, "courier_id": None, "type": "delivery",
        "status": status, "subtotal": 30.0, "delivery_fee": 5.0,
        "discount_amount": 3.0, "total": 32.0, "payment_method": "cash",
        "payment_status": "pending", "order_source": "website",
        "external_order_id": None, "notes": "Cliente: Ana | Tel: 98999990000",
        "coupon_code": None, "customer_cpf": None,
        "delivery_address": "Rua A, 10", "delivery_number": "10",
        "delivery_complement": None, "delivery_neighborhood": "Centro",
        "delivery_city": "São Luís", "delivery_state": "MA",
        "delivery_zipcode": "65000000", "ifood_delivery_by": None,
        "ifood_change_for": None, "ifood_card_brand": None,
        "created_at": "2026-12-23T12:00:00+00:00",
        "updated_at": "2026-12-23T12:00:00+00:00", "deleted_at": None,
    }
    row.update(extra)
    return row


def make_db(**overrides):
    tables = {
        "orders": [
            _order("ord1", status="new"),
            _order("ord2", status="preparing",
                   created_at="2026-12-23T12:05:00+00:00"),
            _order("ord-outra", restaurant_id="r2", status="new"),
            _order("ord-apagado", status="new",
                   deleted_at="2026-12-23T12:10:00+00:00"),
        ],
        "order_items": [
            {"id": "it1", "order_id": "ord1", "product_id": "p1",
             "product_name": "Burger", "quantity": 2, "unit_price": 15.0,
             "total_price": 30.0, "notes": "sem cebola",
             "options": {"size_id": "sz1", "size_name": "Grande",
                         "option_ids": ["o1"],
                         "options": [{"id": "o1", "name": "Bacon",
                                      "quantity": 1,
                                      "price_addition": 4.0}]}},
            {"id": "it2", "order_id": "ord-outra", "product_id": "p9",
             "product_name": "Pizza alheia", "quantity": 1,
             "unit_price": 50.0, "total_price": 50.0, "notes": None,
             "options": None},
        ],
        "customers": [{"id": "cli1", "name": "Ana", "phone": "98999990000"}],
        "legal_consents": [
            {"user_id": "u1", "document_type": "terms",
             "document_version": "1.0"},
            {"user_id": "u1", "document_type": "privacy",
             "document_version": "1.0"},
        ],
        "restaurants": [{"id": "r1", "subscription_status": "active",
                         "subscription_past_due_since": None}],
        "restaurant_subscriptions": [],
    }
    tables.update(overrides)
    return FakeDb(tables)


@pytest.fixture
def queue():
    db = make_db()
    identity = {"id": "u1", "email": "a@b.com", "restaurant_id": "r1",
                "role": "admin"}
    app.dependency_overrides[require_user] = lambda: identity
    with patch("router.get_admin_db", return_value=db):
        yield TestClient(app), db, identity
    app.dependency_overrides = {}


def test_lista_escopada_com_itens_e_formato_do_painel(queue):
    client, _db, _id = queue
    for path in ("/orders", "/orders/"):
        resp = client.get(path)
        assert resp.status_code == 200
        data = resp.json()
        assert isinstance(data, list)
        # Só a própria loja, sem apagado, mais recente primeiro.
        assert [o["id"] for o in data] == ["ord2", "ord1"]
        first = data[1]
        assert first["status"] == "new"
        assert first["total"] == 32.0
        assert first["discount"] == first["discount_amount"] == 3.0
        assert first["customer_name"] == "Ana"
        assert first["customer"] == {"id": "cli1", "name": "Ana",
                                      "phone": "98999990000"}
        assert first["order_items"] == first["items"]
        item = first["order_items"][0]
        assert item["product_name"] == "Burger"
        assert item["quantity"] == 2
        assert item["options"]["size"] == "Grande"
        assert item["options"]["addons"] == [
            {"name": "Bacon", "quantity": 1, "price_cents": 400}]


def test_lista_filtro_status_e_all(queue):
    client, _db, _id = queue
    resp = client.get("/orders", params={"status": "preparing"})
    assert [o["id"] for o in resp.json()] == ["ord2"]
    resp = client.get("/orders", params={"all": "true"})
    assert resp.status_code == 200
    assert len(resp.json()) == 2
    assert client.get("/orders", params={"status": "voando"}).status_code == 422


def test_lista_sem_membership_403_e_sem_token_401(queue):
    client, _db, identity = queue
    identity["restaurant_id"] = None
    assert client.get("/orders").status_code == 403
    app.dependency_overrides = {}
    assert client.get("/orders").status_code == 401
    assert client.patch("/orders/ord1/status",
                        json={"status": "preparing"}).status_code == 401


def test_patch_avanca_fluxo_completo_e_idempotente(queue):
    client, db, _id = queue
    for target in ("preparing", "ready", "out_for_delivery", "delivered",
                   "finished"):
        resp = client.patch("/orders/ord1/status", json={"status": target})
        assert resp.status_code == 200, resp.text
        assert resp.json()["status"] == target
        assert resp.json()["order_items"][0]["product_name"] == "Burger"
    # Repetir o mesmo status é sucesso idempotente (retry do painel).
    resp = client.patch("/orders/ord1/status", json={"status": "finished"})
    assert resp.status_code == 200
    row = next(r for r in db.tables["orders"] if r["id"] == "ord1")
    assert row["status"] == "finished"
    assert row["updated_at"] != "2026-12-23T12:00:00+00:00"


def test_patch_pronto_sem_entrega_finaliza_e_cancela(queue):
    client, _db, _id = queue
    # Retirada pronta -> finished (botão Finalizar do quadro).
    assert client.patch("/orders/ord2/status",
                        json={"status": "ready"}).status_code == 200
    assert client.patch("/orders/ord2/status",
                        json={"status": "finished"}).status_code == 200
    # Cancelar pedido novo; grafia cancelled normaliza para canceled.
    resp = client.patch("/orders/ord1/status", json={"status": "cancelled"})
    assert resp.status_code == 200
    assert resp.json()["status"] == "canceled"


def test_patch_transicao_invalida_409_e_status_invalido_422(queue):
    client, _db, _id = queue
    # Regressão preparing -> new.
    assert client.patch("/orders/ord2/status",
                        json={"status": "new"}).status_code == 409
    # Status desconhecido / campo extra.
    assert client.patch("/orders/ord1/status",
                        json={"status": "voando"}).status_code == 422
    assert client.patch("/orders/ord1/status",
                        json={"status": "preparing",
                              "total": 0}).status_code == 422
    # Terminal não sai: finaliza e tenta voltar.
    client.patch("/orders/ord1/status", json={"status": "finished"})
    assert client.patch("/orders/ord1/status",
                        json={"status": "preparing"}).status_code == 409
    assert client.patch("/orders/ord1/status",
                        json={"status": "canceled"}).status_code == 409


def test_patch_outra_loja_404_sem_vazar(queue):
    client, db, _id = queue
    resp = client.patch("/orders/ord-outra/status",
                        json={"status": "preparing"})
    assert resp.status_code == 404
    assert client.patch("/orders/nao-existe/status",
                        json={"status": "preparing"}).status_code == 404
    row = next(r for r in db.tables["orders"] if r["id"] == "ord-outra")
    assert row["status"] == "new"


def test_patch_ifood_409_usa_acao_propria(queue):
    client, db, _id = queue
    db.tables["orders"].append(_order(
        "ord-ifood", status="new", order_source="ifood",
        external_order_id="ext-1"))
    resp = client.patch("/orders/ord-ifood/status",
                        json={"status": "preparing"})
    assert resp.status_code == 409
    assert "iFood" in resp.json()["detail"]


def test_patch_sem_consentimento_403_e_suspenso_402(queue):
    client, db, _id = queue
    db.tables["legal_consents"] = [
        {"user_id": "u1", "document_type": "terms",
         "document_version": "1.0"}]
    resp = client.patch("/orders/ord1/status", json={"status": "preparing"})
    assert resp.status_code == 403
    assert resp.json()["detail"]["code"] == "consent_required"
    assert resp.json()["detail"]["missing"] == ["privacy"]
    # Leitura da fila continua aberta sem consentimento.
    assert client.get("/orders").status_code == 200

    db.tables["legal_consents"].append(
        {"user_id": "u1", "document_type": "privacy",
         "document_version": "1.0"})
    db.tables["restaurants"][0]["subscription_status"] = "suspended"
    resp = client.patch("/orders/ord1/status", json={"status": "preparing"})
    assert resp.status_code == 402
    assert client.get("/orders").status_code == 200
