"""Claude Vision-based extractor for PDFs and images.

Renders PDFs to PNG via pypdfium2, downscales to Anthropic's recommended
max edge length, and forces structured output via tool-use.
"""

from __future__ import annotations

import base64
import io
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Final

import anthropic
import pypdfium2 as pdfium
import structlog
from PIL import Image
from tenacity import (
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

from src.config import Settings
from src.cost_tracker import CostTracker
from src.models import (
    Adresse,
    Empfaenger,
    InvoiceData,
    Lieferant,
    Position,
)

logger = structlog.get_logger(__name__)


SYSTEM_PROMPT: Final[str] = """\
Du bist ein präziser Extraktor für deutsche B2B-Eingangsrechnungen.
Deine Aufgabe: Aus einer Rechnungs-Bilddarstellung strukturierte Daten extrahieren.

REGELN:
1. Extrahiere NUR was tatsächlich auf der Rechnung steht. Erfinde nichts.
2. Wenn ein Feld unklar oder nicht erkennbar ist → null zurückgeben.
3. Beträge als String mit Dezimalpunkt: "1234.56" (nicht "1.234,56")
4. Daten im ISO-Format: "2025-01-15"
5. USt-Sätze als Zahl ohne %-Zeichen: "19", "7", "0"
6. Alle Positionen einzeln aufzählen, auch wenn 20+ Stück
7. Bei Anschriften: Name, Straße+Nr, PLZ Ort, Land separat extrahieren
8. IBAN ohne Leerzeichen: "DE12500105170648489890"
9. USt-IdNr: mit Länderpräfix, ohne Leerzeichen: "DE123456789"

CONFIDENCE-SCORE:
Gib einen confidence-Score zwischen 0.0 und 1.0 zurück:
- 1.0 = Rechnung ist gestochen scharf, alle Felder klar lesbar
- 0.7-0.9 = leicht unscharf oder schiefes Layout, aber alles lesbar
- 0.4-0.6 = einige Felder mussten geraten werden
- <0.4 = große Teile unklar, manuelle Prüfung dringend nötig

Verwende das Tool extract_invoice_data um die Daten zu liefern.
"""


EXTRACT_TOOL: Final[dict[str, Any]] = {
    "name": "extract_invoice_data",
    "description": (
        "Liefert die strukturierten Rechnungsdaten. Felder, die nicht erkennbar "
        "sind, sollen als null gesetzt werden. Geldbeträge und USt-Sätze als "
        "Strings mit Dezimalpunkt; Daten im ISO-Format YYYY-MM-DD."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "rechnungsnummer": {"type": "string"},
            "rechnungsdatum": {"type": "string", "description": "ISO-Datum YYYY-MM-DD"},
            "liefer_oder_leistungsdatum": {"type": ["string", "null"]},
            "faelligkeitsdatum": {"type": ["string", "null"]},
            "waehrung": {"type": "string", "default": "EUR"},
            "lieferant": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "strasse": {"type": ["string", "null"]},
                    "plz": {"type": ["string", "null"]},
                    "ort": {"type": ["string", "null"]},
                    "land_iso": {"type": ["string", "null"]},
                    "ust_id": {"type": ["string", "null"]},
                    "steuer_nr": {"type": ["string", "null"]},
                    "iban": {"type": ["string", "null"]},
                    "bic": {"type": ["string", "null"]},
                },
                "required": ["name"],
            },
            "empfaenger": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "strasse": {"type": ["string", "null"]},
                    "plz": {"type": ["string", "null"]},
                    "ort": {"type": ["string", "null"]},
                    "land_iso": {"type": ["string", "null"]},
                    "ust_id": {"type": ["string", "null"]},
                },
                "required": ["name"],
            },
            "positionen": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "pos_nummer": {"type": "integer"},
                        "beschreibung": {"type": "string"},
                        "menge": {"type": "string"},
                        "einheit": {"type": ["string", "null"]},
                        "einzelpreis_netto": {"type": "string"},
                        "gesamtpreis_netto": {"type": "string"},
                        "ust_satz_prozent": {"type": "string"},
                    },
                    "required": [
                        "pos_nummer",
                        "beschreibung",
                        "menge",
                        "einzelpreis_netto",
                        "gesamtpreis_netto",
                        "ust_satz_prozent",
                    ],
                },
            },
            "summe_netto": {"type": "string"},
            "summe_ust": {"type": "string"},
            "summe_brutto": {"type": "string"},
            "zahlungsbedingungen": {"type": ["string", "null"]},
            "confidence": {
                "type": "number",
                "minimum": 0.0,
                "maximum": 1.0,
                "description": "Vertrauen in die Extraktion (0.0-1.0)",
            },
        },
        "required": [
            "rechnungsnummer",
            "rechnungsdatum",
            "lieferant",
            "empfaenger",
            "positionen",
            "summe_netto",
            "summe_ust",
            "summe_brutto",
            "confidence",
        ],
    },
}


class VisionExtractionError(Exception):
    """Raised when Claude Vision cannot produce valid invoice data."""


_RETRYABLE_API_ERRORS = (
    anthropic.RateLimitError,
    anthropic.APITimeoutError,
    anthropic.APIConnectionError,
    anthropic.InternalServerError,
)


class VisionExtractor:
    """Extract invoice data from PDFs and images via Claude Vision."""

    def __init__(self, settings: Settings, cost_tracker: CostTracker | None = None) -> None:
        """Initialize the extractor.

        Args:
            settings: Application settings (API key, model, timeouts).
            cost_tracker: Optional cost tracker; if ``None``, costs are not logged.

        Raises:
            VisionExtractionError: If ``ANTHROPIC_API_KEY`` is missing.
        """
        api_key = settings.anthropic_api_key.get_secret_value()
        if not api_key:
            raise VisionExtractionError("ANTHROPIC_API_KEY is not set")
        self._client = anthropic.Anthropic(
            api_key=api_key,
            timeout=settings.vision_timeout_seconds,
        )
        self._model = settings.vision_model
        self._max_pages = settings.vision_max_pages
        self._long_edge_px = settings.vision_image_long_edge_px
        self._cost_tracker = cost_tracker

    # ─── Public API ────────────────────────────────────────────────────────────

    def extract_from_pdf(self, pdf_path: Path) -> InvoiceData:
        """Render *pdf_path* to PNGs and extract invoice data."""
        if not pdf_path.exists():
            raise VisionExtractionError(f"PDF not found: {pdf_path}")
        images_b64 = self._render_pdf_to_pngs(pdf_path)
        if not images_b64:
            raise VisionExtractionError(f"PDF has no renderable pages: {pdf_path}")
        invoice = self._call_claude(images_b64, source_path=pdf_path)
        return invoice

    def extract_from_image(self, image_path: Path) -> InvoiceData:
        """Resize *image_path* and extract invoice data."""
        if not image_path.exists():
            raise VisionExtractionError(f"Image not found: {image_path}")
        with Image.open(image_path) as img:
            png_bytes = self._image_to_png_bytes(img)
        b64 = base64.standard_b64encode(png_bytes).decode("ascii")
        return self._call_claude([b64], source_path=image_path)

    # ─── PDF rendering ─────────────────────────────────────────────────────────

    def _render_pdf_to_pngs(self, pdf_path: Path) -> list[str]:
        """Render up to ``vision_max_pages`` pages of *pdf_path* to PNG (base64)."""
        out: list[str] = []
        pdf = pdfium.PdfDocument(str(pdf_path))
        try:
            page_count = min(len(pdf), self._max_pages)
            scale = 200 / 72  # 200 DPI starting point; we downscale below
            for idx in range(page_count):
                page = pdf[idx]
                bitmap = page.render(scale=scale)
                pil_img = bitmap.to_pil()
                png_bytes = self._image_to_png_bytes(pil_img)
                out.append(base64.standard_b64encode(png_bytes).decode("ascii"))
                logger.debug(
                    "pdf_page_rendered",
                    page=idx,
                    bytes=len(png_bytes),
                )
        finally:
            pdf.close()
        return out

    def _image_to_png_bytes(self, img: Image.Image) -> bytes:
        """Convert *img* to PNG bytes, downscaling to ``long_edge_px`` if larger."""
        if img.mode not in ("RGB", "L"):
            img = img.convert("RGB")
        long_edge = max(img.size)
        if long_edge > self._long_edge_px:
            ratio = self._long_edge_px / long_edge
            new_size = (int(img.size[0] * ratio), int(img.size[1] * ratio))
            img = img.resize(new_size, Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        img.save(buf, format="PNG", optimize=True)
        return buf.getvalue()

    # ─── Claude call ───────────────────────────────────────────────────────────

    @retry(
        retry=retry_if_exception_type(_RETRYABLE_API_ERRORS),
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=2, min=2, max=8),
        reraise=True,
    )
    def _send_to_claude(self, images_b64: list[str]) -> anthropic.types.Message:
        """Single Anthropic call with retry on transient errors."""
        content: list[dict[str, Any]] = [
            {
                "type": "image",
                "source": {
                    "type": "base64",
                    "media_type": "image/png",
                    "data": img,
                },
            }
            for img in images_b64
        ]
        content.append(
            {
                "type": "text",
                "text": (
                    "Extrahiere die Rechnungsdaten aus den oben gezeigten "
                    "Bild-Seiten. Verwende ausschließlich das Tool "
                    "extract_invoice_data."
                ),
            }
        )
        # The SDK's overload set is too narrow for our generic dict payloads;
        # arguments are correct at runtime — see Anthropic API docs.
        message: anthropic.types.Message = self._client.messages.create(  # type: ignore[call-overload]
            model=self._model,
            max_tokens=4096,
            system=SYSTEM_PROMPT,
            tools=[EXTRACT_TOOL],
            tool_choice={"type": "tool", "name": "extract_invoice_data"},
            messages=[{"role": "user", "content": content}],
        )
        return message

    def _call_claude(self, images_b64: list[str], *, source_path: Path) -> InvoiceData:
        """Send images to Claude, parse tool-use response, build InvoiceData."""
        logger.info(
            "vision_call_start",
            file=str(source_path),
            pages=len(images_b64),
            model=self._model,
        )
        response = self._send_to_claude(images_b64)

        if self._cost_tracker is not None:
            self._cost_tracker.track(
                model=self._model,
                input_tokens=response.usage.input_tokens,
                output_tokens=response.usage.output_tokens,
                image_count=len(images_b64),
                operation=f"vision_extract:{source_path.suffix.lstrip('.')}",
            )

        tool_payload = self._extract_tool_payload(response)
        invoice = self._build_invoice(tool_payload, source_path=source_path)
        logger.info(
            "vision_call_done",
            file=str(source_path),
            confidence=invoice.extraction_confidence,
            input_tokens=response.usage.input_tokens,
            output_tokens=response.usage.output_tokens,
        )
        return invoice

    # ─── Response parsing ──────────────────────────────────────────────────────

    @staticmethod
    def _extract_tool_payload(response: anthropic.types.Message) -> dict[str, Any]:
        for block in response.content:
            if block.type == "tool_use" and block.name == "extract_invoice_data":
                payload = block.input
                if not isinstance(payload, dict):
                    raise VisionExtractionError(
                        f"Tool input is not a dict: {type(payload).__name__}"
                    )
                return payload
        raise VisionExtractionError(
            f"No extract_invoice_data tool call in response (stop_reason={response.stop_reason!r})"
        )

    def _build_invoice(self, payload: dict[str, Any], *, source_path: Path) -> InvoiceData:
        try:
            lieferant_raw = payload["lieferant"]
            empfaenger_raw = payload["empfaenger"]
            positionen_raw = payload["positionen"]
        except KeyError as exc:
            raise VisionExtractionError(
                f"Tool payload missing required key: {exc.args[0]}"
            ) from exc

        lieferant = Lieferant(
            adresse=Adresse(
                name=lieferant_raw.get("name") or "",
                strasse=lieferant_raw.get("strasse"),
                plz=lieferant_raw.get("plz"),
                ort=lieferant_raw.get("ort"),
                land_iso=lieferant_raw.get("land_iso"),
            ),
            ust_id=lieferant_raw.get("ust_id"),
            steuer_nr=lieferant_raw.get("steuer_nr"),
            iban=_clean_iban(lieferant_raw.get("iban")),
            bic=lieferant_raw.get("bic"),
        )
        empfaenger = Empfaenger(
            adresse=Adresse(
                name=empfaenger_raw.get("name") or "",
                strasse=empfaenger_raw.get("strasse"),
                plz=empfaenger_raw.get("plz"),
                ort=empfaenger_raw.get("ort"),
                land_iso=empfaenger_raw.get("land_iso"),
            ),
            ust_id=empfaenger_raw.get("ust_id"),
        )
        positionen: list[Position] = []
        for raw in positionen_raw:
            try:
                positionen.append(
                    Position(
                        pos_nummer=int(raw["pos_nummer"]),
                        beschreibung=raw["beschreibung"],
                        menge=_to_decimal(raw["menge"]),
                        einheit=raw.get("einheit"),
                        einzelpreis_netto=_to_decimal(raw["einzelpreis_netto"]),
                        gesamtpreis_netto=_to_decimal(raw["gesamtpreis_netto"]),
                        ust_satz_prozent=_to_decimal(raw["ust_satz_prozent"]),
                    )
                )
            except (KeyError, ValueError) as exc:
                raise VisionExtractionError(f"Cannot parse position {raw!r}: {exc}") from exc

        confidence = float(payload.get("confidence", 0.5))
        confidence = max(0.0, min(1.0, confidence))

        return InvoiceData(
            rechnungsnummer=str(payload["rechnungsnummer"]),
            rechnungsdatum=_parse_date(payload["rechnungsdatum"]),
            liefer_oder_leistungsdatum=_parse_optional_date(
                payload.get("liefer_oder_leistungsdatum")
            ),
            faelligkeitsdatum=_parse_optional_date(payload.get("faelligkeitsdatum")),
            waehrung=str(payload.get("waehrung") or "EUR"),
            lieferant=lieferant,
            empfaenger=empfaenger,
            positionen=positionen,
            summe_netto=_to_decimal(payload["summe_netto"]),
            summe_ust=_to_decimal(payload["summe_ust"]),
            summe_brutto=_to_decimal(payload["summe_brutto"]),
            zahlungsbedingungen=payload.get("zahlungsbedingungen"),
            extraction_method="vision",
            extraction_confidence=confidence,
            raw_source_path=str(source_path),
        )


# ─── Helpers ───────────────────────────────────────────────────────────────────


def _to_decimal(value: Any) -> Decimal:
    if value is None:
        raise VisionExtractionError("Decimal field is null")
    text = str(value).strip().replace(" ", "").replace(",", ".")
    if text.endswith("%"):
        text = text[:-1]
    try:
        return Decimal(text)
    except InvalidOperation as exc:
        raise VisionExtractionError(f"Cannot parse decimal {value!r}") from exc


def _parse_date(value: Any) -> date:
    if value is None:
        raise VisionExtractionError("Required date is null")
    try:
        return date.fromisoformat(str(value))
    except ValueError as exc:
        raise VisionExtractionError(f"Cannot parse date {value!r}") from exc


def _parse_optional_date(value: Any) -> date | None:
    if value is None or value == "":
        return None
    try:
        return date.fromisoformat(str(value))
    except ValueError:
        return None


def _clean_iban(value: Any) -> str | None:
    if value is None:
        return None
    return str(value).replace(" ", "").upper() or None


__all__ = [
    "EXTRACT_TOOL",
    "SYSTEM_PROMPT",
    "VisionExtractionError",
    "VisionExtractor",
]
