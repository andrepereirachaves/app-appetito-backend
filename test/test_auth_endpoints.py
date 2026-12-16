"""Auth no núcleo: endpoints /auth/* mediando Supabase Auth.

Mocks dos clientes Supabase, sem rede real. Cobre registro genérico,
login com e sem membership, credencial errada, e-mail não confirmado,
/auth/me com e sem token, logout e auth não configurado (503).
"""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

USER_ID = "11111111-1111-4111-8111-111111111111"
RESTAURANT_ID = "22222222-2222-4222-8222-222222222222"
NEW_RESTAURANT_ID = "33333333-3333-4333-8333-333333333333"


class FakeAuthError(Exception):
    def __init__(self, message, code=None):
        super().__init__(message)
        self.message = message
        self.code = code


class FakeQuery:
    def __init__(self, admin, table):
        self.admin = admin
        self.table = table
        self.filters = []
        self.mode = "select"
        self.payload = None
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

    def insert(self, payload):
        self.mode = "insert"
        self.payload = payload
        return self

    def delete(self):
        self.mode = "delete"
        return self

    def _filtered(self):
        rows = self.admin.tables[self.table]
        for field, value in self.filters:
            rows = [r for r in rows if r.get(field) == value]
        return rows

    def execute(self):
        if self.mode == "insert":
            if self.table == "users" and self.admin.fail_users_insert:
                raise FakeAuthError("insert failed")
            row = dict(self.payload)
            row.setdefault("id", NEW_RESTAURANT_ID)
            row.setdefault("deleted_at", None)
            self.admin.tables[self.table].append(row)
            return SimpleNamespace(data=[row])
        if self.mode == "delete":
            removed = self._filtered()
            self.admin.tables[self.table] = [
                r for r in self.admin.tables[self.table] if r not in removed
            ]
            return SimpleNamespace(data=removed)
        rows = self._filtered()
        if self.limit_value is not None:
            rows = rows[: self.limit_value]
        return SimpleNamespace(data=[dict(r) for r in rows])


class FakeAdminDb:
    def __init__(self, users=None, restaurants=None, fail_users_insert=False):
        self.tables = {
            "users": list(users or []),
            "restaurants": list(restaurants or []),
        }
        self.fail_users_insert = fail_users_insert
        self.signed_out = []
        self.signed_out_scopes = []
        self.updated_users = []
        self.auth = SimpleNamespace(
            admin=SimpleNamespace(
                sign_out=self._sign_out,
                update_user_by_id=self._update_user_by_id,
            )
        )

    @property
    def users(self):
        return self.tables["users"]

    @property
    def restaurants(self):
        return self.tables["restaurants"]

    def _sign_out(self, token, scope="global"):
        if token != "access-token":
            raise FakeAuthError("invalid token")
        self.signed_out.append(token)
        self.signed_out_scopes.append(scope)

    def _update_user_by_id(self, user_id, attributes):
        self.updated_users.append((user_id, attributes))
        return SimpleNamespace(user=SimpleNamespace(id=user_id))

    def from_(self, table):
        return FakeQuery(self, table)


class FakeAuthClient:
    def __init__(self, behavior="ok"):
        self.behavior = behavior
        self.reset_calls = []
        self.auth = SimpleNamespace(
            sign_up=self._sign_up,
            sign_in_with_password=self._sign_in,
            get_user=self._get_user,
            reset_password_email=self._reset_password_email,
        )

    def _sign_up(self, credentials):
        if self.behavior == "already_registered":
            raise FakeAuthError("User already registered", code="user_already_exists")
        return SimpleNamespace(
            user=SimpleNamespace(id=USER_ID, email=credentials["email"]),
            session=None,
        )

    def _sign_in(self, credentials):
        if self.behavior == "invalid":
            raise FakeAuthError(
                "Invalid login credentials", code="invalid_credentials"
            )
        if self.behavior == "not_confirmed":
            raise FakeAuthError(
                "Email not confirmed", code="email_not_confirmed"
            )
        return SimpleNamespace(
            user=SimpleNamespace(id=USER_ID, email=credentials["email"]),
            session=SimpleNamespace(
                access_token="access-token",
                refresh_token="refresh-token",
                expires_in=3600,
            ),
        )

    def _get_user(self, token):
        if token != "access-token":
            raise FakeAuthError("invalid token")
        return SimpleNamespace(
            user=SimpleNamespace(id=USER_ID, email="dono@teste.local")
        )

    def _reset_password_email(self, email, options=None):
        self.reset_calls.append((email, options))
        if self.behavior == "reset_unknown":
            raise FakeAuthError("User not found", code="user_not_found")
        return SimpleNamespace()


def member_row():
    return {
        "id": USER_ID,
        "restaurant_id": RESTAURANT_ID,
        "role": "admin",
        "email": "dono@teste.local",
        "deleted_at": None,
    }


@pytest.fixture
def auth_mocks():
    state = {}

    def setup(
        behavior="ok",
        users=None,
        configured=True,
        restaurants=None,
        fail_users_insert=False,
    ):
        admin = FakeAdminDb(
            users=users,
            restaurants=restaurants,
            fail_users_insert=fail_users_insert,
        )
        auth_client = FakeAuthClient(behavior=behavior) if configured else None
        state["admin"] = admin
        state["auth_client"] = auth_client
        patches = [
            patch("auth_router.get_auth_client", return_value=auth_client),
            patch("auth_router.get_admin_db", return_value=admin),
        ]
        for p in patches:
            p.start()
        state["patches"] = patches
        return state

    yield setup
    for p in state.get("patches", []):
        p.stop()


def test_register_generic_confirmation_pending(client, auth_mocks):
    auth_mocks()
    res = client.post(
        "/auth/register",
        json={"email": " Novo@Teste.local ", "password": "senha-forte-1"},
    )
    assert res.status_code == 202
    assert res.json()["status"] == "confirmation_pending"


def test_register_does_not_enumerate_existing_email(client, auth_mocks):
    auth_mocks(behavior="already_registered")
    res = client.post(
        "/auth/register",
        json={"email": "dono@teste.local", "password": "senha-forte-1"},
    )
    assert res.status_code == 202
    assert res.json()["status"] == "confirmation_pending"


def test_register_rejects_short_password(client, auth_mocks):
    auth_mocks()
    res = client.post(
        "/auth/register",
        json={"email": "novo@teste.local", "password": "curta"},
    )
    assert res.status_code == 422


def test_login_with_membership(client, auth_mocks):
    auth_mocks(users=[member_row()])
    res = client.post(
        "/auth/login",
        json={"email": "dono@teste.local", "password": "senha-forte-1"},
    )
    assert res.status_code == 200
    body = res.json()
    assert body["access_token"] == "access-token"
    assert body["refresh_token"] == "refresh-token"
    assert body["user"] == {
        "id": USER_ID,
        "email": "dono@teste.local",
        "restaurant_id": RESTAURANT_ID,
        "role": "admin",
    }


def test_login_without_membership_waits_onboarding(client, auth_mocks):
    auth_mocks(users=[])
    res = client.post(
        "/auth/login",
        json={"email": "novo@teste.local", "password": "senha-forte-1"},
    )
    assert res.status_code == 200
    assert res.json()["user"]["restaurant_id"] is None
    assert res.json()["user"]["role"] is None


def test_login_invalid_credentials_generic_401(client, auth_mocks):
    auth_mocks(behavior="invalid")
    res = client.post(
        "/auth/login",
        json={"email": "dono@teste.local", "password": "errada-123"},
    )
    assert res.status_code == 401
    assert res.json()["detail"]["code"] == "invalid_credentials"


def test_login_email_not_confirmed_403(client, auth_mocks):
    auth_mocks(behavior="not_confirmed")
    res = client.post(
        "/auth/login",
        json={"email": "novo@teste.local", "password": "senha-forte-1"},
    )
    assert res.status_code == 403
    assert res.json()["detail"]["code"] == "email_not_confirmed"


def test_me_without_token_401(client, auth_mocks):
    auth_mocks(users=[member_row()])
    res = client.get("/auth/me")
    assert res.status_code == 401


def test_me_with_valid_token_resolves_membership(client, auth_mocks):
    auth_mocks(users=[member_row()])
    res = client.get(
        "/auth/me", headers={"Authorization": "Bearer access-token"}
    )
    assert res.status_code == 200
    assert res.json()["user"]["restaurant_id"] == RESTAURANT_ID
    assert res.json()["user"]["role"] == "admin"


def test_me_with_invalid_token_401(client, auth_mocks):
    auth_mocks(users=[member_row()])
    res = client.get(
        "/auth/me", headers={"Authorization": "Bearer token-invalido"}
    )
    assert res.status_code == 401


def test_logout_invalidates_session(client, auth_mocks):
    state = auth_mocks(users=[member_row()])
    res = client.post(
        "/auth/logout", headers={"Authorization": "Bearer access-token"}
    )
    assert res.status_code == 200
    assert state["admin"].signed_out == ["access-token"]


def test_logout_without_token_401(client, auth_mocks):
    auth_mocks()
    res = client.post("/auth/logout")
    assert res.status_code == 401


def test_auth_not_configured_fails_closed_503(client, auth_mocks):
    auth_mocks(configured=False)
    res = client.post(
        "/auth/login",
        json={"email": "dono@teste.local", "password": "senha-forte-1"},
    )
    assert res.status_code == 503
    assert res.json()["detail"]["code"] == "auth_not_configured"


ONBOARDING_BODY = {
    "name": "Açaí do Zé",
    "document": "12345678000199",
    "phone": "98999990000",
    "cep": "65000000",
    "street": "Rua das Flores",
    "number": "10",
    "complement": "",
    "neighborhood": "Centro",
    "city": "São Luís",
    "state": "MA",
}

AUTH_HEADER = {"Authorization": "Bearer access-token"}


def test_onboarding_creates_restaurant_and_admin(client, auth_mocks):
    state = auth_mocks(users=[])
    res = client.post("/auth/onboarding", json=ONBOARDING_BODY, headers=AUTH_HEADER)
    assert res.status_code == 201
    body = res.json()
    assert body == {
        "restaurant_id": NEW_RESTAURANT_ID,
        "role": "admin",
        "slug": "acai-do-ze",
        "already_onboarded": False,
    }
    restaurant = state["admin"].restaurants[0]
    assert restaurant["name"] == "Açaí do Zé"
    assert restaurant["active"] is True
    assert restaurant["config_json"]["address"]["city"] == "São Luís"
    user = state["admin"].users[0]
    assert user["id"] == USER_ID
    assert user["restaurant_id"] == NEW_RESTAURANT_ID
    assert user["email"] == "dono@teste.local"
    assert user["role"] == "admin"


def test_onboarding_idempotent_with_membership(client, auth_mocks):
    state = auth_mocks(users=[member_row()])
    res = client.post("/auth/onboarding", json=ONBOARDING_BODY, headers=AUTH_HEADER)
    assert res.status_code == 200
    assert res.json() == {
        "restaurant_id": RESTAURANT_ID,
        "role": "admin",
        "already_onboarded": True,
    }
    assert state["admin"].restaurants == []
    assert len(state["admin"].users) == 1


def test_onboarding_slug_suffix_on_conflict(client, auth_mocks):
    state = auth_mocks(
        users=[],
        restaurants=[{"id": RESTAURANT_ID, "slug": "acai-do-ze", "deleted_at": None}],
    )
    res = client.post("/auth/onboarding", json=ONBOARDING_BODY, headers=AUTH_HEADER)
    assert res.status_code == 201
    assert res.json()["slug"] == "acai-do-ze-2"
    assert len(state["admin"].restaurants) == 2


def test_onboarding_compensates_when_membership_fails(client, auth_mocks):
    state = auth_mocks(users=[], fail_users_insert=True)
    res = client.post("/auth/onboarding", json=ONBOARDING_BODY, headers=AUTH_HEADER)
    assert res.status_code == 503
    assert res.json()["detail"]["code"] == "onboarding_unavailable"
    assert state["admin"].restaurants == []
    assert state["admin"].users == []


def test_onboarding_without_token_401(client, auth_mocks):
    auth_mocks(users=[])
    res = client.post("/auth/onboarding", json=ONBOARDING_BODY)
    assert res.status_code == 401


def test_onboarding_invalid_body_422(client, auth_mocks):
    auth_mocks(users=[])
    res = client.post(
        "/auth/onboarding",
        json={"name": "  ", "campo_extra": "x"},
        headers=AUTH_HEADER,
    )
    assert res.status_code == 422


def test_forgot_password_generic_for_existing_email(client, auth_mocks, monkeypatch):
    monkeypatch.delenv("PASSWORD_RESET_REDIRECT_URL", raising=False)
    state = auth_mocks()
    res = client.post(
        "/auth/forgot-password", json={"email": " Dono@Teste.local "}
    )
    assert res.status_code == 202
    assert res.json() == {"status": "reset_requested"}
    assert state["auth_client"].reset_calls == [("dono@teste.local", None)]


def test_forgot_password_does_not_enumerate_unknown_email(
    client, auth_mocks, monkeypatch
):
    monkeypatch.delenv("PASSWORD_RESET_REDIRECT_URL", raising=False)
    auth_mocks(behavior="reset_unknown")
    res = client.post(
        "/auth/forgot-password", json={"email": "ninguem@teste.local"}
    )
    assert res.status_code == 202
    assert res.json() == {"status": "reset_requested"}


def test_forgot_password_uses_configured_redirect(client, auth_mocks, monkeypatch):
    monkeypatch.setenv(
        "PASSWORD_RESET_REDIRECT_URL", "https://app.exemplo.local/admin/reset-password"
    )
    state = auth_mocks()
    res = client.post(
        "/auth/forgot-password", json={"email": "dono@teste.local"}
    )
    assert res.status_code == 202
    assert state["auth_client"].reset_calls == [
        (
            "dono@teste.local",
            {"redirect_to": "https://app.exemplo.local/admin/reset-password"},
        )
    ]


def test_forgot_password_not_configured_503(client, auth_mocks):
    auth_mocks(configured=False)
    res = client.post(
        "/auth/forgot-password", json={"email": "dono@teste.local"}
    )
    assert res.status_code == 503
    assert res.json()["detail"]["code"] == "auth_not_configured"


def test_reset_password_updates_and_signs_out_everywhere(client, auth_mocks):
    state = auth_mocks(users=[member_row()])
    res = client.post(
        "/auth/reset-password",
        json={"password": "nova-senha-forte-1"},
        headers=AUTH_HEADER,
    )
    assert res.status_code == 200
    assert res.json() == {"status": "password_updated"}
    assert state["admin"].updated_users == [
        (USER_ID, {"password": "nova-senha-forte-1"})
    ]
    assert state["admin"].signed_out == ["access-token"]
    assert state["admin"].signed_out_scopes == ["global"]


def test_reset_password_without_token_401(client, auth_mocks):
    state = auth_mocks()
    res = client.post(
        "/auth/reset-password", json={"password": "nova-senha-forte-1"}
    )
    assert res.status_code == 401
    assert state["admin"].updated_users == []


def test_reset_password_invalid_token_401(client, auth_mocks):
    state = auth_mocks()
    res = client.post(
        "/auth/reset-password",
        json={"password": "nova-senha-forte-1"},
        headers={"Authorization": "Bearer token-invalido"},
    )
    assert res.status_code == 401
    assert state["admin"].updated_users == []


def test_reset_password_short_password_422(client, auth_mocks):
    state = auth_mocks()
    res = client.post(
        "/auth/reset-password",
        json={"password": "curta"},
        headers=AUTH_HEADER,
    )
    assert res.status_code == 422
    assert state["admin"].updated_users == []
