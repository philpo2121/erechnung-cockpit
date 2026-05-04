"""PipelineOrchestrator tests."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import pytest

from src.config import get_settings
from src.models import (
    Adresse,
    Empfaenger,
    InvoiceData,
    Lieferant,
    Position,
    ValidationIssue,
    ValidationResult,
    ValidationSeverity,
)
from src.pipeline import PipelineOrchestrator


def _good_invoice(method: str = "vision", confidence: float = 0.95) -> InvoiceData:
    return InvoiceData(
        rechnungsnummer="INV-1",
        rechnungsdatum=date(2024, 1, 1),
        waehrung="EUR",
        lieferant=Lieferant(adresse=Adresse(name="Seller")),
        empfaenger=Empfaenger(adresse=Adresse(name="Buyer")),
        positionen=[
            Position(
                pos_nummer=1,
                beschreibung="Item",
                menge=Decimal("10"),
                einzelpreis_netto=Decimal("10"),
                gesamtpreis_netto=Decimal("100"),
                ust_satz_prozent=Decimal("19"),
            )
        ],
        summe_netto=Decimal("100"),
        summe_ust=Decimal("19"),
        summe_brutto=Decimal("119"),
        extraction_method=method,  # type: ignore[arg-type]
        extraction_confidence=confidence,
    )


def _stub_validation_pass() -> ValidationResult:
    return ValidationResult(
        is_valid=True,
        schema_valid=True,
        business_valid=True,
        issues=[],
        validator_version="KoSIT 1.6.2",
        duration_ms=42,
    )


def _stub_validation_fail() -> ValidationResult:
    return ValidationResult(
        is_valid=False,
        schema_valid=True,
        business_valid=False,
        issues=[
            ValidationIssue(
                severity=ValidationSeverity.ERROR,
                code="schematron",
                message="bad totals",
            )
        ],
        validator_version="KoSIT 1.6.2",
        duration_ms=50,
    )


@pytest.fixture
def settings(tmp_path: Path):
    return get_settings().model_copy(update={"cost_log_path": tmp_path / "costs.jsonl"})


class TestStatusOk:
    def test_xrechnung_valid_kosit_returns_ok(self, settings, ubl_invoice_xml: Path) -> None:
        orchestrator = PipelineOrchestrator(settings)
        with (
            patch("src.pipeline.detect_format") as detect_mock,
            patch.object(
                orchestrator._extractor, "extract", return_value=_good_invoice("xml_ubl", 1.0)
            ),
            patch.object(orchestrator, "_maybe_validate", return_value=_stub_validation_pass()),
        ):
            from src.models import DetectionDetails, DetectionResult, InvoiceFormat

            detect_mock.return_value = DetectionResult(
                file_path=str(ubl_invoice_xml),
                format=InvoiceFormat.XRECHNUNG_XML,
                confidence=1.0,
                details=DetectionDetails(mime_type="text/xml", file_size_bytes=200),
            )
            result = orchestrator.run(ubl_invoice_xml)
        assert result.pipeline_status == "ok"
        assert result.requires_human_review is False
        assert result.validation is not None and result.validation.is_valid

    def test_vision_high_confidence_no_validation_returns_ok(
        self, settings, hello_pdf: Path
    ) -> None:
        orchestrator = PipelineOrchestrator(settings)
        with patch.object(
            orchestrator._extractor, "extract", return_value=_good_invoice("vision", 0.95)
        ):
            result = orchestrator.run(hello_pdf)
        assert result.pipeline_status == "ok"
        assert result.requires_human_review is False
        assert result.validation is None  # no XML → no KoSIT


class TestStatusReview:
    def test_low_confidence_vision_flagged(self, settings, hello_pdf: Path) -> None:
        orchestrator = PipelineOrchestrator(settings)
        with patch.object(
            orchestrator._extractor, "extract", return_value=_good_invoice("vision", 0.55)
        ):
            result = orchestrator.run(hello_pdf)
        assert result.pipeline_status == "review"
        assert result.requires_human_review is True


class TestStatusValidationFailed:
    def test_kosit_reject_returns_validation_failed(self, settings, ubl_invoice_xml: Path) -> None:
        orchestrator = PipelineOrchestrator(settings)
        with (
            patch.object(
                orchestrator._extractor, "extract", return_value=_good_invoice("xml_ubl", 1.0)
            ),
            patch.object(orchestrator, "_maybe_validate", return_value=_stub_validation_fail()),
        ):
            result = orchestrator.run(ubl_invoice_xml)
        assert result.pipeline_status == "validation_failed"

    def test_implausible_totals_returns_validation_failed(self, settings, hello_pdf: Path) -> None:
        bad = _good_invoice("vision", 0.95)
        bad.summe_brutto = Decimal("9999.99")  # net + vat ≠ brutto
        orchestrator = PipelineOrchestrator(settings)
        with patch.object(orchestrator._extractor, "extract", return_value=bad):
            result = orchestrator.run(hello_pdf)
        assert result.pipeline_status == "validation_failed"


class TestStatusExtractionFailed:
    def test_extractor_raises_returns_failed(self, settings, hello_pdf: Path) -> None:
        from src.xml_extractor import ExtractionError

        orchestrator = PipelineOrchestrator(settings)
        with patch.object(
            orchestrator._extractor,
            "extract",
            side_effect=ExtractionError("BT-1 missing"),
        ):
            result = orchestrator.run(hello_pdf)
        assert result.pipeline_status == "extraction_failed"
        assert result.invoice is None
        assert result.requires_human_review is True
        assert "BT-1" in (result.error or "")

    def test_unknown_format_returns_failed(self, settings, empty_file: Path) -> None:
        orchestrator = PipelineOrchestrator(settings)
        result = orchestrator.run(empty_file)
        assert result.pipeline_status == "extraction_failed"
        assert result.requires_human_review is True
