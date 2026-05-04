"""FastAPI endpoint tests for the Step 5 demo API."""

from __future__ import annotations

import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from src.api import create_app
from src.config import get_settings


@pytest.fixture
def client(tmp_path: Path):
    settings = get_settings().model_copy(
        update={
            "archive_dir": tmp_path / "archive",
            "cost_log_path": tmp_path / "costs.jsonl",
            "api_key": SecretStr(""),
            "lexware_dry_run": True,
        }
    )
    with TestClient(create_app(settings)) as c:
        yield c


@pytest.fixture
def authed_client(tmp_path: Path):
    settings = get_settings().model_copy(
        update={
            "archive_dir": tmp_path / "archive",
            "cost_log_path": tmp_path / "costs.jsonl",
            "api_key": SecretStr("super-secret"),
            "lexware_dry_run": True,
        }
    )
    with TestClient(create_app(settings)) as c:
        yield c


class TestHealth:
    def test_healthz(self, client: TestClient) -> None:
        r = client.get("/health")
        assert r.status_code == 200
        body = r.json()
        assert body["status"] == "ok"
        assert body["lexware_dry_run"] is True


class TestDashboardHtml:
    def test_root_returns_html(self, client: TestClient) -> None:
        r = client.get("/")
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("text/html")
        assert "Eingangsrechnungen" in r.text


class TestStats:
    def test_stats_when_empty(self, client: TestClient) -> None:
        r = client.get("/stats")
        assert r.status_code == 200
        body = r.json()
        assert body["total"] == 0
        assert body["completed"] == 0
        assert body["success_rate"] == 0.0


class TestApiKeyEnforcement:
    """Only POST /process requires X-API-Key. GET endpoints are public."""

    def test_get_jobs_is_public(self, authed_client: TestClient) -> None:
        r = authed_client.get("/jobs")
        assert r.status_code == 200

    def test_get_stats_is_public(self, authed_client: TestClient) -> None:
        r = authed_client.get("/stats")
        assert r.status_code == 200

    def test_post_process_no_key_rejected(self, authed_client: TestClient, ubl_invoice_xml) -> None:
        with ubl_invoice_xml.open("rb") as fh:
            r = authed_client.post("/process", files={"file": ("x.xml", fh, "application/xml")})
        assert r.status_code == 401

    def test_post_process_wrong_key_rejected(
        self, authed_client: TestClient, ubl_invoice_xml
    ) -> None:
        with ubl_invoice_xml.open("rb") as fh:
            r = authed_client.post(
                "/process",
                files={"file": ("x.xml", fh, "application/xml")},
                headers={"X-API-Key": "wrong"},
            )
        assert r.status_code == 403

    def test_post_process_correct_key_passes(
        self, authed_client: TestClient, ubl_invoice_xml
    ) -> None:
        with ubl_invoice_xml.open("rb") as fh:
            r = authed_client.post(
                "/process",
                files={"file": ("x.xml", fh, "application/xml")},
                headers={"X-API-Key": "super-secret"},
            )
        assert r.status_code == 202


class TestProcessHappyPath:
    def test_process_xrechnung_runs_to_completion(
        self, client: TestClient, ubl_invoice_xml: Path
    ) -> None:
        with ubl_invoice_xml.open("rb") as fh:
            r = client.post(
                "/process",
                files={"file": ("01.01a-INVOICE_ubl.xml", fh, "application/xml")},
            )
        assert r.status_code == 202
        body = r.json()
        assert body["status"] == "pending"
        job_id = body["job_id"]

        # Poll the job until it's no longer pending/running.
        deadline = time.monotonic() + 10
        last = None
        while time.monotonic() < deadline:
            r = client.get(f"/jobs/{job_id}")
            assert r.status_code == 200
            last = r.json()
            if last["status"] in {"completed", "failed"}:
                break
            time.sleep(0.1)
        assert last is not None
        assert last["status"] in {"completed", "failed"}, last


class TestProcessIdempotency:
    def test_second_upload_marks_duplicate(self, client: TestClient, ubl_invoice_xml: Path) -> None:
        # First upload — let it complete.
        with ubl_invoice_xml.open("rb") as fh:
            r = client.post("/process", files={"file": ("a.xml", fh, "application/xml")})
        first_id = r.json()["job_id"]
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            r = client.get(f"/jobs/{first_id}")
            if r.json()["status"] == "completed":
                break
            time.sleep(0.1)

        # Second upload of identical bytes.
        with ubl_invoice_xml.open("rb") as fh:
            r = client.post("/process", files={"file": ("a.xml", fh, "application/xml")})
        body = r.json()
        assert body["status"] == "duplicate"
        assert body["duplicate_of"] == first_id


class TestJobsList:
    def test_jobs_list_after_upload(self, client: TestClient, ubl_invoice_xml: Path) -> None:
        with ubl_invoice_xml.open("rb") as fh:
            client.post("/process", files={"file": ("x.xml", fh, "application/xml")})
        r = client.get("/jobs?limit=10")
        assert r.status_code == 200
        rows = r.json()
        assert len(rows) >= 1
        assert "file_hash" in rows[0]


class TestJobDetailHtml:
    def test_html_detail_renders_after_upload(
        self, client: TestClient, ubl_invoice_xml: Path
    ) -> None:
        with ubl_invoice_xml.open("rb") as fh:
            r = client.post("/process", files={"file": ("x.xml", fh, "application/xml")})
        job_id = r.json()["job_id"]
        # Don't wait for completion; the detail page must render any state.
        r = client.get(f"/jobs/{job_id}/view")
        assert r.status_code == 200
        assert "Pipeline" in r.text or job_id[:8] in r.text


class TestEmptyUploadRejected:
    def test_empty_body_400(self, client: TestClient) -> None:
        r = client.post("/process", files={"file": ("empty.pdf", b"", "application/pdf")})
        assert r.status_code == 400
