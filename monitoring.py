"""Monitoramento minimo do nucleo (OC-18), configuravel por ambiente.

Escopo desta sprint:
- saude do nucleo (consulta leve ao banco e, opcionalmente, GET na URL de
  health configurada);
- eventos externos em ``erro`` ou presos em ``recebido`` para Mercado Pago,
  Stripe, iFood e Meta, usando ``public.external_events``;
- assinaturas vencendo ou inadimplentes em ``restaurant_subscriptions``;
- cobrancas Pix pendentes expirando sem confirmacao em ``payment_charges``.

Sem fiscal nesta sprint. O monitoramento fica desligado quando nao ha
configuracao: sem ``MONITORING_ENABLED`` (ou com ele falso) e sem canal de
alerta valido, nada e coletado nem enviado. Nenhum endereco, token ou chave
fica fixo no codigo: tudo vem de variavel de ambiente. Alertas nunca incluem
payload bruto de evento, credenciais ou segredos.
"""

from __future__ import annotations

import json
import logging
import os
import smtplib
import threading
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from typing import Any, Mapping

import httpx

logger = logging.getLogger(__name__)

# Somente os provedores pedidos na OC-18 (sem fiscal nesta sprint).
MONITORED_EVENT_PROVIDERS: tuple[str, ...] = (
    "mercado_pago",
    "stripe",
    "ifood",
    "meta",
)

EXTERNAL_EVENTS_TABLE = "external_events"
SUBSCRIPTIONS_TABLE = "restaurant_subscriptions"
PAYMENT_CHARGES_TABLE = "payment_charges"

# Colunas seguras: o payload bruto nunca e projetado para o alerta.
_EVENT_COLUMNS = (
    "id,provedor,tipo_evento,identificador_externo,status,"
    "recebido_em,atualizado_em"
)
_MAX_ITEMS_PER_FINDING = 10

_TRUE_VALUES = {"1", "true", "yes", "on", "sim"}
_FALSE_VALUES = {"0", "false", "no", "off", "nao", "não"}


def _env(env: Mapping[str, str] | None, name: str, default: str = "") -> str:
    source = os.environ if env is None else env
    value = source.get(name, default)
    return "" if value is None else str(value).strip()


def _env_int(
    env: Mapping[str, str] | None,
    name: str,
    default: int,
    *,
    minimum: int = 0,
    maximum: int | None = None,
) -> int:
    raw = _env(env, name)
    try:
        value = int(raw) if raw else default
    except (TypeError, ValueError):
        return default
    value = max(minimum, value)
    if maximum is not None:
        value = min(maximum, value)
    return value


def _webhook_config(env: Mapping[str, str] | None = None) -> dict | None:
    url = _env(env, "MONITORING_ALERT_WEBHOOK_URL")
    if not url or not url.lower().startswith(("http://", "https://")):
        return None
    return {
        "url": url,
        "token": _env(env, "MONITORING_ALERT_WEBHOOK_TOKEN"),
    }


def _email_config(env: Mapping[str, str] | None = None) -> dict | None:
    recipients = [
        item.strip()
        for item in _env(env, "MONITORING_ALERT_EMAIL_TO").split(",")
        if item.strip()
    ]
    host = _env(env, "MONITORING_SMTP_HOST")
    sender = _env(env, "MONITORING_SMTP_FROM")
    if not recipients or not host or not sender:
        return None
    starttls_raw = _env(env, "MONITORING_SMTP_STARTTLS", "true").lower()
    return {
        "host": host,
        "port": _env_int(env, "MONITORING_SMTP_PORT", 587, minimum=1, maximum=65535),
        "username": _env(env, "MONITORING_SMTP_USERNAME"),
        "password": _env(env, "MONITORING_SMTP_PASSWORD"),
        "sender": sender,
        "recipients": recipients,
        "starttls": starttls_raw not in _FALSE_VALUES,
    }


def monitoring_enabled(env: Mapping[str, str] | None = None) -> bool:
    """Liga o monitoramento somente com configuracao valida.

    ``MONITORING_ENABLED`` vazio/herdado do ambiente: liga se houver ao menos
    um canal de alerta configurado. Valor verdadeiro liga (sempre exige canal
    para enviar). Valor falso desliga mesmo com canal presente. Sem canal
    nenhum, nada e enviado e o worker nem inicia.
    """
    has_channel = bool(_webhook_config(env) or _email_config(env))
    if not has_channel:
        return False
    flag = _env(env, "MONITORING_ENABLED").lower()
    if flag in _FALSE_VALUES:
        return False
    if flag in _TRUE_VALUES:
        return True
    return flag == ""


def _parse_datetime(value: Any) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        text = str(value).strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat()


def _event_summary(row: dict) -> dict:
    """Projecao segura de um evento externo, sem payload nem credenciais."""
    return {
        "id": row.get("id"),
        "tipo_evento": row.get("tipo_evento"),
        "identificador_externo": row.get("identificador_externo"),
        "status": row.get("status"),
        "recebido_em": row.get("recebido_em"),
        "atualizado_em": row.get("atualizado_em"),
    }


def build_alert(findings: list[dict], *, now: datetime) -> dict:
    """Monta o alerta consolidado (somente dados operacionais seguros)."""
    return {
        "event": "appetito_monitoring_alert",
        "service": "cardapiodigital",
        "generated_at": _iso(now),
        "total_findings": len(findings),
        "findings": findings,
    }


def _send_webhook(config: dict, alert: dict, *, timeout: float) -> None:
    headers = {
        "Content-Type": "application/json",
        "User-Agent": "appetito-monitoring",
    }
    if config.get("token"):
        headers["Authorization"] = f"Bearer {config['token']}"
    response = httpx.post(
        config["url"], json=alert, headers=headers, timeout=timeout
    )
    status_code = getattr(response, "status_code", 0)
    if not 200 <= int(status_code or 0) < 300:
        raise RuntimeError("webhook non-2xx")


def _send_email(config: dict, alert: dict, *, timeout: float) -> None:
    message = EmailMessage()
    message["Subject"] = (
        f"[Appetito] Monitoramento: {alert.get('total_findings', 0)} alerta(s)"
    )
    message["From"] = config["sender"]
    message["To"] = ", ".join(config["recipients"])
    message.set_content(
        "Alerta automatico de monitoramento do nucleo Appetito.\n\n"
        + json.dumps(alert, ensure_ascii=False, indent=2)
    )
    with smtplib.SMTP(config["host"], config["port"], timeout=timeout) as smtp:
        smtp.ehlo()
        if config.get("starttls"):
            smtp.starttls()
            smtp.ehlo()
        if config.get("username"):
            smtp.login(config["username"], config.get("password", ""))
        smtp.send_message(message)


def send_alert(alert: dict, env: Mapping[str, str] | None = None) -> dict:
    """Envia o alerta pelos canais configurados; falha de um nao derruba outro."""
    webhook = _webhook_config(env)
    email = _email_config(env)
    timeout = float(
        _env_int(env, "MONITORING_HTTP_TIMEOUT_SECONDS", 10, minimum=1, maximum=60)
    )
    delivery: dict[str, str] = {}

    if webhook:
        try:
            _send_webhook(webhook, alert, timeout=timeout)
            delivery["webhook"] = "enviado"
        except Exception as exc:
            logger.warning(
                "monitoring webhook alert failed error=%s", type(exc).__name__
            )
            delivery["webhook"] = "falhou"

    if email:
        try:
            _send_email(email, alert, timeout=timeout)
            delivery["email"] = "enviado"
        except Exception as exc:
            logger.warning(
                "monitoring email alert failed error=%s", type(exc).__name__
            )
            delivery["email"] = "falhou"

    return delivery


def _check_core_health(
    db,
    env: Mapping[str, str] | None,
    findings: list[dict],
    *,
    http_get=None,
) -> bool:
    try:
        db.from_("restaurants").select("id").limit(1).execute()
    except Exception as exc:
        logger.warning(
            "monitoring core db check failed error=%s", type(exc).__name__
        )
        findings.append(
            {
                "tipo": "saude_nucleo",
                "codigo": "banco_indisponivel",
                "severidade": "critica",
            }
        )
        return False

    health_url = _env(env, "MONITORING_CORE_HEALTH_URL")
    if health_url:
        timeout = float(
            _env_int(
                env, "MONITORING_HTTP_TIMEOUT_SECONDS", 10, minimum=1, maximum=60
            )
        )
        try:
            getter = http_get or httpx.get
            response = getter(health_url, timeout=timeout)
            status_code = getattr(response, "status_code", 0)
            ok = int(status_code or 0) == 200
            if ok:
                try:
                    payload = response.json()
                except Exception:
                    payload = None
                ok = isinstance(payload, dict) and payload.get("status") == "ok"
            if not ok:
                findings.append(
                    {
                        "tipo": "saude_nucleo",
                        "codigo": "health_url_falhou",
                        "severidade": "critica",
                        "status_http": status_code,
                    }
                )
        except Exception as exc:
            logger.warning(
                "monitoring core health url failed error=%s", type(exc).__name__
            )
            findings.append(
                {
                    "tipo": "saude_nucleo",
                    "codigo": "health_url_falhou",
                    "severidade": "critica",
                }
            )
    return True


def _collect_external_events(
    db, env: Mapping[str, str] | None, findings: list[dict], *, now: datetime
) -> None:
    stale_minutes = _env_int(
        env, "MONITORING_EVENT_STALE_MINUTES", 15, minimum=1
    )
    error_window_minutes = _env_int(
        env, "MONITORING_EVENT_ERROR_WINDOW_MINUTES", 1440, minimum=1
    )
    error_cutoff = now - timedelta(minutes=error_window_minutes)
    stale_cutoff = now - timedelta(minutes=stale_minutes)

    for provider in MONITORED_EVENT_PROVIDERS:
        try:
            error_response = (
                db.from_(EXTERNAL_EVENTS_TABLE)
                .select(_EVENT_COLUMNS)
                .eq("provedor", provider)
                .eq("status", "erro")
                .gte("recebido_em", _iso(error_cutoff))
                .execute()
            )
            stale_response = (
                db.from_(EXTERNAL_EVENTS_TABLE)
                .select(_EVENT_COLUMNS)
                .eq("provedor", provider)
                .eq("status", "recebido")
                .lt("recebido_em", _iso(stale_cutoff))
                .execute()
            )
        except Exception as exc:
            logger.warning(
                "monitoring external_events query failed provider=%s error=%s",
                provider,
                type(exc).__name__,
            )
            findings.append(
                {
                    "tipo": "evento_externo",
                    "codigo": "coleta_indisponivel",
                    "provedor": provider,
                    "severidade": "aviso",
                }
            )
            continue

        error_rows = getattr(error_response, "data", None) or []
        stale_rows = getattr(stale_response, "data", None) or []

        if error_rows:
            findings.append(
                {
                    "tipo": "evento_externo",
                    "codigo": "evento_erro",
                    "provedor": provider,
                    "severidade": "critica",
                    "quantidade": len(error_rows),
                    "eventos": [
                        _event_summary(row)
                        for row in error_rows[:_MAX_ITEMS_PER_FINDING]
                    ],
                }
            )
        if stale_rows:
            findings.append(
                {
                    "tipo": "evento_externo",
                    "codigo": "evento_preso",
                    "provedor": provider,
                    "severidade": "critica",
                    "quantidade": len(stale_rows),
                    "eventos": [
                        _event_summary(row)
                        for row in stale_rows[:_MAX_ITEMS_PER_FINDING]
                    ],
                }
            )


def _collect_subscriptions(
    db, env: Mapping[str, str] | None, findings: list[dict], *, now: datetime
) -> None:
    try:
        response = (
            db.from_(SUBSCRIPTIONS_TABLE)
            .select(
                "restaurant_id,status,current_period_end,trial_end,past_due_since"
            )
            .execute()
        )
    except Exception as exc:
        logger.warning(
            "monitoring subscriptions query failed error=%s", type(exc).__name__
        )
        findings.append(
            {
                "tipo": "assinatura",
                "codigo": "coleta_indisponivel",
                "severidade": "aviso",
            }
        )
        return

    expiring_days = _env_int(
        env, "MONITORING_SUBSCRIPTION_EXPIRING_DAYS", 3, minimum=0
    )
    cutoff = now + timedelta(days=expiring_days)

    for row in getattr(response, "data", None) or []:
        status = str(row.get("status") or "")
        restaurant_id = row.get("restaurant_id")

        if status in ("past_due", "suspended"):
            findings.append(
                {
                    "tipo": "assinatura",
                    "codigo": "assinatura_inadimplente",
                    "restaurant_id": restaurant_id,
                    "status": status,
                    "past_due_since": row.get("past_due_since"),
                    "severidade": "critica",
                }
            )
            continue

        if status not in ("trialing", "active"):
            continue

        period_end = _parse_datetime(row.get("current_period_end"))
        if period_end is None:
            period_end = _parse_datetime(row.get("trial_end"))
        if period_end is None or period_end > cutoff:
            continue

        expired = period_end <= now
        findings.append(
            {
                "tipo": "assinatura",
                "codigo": (
                    "assinatura_vencida" if expired else "assinatura_vencendo"
                ),
                "restaurant_id": restaurant_id,
                "status": status,
                "data_fim": _iso(period_end),
                "severidade": "critica" if expired else "aviso",
            }
        )


def _collect_pix(
    db, env: Mapping[str, str] | None, findings: list[dict], *, now: datetime
) -> None:
    try:
        response = (
            db.from_(PAYMENT_CHARGES_TABLE)
            .select("id,order_id,restaurant_id,status,expires_at")
            .in_("status", ["creating", "pending"])
            .execute()
        )
    except Exception as exc:
        logger.warning("monitoring pix query failed error=%s", type(exc).__name__)
        findings.append(
            {
                "tipo": "pix",
                "codigo": "coleta_indisponivel",
                "severidade": "aviso",
            }
        )
        return

    expiring_minutes = _env_int(
        env, "MONITORING_PIX_EXPIRING_MINUTES", 15, minimum=0
    )
    cutoff = now + timedelta(minutes=expiring_minutes)
    due: list[dict] = []
    for row in getattr(response, "data", None) or []:
        expires_at = _parse_datetime(row.get("expires_at"))
        if expires_at is None or expires_at <= cutoff:
            due.append(
                {
                    "id": row.get("id"),
                    "order_id": row.get("order_id"),
                    "restaurant_id": row.get("restaurant_id"),
                    "status": row.get("status"),
                    "expires_at": row.get("expires_at"),
                }
            )

    if due:
        findings.append(
            {
                "tipo": "pix",
                "codigo": "pix_expirando_sem_confirmacao",
                "severidade": "aviso",
                "quantidade": len(due),
                "cobrancas": due[:_MAX_ITEMS_PER_FINDING],
            }
        )


def run_monitoring_once(
    db=None,
    *,
    now: datetime | None = None,
    env: Mapping[str, str] | None = None,
    http_get=None,
    sender=None,
) -> dict:
    """Executa um ciclo de monitoramento e envia um alerta consolidado.

    Desligado sem configuracao: retorna ``enabled=False`` sem tocar no banco
    nem em nenhum canal externo. Com configuracao e nenhum achado, nao envia
    alerta. Erros internos viram achados seguros, sem payload nem segredo.
    """
    if not monitoring_enabled(env):
        return {
            "enabled": False,
            "findings": [],
            "delivery": {},
            "alert_sent": False,
        }

    current = now or datetime.now(UTC)
    if current.tzinfo is None:
        current = current.replace(tzinfo=UTC)
    current = current.astimezone(UTC)
    findings: list[dict] = []

    if db is None:
        try:
            from database import get_admin_db

            db = get_admin_db()
        except Exception as exc:
            logger.warning(
                "monitoring db unavailable error=%s", type(exc).__name__
            )
            findings.append(
                {
                    "tipo": "saude_nucleo",
                    "codigo": "banco_indisponivel",
                    "severidade": "critica",
                }
            )

    if db is not None and _check_core_health(
        db, env, findings, http_get=http_get
    ):
        _collect_external_events(db, env, findings, now=current)
        _collect_subscriptions(db, env, findings, now=current)
        _collect_pix(db, env, findings, now=current)

    if not findings:
        return {
            "enabled": True,
            "findings": [],
            "delivery": {},
            "alert_sent": False,
        }

    alert = build_alert(findings, now=current)
    delivery = sender(alert) if sender else send_alert(alert, env)
    sent = any(value in ("enviado", True) for value in delivery.values())
    return {
        "enabled": True,
        "findings": findings,
        "alert": alert,
        "delivery": delivery,
        "alert_sent": sent,
    }


_worker_lock = threading.Lock()
_worker_started = False
_worker_stop: threading.Event | None = None


def start_monitoring_worker() -> None:
    """Inicia o worker periodico somente quando ha configuracao valida."""
    global _worker_started, _worker_stop
    if not monitoring_enabled():
        logger.info("Monitoring disabled: no alert channel configured")
        return
    with _worker_lock:
        if _worker_started:
            return
        _worker_started = True
        stop_event = threading.Event()
        _worker_stop = stop_event

    interval = _env_int(
        None, "MONITORING_INTERVAL_SECONDS", 300, minimum=10, maximum=86400
    )

    def run() -> None:
        while not stop_event.is_set():
            try:
                result = run_monitoring_once()
                if result.get("findings"):
                    logger.info(
                        "Monitoring cycle findings=%s alert_sent=%s",
                        len(result["findings"]),
                        result.get("alert_sent", False),
                    )
            except Exception as exc:
                # Falha do monitoramento nunca derruba a API.
                logger.warning(
                    "Monitoring cycle failed error=%s", type(exc).__name__
                )
            stop_event.wait(interval)

    threading.Thread(
        target=run, name="appetito-monitoring", daemon=True
    ).start()


def stop_monitoring_worker() -> None:
    """Sinaliza parada do worker (util em testes e encerramento controlado)."""
    global _worker_started, _worker_stop
    with _worker_lock:
        if _worker_stop is not None:
            _worker_stop.set()
        _worker_stop = None
        _worker_started = False
