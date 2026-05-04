"""JobStore tests."""

from __future__ import annotations

from pathlib import Path

import pytest

from src.job_store import JobStatus, JobStore


@pytest.fixture
async def store(tmp_path: Path) -> JobStore:
    s = JobStore(tmp_path / "jobs.db")
    await s.init()
    return s


async def test_create_and_get(store: JobStore) -> None:
    row = await store.create(
        job_id="j1",
        file_path="/tmp/x.pdf",
        file_hash="h" * 64,
        file_name="x.pdf",
    )
    assert row.id == "j1"
    fetched = await store.get("j1")
    assert fetched is not None
    assert fetched.status is JobStatus.PENDING
    assert fetched.file_hash == "h" * 64


async def test_lifecycle(store: JobStore) -> None:
    await store.create(job_id="j1", file_path="/x", file_hash="a" * 64, file_name="x.pdf")
    await store.mark_running("j1")
    fetched = await store.get("j1")
    assert fetched is not None
    assert fetched.status is JobStatus.RUNNING
    assert fetched.started_at is not None

    await store.mark_completed("j1", pipeline_result_json={"foo": "bar"})
    fetched = await store.get("j1")
    assert fetched is not None
    assert fetched.status is JobStatus.COMPLETED
    assert fetched.pipeline_result_json == {"foo": "bar"}


async def test_mark_failed(store: JobStore) -> None:
    await store.create(job_id="j1", file_path="/x", file_hash="a" * 64, file_name="x.pdf")
    await store.mark_failed("j1", error="boom")
    fetched = await store.get("j1")
    assert fetched is not None
    assert fetched.status is JobStatus.FAILED
    assert fetched.error == "boom"


async def test_idempotency_returns_existing_completed(store: JobStore) -> None:
    h = "b" * 64
    await store.create(job_id="orig", file_path="/x", file_hash=h, file_name="x.pdf")
    await store.mark_completed("orig", pipeline_result_json={"ok": True})

    found = await store.find_completed_by_hash(h)
    assert found is not None
    assert found.id == "orig"


async def test_idempotency_ignores_non_completed(store: JobStore) -> None:
    h = "c" * 64
    await store.create(job_id="pending-only", file_path="/x", file_hash=h, file_name="x.pdf")
    found = await store.find_completed_by_hash(h)
    assert found is None


async def test_list_recent_orders_newest_first(store: JobStore) -> None:
    for i in range(3):
        await store.create(
            job_id=f"j{i}",
            file_path="/x",
            file_hash=f"{i:064d}",
            file_name=f"x{i}.pdf",
        )
    rows = await store.list_recent(limit=10)
    assert [r.id for r in rows] == ["j2", "j1", "j0"]


async def test_stats_today_summary(store: JobStore) -> None:
    await store.create(job_id="j1", file_path="/x", file_hash="a" * 64, file_name="a.pdf")
    await store.mark_completed("j1", pipeline_result_json={})
    await store.create(job_id="j2", file_path="/y", file_hash="b" * 64, file_name="b.pdf")
    await store.mark_failed("j2", error="x")
    s = await store.stats_today()
    assert s["total"] == 2
    assert s["completed"] == 1
    assert s["failed"] == 1
    assert s["success_rate"] == 0.5
