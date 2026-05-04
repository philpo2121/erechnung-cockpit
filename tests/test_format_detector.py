"""Format detector unit + integration tests."""

from __future__ import annotations

from pathlib import Path

import pytest

from src.format_detector import detect_format
from src.models import InvoiceFormat


class TestXRechnungDetection:
    """XRechnung XML (UBL or CII) classification."""

    def test_ubl_namespace_detected(self, ubl_invoice_xml: Path) -> None:
        result = detect_format(ubl_invoice_xml)
        assert result.format is InvoiceFormat.XRECHNUNG_XML
        assert result.confidence == 1.0
        assert result.details.xml_namespace == (
            "urn:oasis:names:specification:ubl:schema:xsd:Invoice-2"
        )

    def test_cii_namespace_detected(self, cii_invoice_xml: Path) -> None:
        result = detect_format(cii_invoice_xml)
        assert result.format is InvoiceFormat.XRECHNUNG_XML
        assert result.confidence == 1.0
        assert result.details.xml_namespace == (
            "urn:un:unece:uncefact:data:standard:CrossIndustryInvoice:100"
        )

    def test_real_testsuite_files(self, sample_files: dict[str, Path]) -> None:
        """Optional smoke test against KoSIT testsuite files if present."""
        candidates = [sample_files["xrechnung_ubl"], sample_files["xrechnung_cii"]]
        present = [p for p in candidates if p.exists()]
        if not present:
            pytest.skip(
                "KoSIT XRechnung testsuite files not found under TEST_DATA_DIR — "
                "fetch from https://github.com/itplr-kosit/xrechnung-testsuite"
            )
        for path in present:
            result = detect_format(path)
            assert result.format is InvoiceFormat.XRECHNUNG_XML

    def test_unknown_xml_namespace_is_unknown(self, unknown_xml: Path) -> None:
        result = detect_format(unknown_xml)
        assert result.format is InvoiceFormat.UNKNOWN
        assert result.confidence == 0.0


class TestZUGFeRDDetection:
    """ZUGFeRD/Factur-X PDF classification."""

    def test_zugferd_sample_if_available(self, sample_files: dict[str, Path]) -> None:
        path = sample_files["zugferd_sample"]
        if not path.exists():
            pytest.skip(
                f"No ZUGFeRD sample PDF at {path}. Drop a Factur-X PDF there to enable this test."
            )
        result = detect_format(path)
        assert result.format is InvoiceFormat.ZUGFERD_PDF
        assert result.details.has_embedded_xml is True
        assert result.details.embedded_xml_filename is not None


class TestPDFOnlyDetection:
    """Plain PDF (no embedded invoice XML) classification."""

    def test_blank_pdf_is_pdf_only(self, hello_pdf: Path) -> None:
        result = detect_format(hello_pdf)
        assert result.format is InvoiceFormat.PDF_ONLY
        assert result.confidence == pytest.approx(0.9)
        assert result.details.pdf_page_count == 1
        assert result.details.has_embedded_xml is False


class TestImageDetection:
    """Image (JPG/PNG/TIFF) classification."""

    def test_png_detected(self, png_file: Path) -> None:
        result = detect_format(png_file)
        assert result.format is InvoiceFormat.IMAGE
        assert result.confidence == 1.0
        assert result.details.mime_type == "image/png"


class TestErrorCases:
    """Robustness against bad / missing input."""

    def test_missing_file_raises(self, tmp_path: Path) -> None:
        with pytest.raises(FileNotFoundError):
            detect_format(tmp_path / "does-not-exist.xml")

    def test_empty_file_returns_unknown(self, empty_file: Path) -> None:
        result = detect_format(empty_file)
        assert result.format is InvoiceFormat.UNKNOWN

    def test_empty_xml_returns_unknown(self, empty_xml: Path) -> None:
        result = detect_format(empty_xml)
        assert result.format is InvoiceFormat.UNKNOWN
        assert result.details.error is not None

    def test_corrupt_xml_returns_unknown(self, corrupt_xml: Path) -> None:
        result = detect_format(corrupt_xml)
        assert result.format is InvoiceFormat.UNKNOWN
        assert result.details.error is not None
        assert "XML parse error" in result.details.error

    def test_corrupt_pdf_returns_unknown_or_pdf_only(self, corrupt_pdf: Path) -> None:
        # Depending on libmagic version a malformed file may not be sniffed as PDF;
        # in that case we still expect a non-crashing UNKNOWN result.
        result = detect_format(corrupt_pdf)
        assert result.format in {InvoiceFormat.UNKNOWN, InvoiceFormat.PDF_ONLY}
