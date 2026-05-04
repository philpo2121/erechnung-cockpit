"""End-to-end smoke test against a real Lexware sandbox.

Picks up to 5 representative test files from
``$TEST_DATA_DIR/vision-samples`` plus the KoSIT testsuite, runs them through
the pipeline with ``upload=True`` and ``archive=True``, and prints a summary
table. Skips entirely if ``LEXWARE_API_TOKEN`` is empty.

WARNING: this hits the live Lexware API. Run only against a sandbox / test
account.
"""

from __future__ import annotations

import sys
from pathlib import Path

from rich.console import Console
from rich.table import Table

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.config import get_settings
from src.logging_setup import configure_logging
from src.pipeline import ProcessInvoicePipeline

console = Console()


def _candidate_files(test_data_dir: Path) -> list[Path]:
    bc = test_data_dir / "xrechnung-testsuite/src/test/business-cases/standard"
    candidates = [
        bc / "01.01a-INVOICE_ubl.xml",
        bc / "01.01a-INVOICE_uncefact.xml",
        test_data_dir / "vision-samples/clean.pdf",
        test_data_dir / "vision-samples/complex.pdf",
        test_data_dir / "vision-samples/scan.jpg",
    ]
    return [p for p in candidates if p.exists()]


def main() -> int:
    settings = get_settings()
    configure_logging(level="WARNING", fmt=settings.log_format)

    if not settings.lexware_api_token.get_secret_value():
        console.print("[yellow]LEXWARE_API_TOKEN not set — integration test skipped.[/yellow]")
        return 0

    files = _candidate_files(settings.test_data_dir)
    if not files:
        console.print(f"[red]No candidate files found under {settings.test_data_dir}[/red]")
        return 1

    console.print(f"[bold]Running {len(files)} files through the pipeline.[/bold]")
    pipeline = ProcessInvoicePipeline(settings)

    t = Table(title="Integration-Test", header_style="bold cyan")
    t.add_column("File")
    t.add_column("Format")
    t.add_column("Stages OK")
    t.add_column("Voucher")
    t.add_column("Archive")
    t.add_column("Review?")

    for path in files:
        try:
            result = pipeline.run(path, upload=True, archive=True)
        except Exception as exc:  # never abort whole sweep
            t.add_row(path.name, "?", "0", f"[red]{exc}[/red]", "—", "—")
            continue
        ok_count = sum(1 for s in result.stages if s.success)
        t.add_row(
            path.name,
            (result.detection.format.value if result.detection else "?"),
            f"{ok_count}/{len(result.stages)}",
            result.lexware_voucher_id or "—",
            (result.archive_path.split("/")[-1] if result.archive_path else "—"),
            "yes" if result.requires_human_review else "no",
        )

    console.print(t)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
