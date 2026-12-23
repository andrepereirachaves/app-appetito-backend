"""Provider-agnostic payment interface for the core backend (OC-04).

Only this module (and the concrete adapter behind it) knows provider
details. The rest of the core works with the normalized dataclasses and
the operations below:

- create a Pix charge bound to an order;
- query a charge by its external id;
- refund a charge (full refund only in this task);
- interpret/verify an incoming webhook (official signature/token).

Credentials and runtime configuration always come from environment
variables. Test/production is selected only by configuration (the
provider name and the configured credential/token), never by branches in
business code. Error messages carry only a short reason code; they never
contain provider payloads, credentials or customer data.
"""

from __future__ import annotations

import os
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, Mapping


class PaymentProviderError(Exception):
    """Base error for payment provider failures (code is safe to log)."""

    def __init__(self, code: str = "provider_error"):
        super().__init__(code)
        self.code = code


class PaymentProviderNotConfigured(PaymentProviderError):
    """The configured provider or its credentials are unavailable."""

    def __init__(self, code: str = "provider_not_configured"):
        super().__init__(code)


class PaymentProviderInvalidPayload(PaymentProviderError):
    """A verified webhook payload could not be parsed as a JSON object."""

    def __init__(self, code: str = "invalid_provider_payload"):
        super().__init__(code)


@dataclass(frozen=True)
class PixCharge:
    """Normalized charge returned by a Pix provider."""

    provider: str
    external_id: str
    status: str
    amount_cents: int
    currency: str
    copy_paste_code: str | None = None
    qr_code_base64: str | None = None
    ticket_url: str | None = None
    expires_at: str | None = None
    order_reference: str | None = None


@dataclass(frozen=True)
class PixRefund:
    """Normalized refund returned by a Pix provider."""

    provider: str
    external_id: str | None
    status: str
    amount_cents: int
    currency: str = "BRL"


@dataclass(frozen=True)
class ProviderWebhookEvent:
    """Verified, normalized webhook event ready for the OC-03 envelope."""

    provider: str
    event_id: str
    event_type: str
    resource_id: str | None
    payload: dict[str, Any]
    is_payment: bool = False


class PaymentProvider(ABC):
    """Interface implemented by each payment provider adapter."""

    name: str

    @abstractmethod
    async def create_pix_charge(
        self,
        *,
        order_id: str,
        restaurant_id: str,
        amount_cents: int,
        currency: str,
        description: str,
        expires_at: str,
        idempotency_key: str | None = None,
    ) -> PixCharge:
        """Create a Pix charge for an order already priced by the server."""

    @abstractmethod
    async def get_charge(self, external_id: str) -> PixCharge:
        """Query a charge at the provider for confirmation/status fallback."""

    @abstractmethod
    async def refund_charge(
        self,
        *,
        external_id: str,
        amount_cents: int,
        currency: str,
        idempotency_key: str | None = None,
    ) -> PixRefund:
        """Fully refund a charge at the provider."""

    @abstractmethod
    async def interpret_webhook(
        self,
        payload: bytes,
        headers: Mapping[str, str],
        data_id_query: str | None = None,
    ) -> ProviderWebhookEvent | None:
        """Validate the official signature/token and normalize the event.

        Returns ``None`` when the signature/token is invalid. Raises
        ``PaymentProviderInvalidPayload`` when a valid notification does
        not contain a JSON object.
        """


_DEFAULT_PROVIDER = "mercado_pago"
_PROVIDER_ALIASES = {
    "mercadopago": "mercado_pago",
    "mercado-pago": "mercado_pago",
    "mercado_pago": "mercado_pago",
}


def configured_provider_name() -> str:
    raw = (os.environ.get("PIX_PROVIDER", "") or _DEFAULT_PROVIDER).strip().lower()
    return _PROVIDER_ALIASES.get(raw, raw)


def get_payment_provider(name: str | None = None) -> PaymentProvider:
    """Build the configured provider adapter; fails closed when unknown."""
    provider_name = (
        _PROVIDER_ALIASES.get((name or "").strip().lower(), (name or "").strip().lower())
        if name
        else configured_provider_name()
    )
    if provider_name == "mercado_pago":
        from mercado_pago_provider import MercadoPagoProvider

        return MercadoPagoProvider()
    raise PaymentProviderNotConfigured("unsupported_payment_provider")
