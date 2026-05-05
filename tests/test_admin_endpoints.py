"""Admin endpoint tests: delete, bulk-delete, reset, settings, system info."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from src.api import create_app
from src.config import get_settings


@pytest.fixture
def settings_fixture(tmp_path: Path):
    return get_settings().model_copy(
        update={
            "archive_dir": tmp_path / "archive",
            "cost_log_path": tmp_path / "costs.jsonl",
            "api_key": SecretStr("test-key"),
            "lexware_dry_run": True,
        }
    )


@pytest.fixture
def authed_client(settings_fixture):
    with TestClient(create_app(settings_fixture)) as c:
        yield c


_SEED_COUNTER = {"n": 0}


def _seed_job(client: TestClient, *, key: str = "test-key") -> str:
    from io import BytesIO

    _SEED_COUNTER["n"] += 1
    body = f'<x id="{_SEED_COUNTER["n"]}"/>'.encode()
    r = client.post(
        "/process",
        files={"file": (f"seed-{_SEED_COUNTER['n']}.xml", BytesIO(body), "application/xml")},
        headers={"X-API-Key": key},
    )
    assert r.status_code in (200, 202), r.text
    return r.json()["job_id"]


class TestDeleteJob:
    def test_delete_without_auth_returns_401(self, authed_client: TestClient) -> None:
        jid = _seed_job(authed_client)
        r = authed_client.delete(f"/jobs/{jid}")
        assert r.status_code == 401

    def test_delete_wrong_key_returns_403(self, authed_client: TestClient) -> None:
        jid = _seed_job(authed_client)
        r = authed_client.delete(f"/jobs/{jid}", headers={"X-API-Key": "wrong"})
        assert r.status_code == 403

    def test_delete_job_returns_204_and_removes_row(self, authed_client: TestClient) -> None:
        jid = _seed_job(authed_client)
        r = authed_client.delete(f"/jobs/{jid}", headers={"X-API-Key": "test-key"})
        assert r.status_code == 204
        gone = authed_client.get(f"/jobs/{jid}")
        assert gone.status_code == 404

    def test_delete_unknown_job_returns_404(self, authed_client: TestClient) -> None:
        r = authed_client.delete("/jobs/does-not-exist", headers={"X-API-Key": "test-key"})
        assert r.status_code == 404

    def test_delete_keeps_archive_directory(
        self, authed_client: TestClient, settings_fixture
    ) -> None:
        # The archive dir is created on app start; deleting a job must not
        # remove it.
        jid = _seed_job(authed_client)
        archive = settings_fixture.archive_dir
        assert archive.exists()
        r = authed_client.delete(f"/jobs/{jid}", headers={"X-API-Key": "test-key"})
        assert r.status_code == 204
        assert archive.exists()


class TestBulkDelete:
    def test_bulk_delete_requires_selector(self, authed_client: TestClient) -> None:
        r = authed_client.delete("/jobs", headers={"X-API-Key": "test-key"})
        assert r.status_code == 400

    def test_bulk_delete_today(self, authed_client: TestClient) -> None:
        for _ in range(3):
            _seed_job(authed_client)
        r = authed_client.delete("/jobs?day=today", headers={"X-API-Key": "test-key"})
        assert r.status_code == 200
        body = r.json()
        assert body["deleted"] == 3

    def test_bulk_delete_recent(self, authed_client: TestClient) -> None:
        for _ in range(5):
            _seed_job(authed_client)
        r = authed_client.delete("/jobs?recent=2", headers={"X-API-Key": "test-key"})
        assert r.status_code == 200
        assert r.json()["deleted"] == 2
        remaining = authed_client.get("/jobs?limit=20").json()
        assert len(remaining) == 3


class TestSystemReset:
    def test_reset_without_confirm_returns_400(self, authed_client: TestClient) -> None:
        r = authed_client.post(
            "/system/reset",
            headers={"X-API-Key": "test-key"},
            json={},
        )
        assert r.status_code == 400

    def test_reset_with_wrong_confirm_returns_400(self, authed_client: TestClient) -> None:
        r = authed_client.post(
            "/system/reset",
            headers={"X-API-Key": "test-key"},
            json={"confirm": "yes"},
        )
        assert r.status_code == 400

    def test_reset_clears_all_jobs(self, authed_client: TestClient) -> None:
        for _ in range(3):
            _seed_job(authed_client)
        r = authed_client.post(
            "/system/reset",
            headers={"X-API-Key": "test-key"},
            json={"confirm": "RESET"},
        )
        assert r.status_code == 200
        body = r.json()
        assert body["jobs_deleted"] == 3
        assert "archive" in body["preserved"]
        assert authed_client.get("/jobs?limit=20").json() == []

    def test_reset_preserves_archive_dir(self, authed_client: TestClient, settings_fixture) -> None:
        _seed_job(authed_client)
        archive = settings_fixture.archive_dir
        archive.mkdir(parents=True, exist_ok=True)
        marker = archive / "preserve-me.txt"
        marker.write_text("kept")
        authed_client.post(
            "/system/reset",
            headers={"X-API-Key": "test-key"},
            json={"confirm": "RESET"},
        )
        assert marker.exists()
        assert marker.read_text() == "kept"


class TestAdminSettings:
    def test_get_settings_is_public(self, authed_client: TestClient) -> None:
        r = authed_client.get("/settings")
        assert r.status_code == 200
        body = r.json()
        assert "confidence_threshold" in body
        assert "lexware_dry_run" in body

    def test_patch_settings_requires_auth(self, authed_client: TestClient) -> None:
        r = authed_client.patch("/settings", json={"confidence_threshold": 0.8})
        assert r.status_code == 401

    def test_patch_settings_persists(self, authed_client: TestClient, settings_fixture) -> None:
        r = authed_client.patch(
            "/settings",
            headers={"X-API-Key": "test-key"},
            json={"confidence_threshold": 0.85, "lexware_dry_run": False},
        )
        assert r.status_code == 200
        merged = r.json()
        assert merged["confidence_threshold"] == 0.85
        assert merged["lexware_dry_run"] is False

        # Persisted to disk.
        path = settings_fixture.archive_dir / "admin_settings.json"
        assert path.exists()
        on_disk = json.loads(path.read_text())
        assert on_disk["confidence_threshold"] == 0.85
        assert on_disk["lexware_dry_run"] is False

        # GET reflects the change.
        again = authed_client.get("/settings").json()
        assert again["confidence_threshold"] == 0.85

    def test_patch_settings_rejects_out_of_range_confidence(
        self, authed_client: TestClient
    ) -> None:
        r = authed_client.patch(
            "/settings",
            headers={"X-API-Key": "test-key"},
            json={"confidence_threshold": 1.5},
        )
        assert r.status_code == 400


class TestSystemInfo:
    def test_system_info_is_public(self, authed_client: TestClient) -> None:
        r = authed_client.get("/system/info")
        assert r.status_code == 200
        body = r.json()
        assert body["version"]
        assert "total_jobs" in body
        assert "jobs_today" in body
        assert "lexware_dry_run" in body
        assert "confidence_threshold" in body


class TestAdminLog:
    def test_destructive_actions_get_logged(
        self, authed_client: TestClient, tmp_path: Path
    ) -> None:
        # The log path is hard-coded to logs/admin_actions.log relative to the
        # process CWD; we just verify a delete writes *some* line.
        jid = _seed_job(authed_client)
        log_path = Path("logs") / "admin_actions.log"
        before = log_path.read_text(encoding="utf-8") if log_path.exists() else ""
        authed_client.delete(f"/jobs/{jid}", headers={"X-API-Key": "test-key"})
        assert log_path.exists()
        after = log_path.read_text(encoding="utf-8")
        assert len(after) > len(before)
        assert "job_delete" in after
