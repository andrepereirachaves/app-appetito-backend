"""HTTP hardening middleware for the CardapioDigital microservice.

Same baseline as the main backend, tuned for a public webhook surface:
- Body size limit (413 on oversized request bodies).
- Per-IP rate limiter (429) that skips /webhook/* paths — providers (Stripe,
  Meta, WhatsApp, Uber Eats) legitimately burst retries.
- Baseline security response headers.

Limits read from environment with sensible defaults:
- MAX_BODY_SIZE_BYTES (default 1 MB)
- RATE_LIMIT_REQUESTS (default 600)
- RATE_LIMIT_WINDOW_SECONDS (default 60)
- RATE_LIMIT_SENSITIVE_REQUESTS (default 60) for auth/order/Pix/coupon routes
- TRUST_PROXY_HEADERS (default false): only enable behind a trusted proxy
  that overwrites X-Forwarded-For; otherwise the header is spoofable and
  would let a caller rotate identities to bypass the rate limiter.
"""

import os
import threading
import time

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


MAX_BODY_SIZE = _env_int('MAX_BODY_SIZE_BYTES', 1024 * 1024)
RATE_LIMIT_REQUESTS = _env_int('RATE_LIMIT_REQUESTS', 600)
RATE_LIMIT_WINDOW = _env_int('RATE_LIMIT_WINDOW_SECONDS', 60)
RATE_LIMIT_SENSITIVE_REQUESTS = _env_int('RATE_LIMIT_SENSITIVE_REQUESTS', 60)

# Public or credential-bearing routes get a tighter per-IP bucket than the
# general one: credential stuffing, coupon probing and order/Pix spam all
# land here, while normal restaurant use stays far below the limit.
SENSITIVE_PREFIXES = (
    '/auth/login',
    '/auth/register',
    '/auth/forgot-password',
    '/auth/reset-password',
    '/orders/create',
    '/payments/pix',
    '/payments/create',
    '/coupons/validate',
)

_LOCK = threading.Lock()
_HITS: dict[str, list[float]] = {}

WEBHOOK_PREFIXES = ('/webhook/', '/health')


def _client_ip(request) -> str:
    if os.getenv('TRUST_PROXY_HEADERS', '').strip().lower() in {'1', 'true', 'yes', 'on'}:
        forwarded = request.headers.get('x-forwarded-for')
        if forwarded:
            return forwarded.split(',')[0].strip()
    return request.client.host if request.client else 'unknown'


class BodySizeLimitMiddleware(BaseHTTPMiddleware):
    """Rejects request bodies larger than MAX_BODY_SIZE_BYTES."""

    async def dispatch(self, request, call_next):
        content_length = request.headers.get('content-length')
        if content_length and content_length.isdigit() and int(content_length) > MAX_BODY_SIZE:
            return JSONResponse(
                status_code=413,
                content={'detail': 'Request body too large'},
            )
        return await call_next(request)


class RateLimitMiddleware(BaseHTTPMiddleware):
    """In-memory sliding-window rate limiter keyed by client IP (skips webhooks)."""

    async def dispatch(self, request, call_next):
        path = request.url.path
        if path.startswith(WEBHOOK_PREFIXES):
            return await call_next(request)

        ip = _client_ip(request)
        sensitive = path.startswith(SENSITIVE_PREFIXES)
        key = f'sensitive:{ip}' if sensitive else ip
        limit = RATE_LIMIT_SENSITIVE_REQUESTS if sensitive else RATE_LIMIT_REQUESTS
        now = time.monotonic()
        cutoff = now - RATE_LIMIT_WINDOW

        with _LOCK:
            hits = [t for t in _HITS.get(key, []) if t > cutoff]
            if len(hits) >= limit:
                return JSONResponse(
                    status_code=429,
                    content={'detail': 'Too many requests'},
                )
            hits.append(now)
            _HITS[key] = hits

            if len(_HITS) > 10_000:
                _HITS.clear()

        return await call_next(request)


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """Adds baseline security response headers."""

    async def dispatch(self, request, call_next):
        response = await call_next(request)
        response.headers.setdefault('X-Content-Type-Options', 'nosniff')
        response.headers.setdefault('X-Frame-Options', 'DENY')
        response.headers.setdefault('Referrer-Policy', 'no-referrer')
        response.headers.setdefault('Cache-Control', 'no-store')
        if os.getenv('APP_ENV', '').strip().lower() == 'production':
            response.headers.setdefault(
                'Strict-Transport-Security',
                'max-age=31536000; includeSubDomains',
            )
        return response
