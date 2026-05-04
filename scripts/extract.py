"""Universal extract CLI: routes XML / ZUGFeRD / PDF / Image automatically.

Examples:
    python scripts/extract.py /path/to/invoice.xml
    python scripts/extract.py /path/to/invoice.pdf --json
    python scripts/extract.py /path/to/scan.jpg --format vision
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
from src.extractor_router import InvoiceExtractor
from src.logging_setup import configure_logging
from src.models import InvoiceData
from src.vision_extractor import VisionExtractionError
from src.xml_extractor import ExtractionError

app = typer.Typer(
    add_completion=False,
    help="Universal invoice extractor (XML / ZUGFeRD / PDF / Image).",
    no_args_is_help=True,
)
console = Console()
err_console = Console(stderr=True)


@app.command()
def main(
    file_path: Annotated[
        Path,
        typer.Argument(exists=True, dir_okay=False, readable=True, resolve_path=True),
    ],
    fmt: Annotated[
        str,
        typer.Option(
            "--format",
            help="Extraction strategy: auto / xml / vision.",
            case_sensitive=False,
        ),
    ] = "auto",
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON only.")] = False,
) -> None:
    """Extract structured invoice data from a single file."""
    settings = get_settings()
    configure_logging(level=settings.log_level, fmt=settings.log_format)
    extractor = InvoiceExtractor(settings)

    fmt = fmt.lower()
    if fmt not in {"auto", "xml", "vision"}:
        err_console.print(f"[red]Unknown --format value: {fmt!r}[/red]")
        raise typer.Exit(code=2)

    try:
        if fmt == "vision":
            invoice = extractor.extract(file_path, force_vision=True)
        elif fmt == "xml":
            from src.xml_extractor import extract_xrechnung

            invoice = extract_xrechnung(file_path)
        else:
            invoice = extractor.extract(file_path)
    except (ExtractionError, VisionExtractionError) as exc:
        err_console.print(f"[red]Extraction failed:[/red] {exc}")
        raise typer.Exit(code=2) from exc

    if json_output:
        console.print_json(invoice.model_dump_json())
    else:
        _print_invoice_table(invoice)
        _print_cost_summary(extractor)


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
    t.add_row("Method", invoice.extraction_method)
    t.add_row("Confidence", f"{invoice.extraction_confidence:.2f}")
    console.print(t)


def _print_cost_summary(extractor: InvoiceExtractor) -> None:
    report = extractor.cost_tracker.report("today")
    if report.total_calls == 0:
        return
    console.print(
        f"\n[bold]API costs (today):[/bold] {report.total_calls} call(s), "
        f"~${report.total_cost_usd} (≈ €{report.total_cost_eur})"
    )


if __name__ == "__main__":
    app()
