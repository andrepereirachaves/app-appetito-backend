"""Auth endpoints mediated by the core backend.

Architecture (15/12/2026): no frontend connects to Supabase directly.
Frontends call this backend; the backend talks to Supabase Auth with the
publishable key and resolves membership in public.users with the admin
client. Registration requires real e-mail confirmation, so sign-up never
returns a session. Errors are generic: no account enumeration, no
internal detail, no tokens in logs.
"""

import logging
import os
import re
import unicodedata
from typing import Literal

from fastapi import APIRouter, Depends, Header, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator

from database import get_admin_db, get_auth_client

logger = logging.getLogger(__name__)

auth_router = APIRouter(prefix="/auth", tags=["auth"])

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class EmailPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: str = Field(max_length=254)

    @field_validator("email")
    @classmethod
    def normalize_email(cls, value: str) -> str:
        value = value.strip().lower()
        if not EMAIL_RE.match(value):
            raise ValueError("invalid email")
        return value


class Credentials(EmailPayload):
    password: str = Field(min_length=8, max_length=72)


_COMMON_PASSWORDS = {
    "12345678", "123456789", "1234567890", "password", "password1",
    "senha123", "senha1234", "qwerty123", "11111111", "00000000",
    "87654321", "abc12345", "admin123", "appetito", "restaurante",
}


def validate_strong_password(value: str) -> str:
    """Reject trivially guessable passwords (BDD: 12345678/password passed)."""
    lowered = value.lower()
    if lowered in _COMMON_PASSWORDS:
        raise ValueError("password too weak")
    if len(set(value)) == 1:
        raise ValueError("password too weak")
    if value.isdigit() and (
        value in "".join(str(i % 10) for i in range(30))
        or value in "".join(str(9 - (i % 10)) for i in range(30))
    ):
        raise ValueError("password too weak")
    if not any(c.isalpha() for c in value) or not any(c.isdigit() for c in value):
        raise ValueError("password must contain letters and digits")
    return value


class RegisterPayload(Credentials):
    @field_validator("password")
    @classmethod
    def strong_password(cls, value: str) -> str:
        return validate_strong_password(value)


class ResetPasswordPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    password: str = Field(min_length=8, max_length=72)

    @field_validator("password")
    @classmethod
    def strong_password(cls, value: str) -> str:
        return validate_strong_password(value)


def _auth_client_or_503():
    client = get_auth_client()
    if client is None:
        raise HTTPException(
            status_code=503,
            detail={"code": "auth_not_configured", "message": "Auth unavailable"},
        )
    return client


def _error_code(exc: Exception) -> str:
    code = str(getattr(exc, "code", None) or "")
    message = str(getattr(exc, "message", "") or exc).lower()
    status = getattr(exc, "status", None) or getattr(exc, "status_code", None)
    if code == "email_not_confirmed" or "email not confirmed" in message:
        return "email_not_confirmed"
    if code == "weak_password" or ("password" in message and "weak" in message):
        return "weak_password"
    if code in {"user_already_exists", "email_exists"} or "already registered" in message or "already exists" in message:
        return "user_already_exists"
    if code in {"email_address_invalid", "validation_failed"} or "invalid email" in message or "unable to validate email" in message:
        return "email_address_invalid"
    if (
        status == 429
        or code in {"over_email_send_rate_limit", "over_request_rate_limit", "over_sms_send_rate_limit"}
        or "rate limit" in message
        or "too many" in message
    ):
        return "rate_limited"
    if isinstance(status, int) and status >= 500:
        return "auth_unavailable"
    return code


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
async def register(payload: RegisterPayload):
    """Create the Auth account; e-mail confirmation is required to log in.

    Anti-enumeration covers only "e-mail already registered": that case
    gets the same generic confirmation-pending body as a fresh sign-up.
    Real failures are honest (BDD critico 2): a rate-limited e-mail send
    or an Auth outage must never be masked as "confirm your e-mail"
    when no account was created.
    """
    client = _auth_client_or_503()
    try:
        client.auth.sign_up(
            {"email": payload.email, "password": payload.password}
        )
    except Exception as exc:
        code = _error_code(exc)
        if code == "weak_password":
            raise HTTPException(
                status_code=422,
                detail={"code": "weak_password", "message": "Password too weak"},
            )
        if code == "email_address_invalid":
            raise HTTPException(
                status_code=422,
                detail={"code": "invalid_email", "message": "Invalid e-mail"},
            )
        if code == "rate_limited":
            logger.warning("register rate limited by auth provider")
            raise HTTPException(
                status_code=429,
                detail={
                    "code": "register_rate_limited",
                    "message": "Too many attempts; try again in a few minutes",
                },
            )
        if code != "user_already_exists":
            logger.warning(
                "register failed error=%s code=%s", type(exc).__name__, code or "-"
            )
            raise HTTPException(
                status_code=503,
                detail={
                    "code": "register_unavailable",
                    "message": "Registration unavailable; try again later",
                },
            )
        logger.info("register returned generic response (existing e-mail)")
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


@auth_router.post("/forgot-password", status_code=202)
async def forgot_password(payload: EmailPayload):
    """Ask Supabase Auth to e-mail a recovery link.

    Always answers the same generic body, whether or not the e-mail has
    an account, so the endpoint cannot enumerate users. The redirect
    target comes from PASSWORD_RESET_REDIRECT_URL when configured; it
    must also be allowlisted in the Supabase Auth settings.
    """
    client = _auth_client_or_503()
    redirect_url = (os.getenv("PASSWORD_RESET_REDIRECT_URL") or "").strip()
    try:
        if redirect_url:
            client.auth.reset_password_email(
                payload.email, {"redirect_to": redirect_url}
            )
        else:
            client.auth.reset_password_email(payload.email)
    except Exception as exc:
        logger.info(
            "forgot-password returned generic response (%s)", type(exc).__name__
        )
    return {"status": "reset_requested"}


@auth_router.post("/reset-password")
async def reset_password(
    payload: ResetPasswordPayload,
    authorization: str | None = Header(default=None),
):
    """Set a new password using the recovery session token from the e-mail link.

    The token is validated with Supabase Auth, the password is changed
    through the admin client, and every session of the user is signed
    out so the old password cannot keep a live session.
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

    admin = get_admin_db()
    try:
        admin.auth.admin.update_user_by_id(
            str(user.id), {"password": payload.password}
        )
    except Exception as exc:
        if _error_code(exc) == "weak_password":
            raise HTTPException(
                status_code=422,
                detail={"code": "weak_password", "message": "Password too weak"},
            )
        logger.exception("password reset update failed")
        raise HTTPException(
            status_code=503,
            detail={
                "code": "password_reset_unavailable",
                "message": "Password reset unavailable",
            },
        )

    try:
        admin.auth.admin.sign_out(token, "global")
    except Exception:
        logger.exception("password reset session invalidation failed")
        raise HTTPException(
            status_code=503,
            detail={
                "code": "password_reset_unavailable",
                "message": "Password reset unavailable",
            },
        )
    return {"status": "password_updated"}


class OnboardingPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=120)
    document: str = Field(default="", max_length=20)
    phone: str = Field(default="", max_length=20)
    cep: str = Field(default="", max_length=9)
    street: str = Field(default="", max_length=160)
    number: str = Field(default="", max_length=20)
    complement: str = Field(default="", max_length=80)
    neighborhood: str = Field(default="", max_length=80)
    city: str = Field(default="", max_length=80)
    state: str = Field(default="", max_length=30)

    @field_validator("*", mode="before")
    @classmethod
    def strip_strings(cls, value):
        return value.strip() if isinstance(value, str) else value

    @field_validator("name")
    @classmethod
    def name_not_blank(cls, value: str) -> str:
        if len(value) < 2:
            raise ValueError("name is required")
        return value

    @field_validator("document")
    @classmethod
    def document_valid(cls, value: str) -> str:
        """CPF (11) or CNPJ (14) with check digits, when informed."""
        if not value:
            return value
        digits = re.sub(r"\D", "", value)
        if len(digits) == 11:
            valid = _cpf_valid(digits)
        elif len(digits) == 14:
            valid = _cnpj_valid(digits)
        else:
            valid = False
        if not valid:
            raise ValueError("invalid document")
        return digits

    @field_validator("phone")
    @classmethod
    def phone_valid(cls, value: str) -> str:
        if not value:
            return value
        digits = re.sub(r"\D", "", value)
        if digits.startswith("55") and len(digits) in {12, 13}:
            digits = digits[2:]
        if len(digits) not in {10, 11} or digits[0] == "0":
            raise ValueError("invalid phone")
        if len(digits) == 11 and digits[2] != "9":
            raise ValueError("invalid phone")
        return digits

    @field_validator("cep")
    @classmethod
    def cep_valid(cls, value: str) -> str:
        if not value:
            return value
        digits = re.sub(r"\D", "", value)
        if len(digits) != 8:
            raise ValueError("invalid cep")
        return digits

    @field_validator("state")
    @classmethod
    def state_valid(cls, value: str) -> str:
        if not value:
            return value
        uf = value.strip().upper()
        if uf not in _UFS:
            raise ValueError("invalid state")
        return uf


_UFS = {
    "AC", "AL", "AP", "AM", "BA", "CE", "DF", "ES", "GO", "MA", "MT", "MS",
    "MG", "PA", "PB", "PR", "PE", "PI", "RJ", "RN", "RS", "RO", "RR", "SC",
    "SP", "SE", "TO",
}


def _check_digit(digits: str, weights) -> int:
    total = sum(int(d) * w for d, w in zip(digits, weights))
    rest = total % 11
    return 0 if rest < 2 else 11 - rest


def _cpf_valid(digits: str) -> bool:
    if len(set(digits)) == 1:
        return False
    return (
        _check_digit(digits[:9], range(10, 1, -1)) == int(digits[9])
        and _check_digit(digits[:10], range(11, 1, -1)) == int(digits[10])
    )


def _cnpj_valid(digits: str) -> bool:
    if len(set(digits)) == 1:
        return False
    return (
        _check_digit(digits[:12], [5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2]) == int(digits[12])
        and _check_digit(digits[:13], [6, 5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2]) == int(digits[13])
    )


def _slugify(name: str) -> str:
    normalized = unicodedata.normalize("NFKD", name)
    ascii_name = normalized.encode("ascii", "ignore").decode("ascii").lower()
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_name).strip("-")[:60].strip("-")
    return slug or "restaurante"


def _onboarding_unavailable() -> HTTPException:
    return HTTPException(
        status_code=503,
        detail={"code": "onboarding_unavailable", "message": "Onboarding unavailable"},
    )


def _unique_slug(db, base_slug: str) -> str:
    candidate = base_slug
    for suffix in range(2, 52):
        result = (
            db.from_("restaurants")
            .select("id")
            .eq("slug", candidate)
            .limit(1)
            .execute()
        )
        if not (result.data or []):
            return candidate
        candidate = f"{base_slug[: 60 - len(str(suffix)) - 1]}-{suffix}"
    raise _onboarding_unavailable()


@auth_router.post("/onboarding", status_code=201)
async def onboarding(
    payload: OnboardingPayload,
    identity: dict = Depends(require_user),
):
    """Create the restaurant and the admin membership for a confirmed user.

    Idempotent: a user who already has membership gets the existing
    restaurant back and nothing is created. No subscription/trial here.
    """
    if identity.get("restaurant_id"):
        return JSONResponse(
            status_code=200,
            content={
                "restaurant_id": identity["restaurant_id"],
                "role": identity.get("role"),
                "already_onboarded": True,
            },
        )
    if not identity.get("email"):
        raise _onboarding_unavailable()

    db = get_admin_db()
    try:
        slug = _unique_slug(db, _slugify(payload.name))
        created = (
            db.from_("restaurants")
            .insert(
                {
                    "name": payload.name,
                    "document": payload.document or None,
                    "slug": slug,
                    "active": True,
                    "phone": payload.phone or None,
                    "config_json": {
                        "address": {
                            "cep": payload.cep,
                            "street": payload.street,
                            "number": payload.number,
                            "complement": payload.complement,
                            "neighborhood": payload.neighborhood,
                            "city": payload.city,
                            "state": payload.state,
                        }
                    },
                }
            )
            .execute()
        )
        rows = created.data or []
        if not rows or not rows[0].get("id"):
            raise _onboarding_unavailable()
        restaurant_id = rows[0]["id"]
    except HTTPException:
        raise
    except Exception:
        logger.exception("onboarding restaurant creation failed")
        raise _onboarding_unavailable()

    try:
        db.from_("users").insert(
            {
                "id": identity["id"],
                "restaurant_id": restaurant_id,
                "email": identity["email"],
                "name": payload.name,
                "role": "admin",
            }
        ).execute()
    except Exception:
        logger.exception("onboarding membership creation failed; compensating")
        try:
            db.from_("restaurants").delete().eq("id", restaurant_id).execute()
        except Exception:
            logger.exception("onboarding compensation failed")
        raise _onboarding_unavailable()

    return {
        "restaurant_id": restaurant_id,
        "role": "admin",
        "slug": slug,
        "already_onboarded": False,
    }


class ConsentPayload(BaseModel):
    """Acceptance of a versioned legal document (OC-19 follow-up).

    The panel kept consent only in the session because the nucleus had no
    endpoint. Identity always comes from the validated JWT, never from the
    body, so a user can only record consent for themselves.
    """

    model_config = ConfigDict(extra="forbid")

    document_type: Literal["terms", "privacy"]
    document_version: str = Field(min_length=1, max_length=32, pattern=r"^[A-Za-z0-9._-]+$")
    source: Literal["register", "onboarding", "panel"] = "panel"


@auth_router.post("/consents", status_code=201)
async def record_consent(
    payload: ConsentPayload,
    identity: dict = Depends(require_user),
):
    """Record legal consent idempotently per user/document/version.

    Requires migration 20261221120000_create_legal_consents.sql; until it
    is applied (separate approval) this fails closed with a generic 503
    instead of pretending the consent was stored.
    """
    row = {
        "user_id": identity["id"],
        "restaurant_id": identity.get("restaurant_id"),
        "document_type": payload.document_type,
        "document_version": payload.document_version,
        "source": payload.source,
    }
    try:
        result = (
            get_admin_db()
            .from_("legal_consents")
            .upsert(row, on_conflict="user_id,document_type,document_version")
            .execute()
        )
    except Exception as exc:
        logger.warning("consent record failed error=%s", type(exc).__name__)
        raise HTTPException(
            status_code=503,
            detail={"code": "consent_unavailable", "message": "Consent unavailable"},
        ) from None
    rows = getattr(result, "data", None) or []
    return {
        "status": "recorded",
        "document_type": payload.document_type,
        "document_version": payload.document_version,
        "accepted_at": rows[0].get("accepted_at") if rows else None,
    }
