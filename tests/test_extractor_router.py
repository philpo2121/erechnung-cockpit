"""Routing tests — InvoiceExtractor must dispatch to the right backend per format."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from src.config import get_settings
from src.extractor_router import InvoiceExtractor
from src.models import (
    Adresse,
    Empfaenger,
    InvoiceData,
    Lieferant,
)
from src.xml_extractor import ExtractionError


def _stub_invoice(method: str = "vision") -> InvoiceData:
    return InvoiceData(
        rechnungsnummer="STUB",
        rechnungsdatum=__import__("datetime").date(2024, 1, 1),
        waehrung="EUR",
        lieferant=Lieferant(adresse=Adresse(name="Stub")),
        empfaenger=Empfaenger(adresse=Adresse(name="Stub")),
        positionen=[],
        summe_netto=__import__("decimal").Decimal("0"),
        summe_ust=__import__("decimal").Decimal("0"),
        summe_brutto=__import__("decimal").Decimal("0"),
        extraction_method=method,  # type: ignore[arg-type]
    )


class TestRouting:
    def test_xrechnung_routes_to_xml_extractor(self, ubl_invoice_xml: Path, tmp_path: Path) -> None:
        settings = get_settings().model_copy(update={"cost_log_path": tmp_path / "costs.jsonl"})
        extractor = InvoiceExtractor(settings)
        with (
            patch("src.extractor_router.extract_xrechnung") as xml_mock,
            patch("src.extractor_router.extract_zugferd") as zug_mock,
        ):
            xml_mock.return_value = _stub_invoice("xml_ubl")
            extractor.extract(ubl_invoice_xml)
            xml_mock.assert_called_once_with(ubl_invoice_xml)
            zug_mock.assert_not_called()

    def test_pdf_only_routes_to_vision(self, hello_pdf: Path, tmp_path: Path) -> None:
        settings = get_settings().model_copy(update={"cost_log_path": tmp_path / "costs.jsonl"})
        extractor = InvoiceExtractor(settings)
        fake_vision = MagicMock()
        fake_vision.extract_from_pdf.return_value = _stub_invoice()
        with patch.object(InvoiceExtractor, "_vision_extractor", return_value=fake_vision):
            extractor.extract(hello_pdf)
        fake_vision.extract_from_pdf.assert_called_once_with(hello_pdf)

    def test_image_routes_to_vision_image(self, png_file: Path, tmp_path: Path) -> None:
        settings = get_settings().model_copy(update={"cost_log_path": tmp_path / "costs.jsonl"})
        extractor = InvoiceExtractor(settings)
        fake_vision = MagicMock()
        fake_vision.extract_from_image.return_value = _stub_invoice()
        with patch.object(InvoiceExtractor, "_vision_extractor", return_value=fake_vision):
            extractor.extract(png_file)
        fake_vision.extract_from_image.assert_called_once_with(png_file)

    def test_unknown_format_raises(self, empty_file: Path, tmp_path: Path) -> None:
        settings = get_settings().model_copy(update={"cost_log_path": tmp_path / "costs.jsonl"})
        extractor = InvoiceExtractor(settings)
        with pytest.raises(ExtractionError, match="Cannot extract"):
            extractor.extract(empty_file)

    def test_force_vision_overrides_xml(self, ubl_invoice_xml: Path, tmp_path: Path) -> None:
        # XML files have detection format XRECHNUNG_XML, but force_vision should
        # bypass the XML extractor and call the image branch (XML isn't a PDF).
        settings = get_settings().model_copy(update={"cost_log_path": tmp_path / "costs.jsonl"})
        extractor = InvoiceExtractor(settings)
        fake_vision = MagicMock()
        fake_vision.extract_from_image.return_value = _stub_invoice()
        with patch.object(InvoiceExtractor, "_vision_extractor", return_value=fake_vision):
            extractor.extract(ubl_invoice_xml, force_vision=True)
        fake_vision.extract_from_image.assert_called_once()
