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


class FakeAuthError(Exception):
    def __init__(self, message, code=None):
        super().__init__(message)
        self.message = message
        self.code = code


class FakeQuery:
    def __init__(self, rows):
        self.rows = rows

    def select(self, *args, **kwargs):
        return self

    def eq(self, field, value):
        self.rows = [r for r in self.rows if r.get(field) == value]
        return self

    def is_(self, field, value):
        if value == "null":
            self.rows = [r for r in self.rows if r.get(field) is None]
        return self

    def limit(self, value):
        self.rows = self.rows[:value]
        return self

    def execute(self):
        return SimpleNamespace(data=self.rows)


class FakeAdminDb:
    def __init__(self, users=None):
        self.users = users or []
        self.signed_out = []
        self.auth = SimpleNamespace(
            admin=SimpleNamespace(sign_out=self._sign_out)
        )

    def _sign_out(self, token):
        if token != "access-token":
            raise FakeAuthError("invalid token")
        self.signed_out.append(token)

    def from_(self, table):
        assert table == "users"
        return FakeQuery(list(self.users))


class FakeAuthClient:
    def __init__(self, behavior="ok"):
        self.behavior = behavior
        self.auth = SimpleNamespace(
            sign_up=self._sign_up,
            sign_in_with_password=self._sign_in,
            get_user=self._get_user,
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

    def setup(behavior="ok", users=None, configured=True):
        admin = FakeAdminDb(users=users)
        auth_client = FakeAuthClient(behavior=behavior) if configured else None
        state["admin"] = admin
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
