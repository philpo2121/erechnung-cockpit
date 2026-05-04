"""ProcessInvoicePipeline tests."""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import pytest

from src.config import get_settings
from src.lexware_client import LexwareUploadResult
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
from src.pipeline import ProcessInvoicePipeline


def _good_invoice(method: str = "vision", confidence: float = 0.95) -> InvoiceData:
    return InvoiceData(
        rechnungsnummer="INV-1",
        rechnungsdatum=date(2024, 1, 1),
        waehrung="EUR",
        lieferant=Lieferant(adresse=Adresse(name="Seller"), ust_id="DE123456789"),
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


@pytest.fixture
def settings(tmp_path: Path):
    return get_settings().model_copy(
        update={
            "cost_log_path": tmp_path / "costs.jsonl",
            "archive_dir": tmp_path / "archive",
            "lexware_dry_run": False,  # so the upload-stage actually calls LexwareClient
        }
    )


@pytest.fixture
def settings_dry_run(tmp_path: Path):
    return get_settings().model_copy(
        update={
            "cost_log_path": tmp_path / "costs.jsonl",
            "archive_dir": tmp_path / "archive",
            "lexware_dry_run": True,
        }
    )


class TestStagesAllOk:
    def test_xml_pipeline_full_run(self, settings, ubl_invoice_xml: Path) -> None:
        pipeline = ProcessInvoicePipeline(settings)
        validation_pass = ValidationResult(
            is_valid=True,
            schema_valid=True,
            business_valid=True,
            issues=[],
            validator_version="KoSIT 1.6.2",
            duration_ms=42,
        )
        upload_ok = LexwareUploadResult(
            voucher_id="v-1",
            contact_id="c-1",
            permalink_url="https://app.lexware.de/permalink/vouchers/view/v-1",
            file_attached=True,
        )
        with (
            patch.object(
                pipeline._extractor, "extract", return_value=_good_invoice("xml_ubl", 1.0)
            ),
            patch(
                "src.pipeline.KositValidator",
                return_value=type("V", (), {"validate": lambda self, p: validation_pass})(),
            ),
            patch("src.pipeline.LexwareClient") as lex_mock,
        ):
            instance = lex_mock.return_value
            instance.find_or_create_contact.return_value = "c-1"
            instance.upload_voucher.return_value = upload_ok
            result = pipeline.run(ubl_invoice_xml, upload=True, archive=True)

        stage_names = {s.stage for s in result.stages}
        assert stage_names == {"detect", "extract", "validate", "plausibility", "upload", "archive"}
        assert all(s.success for s in result.stages)
        assert result.lexware_voucher_id == "v-1"
        assert result.archive_path is not None
        # Archive layout
        archive = Path(result.archive_path)
        assert archive.exists()
        assert (archive / "manifest.json").exists()
        assert (archive / "invoice_data.json").exists()
        assert (archive / "validation_result.json").exists()
        assert (archive / "plausibility_result.json").exists()
        manifest = json.loads((archive / "manifest.json").read_text())
        assert manifest["sha256"]
        assert len(manifest["sha256"]) == 64
        assert manifest["lexware_voucher_id"] == "v-1"


class TestExtractFailureKeepsArchiveStage:
    def test_extract_fail_still_runs_archive(self, settings, hello_pdf: Path) -> None:
        from src.xml_extractor import ExtractionError

        pipeline = ProcessInvoicePipeline(settings)
        with patch.object(
            pipeline._extractor,
            "extract",
            side_effect=ExtractionError("BT-1 missing"),
        ):
            result = pipeline.run(hello_pdf, upload=True, archive=True)

        # extract is critical → overall_success False, but archive still ran.
        assert result.overall_success is False
        stage_names = {s.stage for s in result.stages}
        assert "extract" in stage_names
        assert "archive" in stage_names


class TestKositSkippedGracefully:
    def test_kosit_setup_missing_treated_as_skipped(self, settings, ubl_invoice_xml: Path) -> None:
        from src.validator import ConfigurationError

        pipeline = ProcessInvoicePipeline(settings)
        with (
            patch.object(
                pipeline._extractor, "extract", return_value=_good_invoice("xml_ubl", 1.0)
            ),
            patch(
                "src.pipeline.KositValidator",
                side_effect=ConfigurationError("missing JAR"),
            ),
        ):
            result = pipeline.run(ubl_invoice_xml, upload=False, archive=False)
        validate = next(s for s in result.stages if s.stage == "validate")
        assert validate.success is True  # promoted to skip
        assert "skipped" in validate.output_summary


class TestUploadSkippedWithoutToken:
    def test_no_token_marks_upload_skipped(self, settings, hello_pdf: Path) -> None:
        from src.lexware_client import LexwareConfigError

        pipeline = ProcessInvoicePipeline(settings)
        with (
            patch.object(
                pipeline._extractor, "extract", return_value=_good_invoice("vision", 0.95)
            ),
            patch(
                "src.pipeline.LexwareClient",
                side_effect=LexwareConfigError("no token"),
            ),
        ):
            result = pipeline.run(hello_pdf, upload=True, archive=False)
        upload = next(s for s in result.stages if s.stage == "upload")
        assert upload.success is True
        assert "skipped" in upload.output_summary


class TestArchiveAtomicity:
    def test_archive_under_year_month_dir(self, settings, hello_pdf: Path) -> None:
        pipeline = ProcessInvoicePipeline(settings)
        with patch.object(
            pipeline._extractor, "extract", return_value=_good_invoice("vision", 0.95)
        ):
            result = pipeline.run(hello_pdf, upload=False, archive=True)
        assert result.archive_path is not None
        path = Path(result.archive_path)
        # ARCHIVE_DIR / YYYY / MM / pipeline_id
        rel = path.relative_to(settings.archive_dir)
        parts = rel.parts
        assert len(parts) == 3
        assert parts[0].isdigit() and len(parts[0]) == 4
        assert parts[1].isdigit() and len(parts[1]) == 2
        assert parts[2] == result.pipeline_id


class TestPlausibilityIssues:
    def test_implausible_invoice_keeps_pipeline_alive(self, settings, hello_pdf: Path) -> None:
        bad = _good_invoice("vision", 0.95)
        bad.summe_brutto = Decimal("9999.99")
        pipeline = ProcessInvoicePipeline(settings)
        with patch.object(pipeline._extractor, "extract", return_value=bad):
            result = pipeline.run(hello_pdf, upload=False, archive=False)
        plaus = next(s for s in result.stages if s.stage == "plausibility")
        assert plaus.success is True  # stage itself ran without error
        assert result.plausibility_result is not None
        assert result.plausibility_result.is_plausible is False
        # extract was OK → critical stages OK → overall success.
        assert result.overall_success is True


class TestReviewFlag:
    def test_low_confidence_flagged(self, settings, hello_pdf: Path) -> None:
        pipeline = ProcessInvoicePipeline(settings)
        with patch.object(
            pipeline._extractor, "extract", return_value=_good_invoice("vision", 0.55)
        ):
            result = pipeline.run(hello_pdf, upload=False, archive=False)
        assert result.requires_human_review is True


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


class TestValidationFailDoesNotStopPipeline:
    def test_validate_failure_keeps_running(self, settings, ubl_invoice_xml: Path) -> None:
        pipeline = ProcessInvoicePipeline(settings)
        with (
            patch.object(
                pipeline._extractor, "extract", return_value=_good_invoice("xml_ubl", 1.0)
            ),
            patch(
                "src.pipeline.KositValidator",
                return_value=type("V", (), {"validate": lambda self, p: _stub_validation_fail()})(),
            ),
        ):
            result = pipeline.run(ubl_invoice_xml, upload=False, archive=False)
        # plausibility ran after validate, even though validate said is_valid=False.
        assert any(s.stage == "plausibility" for s in result.stages)
        # extract is OK so overall_success is True (validate not in CRITICAL_STAGES).
        assert result.overall_success is True
