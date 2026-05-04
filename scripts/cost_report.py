"""CLI for inspecting Anthropic API cost log.

Examples:
    python scripts/cost_report.py
    python scripts/cost_report.py --period week
    python scripts/cost_report.py --period all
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
from src.cost_tracker import CostTracker

app = typer.Typer(add_completion=False, help="Anthropic API cost reporter.")
console = Console()


@app.command()
def report(
    period: Annotated[str, typer.Option("--period", help="today | week | all")] = "today",
) -> None:
    """Print a cost summary for the chosen *period*."""
    if period not in {"today", "week", "all"}:
        console.print(f"[red]Unknown period: {period!r}[/red]")
        raise typer.Exit(code=2)

    settings = get_settings()
    tracker = CostTracker(
        log_path=settings.cost_log_path,
        usd_eur_rate=settings.usd_eur_rate,
    )
    rep = tracker.report(period)  # type: ignore[arg-type]

    t = Table(title=f"Anthropic API costs — {period}", header_style="bold cyan")
    t.add_column("Field", style="bold")
    t.add_column("Value")
    t.add_row("Calls", str(rep.total_calls))
    t.add_row("Input tokens", f"{rep.total_input_tokens:,}")
    t.add_row("Output tokens", f"{rep.total_output_tokens:,}")
    t.add_row("Cost (USD)", f"${rep.total_cost_usd}")
    t.add_row("Cost (EUR)", f"€{rep.total_cost_eur}")
    console.print(t)

    if rep.by_model:
        m = Table(title="By model", header_style="bold magenta")
        m.add_column("Model")
        m.add_column("Cost (USD)")
        for model, usd in sorted(rep.by_model.items(), key=lambda kv: kv[1], reverse=True):
            m.add_row(model, f"${usd}")
        console.print(m)


if __name__ == "__main__":
    app()
