"""Long-running inbox watcher.

Polls ``INBOX_DIR`` and POSTs new files to the cockpit API.

Examples:
    python scripts/watch_inbox.py
    python scripts/watch_inbox.py --api http://127.0.0.1:9000
"""

from __future__ import annotations

import sys
import time
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.config import get_settings
from src.logging_setup import configure_logging
from src.watcher import watch_inbox

app = typer.Typer(add_completion=False)
console = Console()


@app.command()
def main(
    api: Annotated[str, typer.Option("--api", help="Override API base URL")] = "",
    inbox: Annotated[str, typer.Option("--inbox", help="Override INBOX_DIR")] = "",
) -> None:
    """Watch INBOX_DIR and POST new files to the cockpit API."""
    settings = get_settings()
    configure_logging(level="INFO", fmt=settings.log_format)
    if api:
        settings = settings.model_copy(update={"watcher_api_url": api})
    if inbox:
        settings = settings.model_copy(update={"inbox_dir": Path(inbox)})

    console.print(
        f"[bold]Watching[/bold] {settings.inbox_dir} → {settings.watcher_api_url}/process"
    )
    console.print("[dim]Drop files into the inbox to trigger the pipeline. Ctrl+C to stop.[/dim]")

    def _on_uploaded(path: Path, response: dict) -> None:
        status = response.get("status", "?")
        job_id = response.get("job_id", "?")
        console.print(f"[green]→[/green] {path.name} → job {job_id[:8]}… ({status})")

    def _on_skipped(path: Path, reason: str) -> None:
        console.print(f"[yellow]·[/yellow] skipped {path.name}: {reason}")

    observer = watch_inbox(settings, on_uploaded=_on_uploaded, on_skipped=_on_skipped)
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        console.print("\n[bold]Stopping watcher…[/bold]")
    finally:
        observer.stop()
        observer.join(timeout=5)


if __name__ == "__main__":
    app()
