"""Regras de operação do restaurante (BDD 22/12/2026: S3, S8 e horário).

- S8: restaurante suspenso/cancelado, ou inadimplente além da tolerância
  (7 dias por padrão, inclusive Pix mensal avulso vencido), não opera:
  catálogo, pedido, cupom, checkout de pagamento, aparência (escrita),
  iFood (comandos/polling) e lembrete de carrinho respondem 402.
  Login, /auth/me, consentimento, status e checkout da assinatura
  continuam abertos — é por eles que o restaurante paga e reativa.
- S3: operar (escritas autenticadas) exige consentimento de termos e
  privacidade gravado em legal_consents; sem ele, 403 consent_required
  com os documentos faltantes, para o painel gravar e repetir.
- Horário: config_json.business_hours (ou opening_hours) no formato
  {"mon": {"open": "18:00", "close": "23:00"}, ...} é o contrato que o
  painel/cardápio já conhecem. Com horário estruturado, pedido fora do
  horário é recusado (409 restaurant_closed) e o catálogo expõe
  opening_hours + is_open. Sem horário estruturado, nada muda: loja
  sem horário configurado não pode travar por adivinhação.
"""

from __future__ import annotations

import logging
import os
from datetime import UTC, datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import HTTPException

from stripe_subscriptions import access_blocked

logger = logging.getLogger(__name__)

LEGAL_DOCUMENTS = ("terms", "privacy")
# String, igual ao 402 que catálogo/pedido já devolviam: o cardápio
# exibe detail direto e objeto viraria "[object Object]" na tela.
SUSPENDED_DETAIL = "Restaurant subscription suspended"


def _rows(result) -> list[dict]:
    data = getattr(result, "data", None) or []
    return [r for r in data if isinstance(r, dict)]


def subscription_period_end(db, restaurant_id: str):
    """Fim do período pago (Pix avulso); None se indisponível."""
    try:
        result = (
            db.from_("restaurant_subscriptions")
            .select("current_period_end")
            .eq("restaurant_id", restaurant_id)
            .limit(1)
            .execute()
        )
        rows = _rows(result)
    except Exception:
        return None
    return rows[0].get("current_period_end") if rows else None


def restaurant_blocked(db, restaurant: dict) -> bool:
    """S8 completo: status + tolerância + Pix vencido além da tolerância."""
    return access_blocked(
        restaurant.get("subscription_status"),
        past_due_since=restaurant.get("subscription_past_due_since"),
        current_period_end=(
            restaurant.get("current_period_end")
            or subscription_period_end(db, str(restaurant.get("id")))
        ),
    )


def require_restaurant_operating(db, restaurant_id: str) -> None:
    """402 se o restaurante está suspenso além da tolerância (S8).

    Falha de leitura do status não trava a operação (mesmo critério da
    aparência): quem decide suspensão é o dado gravado, não um erro de
    rede virando bloqueio de loja pagante.
    """
    try:
        result = (
            db.from_("restaurants")
            .select("id,subscription_status,subscription_past_due_since")
            .eq("id", restaurant_id)
            .limit(1)
            .execute()
        )
        rows = _rows(result)
    except Exception:
        logger.warning("subscription status lookup failed")
        return
    if rows and restaurant_blocked(db, rows[0]):
        raise HTTPException(status_code=402, detail=SUSPENDED_DETAIL)


def require_legal_consent(db, user_id: str) -> None:
    """S3: sem consentimento de termos+privacidade, não opera.

    Versão exigida só quando LEGAL_CONSENT_VERSION está configurada;
    sem ela, qualquer versão gravada dos dois documentos libera (o
    painel grava no primeiro login). Tabela indisponível falha
    fechado com 503, igual ao registro de consentimento.
    """
    try:
        result = (
            db.from_("legal_consents")
            .select("document_type,document_version")
            .eq("user_id", user_id)
            .execute()
        )
        rows = _rows(result)
    except Exception:
        raise HTTPException(
            status_code=503,
            detail={"code": "consent_unavailable", "message": "Consent unavailable"},
        ) from None
    required_version = os.environ.get("LEGAL_CONSENT_VERSION", "").strip()
    recorded = {
        row.get("document_type")
        for row in rows
        if not required_version
        or str(row.get("document_version") or "") == required_version
    }
    missing = [doc for doc in LEGAL_DOCUMENTS if doc not in recorded]
    if missing:
        raise HTTPException(
            status_code=403,
            detail={
                "code": "consent_required",
                "message": "Aceite os Termos de Uso e a Política de Privacidade para continuar.",
                "missing": missing,
            },
        )


# ---------------------------------------------------------------- horário

_DAY_KEYS = {
    0: ("mon", "monday", "seg", "segunda"),
    1: ("tue", "tuesday", "ter", "terca", "terça"),
    2: ("wed", "wednesday", "qua", "quarta"),
    3: ("thu", "thursday", "qui", "quinta"),
    4: ("fri", "friday", "sex", "sexta"),
    5: ("sat", "saturday", "sab", "sábado", "sabado"),
    6: ("sun", "sunday", "dom", "domingo"),
}


def opening_hours(config: dict | None) -> dict | None:
    """Horário estruturado do config_json, ou None se não configurado."""
    if not isinstance(config, dict):
        return None
    for key in ("business_hours", "opening_hours"):
        value = config.get(key)
        if isinstance(value, dict) and value:
            return value
    return None


def _minutes(value) -> int | None:
    if not isinstance(value, str):
        return None
    parts = value.strip().split(":")
    if len(parts) < 2:
        return None
    try:
        hour, minute = int(parts[0]), int(parts[1])
    except ValueError:
        return None
    if not (0 <= hour <= 24 and 0 <= minute <= 59):
        return None
    return hour * 60 + minute


def _day_window(hours: dict, weekday: int) -> tuple[int, int] | None | str:
    """(abre, fecha) em minutos, "closed" fechado, None sem dado válido."""
    entry = None
    for key in _DAY_KEYS[weekday]:
        if key in hours:
            entry = hours[key]
            break
    if entry is None:
        return "closed" if hours else None
    if entry is False or entry == "closed":
        return "closed"
    if not isinstance(entry, dict):
        return None
    if entry.get("closed") is True or entry.get("open") in (None, "", "closed"):
        return "closed"
    open_min = _minutes(entry.get("open"))
    close_min = _minutes(entry.get("close"))
    if open_min is None or close_min is None:
        return None
    return open_min, close_min


def is_open_now(config: dict | None, *, now: datetime | None = None) -> bool | None:
    """True/False com horário estruturado; None sem horário (não bloqueia).

    Fuso: config_json.timezone, padrão America/Sao_Paulo. Fecha depois
    da meia-noite (close <= open) vale para a madrugada do dia seguinte.
    """
    hours = opening_hours(config)
    if not hours:
        return None
    tz_name = str((config or {}).get("timezone") or "America/Sao_Paulo")
    try:
        tz = ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError):
        tz = ZoneInfo("America/Sao_Paulo")
    moment = (now or datetime.now(UTC)).astimezone(tz)
    current = moment.hour * 60 + moment.minute

    today = _day_window(hours, moment.weekday())
    if isinstance(today, tuple):
        open_min, close_min = today
        if close_min > open_min and open_min <= current < close_min:
            return True
        if close_min <= open_min and current >= open_min:
            return True
    yesterday = _day_window(hours, (moment.weekday() - 1) % 7)
    if isinstance(yesterday, tuple):
        open_min, close_min = yesterday
        if close_min <= open_min and current < close_min:
            return True
    if today is None and yesterday is None:
        return None
    return False


def require_open_for_order(config: dict | None) -> None:
    if is_open_now(config) is False:
        raise HTTPException(
            status_code=409,
            detail="Restaurante fechado neste horário; tente no horário de funcionamento.",
        )
