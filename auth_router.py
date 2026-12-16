"""Auth endpoints mediated by the core backend.

Architecture (15/12/2026): no frontend connects to Supabase directly.
Frontends call this backend; the backend talks to Supabase Auth with the
publishable key and resolves membership in public.users with the admin
client. Registration requires real e-mail confirmation, so sign-up never
returns a session. Errors are generic: no account enumeration, no
internal detail, no tokens in logs.
"""

import logging
import re

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator

from database import get_admin_db, get_auth_client

logger = logging.getLogger(__name__)

auth_router = APIRouter(prefix="/auth", tags=["auth"])

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class Credentials(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: str = Field(max_length=254)
    password: str = Field(min_length=8, max_length=72)

    @field_validator("email")
    @classmethod
    def normalize_email(cls, value: str) -> str:
        value = value.strip().lower()
        if not EMAIL_RE.match(value):
            raise ValueError("invalid email")
        return value


def _auth_client_or_503():
    client = get_auth_client()
    if client is None:
        raise HTTPException(
            status_code=503,
            detail={"code": "auth_not_configured", "message": "Auth unavailable"},
        )
    return client


def _error_code(exc: Exception) -> str:
    code = getattr(exc, "code", None) or ""
    message = str(getattr(exc, "message", "") or exc).lower()
    if code == "email_not_confirmed" or "email not confirmed" in message:
        return "email_not_confirmed"
    if code == "weak_password" or "password" in message and "weak" in message:
        return "weak_password"
    return str(code)


def _resolve_identity(user_id: str, email: str | None) -> dict:
    """Membership from public.users; nulls when onboarding is still pending."""
    identity = {
        "id": user_id,
        "email": email,
        "restaurant_id": None,
        "role": None,
    }
    try:
        result = (
            get_admin_db()
            .from_("users")
            .select("id,restaurant_id,role,email")
            .eq("id", user_id)
            .is_("deleted_at", "null")
            .limit(1)
            .execute()
        )
        rows = result.data or []
    except Exception:
        logger.exception("membership lookup failed")
        raise HTTPException(
            status_code=503,
            detail={"code": "auth_unavailable", "message": "Auth unavailable"},
        )
    if rows:
        row = rows[0]
        identity["restaurant_id"] = row.get("restaurant_id")
        identity["role"] = row.get("role")
        identity["email"] = identity["email"] or row.get("email")
    return identity


def _bearer_token(authorization: str | None) -> str:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(
            status_code=401,
            detail={"code": "unauthorized", "message": "Unauthorized"},
        )
    token = authorization[7:].strip()
    if not token:
        raise HTTPException(
            status_code=401,
            detail={"code": "unauthorized", "message": "Unauthorized"},
        )
    return token


async def require_user(authorization: str | None = Header(default=None)) -> dict:
    """Validate the Supabase JWT and resolve membership/role.

    Reusable dependency for panel routes: handlers receive the identity
    dict with id, email, restaurant_id and role already resolved.
    """
    token = _bearer_token(authorization)
    client = _auth_client_or_503()
    try:
        response = client.auth.get_user(token)
        user = getattr(response, "user", None)
    except Exception:
        user = None
    if user is None or not getattr(user, "id", None):
        raise HTTPException(
            status_code=401,
            detail={"code": "unauthorized", "message": "Unauthorized"},
        )
    return _resolve_identity(str(user.id), getattr(user, "email", None))


@auth_router.post("/register", status_code=202)
async def register(payload: Credentials):
    """Create the Auth account; e-mail confirmation is required to log in.

    Always answers the same generic confirmation-pending body, whether or
    not the e-mail already has an account.
    """
    client = _auth_client_or_503()
    try:
        client.auth.sign_up(
            {"email": payload.email, "password": payload.password}
        )
    except Exception as exc:
        if _error_code(exc) == "weak_password":
            raise HTTPException(
                status_code=422,
                detail={"code": "weak_password", "message": "Password too weak"},
            )
        # Already registered, rate limited or any other Auth error: keep
        # the generic answer so registration cannot enumerate accounts.
        logger.info("register returned generic response (%s)", type(exc).__name__)
    return {
        "status": "confirmation_pending",
        "message": "Check your e-mail to confirm the account",
    }


@auth_router.post("/login")
async def login(payload: Credentials):
    client = _auth_client_or_503()
    try:
        response = client.auth.sign_in_with_password(
            {"email": payload.email, "password": payload.password}
        )
    except Exception as exc:
        if _error_code(exc) == "email_not_confirmed":
            raise HTTPException(
                status_code=403,
                detail={
                    "code": "email_not_confirmed",
                    "message": "Confirm your e-mail before logging in",
                },
            )
        raise HTTPException(
            status_code=401,
            detail={"code": "invalid_credentials", "message": "Invalid credentials"},
        )
    session = getattr(response, "session", None)
    user = getattr(response, "user", None)
    if session is None or user is None or not getattr(user, "id", None):
        raise HTTPException(
            status_code=401,
            detail={"code": "invalid_credentials", "message": "Invalid credentials"},
        )
    identity = _resolve_identity(str(user.id), getattr(user, "email", None))
    return {
        "access_token": session.access_token,
        "refresh_token": session.refresh_token,
        "expires_in": getattr(session, "expires_in", None),
        "token_type": "bearer",
        "user": identity,
    }


@auth_router.post("/logout")
async def logout(authorization: str | None = Header(default=None)):
    token = _bearer_token(authorization)
    _auth_client_or_503()
    try:
        get_admin_db().auth.admin.sign_out(token)
    except Exception:
        raise HTTPException(
            status_code=401,
            detail={"code": "unauthorized", "message": "Unauthorized"},
        )
    return {"status": "logged_out"}


@auth_router.get("/me")
async def me(identity: dict = Depends(require_user)):
    return {"user": identity}
