"""Append-only audit log for admin/destructive actions.

One JSON object per line, written to ``logs/admin_actions.log`` by default.
Used so a teammate reviewing demo cleanup can see exactly when, from where,
and how many rows each delete/reset removed.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from typing import Any

import structlog

logger = structlog.get_logger(__name__)

_lock = Lock()


def record(
    *,
    log_path: Path,
    action: str,
    ip: str | None,
    detail: dict[str, Any] | None = None,
) -> None:
    """Append an admin event to *log_path*. Never raises."""
    entry = {
        "ts": datetime.now(UTC).isoformat(),
        "action": action,
        "ip": ip or "-",
        "detail": detail or {},
    }
    line = json.dumps(entry, default=str, ensure_ascii=False)
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with _lock, log_path.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError as exc:
        logger.warning("admin_log_write_failed", error=str(exc), action=action)
    logger.info("admin_action", **entry)


__all__ = ["record"]
