"""Aparência por canal: layouts, temas e cores da marca do restaurante.

Decisão do André (21/12/2026): toda configuração de cores, temas e
layouts do cardápio digital e do totem é feita no painel
(app-appetito-frontend) ou pelo desktop, que exibe o painel. Cardápio e
totem só leem e aplicam a configuração salva aqui no núcleo, que é a
única porta para o Supabase.

Contrato consumido por painel, cardápio e totem:
  GET  /appearance                 (admin) -> configuração dos 3 canais
  PUT  /appearance/{channel}       (admin) -> salva um canal
  POST /appearance/apply-all       (admin) -> layout p/ cardápio+totem,
                                              tema+cores p/ os três canais
                                              (aplicação mantém o layout
                                              de painel dela)
  GET  /public/appearance/{slug}   (público, só campos visuais)

Requer a migration 20261222000000_create_restaurant_appearance.sql,
escrita e NÃO aplicada (aprovação separada). Enquanto a tabela não
existir, a leitura devolve o padrão com persisted=false e a escrita
falha fechada com 503 genérico, sem fingir salvamento.
"""

import logging
import re
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator

from auth_router import require_user
from database import get_admin_db

logger = logging.getLogger(__name__)

appearance_router = APIRouter(tags=["appearance"])

CHANNELS = ("cardapio", "aplicacao", "totem")
SHOWCASE_LAYOUTS = tuple(f"layout-{i:02d}" for i in range(1, 11))
PANEL_LAYOUTS = ("painel-lateral", "painel-topo", "painel-compacto")
LAYOUTS_BY_CHANNEL = {
    "cardapio": SHOWCASE_LAYOUTS,
    "totem": SHOWCASE_LAYOUTS,
    "aplicacao": PANEL_LAYOUTS,
}
THEMES = (
    "claro",
    "preto-laranja",
    "azul-marca",
    "sorveteria",
    "lista-pratica",
    "preto-premium",
    "brasa",
    "promocoes",
    "chef",
    "monte-seu-prato",
)
CUSTOM_COLOR_FIELDS = (
    "primary_color",
    "background_color",
    "surface_color",
    "text_color",
    "header_color",
    "accent_color",
)
DEFAULTS = {
    "cardapio": {"layout": "layout-01", "theme": "claro", "custom": None},
    "aplicacao": {"layout": "painel-lateral", "theme": "claro", "custom": None},
    "totem": {"layout": "layout-01", "theme": "claro", "custom": None},
}
HEX_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,99}$")


class CustomColors(BaseModel):
    """Cores por componente nas cores da marca; tema é o ponto de partida."""

    model_config = ConfigDict(extra="forbid")

    primary_color: str | None = None
    background_color: str | None = None
    surface_color: str | None = None
    text_color: str | None = None
    header_color: str | None = None
    accent_color: str | None = None

    @field_validator(*CUSTOM_COLOR_FIELDS)
    @classmethod
    def _hex(cls, value):
        if value is None:
            return None
        if not isinstance(value, str) or not HEX_RE.match(value.strip()):
            raise ValueError("color must be #RRGGBB")
        return value.strip().lower()

    def cleaned(self) -> dict | None:
        out = {f: getattr(self, f) for f in CUSTOM_COLOR_FIELDS if getattr(self, f)}
        return out or None


class ChannelPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    layout: str = Field(min_length=1, max_length=32)
    theme: str = Field(min_length=1, max_length=32)
    custom: CustomColors | None = None


def _unavailable() -> HTTPException:
    return HTTPException(
        status_code=503,
        detail={"code": "appearance_unavailable", "message": "Appearance unavailable"},
    )


def _require_admin(identity: dict) -> str:
    restaurant_id = identity.get("restaurant_id")
    if identity.get("role") != "admin" or not restaurant_id:
        raise HTTPException(status_code=403, detail="Forbidden")
    return str(restaurant_id)


def _require_not_suspended(restaurant_id: str) -> None:
    """S8: escrita bloqueada p/ suspenso; leitura continua aberta."""
    try:
        result = (
            get_admin_db()
            .from_("restaurants")
            .select("subscription_status,subscription_past_due_since")
            .eq("id", restaurant_id)
            .limit(1)
            .execute()
        )
        rows = result.data or []
    except Exception:
        return  # leitura de status indisponível não trava a tela
    if rows:
        from stripe_subscriptions import access_blocked

        if access_blocked(
            rows[0].get("subscription_status"),
            past_due_since=rows[0].get("subscription_past_due_since"),
        ):
            raise HTTPException(
                status_code=402, detail="Restaurant subscription suspended"
            )


def _validate(channel: str, payload: ChannelPayload) -> dict:
    if payload.layout not in LAYOUTS_BY_CHANNEL[channel]:
        raise HTTPException(status_code=422, detail="Invalid layout for channel")
    if payload.theme not in THEMES:
        raise HTTPException(status_code=422, detail="Invalid theme")
    return {
        "layout": payload.layout,
        "theme": payload.theme,
        "custom": payload.custom.cleaned() if payload.custom else None,
    }


def _sanitize_row(channel: str, row: dict | None) -> dict:
    """Linha salva inválida cai no padrão campo a campo, nunca quebra."""
    default = DEFAULTS[channel]
    if not row:
        return dict(default)
    layout = row.get("layout_id") or row.get("layout")
    theme = row.get("theme_id") or row.get("theme")
    custom = row.get("custom") if isinstance(row.get("custom"), dict) else None
    cleaned = None
    if custom:
        cleaned = {
            f: custom[f].strip().lower()
            for f in CUSTOM_COLOR_FIELDS
            if isinstance(custom.get(f), str) and HEX_RE.match(custom[f].strip())
        } or None
    return {
        "layout": layout if layout in LAYOUTS_BY_CHANNEL[channel] else default["layout"],
        "theme": theme if theme in THEMES else default["theme"],
        "custom": cleaned,
    }


def _load_channels(restaurant_id: str) -> tuple[dict, bool]:
    """(canais, persisted). Tabela ausente -> padrão, persisted=False."""
    try:
        result = (
            get_admin_db()
            .from_("restaurant_appearance")
            .select("channel,layout_id,theme_id,custom")
            .eq("restaurant_id", restaurant_id)
            .execute()
        )
        rows = result.data or []
    except Exception as exc:
        logger.warning("appearance load failed error=%s", type(exc).__name__)
        return {c: dict(DEFAULTS[c]) for c in CHANNELS}, False
    by_channel = {r.get("channel"): r for r in rows if isinstance(r, dict)}
    channels = {c: _sanitize_row(c, by_channel.get(c)) for c in CHANNELS}
    return channels, bool(by_channel)


def _config(channels: dict, persisted: bool) -> dict:
    return {"version": 1, "persisted": persisted, "channels": channels}


def _upsert(restaurant_id: str, user_id: str, rows: list[dict]) -> None:
    payload = [
        {
            "restaurant_id": restaurant_id,
            "channel": row["channel"],
            "layout_id": row["layout"],
            "theme_id": row["theme"],
            "custom": row["custom"] or {},
            "updated_by": user_id,
        }
        for row in rows
    ]
    try:
        (
            get_admin_db()
            .from_("restaurant_appearance")
            .upsert(payload, on_conflict="restaurant_id,channel")
            .execute()
        )
    except Exception as exc:
        logger.warning("appearance save failed error=%s", type(exc).__name__)
        raise _unavailable() from None


@appearance_router.get("/appearance")
async def get_appearance(identity: dict = Depends(require_user)):
    restaurant_id = _require_admin(identity)
    channels, persisted = _load_channels(restaurant_id)
    return _config(channels, persisted)


@appearance_router.put("/appearance/{channel}")
async def put_appearance(
    channel: Literal["cardapio", "aplicacao", "totem"],
    payload: ChannelPayload,
    identity: dict = Depends(require_user),
):
    restaurant_id = _require_admin(identity)
    _require_not_suspended(restaurant_id)
    value = _validate(channel, payload)
    _upsert(restaurant_id, identity["id"], [{"channel": channel, **value}])
    channels, _ = _load_channels(restaurant_id)
    channels[channel] = value
    return _config(channels, True)


@appearance_router.post("/appearance/apply-all")
async def apply_all(
    payload: ChannelPayload,
    identity: dict = Depends(require_user),
):
    """Layout de vitrine p/ cardápio+totem; tema+cores p/ os três canais."""
    restaurant_id = _require_admin(identity)
    _require_not_suspended(restaurant_id)
    showcase = _validate("cardapio", payload)
    channels, _ = _load_channels(restaurant_id)
    rows = [
        {"channel": "cardapio", **showcase},
        {"channel": "totem", **showcase},
        {
            "channel": "aplicacao",
            "layout": channels["aplicacao"]["layout"],
            "theme": showcase["theme"],
            "custom": showcase["custom"],
        },
    ]
    _upsert(restaurant_id, identity["id"], rows)
    for row in rows:
        channels[row["channel"]] = {
            "layout": row["layout"],
            "theme": row["theme"],
            "custom": row["custom"],
        }
    return _config(channels, True)


@appearance_router.get("/public/appearance/{slug}")
async def public_appearance(slug: str):
    """Leitura pública mínima p/ cardápio e totem renderizarem o visual."""
    slug = slug.strip().lower()
    if not SLUG_RE.match(slug):
        raise HTTPException(status_code=404, detail="Not found")
    try:
        result = (
            get_admin_db()
            .from_("restaurants")
            .select("id,name,slug")
            .eq("slug", slug)
            .is_("deleted_at", "null")
            .limit(1)
            .execute()
        )
        rows = result.data or []
    except Exception as exc:
        logger.warning("public appearance lookup failed error=%s", type(exc).__name__)
        raise _unavailable() from None
    if not rows:
        raise HTTPException(status_code=404, detail="Not found")
    restaurant = rows[0]
    channels, persisted = _load_channels(str(restaurant["id"]))
    return {
        "version": 1,
        "persisted": persisted,
        "restaurant": {"name": restaurant.get("name"), "slug": restaurant.get("slug")},
        "channels": channels,
    }
