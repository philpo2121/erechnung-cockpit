"""Inbox watcher: posts new files in INBOX_DIR to ``POST /process``.

Uses ``watchdog`` to observe ``INBOX_DIR``. When a supported file lands,
the watcher uploads it to the configured API endpoint and (optionally)
moves the source file out of the inbox so it doesn't fire twice.

Designed to run as a long-lived process via ``scripts/watch_inbox.py``.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Final

import httpx
import structlog
from watchdog.events import FileSystemEvent, FileSystemEventHandler
from watchdog.observers import Observer
from watchdog.observers.api import BaseObserver

from src.config import Settings

logger = structlog.get_logger(__name__)


SUPPORTED_SUFFIXES: Final[frozenset[str]] = frozenset(
    {".pdf", ".xml", ".jpg", ".jpeg", ".png", ".tif", ".tiff"}
)


class InboxHandler(FileSystemEventHandler):
    """File-system event handler that POSTs new files to the API."""

    def __init__(
        self,
        *,
        api_url: str,
        api_key: str,
        on_uploaded: Callable[[Path, dict[str, Any]], None] | None = None,
        on_skipped: Callable[[Path, str], None] | None = None,
    ) -> None:
        self._api_url = api_url.rstrip("/")
        self._api_key = api_key
        self._on_uploaded = on_uploaded or (lambda *_: None)
        self._on_skipped = on_skipped or (lambda *_: None)

    def on_created(self, event: FileSystemEvent) -> None:
        if event.is_directory:
            return
        path = Path(str(event.src_path))
        self._handle(path)

    def on_moved(self, event: FileSystemEvent) -> None:
        if event.is_directory:
            return
        path = Path(str(event.dest_path))
        self._handle(path)

    def _handle(self, path: Path) -> None:
        if path.suffix.lower() not in SUPPORTED_SUFFIXES:
            self._on_skipped(path, "unsupported suffix")
            return
        # Wait briefly for writers to finish (multi-step copies trigger
        # on_created on the empty file before the bytes arrive).
        if not _wait_until_stable(path):
            self._on_skipped(path, "file unstable / disappeared")
            return
        try:
            response = self._post(path)
        except httpx.HTTPError as exc:
            logger.warning("watcher_post_failed", path=str(path), error=str(exc))
            self._on_skipped(path, f"post failed: {exc}")
            return
        self._on_uploaded(path, response)

    def _post(self, path: Path) -> dict[str, Any]:
        headers = {"X-API-Key": self._api_key} if self._api_key else {}
        with path.open("rb") as fh:
            files = {"file": (path.name, fh, _guess_mime(path))}
            with httpx.Client(timeout=30) as client:
                resp = client.post(
                    f"{self._api_url}/process",
                    files=files,
                    headers=headers,
                )
        if not resp.is_success:
            raise httpx.HTTPStatusError(
                f"{resp.status_code}: {resp.text[:300]}",
                request=resp.request,
                response=resp,
            )
        raw = resp.json()
        if not isinstance(raw, dict):
            raise httpx.HTTPStatusError(
                "Non-dict JSON response", request=resp.request, response=resp
            )
        data: dict[str, Any] = raw
        logger.info(
            "watcher_uploaded",
            path=str(path),
            job_id=data.get("job_id"),
            status=data.get("status"),
        )
        return data


def watch_inbox(
    settings: Settings,
    *,
    on_uploaded: Callable[[Path, dict[str, Any]], None] | None = None,
    on_skipped: Callable[[Path, str], None] | None = None,
) -> BaseObserver:
    """Start observing ``settings.inbox_dir`` and return the Observer.

    Caller is responsible for stopping/joining the observer when done.
    """
    inbox = settings.inbox_dir
    inbox.mkdir(parents=True, exist_ok=True)

    handler = InboxHandler(
        api_url=settings.watcher_api_url,
        api_key=settings.api_key.get_secret_value(),
        on_uploaded=on_uploaded,
        on_skipped=on_skipped,
    )
    observer: BaseObserver = Observer()
    observer.schedule(handler, str(inbox), recursive=False)
    observer.start()
    logger.info(
        "watcher_started",
        inbox=str(inbox),
        api=settings.watcher_api_url,
    )
    return observer


# ─── Helpers ───────────────────────────────────────────────────────────────────


def _wait_until_stable(path: Path, *, timeout: float = 5.0, poll: float = 0.2) -> bool:
    """Block until *path* has a stable size (writer finished) or vanishes."""
    end = time.monotonic() + timeout
    last = -1
    while time.monotonic() < end:
        try:
            size = path.stat().st_size
        except FileNotFoundError:
            return False
        if size > 0 and size == last:
            return True
        last = size
        time.sleep(poll)
    return last > 0


def _guess_mime(path: Path) -> str:
    return {
        ".pdf": "application/pdf",
        ".xml": "application/xml",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".png": "image/png",
        ".tif": "image/tiff",
        ".tiff": "image/tiff",
    }.get(path.suffix.lower(), "application/octet-stream")


__all__ = ["SUPPORTED_SUFFIXES", "InboxHandler", "watch_inbox"]
