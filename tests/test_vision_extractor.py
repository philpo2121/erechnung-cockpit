"""Vision extractor tests — fully mocked (no real Anthropic calls)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import anthropic
import pytest

from src.config import get_settings
from src.cost_tracker import CostTracker
from src.vision_extractor import VisionExtractionError, VisionExtractor


def _fake_message(
    *,
    tool_input: dict | None = None,
    stop_reason: str = "tool_use",
    input_tokens: int = 1234,
    output_tokens: int = 567,
) -> SimpleNamespace:
    """Build a fake anthropic.types.Message that quacks like the real thing."""
    if tool_input is None:
        tool_input = _GOOD_PAYLOAD
    block = SimpleNamespace(type="tool_use", name="extract_invoice_data", input=tool_input)
    usage = SimpleNamespace(input_tokens=input_tokens, output_tokens=output_tokens)
    return SimpleNamespace(content=[block], usage=usage, stop_reason=stop_reason)


_GOOD_PAYLOAD: dict = {
    "rechnungsnummer": "VR-2025-001",
    "rechnungsdatum": "2025-01-15",
    "faelligkeitsdatum": "2025-02-14",
    "waehrung": "EUR",
    "lieferant": {
        "name": "Müller Maschinenbau GmbH",
        "strasse": "Industriestraße 12",
        "plz": "10115",
        "ort": "Berlin",
        "land_iso": "DE",
        "ust_id": "DE123456789",
        "iban": "DE75 5121 0800 1245 1261 99",
    },
    "empfaenger": {
        "name": "ACME GmbH",
        "plz": "20095",
        "ort": "Hamburg",
        "land_iso": "DE",
    },
    "positionen": [
        {
            "pos_nummer": 1,
            "beschreibung": "Beratungsleistung",
            "menge": "10",
            "einheit": "h",
            "einzelpreis_netto": "150.00",
            "gesamtpreis_netto": "1500.00",
            "ust_satz_prozent": "19",
        }
    ],
    "summe_netto": "1500.00",
    "summe_ust": "285.00",
    "summe_brutto": "1785.00",
    "confidence": 0.92,
}


@pytest.fixture
def vision(tmp_path: Path) -> VisionExtractor:
    settings = get_settings().model_copy(update={"cost_log_path": tmp_path / "costs.jsonl"})
    tracker = CostTracker(settings.cost_log_path, usd_eur_rate=settings.usd_eur_rate)
    return VisionExtractor(settings, tracker)


class TestExtractFromPdfMocked:
    def test_happy_path(self, vision: VisionExtractor, hello_pdf: Path) -> None:
        with patch.object(vision, "_send_to_claude", return_value=_fake_message()):
            invoice = vision.extract_from_pdf(hello_pdf)
        assert invoice.rechnungsnummer == "VR-2025-001"
        assert invoice.rechnungsdatum == date(2025, 1, 15)
        assert invoice.summe_brutto == Decimal("1785.00")
        assert invoice.lieferant.iban == "DE75512108001245126199"
        assert invoice.extraction_method == "vision"
        assert invoice.extraction_confidence == pytest.approx(0.92)
        assert invoice.raw_source_path == str(hello_pdf)

    def test_costs_are_tracked(self, vision: VisionExtractor, hello_pdf: Path) -> None:
        with patch.object(vision, "_send_to_claude", return_value=_fake_message()):
            vision.extract_from_pdf(hello_pdf)
        assert vision._cost_tracker is not None
        report = vision._cost_tracker.report("today")
        assert report.total_calls == 1
        assert report.total_input_tokens == 1234
        assert report.total_output_tokens == 567

    def test_missing_tool_use_raises(self, vision: VisionExtractor, hello_pdf: Path) -> None:
        empty = SimpleNamespace(
            content=[SimpleNamespace(type="text", text="hello")],
            usage=SimpleNamespace(input_tokens=10, output_tokens=5),
            stop_reason="end_turn",
        )
        with (
            patch.object(vision, "_send_to_claude", return_value=empty),
            pytest.raises(VisionExtractionError, match="No extract"),
        ):
            vision.extract_from_pdf(hello_pdf)

    def test_payload_missing_required_field_raises(
        self, vision: VisionExtractor, hello_pdf: Path
    ) -> None:
        bad = {**_GOOD_PAYLOAD}
        del bad["lieferant"]
        with (
            patch.object(vision, "_send_to_claude", return_value=_fake_message(tool_input=bad)),
            pytest.raises(VisionExtractionError, match="lieferant"),
        ):
            vision.extract_from_pdf(hello_pdf)


class TestExtractFromImageMocked:
    def test_image_path(self, vision: VisionExtractor, png_file: Path) -> None:
        with patch.object(vision, "_send_to_claude", return_value=_fake_message()):
            invoice = vision.extract_from_image(png_file)
        assert invoice.extraction_method == "vision"


class TestRetryLogic:
    def test_retries_on_rate_limit_then_succeeds(
        self, vision: VisionExtractor, hello_pdf: Path
    ) -> None:
        rate_limit = anthropic.RateLimitError(
            message="too many requests",
            response=MagicMock(),
            body={"error": {"message": "too many"}},
        )
        side_effects = [rate_limit, _fake_message()]
        with patch.object(vision._client.messages, "create", side_effect=side_effects):
            invoice = vision.extract_from_pdf(hello_pdf)
        assert invoice.rechnungsnummer == "VR-2025-001"

    def test_does_not_retry_on_auth_error(self, vision: VisionExtractor, hello_pdf: Path) -> None:
        auth_err = anthropic.AuthenticationError(
            message="bad key",
            response=MagicMock(),
            body={"error": {"message": "bad"}},
        )
        with (
            patch.object(vision._client.messages, "create", side_effect=auth_err) as call,
            pytest.raises(anthropic.AuthenticationError),
        ):
            vision.extract_from_pdf(hello_pdf)
        # Auth errors must NOT trigger retries (no exponential back-off).
        assert call.call_count == 1


class TestPdfRendering:
    def test_renders_at_most_max_pages(self, vision: VisionExtractor, hello_pdf: Path) -> None:
        # hello_pdf is 1 page; ensure we don't crash on smaller-than-cap PDFs.
        b64_pages = vision._render_pdf_to_pngs(hello_pdf)
        assert 1 <= len(b64_pages) <= vision._max_pages
        # Validate base64 round-trip
        import base64

        png = base64.b64decode(b64_pages[0])
        assert png[:8] == b"\x89PNG\r\n\x1a\n"


class TestMissingApiKey:
    def test_init_without_key_raises(self) -> None:
        from pydantic import SecretStr

        s = get_settings().model_copy(update={"anthropic_api_key": SecretStr("")})
        with pytest.raises(VisionExtractionError, match="ANTHROPIC_API_KEY"):
            VisionExtractor(s)
