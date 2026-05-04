"""Lexware Office (lexoffice) API client.

Pushes incoming-invoice vouchers via ``POST /v1/vouchers``.
Field mapping is documented at https://developers.lexoffice.io/docs/.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

import httpx
import structlog
from pydantic import BaseModel
from tenacity import (
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

from src.config import Settings
from src.models import InvoiceData

logger = structlog.get_logger(__name__)


class LexwareError(Exception):
    """Raised when the Lexware Office API rejects a request."""


class LexwareConfigError(Exception):
    """Raised when LEXWARE_API_TOKEN is missing or empty."""


class LexwarePushResult(BaseModel):
    """Response payload returned to callers after a successful push."""

    voucher_id: str
    resource_uri: str | None = None
    raw: dict[str, Any]


_RETRYABLE_STATUS = {408, 429, 500, 502, 503, 504}


class LexwareClient:
    """Thin Lexware Office API wrapper for incoming invoices."""

    def __init__(self, settings: Settings, *, http_client: httpx.Client | None = None) -> None:
        """Initialize the client.

        Args:
            settings: Application settings (token, base URL, timeout).
            http_client: Optional pre-configured httpx client (used by tests
                to inject mocks).

        Raises:
            LexwareConfigError: If ``LEXWARE_API_TOKEN`` is empty.
        """
        token = settings.lexware_api_token.get_secret_value()
        if not token:
            raise LexwareConfigError("LEXWARE_API_TOKEN is not set")
        self._base_url = settings.lexware_api_base_url.rstrip("/")
        self._timeout = settings.lexware_timeout_seconds
        self._client = http_client or httpx.Client(
            timeout=self._timeout,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/json",
                "Content-Type": "application/json",
            },
        )

    def __enter__(self) -> LexwareClient:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def close(self) -> None:
        self._client.close()

    # ─── Public API ────────────────────────────────────────────────────────────

    def push_invoice(self, invoice: InvoiceData, *, remark: str | None = None) -> LexwarePushResult:
        """Create a Lexware "purchaseinvoice" voucher from an InvoiceData.

        Args:
            invoice: Canonical invoice payload.
            remark: Optional free-text remark added to the Lexware voucher.

        Returns:
            :class:`LexwarePushResult` with the new voucher's ID.

        Raises:
            LexwareError: On any non-2xx response or network failure.
        """
        payload = self._build_voucher_payload(invoice, remark=remark)
        return self._post_voucher(payload)

    # ─── Mapping ───────────────────────────────────────────────────────────────

    @staticmethod
    def _build_voucher_payload(invoice: InvoiceData, *, remark: str | None) -> dict[str, Any]:
        """Map :class:`InvoiceData` to Lexware's voucher JSON shape."""
        items = [
            {
                "amount": _q2(p.gesamtpreis_netto),
                "taxAmount": _q2(p.gesamtpreis_netto * p.ust_satz_prozent / Decimal("100")),
                "taxRatePercent": float(p.ust_satz_prozent),
                "categoryId": "8f8664a8-fd86-11e1-a21f-0800200c9a66",
            }
            for p in invoice.positionen
        ]

        return {
            "type": "purchaseinvoice",
            "voucherNumber": invoice.rechnungsnummer,
            "voucherDate": _to_lexware_datetime(invoice.rechnungsdatum),
            "shippingDate": _to_lexware_datetime(invoice.liefer_oder_leistungsdatum)
            or _to_lexware_datetime(invoice.rechnungsdatum),
            "dueDate": _to_lexware_datetime(invoice.faelligkeitsdatum),
            "totalGrossAmount": _q2(invoice.summe_brutto),
            "totalTaxAmount": _q2(invoice.summe_ust),
            "taxType": "net",
            "useCollectiveContact": True,
            "remark": remark or invoice.zahlungsbedingungen or "",
            "voucherItems": items,
        }

    # ─── HTTP ──────────────────────────────────────────────────────────────────

    @retry(
        retry=retry_if_exception_type((httpx.TimeoutException, httpx.ConnectError)),
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=1, max=4),
        reraise=True,
    )
    def _post_voucher(self, payload: dict[str, Any]) -> LexwarePushResult:
        url = f"{self._base_url}/vouchers"
        try:
            response = self._client.post(url, json=payload)
        except httpx.HTTPError as exc:
            raise LexwareError(f"Lexware request failed: {exc}") from exc

        if response.status_code in _RETRYABLE_STATUS:
            raise LexwareError(f"Lexware {response.status_code} (retryable): {response.text[:300]}")
        if not response.is_success:
            raise LexwareError(f"Lexware {response.status_code}: {response.text[:300]}")

        try:
            data = response.json()
        except ValueError as exc:
            raise LexwareError(f"Lexware returned non-JSON body: {exc}") from exc

        voucher_id = data.get("id") or data.get("voucherId") or ""
        if not voucher_id:
            raise LexwareError(f"Lexware response missing voucher id: {data!r}")

        logger.info(
            "lexware_push_ok",
            voucher_id=voucher_id,
            status=response.status_code,
        )
        return LexwarePushResult(
            voucher_id=str(voucher_id),
            resource_uri=data.get("resourceUri"),
            raw=data,
        )


# ─── Helpers ───────────────────────────────────────────────────────────────────


def _q2(value: Decimal) -> float:
    """Round a Decimal to 2 places and return as float (Lexware expects floats)."""
    return float(value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _to_lexware_datetime(value: date | None) -> str | None:
    """Format a date as Lexware's ISO-with-zone timestamp (midnight UTC)."""
    if value is None:
        return None
    return datetime.combine(value, time.min, tzinfo=UTC).isoformat()


__all__ = [
    "LexwareClient",
    "LexwareConfigError",
    "LexwareError",
    "LexwarePushResult",
]
