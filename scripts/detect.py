"""CLI for invoice file format detection.

Examples:
    python scripts/detect.py /path/to/file.xml
    python scripts/detect.py /path/to/file.pdf --json
    python scripts/detect.py /path/to/file.png --pretty
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.table import Table

# Make `src` importable when running this script directly (without install).
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.config import get_settings
from src.format_detector import detect_format
from src.logging_setup import configure_logging
from src.models import InvoiceFormat

app = typer.Typer(
    add_completion=False,
    help="Invoice file format detector (XRechnung / ZUGFeRD / PDF / Image).",
)
console = Console()
err_console = Console(stderr=True)


@app.command()
def main(
    file_path: Annotated[
        Path,
        typer.Argument(
            help="Path to the invoice file to classify.",
            exists=True,
            file_okay=True,
            dir_okay=False,
            readable=True,
            resolve_path=True,
        ),
    ],
    json_output: Annotated[
        bool,
        typer.Option("--json", help="Emit raw JSON only."),
    ] = False,
    pretty: Annotated[
        bool,
        typer.Option("--pretty", help="Render rich table (default)."),
    ] = True,
) -> None:
    """Detect the invoice format of a single file and print the result.

    Exit code is ``0`` for any recognized format and ``1`` for ``UNKNOWN``.
    """
    settings = get_settings()
    configure_logging(level=settings.log_level, fmt=settings.log_format)

    result = detect_format(file_path)

    if json_output:
        console.print_json(result.model_dump_json())
    elif pretty:
        _print_table(result)

    raise typer.Exit(code=0 if result.format != InvoiceFormat.UNKNOWN else 1)


def _print_table(result: object) -> None:
    """Render a Rich table for a DetectionResult."""
    from src.models import DetectionResult  # local to keep import surface small

    assert isinstance(result, DetectionResult)

    table = Table(title="Invoice Format Detection", show_header=True, header_style="bold cyan")
    table.add_column("Field", style="bold")
    table.add_column("Value")

    table.add_row("File", result.file_path)
    table.add_row("Format", _format_style(result.format))
    table.add_row("Confidence", f"{result.confidence:.2f}")
    table.add_row("MIME", result.details.mime_type or "—")
    table.add_row("Size (bytes)", f"{result.details.file_size_bytes:,}")

    if result.details.xml_namespace:
        table.add_row("XML Namespace", result.details.xml_namespace)
    if result.details.has_embedded_xml:
        table.add_row("Embedded XML", result.details.embedded_xml_filename or "yes")
    if result.details.pdf_page_count is not None:
        table.add_row("PDF Pages", str(result.details.pdf_page_count))
    if result.details.error:
        table.add_row("Error", f"[red]{result.details.error}[/red]")

    console.print(table)


def _format_style(fmt: InvoiceFormat) -> str:
    """Return rich-styled label for an InvoiceFormat."""
    color = {
        InvoiceFormat.XRECHNUNG_XML: "green",
        InvoiceFormat.ZUGFERD_PDF: "green",
        InvoiceFormat.PDF_ONLY: "yellow",
        InvoiceFormat.IMAGE: "yellow",
        InvoiceFormat.UNKNOWN: "red",
    }[fmt]
    return f"[{color}]{fmt.value}[/{color}]"


if __name__ == "__main__":
    app()
