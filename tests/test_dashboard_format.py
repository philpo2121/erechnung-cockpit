"""Tests for src.dashboard.format.humanize_stages."""

from __future__ import annotations

from src.dashboard.format import format_duration, humanize_stages


def _stage(name: str, *, success: bool = True, duration_ms: int = 50, error: str | None = None):
    return {
        "stage": name,
        "success": success,
        "duration_ms": duration_ms,
        "output_summary": "",
        "error": error,
    }


def _detection(fmt: str = "xrechnung_xml", namespace: str | None = None) -> dict:
    return {
        "format": fmt,
        "details": {"xml_namespace": namespace} if namespace else {},
    }


class TestFormatDuration:
    def test_under_100ms_is_sofort(self) -> None:
        assert format_duration(0) == "sofort"
        assert format_duration(99) == "sofort"

    def test_milliseconds_band(self) -> None:
        assert format_duration(100) == "100 ms"
        assert format_duration(999) == "999 ms"

    def test_seconds_band(self) -> None:
        assert format_duration(1000) == "1.0 s"
        assert format_duration(3469) == "3.5 s"


class TestEmptyInput:
    def test_none_returns_empty_list(self) -> None:
        assert humanize_stages(None) == []

    def test_no_stages_returns_empty_list(self) -> None:
        assert humanize_stages({"stages": []}) == []


class TestDetectStage:
    def test_xrechnung_ubl(self) -> None:
        result = humanize_stages(
            {
                "stages": [_stage("detect")],
                "detection": _detection("xrechnung_xml"),
                "invoice_data": {"extraction_method": "xml_ubl"},
            }
        )
        assert result[0]["title"] == "Format erkannt"
        assert result[0]["subtext"] == "XRechnung (UBL-Format)"

    def test_xrechnung_cii(self) -> None:
        result = humanize_stages(
            {
                "stages": [_stage("detect")],
                "detection": _detection("xrechnung_xml"),
                "invoice_data": {"extraction_method": "xml_cii"},
            }
        )
        assert result[0]["subtext"] == "XRechnung (CII-Format)"

    def test_xrechnung_falls_back_to_namespace(self) -> None:
        result = humanize_stages(
            {
                "stages": [_stage("detect")],
                "detection": _detection(
                    "xrechnung_xml",
                    namespace="urn:oasis:names:specification:ubl:schema:xsd:Invoice-2",
                ),
            }
        )
        assert result[0]["subtext"] == "XRechnung (UBL-Format)"

    def test_pdf_only(self) -> None:
        result = humanize_stages(
            {"stages": [_stage("detect")], "detection": _detection("pdf_only")}
        )
        assert result[0]["subtext"] == "PDF-Rechnung"

    def test_image(self) -> None:
        result = humanize_stages({"stages": [_stage("detect")], "detection": _detection("image")})
        assert result[0]["subtext"] == "Eingescannte Rechnung"

    def test_zugferd(self) -> None:
        result = humanize_stages(
            {"stages": [_stage("detect")], "detection": _detection("zugferd_pdf")}
        )
        assert result[0]["subtext"] == "ZUGFeRD-Hybridrechnung"


class TestExtractStage:
    def test_xml_extract(self) -> None:
        result = humanize_stages(
            {
                "stages": [_stage("extract")],
                "invoice_data": {
                    "rechnungsnummer": "RE-2026-04287",
                    "summe_brutto": "2419.03",
                    "extraction_method": "xml_ubl",
                },
            }
        )
        assert result[0]["title"] == "Daten extrahiert"
        assert result[0]["subtext"] == "Rechnung RE-2026-04287 · 2419.03 €"

    def test_vision_extract_includes_confidence(self) -> None:
        result = humanize_stages(
            {
                "stages": [_stage("extract")],
                "invoice_data": {
                    "rechnungsnummer": "INV-1",
                    "summe_brutto": "100.00",
                    "extraction_method": "vision",
                    "extraction_confidence": 0.93,
                },
            }
        )
        assert result[0]["subtext"] == "Rechnung INV-1 · 100.00 € · KI-Erkennung mit 93% Sicherheit"


class TestValidateStage:
    def test_valid(self) -> None:
        result = humanize_stages(
            {
                "stages": [_stage("validate")],
                "validation_result": {"is_valid": True, "issues": []},
            }
        )
        assert result[0]["title"] == "Gegen EN 16931 geprüft"
        assert result[0]["subtext"] == "Vollständig konform · keine Auffälligkeiten"

    def test_invalid_with_issue_count(self) -> None:
        result = humanize_stages(
            {
                "stages": [_stage("validate")],
                "validation_result": {"is_valid": False, "issues": [{}, {}, {}]},
            }
        )
        assert result[0]["subtext"] == "3 Hinweise gefunden — siehe unten"


class TestPlausibilityStage:
    def test_plausible(self) -> None:
        result = humanize_stages(
            {
                "stages": [_stage("plausibility")],
                "plausibility_result": {"is_plausible": True, "issues": []},
            }
        )
        assert result[0]["subtext"] == "Summen, IBAN und USt geprüft · alles korrekt"

    def test_implausible(self) -> None:
        result = humanize_stages(
            {
                "stages": [_stage("plausibility")],
                "plausibility_result": {
                    "is_plausible": False,
                    "issues": [{"code": "x"}],
                },
            }
        )
        assert result[0]["subtext"] == "1 Auffälligkeiten — manuelle Prüfung empfohlen"


class TestUploadStage:
    def test_dry_run(self) -> None:
        result = humanize_stages(
            {
                "stages": [
                    {
                        "stage": "upload",
                        "success": True,
                        "duration_ms": 0,
                        "output_summary": "dry-run (LEXWARE_DRY_RUN=true)",
                    }
                ],
                "lexware_voucher_id": None,
            }
        )
        assert result[0]["subtext"] == "Test-Modus (kein echter Upload)"

    def test_with_voucher_id(self) -> None:
        result = humanize_stages(
            {
                "stages": [
                    {
                        "stage": "upload",
                        "success": True,
                        "duration_ms": 800,
                        "output_summary": "voucher_id=v-1 attached=True",
                    }
                ],
                "lexware_voucher_id": "v-1",
            }
        )
        assert result[0]["subtext"] == "Beleg-ID v-1"


class TestArchiveStage:
    def test_extracts_year_month(self) -> None:
        result = humanize_stages(
            {
                "stages": [_stage("archive")],
                "archive_path": "/home/philip/erechnung-demo/archive/2026/05/abc-123",
            }
        )
        assert result[0]["title"] == "Revisionssicher archiviert"
        assert result[0]["subtext"] == "2026/05 · SHA-256 verifiziert"

    def test_fallback_when_no_yyyy_mm(self) -> None:
        result = humanize_stages({"stages": [_stage("archive")], "archive_path": "/some/odd/path"})
        assert result[0]["subtext"] == "abgelegt · SHA-256 verifiziert"


class TestFailureBranches:
    def test_failed_stage_uses_error(self) -> None:
        result = humanize_stages(
            {
                "stages": [_stage("extract", success=False, error="ExtractionError: BT-1 missing")],
            }
        )
        assert result[0]["subtext"] == "ExtractionError: BT-1 missing"
        assert result[0]["success"] is False
