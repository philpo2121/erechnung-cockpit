"""Async SQLite-backed job store with idempotency by file hash.

Schema:
    jobs(id, status, file_path, file_hash, file_name,
         created_at, started_at, completed_at,
         pipeline_result_json, error)

Index on ``file_hash`` powers the duplicate check.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

import aiosqlite
import structlog
from pydantic import BaseModel

logger = structlog.get_logger(__name__)


class JobStatus(StrEnum):
    """Lifecycle states for an ingestion job."""

    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    DUPLICATE = "duplicate"


class JobRow(BaseModel):
    """One row from the ``jobs`` table."""

    id: str
    status: JobStatus
    file_path: str
    file_hash: str
    file_name: str
    created_at: datetime
    started_at: datetime | None = None
    completed_at: datetime | None = None
    pipeline_result_json: dict[str, Any] | None = None
    error: str | None = None


_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    file_path TEXT NOT NULL,
    file_hash TEXT NOT NULL,
    file_name TEXT NOT NULL,
    created_at TEXT NOT NULL,
    started_at TEXT,
    completed_at TEXT,
    pipeline_result_json TEXT,
    error TEXT
);
CREATE INDEX IF NOT EXISTS idx_jobs_hash ON jobs(file_hash);
CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status);
CREATE INDEX IF NOT EXISTS idx_jobs_created_at ON jobs(created_at);
"""


class JobStore:
    """Thin async wrapper around an aiosqlite ``jobs`` table."""

    def __init__(self, db_path: Path) -> None:
        """Initialize the store.

        Args:
            db_path: Path to the SQLite file. Parent directory is created.
        """
        self._db_path = db_path
        self._db_path.parent.mkdir(parents=True, exist_ok=True)

    async def init(self) -> None:
        """Create the schema if it doesn't exist."""
        async with aiosqlite.connect(self._db_path) as db:
            await db.executescript(_SCHEMA)
            await db.commit()

    async def create(
        self,
        *,
        job_id: str,
        file_path: str,
        file_hash: str,
        file_name: str,
    ) -> JobRow:
        """Insert a new pending job."""
        now = datetime.now(UTC)
        row = JobRow(
            id=job_id,
            status=JobStatus.PENDING,
            file_path=file_path,
            file_hash=file_hash,
            file_name=file_name,
            created_at=now,
        )
        async with aiosqlite.connect(self._db_path) as db:
            await db.execute(
                "INSERT INTO jobs (id, status, file_path, file_hash, file_name, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    row.id,
                    row.status.value,
                    row.file_path,
                    row.file_hash,
                    row.file_name,
                    row.created_at.isoformat(),
                ),
            )
            await db.commit()
        return row

    async def find_completed_by_hash(self, file_hash: str) -> JobRow | None:
        """Return the most recent ``completed`` job for *file_hash*, or None."""
        async with aiosqlite.connect(self._db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT * FROM jobs "
                "WHERE file_hash = ? AND status = ? "
                "ORDER BY created_at DESC LIMIT 1",
                (file_hash, JobStatus.COMPLETED.value),
            ) as cursor:
                row = await cursor.fetchone()
        if row is None:
            return None
        return _row_to_job(row)

    async def mark_running(self, job_id: str) -> None:
        async with aiosqlite.connect(self._db_path) as db:
            await db.execute(
                "UPDATE jobs SET status = ?, started_at = ? WHERE id = ?",
                (JobStatus.RUNNING.value, datetime.now(UTC).isoformat(), job_id),
            )
            await db.commit()

    async def mark_completed(
        self,
        job_id: str,
        *,
        pipeline_result_json: dict[str, Any],
    ) -> None:
        async with aiosqlite.connect(self._db_path) as db:
            await db.execute(
                "UPDATE jobs "
                "SET status = ?, completed_at = ?, pipeline_result_json = ? "
                "WHERE id = ?",
                (
                    JobStatus.COMPLETED.value,
                    datetime.now(UTC).isoformat(),
                    json.dumps(pipeline_result_json, default=str),
                    job_id,
                ),
            )
            await db.commit()

    async def mark_failed(self, job_id: str, *, error: str) -> None:
        async with aiosqlite.connect(self._db_path) as db:
            await db.execute(
                "UPDATE jobs SET status = ?, completed_at = ?, error = ? WHERE id = ?",
                (
                    JobStatus.FAILED.value,
                    datetime.now(UTC).isoformat(),
                    error,
                    job_id,
                ),
            )
            await db.commit()

    async def get(self, job_id: str) -> JobRow | None:
        async with aiosqlite.connect(self._db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)) as cursor:
                row = await cursor.fetchone()
        return _row_to_job(row) if row else None

    async def list_recent(self, limit: int = 20) -> list[JobRow]:
        async with aiosqlite.connect(self._db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT * FROM jobs ORDER BY created_at DESC LIMIT ?", (limit,)
            ) as cursor:
                rows = await cursor.fetchall()
        return [_row_to_job(r) for r in rows]

    async def delete(self, job_id: str) -> bool:
        """Delete a single job. Returns True if a row was removed."""
        async with aiosqlite.connect(self._db_path) as db:
            cur = await db.execute("DELETE FROM jobs WHERE id = ?", (job_id,))
            await db.commit()
            return cur.rowcount > 0

    async def delete_recent(self, n: int) -> list[str]:
        """Delete the *n* most recently created jobs. Returns deleted ids."""
        async with aiosqlite.connect(self._db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT id FROM jobs ORDER BY created_at DESC LIMIT ?", (n,)
            ) as cursor:
                rows = await cursor.fetchall()
            ids = [r["id"] for r in rows]
            if ids:
                placeholders = ",".join("?" * len(ids))
                await db.execute(f"DELETE FROM jobs WHERE id IN ({placeholders})", ids)
                await db.commit()
        return ids

    async def delete_since(self, cutoff: datetime) -> list[str]:
        """Delete jobs with ``created_at >= cutoff``. Returns deleted ids."""
        async with aiosqlite.connect(self._db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT id FROM jobs WHERE created_at >= ?", (cutoff.isoformat(),)
            ) as cursor:
                rows = await cursor.fetchall()
            ids = [r["id"] for r in rows]
            if ids:
                await db.execute("DELETE FROM jobs WHERE created_at >= ?", (cutoff.isoformat(),))
                await db.commit()
        return ids

    async def delete_all(self) -> int:
        """Truncate the jobs table. Returns the number of rows deleted."""
        async with aiosqlite.connect(self._db_path) as db:
            cur = await db.execute("DELETE FROM jobs")
            await db.commit()
            return cur.rowcount

    async def count(self) -> int:
        """Return the total number of jobs in the table."""
        async with (
            aiosqlite.connect(self._db_path) as db,
            db.execute("SELECT COUNT(*) FROM jobs") as cursor,
        ):
            row = await cursor.fetchone()
        return int(row[0]) if row else 0

    async def count_today(self) -> int:
        """Return the number of jobs created since midnight UTC."""
        cutoff = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
        async with (
            aiosqlite.connect(self._db_path) as db,
            db.execute(
                "SELECT COUNT(*) FROM jobs WHERE created_at >= ?", (cutoff.isoformat(),)
            ) as cursor,
        ):
            row = await cursor.fetchone()
        return int(row[0]) if row else 0

    async def stats_today(self) -> dict[str, Any]:
        """Return a today-only summary suitable for the dashboard tile."""
        cutoff = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
        async with aiosqlite.connect(self._db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT status, COUNT(*) AS cnt FROM jobs WHERE created_at >= ? GROUP BY status",
                (cutoff.isoformat(),),
            ) as cursor:
                rows = await cursor.fetchall()
        by_status: dict[str, int] = {row["status"]: row["cnt"] for row in rows}
        total = sum(by_status.values())
        completed = by_status.get(JobStatus.COMPLETED.value, 0)
        failed = by_status.get(JobStatus.FAILED.value, 0)
        success_rate = (completed / total) if total else 0.0
        return {
            "total": total,
            "by_status": by_status,
            "completed": completed,
            "failed": failed,
            "success_rate": success_rate,
        }


def _row_to_job(row: aiosqlite.Row) -> JobRow:
    payload = row["pipeline_result_json"]
    parsed: dict[str, Any] | None
    if payload:
        try:
            parsed = json.loads(payload)
        except json.JSONDecodeError:
            parsed = None
    else:
        parsed = None
    return JobRow(
        id=row["id"],
        status=JobStatus(row["status"]),
        file_path=row["file_path"],
        file_hash=row["file_hash"],
        file_name=row["file_name"],
        created_at=datetime.fromisoformat(row["created_at"]),
        started_at=(datetime.fromisoformat(row["started_at"]) if row["started_at"] else None),
        completed_at=(datetime.fromisoformat(row["completed_at"]) if row["completed_at"] else None),
        pipeline_result_json=parsed,
        error=row["error"],
    )


__all__ = ["JobRow", "JobStatus", "JobStore"]
