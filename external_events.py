"""Camada unica de registro de eventos externos recebidos (OC-03).

Toda integracao externa (Pix, Mercado Pago, Stripe, fiscal, iFood, WhatsApp,
Meta e Telegram) registra o evento bruto em ``public.external_events`` antes
de processar. O indice unico ``(provedor, identificador_externo)`` garante a
idempotencia no banco.

A tabela e criada pela migration ``20261216120000_create_external_events.sql``
e somente o nucleo (service_role) acessa. Se a migration ainda nao foi
aplicada, as funcoes abaixo registram o problema em log estruturado (tipo da
excecao, provedor e identificador do evento -- nunca o payload) e devolvem
indisponibilidade para que o webhook siga a regra de negocio sem cair.
"""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

logger = logging.getLogger(__name__)

TABLE = "external_events"

PROVIDERS: tuple[str, ...] = (
    "pix",
    "mercado_pago",
    "stripe",
    "fiscal",
    "ifood",
    "whatsapp",
    "meta",
    "telegram",
    "ubereats",
)

STATUS_RECEIVED = "recebido"
STATUS_PROCESSED = "processado"
STATUS_ERROR = "erro"
STATUS_IGNORED = "ignorado"
STATUSES: tuple[str, ...] = (
    STATUS_RECEIVED,
    STATUS_PROCESSED,
    STATUS_ERROR,
    STATUS_IGNORED,
)

_PROVIDER_ALIASES = {
    "mercadopago": "mercado_pago",
    "mercado-pago": "mercado_pago",
    "facebook": "meta",
    "instagram": "meta",
}

# Colunas seguras para leitura/health: payload bruto nunca e projetado.
_SAFE_COLUMNS = (
    "id,provedor,tipo_evento,identificador_externo,restaurant_id,"
    "status,mensagem_erro,tentativas,recebido_em,processado_em,atualizado_em"
)

_MAX_EXTERNAL_ID_LENGTH = 512
_MAX_EVENT_TYPE_LENGTH = 120
_MAX_ERROR_LENGTH = 200
# Evento preso em ``recebido`` por mais que isso pode ser reprocessado na
# proxima entrega (o processo anterior provavelmente morreu no meio).
_RETRY_AFTER_STALE = timedelta(minutes=5)


@dataclass(frozen=True)
class EventRegistration:
    """Resultado do registro de um evento externo.

    ``retry_claimed`` indica que a linha existente em ``erro``/``recebido``
    antigo foi reivindicada por esta entrega; ``tentativas`` ja inclui esta
    tentativa nesse caso.
    """

    event_id: str | None
    external_id: str
    provider: str
    duplicate: bool
    available: bool
    tentativas: int = 0
    retry_claimed: bool = False


def normalize_provider(provider: str) -> str:
    """Canonicaliza o nome do provedor (aliases legados incluidos)."""
    key = (provider or "").strip().lower()
    return _PROVIDER_ALIASES.get(key, key)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _fallback_external_id(payload: Any) -> str:
    """Identificador estavel derivado do conteudo quando o provedor nao envia id."""
    if isinstance(payload, (bytes, bytearray)):
        digest = hashlib.sha256(bytes(payload)).hexdigest()
    else:
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    return f"sha256:{digest}"


def _safe_payload(payload: Any) -> Any:
    """Garante que o payload bruto seja JSON; binario invalido vira so o hash."""
    if isinstance(payload, (bytes, bytearray)):
        try:
            return json.loads(bytes(payload).decode("utf-8"))
        except (UnicodeDecodeError, ValueError, TypeError):
            return {"_payload_sha256": hashlib.sha256(bytes(payload)).hexdigest()}
    try:
        json.dumps(payload)
    except (TypeError, ValueError):
        return {"_payload_type": type(payload).__name__}
    return payload


def _summarize_error(error: Any) -> str:
    """Resume o erro sem copiar mensagem potencialmente sensivel."""
    if isinstance(error, BaseException):
        return type(error).__name__[: _MAX_ERROR_LENGTH]
    text = str(error or "").strip()
    return text[:_MAX_ERROR_LENGTH] or "ProcessingError"


def _row_id(row: dict | None) -> str | None:
    if not row or row.get("id") is None:
        return None
    return str(row["id"])


def _select_by_external_id(db, provider: str, external_id: str) -> dict | None:
    resp = (
        db.from_(TABLE)
        .select(_SAFE_COLUMNS)
        .eq("provedor", provider)
        .eq("identificador_externo", external_id)
        .limit(1)
        .execute()
    )
    rows = getattr(resp, "data", None) or []
    return rows[0] if rows else None


def _duplicate_registration(
    provider: str, external: str, row: dict | None
) -> EventRegistration:
    return EventRegistration(
        event_id=_row_id(row),
        external_id=external,
        provider=provider,
        duplicate=True,
        available=True,
        tentativas=int((row or {}).get("tentativas") or 0),
    )


def _claim_retry(
    db,
    existing: dict,
    *,
    provider: str,
    external: str,
    event_type: str,
    payload: Any,
) -> EventRegistration:
    """Reivindica de forma condicional um evento em ``erro`` ou ``recebido`` antigo.

    A atualizacao so afeta a linha se o status ainda for o esperado (e, no
    caso de ``recebido``, se ``recebido_em`` for anterior ao corte de 5 min).
    Se outra entrega ganhou a corrida, nenhuma linha e afetada e respondemos
    duplicidade sem reprocessar.
    """
    event_id = _row_id(existing)
    status = existing.get("status")
    if not event_id or status not in (STATUS_ERROR, STATUS_RECEIVED):
        return _duplicate_registration(provider, external, existing)

    previous_attempts = int(existing.get("tentativas") or 0)
    now_dt = datetime.now(timezone.utc)
    now = now_dt.isoformat()
    data = {
        "status": STATUS_RECEIVED,
        "tentativas": previous_attempts + 1,
        "mensagem_erro": None,
        "processado_em": None,
        "atualizado_em": now,
        "recebido_em": now,
        "payload": _safe_payload(payload),
        "tipo_evento": event_type,
    }

    try:
        query = db.from_(TABLE).update(data).eq("id", event_id).eq("status", status)
        if status == STATUS_RECEIVED:
            cutoff = (now_dt - _RETRY_AFTER_STALE).isoformat()
            query = query.lt("recebido_em", cutoff)
        resp = query.select(_SAFE_COLUMNS).execute()
    except Exception as exc:
        # Sem conseguir reivindicar com seguranca, nao reprocessa em paralelo.
        logger.warning(
            "external_events retry claim failed provider=%s event=%s error=%s",
            provider,
            external,
            type(exc).__name__,
        )
        return EventRegistration(
            event_id=event_id,
            external_id=external,
            provider=provider,
            duplicate=True,
            available=False,
            tentativas=previous_attempts,
        )

    rows = getattr(resp, "data", None) or []
    if not rows:
        logger.info(
            "external_events retry not claimed provider=%s event=%s status=%s",
            provider,
            external,
            status,
        )
        return EventRegistration(
            event_id=event_id,
            external_id=external,
            provider=provider,
            duplicate=True,
            available=True,
            tentativas=previous_attempts,
        )

    updated = rows[0]
    tentativas = int(updated.get("tentativas") or previous_attempts + 1)
    logger.info(
        "external_events retry claimed provider=%s event=%s previous_status=%s "
        "tentativas=%s",
        provider,
        external,
        status,
        tentativas,
    )
    return EventRegistration(
        event_id=event_id,
        external_id=external,
        provider=provider,
        duplicate=False,
        available=True,
        tentativas=tentativas,
        retry_claimed=True,
    )


def register_event(
    db,
    *,
    provider: str,
    event_type: str = "",
    external_id: str | None = None,
    payload: Any,
    restaurant_id: str | None = None,
) -> EventRegistration:
    """Registra o evento bruto como ``recebido`` ou detecta duplicidade.

    Deve ser chamada depois da validacao de assinatura/token. Se a insercao
    violar o indice unico, a linha existente decide:
    - ``processado``/``ignorado``: duplicidade, nao reprocessa;
    - ``erro``: reprocessa (volta a ``recebido``, incrementa ``tentativas``);
    - ``recebido`` com mais de 5 minutos: reprocessa;
    - ``recebido`` recente: duplicidade, para nao processar em paralelo.

    Se a tabela nao existir (ou o banco falhar), loga o tipo do erro e o id do
    evento, e devolve ``available=False`` para o webhook continuar sem derrubar
    a integracao.
    """
    provider = normalize_provider(provider)
    external = str(external_id or "").strip() or _fallback_external_id(payload)
    external = external[:_MAX_EXTERNAL_ID_LENGTH]
    event_type = (event_type or "")[:_MAX_EVENT_TYPE_LENGTH]

    now = _utc_now()
    row = {
        "provedor": provider,
        "tipo_evento": event_type,
        "identificador_externo": external,
        "restaurant_id": restaurant_id,
        "payload": _safe_payload(payload),
        "status": STATUS_RECEIVED,
        "mensagem_erro": None,
        "tentativas": 0,
        "recebido_em": now,
        "processado_em": None,
        "criado_em": now,
        "atualizado_em": now,
    }

    try:
        resp = db.from_(TABLE).insert(row).execute()
        rows = getattr(resp, "data", None) or []
        created = rows[0] if rows else _select_by_external_id(db, provider, external)
        if not created:
            logger.warning(
                "external_events insert returned no row provider=%s event=%s",
                provider,
                external,
            )
            return EventRegistration(None, external, provider, False, False)
        return EventRegistration(
            event_id=_row_id(created),
            external_id=external,
            provider=provider,
            duplicate=False,
            available=True,
            tentativas=int(created.get("tentativas") or 0),
        )
    except Exception as insert_exc:
        # Pode ser violacao de unicidade (repeticao) ou tabela indisponivel.
        try:
            existing = _select_by_external_id(db, provider, external)
        except Exception as lookup_exc:
            logger.warning(
                "external_events unavailable provider=%s event=%s "
                "insert_error=%s lookup_error=%s",
                provider,
                external,
                type(insert_exc).__name__,
                type(lookup_exc).__name__,
            )
            return EventRegistration(None, external, provider, False, False)

        if not existing:
            logger.warning(
                "external_events unavailable provider=%s event=%s error=%s",
                provider,
                external,
                type(insert_exc).__name__,
            )
            return EventRegistration(None, external, provider, False, False)

        status = existing.get("status")
        if status in (STATUS_PROCESSED, STATUS_IGNORED):
            logger.info(
                "external_events duplicate provider=%s event=%s status=%s",
                provider,
                external,
                status,
            )
            return _duplicate_registration(provider, external, existing)

        if status in (STATUS_ERROR, STATUS_RECEIVED):
            return _claim_retry(
                db,
                existing,
                provider=provider,
                external=external,
                event_type=event_type,
                payload=payload,
            )

        # Status desconhecido: por seguranca nao reprocessa.
        logger.warning(
            "external_events unknown status provider=%s event=%s status=%s",
            provider,
            external,
            status,
        )
        return _duplicate_registration(provider, external, existing)


def _update_event(
    db, registration: EventRegistration, data: dict, action: str
) -> bool:
    if not registration.available or not registration.event_id:
        return False
    try:
        db.from_(TABLE).update(data).eq("id", registration.event_id).execute()
        return True
    except Exception as exc:
        logger.warning(
            "external_events %s failed provider=%s event=%s error=%s",
            action,
            registration.provider,
            registration.external_id,
            type(exc).__name__,
        )
        return False


def mark_processed(
    db, registration: EventRegistration, *, restaurant_id: str | None = None
) -> bool:
    """Marca o evento como processado (idempotente no banco)."""
    now = _utc_now()
    data: dict[str, Any] = {
        "status": STATUS_PROCESSED,
        "mensagem_erro": None,
        "processado_em": now,
        "atualizado_em": now,
    }
    if restaurant_id is not None:
        data["restaurant_id"] = restaurant_id
    return _update_event(db, registration, data, "mark_processed")


def mark_error(
    db,
    registration: EventRegistration,
    error: Any,
    *,
    restaurant_id: str | None = None,
) -> bool:
    """Marca o evento como erro guardando apenas o tipo/resumo, sem payload."""
    now = _utc_now()
    attempts = int(registration.tentativas or 0)
    if not registration.retry_claimed:
        # A reivindicacao de retry ja incrementou ``tentativas`` no banco.
        attempts += 1
    data: dict[str, Any] = {
        "status": STATUS_ERROR,
        "mensagem_erro": _summarize_error(error),
        "tentativas": attempts,
        "processado_em": now,
        "atualizado_em": now,
    }
    if restaurant_id is not None:
        data["restaurant_id"] = restaurant_id
    return _update_event(db, registration, data, "mark_error")


def mark_ignored(
    db,
    registration: EventRegistration,
    *,
    restaurant_id: str | None = None,
    reason: str | None = None,
) -> bool:
    """Marca o evento como ignorado (regra de negocio decidiu nao processar).

    ``reason`` e um codigo curto e seguro (ex.: ``amount_mismatch``) guardado
    em ``mensagem_erro`` para auditoria; nunca recebe payload nem valor
    sensivel.
    """
    now = _utc_now()
    data: dict[str, Any] = {
        "status": STATUS_IGNORED,
        "mensagem_erro": _summarize_error(reason) if reason else None,
        "processado_em": now,
        "atualizado_em": now,
    }
    if restaurant_id is not None:
        data["restaurant_id"] = restaurant_id
    return _update_event(db, registration, data, "mark_ignored")


def _public_event(row: dict) -> dict:
    """Projeta um evento sem payload bruto."""
    return {
        "evento_id": row.get("id"),
        "tipo_evento": row.get("tipo_evento"),
        "identificador_externo": row.get("identificador_externo"),
        "restaurant_id": row.get("restaurant_id"),
        "status": row.get("status"),
        "mensagem_erro": row.get("mensagem_erro"),
        "tentativas": row.get("tentativas"),
        "recebido_em": row.get("recebido_em"),
        "processado_em": row.get("processado_em"),
        "atualizado_em": row.get("atualizado_em"),
    }


def _latest_event(
    db,
    provider: str,
    *,
    status: str | None = None,
    restaurant_id: str | None = None,
) -> dict | None:
    query = db.from_(TABLE).select(_SAFE_COLUMNS).eq("provedor", provider)
    if status is not None:
        query = query.eq("status", status)
    if restaurant_id is not None:
        query = query.eq("restaurant_id", restaurant_id)
    resp = query.order("recebido_em", desc=True).limit(1).execute()
    rows = getattr(resp, "data", None) or []
    return _public_event(rows[0]) if rows else None


def last_event(db, provider: str, *, restaurant_id: str | None = None) -> dict | None:
    """Ultimo evento recebido do provedor (sem payload bruto)."""
    return _latest_event(
        db, normalize_provider(provider), restaurant_id=restaurant_id
    )


def last_error(db, provider: str, *, restaurant_id: str | None = None) -> dict | None:
    """Ultimo evento em erro do provedor (sem payload bruto)."""
    return _latest_event(
        db,
        normalize_provider(provider),
        status=STATUS_ERROR,
        restaurant_id=restaurant_id,
    )


def summarize_providers(
    db,
    *,
    restaurant_id: str | None = None,
    providers: tuple[str, ...] | None = None,
    window_hours: int = 24,
) -> list[dict] | None:
    """Resumo de saude por provedor; ``None`` quando a tabela esta indisponivel.

    Retorna ultimo evento, ultimo erro e contagem por status na janela
    (padrao 24h). Nunca inclui o payload bruto.
    """
    since = (datetime.now(timezone.utc) - timedelta(hours=window_hours)).isoformat()
    result: list[dict] = []

    for provider in providers or PROVIDERS:
        try:
            latest = _latest_event(db, provider, restaurant_id=restaurant_id)
            latest_error = _latest_event(
                db,
                provider,
                status=STATUS_ERROR,
                restaurant_id=restaurant_id,
            )

            query = db.from_(TABLE).select("status").eq("provedor", provider)
            if restaurant_id is not None:
                query = query.eq("restaurant_id", restaurant_id)
            resp = query.gte("recebido_em", since).execute()
            counts = {status: 0 for status in STATUSES}
            for row in getattr(resp, "data", None) or []:
                status = row.get("status")
                if status in counts:
                    counts[status] += 1
        except Exception as exc:
            logger.warning(
                "external_events summary unavailable provider=%s error=%s",
                provider,
                type(exc).__name__,
            )
            return None

        result.append(
            {
                "provedor": provider,
                "ultimo_evento": latest,
                "ultimo_erro": latest_error,
                "contagem_24h": counts,
                "total_24h": sum(counts.values()),
            }
        )

    return result
