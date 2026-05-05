"""Mutable runtime settings that the user can change from the dashboard.

These overlay the static :class:`~src.config.Settings` loaded from ``.env``.
The store is intentionally tiny: a single JSON file under ``archive_dir`` so
both API and watcher processes can share the same view, plus a thread-safe
in-memory cache so the pipeline can read the current values cheaply on every
job.

Two fields today:
    - ``confidence_threshold`` (float in [0.5, 0.95]): below this, jobs are
      flagged for human review.
    - ``lexware_dry_run`` (bool): when true, the pipeline skips the real
      Lexware push and reports a dry-run outcome.
"""

from __future__ import annotations

import contextlib
import json
import tempfile
import threading
from pathlib import Path
from typing import Any

import structlog

logger = structlog.get_logger(__name__)


_CONFIDENCE_MIN = 0.5
_CONFIDENCE_MAX = 0.95
_FILE_NAME = "admin_settings.json"


class AdminSettings:
    """Persistent overrides for user-tunable settings."""

    def __init__(
        self,
        path: Path,
        *,
        default_confidence: float,
        default_lexware_dry_run: bool,
    ) -> None:
        self._path = path
        self._defaults: dict[str, Any] = {
            "confidence_threshold": float(default_confidence),
            "lexware_dry_run": bool(default_lexware_dry_run),
        }
        self._lock = threading.Lock()
        self._values: dict[str, Any] = dict(self._defaults)
        self._load()

    # ─── Public API ────────────────────────────────────────────────────────────

    @property
    def confidence_threshold(self) -> float:
        with self._lock:
            return float(self._values["confidence_threshold"])

    @property
    def lexware_dry_run(self) -> bool:
        with self._lock:
            return bool(self._values["lexware_dry_run"])

    def as_dict(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._values)

    def update(self, **changes: Any) -> dict[str, Any]:
        """Validate, persist, and return the merged settings dict."""
        with self._lock:
            merged = dict(self._values)
            if "confidence_threshold" in changes:
                merged["confidence_threshold"] = _validate_confidence(
                    changes["confidence_threshold"]
                )
            if "lexware_dry_run" in changes:
                merged["lexware_dry_run"] = bool(changes["lexware_dry_run"])
            self._values = merged
            self._write_atomic(merged)
            return dict(merged)

    # ─── Internal ──────────────────────────────────────────────────────────────

    def _load(self) -> None:
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except (FileNotFoundError, OSError):
            return
        except json.JSONDecodeError as exc:
            logger.warning("admin_settings_invalid_json", path=str(self._path), error=str(exc))
            return
        if not isinstance(data, dict):
            return
        merged = dict(self._defaults)
        if "confidence_threshold" in data:
            with contextlib.suppress(ValueError):
                merged["confidence_threshold"] = _validate_confidence(data["confidence_threshold"])
        if "lexware_dry_run" in data:
            merged["lexware_dry_run"] = bool(data["lexware_dry_run"])
        self._values = merged

    def _write_atomic(self, data: dict[str, Any]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        # tempfile in same dir → atomic os.replace works across the rename.
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=self._path.parent,
            prefix=".admin_settings.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            json.dump(data, fh, indent=2, sort_keys=True)
            tmp_name = fh.name
        Path(tmp_name).replace(self._path)


def _validate_confidence(value: Any) -> float:
    try:
        f = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"confidence_threshold must be numeric, got {value!r}") from exc
    if not (_CONFIDENCE_MIN <= f <= _CONFIDENCE_MAX):
        raise ValueError(
            f"confidence_threshold must be between {_CONFIDENCE_MIN} and {_CONFIDENCE_MAX}"
        )
    return round(f, 2)


def settings_path_for(archive_dir: Path) -> Path:
    return archive_dir / _FILE_NAME


__all__ = ["AdminSettings", "settings_path_for"]
