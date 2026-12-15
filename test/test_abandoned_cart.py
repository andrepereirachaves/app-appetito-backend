"""Security item 4: abandoned-cart WhatsApp reminder is internal-only."""

from copy import deepcopy
from unittest.mock import AsyncMock, patch

import pytest

import router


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

    def is_(self, field, value):
        if value == "null":
            self.filters.append(lambda row, f=field: row.get(f) is None)
        else:
            self.filters.append(lambda row, f=field, v=value: row.get(f) == v)
        return self

    def limit(self, value):
        self.limit_value = value
        return self

    def insert(self, data):
        self.operation = "insert"
        self.payload = data
        return self

    def execute(self):
        if self.table in self.db.fail_tables:
            raise RuntimeError("database detail that must not leak")
        rows = self.db.tables.setdefault(self.table, [])
        if self.operation == "insert":
            row = deepcopy(self.payload)
            row.setdefault("id", f"{self.table}-{len(rows) + 1}")
            rows.append(row)
            return MockResponse([deepcopy(row)])
        result = [
            deepcopy(row)
            for row in rows
            if all(check(row) for check in self.filters)
        ]
        if self.limit_value is not None:
            result = result[: self.limit_value]
        return MockResponse(result)


class FakeDB:
    def __init__(self, tables=None, fail_tables=()):
        self.tables = deepcopy(
            tables
            or {
                "restaurants": [
                    {
                        "id": "rest-1",
                        "name": "Casa Um",
                        "slug": "casa-um",
                        "active": True,
                        "deleted_at": None,
                    },
                    {
                        "id": "rest-inactive",
                        "name": "Casa Fechada",
                        "slug": "casa-fechada",
                        "active": False,
                        "deleted_at": None,
                    },
                ],
                "carts_abandoned": [],
            }
        )
        self.fail_tables = set(fail_tables)

    def from_(self, table):
        return FakeQuery(self, table)


API_KEY = "test-internal-key"
HEADERS = {"X-Internal-Api-Key": API_KEY}


def payload(**overrides):
    data = {
        "restaurant_id": "rest-1",
        "customer_phone": "+55 11 99999-8888",
        "customer_name": "João Silva",
        "slug": "casa-um",
        "item_count": 3,
        "cart_total_cents": 4500,
        "items_summary": "X-Burger, Coca-Cola",
    }
    data.update(overrides)
    return data


@pytest.fixture(autouse=True)
def abandoned_cart_env(monkeypatch):
    monkeypatch.setenv("ABANDONED_CART_API_KEY", API_KEY)
    monkeypatch.delenv("ABANDONED_CART_RATE_LIMIT_WINDOW_SECONDS", raising=False)
    monkeypatch.delenv("ABANDONED_CART_RATE_LIMIT_PER_PHONE", raising=False)
    monkeypatch.delenv("ABANDONED_CART_RATE_LIMIT_PER_RESTAURANT", raising=False)
    router._abandoned_cart_attempts.clear()
    yield
    router._abandoned_cart_attempts.clear()


@pytest.fixture
def db():
    fake = FakeDB()
    with patch("router.get_admin_db", return_value=fake):
        yield fake


@pytest.fixture
def whatsapp():
    with patch("router.send_text", new_callable=AsyncMock) as mock:
        yield mock


class TestAbandonedCartSecurity:
    def test_missing_configured_key_fails_closed_503(
        self, client, db, whatsapp, monkeypatch
    ):
        monkeypatch.delenv("ABANDONED_CART_API_KEY", raising=False)

        response = client.post(
            "/abandoned-cart/remind", json=payload(), headers=HEADERS
        )

        assert response.status_code == 503
        whatsapp.assert_not_awaited()
        assert db.tables["carts_abandoned"] == []

    @pytest.mark.parametrize(
        "headers",
        [{}, {"X-Internal-Api-Key": "wrong-key"}],
    )
    def test_missing_or_wrong_key_is_unauthorized(
        self, client, db, whatsapp, headers
    ):
        response = client.post(
            "/abandoned-cart/remind", json=payload(), headers=headers
        )

        assert response.status_code == 401
        whatsapp.assert_not_awaited()
        assert db.tables["carts_abandoned"] == []

    def test_key_in_query_string_is_not_accepted(self, client, db, whatsapp):
        response = client.post(
            f"/abandoned-cart/remind?api_key={API_KEY}", json=payload()
        )

        assert response.status_code == 401
        whatsapp.assert_not_awaited()

    def test_authorized_valid_reminder_sends_once_with_safe_link(
        self, client, db, whatsapp
    ):
        response = client.post(
            "/abandoned-cart/remind", json=payload(), headers=HEADERS
        )

        assert response.status_code == 200
        assert response.json() == {"status": "sent"}
        assert "5511999998888" not in response.text

        whatsapp.assert_awaited_once()
        call_kwargs = whatsapp.call_args[1]
        assert call_kwargs["phone"] == "5511999998888"
        assert "João Silva" in call_kwargs["message"]
        assert "3 itens" in call_kwargs["message"]
        assert "/casa-um?cart_recovery=true" in call_kwargs["message"]
        assert "5511999998888" not in call_kwargs["message"]
        assert "phone=" not in call_kwargs["message"]

        assert len(db.tables["carts_abandoned"]) == 1
        assert db.tables["carts_abandoned"][0]["restaurant_id"] == "rest-1"
        assert db.tables["carts_abandoned"][0]["customer_phone"] == "5511999998888"

    @pytest.mark.parametrize(
        "overrides",
        [
            {"slug": "outra-casa"},
            {"restaurant_id": "rest-missing"},
            {"restaurant_id": "rest-inactive", "slug": "casa-fechada"},
        ],
    )
    def test_restaurant_mismatch_or_missing_does_not_send(
        self, client, db, whatsapp, overrides
    ):
        response = client.post(
            "/abandoned-cart/remind",
            json=payload(**overrides),
            headers=HEADERS,
        )

        assert response.status_code == 404
        whatsapp.assert_not_awaited()
        assert db.tables["carts_abandoned"] == []

    @pytest.mark.parametrize(
        "overrides",
        [
            {"customer_phone": "55-11-telefone"},
            {"customer_phone": "123"},
            {"customer_name": "João\nSilva"},
            {"customer_name": "João\rSilva"},
            {"item_count": 0},
            {"item_count": 101},
            {"cart_total_cents": -1},
            {"cart_total_cents": 10_000_001},
            {"slug": "Casa Um!"},
            {"items_summary": "veja https://example.com/oferta"},
            {"items_summary": "linha um\nlinha dois"},
        ],
    )
    def test_invalid_payload_is_rejected_without_sending(
        self, client, db, whatsapp, overrides
    ):
        response = client.post(
            "/abandoned-cart/remind",
            json=payload(**overrides),
            headers=HEADERS,
        )

        assert response.status_code == 422
        whatsapp.assert_not_awaited()
        assert db.tables["carts_abandoned"] == []

    def test_rate_limit_blocks_repeat_for_same_phone(
        self, client, db, whatsapp
    ):
        first = client.post(
            "/abandoned-cart/remind", json=payload(), headers=HEADERS
        )
        second = client.post(
            "/abandoned-cart/remind", json=payload(), headers=HEADERS
        )

        assert first.status_code == 200
        assert second.status_code == 429
        assert whatsapp.await_count == 1
        assert len(db.tables["carts_abandoned"]) == 1

    def test_persistence_failure_fails_closed_without_sending(
        self, client, whatsapp
    ):
        fake = FakeDB(fail_tables={"carts_abandoned"})
        with patch("router.get_admin_db", return_value=fake):
            response = client.post(
                "/abandoned-cart/remind", json=payload(), headers=HEADERS
            )

        assert response.status_code == 503
        assert "database detail" not in response.text
        whatsapp.assert_not_awaited()

    def test_whatsapp_failure_returns_generic_502(self, client, db, whatsapp):
        whatsapp.side_effect = RuntimeError("provider detail that must not leak")

        response = client.post(
            "/abandoned-cart/remind", json=payload(), headers=HEADERS
        )

        assert response.status_code == 502
        assert response.json() == {"detail": "Failed to send message"}
        assert "provider detail" not in response.text
        assert "5511999998888" not in response.text

    def test_name_formatting_markers_are_sanitized(
        self, client, db, whatsapp
    ):
        response = client.post(
            "/abandoned-cart/remind",
            json=payload(customer_name="*João* _Silva_"),
            headers=HEADERS,
        )

        assert response.status_code == 200
        message = whatsapp.call_args[1]["message"]
        assert "Oi João Silva!" in message
        assert "*João*" not in message
