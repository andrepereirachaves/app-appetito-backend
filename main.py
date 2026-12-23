import logging
import os

import uvicorn
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from appearance import appearance_router
from auth_router import auth_router
from logging_config import configure_logging
from router import router
from ifood_integration import start_polling_worker
from monitoring import start_monitoring_worker
from stripe_subscriptions import start_suspension_worker
from security import (
    BodySizeLimitMiddleware,
    RateLimitMiddleware,
    SecurityHeadersMiddleware,
)

configure_logging()
logger = logging.getLogger(__name__)


def _allowed_origins() -> tuple[list[str], bool]:
    """Parse ALLOWED_ORIGINS and never allow a wildcard in production.

    Returns (origins, allow_credentials). ``APP_ENV=production`` drops any
    ``*`` entry; outside production a wildcard is kept but credentials are
    disabled because browsers reject ``Access-Control-Allow-Origin: *``
    together with credentials.
    """
    raw = os.environ.get("ALLOWED_ORIGINS", "http://localhost:3000")
    origins = [o.strip().rstrip("/") for o in raw.split(",") if o.strip()]
    is_production = os.environ.get("APP_ENV", "development").strip().lower() == "production"
    if is_production:
        filtered = [o for o in origins if o != "*"]
        if len(filtered) != len(origins):
            logger.warning("Wildcard CORS origin ignored in production")
        origins = filtered
    has_wildcard = "*" in origins
    return origins, not has_wildcard


_origins, _allow_credentials = _allowed_origins()

app = FastAPI(title="CardapioDigital - WhatsApp Bot & Payments")

app.add_middleware(
    CORSMiddleware,
    allow_origins=_origins,
    allow_credentials=_allow_credentials,
    allow_methods=["GET", "POST", "PUT", "PATCH", "OPTIONS"],
    allow_headers=["Content-Type", "Authorization", "X-Order-Tracking-Token", "Stripe-Signature", "X-Signature", "X-Request-Id", "X-Hub-Signature-256", "X-Telegram-Bot-Api-Secret-Token", "X-Webhook-Secret", "X-IFood-Signature"],
)

app.add_middleware(SecurityHeadersMiddleware)
app.add_middleware(RateLimitMiddleware)
app.add_middleware(BodySizeLimitMiddleware)

app.include_router(router)
app.include_router(auth_router)
app.include_router(appearance_router)


@app.on_event("startup")
async def start_background_workers():
    # Background workers isolate their failures from request handling.
    start_polling_worker()
    start_suspension_worker()
    start_monitoring_worker()

if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8003"))
    uvicorn.run("main:app", host="0.0.0.0", port=port, reload=False)
