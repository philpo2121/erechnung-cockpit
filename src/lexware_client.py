"""Lexware Office (api.lexware.io) REST client.

Endpoints used:
    GET    /v1/profile
    GET    /v1/contacts            (vendor lookup by name / VAT id)
    POST   /v1/contacts            (create vendor contact)
    POST   /v1/vouchers            (create purchaseinvoice)
    POST   /v1/vouchers/{id}/files (attach original file)

Auth: ``Authorization: Bearer <token>``.
Rate limit: 2 req/sec (configurable). Enforced client-side via a leaky-bucket
``time.sleep`` between calls — the rebuild is intentionally synchronous because
the pipeline runs sequentially.
"""

from __future__ import annotations

import threading
import time
from datetime import UTC, date, datetime
from datetime import time as dtime
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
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
from src.models import InvoiceData, Lieferant

logger = structlog.get_logger(__name__)


# Standard Lexware posting category "Wareneinkauf" (type=outgo). Required for
# purchaseinvoice — Lexware rejects income categories with non_outgo_posting_category.
# Real-world deployments override this per supplier; the default lets the demo
# round-trip without a manual step.
DEFAULT_CATEGORY_ID = "97938aa5-c5a7-4d31-bdac-a19209ba432e"
PERMALINK_BASE = "https://app.lexware.de/permalink/vouchers/view"

_RETRYABLE_STATUS = {408, 429, 500, 502, 503, 504}


class LexwareError(Exception):
    """Raised on a non-success Lexware response. Carries status + body + request-id."""

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        body: str | None = None,
        request_id: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.body = body
        self.request_id = request_id


class LexwareConfigError(Exception):
    """Raised when LEXWARE_API_TOKEN is missing or empty."""


class LexwareUploadResult(BaseModel):
    """Outcome of a complete voucher push (create + file attach)."""

    voucher_id: str
    contact_id: str
    permalink_url: str
    file_attached: bool


class _RateLimiter:
    """Trivial mutex-based rate limiter — at most ``rate_per_sec`` calls/second."""

    def __init__(self, rate_per_sec: float) -> None:
        self._min_gap = 1.0 / rate_per_sec if rate_per_sec > 0 else 0.0
        self._lock = threading.Lock()
        self._last = 0.0

    def wait(self) -> None:
        with self._lock:
            now = time.monotonic()
            gap = now - self._last
            if gap < self._min_gap:
                time.sleep(self._min_gap - gap)
            self._last = time.monotonic()


class LexwareClient:
    """Synchronous Lexware Office API client used by the pipeline."""

    def __init__(
        self,
        settings: Settings,
        *,
        http_client: httpx.Client | None = None,
    ) -> None:
        """Initialize the client.

        Args:
            settings: Application settings (token, base URL, timeout, rate).
            http_client: Optional pre-configured client (used by tests).

        Raises:
            LexwareConfigError: If ``LEXWARE_API_TOKEN`` is empty.
        """
        token = settings.lexware_api_token.get_secret_value()
        if not token:
            raise LexwareConfigError("LEXWARE_API_TOKEN is not set")

        self._base_url = settings.lexware_api_base_url.rstrip("/")
        self._timeout = settings.lexware_timeout_seconds
        self._rate_limiter = _RateLimiter(settings.lexware_rate_limit_per_sec)
        self._client = http_client or httpx.Client(
            timeout=self._timeout,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/json",
            },
        )

    def __enter__(self) -> LexwareClient:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def close(self) -> None:
        self._client.close()

    # ─── Public API ────────────────────────────────────────────────────────────

    def test_connection(self) -> bool:
        """Return True iff ``GET /profile`` returns 200."""
        try:
            response = self._request("GET", "/profile")
        except LexwareError:
            return False
        return response.status_code == 200

    def find_or_create_contact(self, lieferant: Lieferant) -> str:
        """Strict vendor lookup: reuse only on exact match, else create new.

        Decision rules:
            - If lieferant has a VAT id: reuse only when exactly one existing
              contact has the same normalized VAT id. Otherwise create new
              (VAT id has priority over name).
            - Else: reuse only when exactly one existing contact has the same
              normalized name (case-insensitive, whitespace-collapsed).
            - Multiple matches → ambiguous → always create new (avoid the
              previous bug where "first hit" was silently used).

        Lexware's ``GET /contacts`` filters server-side by name (substring/fuzzy)
        only — it has no ``vatRegistrationNumber`` filter. We fetch a candidate
        pool by name and filter client-side, so a server-side miss can't
        produce a wrong-contact mapping.

        Returns:
            The Lexware contact id (UUID).
        """
        target_name = _normalize_name(lieferant.adresse.name)
        target_vat = _normalize_vat(lieferant.ust_id)

        candidates = self._fetch_contacts_by_name(lieferant.adresse.name)

        if target_vat:
            via = "vat"
            matches = [
                c
                for c in candidates
                if _normalize_vat(_company_field(c, "vatRegistrationId")) == target_vat
            ]
        else:
            via = "name"
            matches = [
                c
                for c in candidates
                if _normalize_name(_company_field(c, "name")) == target_name
            ]

        logger.debug(
            "lexware_contact_lookup",
            vat=target_vat or None,
            name=target_name,
            via=via,
            candidates=len(candidates),
            matches=len(matches),
        )

        if len(matches) == 1:
            existing_id = str(matches[0].get("id") or "")
            if existing_id:
                logger.info(
                    "lexware_contact_decision",
                    decision="use_existing",
                    via=via,
                    contact_id=existing_id,
                )
                return existing_id

        new_id = self._create_vendor_contact(lieferant)
        logger.info(
            "lexware_contact_decision",
            decision="create_new",
            via=via,
            contact_id=new_id,
            candidates=len(candidates),
            matches=len(matches),
        )
        return new_id

    def upload_voucher(
        self,
        invoice: InvoiceData,
        original_file: Path,
        contact_id: str,
    ) -> LexwareUploadResult:
        """Create a purchaseinvoice voucher and attach the original file.

        Args:
            invoice: Canonical invoice data.
            original_file: Path to the source file (PDF / XML / image) to attach.
            contact_id: Vendor contact id (use :meth:`find_or_create_contact`).

        Raises:
            LexwareError: On any non-2xx response from Lexware.
        """
        payload = self._build_voucher_payload(invoice, contact_id=contact_id)
        response = self._request("POST", "/vouchers", json=payload)
        data = self._parse_json(response)
        voucher_id = data.get("id") or data.get("voucherId")
        if not voucher_id:
            raise LexwareError(f"Lexware response missing voucher id: {data!r}")

        attached = False
        if original_file.exists():
            try:
                self._attach_file(str(voucher_id), original_file)
                attached = True
            except LexwareError as exc:
                logger.warning(
                    "lexware_file_attach_failed",
                    voucher_id=voucher_id,
                    error=str(exc),
                )

        logger.info(
            "lexware_upload_ok",
            voucher_id=voucher_id,
            contact_id=contact_id,
            attached=attached,
        )
        return LexwareUploadResult(
            voucher_id=str(voucher_id),
            contact_id=contact_id,
            permalink_url=self.get_voucher_url(str(voucher_id)),
            file_attached=attached,
        )

    @staticmethod
    def get_voucher_url(voucher_id: str) -> str:
        """Return the lexware.de permalink for a given voucher id."""
        return f"{PERMALINK_BASE}/{voucher_id}"

    # ─── Lookup / create helpers ───────────────────────────────────────────────

    def _fetch_contacts_by_name(self, name: str | None) -> list[dict[str, Any]]:
        """Fetch candidate contact records via ``GET /contacts?name=...``.

        Returns the raw list (with full ``company`` block) so the caller can
        filter strictly client-side. Lexware's name filter is fuzzy/partial
        and any unknown query param is silently ignored, so we never trust
        the result set as-is.
        """
        if not name or not name.strip():
            return []
        try:
            response = self._request(
                "GET", "/contacts", params={"name": name.strip(), "size": 100}
            )
        except LexwareError as exc:
            logger.debug("lexware_contact_search_failed", error=str(exc))
            return []
        data = self._parse_json(response)
        contents = data.get("content") or data.get("data") or []
        return [c for c in contents if isinstance(c, dict)]

    def _create_vendor_contact(self, lieferant: Lieferant) -> str:
        body: dict[str, Any] = {
            "version": 0,
            "roles": {"vendor": {}},
            "company": {
                "name": lieferant.adresse.name,
                "vatRegistrationId": lieferant.ust_id,
                "addresses": {
                    "billing": [
                        {
                            "street": lieferant.adresse.strasse or "",
                            "zip": lieferant.adresse.plz or "",
                            "city": lieferant.adresse.ort or "",
                            "countryCode": lieferant.adresse.land_iso or "DE",
                        }
                    ]
                },
            },
        }
        response = self._request("POST", "/contacts", json=body)
        data = self._parse_json(response)
        new_id = data.get("id")
        if not new_id:
            raise LexwareError(f"Contact create returned no id: {data!r}")
        logger.info("lexware_contact_created", contact_id=new_id, name=lieferant.adresse.name)
        return str(new_id)

    # ─── Voucher mapping ───────────────────────────────────────────────────────

    @staticmethod
    def _build_voucher_payload(invoice: InvoiceData, *, contact_id: str) -> dict[str, Any]:
        """Construct the Lexware POST /vouchers body for a purchaseinvoice.

        Lexware re-derives ``totalTaxAmount`` and ``totalGrossAmount`` from the
        item list and rejects requests where the supplied totals disagree with
        the per-item sums (``invalid_total_taxamount`` / 406). To stay in sync,
        we round each item independently with ROUND_HALF_UP at 0.01 and then
        derive the totals as the sum of those rounded item values — extractor
        totals are deliberately not passed through.

        If the rounded item sum is negative (vendor credit note / Gutschrift),
        the type flips to ``purchasecreditnote`` and all amounts are sent as
        positive values, matching Lexware's convention for credit notes.
        Mixed invoices with individual refund lines stay as
        ``purchaseinvoice`` and keep the negative signs.
        """
        items: list[dict[str, Any]] = []
        net_total = Decimal("0.00")
        tax_total = Decimal("0.00")
        for pos in invoice.positionen:
            net = _quantize(pos.gesamtpreis_netto)
            tax = _quantize(pos.gesamtpreis_netto * pos.ust_satz_prozent / Decimal("100"))
            items.append(
                {
                    "amount": _decimal_to_float(net),
                    "taxAmount": _decimal_to_float(tax),
                    "taxRatePercent": float(pos.ust_satz_prozent),
                    "categoryId": DEFAULT_CATEGORY_ID,
                }
            )
            net_total += net
            tax_total += tax

        is_credit_note = net_total + tax_total < Decimal("0")
        if is_credit_note:
            for it in items:
                it["amount"] = _decimal_to_float(_quantize(Decimal(str(it["amount"])) * -1))
                it["taxAmount"] = _decimal_to_float(_quantize(Decimal(str(it["taxAmount"])) * -1))
            net_total = -net_total
            tax_total = -tax_total

        gross_total = _quantize(net_total + tax_total)
        voucher_type = "purchasecreditnote" if is_credit_note else "purchaseinvoice"

        return {
            "type": voucher_type,
            "voucherNumber": invoice.rechnungsnummer,
            "voucherDate": _to_lexware_datetime(invoice.rechnungsdatum),
            "dueDate": _to_lexware_datetime(invoice.faelligkeitsdatum),
            "totalGrossAmount": _decimal_to_float(gross_total),
            "totalTaxAmount": _decimal_to_float(tax_total),
            "taxType": "net",
            "useCollectiveContact": False,
            "contactId": contact_id,
            "remark": invoice.zahlungsbedingungen or "",
            "voucherItems": items,
        }

    # ─── File attachment ───────────────────────────────────────────────────────

    def _attach_file(self, voucher_id: str, file_path: Path) -> None:
        url = f"{self._base_url}/vouchers/{voucher_id}/files"
        self._rate_limiter.wait()
        with file_path.open("rb") as fh:
            try:
                response = self._client.post(
                    url,
                    files={
                        "file": (
                            file_path.name,
                            fh,
                            _guess_mime(file_path),
                        )
                    },
                )
            except httpx.HTTPError as exc:
                raise LexwareError(f"File attach network error: {exc}") from exc

        if not response.is_success:
            raise LexwareError(
                f"File attach failed: {response.status_code}",
                status=response.status_code,
                body=response.text[:500],
                request_id=response.headers.get("x-request-id"),
            )

    # ─── Generic request layer ─────────────────────────────────────────────────

    @retry(
        retry=retry_if_exception_type((httpx.TimeoutException, httpx.ConnectError)),
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=1, max=4),
        reraise=True,
    )
    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json: dict[str, Any] | None = None,
    ) -> httpx.Response:
        self._rate_limiter.wait()
        url = f"{self._base_url}{path}"
        headers = {"Content-Type": "application/json"} if json is not None else None
        try:
            response = self._client.request(method, url, params=params, json=json, headers=headers)
        except httpx.HTTPError as exc:
            raise LexwareError(f"Lexware request failed: {exc}") from exc

        if response.status_code in _RETRYABLE_STATUS:
            raise LexwareError(
                f"Lexware {response.status_code}: {response.text[:300]}",
                status=response.status_code,
                body=response.text[:500],
                request_id=response.headers.get("x-request-id"),
            )
        if not response.is_success:
            raise LexwareError(
                f"Lexware {response.status_code}: {response.text[:300]}",
                status=response.status_code,
                body=response.text[:500],
                request_id=response.headers.get("x-request-id"),
            )
        return response

    @staticmethod
    def _parse_json(response: httpx.Response) -> dict[str, Any]:
        try:
            data = response.json()
        except ValueError as exc:
            raise LexwareError(f"Lexware non-JSON body: {exc}") from exc
        if not isinstance(data, dict):
            raise LexwareError(f"Lexware unexpected JSON shape: {type(data).__name__}")
        return data


# ─── Helpers ───────────────────────────────────────────────────────────────────


def _normalize_vat(vat: str | None) -> str:
    """Normalize a VAT id for equality comparison.

    Strips, uppercases, and removes spaces / dots / dashes so that the same id
    matches across formatting variants seen in DE/AT/CH/EU practice:
    ``DE 123 456 789``, ``ATU12345678``, ``CHE-123.456.789``, etc.
    """
    if not vat:
        return ""
    out = vat.strip().upper()
    for ch in (" ", ".", "-"):
        out = out.replace(ch, "")
    return out


def _normalize_name(name: str | None) -> str:
    """Normalize a company name: strip, casefold, collapse internal whitespace."""
    if not name:
        return ""
    return " ".join(name.split()).casefold()


def _company_field(contact: dict[str, Any], field: str) -> str | None:
    """Return ``contact["company"][field]`` if both layers exist, else None."""
    company = contact.get("company")
    if not isinstance(company, dict):
        return None
    value = company.get(field)
    return value if isinstance(value, str) else None


_CENT = Decimal("0.01")


def _quantize(value: Decimal) -> Decimal:
    """Round a money amount to 2 decimals with ROUND_HALF_UP.

    Lexware rejects sums that disagree with item-level rounding by ≥0.01.
    Keeping the result as ``Decimal`` lets callers add several quantized
    values without re-introducing binary-float drift before the JSON cast.
    """
    return value.quantize(_CENT, rounding=ROUND_HALF_UP)


def _decimal_to_float(value: Decimal) -> float:
    """Convert a quantized Decimal to ``float`` for JSON serialization."""
    return float(value)


def _q2(value: Decimal) -> float:
    """Backwards-compatible helper retained for any external caller."""
    return _decimal_to_float(_quantize(value))


def _to_lexware_datetime(value: date | None) -> str | None:
    if value is None:
        return None
    return datetime.combine(value, dtime.min, tzinfo=UTC).isoformat()


def _guess_mime(path: Path) -> str:
    suffix = path.suffix.lower()
    return {
        ".pdf": "application/pdf",
        ".xml": "application/xml",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".png": "image/png",
        ".tif": "image/tiff",
        ".tiff": "image/tiff",
    }.get(suffix, "application/octet-stream")


__all__ = [
    "DEFAULT_CATEGORY_ID",
    "LexwareClient",
    "LexwareConfigError",
    "LexwareError",
    "LexwareUploadResult",
]
