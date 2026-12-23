import base64
import hashlib
import hmac
import json
import logging
import os
import re
import time
from collections import defaultdict, deque
from threading import Lock
from datetime import UTC, datetime
from decimal import Decimal, ROUND_HALF_UP
from typing import Literal

import httpx
from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    Header,
    HTTPException,
    Query,
    Request,
)
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from auth_router import require_user
from database import get_admin_db
from external_events import (
    mark_error as mark_event_error,
    mark_ignored as mark_event_ignored,
    mark_processed as mark_event_processed,
    register_event,
    summarize_providers,
)
from ifood_integration import (
    IfoodClient,
    IfoodError,
    event_id as ifood_event_id,
    event_type as ifood_event_type,
    process_event as process_ifood_event,
    verify_signature as verify_ifood_signature,
)
from meta import send_facebook_menu_link, send_instagram_menu_link
from operating_rules import (
    is_open_now,
    opening_hours,
    require_legal_consent,
    require_open_for_order,
    require_restaurant_operating,
    restaurant_blocked,
)
from order_payments import (
    decimal_money as _decimal_money,
    fetch_order as _fetch_order,
    is_payable_order as _is_payable_order,
    mark_order_paid_if_matches as _mark_order_paid_if_matches,
    order_restaurant_id as _order_restaurant_id,
    order_total_cents as _order_total_cents,
)
import payment_provider
from payment_provider import PaymentProviderError, PaymentProviderInvalidPayload
from payments import create_mercadopago_payment, create_stripe_checkout_session
from stripe_subscriptions import (
    StripeSubscriptionProvider,
    SubscriptionError,
    access_blocked as subscription_access_blocked,
    pix_automatico_enabled,
    process_webhook as process_subscription_webhook,
    subscription_payment_methods,
)
import mercado_pago_subscriptions as mp_subscriptions
import pix_payments
from pix_payments import PixPaymentError
from telegram_bot import send_menu_link as send_tg_menu_link
from webhooks import (
    dedupe,  # mantido para compatibilidade com testes existentes; rotas usam register_event
    extract_event_id,
    extract_event_type,
    verify_meta_signature,
    verify_telegram_signature,
    verify_ubereats_signature,
    verify_whatsapp_signature,
)
from whatsapp import send_menu_link as send_wa_menu_link
from whatsapp import send_text

logger = logging.getLogger(__name__)


def _robo_headers() -> dict | None:
    """Header da chave interna do robo; None quando nao configurada,
    e ai o webhook cai no fluxo de link sem chamar o robo."""
    key = os.environ.get("ROBO_API_KEY", "")
    if not key:
        return None
    return {"X-Internal-Api-Key": key}

router = APIRouter()

APP_DOMAIN = os.environ.get("APP_DOMAIN", "http://localhost:3000")

# Abandoned-cart reminders send WhatsApp from the restaurant instance, so
# they get their own conservative in-memory limits in addition to the
# internal API key. NOTE: in a multi-process production deployment these
# counters must move to shared storage (item 10); per-process memory only
# bounds abuse within one worker.
_abandoned_cart_attempts: dict[str, deque[float]] = defaultdict(deque)
_abandoned_cart_lock = Lock()


def _positive_env_int(name: str, default: int) -> int:
    try:
        value = int(os.environ.get(name, str(default)))
    except ValueError:
        return default
    return value if value > 0 else default


def _require_abandoned_cart_api_key(request: Request) -> None:
    """Fail closed unless the caller proves it is an internal service."""
    configured = os.environ.get("ABANDONED_CART_API_KEY", "").strip()
    if not configured:
        raise HTTPException(status_code=503, detail="Service unavailable")
    provided = request.headers.get("x-internal-api-key", "")
    if not provided or not hmac.compare_digest(provided, configured):
        raise HTTPException(status_code=401, detail="Unauthorized")


def _internal_health_authorized(request: Request) -> bool:
    """Chave interna opcional para o endpoint de saude das integracoes."""
    configured = os.environ.get("INTEGRATIONS_HEALTH_API_KEY", "").strip()
    if not configured:
        return False
    provided = request.headers.get("x-internal-api-key", "")
    if not provided:
        return False
    return hmac.compare_digest(provided, configured)


def _check_abandoned_cart_rate_limit(restaurant_id: str, phone: str) -> None:
    window = _positive_env_int("ABANDONED_CART_RATE_LIMIT_WINDOW_SECONDS", 3600)
    per_phone = _positive_env_int("ABANDONED_CART_RATE_LIMIT_PER_PHONE", 1)
    per_restaurant = _positive_env_int(
        "ABANDONED_CART_RATE_LIMIT_PER_RESTAURANT", 20
    )
    now = time.monotonic()
    checks = [
        (f"phone:{restaurant_id}:{phone}", per_phone),
        (f"restaurant:{restaurant_id}", per_restaurant),
    ]
    with _abandoned_cart_lock:
        for key, limit in checks:
            attempts = _abandoned_cart_attempts[key]
            while attempts and attempts[0] <= now - window:
                attempts.popleft()
            if len(attempts) >= limit:
                raise HTTPException(status_code=429, detail="Too many requests")
        for key, _limit in checks:
            _abandoned_cart_attempts[key].append(now)


def _sanitize_whatsapp_name(name: str) -> str:
    # WhatsApp formatting markers in a customer-controlled name must not
    # turn the greeting into bold/italic/strikethrough or a fake quote.
    cleaned = re.sub(r"[*_~`<>]", "", name)
    return " ".join(cleaned.split()) or "cliente"


# ==========================================
# ORDER TRACKING TOKEN (security item 5)
# ==========================================
# A tracking token is an opaque, expiring proof that the caller created
# the order. It is HMAC-SHA256 over the order id and expiry, keyed by
# ORDER_TRACKING_SECRET (a dedicated secret: never reuse the Supabase
# service_role key, Stripe keys, webhook secrets or the abandoned-cart
# API key). Format: v1.<expiry-unix>.<base64url-signature>.

_ORDER_TRACKING_DEFAULT_TTL_SECONDS = 7 * 24 * 3600
_ORDER_TRACKING_MIN_TTL_SECONDS = 60
_ORDER_TRACKING_MAX_TTL_SECONDS = 30 * 24 * 3600
_ORDER_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def _order_tracking_secret() -> str:
    return os.environ.get("ORDER_TRACKING_SECRET", "").strip()


def _order_tracking_ttl_seconds() -> int:
    try:
        value = int(
            os.environ.get(
                "ORDER_TRACKING_TOKEN_TTL_SECONDS",
                str(_ORDER_TRACKING_DEFAULT_TTL_SECONDS),
            )
        )
    except ValueError:
        return _ORDER_TRACKING_DEFAULT_TTL_SECONDS
    return max(
        _ORDER_TRACKING_MIN_TTL_SECONDS,
        min(_ORDER_TRACKING_MAX_TTL_SECONDS, value),
    )


def _order_tracking_signature(secret: str, order_id: str, expires_at: int) -> str:
    message = f"order-tracking:v1:{order_id}:{expires_at}".encode()
    digest = hmac.new(secret.encode(), message, hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


def _issue_order_tracking_token(order_id: str) -> str | None:
    """Return a signed tracking token, or None when no secret is set.

    Order creation must not fail just because tracking is not configured
    yet; in that case the token is null and order reads fail closed.
    """
    secret = _order_tracking_secret()
    if not secret:
        return None
    expires_at = int(time.time()) + _order_tracking_ttl_seconds()
    signature = _order_tracking_signature(secret, order_id, expires_at)
    return f"v1.{expires_at}.{signature}"


def _require_order_tracking_token(order_id: str, request: Request) -> None:
    """Fail closed unless the header token is valid for this order.

    The token is accepted only via the X-Order-Tracking-Token header,
    never via the query string (URLs leak into logs and referrers).
    Every failure is the same generic 401 so the response never reveals
    whether the order exists.
    """
    secret = _order_tracking_secret()
    if not secret:
        raise HTTPException(status_code=503, detail="Service unavailable")
    unauthorized = HTTPException(status_code=401, detail="Unauthorized")
    if not _ORDER_ID_PATTERN.match(order_id or ""):
        raise unauthorized
    token = request.headers.get("x-order-tracking-token", "").strip()
    parts = token.split(".")
    if len(parts) != 3 or parts[0] != "v1":
        raise unauthorized
    try:
        expires_at = int(parts[1])
    except ValueError:
        raise unauthorized from None
    if expires_at <= int(time.time()):
        raise unauthorized
    expected = _order_tracking_signature(secret, order_id, expires_at)
    if not hmac.compare_digest(parts[2], expected):
        raise unauthorized

# ==========================================
# SCHEMAS
# ==========================================


class AbandonedCartRequest(BaseModel):
    """Internal abandoned-cart reminder request.

    This is not a public checkout payload: the endpoint also requires the
    X-Internal-Api-Key header. Fields are deliberately narrow because the
    values end up in a WhatsApp message sent from the restaurant instance.
    """

    model_config = ConfigDict(extra="forbid")

    restaurant_id: str = Field(
        ..., min_length=1, max_length=100, pattern=r"^[A-Za-z0-9_-]+$"
    )
    customer_phone: str = Field(..., min_length=10, max_length=20)
    customer_name: str = Field(..., min_length=1, max_length=80)
    slug: str = Field(
        ..., min_length=1, max_length=100, pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$"
    )
    item_count: int = Field(..., ge=1, le=100)
    cart_total_cents: int = Field(..., ge=0, le=10_000_000)
    items_summary: str | None = Field(default=None, max_length=500)

    @field_validator("customer_phone")
    @classmethod
    def _normalize_phone(cls, value: str) -> str:
        normalized = re.sub(r"[\s\-()]", "", value.strip())
        if normalized.startswith("+"):
            normalized = normalized[1:]
        if not normalized.isdigit() or not 10 <= len(normalized) <= 15:
            raise ValueError("invalid phone")
        return normalized

    @field_validator("customer_name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        if any(ord(char) < 32 or ord(char) == 127 for char in value):
            raise ValueError("invalid name")
        cleaned = " ".join(value.split())
        if not cleaned:
            raise ValueError("invalid name")
        return cleaned

    @field_validator("items_summary")
    @classmethod
    def _validate_items_summary(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if any(ord(char) < 32 or ord(char) == 127 for char in value):
            raise ValueError("invalid items summary")
        cleaned = " ".join(value.split())
        if re.search(r"https?://|www\.", cleaned, flags=re.IGNORECASE):
            raise ValueError("links are not allowed in items summary")
        return cleaned or None


class SubscriptionCheckoutRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    plan_code: str = Field(..., min_length=1, max_length=80)
    # card = recorrente automático no provedor da assinatura
    # (Mercado Pago: cartão/saldo no checkout hospedado; boleto só na
    # rota de reversão Stripe); pix = mensal avulso, sem débito
    # automático. Padrão mantém o fluxo antigo do painel.
    payment_method: Literal["card", "boleto", "pix"] = "card"


class SubscriptionPlanChangeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    plan_code: str = Field(..., min_length=1, max_length=80)


class PaymentRequest(BaseModel):
    provider: Literal["stripe", "mercadopago"]
    order_id: str = Field(
        ..., min_length=1, max_length=100, pattern=r"^[A-Za-z0-9_-]+$"
    )
    # Accepted only for backwards compatibility. The amount charged always
    # comes from the stored order total; see create_payment().
    amount_cents: int | None = Field(default=None, ge=0)
    description: str = Field(default="Pedido Appetito", max_length=200)
    customer_email: str | None = Field(
        default=None,
        max_length=254,
        pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$",
    )
    customer_name: str | None = Field(default=None, max_length=200)


class PixChargeRequest(BaseModel):
    """Public Pix charge request.

    ``extra='forbid'`` rejects any client-sent amount, discount, fee or
    total; the charge value is always the stored order total. The optional
    ``restaurant_id`` is only a consistency hint (never trusted to change
    the order owner) so callers with restaurant context fail closed when
    pointing at another restaurant's order.
    """

    model_config = ConfigDict(extra="forbid")

    order_id: str = Field(
        ..., min_length=1, max_length=100, pattern=r"^[A-Za-z0-9_-]+$"
    )
    restaurant_id: str | None = Field(
        default=None, min_length=1, max_length=100, pattern=r"^[A-Za-z0-9_-]+$"
    )


class PixRefundRequest(BaseModel):
    """Refund request; amount always comes from the original charge."""

    model_config = ConfigDict(extra="forbid")

    charge_id: str = Field(
        ..., min_length=1, max_length=100, pattern=r"^[A-Za-z0-9_-]+$"
    )


class WebhookPayload(BaseModel):
    """Generic WhatsApp webhook payload (Z-API compatible)."""
    phone: str | None = None
    message: dict | None = None
    text: str | None = None
    sender: str | None = None


class OrderItemSchema(BaseModel):
    product_id: str = Field(..., min_length=1, max_length=100)
    # Accepted only for backwards compatibility; the server always uses the
    # product name and prices from the restaurant catalog.
    product_name: str | None = Field(default=None, max_length=200)
    quantity: int = Field(..., ge=1, le=99)
    unit_price: float | None = None
    total_price: float | None = None
    notes: str | None = Field(default=None, max_length=500)
    options: dict | None = None
    # Tamanho: o cardápio nem sempre manda; quando manda, pode vir em
    # qualquer um destes formatos. Preço sempre do catálogo.
    size_id: str | None = Field(default=None, max_length=100)
    selected_size_id: str | None = Field(default=None, max_length=100)
    size: dict | None = None


class CreateOrderRequest(BaseModel):
    restaurant_slug: str = Field(..., min_length=1, max_length=100)
    customer_name: str | None = Field(default=None, max_length=200)
    customer_phone: str | None = Field(default=None, max_length=30)
    customer_cpf: str | None = Field(default=None, max_length=20)
    type: Literal["delivery", "pickup", "dine_in"]
    table_id: str | None = Field(default=None, max_length=100)
    payment_method: str | None = Field(default=None, max_length=40)

    @field_validator("payment_method", mode="before")
    @classmethod
    def _normalize_payment_method(cls, value):
        # O cardápio envia "money" para dinheiro (BDD: núcleo rejeitava
        # com 422). Aliases pt/en normalizam para o valor canônico.
        if value is None:
            return None
        normalized = str(value).strip().lower()
        aliases = {
            "money": "cash",
            "dinheiro": "cash",
            "cash_on_delivery": "delivery_cash",
            "credit_card": "credit",
            "debit_card": "debit",
            "cartao": "card",
            "cartão": "card",
        }
        normalized = aliases.get(normalized, normalized)
        allowed = {
            "pix", "credit", "debit", "cash", "card", "delivery_cash",
            "delivery_card", "stripe", "mercadopago", "online",
        }
        if normalized not in allowed:
            raise ValueError("invalid payment_method")
        return normalized

    @field_validator("customer_phone", mode="before")
    @classmethod
    def _normalize_customer_phone(cls, value):
        if value is None or (isinstance(value, str) and not value.strip()):
            return None
        digits = re.sub(r"\D", "", str(value))
        if digits.startswith("55") and len(digits) in {12, 13}:
            digits = digits[2:]
        if len(digits) not in {10, 11} or digits[0] == "0":
            raise ValueError("invalid customer_phone")
        return digits

    @field_validator("customer_name", mode="before")
    @classmethod
    def _normalize_customer_name(cls, value):
        if value is None:
            return None
        cleaned = " ".join(str(value).split())
        return cleaned or None
    notes: str | None = Field(default=None, max_length=1000)
    order_source: Literal[
        "website",
        "whatsapp",
        "telegram",
        "facebook",
        "instagram",
        "uber_eats",
        "app",
        "phone",
        "counter",
    ] = "website"
    items: list[OrderItemSchema] = Field(..., min_length=1, max_length=50)
    # Monetary values sent by the client are accepted only so old clients do
    # not break. They never determine the order total; see create_order().
    subttotal: float | None = None
    delivery_fee: float | None = None
    discount_amount: float | None = None
    coupon_code: str | None = Field(default=None, max_length=50)
    # Endereço de entrega e troco: coletados no checkout do cardápio e
    # antes descartados pelo núcleo (BDD crítico 6).
    delivery_address: str | None = Field(default=None, max_length=300)
    delivery_number: str | None = Field(default=None, max_length=30)
    delivery_complement: str | None = Field(default=None, max_length=120)
    delivery_neighborhood: str | None = Field(default=None, max_length=120)
    delivery_city: str | None = Field(default=None, max_length=120)
    delivery_state: str | None = Field(default=None, max_length=2)
    delivery_zip_code: str | None = Field(default=None, max_length=12)
    delivery_zipcode: str | None = Field(default=None, max_length=12)
    change_for: float | None = Field(default=None, ge=0, le=100_000)

    @model_validator(mode="after")
    def _checkout_requirements(self):
        # BDD: nome/telefone/endereço vazios furavam a validação.
        if self.type in {"delivery", "pickup"}:
            if not self.customer_name:
                raise ValueError("customer_name is required")
            if not self.customer_phone:
                raise ValueError("customer_phone is required")
            if not self.payment_method:
                raise ValueError("payment_method is required")
        if self.type == "delivery" and not (self.delivery_address or "").strip():
            raise ValueError("delivery_address is required")
        if self.change_for is not None and self.payment_method not in {
            "cash", "delivery_cash",
        }:
            raise ValueError("change_for only for cash payments")
        return self


class CouponValidateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str = Field(min_length=1, max_length=64)
    restaurant_id: str = Field(min_length=1, max_length=64)
    order_value: float = Field(ge=0, le=1_000_000)



# ==========================================
# ORDER PRICING HELPERS (server-side)
# ==========================================

_CENT = Decimal("0.01")


def _money_float(value: Decimal) -> float:
    return float(value.quantize(_CENT, rounding=ROUND_HALF_UP))


def _restaurant_config(restaurant: dict) -> dict:
    cfg = restaurant.get("config_json") or {}
    if isinstance(cfg, str):
        try:
            cfg = json.loads(cfg)
        except (TypeError, ValueError):
            return {}
    return cfg if isinstance(cfg, dict) else {}


def _extract_option_selection(options) -> tuple[dict[str, int], str | None]:
    """Extract option IDs from the supported, documented option shapes.

    Supported shapes:
      {"option_ids": ["..."]}
      {"selected_options": [{"id": "...", "quantity": 1}, "..."]}
      {"options": [...same as selected_options...]}
      {"groups": [{"option_ids": [...]}, {"options": [...]}]}
      any of the above plus {"size_id": "..."}

    Prices embedded in the payload are ignored. Any other non-empty shape is
    rejected instead of guessing, so an unknown option is never charged at a
    client-supplied price.
    """
    if options is None or options == {}:
        return {}, None
    if not isinstance(options, dict):
        raise ValueError("invalid options")

    allowed_keys = {
        "option_ids",
        "selected_option_ids",
        "selected_options",
        "options",
        "selections",
        "groups",
        "size_id",
        "menu_item_size_id",
    }
    extra_keys = set(options) - allowed_keys
    if extra_keys:
        # Formato real do cardápio: {group_id: [opção, ...]} — as
        # chaves são ids de grupo e os valores listas de opções (BDD
        # crítico 5: acompanhamentos quebravam o pedido). Só aceita
        # se todo valor extra for lista; preço continua do catálogo e
        # grupo/opção são conferidos contra o produto mais abaixo.
        if not all(isinstance(options[key], list) for key in extra_keys):
            raise ValueError("invalid options")

    size_id = options.get("size_id") or options.get("menu_item_size_id")
    if size_id is not None and (
        not isinstance(size_id, str) or not size_id.strip() or len(size_id) > 100
    ):
        raise ValueError("invalid size")

    quantities: dict[str, int] = {}

    def add_option(option_id, quantity=1):
        if (
            not isinstance(option_id, str)
            or not option_id.strip()
            or len(option_id) > 100
            or isinstance(quantity, bool)
            or not isinstance(quantity, int)
            or quantity < 1
            or quantity > 99
        ):
            raise ValueError("invalid option")
        quantities[option_id] = quantities.get(option_id, 0) + quantity
        if quantities[option_id] > 99:
            raise ValueError("invalid option quantity")

    def walk(value):
        if isinstance(value, str):
            add_option(value)
            return
        if isinstance(value, list):
            if len(value) > 100:
                raise ValueError("too many options")
            for entry in value:
                walk(entry)
            return
        if isinstance(value, dict):
            option_id = value.get("option_id") or value.get("id")
            # A group object has its own id; only treat id as an option id
            # when the object is not carrying nested selections.
            nested_keys = {
                "option_ids",
                "selected_option_ids",
                "selected_options",
                "options",
                "selections",
            }
            if option_id and not (set(value) & nested_keys):
                add_option(option_id, value.get("quantity", 1))
                return
            for key in nested_keys:
                if key in value:
                    walk(value[key])
            return
        raise ValueError("invalid option")

    for key in (
        "option_ids",
        "selected_option_ids",
        "selected_options",
        "options",
        "selections",
        "groups",
    ):
        if key in options:
            walk(options[key])
    for key in extra_keys:
        walk(options[key])

    return quantities, size_id


# ==========================================
# HEALTH
# ==========================================


@router.get("/health")
async def health():
    # Readiness booleans only (never values): lets the operator confirm,
    # before pointing the Mercado Pago webhook at a public URL (e.g. a
    # Cloudflare Tunnel), that the secret/catalog/token reached this
    # process. Same *_configured convention as the free-subset Worker.
    try:
        provider_name = mp_subscriptions.subscription_provider_name()
    except Exception:
        provider_name = "unavailable"
    return {
        "status": "ok",
        "service": "cardapiodigital",
        "subscription_provider": provider_name,
        "mercado_pago_webhook_configured": bool(
            os.environ.get("MERCADO_PAGO_WEBHOOK_SECRET", "").strip()
        ),
        "mercado_pago_subscription_configured": mp_subscriptions.configured(),
        "mercado_pago_plan_catalog_configured": bool(
            mp_subscriptions.plan_catalog()
        ),
    }


@router.get("/internal/integrations/health")
async def integrations_health(
    request: Request, authorization: str | None = Header(default=None)
):
    """Saude das integracoes externas (admin do restaurante ou chave interna).

    Retorna, por provedor: ultimo evento recebido, ultimo erro e contagem por
    status nas ultimas 24h. Nunca inclui o payload bruto do evento.
    """
    restaurant_id = None
    if not _internal_health_authorized(request):
        if not authorization:
            raise HTTPException(status_code=401, detail="Unauthorized")
        try:
            identity = await require_user(authorization)
        except HTTPException as exc:
            if exc.status_code in (401, 403, 503):
                raise HTTPException(status_code=401, detail="Unauthorized") from None
            raise
        except Exception:
            raise HTTPException(status_code=401, detail="Unauthorized") from None
        if identity.get("role") != "admin" or not identity.get("restaurant_id"):
            raise HTTPException(status_code=403, detail="Forbidden")
        restaurant_id = identity.get("restaurant_id")

    try:
        db = get_admin_db()
    except Exception as exc:
        logger.error("Integration health db unavailable: %s", type(exc).__name__)
        raise HTTPException(
            status_code=503, detail="Integration events unavailable"
        ) from None

    summary = summarize_providers(db, restaurant_id=restaurant_id)
    if summary is None:
        raise HTTPException(status_code=503, detail="Integration events unavailable")
    return {"window_hours": 24, "provedores": summary}


# ==========================================
# WHATSAPP WEBHOOK
# ==========================================


@router.post("/webhook/whatsapp")
async def whatsapp_webhook(request: Request):
    """
    Recebe webhooks do WhatsApp (Z-API / Evolution API).
    Identifica o restaurante pelo número de telefone do destinatário
    e envia o link do cardápio digital.
    """
    payload = await request.body()
    if not payload:
        raise HTTPException(status_code=400, detail="Empty body")

    header_secret = request.headers.get("x-webhook-secret")
    query_secret = request.query_params.get("secret") or request.query_params.get("token")
    if not verify_whatsapp_signature(header_secret, query_secret):
        logger.warning("WhatsApp webhook rejected: invalid signature")
        raise HTTPException(status_code=401, detail="Invalid webhook signature")

    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body") from None

    db = get_admin_db()
    event_id = extract_event_id("whatsapp", body)
    registration = register_event(
        db,
        provider="whatsapp",
        event_type=extract_event_type("whatsapp", body),
        external_id=event_id,
        payload=body,
    )
    if registration.duplicate:
        return {"status": "duplicate"}

    # Z-API format: { "phone": "5511999999999", "text": "...", "sender": "..." }
    # Evolution API format: { "data": { "key": {...}, "message": {...} } }
    # Normalize to get sender phone and message text

    sender_phone = None
    message_text = ""
    restaurant_id = None

    try:
        if "phone" in body:
            sender_phone = body.get("phone")
            message_text = body.get("text", "") or (body.get("message", {}) or {}).get("text", "")
        elif "data" in body:
            data = body["data"]
            msg = data.get("message", {})
            sender_phone = msg.get("from", "").replace("@s.whatsapp.net", "").replace("@c.us", "")
            message_text = msg.get("conversation", "") or ""
            for ext in (msg.get("extendedTextMessage", {}) or {}).values():
                if isinstance(ext, str):
                    message_text = ext
                    break

        if not sender_phone:
            logger.warning("WhatsApp webhook ignored: no sender phone")
            mark_event_ignored(db, registration)
            return {"status": "ignored", "reason": "no sender phone"}

        # Find restaurant by the recipient phone (config_json->whatsapp)
        restaurants_resp = (
            db.from_("restaurants")
            .select("id, name, slug, config_json")
            .is_("deleted_at", "null")
            .execute()
        )

        restaurant = None
        recipient_phone = _get_recipient_phone(body)

        for r in (restaurants_resp.data or []):
            cfg = r.get("config_json") or {}
            whatsapp = cfg.get("whatsapp", "")
            integrations = cfg.get("integrations", {}) or {}
            zapi_phone = integrations.get("zapi_phone", "")

            if recipient_phone and (whatsapp == recipient_phone or zapi_phone == recipient_phone):
                restaurant = r
                break

        if not restaurant:
            logger.warning("No restaurant found for recipient phone: %s", recipient_phone)
            mark_event_ignored(db, registration)
            return {"status": "ignored", "reason": "restaurant not found"}

        restaurant_id = restaurant["id"]
        restaurant_name = restaurant["name"]
        slug = restaurant["slug"]
        cfg = restaurant.get("config_json") or {}
        bot_settings = cfg.get("bot_settings") or {}
        greeting = bot_settings.get("greeting_message") or None
        bot_mode = bot_settings.get("bot_mode", "simple")

        robo_headers = _robo_headers()
        if bot_mode == "interactive" and robo_headers:
            robo_url = os.environ.get("ROBO_API_URL", "http://localhost:8002")
            try:
                async with httpx.AsyncClient(timeout=15) as client:
                    resp = await client.post(
                        f"{robo_url}/robo/chat",
                        headers=robo_headers,
                        json={
                            "session_id": f"wa_{sender_phone}",
                            "message": message_text,
                            "restaurant_id": restaurant["id"],
                            "restaurant_name": restaurant_name,
                            "slug": slug,
                            "source": "whatsapp",
                        },
                    )
                if resp.status_code == 200:
                    reply = resp.json().get("response", "")
                    if reply:
                        await send_text(phone=sender_phone, message=reply)
                    mark_event_processed(db, registration, restaurant_id=restaurant_id)
                    return {"status": "replied", "to": sender_phone}
            except Exception as e:
                logger.warning("Failed to forward to robo-ia: %s", type(e).__name__)

        await send_wa_menu_link(
            phone=sender_phone,
            restaurant_name=restaurant_name,
            slug=slug,
            domain=APP_DOMAIN,
            source="whatsapp",
            greeting=greeting,
        )

        mark_event_processed(db, registration, restaurant_id=restaurant_id)
        return {"status": "sent", "to": sender_phone, "restaurant": restaurant_name}

    except Exception as e:
        mark_event_error(
            db, registration, type(e).__name__, restaurant_id=restaurant_id
        )
        logger.error("Error processing webhook: %s", type(e).__name__)
        raise HTTPException(status_code=500, detail="Internal server error") from None


def _get_recipient_phone(body: dict) -> str | None:
    """Extract the recipient (restaurant's) phone from the webhook payload."""
    # Z-API sends webhooks to a specific instance which is tied to a phone
    # The phone can be in various places depending on provider
    if "instanceId" in body:
        return body.get("instancePhone")
    if "data" in body and "instance" in body["data"]:
        return body["data"]["instance"].get("phone")
    return None


# ==========================================
# TELEGRAM WEBHOOK
# ==========================================


@router.post("/webhook/telegram")
async def telegram_webhook(request: Request):
    """
    Recebe webhooks do Telegram Bot API.
    Responde com link do cardápio digital + source=telegram.
    """
    payload = await request.body()
    if not payload:
        raise HTTPException(status_code=400, detail="Empty body")

    token_header = request.headers.get("x-telegram-bot-api-secret-token", "")
    if not verify_telegram_signature(token_header):
        logger.warning("Telegram webhook rejected: invalid secret token")
        raise HTTPException(status_code=401, detail="Invalid webhook secret token")

    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body") from None

    db = get_admin_db()
    event_id = extract_event_id("telegram", body)
    registration = register_event(
        db,
        provider="telegram",
        event_type=extract_event_type("telegram", body),
        external_id=event_id,
        payload=body,
    )
    if registration.duplicate:
        return {"status": "duplicate"}

    # Telegram Update format: { "update_id": ..., "message": { "chat": { "id": ... }, "text": "..." } }
    chat_id = None
    message_text = ""
    try:
        msg = body.get("message", {})
        chat_id = str(msg.get("chat", {}).get("id", ""))
        message_text = msg.get("text", "")
    except Exception:
        pass

    if not chat_id:
        logger.warning("Telegram webhook ignored: no chat_id")
        mark_event_ignored(db, registration)
        return {"status": "ignored", "reason": "no chat_id"}

    restaurant_id = None
    try:
        restaurants_resp = (
            db.from_("restaurants")
            .select("id, name, slug, config_json")
            .is_("deleted_at", "null")
            .execute()
        )

        # Require an explicit chat_id -> restaurant mapping.  There is no
        # multi-tenant fallback: the webhook secret already scopes the bot.
        restaurant = None
        for r in (restaurants_resp.data or []):
            cfg = r.get("config_json") or {}
            integrations = cfg.get("integrations", {}) or {}
            tg_chat = integrations.get("telegram_chat_id", "")
            if tg_chat and str(tg_chat) == chat_id:
                restaurant = r
                break

        if not restaurant:
            logger.warning("Telegram webhook ignored: no restaurant mapped to chat %s", chat_id)
            mark_event_ignored(db, registration)
            return {"status": "ignored", "reason": "restaurant not found"}

        restaurant_id = restaurant["id"]
        restaurant_name = restaurant["name"]
        slug = restaurant["slug"]
        cfg = restaurant.get("config_json") or {}
        integrations = cfg.get("integrations", {}) or {}
        bot_settings = cfg.get("bot_settings") or {}
        greeting = bot_settings.get("greeting_message") or None
        bot_mode = bot_settings.get("bot_mode", "simple")
        bot_token = ""
        if isinstance(integrations, list):
            for i in integrations:
                if i.get("id") == "telegram":
                    bot_token = (i.get("fields") or {}).get("bot_token", "")
        else:
            bot_token = integrations.get("telegram_bot_token") or (integrations.get("fields") or {}).get("bot_token", "")

        robo_headers = _robo_headers()
        if bot_mode == "interactive" and bot_token and robo_headers:
            robo_url = os.environ.get("ROBO_API_URL", "http://localhost:8002")
            try:
                async with httpx.AsyncClient(timeout=15) as client:
                    resp = await client.post(
                        f"{robo_url}/robo/chat",
                        headers=robo_headers,
                        json={
                            "session_id": f"tg_{chat_id}",
                            "message": message_text,
                            "restaurant_id": restaurant["id"],
                            "restaurant_name": restaurant_name,
                            "slug": slug,
                            "source": "telegram",
                        },
                    )
                if resp.status_code == 200:
                    reply = resp.json().get("response", "")
                    if reply:
                        from telegram_bot import send_message as tg_send
                        await tg_send(bot_token=bot_token, chat_id=chat_id, text=reply)
                    mark_event_processed(db, registration, restaurant_id=restaurant_id)
                    return {"status": "replied", "to": chat_id}
            except Exception as e:
                logger.warning("Failed to forward to robo-ia: %s", type(e).__name__)

        await send_tg_menu_link(
            bot_token=bot_token or os.environ.get("TELEGRAM_BOT_TOKEN", ""),
            chat_id=chat_id,
            restaurant_name=restaurant_name,
            slug=slug,
            domain=APP_DOMAIN,
            greeting=greeting,
        )

        mark_event_processed(db, registration, restaurant_id=restaurant_id)
        return {"status": "sent", "to": chat_id, "restaurant": restaurant_name}

    except Exception as e:
        mark_event_error(
            db, registration, type(e).__name__, restaurant_id=restaurant_id
        )
        logger.error("Error processing Telegram webhook: %s", type(e).__name__)
        raise HTTPException(status_code=500, detail="Internal server error") from None


# ==========================================
# FACEBOOK WEBHOOK (Meta Graph API)
# ==========================================


@router.post("/webhook/facebook")
async def facebook_webhook(request: Request):
    """Recebe webhooks do Facebook Messenger via Meta Graph API."""
    payload = await request.body()
    if not payload:
        raise HTTPException(status_code=400, detail="Empty body")

    signature_header = request.headers.get("x-hub-signature-256", "")
    if not verify_meta_signature(payload, signature_header):
        logger.warning("Facebook webhook rejected: invalid signature")
        raise HTTPException(status_code=401, detail="Invalid webhook signature")

    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body") from None

    db = get_admin_db()
    event_id = extract_event_id("meta", body)
    registration = register_event(
        db,
        provider="meta",
        event_type=extract_event_type("meta", body),
        external_id=event_id,
        payload=body,
    )
    if registration.duplicate:
        return {"status": "duplicate"}

    restaurant_id = None
    handled = False
    try:
        if body.get("object") != "page":
            mark_event_ignored(db, registration)
            return {"status": "ignored", "reason": "not a page subscription"}

        for entry in body.get("entry", []):
            page_id = entry.get("id", "")
            for event in entry.get("messaging", []):
                sender_id = event.get("sender", {}).get("id", "")
                message_text = event.get("message", {}).get("text", "")
                if not sender_id or not message_text:
                    continue

                restaurants_resp = (
                    db.from_("restaurants")
                    .select("id, name, slug, config_json")
                    .is_("deleted_at", "null")
                    .execute()
                )

                restaurant = None
                page_token = ""
                for r in (restaurants_resp.data or []):
                    cfg = r.get("config_json") or {}
                    integrations = cfg.get("integrations", {}) or {}
                    if isinstance(integrations, list):
                        for i in integrations:
                            if i.get("id") == "facebook" and i.get("fields", {}).get("page_id") == page_id:
                                restaurant = r
                                page_token = (i.get("fields") or {}).get("page_token", "")
                                break
                    else:
                        fb = integrations.get("facebook", {})
                        if fb.get("page_id") == page_id:
                            restaurant = r
                            page_token = fb.get("page_token", "")

                if not restaurant:
                    logger.warning("No restaurant found for Facebook page: %s", page_id)
                    continue

                restaurant_id = restaurant["id"]
                restaurant_name = restaurant["name"]
                slug = restaurant["slug"]
                cfg = restaurant.get("config_json") or {}
                bot_settings = cfg.get("bot_settings") or {}
                greeting = bot_settings.get("greeting_message") or None
                bot_mode = bot_settings.get("bot_mode", "simple")

                robo_headers = _robo_headers()
                if bot_mode == "interactive" and page_token and robo_headers:
                    robo_url = os.environ.get("ROBO_API_URL", "http://localhost:8002")
                    try:
                        async with httpx.AsyncClient(timeout=15) as client:
                            resp = await client.post(
                                f"{robo_url}/robo/chat",
                                headers=robo_headers,
                                json={
                                    "session_id": f"fb_{sender_id}",
                                    "message": message_text,
                                    "restaurant_id": restaurant["id"],
                                    "restaurant_name": restaurant_name,
                                    "slug": slug,
                                    "source": "facebook",
                                },
                            )
                        if resp.status_code == 200:
                            reply = resp.json().get("response", "")
                            if reply:
                                from meta import send_facebook_message as fb_send
                                await fb_send(page_id=page_id, token=page_token, psid=sender_id, message=reply)
                        handled = True
                        continue
                    except Exception as e:
                        logger.warning("Failed to forward to robo-ia: %s", type(e).__name__)

                await send_facebook_menu_link(
                    page_id=page_id,
                    token=page_token,
                    psid=sender_id,
                    restaurant_name=restaurant_name,
                    slug=slug,
                    domain=APP_DOMAIN,
                    greeting=greeting,
                )
                handled = True

        if handled:
            mark_event_processed(db, registration, restaurant_id=restaurant_id)
        else:
            mark_event_ignored(db, registration, restaurant_id=restaurant_id)
        return {"status": "ok"}

    except Exception as e:
        mark_event_error(
            db, registration, type(e).__name__, restaurant_id=restaurant_id
        )
        logger.error("Error processing Facebook webhook: %s", type(e).__name__)
        raise HTTPException(status_code=500, detail="Internal server error") from None


@router.get("/webhook/facebook")
async def facebook_webhook_verify(request: Request):
    """Verificação do webhook do Facebook (handshake)."""
    mode = request.query_params.get("hub.mode")
    token = request.query_params.get("hub.verify_token")
    challenge = request.query_params.get("hub.challenge")
    expected = os.environ.get("META_VERIFY_TOKEN", "")
    if mode == "subscribe" and expected and token == expected:
        return int(challenge)
    raise HTTPException(status_code=403, detail="Verification failed")


# ==========================================
# INSTAGRAM WEBHOOK (Meta Graph API)
# ==========================================


@router.post("/webhook/instagram")
async def instagram_webhook(request: Request):
    """Recebe webhooks do Instagram Direct via Meta Graph API."""
    payload = await request.body()
    if not payload:
        raise HTTPException(status_code=400, detail="Empty body")

    signature_header = request.headers.get("x-hub-signature-256", "")
    if not verify_meta_signature(payload, signature_header):
        logger.warning("Instagram webhook rejected: invalid signature")
        raise HTTPException(status_code=401, detail="Invalid webhook signature")

    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body") from None

    db = get_admin_db()
    event_id = extract_event_id("meta", body)
    registration = register_event(
        db,
        provider="meta",
        event_type=extract_event_type("meta", body),
        external_id=event_id,
        payload=body,
    )
    if registration.duplicate:
        return {"status": "duplicate"}

    restaurant_id = None
    handled = False
    try:
        if body.get("object") != "instagram":
            mark_event_ignored(db, registration)
            return {"status": "ignored", "reason": "not an instagram subscription"}

        for entry in body.get("entry", []):
            for event in entry.get("messaging", []):
                sender_id = event.get("sender", {}).get("id", "")
                message_text = event.get("message", {}).get("text", "")
                if not sender_id or not message_text:
                    continue

                restaurants_resp = (
                    db.from_("restaurants")
                    .select("id, name, slug, config_json")
                    .is_("deleted_at", "null")
                    .execute()
                )

                restaurant = None
                business_id = ""
                page_token = ""
                for r in (restaurants_resp.data or []):
                    cfg = r.get("config_json") or {}
                    integrations = cfg.get("integrations", {}) or {}
                    if isinstance(integrations, list):
                        for i in integrations:
                            if i.get("id") == "instagram":
                                restaurant = r
                                business_id = (i.get("fields") or {}).get("business_id", "")
                                page_token = (i.get("fields") or {}).get("page_token", "")
                                break
                    else:
                        ig = integrations.get("instagram", {})
                        if ig.get("business_id"):
                            restaurant = r
                            business_id = ig.get("business_id")
                            page_token = ig.get("page_token", "")

                if not restaurant:
                    logger.warning("No restaurant found for Instagram business")
                    continue

                restaurant_id = restaurant["id"]
                restaurant_name = restaurant["name"]
                slug = restaurant["slug"]
                cfg = restaurant.get("config_json") or {}
                bot_settings = cfg.get("bot_settings") or {}
                greeting = bot_settings.get("greeting_message") or None
                bot_mode = bot_settings.get("bot_mode", "simple")

                robo_headers = _robo_headers()
                if bot_mode == "interactive" and page_token and robo_headers:
                    robo_url = os.environ.get("ROBO_API_URL", "http://localhost:8002")
                    try:
                        async with httpx.AsyncClient(timeout=15) as client:
                            resp = await client.post(
                                f"{robo_url}/robo/chat",
                                headers=robo_headers,
                                json={
                                    "session_id": f"ig_{sender_id}",
                                    "message": message_text,
                                    "restaurant_id": restaurant["id"],
                                    "restaurant_name": restaurant_name,
                                    "slug": slug,
                                    "source": "instagram",
                                },
                            )
                        if resp.status_code == 200:
                            reply = resp.json().get("response", "")
                            if reply:
                                from meta import send_instagram_message as ig_send
                                await ig_send(ig_business_id=business_id, token=page_token, igsid=sender_id, message=reply)
                        handled = True
                        continue
                    except Exception as e:
                        logger.warning("Failed to forward to robo-ia: %s", type(e).__name__)

                await send_instagram_menu_link(
                    ig_business_id=business_id,
                    token=page_token,
                    igsid=sender_id,
                    restaurant_name=restaurant_name,
                    slug=slug,
                    domain=APP_DOMAIN,
                    greeting=greeting,
                )
                handled = True

        if handled:
            mark_event_processed(db, registration, restaurant_id=restaurant_id)
        else:
            mark_event_ignored(db, registration, restaurant_id=restaurant_id)
        return {"status": "ok"}

    except Exception as e:
        mark_event_error(
            db, registration, type(e).__name__, restaurant_id=restaurant_id
        )
        logger.error("Error processing Instagram webhook: %s", type(e).__name__)
        raise HTTPException(status_code=500, detail="Internal server error") from None


@router.get("/webhook/instagram")
async def instagram_webhook_verify(request: Request):
    """Verificação do webhook do Instagram (handshake)."""
    mode = request.query_params.get("hub.mode")
    token = request.query_params.get("hub.verify_token")
    challenge = request.query_params.get("hub.challenge")
    expected = os.environ.get("META_VERIFY_TOKEN", "")
    if mode == "subscribe" and expected and token == expected:
        return int(challenge)
    raise HTTPException(status_code=403, detail="Verification failed")


# ==========================================
# UBER EATS WEBHOOK
# ==========================================


@router.post("/webhook/ubereats")
async def ubereats_webhook(request: Request):
    """Recebe notificações do UberEats (pedidos, atualizações)."""
    payload = await request.body()
    if not payload:
        raise HTTPException(status_code=400, detail="Empty body")

    query_secret = request.query_params.get("secret") or request.query_params.get("token")
    if not verify_ubereats_signature(query_secret):
        logger.warning("UberEats webhook rejected: invalid signature")
        raise HTTPException(status_code=401, detail="Invalid webhook signature")

    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body") from None

    db = get_admin_db()
    event_id = extract_event_id("ubereats", body)
    registration = register_event(
        db,
        provider="ubereats",
        event_type=extract_event_type("ubereats", body),
        external_id=event_id,
        payload=body,
    )
    if registration.duplicate:
        return {"status": "duplicate"}

    restaurant_id = None
    try:
        event = body.get("event") or body.get("event_type") or ""
        logger.info("UberEats webhook received: event=%s store_id=%s", event, body.get("store_id"))

        if not event:
            mark_event_ignored(db, registration)
            return {"status": "ignored", "reason": "no event type"}

        order_data = body.get("data") or {}

        # Find restaurant by UberEats store_id
        restaurants_resp = (
            db.from_("restaurants")
            .select("id, name, slug, config_json")
            .is_("deleted_at", "null")
            .execute()
        )

        restaurant = None
        for r in (restaurants_resp.data or []):
            cfg = r.get("config_json") or {}
            integrations = cfg.get("integrations", {}) or {}
            if isinstance(integrations, list):
                for i in integrations:
                    if i.get("id") == "uber_eats":
                        fields = i.get("fields", {}) or {}
                        if fields.get("store_id") == body.get("store_id"):
                            restaurant = r
                            break
            else:
                if integrations.get("uber_eats", {}).get("store_id") == body.get("store_id"):
                    restaurant = r

        if not restaurant:
            logger.warning("No restaurant found for UberEats store: %s", body.get("store_id"))
            mark_event_ignored(db, registration)
            return {"status": "ignored", "reason": "restaurant not found"}

        restaurant_id = restaurant["id"]

        if "created" in event.lower() or "new" in event.lower():
            external_id = order_data.get("order_id", "") or order_data.get("id", "")
            total = order_data.get("total", 0) or order_data.get("total_cents", 0)
            customer_name = order_data.get("customer", {}).get("name", "") or order_data.get("customer_name", "")

            db.from_("orders").insert({
                "restaurant_id": restaurant["id"],
                "order_source": "uber_eats",
                "status": "pending",
                "customer_name": customer_name,
                "total_cents": total if isinstance(total, int) else int(total * 100),
                "external_id": external_id,
                "notes": f"UberEats order {external_id}",
            }).execute()

            logger.info("UberEats order created for restaurant %s: %s", restaurant["id"], external_id)

        mark_event_processed(db, registration, restaurant_id=restaurant_id)
        return {"status": "ok"}

    except Exception as e:
        mark_event_error(
            db, registration, type(e).__name__, restaurant_id=restaurant_id
        )
        logger.error("Error processing UberEats webhook: %s", type(e).__name__)
        raise HTTPException(status_code=500, detail="Internal server error") from None


# ==========================================
# IFOOD CENTRALIZED ORDERS
# ==========================================


@router.post("/webhook/ifood")
async def ifood_webhook(request: Request, background_tasks: BackgroundTasks):
    """Prepared signed webhook; remains unconfigured in the iFood portal."""
    raw = await request.body()
    if not verify_ifood_signature(raw, request.headers.get("x-ifood-signature")):
        raise HTTPException(status_code=401, detail="Invalid webhook signature")
    try:
        event = json.loads(raw)
    except (ValueError, TypeError):
        raise HTTPException(status_code=400, detail="Invalid JSON body") from None
    if not isinstance(event, dict) or not ifood_event_id(event):
        raise HTTPException(status_code=400, detail="Invalid event")
    db = get_admin_db()
    registration = register_event(
        db, provider="ifood", event_type=ifood_event_type(event),
        external_id=ifood_event_id(event), payload=event,
    )
    if not registration.available:
        raise HTTPException(status_code=503, detail="Event storage unavailable")
    if registration.duplicate:
        return {"status": "duplicate"}
    background_tasks.add_task(process_ifood_event, db, IfoodClient(), event, registration)
    return {"status": "accepted"}


@router.put("/internal/ifood/settings")
async def configure_ifood_restaurant(payload: dict, authorization: str | None = Header(default=None)):
    """Bind the authenticated admin's restaurant to its merchant and command mode."""
    if not authorization:
        raise HTTPException(status_code=401, detail="Unauthorized")
    identity = await require_user(authorization)
    restaurant_id = identity.get("restaurant_id")
    if identity.get("role") != "admin" or not restaurant_id:
        raise HTTPException(status_code=403, detail="Forbidden")
    require_legal_consent(get_admin_db(), str(identity.get("id") or ""))
    require_restaurant_operating(get_admin_db(), str(restaurant_id))
    merchant_id = str(payload.get("merchant_id") or "").strip()
    order_mode = str(payload.get("order_mode") or "centralized").strip().lower()
    if not merchant_id or len(merchant_id) > 120 or order_mode not in {"centralized", "local"}:
        raise HTTPException(status_code=422, detail="Invalid iFood settings")
    try:
        result = get_admin_db().from_("ifood_restaurant_settings").upsert(
            {"restaurant_id": restaurant_id, "merchant_id": merchant_id,
             "order_mode": order_mode, "updated_at": datetime.now(UTC).isoformat()},
            on_conflict="restaurant_id",
        ).execute()
    except Exception as exc:
        logger.warning("iFood settings save failed error=%s", type(exc).__name__)
        raise HTTPException(status_code=409, detail="Merchant binding unavailable") from None
    return {"status": "saved", "order_mode": order_mode}


@router.get("/internal/ifood/status")
async def ifood_status(authorization: str | None = Header(default=None)):
    """Simple restaurant-scoped connection and event health for the panel."""
    identity = await require_user(authorization)
    restaurant_id = identity.get("restaurant_id")
    if identity.get("role") != "admin" or not restaurant_id:
        raise HTTPException(status_code=403, detail="Forbidden")
    db = get_admin_db()
    settings = db.from_("ifood_restaurant_settings").select(
        "merchant_id, order_mode"
    ).eq("restaurant_id", restaurant_id).limit(1).execute()
    configured = bool(getattr(settings, "data", None))
    summary = summarize_providers(db, restaurant_id=restaurant_id, providers=("ifood",))
    if summary is None:
        raise HTTPException(status_code=503, detail="Integration events unavailable")
    info = summary[0]
    unlinked_errors = db.from_("external_events").select("id").eq(
        "provedor", "ifood"
    ).eq("status", "erro").is_("restaurant_id", "null").limit(100).execute()
    has_error = bool(info.get("ultimo_erro"))
    last_event = info.get("ultimo_evento")
    connection = (
        "não configurada" if not configured else
        "com erro recente" if has_error else
        "aguardando primeiro evento" if not last_event else "sem erros recentes"
    )
    return {
        "connection": connection,
        "polling_enabled": os.environ.get("IFOOD_POLLING_ENABLED", "false").lower() in {"1", "true", "yes", "on"},
        "merchant_id": settings.data[0].get("merchant_id") if configured else None,
        "order_mode": settings.data[0].get("order_mode") if configured else None,
        "last_event": last_event,
        "last_error": info.get("ultimo_erro"),
        "unlinked_configuration_errors": len(getattr(unlinked_errors, "data", None) or []),
    }


@router.get("/internal/ifood/cancellation-reasons/{external_order_id}")
async def ifood_cancellation_reasons(external_order_id: str, authorization: str | None = Header(default=None)):
    identity = await require_user(authorization)
    restaurant_id = identity.get("restaurant_id")
    if identity.get("role") != "admin" or not restaurant_id:
        raise HTTPException(status_code=403, detail="Forbidden")
    db = get_admin_db()
    order = db.from_("orders").select("id").eq("restaurant_id", restaurant_id).eq(
        "external_order_id", external_order_id
    ).eq("order_source", "ifood").limit(1).execute()
    if not getattr(order, "data", None):
        raise HTTPException(status_code=404, detail="Order not found")
    try:
        return {"reasons": IfoodClient().cancellation_reasons(external_order_id)}
    except IfoodError:
        raise HTTPException(status_code=503, detail="iFood unavailable") from None


@router.post("/internal/ifood/orders/{external_order_id}/{action}")
async def ifood_order_action(external_order_id: str, action: str, payload: dict | None = None,
                             authorization: str | None = Header(default=None)):
    identity = await require_user(authorization)
    restaurant_id = identity.get("restaurant_id")
    if identity.get("role") != "admin" or not restaurant_id:
        raise HTTPException(status_code=403, detail="Forbidden")
    if action not in {"confirm", "cancel", "ready", "dispatch"}:
        raise HTTPException(status_code=404, detail="Action not found")
    db = get_admin_db()
    require_legal_consent(db, str(identity.get("id") or ""))
    require_restaurant_operating(db, str(restaurant_id))
    settings = db.from_("ifood_restaurant_settings").select("order_mode").eq(
        "restaurant_id", restaurant_id
    ).limit(1).execute()
    if not getattr(settings, "data", None):
        raise HTTPException(status_code=409, detail="iFood not configured")
    if settings.data[0].get("order_mode") != "centralized":
        raise HTTPException(status_code=409, detail="Order actions are managed by the local app")
    order = db.from_("orders").select("id, status, ifood_delivery_by").eq("restaurant_id", restaurant_id).eq(
        "external_order_id", external_order_id
    ).eq("order_source", "ifood").limit(1).execute()
    if not getattr(order, "data", None):
        raise HTTPException(status_code=404, detail="Order not found")
    client = IfoodClient()
    cancellation_reason = None
    if action == "cancel":
        cancellation_reason = str((payload or {}).get("reason_code") or "")
        try:
            reasons = client.cancellation_reasons(external_order_id)
        except IfoodError:
            raise HTTPException(status_code=503, detail="iFood unavailable") from None
        allowed_reasons = {str(r.get("code") or r.get("id") or "") for r in reasons}
        if not cancellation_reason or cancellation_reason not in allowed_reasons:
            raise HTTPException(status_code=422, detail="Invalid cancellation reason")
    current_status = str(order.data[0].get("status") or "").lower()
    completed_for_action = {
        "confirm": {"preparing", "confirmed"},
        "cancel": {"cancelled", "canceled"},
        "ready": {"ready", "ready_to_pickup"},
        "dispatch": {"dispatched", "delivered"},
    }
    if current_status in completed_for_action[action]:
        return {"status": "already_done"}
    allowed_from = {
        "confirm": {"", "new", "pending", "placed"},
        "cancel": {"", "new", "pending", "placed", "preparing", "confirmed"},
        "ready": {"", "preparing", "confirmed"},
        "dispatch": {"ready", "ready_to_pickup"},
    }
    if current_status not in allowed_from[action]:
        raise HTTPException(status_code=409, detail="Order state does not allow this action")

    action_query = db.from_("ifood_order_actions").select("id, status").eq(
        "restaurant_id", restaurant_id
    ).eq("external_order_id", external_order_id).eq("action", action).limit(1).execute()
    previous = (getattr(action_query, "data", None) or [None])[0]
    if previous and previous.get("status") in {"requesting", "sent"}:
        return {"status": "already_requested"}
    try:
        action_row = {
            "restaurant_id": restaurant_id,
            "external_order_id": external_order_id,
            "action": action,
            "reason_code": (payload or {}).get("reason_code") if action == "cancel" else None,
            "status": "requesting",
            "updated_at": datetime.now(UTC).isoformat(),
        }
        if previous:
            db.from_("ifood_order_actions").update(action_row).eq("id", previous["id"]).execute()
        else:
            db.from_("ifood_order_actions").insert(action_row).execute()
    except Exception:
        # Unique constraint makes concurrent identical command attempts single-writer.
        raise HTTPException(status_code=409, detail="Action already requested") from None
    try:
        if action == "confirm":
            client.get_order(external_order_id)  # iFood requires a detail query first
            client.confirm(external_order_id)
            status = "confirmation_requested"
        elif action == "cancel":
            client.cancel(external_order_id, cancellation_reason)
            status = "cancellation_requested"
        elif action == "ready":
            client.ready_to_pickup(external_order_id)
            status = "ready_requested"
        else:
            if str(order.data[0].get("ifood_delivery_by") or "").upper() != "MERCHANT":
                raise HTTPException(status_code=409, detail="Dispatch is only for own delivery")
            client.dispatch(external_order_id)
            status = "dispatch_requested"
        db.from_("ifood_order_actions").update({"status": "sent", "updated_at": datetime.now(UTC).isoformat()}).eq(
            "restaurant_id", restaurant_id
        ).eq("external_order_id", external_order_id).eq("action", action).execute()
        return {"status": status}
    except HTTPException:
        db.from_("ifood_order_actions").update({"status": "failed", "updated_at": datetime.now(UTC).isoformat()}).eq(
            "restaurant_id", restaurant_id
        ).eq("external_order_id", external_order_id).eq("action", action).execute()
        raise
    except IfoodError:
        db.from_("ifood_order_actions").update({"status": "failed", "updated_at": datetime.now(UTC).isoformat()}).eq(
            "restaurant_id", restaurant_id
        ).eq("external_order_id", external_order_id).eq("action", action).execute()
        raise HTTPException(status_code=503, detail="iFood unavailable") from None


# ==========================================
# ABANDONED CART
# ==========================================


@router.post("/abandoned-cart/remind")
async def abandoned_cart_remind(payload: AbandonedCartRequest, request: Request):
    """Send an abandoned-cart WhatsApp reminder (internal callers only).

    Security (item 4): this endpoint used to be public, so anyone could
    make the restaurant instance message any phone with a link built from
    caller-supplied slug/phone. It now fails closed without
    ABANDONED_CART_API_KEY, requires X-Internal-Api-Key, resolves the
    restaurant in the database and checks the slug against it, applies a
    specific rate limit, and builds the link only from APP_DOMAIN plus the
    slug stored for that restaurant (never the phone in the URL).

    Persistence is part of the safety contract: the attempt must be
    recorded in carts_abandoned before sending. That table was not found
    in the live Supabase schema on 15/12/2026, so until its migration is
    approved and applied this endpoint returns 503 and sends nothing,
    instead of sending unaudited messages.
    """
    _require_abandoned_cart_api_key(request)
    db = get_admin_db()

    try:
        rest_resp = (
            db.from_("restaurants")
            .select("id, slug, active, subscription_status, subscription_past_due_since")
            .eq("id", payload.restaurant_id)
            .eq("active", True)
            .is_("deleted_at", "null")
            .limit(1)
            .execute()
        )
    except Exception as e:
        logger.error(
            "Abandoned cart restaurant lookup failed: %s", type(e).__name__
        )
        raise HTTPException(status_code=503, detail="Service unavailable") from None

    if not rest_resp.data or rest_resp.data[0].get("slug") != payload.slug:
        raise HTTPException(status_code=404, detail="Restaurant not found")

    restaurant = rest_resp.data[0]
    if restaurant_blocked(db, restaurant):
        raise HTTPException(status_code=402, detail="Restaurant subscription suspended")
    restaurant_id = restaurant["id"]
    restaurant_slug = restaurant["slug"]

    _check_abandoned_cart_rate_limit(restaurant_id, payload.customer_phone)

    try:
        db.from_("carts_abandoned").insert(
            {
                "restaurant_id": restaurant_id,
                "customer_phone": payload.customer_phone,
                "customer_name": payload.customer_name,
                "item_count": payload.item_count,
                "cart_total_cents": payload.cart_total_cents,
                "items_summary": payload.items_summary or "",
                "recovered": False,
            }
        ).execute()
    except Exception as e:
        logger.error(
            "Abandoned cart record failed for restaurant %s: %s",
            restaurant_id,
            type(e).__name__,
        )
        raise HTTPException(status_code=503, detail="Service unavailable") from None

    cart_url = f"{APP_DOMAIN.rstrip('/')}/{restaurant_slug}?cart_recovery=true"
    item_label = "item" if payload.item_count == 1 else "itens"
    message = (
        f"Oi {_sanitize_whatsapp_name(payload.customer_name)}! 🛒\n\n"
        f"Você deixou {payload.item_count} {item_label} no carrinho.\n"
        f"Que tal finalizar seu pedido agora?\n\n"
        f"{cart_url}\n\n"
        f"Seu carrinho está guardado! 💛"
    )

    try:
        await send_text(phone=payload.customer_phone, message=message)
    except Exception as e:
        logger.error(
            "Abandoned cart WhatsApp failed for restaurant %s: %s",
            restaurant_id,
            type(e).__name__,
        )
        raise HTTPException(
            status_code=502, detail="Failed to send message"
        ) from None

    return {"status": "sent"}


# ==========================================
# ORDERS — PUBLIC (no auth)
# ==========================================


@router.post("/orders/create")
async def create_order(payload: CreateOrderRequest):
    """Create a new order from the digital menu. Public endpoint — no auth.

    Security (item 2): every monetary value is recalculated on the server
    from the restaurant catalog. Client-sent prices, subtotal, delivery fee
    and discount are ignored. Products, options, size, table and coupon are
    all checked against the restaurant resolved by slug before any write.
    Coupon usage is consumed after the order and its items exist, with
    an optimistic compare-and-swap on current_uses so the use limit
    cannot be exceeded by concurrent orders (BDD S4).
    """
    db = get_admin_db()

    try:
        rest_resp = (
            db.from_("restaurants")
            .select(
                "id, name, slug, config_json, active, subscription_status, "
                "subscription_past_due_since"
            )
            .eq("slug", payload.restaurant_slug)
            .eq("active", True)
            .is_("deleted_at", "null")
            .limit(1)
            .execute()
        )
        if not rest_resp.data:
            raise HTTPException(status_code=404, detail="Restaurant not found")

        restaurant = rest_resp.data[0]
        restaurant_id = restaurant["id"]
        if restaurant_blocked(db, restaurant):
            # S8: suspenso/inadimplente além da tolerância (inclui Pix
            # mensal vencido) não recebe pedido novo. Login e
            # assinatura seguem abertos para pagar e reativar.
            raise HTTPException(
                status_code=402, detail="Restaurant subscription suspended"
            )
        cfg = _restaurant_config(restaurant)
        require_open_for_order(cfg)

        # --- Products: only this restaurant's active catalog counts. ---
        product_ids = list(dict.fromkeys(item.product_id for item in payload.items))
        prods_resp = (
            db.from_("products")
            .select("id, restaurant_id, name, price, promotional_price, active, deleted_at")
            .in_("id", product_ids)
            .eq("restaurant_id", restaurant_id)
            .eq("active", True)
            .is_("deleted_at", "null")
            .execute()
        )
        products_by_id = {p["id"]: p for p in (prods_resp.data or [])}
        if len(products_by_id) != len(product_ids):
            raise HTTPException(status_code=400, detail="Invalid order item")

        # --- Option groups/options for exactly these products. ---
        groups_resp = (
            db.from_("product_option_groups")
            .select("id, product_id, name, min_selections, max_selections")
            .in_("product_id", product_ids)
            .execute()
        )
        groups = groups_resp.data or []
        groups_by_id = {g["id"]: g for g in groups}
        groups_by_product: dict[str, list[dict]] = {}
        for group in groups:
            groups_by_product.setdefault(group["product_id"], []).append(group)

        options_by_id: dict[str, dict] = {}
        if groups_by_id:
            opts_resp = (
                db.from_("product_options")
                .select("id, group_id, name, price_addition")
                .in_("group_id", list(groups_by_id))
                .execute()
            )
            options_by_id = {o["id"]: o for o in (opts_resp.data or [])}

        # --- Parse selections first, so sizes can be fetched in one query. ---
        selections = []
        size_ids = []
        for item in payload.items:
            try:
                option_quantities, size_id = _extract_option_selection(item.options)
            except ValueError:
                raise HTTPException(status_code=400, detail="Invalid item options")
            if not size_id:
                size_id = item.size_id or item.selected_size_id
                if not size_id and isinstance(item.size, dict):
                    candidate = item.size.get("id") or item.size.get("size_id")
                    size_id = candidate if isinstance(candidate, str) else None
                if size_id is not None and (
                    not isinstance(size_id, str)
                    or not size_id.strip()
                    or len(size_id) > 100
                ):
                    raise HTTPException(status_code=400, detail="Invalid item options")
            selections.append((option_quantities, size_id))
            if size_id:
                size_ids.append(size_id)

        sizes_by_id: dict[str, dict] = {}
        if size_ids:
            sizes_resp = (
                db.from_("menu_item_sizes")
                .select("id, product_id, size_name, price, max_flavors")
                .in_("id", list(dict.fromkeys(size_ids)))
                .execute()
            )
            sizes_by_id = {s["id"]: s for s in (sizes_resp.data or [])}

        # --- Price every line from the catalog. ---
        subtotal = Decimal("0.00")
        priced_items = []
        for item, (option_quantities, size_id) in zip(payload.items, selections):
            product = products_by_id[item.product_id]

            price = _decimal_money(product.get("price"))
            if price is None or price < 0:
                raise HTTPException(status_code=400, detail="Invalid order item")
            promotional = _decimal_money(product.get("promotional_price"))
            unit_price = (
                promotional
                if promotional is not None and Decimal("0") < promotional < price
                else price
            )

            sanitized_options = None
            if size_id:
                size = sizes_by_id.get(size_id)
                if not size or size.get("product_id") != item.product_id:
                    raise HTTPException(status_code=400, detail="Invalid item options")
                size_price = _decimal_money(size.get("price"))
                if size_price is None or size_price < 0:
                    raise HTTPException(status_code=400, detail="Invalid item options")
                unit_price = size_price
                sanitized_options = {"size_id": size_id}

            selected = []
            counts_by_group: dict[str, int] = {}
            for option_id, option_quantity in option_quantities.items():
                option = options_by_id.get(option_id)
                group = groups_by_id.get(option.get("group_id")) if option else None
                if not option or not group or group.get("product_id") != item.product_id:
                    raise HTTPException(status_code=400, detail="Invalid item options")
                addition = _decimal_money(option.get("price_addition")) or Decimal("0.00")
                if addition < 0:
                    addition = Decimal("0.00")
                unit_price += addition * option_quantity
                counts_by_group[group["id"]] = (
                    counts_by_group.get(group["id"], 0) + option_quantity
                )
                selected.append(
                    {
                        "id": option_id,
                        "group_id": group["id"],
                        "name": option.get("name"),
                        "quantity": option_quantity,
                        "price_addition": _money_float(addition),
                    }
                )

            for group in groups_by_product.get(item.product_id, []):
                count = counts_by_group.get(group["id"], 0)
                min_selections = group.get("min_selections") or 0
                max_selections = group.get("max_selections")
                if count < min_selections:
                    raise HTTPException(status_code=400, detail="Invalid item options")
                if max_selections and count > max_selections:
                    raise HTTPException(status_code=400, detail="Invalid item options")

            if selected:
                sanitized_options = {
                    **(sanitized_options or {}),
                    "option_ids": [entry["id"] for entry in selected],
                    "options": selected,
                }

            unit_price = unit_price.quantize(_CENT, rounding=ROUND_HALF_UP)
            line_total = (unit_price * item.quantity).quantize(
                _CENT, rounding=ROUND_HALF_UP
            )
            subtotal += line_total
            priced_items.append(
                {
                    "product_id": item.product_id,
                    "product_name": product.get("name"),
                    "quantity": item.quantity,
                    "unit_price": _money_float(unit_price),
                    "total_price": _money_float(line_total),
                    "notes": item.notes,
                    "options": sanitized_options,
                }
            )

        subtotal = subtotal.quantize(_CENT, rounding=ROUND_HALF_UP)

        # --- Table must belong to this restaurant. ---
        if payload.table_id:
            table_resp = (
                db.from_("tables")
                .select("id, restaurant_id")
                .eq("id", payload.table_id)
                .eq("restaurant_id", restaurant_id)
                .limit(1)
                .execute()
            )
            if not table_resp.data:
                raise HTTPException(status_code=400, detail="Invalid table")

        # --- Coupon is validated and priced on the server. ---
        discount = Decimal("0.00")
        coupon_row = None
        coupon_code = (payload.coupon_code or "").strip().upper() or None
        if coupon_code:
            coupon_resp = (
                db.from_("coupons")
                .select(
                    "id, code, restaurant_id, active, expires_at, max_uses, "
                    "current_uses, min_order_value, discount_type, discount_value, deleted_at"
                )
                .eq("restaurant_id", restaurant_id)
                .eq("code", coupon_code)
                .is_("deleted_at", "null")
                .limit(1)
                .execute()
            )
            coupon = coupon_resp.data[0] if coupon_resp.data else None
            coupon_row = coupon
            if not coupon or not coupon.get("active"):
                raise HTTPException(status_code=400, detail="Invalid coupon")
            if coupon.get("expires_at"):
                try:
                    expires = datetime.fromisoformat(
                        str(coupon["expires_at"]).replace("Z", "+00:00")
                    )
                except ValueError:
                    raise HTTPException(status_code=400, detail="Invalid coupon")
                if expires.tzinfo is None:
                    expires = expires.replace(tzinfo=UTC)
                if expires < datetime.now(UTC):
                    raise HTTPException(status_code=400, detail="Invalid coupon")
            max_uses = coupon.get("max_uses")
            if max_uses is not None and (coupon.get("current_uses") or 0) >= max_uses:
                raise HTTPException(status_code=400, detail="Invalid coupon")
            min_order_value = _decimal_money(coupon.get("min_order_value"))
            if min_order_value is not None and subtotal < min_order_value:
                raise HTTPException(status_code=400, detail="Invalid coupon")

            discount_value = _decimal_money(coupon.get("discount_value"))
            if discount_value is None or discount_value < 0:
                raise HTTPException(status_code=400, detail="Invalid coupon")
            if coupon.get("discount_type") == "percentage":
                if discount_value > 100:
                    raise HTTPException(status_code=400, detail="Invalid coupon")
                discount = (subtotal * discount_value / Decimal("100")).quantize(
                    _CENT, rounding=ROUND_HALF_UP
                )
            elif coupon.get("discount_type") == "fixed":
                discount = discount_value
            else:
                raise HTTPException(status_code=400, detail="Invalid coupon")
            discount = min(discount, subtotal)

        # --- Delivery fee and minimum order come from restaurant config. ---
        delivery_fee = Decimal("0.00")
        if payload.type == "delivery":
            configured_fee = _decimal_money(cfg.get("delivery_fee"))
            if configured_fee is not None and configured_fee > 0:
                delivery_fee = configured_fee
            min_order = _decimal_money(
                cfg.get("min_order_value", cfg.get("min_order"))
            )
            if min_order is not None and min_order > 0 and subtotal < min_order:
                raise HTTPException(status_code=400, detail="Minimum order not met")

        total = (subtotal + delivery_fee - discount).quantize(
            _CENT, rounding=ROUND_HALF_UP
        )
        if total < 0:
            total = Decimal("0.00")
        if payload.change_for is not None and Decimal(
            str(payload.change_for)
        ) < total:
            raise HTTPException(
                status_code=400, detail="change_for below order total"
            )

        # --- Writes start only after every validation above passed. ---
        customer_id = None
        if payload.customer_phone:
            try:
                customer_data = {"restaurant_id": restaurant_id, "phone": payload.customer_phone}
                if payload.customer_name:
                    customer_data["name"] = payload.customer_name
                if payload.customer_cpf:
                    customer_data["cpf"] = payload.customer_cpf
                cust_resp = (
                    db.from_("customers")
                    .upsert(customer_data, on_conflict="phone,restaurant_id")
                    .execute()
                )
                if cust_resp.data:
                    customer_id = cust_resp.data[0]["id"]
            except Exception as exc:
                logger.warning(
                    "Failed to upsert customer: %s", type(exc).__name__
                )

        notes_parts = []
        if payload.customer_name:
            notes_parts.append(f"Cliente: {payload.customer_name}")
        if payload.customer_phone:
            notes_parts.append(f"Tel: {payload.customer_phone}")
        if payload.change_for is not None:
            notes_parts.append(
                f"Troco para: R$ {Decimal(str(payload.change_for)):.2f}"
            )
        if payload.notes:
            notes_parts.append(payload.notes)
        notes = " | ".join(notes_parts) if notes_parts else None

        order_data = {
            "restaurant_id": restaurant_id,
            "type": payload.type,
            "payment_method": payload.payment_method,
            "status": "new",
            "subtotal": _money_float(subtotal),
            "delivery_fee": _money_float(delivery_fee),
            "discount_amount": _money_float(discount),
            "total": _money_float(total),
            "order_source": payload.order_source,
            "notes": notes,
        }
        if coupon_code:
            order_data["coupon_code"] = coupon_code
        if payload.customer_cpf:
            order_data["customer_cpf"] = payload.customer_cpf
        if customer_id:
            order_data["customer_id"] = customer_id
        if payload.table_id:
            order_data["table_id"] = payload.table_id
        if payload.type == "delivery":
            order_data["delivery_address"] = payload.delivery_address
            if payload.delivery_number:
                order_data["delivery_number"] = payload.delivery_number
            if payload.delivery_complement:
                order_data["delivery_complement"] = payload.delivery_complement
            if payload.delivery_neighborhood:
                order_data["delivery_neighborhood"] = payload.delivery_neighborhood
            if payload.delivery_city:
                order_data["delivery_city"] = payload.delivery_city
            if payload.delivery_state:
                order_data["delivery_state"] = payload.delivery_state.upper()
            zipcode = payload.delivery_zipcode or payload.delivery_zip_code
            if zipcode:
                order_data["delivery_zipcode"] = re.sub(r"\D", "", zipcode)
        if payload.change_for is not None:
            order_data["change_for"] = _money_float(
                Decimal(str(payload.change_for))
            )

        try:
            order_resp = db.from_("orders").insert(order_data).execute()
        except Exception as exc:
            # Coluna change_for entra por migration própria; enquanto
            # ela não é aplicada, o troco segue nas notas e o pedido
            # de dinheiro não quebra. Só esse erro é tolerado.
            if "change_for" not in order_data or "change_for" not in str(exc):
                raise
            order_data.pop("change_for", None)
            order_resp = db.from_("orders").insert(order_data).execute()
        if not order_resp.data:
            raise HTTPException(status_code=500, detail="Failed to create order")

        order = order_resp.data[0]
        order_id = order["id"]

        try:
            items_data = [{"order_id": order_id, **entry} for entry in priced_items]
            db.from_("order_items").insert(items_data).execute()
        except Exception:
            # Best-effort compensation until order+items can be one RPC
            # transaction; never leave a priced order without its items.
            try:
                db.from_("orders").delete().eq("id", order_id).eq(
                    "restaurant_id", restaurant_id
                ).execute()
            except Exception:
                pass
            raise

        if coupon_row is not None:
            # Consome o uso com CAS: só incrementa se current_uses
            # ainda é o valor lido. Corrida/exaustão apaga o pedido e
            # devolve o mesmo erro genérico de cupom inválido.
            current_uses = coupon_row.get("current_uses") or 0
            consumed = (
                db.from_("coupons")
                .update({"current_uses": current_uses + 1})
                .eq("id", coupon_row.get("id"))
                .eq("restaurant_id", restaurant_id)
                .eq("current_uses", current_uses)
                .execute()
            )
            if not (getattr(consumed, "data", None) or []):
                try:
                    db.from_("order_items").delete().eq(
                        "order_id", order_id
                    ).execute()
                    db.from_("orders").delete().eq("id", order_id).eq(
                        "restaurant_id", restaurant_id
                    ).execute()
                except Exception:
                    pass
                raise HTTPException(status_code=400, detail="Invalid coupon")

        if payload.table_id:
            try:
                db.from_("tables").update({"status": "occupied"}).eq(
                    "id", payload.table_id
                ).eq("restaurant_id", restaurant_id).execute()
            except Exception:
                pass

        return {
            "message": "Order created successfully",
            "order": order,
            # Proof of ownership for GET /orders/{id}; the frontend
            # stores it and sends it as X-Order-Tracking-Token.
            # Null when ORDER_TRACKING_SECRET is not configured.
            "tracking_token": _issue_order_tracking_token(order_id),
        }

    except HTTPException:
        raise
    except Exception as exc:
        logger.error(
            "Error creating order for slug=%s: %s",
            payload.restaurant_slug,
            type(exc).__name__,
        )
        raise HTTPException(status_code=500, detail="Failed to create order")


# ==========================================
# FILA DE PEDIDOS DO PAINEL (cozinha/KDS/mesas/pedidos)
# ==========================================
# O painel chama GET /orders/ (quadro e KDS), GET /orders (mesas),
# GET /orders?all=true (fiscal) e PATCH /orders/{id}/status (avançar/
# arrastar no quadro). Tudo autenticado por JWT e escopado pelo
# restaurant_id da membership (users.restaurant_id): pedido de outra
# loja não aparece na lista e o PATCH responde 404, sem vazar
# existência. Leitura segue aberta para loja suspensa/sem
# consentimento (mesmo critério da aparência); a escrita exige
# consentimento (S3) e assinatura não suspensa (S8).

_ORDER_QUEUE_FIELDS = (
    "id, restaurant_id, customer_id, table_id, courier_id, type, status, "
    "subtotal, delivery_fee, discount_amount, total, payment_method, "
    "payment_status, order_source, external_order_id, notes, coupon_code, "
    "customer_cpf, delivery_address, delivery_number, delivery_complement, "
    "delivery_neighborhood, delivery_city, delivery_state, "
    "delivery_zipcode, ifood_delivery_by, ifood_change_for, "
    "ifood_card_brand, created_at, updated_at"
)
_ORDER_ITEM_FIELDS = (
    "id, order_id, product_id, product_name, quantity, unit_price, "
    "total_price, notes, options"
)
# Status que a fila conhece (quadro do painel + iFood gravado no núcleo).
_ORDER_QUEUE_STATUSES = {
    "new", "preparing", "ready", "out_for_delivery", "delivered",
    "finished", "canceled", "cancelled", "dispatched", "completed",
    "scheduled", "pending",
}
# Fluxo manual do quadro: avançar (inclusive pular etapa no arrastar)
# e cancelar antes da entrega; nunca regredir nem sair de terminal.
# Pedido iFood não entra aqui: quem comanda é a ação iFood própria,
# para não dessincronizar com a plataforma.
_ORDER_FLOW = ["new", "preparing", "ready", "out_for_delivery",
               "delivered", "finished"]
_ORDER_CANCELABLE = {"new", "preparing", "ready"}
_ORDER_QUEUE_LIMIT = 200
_ORDER_QUEUE_LIMIT_ALL = 1000


class OrderStatusPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: str = Field(min_length=1, max_length=32)


def _order_membership(identity: dict) -> str:
    restaurant_id = identity.get("restaurant_id")
    if not restaurant_id:
        raise HTTPException(status_code=403, detail="Forbidden")
    return str(restaurant_id)


def _panel_item_options(raw) -> dict | None:
    """options gravado -> formato do painel {size, addons[{name,price_cents}]}.

    Mantém size_id/option_ids para quem já lê o formato do núcleo.
    """
    if not isinstance(raw, dict) or not raw:
        return None
    addons = []
    for entry in raw.get("options") or []:
        if not isinstance(entry, dict) or not entry.get("name"):
            continue
        addition = _decimal_money(entry.get("price_addition")) or Decimal("0")
        addons.append({
            "name": entry["name"],
            "quantity": entry.get("quantity") or 1,
            "price_cents": int((addition * 100).quantize(
                Decimal("1"), rounding=ROUND_HALF_UP)),
        })
    size = raw.get("size_name") or raw.get("size")
    return {
        "size": size if isinstance(size, str) and size else None,
        "size_id": raw.get("size_id"),
        "option_ids": raw.get("option_ids") or [],
        "addons": addons,
    }


def _panel_order(row: dict, items: list[dict], customer: dict | None) -> dict:
    """Pedido no formato que as telas do painel consomem (types/order.ts).

    order_items e items apontam para a mesma lista (KDS lê items,
    quadro/mesas leem order_items); discount é o alias de
    discount_amount; customer/customer_name vêm de customers quando
    há vínculo (o nome também segue nas notes, como gravado).
    """
    panel_items = [
        {
            "id": item.get("id"),
            "product_id": item.get("product_id"),
            "product_name": item.get("product_name"),
            "quantity": item.get("quantity"),
            "unit_price": item.get("unit_price"),
            "total_price": item.get("total_price"),
            "notes": item.get("notes"),
            "options": _panel_item_options(item.get("options")),
        }
        for item in items
    ]
    order = {field: row.get(field) for field in (
        "id", "restaurant_id", "customer_id", "table_id", "courier_id",
        "type", "status", "subtotal", "delivery_fee", "discount_amount",
        "total", "payment_method", "payment_status", "order_source",
        "external_order_id", "notes", "coupon_code", "customer_cpf",
        "delivery_address", "delivery_number", "delivery_complement",
        "delivery_neighborhood", "delivery_city", "delivery_state",
        "delivery_zipcode", "ifood_delivery_by", "ifood_change_for",
        "ifood_card_brand", "created_at", "updated_at",
    )}
    order["discount"] = row.get("discount_amount")
    order["customer"] = customer
    order["customer_name"] = customer.get("name") if customer else None
    order["order_items"] = panel_items
    order["items"] = panel_items
    return order


def _orders_with_items(db, rows: list[dict]) -> list[dict]:
    """Anexa itens e cliente aos pedidos em duas consultas (sem N+1)."""
    if not rows:
        return []
    order_ids = [str(row["id"]) for row in rows if row.get("id")]
    items_by_order: dict[str, list[dict]] = {}
    if order_ids:
        items_resp = (
            db.from_("order_items")
            .select(_ORDER_ITEM_FIELDS)
            .in_("order_id", order_ids)
            .execute()
        )
        for item in items_resp.data or []:
            items_by_order.setdefault(str(item.get("order_id")), []).append(item)
    customers_by_id: dict[str, dict] = {}
    customer_ids = list(dict.fromkeys(
        str(row["customer_id"]) for row in rows if row.get("customer_id")
    ))
    if customer_ids:
        try:
            cust_resp = (
                db.from_("customers")
                .select("id, name, phone")
                .in_("id", customer_ids)
                .execute()
            )
            customers_by_id = {
                str(c["id"]): {"id": c.get("id"), "name": c.get("name"),
                                "phone": c.get("phone")}
                for c in (cust_resp.data or []) if c.get("id")
            }
        except Exception:
            # Cliente é enfeite da fila (nome no card/fiscal); a fila
            # não pode cair por ele — nome segue nas notes do pedido.
            logger.warning("order queue customer lookup failed")
    return [
        _panel_order(
            row,
            items_by_order.get(str(row.get("id")), []),
            customers_by_id.get(str(row.get("customer_id"))),
        )
        for row in rows
    ]


@router.get("/orders")
@router.get("/orders/")
async def list_orders(
    status: str | None = Query(default=None, max_length=32),
    all_orders: bool = Query(default=False, alias="all"),
    identity: dict = Depends(require_user),
):
    """Fila de pedidos da loja do usuário autenticado, mais recentes primeiro.

    Sem filtro devolve os últimos pedidos em qualquer status (o quadro
    separa as colunas e o KDS filtra 'preparing' na tela);
    ?status= filtra um status e ?all=true amplia o teto da lista
    (tela fiscal). Lista simples, como as telas esperam.
    """
    restaurant_id = _order_membership(identity)
    wanted = (status or "").strip().lower() or None
    if wanted and wanted not in _ORDER_QUEUE_STATUSES:
        raise HTTPException(status_code=422, detail="Invalid order status")
    db = get_admin_db()
    try:
        query = (
            db.from_("orders")
            .select(_ORDER_QUEUE_FIELDS)
            .eq("restaurant_id", restaurant_id)
            .is_("deleted_at", "null")
        )
        if wanted:
            query = query.eq("status", wanted)
        resp = (
            query.order("created_at", desc=True)
            .limit(_ORDER_QUEUE_LIMIT_ALL if all_orders else _ORDER_QUEUE_LIMIT)
            .execute()
        )
        return _orders_with_items(db, resp.data or [])
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("Error listing orders: %s", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Orders unavailable") from None


def _valid_order_transition(current: str, target: str) -> bool:
    if current == target:
        return True  # repetição idempotente (retry do painel)
    if target in {"canceled", "cancelled"}:
        return current in _ORDER_CANCELABLE
    if current not in _ORDER_FLOW or target not in _ORDER_FLOW:
        return False
    return _ORDER_FLOW.index(target) > _ORDER_FLOW.index(current)


@router.patch("/orders/{order_id}/status")
async def update_order_status(
    order_id: str,
    payload: OrderStatusPayload,
    identity: dict = Depends(require_user),
):
    """Avança/cancela um pedido da própria loja (quadro e KDS do painel).

    404 para pedido de outra loja ou inexistente; 409 para transição
    inválida (regressão, terminal, status iFood) e para pedido iFood,
    que só muda pela ação iFood. A gravação é compare-and-swap no
    status lido, para dois avanços simultâneos não se atropelarem.
    """
    restaurant_id = _order_membership(identity)
    target = payload.status.strip().lower()
    if target == "cancelled":
        target = "canceled"
    if target not in _ORDER_QUEUE_STATUSES:
        raise HTTPException(status_code=422, detail="Invalid order status")
    db = get_admin_db()
    require_legal_consent(db, str(identity.get("id") or ""))
    require_restaurant_operating(db, restaurant_id)
    try:
        resp = (
            db.from_("orders")
            .select(_ORDER_QUEUE_FIELDS)
            .eq("id", order_id)
            .eq("restaurant_id", restaurant_id)
            .is_("deleted_at", "null")
            .limit(1)
            .execute()
        )
        if not resp.data:
            raise HTTPException(status_code=404, detail="Order not found")
        order = resp.data[0]
        if str(order.get("order_source") or "").lower() == "ifood":
            raise HTTPException(
                status_code=409,
                detail="Pedido iFood muda de status pela ação iFood do painel.",
            )
        current = str(order.get("status") or "").strip().lower()
        if current == "cancelled":
            current = "canceled"
        if not _valid_order_transition(current, target):
            raise HTTPException(
                status_code=409,
                detail=f"Transição de status inválida: {current or '?'} → {target}.",
            )
        if current != target:
            updated = (
                db.from_("orders")
                .update({
                    "status": target,
                    "updated_at": datetime.now(UTC).isoformat(),
                })
                .eq("id", order_id)
                .eq("restaurant_id", restaurant_id)
                .eq("status", order.get("status"))
                .execute()
            )
            rows = getattr(updated, "data", None) or []
            if not rows:
                # Outro avanço venceu a corrida: se já está no alvo,
                # é sucesso idempotente; senão, conflito honesto.
                again = (
                    db.from_("orders")
                    .select(_ORDER_QUEUE_FIELDS)
                    .eq("id", order_id)
                    .eq("restaurant_id", restaurant_id)
                    .is_("deleted_at", "null")
                    .limit(1)
                    .execute()
                )
                if not again.data:
                    raise HTTPException(status_code=404, detail="Order not found")
                order = again.data[0]
                now_status = str(order.get("status") or "").strip().lower()
                if now_status == "cancelled":
                    now_status = "canceled"
                if now_status != target:
                    raise HTTPException(
                        status_code=409,
                        detail="O pedido mudou de status; atualize a fila.",
                    )
            else:
                order = {**order, **rows[0]}
        return _orders_with_items(db, [order])[0]
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("Error updating order status: %s", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Orders unavailable") from None


@router.get("/orders/{order_id}")
async def get_order(order_id: str, request: Request):
    """Order tracking for the customer who created the order.

    Requires the signed tracking token issued at creation, sent only in
    the X-Order-Tracking-Token header. The response is minimized to what
    tracking needs: no order notes (they can carry name/phone), no
    delivery address, no CPF and no internal customer/restaurant ids.
    """
    _require_order_tracking_token(order_id, request)
    db = get_admin_db()
    try:
        resp = (
            db.from_("orders")
            .select(
                "id, status, type, total, subtotal, delivery_fee, "
                "discount_amount, payment_method, payment_status, created_at"
            )
            .eq("id", order_id)
            .is_("deleted_at", "null")
            .limit(1)
            .execute()
        )
        if not resp.data:
            raise HTTPException(status_code=404, detail="Order not found")

        row = resp.data[0]
        # Whitelist again on the way out so a wider select or a future
        # column can never leak customer data through this endpoint.
        order = {
            field: row.get(field)
            for field in (
                "id",
                "status",
                "type",
                "total",
                "subtotal",
                "delivery_fee",
                "discount_amount",
                "payment_method",
                "payment_status",
                "created_at",
            )
        }

        items_resp = (
            db.from_("order_items")
            .select("product_name, quantity, unit_price, total_price, notes")
            .eq("order_id", order_id)
            .execute()
        )
        order["items"] = [
            {
                field: item.get(field)
                for field in (
                    "product_name",
                    "quantity",
                    "unit_price",
                    "total_price",
                    "notes",
                )
            }
            for item in (items_resp.data or [])
        ]
        return order
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("Error reading order: %s", type(exc).__name__)
        raise HTTPException(status_code=500, detail="Failed to read order") from None

# ==========================================
# COUPONS — PUBLIC VALIDATION
# ==========================================


@router.post("/coupons/validate")
async def validate_coupon(payload: CouponValidateRequest):
    """Public coupon validation — called from the checkout page."""
    db = get_admin_db()
    require_restaurant_operating(db, payload.restaurant_id)
    resp = (
        db.from_("coupons")
        .select(
            "code, active, expires_at, max_uses, current_uses, "
            "min_order_value, discount_type, discount_value"
        )
        .eq("restaurant_id", payload.restaurant_id)
        .eq("code", payload.code.strip().upper())
        .is_("deleted_at", "null")
        .limit(1)
        .execute()
    )

    # One generic answer for missing/inactive/expired/exhausted coupons so
    # this public route cannot be used to probe which codes exist.
    coupon = resp.data[0] if resp.data else None
    if not coupon or not coupon.get("active"):
        raise HTTPException(status_code=400, detail="Invalid coupon")

    if coupon.get("expires_at"):
        try:
            expires = datetime.fromisoformat(
                str(coupon["expires_at"]).replace("Z", "+00:00")
            )
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid coupon") from None
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=UTC)
        if expires < datetime.now(UTC):
            raise HTTPException(status_code=400, detail="Invalid coupon")

    if coupon.get("max_uses") and (coupon.get("current_uses") or 0) >= coupon["max_uses"]:
        raise HTTPException(status_code=400, detail="Invalid coupon")

    discount_value = _decimal_money(coupon.get("discount_value"))
    if discount_value is None or discount_value < 0:
        raise HTTPException(status_code=400, detail="Invalid coupon")
    if coupon.get("discount_type") == "percentage" and discount_value > 100:
        raise HTTPException(status_code=400, detail="Invalid coupon")
    if coupon.get("discount_type") not in {"percentage", "fixed"}:
        raise HTTPException(status_code=400, detail="Invalid coupon")

    if coupon.get("min_order_value") and payload.order_value < coupon["min_order_value"]:
        # Genérico: não vaza existência nem valor mínimo do cupom.
        raise HTTPException(status_code=400, detail="Invalid coupon")

    discount_amount = (
        (payload.order_value * float(discount_value) / 100)
        if coupon["discount_type"] == "percentage"
        else min(float(discount_value), payload.order_value)
    )

    return {
        "valid": True,
        "coupon_code": coupon["code"],
        "discount_type": coupon["discount_type"],
        "discount_value": float(discount_value),
        "discount_amount": round(discount_amount, 2),
        "final_value": round(payload.order_value - discount_amount, 2),
    }


# ==========================================
# CATALOG — PUBLIC
# ==========================================


@router.get("/catalog/{slug}")
async def get_public_catalog(slug: str):
    """Public catalog — returns restaurant info, categories, and products with sizes/options."""
    db = get_admin_db()

    rest_resp = (
        db.from_("restaurants")
        .select(
            "id, name, slug, config_json, subscription_status, "
            "subscription_past_due_since"
        )
        .eq("slug", slug)
        .eq("active", True)
        .is_("deleted_at", "null")
        .limit(1)
        .execute()
    )
    if not rest_resp.data:
        raise HTTPException(status_code=404, detail="Restaurant not found")

    restaurant = rest_resp.data[0]
    restaurant_id = restaurant["id"]
    if restaurant_blocked(db, restaurant):
        raise HTTPException(
            status_code=402, detail="Restaurant subscription suspended"
        )
    restaurant.pop("subscription_status", None)
    restaurant.pop("subscription_past_due_since", None)

    cfg = _restaurant_config(restaurant)
    restaurant["opening_hours"] = opening_hours(cfg)
    restaurant["is_open"] = is_open_now(cfg)

    def _public_url(u):
        # URLs gravadas pelo backend em Docker podem apontar para host.docker.internal,
        # que o browser do cliente não resolve; trocar pela porta mapeada local.
        return (u or "").replace("host.docker.internal", "localhost")

    restaurant["cover_image"] = _public_url(
        cfg.get("cover_image") or cfg.get("delivery_cover") or cfg.get("cover_url") or ""
    )
    restaurant["logo"] = _public_url(cfg.get("logo") or cfg.get("logo_url") or "")
    restaurant["delivery_info"] = {
        "min_order": cfg.get("min_order_value", 0),
        "delivery_fee": cfg.get("delivery_fee", 0),
        "delivery_time": cfg.get("delivery_time", ""),
        "working_hours": cfg.get("working_hours", ""),
    }
    if "config_json" in restaurant:
        del restaurant["config_json"]

    cats_resp = (
        db.from_("categories")
        .select("id, name, description, order, parent_id")
        .eq("restaurant_id", restaurant_id)
        .is_("deleted_at", "null")
        .order("order")
        .execute()
    )
    categories = cats_resp.data or []

    prods_resp = (
        db.from_("products")
        .select("id, category_id, name, description, price, promotional_price, image_url, active, product_type, pizza_category_id, fractional_pricing_strategy, order")
        .eq("restaurant_id", restaurant_id)
        .eq("active", True)
        .is_("deleted_at", "null")
        .order("order")
        .execute()
    )
    products_data = prods_resp.data or []

    product_ids = [p["id"] for p in products_data]

    sizes_by_product = {}
    avail_by_product = {}
    groups_by_product = {}

    if product_ids:
        sizes_resp = (
            db.from_("menu_item_sizes")
            .select("id, product_id, size_name, price, max_flavors")
            .in_("product_id", product_ids)
            .execute()
        )
        for s in sizes_resp.data or []:
            sizes_by_product.setdefault(s["product_id"], []).append(s)

        avail_resp = (
            db.from_("product_availability")
            .select("id, product_id, day_of_week, start_time, end_time")
            .in_("product_id", product_ids)
            .execute()
        )
        for a in avail_resp.data or []:
            avail_by_product.setdefault(a["product_id"], []).append(a)

        groups_resp = (
            db.from_("product_option_groups")
            .select("id, product_id, name, min_selections, max_selections")
            .in_("product_id", product_ids)
            .execute()
        )
        for g in groups_resp.data or []:
            groups_by_product.setdefault(g["product_id"], []).append(g)

        if groups_resp.data:
            group_ids = [g["id"] for g in groups_resp.data]
            opts_resp = (
                db.from_("product_options")
                .select("id, group_id, name, price_addition")
                .in_("group_id", group_ids)
                .execute()
            )
            opts_by_group = {}
            for o in opts_resp.data or []:
                opts_by_group.setdefault(o["group_id"], []).append(o)
            for g in groups_resp.data:
                g["options"] = opts_by_group.get(g["id"], [])

    for p in products_data:
        pid = p["id"]
        p["price_cents"] = int(round(p["price"] * 100)) if p.get("price") else 0
        p["promotional_price_cents"] = int(round(p["promotional_price"] * 100)) if p.get("promotional_price") else None
        p["sizes"] = sizes_by_product.get(pid, [])
        p["availability"] = avail_by_product.get(pid, [])
        p["option_groups"] = groups_by_product.get(pid, [])

    return {
        "restaurant": restaurant,
        "categories": categories,
        "products": products_data,
    }


# ==========================================
# PAYMENT HELPERS (server-side amount)
# ==========================================
# Order payment state rules (payable states, total conversion, paid
# transition with amount/currency check) live in order_payments.py and are
# shared by Stripe and the OC-04 Pix service.

# ==========================================
# PAYMENT ENDPOINTS
# ==========================================


@router.post("/payments/create")
async def create_payment(payload: PaymentRequest, request: Request):
    """Create a payment for a stored order, priced by the server.

    The client only chooses the provider and identifies the order. The
    amount is always the stored order total in BRL; a divergent
    amount_cents from the client is ignored. There is no confirmed
    payments-table schema to record the attempt safely, so the attempt is
    bound to the order through provider metadata/external_reference.
    """
    # Mesmo token de acompanhamento do Pix: sem ele, ninguém cria
    # checkout para pedido alheio só com o id (BDD S5).
    _require_order_tracking_token(payload.order_id, request)
    db = get_admin_db()
    order = _fetch_order(db, payload.order_id)
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    if not _is_payable_order(order):
        raise HTTPException(status_code=409, detail="Order is not payable")
    require_restaurant_operating(db, str(order.get("restaurant_id") or ""))

    amount_cents = _order_total_cents(order)
    if payload.amount_cents is not None and payload.amount_cents != amount_cents:
        logger.warning(
            "Ignoring divergent client payment amount for order %s", payload.order_id
        )

    if payload.provider == "stripe":
        result = await create_stripe_checkout_session(
            amount_cents=amount_cents,
            order_id=payload.order_id,
            description=payload.description,
            customer_email=payload.customer_email,
        )
    else:  # mercadopago, enforced by the schema enum
        result = await create_mercadopago_payment(
            amount_cents=amount_cents,
            order_id=payload.order_id,
            description=payload.description,
            customer_email=payload.customer_email,
            customer_name=payload.customer_name,
        )

    if "error" in result:
        logger.warning("Payment provider failed for order %s", payload.order_id)
        raise HTTPException(status_code=502, detail="Payment provider unavailable")

    return {
        **result,
        "order_id": payload.order_id,
        "amount_cents": amount_cents,
        "currency": "BRL",
    }


# ==========================================
# PIX PAYMENTS (OC-04)
# ==========================================
# The order tracking token proves ownership of the order, just like
# GET /orders/{id}. Wrong/invalid tokens always get the same generic 401
# before any database access, so payment endpoints never reveal whether
# another order exists. The charge amount always comes from the stored
# order total; new request models reject any extra money fields.


def _pix_error_status(code: str) -> tuple[int, str]:
    if code == "order_not_found":
        return 404, "Order not found"
    if code == "order_not_payable":
        return 409, "Order is not payable"
    if code == "charge_in_progress":
        return 409, "Payment already in progress"
    if code == "charge_not_found":
        return 404, "Charge not found"
    if code == "charge_not_refundable":
        return 409, "Charge cannot be refunded"
    return 503, "Service unavailable"


@router.post("/payments/pix")
async def create_pix_payment(payload: PixChargeRequest, request: Request):
    """Create (or return the active) Pix charge for a stored order."""
    _require_order_tracking_token(payload.order_id, request)
    db = get_admin_db()
    order = _fetch_order(db, payload.order_id)
    if order:
        require_restaurant_operating(db, str(order.get("restaurant_id") or ""))
    try:
        return await pix_payments.create_pix_charge(
            db, payload.order_id, restaurant_id=payload.restaurant_id
        )
    except PixPaymentError as exc:
        status_code, detail = _pix_error_status(exc.code)
        if status_code >= 500:
            logger.error(
                "pix charge storage error order_id=%s reason=%s",
                payload.order_id,
                exc.code,
            )
        raise HTTPException(status_code=status_code, detail=detail) from None
    except PaymentProviderError as exc:
        logger.warning(
            "pix charge provider error order_id=%s reason=%s",
            payload.order_id,
            getattr(exc, "code", "provider_error"),
        )
        raise HTTPException(
            status_code=502, detail="Payment provider unavailable"
        ) from None
    except Exception as exc:
        logger.error(
            "pix charge unexpected error order_id=%s error=%s",
            payload.order_id,
            type(exc).__name__,
        )
        raise HTTPException(status_code=500, detail="Internal server error") from None


@router.get("/payments/pix/{order_id}")
async def get_pix_payment_status(order_id: str, request: Request):
    """Status fallback when the Pix webhook is delayed.

    Uses the same signed order tracking token as GET /orders/{id} and only
    returns fields of the order's charge (never customer/order data).
    """
    _require_order_tracking_token(order_id, request)
    db = get_admin_db()
    try:
        return await pix_payments.get_pix_status(db, order_id)
    except PixPaymentError as exc:
        status_code, detail = _pix_error_status(exc.code)
        raise HTTPException(status_code=status_code, detail=detail) from None
    except Exception as exc:
        logger.error(
            "pix status unexpected error order_id=%s error=%s",
            order_id,
            type(exc).__name__,
        )
        raise HTTPException(status_code=500, detail="Internal server error") from None


@router.post("/payments/pix/refund")
async def refund_pix_payment(
    payload: PixRefundRequest, authorization: str | None = Header(default=None)
):
    """Full, idempotent refund of a paid Pix charge (restaurant admin only)."""
    if not authorization:
        raise HTTPException(status_code=401, detail="Unauthorized")
    try:
        identity = await require_user(authorization)
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=401, detail="Unauthorized") from None
    if (
        not isinstance(identity, dict)
        or identity.get("role") != "admin"
        or not identity.get("restaurant_id")
    ):
        raise HTTPException(status_code=403, detail="Forbidden")

    db = get_admin_db()
    require_legal_consent(db, str(identity.get("id") or ""))
    try:
        return await pix_payments.refund_pix_charge(
            db,
            payload.charge_id,
            actor_restaurant_id=str(identity["restaurant_id"]),
            allow_any_restaurant=False,
        )
    except PixPaymentError as exc:
        status_code, detail = _pix_error_status(exc.code)
        raise HTTPException(status_code=status_code, detail=detail) from None
    except PaymentProviderError as exc:
        logger.warning(
            "pix refund provider error charge_id=%s reason=%s",
            payload.charge_id,
            getattr(exc, "code", "provider_error"),
        )
        raise HTTPException(
            status_code=502, detail="Payment provider unavailable"
        ) from None
    except Exception as exc:
        logger.error(
            "pix refund unexpected error charge_id=%s error=%s",
            payload.charge_id,
            type(exc).__name__,
        )
        raise HTTPException(status_code=500, detail="Internal server error") from None


# ==========================================
# PAYMENT WEBHOOKS
# ==========================================


async def _require_subscription_admin(authorization: str | None) -> dict:
    if not authorization:
        raise HTTPException(status_code=401, detail="Unauthorized")
    identity = await require_user(authorization)
    if identity.get("role") != "admin" or not identity.get("restaurant_id"):
        raise HTTPException(status_code=403, detail="Forbidden")
    return identity


def _subscription_http_error(exc: SubscriptionError) -> HTTPException:
    code = str(exc)
    status = {
        "plan_unavailable": 422,
        "payer_email_required": 422,
        "subscription_already_exists": 409,
        "subscription_not_found": 404,
        "subscription_state_conflict": 409,
        "stripe_not_configured": 503,
        "mercadopago_not_configured": 503,
        "plan_configuration_mismatch": 503,
        "plan_configuration_unavailable": 503,
    }.get(code, 503)
    return HTTPException(status_code=status, detail=code)


def _subscription_backend():
    """(nome, módulo, provider) do provedor da assinatura SaaS.

    Padrão Mercado Pago; ``SUBSCRIPTION_PROVIDER=stripe`` é a reversão.
    Os dois módulos expõem a mesma interface (plan_catalog,
    create_checkout, create_pix_checkout, change_plan,
    cancel_subscription), então o painel não muda de contrato.
    """
    name = mp_subscriptions.subscription_provider_name()
    if name == "stripe":
        import stripe_subscriptions as stripe_backend

        return name, stripe_backend, StripeSubscriptionProvider()
    return name, mp_subscriptions, mp_subscriptions.MercadoPagoSubscriptionProvider()


@router.get("/subscriptions/plans")
async def list_subscription_plans():
    """Public plan display data; provider plan ids stay on the server."""
    try:
        provider_name, backend, _provider = _subscription_backend()
    except SubscriptionError as exc:
        raise _subscription_http_error(exc) from None
    if provider_name == "stripe":
        recurring_methods = subscription_payment_methods()
        pix_mode = "automatic" if pix_automatico_enabled() else "monthly_one_time"
    else:
        # Checkout hospedado de Assinaturas (BR): cartão de crédito e
        # saldo em conta. Pix é mensal avulso; Pix Automático não é
        # oferecido em Assinaturas do Mercado Pago.
        recurring_methods = ["card", "account_money"]
        pix_mode = "monthly_one_time"
    return {
        "provider": provider_name,
        "plans": [
            {key: plan[key] for key in ("code", "name", "amount_cents", "currency")}
            for plan in backend.plan_catalog().values()
            if plan["active"]
        ],
        "recurring_payment_methods": recurring_methods,
        "pix": {
            "available": True,
            "recurring_automatic": pix_mode == "automatic",
            "mode": pix_mode,
        },
    }


@router.post("/subscriptions/checkout")
async def subscription_checkout(
    payload: SubscriptionCheckoutRequest,
    authorization: str | None = Header(default=None),
):
    identity = await _require_subscription_admin(authorization)
    require_legal_consent(get_admin_db(), str(identity.get("id") or ""))
    try:
        provider_name, backend, provider = _subscription_backend()
        if payload.payment_method == "boleto" and provider_name != "stripe":
            raise SubscriptionError("payment_method_unavailable")
        create = (
            backend.create_pix_checkout
            if payload.payment_method == "pix"
            and not (provider_name == "stripe" and pix_automatico_enabled())
            else backend.create_checkout
        )
        result = create(
            get_admin_db(), provider,
            restaurant_id=identity["restaurant_id"],
            email=identity.get("email"), plan_code=payload.plan_code,
            app_domain=APP_DOMAIN,
        )
        if not result.get("checkout_url") and not result.get("copy_paste_code"):
            raise SubscriptionError("subscription_checkout_failed")
        return {"provider": provider_name, **result}
    except SubscriptionError as exc:
        raise _subscription_http_error(exc) from None


@router.post("/subscriptions/change-plan")
async def subscription_change_plan(
    payload: SubscriptionPlanChangeRequest,
    authorization: str | None = Header(default=None),
):
    identity = await _require_subscription_admin(authorization)
    require_legal_consent(get_admin_db(), str(identity.get("id") or ""))
    try:
        _name, backend, provider = _subscription_backend()
        return backend.change_plan(
            get_admin_db(), provider,
            restaurant_id=identity["restaurant_id"], plan_code=payload.plan_code,
        )
    except SubscriptionError as exc:
        raise _subscription_http_error(exc) from None


@router.post("/subscriptions/cancel")
async def subscription_cancel(authorization: str | None = Header(default=None)):
    identity = await _require_subscription_admin(authorization)
    try:
        _name, backend, provider = _subscription_backend()
        return backend.cancel_subscription(
            get_admin_db(), provider,
            restaurant_id=identity["restaurant_id"],
        )
    except SubscriptionError as exc:
        raise _subscription_http_error(exc) from None


@router.get("/subscriptions/status")
async def subscription_status(authorization: str | None = Header(default=None)):
    identity = await _require_subscription_admin(authorization)
    db = get_admin_db()
    restaurant_id = identity["restaurant_id"]
    restaurant = (db.from_("restaurants")
                  .select("subscription_status, subscription_plan_code, subscription_past_due_since")
                  .eq("id", restaurant_id).limit(1).execute())
    # Colunas genéricas provider_* vêm da migration da troca para o
    # Mercado Pago; antes dela, cai para as colunas Stripe existentes
    # para o status não quebrar na janela de implantação.
    try:
        subscription = (db.from_("restaurant_subscriptions")
                        .select("provider, status, current_period_end, trial_end, cancel_at_period_end, cancellation_effective_at")
                        .eq("restaurant_id", restaurant_id).limit(1).execute())
        invoices = (db.from_("subscription_invoices")
                    .select("provider, provider_invoice_id, stripe_invoice_id, amount_due, amount_paid, currency, status, due_at, paid_at, hosted_invoice_url, period_start, period_end")
                    .eq("restaurant_id", restaurant_id)
                    .order("created_at", desc=True).limit(12).execute())
    except Exception:
        subscription = (db.from_("restaurant_subscriptions")
                        .select("status, current_period_end, trial_end, cancel_at_period_end, cancellation_effective_at")
                        .eq("restaurant_id", restaurant_id).limit(1).execute())
        invoices = (db.from_("subscription_invoices")
                    .select("stripe_invoice_id, amount_due, amount_paid, currency, status, due_at, paid_at, hosted_invoice_url, period_start, period_end")
                    .eq("restaurant_id", restaurant_id)
                    .order("created_at", desc=True).limit(12).execute())
    restaurant_row = (getattr(restaurant, "data", None) or [{}])[0]
    sub_row = (getattr(subscription, "data", None) or [{}])[0]
    invoice_rows = []
    for invoice in getattr(invoices, "data", None) or []:
        row = dict(invoice)
        # Compatibilidade com o painel atual, que usa stripe_invoice_id
        # como chave; o id genérico é provider_invoice_id.
        row["invoice_id"] = row.get("provider_invoice_id") or row.get("stripe_invoice_id")
        if not row.get("stripe_invoice_id"):
            row["stripe_invoice_id"] = row["invoice_id"]
        invoice_rows.append(row)
    return {
        "access_blocked": subscription_access_blocked(
            restaurant_row.get("subscription_status"),
            past_due_since=restaurant_row.get("subscription_past_due_since"),
            current_period_end=sub_row.get("current_period_end"),
        ),
        "provider": sub_row.get("provider"),
        "status": restaurant_row.get("subscription_status", "pending"),
        "plan_code": restaurant_row.get("subscription_plan_code"),
        "past_due_since": restaurant_row.get("subscription_past_due_since"),
        "current_period_end": sub_row.get("current_period_end"),
        "trial_end": sub_row.get("trial_end"),
        "cancel_at_period_end": sub_row.get("cancel_at_period_end", False),
        "cancellation_effective_at": sub_row.get("cancellation_effective_at"),
        "invoices": invoice_rows,
    }


@router.post("/webhook/stripe")
async def stripe_webhook(request: Request):
    """Handle Stripe payment webhook."""
    from payments import verify_stripe_webhook

    payload = await request.body()
    sig_header = request.headers.get("stripe-signature", "")

    event = await verify_stripe_webhook(payload, sig_header)
    if event is None:
        raise HTTPException(status_code=400, detail="Invalid signature")

    try:
        body = json.loads(payload)
    except Exception:
        logger.warning("Stripe webhook rejected: invalid JSON body")
        raise HTTPException(status_code=400, detail="Invalid webhook payload") from None

    db = get_admin_db()
    event_id = extract_event_id("stripe", event)
    event_type = event.get("type", "")
    registration = register_event(
        db,
        provider="stripe",
        event_type=extract_event_type("stripe", event),
        external_id=event_id,
        payload=body,
    )
    if registration.duplicate:
        return {"status": "duplicate"}

    _obj = (body.get("data") or {}).get("object") or {}
    subscription_checkout_event = (
        event_type == "checkout.session.completed"
        and _obj.get("mode") == "subscription"
    ) or (
        event_type in {
            "checkout.session.completed",
            "checkout.session.async_payment_succeeded",
            "checkout.session.async_payment_failed",
        }
        and (_obj.get("metadata") or {}).get("purpose") == "subscription_pix"
    ) or event_type == "mandate.updated"
    if (event_type.startswith("customer.subscription.")
            or event_type.startswith("invoice.") or subscription_checkout_event):
        subscription_result = process_subscription_webhook(db, body, registration)
        if subscription_result == "error":
            raise HTTPException(status_code=500, detail="Subscription event processing failed")
        if subscription_result != "not_subscription":
            return {"status": subscription_result}

    restaurant_id = None
    try:
        if event_type in ("payment_intent.succeeded", "checkout.session.completed"):
            obj = (event.get("data") or {}).get("object") or {}
            metadata = obj.get("metadata") or {}
            order_id = metadata.get("order_id")
            if event_type == "checkout.session.completed":
                # Only a session Stripe itself reports as paid can settle.
                if obj.get("payment_status") == "paid":
                    amount_cents = obj.get("amount_total")
                else:
                    order_id = None
                    amount_cents = None
            else:
                amount_cents = obj.get("amount_received", obj.get("amount"))
            if order_id:
                restaurant_id = _order_restaurant_id(db, order_id)
                outcome = _mark_order_paid_if_matches(
                    db, order_id, amount_cents, obj.get("currency")
                )
                if outcome == "paid":
                    logger.info("Payment succeeded for order %s", order_id)
                elif outcome != "already_paid":
                    # Valid signed event, wrong amount/currency/order: ack it
                    # so Stripe does not retry forever, but never mark paid.
                    logger.warning(
                        "Stripe payment not applied for order %s: %s", order_id, outcome
                    )

        mark_event_processed(db, registration, restaurant_id=restaurant_id)
        return {"status": "ok"}

    except Exception as e:
        mark_event_error(
            db, registration, type(e).__name__, restaurant_id=restaurant_id
        )
        logger.error("Error processing Stripe webhook: %s", type(e).__name__)
        raise HTTPException(status_code=500, detail="Internal server error") from None


@router.post("/webhook/mercadopago")
async def mercadopago_webhook(request: Request):
    """Handle a verified Mercado Pago webhook (Pix de pedido e assinatura)."""
    payload = await request.body()
    try:
        provider = payment_provider.get_payment_provider()
    except PaymentProviderError as exc:
        logger.error(
            "Mercado Pago webhook provider setup failed reason=%s",
            getattr(exc, "code", "provider_error"),
        )
        raise HTTPException(status_code=500, detail="Internal server error") from None

    try:
        event = await provider.interpret_webhook(
            payload,
            request.headers,
            data_id_query=request.query_params.get("data.id"),
        )
    except PaymentProviderInvalidPayload:
        logger.warning("Mercado Pago webhook rejected: invalid JSON body")
        raise HTTPException(status_code=400, detail="Invalid JSON body") from None
    except Exception as exc:
        logger.warning(
            "Mercado Pago webhook verification failed error=%s",
            type(exc).__name__,
        )
        raise HTTPException(status_code=400, detail="Invalid signature") from None
    if event is None:
        logger.warning("Mercado Pago webhook rejected: invalid signature")
        raise HTTPException(status_code=400, detail="Invalid signature")

    body = event.payload
    db = get_admin_db()
    external_id = event.event_id or extract_event_id("mercado_pago", body)
    event_type = event.event_type or extract_event_type("mercado_pago", body)
    registration = register_event(
        db,
        provider="mercado_pago",
        event_type=event_type,
        external_id=external_id,
        payload=body,
    )
    if registration.duplicate:
        return {"status": "duplicate"}

    restaurant_id = None
    try:
        # Assinatura SaaS no mesmo webhook: tópicos de preapproval e
        # fatura recorrente não são Pix de pedido. O recurso é relido
        # na API do Mercado Pago dentro do adaptador.
        topic = str(body.get("type") or body.get("topic") or "").strip().lower()
        if topic in {"subscription_preapproval", "subscription_authorized_payment"}:
            result, restaurant_id = mp_subscriptions.process_webhook(
                db,
                mp_subscriptions.MercadoPagoSubscriptionProvider(),
                topic=topic,
                resource_id=event.resource_id,
                registration=registration,
            )
            if result == "error":
                raise HTTPException(
                    status_code=500, detail="Subscription event processing failed"
                )
            return {"status": result}
        outcome = await pix_payments.process_payment_webhook(db, provider, event)
        restaurant_id = outcome.restaurant_id
        if (
            outcome.kind == "ignored"
            and outcome.reason in {
                "order_not_found", "order_reference_missing", "payment_not_approved",
            }
            and mp_subscriptions.configured()
        ):
            # Pode ser o Pix mensal avulso da assinatura (external_
            # reference próprio), que não é cobrança de pedido.
            result, sub_restaurant_id = mp_subscriptions.process_webhook(
                db,
                mp_subscriptions.MercadoPagoSubscriptionProvider(),
                topic="payment",
                resource_id=event.resource_id,
                registration=registration,
            )
            if result == "error":
                raise HTTPException(
                    status_code=500, detail="Subscription event processing failed"
                )
            if result != "not_subscription":
                return {"status": result}
        if outcome.kind == "ignored":
            mark_event_ignored(
                db,
                registration,
                restaurant_id=restaurant_id,
                reason=outcome.reason or "ignored",
            )
            return {"status": "ignored"}
        mark_event_processed(db, registration, restaurant_id=restaurant_id)
        return {"status": "ok"}
    except PaymentProviderError as exc:
        mark_event_error(
            db, registration, exc.code, restaurant_id=restaurant_id
        )
        logger.error("Error processing Mercado Pago webhook: %s", exc.code)
        raise HTTPException(status_code=500, detail="Internal server error") from None
    except Exception as exc:
        mark_event_error(
            db, registration, type(exc).__name__, restaurant_id=restaurant_id
        )
        logger.error("Error processing Mercado Pago webhook: %s", type(exc).__name__)
        raise HTTPException(status_code=500, detail="Internal server error") from None
