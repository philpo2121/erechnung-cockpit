"""Human-readable rendering helpers for the dashboard detail view.

The pipeline emits technical output strings ("format=xrechnung_xml mime=text/xml")
that work for engineers but not for accountants or executives. This module
turns the raw :class:`~src.pipeline.PipelineResult` JSON into a list of
``{title, subtext, duration, success, error}`` dicts that the Jinja template
renders directly.
"""

from __future__ import annotations

import re
from typing import Any

STAGE_TITLES: dict[str, str] = {
    "detect": "Format erkannt",
    "extract": "Daten extrahiert",
    "validate": "Gegen EN 16931 geprüft",
    "plausibility": "Plausibilität geprüft",
    "upload": "An Lexware übergeben",
    "archive": "Revisionssicher archiviert",
}

UBL_NAMESPACE = "urn:oasis:names:specification:ubl:schema:xsd:Invoice-2"
CII_NAMESPACE = "urn:un:unece:uncefact:data:standard:CrossIndustryInvoice:100"


def humanize_stages(pipeline_result: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Return human-readable stage cards for the detail template.

    Args:
        pipeline_result: The ``pipeline_result_json`` payload (may be None
            when extraction failed before we had any output).

    Returns:
        One dict per stage, in pipeline order.
    """
    if not pipeline_result:
        return []
    out: list[dict[str, Any]] = []
    invoice = pipeline_result.get("invoice_data") or {}
    validation = pipeline_result.get("validation_result") or {}
    plausibility = pipeline_result.get("plausibility_result") or {}

    for stage in pipeline_result.get("stages", []):
        name = stage.get("stage", "")
        title = STAGE_TITLES.get(name, name)
        success = bool(stage.get("success"))

        if not success:
            subtext = stage.get("error") or "Unbekannter Fehler."
        else:
            subtext = _subtext_for(
                name,
                stage=stage,
                pipeline_result=pipeline_result,
                invoice=invoice,
                validation=validation,
                plausibility=plausibility,
            )

        out.append(
            {
                "title": title,
                "subtext": subtext,
                "duration": format_duration(int(stage.get("duration_ms", 0))),
                "success": success,
                "error": stage.get("error"),
                "raw_summary": stage.get("output_summary", ""),
                "stage_key": name,
            }
        )
    return out


def format_duration(duration_ms: int) -> str:
    """Render a millisecond duration as ``"sofort"`` / ``"X ms"`` / ``"X.X s"``."""
    if duration_ms < 100:
        return "sofort"
    if duration_ms < 1000:
        return f"{duration_ms} ms"
    return f"{duration_ms / 1000:.1f} s"


# ─── Per-stage subtext builders ────────────────────────────────────────────────


def _subtext_for(
    name: str,
    *,
    stage: dict[str, Any],
    pipeline_result: dict[str, Any],
    invoice: dict[str, Any],
    validation: dict[str, Any],
    plausibility: dict[str, Any],
) -> str:
    if name == "detect":
        return _detect_text(pipeline_result, invoice)
    if name == "extract":
        return _extract_text(invoice)
    if name == "validate":
        return _validate_text(validation)
    if name == "plausibility":
        return _plausibility_text(plausibility)
    if name == "upload":
        return _upload_text(stage, pipeline_result)
    if name == "archive":
        return _archive_text(pipeline_result)
    # Unknown stage — fall back to the raw summary.
    return str(stage.get("output_summary", ""))


def _detect_text(pipeline_result: dict[str, Any], invoice: dict[str, Any]) -> str:
    detection = pipeline_result.get("detection") or {}
    fmt = detection.get("format")
    if fmt == "xrechnung_xml":
        flavour = _xrechnung_flavour(invoice, detection)
        return f"XRechnung ({flavour}-Format)"
    if fmt == "zugferd_pdf":
        return "ZUGFeRD-Hybridrechnung"
    if fmt == "pdf_only":
        return "PDF-Rechnung"
    if fmt == "image":
        return "Eingescannte Rechnung"
    return "Format unbekannt"


def _xrechnung_flavour(invoice: dict[str, Any], detection: dict[str, Any]) -> str:
    method = invoice.get("extraction_method")
    if method == "xml_ubl":
        return "UBL"
    if method == "xml_cii":
        return "CII"
    namespace = ((detection.get("details") or {}).get("xml_namespace")) or ""
    if namespace == UBL_NAMESPACE:
        return "UBL"
    if namespace == CII_NAMESPACE:
        return "CII"
    return "XML"


def _extract_text(invoice: dict[str, Any]) -> str:
    if not invoice:
        return "Keine Rechnungsdaten extrahiert."
    rnr = invoice.get("rechnungsnummer") or "?"
    brutto = invoice.get("summe_brutto") or "?"
    base = f"Rechnung {rnr} · {brutto} €"
    if invoice.get("extraction_method") == "vision":
        confidence = invoice.get("extraction_confidence")
        if isinstance(confidence, int | float):
            base += f" · KI-Erkennung mit {round(float(confidence) * 100)}% Sicherheit"
    return base


def _validate_text(validation: dict[str, Any]) -> str:
    if not validation:
        return "Schritt übersprungen."
    if validation.get("is_valid"):
        return "Vollständig konform · keine Auffälligkeiten"
    issues = len(validation.get("issues") or [])
    return f"{issues} Hinweise gefunden — siehe unten"


def _plausibility_text(plausibility: dict[str, Any]) -> str:
    if not plausibility:
        return "Schritt übersprungen."
    if plausibility.get("is_plausible"):
        return "Summen, IBAN und USt geprüft · alles korrekt"
    issues = len(plausibility.get("issues") or [])
    return f"{issues} Auffälligkeiten — manuelle Prüfung empfohlen"


def _upload_text(stage: dict[str, Any], pipeline_result: dict[str, Any]) -> str:
    voucher_id = pipeline_result.get("lexware_voucher_id")
    if voucher_id:
        return f"Beleg-ID {voucher_id}"
    summary = str(stage.get("output_summary") or "").lower()
    if "dry-run" in summary or "lexware_dry_run" in summary:
        return "Test-Modus (kein echter Upload)"
    if "skipped" in summary:
        return "Übersprungen (Lexware nicht konfiguriert)"
    return summary or "Lexware-Schritt abgeschlossen"


_ARCHIVE_DATE_RE = re.compile(r"(\d{4})/(\d{2})/")


def _archive_text(pipeline_result: dict[str, Any]) -> str:
    path = pipeline_result.get("archive_path") or ""
    match = _ARCHIVE_DATE_RE.search(path)
    if match:
        return f"{match.group(1)}/{match.group(2)} · SHA-256 verifiziert"
    return "abgelegt · SHA-256 verifiziert"


__all__ = ["STAGE_TITLES", "format_duration", "humanize_stages"]
