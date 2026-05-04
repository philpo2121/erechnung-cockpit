"""Run the complete invoice-processing pipeline on a single file.

Examples:
    python scripts/run_pipeline.py /path/to/file.pdf
    python scripts/run_pipeline.py /path/to/file.pdf --no-upload --no-archive
    python scripts/run_pipeline.py /path/to/file.pdf --generate-zugferd /tmp/out.pdf
"""

from __future__ import annotations

import sys
import threading
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.live import Live
from rich.table import Table

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.config import get_settings
from src.logging_setup import configure_logging
from src.pipeline import PipelineResult, ProcessInvoicePipeline, StageResult

app = typer.Typer(add_completion=False)
console = Console()
err_console = Console(stderr=True)


@app.command()
def main(
    file_path: Annotated[
        Path,
        typer.Argument(exists=True, dir_okay=False, readable=True, resolve_path=True),
    ],
    upload: Annotated[bool, typer.Option("--upload/--no-upload")] = True,
    archive: Annotated[bool, typer.Option("--archive/--no-archive")] = True,
    generate_zugferd: Annotated[
        Path | None,
        typer.Option(
            "--generate-zugferd",
            help="Generate ZUGFeRD/Factur-X PDF after extraction; write to this path.",
        ),
    ] = None,
    json_output: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Run the pipeline on *file_path* and render a live status table."""
    settings = get_settings()
    configure_logging(level="WARNING", fmt=settings.log_format)
    pipeline = ProcessInvoicePipeline(settings)

    if json_output:
        result = pipeline.run(file_path, upload=upload, archive=archive)
        console.print_json(result.model_dump_json())
        if generate_zugferd is not None and result.invoice_data is not None:
            _generate_zugferd(file_path, result.invoice_data, generate_zugferd)
        raise typer.Exit(code=0 if result.overall_success else 1)

    expected = ["detect", "extract"]
    # Build expected-stage list dynamically so we don't render rows that won't run.
    expected.extend(["validate", "plausibility"])
    if upload:
        expected.append("upload")
    if archive:
        expected.append("archive")

    holder: dict[str, PipelineResult | None] = {"result": None}

    def _runner() -> None:
        holder["result"] = pipeline.run(file_path, upload=upload, archive=archive)

    thread = threading.Thread(target=_runner, daemon=True)
    thread.start()

    with Live(_render_table(expected, [], live=True), refresh_per_second=4) as live:
        while thread.is_alive() or holder["result"] is None:
            current = pipeline._extractor.cost_tracker  # silence unused-attr lint
            del current
            live.update(_render_table(expected, _stages_so_far(holder), live=True))
            thread.join(timeout=0.25)
        live.update(_render_table(expected, _stages_so_far(holder), live=False))

    result = holder["result"]
    assert result is not None
    _print_summary(result)
    if generate_zugferd is not None and result.invoice_data is not None:
        _generate_zugferd(file_path, result.invoice_data, generate_zugferd)
    raise typer.Exit(code=0 if result.overall_success else 1)


def _stages_so_far(holder: dict[str, PipelineResult | None]) -> list[StageResult]:
    res = holder["result"]
    return list(res.stages) if res else []


def _render_table(expected: list[str], done: list[StageResult], *, live: bool) -> Table:
    title = "Pipeline (laufend)" if live else "Pipeline (fertig)"
    t = Table(title=title, show_header=True, header_style="bold cyan")
    t.add_column("Stage")
    t.add_column("Status")
    t.add_column("Dauer")
    t.add_column("Ergebnis")
    by_name = {s.stage: s for s in done}
    for stage_name in expected:
        s = by_name.get(stage_name)
        if s is None:
            t.add_row(stage_name, "[grey50]…[/grey50]", "", "")
        elif s.success:
            t.add_row(
                stage_name,
                "[green]✓[/green]",
                f"{s.duration_ms} ms",
                s.output_summary,
            )
        else:
            t.add_row(
                stage_name,
                "[red]✗[/red]",
                f"{s.duration_ms} ms",
                f"[red]{s.error or ''}[/red]",
            )
    return t


def _print_summary(result: PipelineResult) -> None:
    overall = "[green]✓[/green]" if result.overall_success else "[red]✗[/red]"
    review = "[yellow]Review nötig[/yellow]" if result.requires_human_review else "—"
    duration = (result.completed_at - result.started_at).total_seconds()

    t = Table(title=f"Zusammenfassung {overall}", header_style="bold magenta")
    t.add_column("Feld", style="bold")
    t.add_column("Wert")
    t.add_row("Pipeline-ID", result.pipeline_id)
    t.add_row("Dauer", f"{duration:.2f} s")
    t.add_row("Review-Flag", review)
    if result.invoice_data is not None:
        t.add_row("Rechnungsnummer", result.invoice_data.rechnungsnummer)
        t.add_row(
            "Lieferant",
            f"{result.invoice_data.lieferant.adresse.name} "
            f"({result.invoice_data.lieferant.ust_id or '—'})",
        )
        t.add_row("Brutto", f"{result.invoice_data.summe_brutto} {result.invoice_data.waehrung}")
    if result.lexware_voucher_url:
        t.add_row(
            "Lexware",
            f"[link={result.lexware_voucher_url}]{result.lexware_voucher_url}[/link]",
        )
    elif result.lexware_voucher_id is None:
        t.add_row("Lexware", "[grey50]nicht geladen[/grey50]")
    if result.archive_path:
        t.add_row("Archiv", result.archive_path)
    if result.api_cost_usd:
        t.add_row("API-Kosten heute", f"${result.api_cost_usd}")
    console.print(t)


def _generate_zugferd(source_pdf: Path, invoice_data, output_path: Path) -> None:
    """Optional ZUGFeRD generation step. Skipped silently if the source isn't a PDF."""
    if source_pdf.suffix.lower() != ".pdf":
        err_console.print(
            "[yellow]ZUGFeRD-Generierung übersprungen — Quelle ist kein PDF.[/yellow]"
        )
        return
    from src.zugferd_generator import (
        ZUGFeRDGenerationError,
        generate_zugferd_from_pdf,
    )

    try:
        path = generate_zugferd_from_pdf(source_pdf, invoice_data, output_path)
    except ZUGFeRDGenerationError as exc:
        err_console.print(f"[red]ZUGFeRD-Generierung fehlgeschlagen:[/red] {exc}")
        return
    console.print(f"\n[green]ZUGFeRD-PDF geschrieben:[/green] {path}")


if __name__ == "__main__":
    app()
