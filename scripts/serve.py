"""Run the FastAPI app via uvicorn.

Examples:
    python scripts/serve.py
    python scripts/serve.py --port 9000 --reload
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Annotated

import typer

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.config import get_settings

app = typer.Typer(add_completion=False)


@app.command()
def main(
    host: Annotated[str, typer.Option("--host")] = "",
    port: Annotated[int, typer.Option("--port")] = 0,
    reload: Annotated[bool, typer.Option("--reload")] = False,
) -> None:
    """Start the e-invoice API server."""
    import uvicorn

    settings = get_settings()
    uvicorn.run(
        "src.api:app",
        host=host or settings.api_host,
        port=port or settings.api_port,
        reload=reload,
        log_level=settings.log_level.lower(),
    )


if __name__ == "__main__":
    app()
