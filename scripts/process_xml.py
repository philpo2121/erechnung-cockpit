"""CLI for the extract → validate → plausibility pipeline.

Examples:
    python scripts/process_xml.py extract /path/to/invoice.xml
    python scripts/process_xml.py validate /path/to/invoice.xml --json
    python scripts/process_xml.py pipeline /path/to/invoice.pdf
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.table import Table

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.config import get_settings
from src.format_detector import detect_format
from src.logging_setup import configure_logging
from src.models import (
    InvoiceData,
    InvoiceFormat,
    PlausibilityResult,
    ValidationResult,
    ValidationSeverity,
)
from src.plausibility import check_plausibility
from src.validator import ConfigurationError, KositValidator
from src.xml_extractor import (
    ExtractionError,
    extract_xrechnung,
    extract_zugferd,
)

app = typer.Typer(
    add_completion=False,
    help="XRechnung / ZUGFeRD pipeline: extract, validate, plausibility-check.",
    no_args_is_help=True,
)
console = Console()
err_console = Console(stderr=True)


def _bootstrap() -> None:
    settings = get_settings()
    configure_logging(level=settings.log_level, fmt=settings.log_format)


def _extract_for_path(path: Path) -> InvoiceData:
    detection = detect_format(path)
    if detection.format is InvoiceFormat.XRECHNUNG_XML:
        return extract_xrechnung(path)
    if detection.format is InvoiceFormat.ZUGFERD_PDF:
        return extract_zugferd(path)
    raise typer.BadParameter(
        f"Unsupported format for extraction: {detection.format.value}",
        param_hint="path",
    )


def _xml_for_validation(path: Path) -> Path:
    """Return the raw XML path to feed into the KoSIT validator.

    For XRechnung XML this is the file itself. For ZUGFeRD PDFs the embedded
    XML must be extracted to a temp file (KoSIT validator only accepts XML).
    """
    detection = detect_format(path)
    if detection.format is InvoiceFormat.XRECHNUNG_XML:
        return path
    if detection.format is InvoiceFormat.ZUGFERD_PDF:
        import tempfile

        from pypdf import PdfReader

        with path.open("rb") as fh:
            reader = PdfReader(fh)
            attachments = dict(reader.attachments)
            for name, data in attachments.items():
                if name.lower() in {"factur-x.xml", "zugferd-invoice.xml", "xrechnung.xml"}:
                    payload = data[0] if isinstance(data, list) else data
                    if not isinstance(payload, bytes):
                        continue
                    tmp = Path(tempfile.mkstemp(suffix=".xml", prefix="zugferd-")[1])
                    tmp.write_bytes(payload)
                    return tmp
        raise typer.BadParameter(
            "PDF has no embedded XRechnung / Factur-X XML to validate",
            param_hint="path",
        )
    raise typer.BadParameter(
        f"Unsupported format for validation: {detection.format.value}",
        param_hint="path",
    )


# ─── Sub-commands ──────────────────────────────────────────────────────────────


@app.command()
def extract(
    path: Annotated[
        Path,
        typer.Argument(exists=True, dir_okay=False, readable=True, resolve_path=True),
    ],
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON only.")] = False,
) -> None:
    """Detect format and extract canonical invoice data."""
    _bootstrap()
    try:
        invoice = _extract_for_path(path)
    except ExtractionError as exc:
        err_console.print(f"[red]Extraction failed:[/red] {exc}")
        raise typer.Exit(code=2) from exc

    if json_output:
        console.print_json(invoice.model_dump_json())
    else:
        _print_invoice_table(invoice)


@app.command()
def validate(
    path: Annotated[
        Path,
        typer.Argument(exists=True, dir_okay=False, readable=True, resolve_path=True),
    ],
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON only.")] = False,
) -> None:
    """Validate against EN 16931 via the KoSIT validator."""
    _bootstrap()
    settings = get_settings()
    try:
        validator = KositValidator(settings)
    except ConfigurationError as exc:
        err_console.print(f"[red]KoSIT setup error:[/red] {exc}")
        raise typer.Exit(code=3) from exc

    xml_path = _xml_for_validation(path)
    result = validator.validate(xml_path)
    if json_output:
        console.print_json(result.model_dump_json())
    else:
        _print_validation_table(result)
    raise typer.Exit(code=0 if result.is_valid else 1)


@app.command()
def pipeline(
    path: Annotated[
        Path,
        typer.Argument(exists=True, dir_okay=False, readable=True, resolve_path=True),
    ],
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON only.")] = False,
) -> None:
    """Full pipeline: detect → extract → validate → plausibility."""
    _bootstrap()
    settings = get_settings()

    try:
        invoice = _extract_for_path(path)
    except ExtractionError as exc:
        err_console.print(f"[red]Extraction failed:[/red] {exc}")
        raise typer.Exit(code=2) from exc

    try:
        validator = KositValidator(settings)
        xml_path = _xml_for_validation(path)
        validation = validator.validate(xml_path)
    except ConfigurationError as exc:
        err_console.print(f"[yellow]Skipping KoSIT (setup error):[/yellow] {exc}")
        validation = None

    plausibility = check_plausibility(invoice)

    if json_output:
        payload = {
            "invoice": invoice.model_dump(mode="json"),
            "validation": validation.model_dump(mode="json") if validation else None,
            "plausibility": plausibility.model_dump(mode="json"),
        }
        import json

        console.print_json(json.dumps(payload, default=str))
    else:
        _print_invoice_table(invoice)
        if validation is not None:
            _print_validation_table(validation)
        _print_plausibility_table(plausibility)

    overall_ok = (validation is None or validation.is_valid) and plausibility.is_plausible
    raise typer.Exit(code=0 if overall_ok else 1)


# ─── Pretty-printing helpers ───────────────────────────────────────────────────


def _print_invoice_table(invoice: InvoiceData) -> None:
    t = Table(title="Invoice (extracted)", show_header=True, header_style="bold cyan")
    t.add_column("Field", style="bold")
    t.add_column("Value")
    t.add_row("Rechnungsnummer", invoice.rechnungsnummer)
    t.add_row("Rechnungsdatum", invoice.rechnungsdatum.isoformat())
    if invoice.faelligkeitsdatum:
        t.add_row("Fälligkeitsdatum", invoice.faelligkeitsdatum.isoformat())
    t.add_row("Währung", invoice.waehrung)
    t.add_row("Lieferant", invoice.lieferant.adresse.name)
    if invoice.lieferant.ust_id:
        t.add_row("Lieferant USt-ID", invoice.lieferant.ust_id)
    if invoice.lieferant.iban:
        t.add_row("Lieferant IBAN", invoice.lieferant.iban)
    t.add_row("Empfänger", invoice.empfaenger.adresse.name)
    if invoice.empfaenger.ust_id:
        t.add_row("Empfänger USt-ID", invoice.empfaenger.ust_id)
    t.add_row("Positionen", str(len(invoice.positionen)))
    t.add_row("Summe Netto", f"{invoice.summe_netto} {invoice.waehrung}")
    t.add_row("Summe USt", f"{invoice.summe_ust} {invoice.waehrung}")
    t.add_row("Summe Brutto", f"{invoice.summe_brutto} {invoice.waehrung}")
    t.add_row("Quelle", invoice.extraction_method)
    console.print(t)


def _print_validation_table(result: ValidationResult) -> None:
    color = "green" if result.is_valid else "red"
    mark = "✓" if result.is_valid else "✗"
    t = Table(
        title=f"KoSIT Validation [{color}]{mark}[/{color}]",
        show_header=True,
        header_style="bold cyan",
    )
    t.add_column("Field", style="bold")
    t.add_column("Value")
    t.add_row("is_valid", f"[{color}]{result.is_valid}[/{color}]")
    t.add_row("schema_valid", str(result.schema_valid))
    t.add_row("business_valid", str(result.business_valid))
    t.add_row("validator", result.validator_version or "—")
    t.add_row("duration_ms", str(result.duration_ms))
    t.add_row("issues", str(len(result.issues)))
    console.print(t)
    if result.issues:
        _print_issue_list(result.issues, title="Validation issues")


def _print_plausibility_table(result: PlausibilityResult) -> None:
    color = "green" if result.is_plausible else "red"
    mark = "✓" if result.is_plausible else "✗"
    console.print(
        f"\n[bold]Plausibility[/bold]: [{color}]{mark} {result.is_plausible}[/{color}] "
        f"({len(result.issues)} issue(s))"
    )
    if result.issues:
        _print_issue_list(result.issues, title="Plausibility issues")


def _print_issue_list(issues: list, title: str) -> None:
    t = Table(title=title, show_header=True, header_style="bold magenta")
    t.add_column("Severity")
    t.add_column("Code")
    t.add_column("Location")
    t.add_column("Message")
    for issue in issues:
        sev_color = {
            ValidationSeverity.ERROR: "red",
            ValidationSeverity.WARNING: "yellow",
            ValidationSeverity.INFO: "cyan",
        }[issue.severity]
        t.add_row(
            f"[{sev_color}]{issue.severity.value}[/{sev_color}]",
            issue.code or "",
            issue.location or "",
            issue.message,
        )
    console.print(t)


if __name__ == "__main__":
    app()
