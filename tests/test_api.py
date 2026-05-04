"""FastAPI endpoint tests via TestClient — fully mocked, no live API calls."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from src.api import create_app
from src.config import get_settings
from src.lexware_client import LexwareUploadResult
from src.models import (
    Adresse,
    DetectionDetails,
    DetectionResult,
    Empfaenger,
    InvoiceData,
    InvoiceFormat,
    Lieferant,
    Position,
)
from src.pipeline import PipelineResult, StageResult


def _invoice_dict() -> dict:
    inv = InvoiceData(
        rechnungsnummer="API-1",
        rechnungsdatum=date(2024, 1, 1),
        waehrung="EUR",
        lieferant=Lieferant(adresse=Adresse(name="Seller")),
        empfaenger=Empfaenger(adresse=Adresse(name="Buyer")),
        positionen=[
            Position(
                pos_nummer=1,
                beschreibung="X",
                menge=Decimal("1"),
                einzelpreis_netto=Decimal("100"),
                gesamtpreis_netto=Decimal("100"),
                ust_satz_prozent=Decimal("19"),
            )
        ],
        summe_netto=Decimal("100"),
        summe_ust=Decimal("19"),
        summe_brutto=Decimal("119"),
        extraction_method="xml_ubl",
    )
    return inv.model_dump(mode="json")


def _stub_pipeline_result() -> PipelineResult:
    now = datetime.now(UTC)
    return PipelineResult(
        file_path="x",
        pipeline_id="00000000-0000-0000-0000-000000000000",
        started_at=now,
        completed_at=now,
        overall_success=True,
        requires_human_review=False,
        stages=[
            StageResult(
                stage="detect",
                success=True,
                duration_ms=1,
                output_summary="format=xrechnung_xml",
            ),
            StageResult(stage="extract", success=True, duration_ms=2, output_summary="ok"),
        ],
        detection=DetectionResult(
            file_path="x",
            format=InvoiceFormat.XRECHNUNG_XML,
            confidence=1.0,
            details=DetectionDetails(mime_type="text/xml", file_size_bytes=200),
        ),
    )


@pytest.fixture
def client_no_auth(tmp_path: Path) -> TestClient:
    settings = get_settings().model_copy(
        update={
            "cost_log_path": tmp_path / "costs.jsonl",
            "archive_dir": tmp_path / "archive",
            "api_auth_token": SecretStr(""),
        }
    )
    return TestClient(create_app(settings))


@pytest.fixture
def client_with_auth(tmp_path: Path) -> TestClient:
    settings = get_settings().model_copy(
        update={
            "cost_log_path": tmp_path / "costs.jsonl",
            "archive_dir": tmp_path / "archive",
            "api_auth_token": SecretStr("super-secret"),
        }
    )
    return TestClient(create_app(settings))


class TestHealth:
    def test_healthz(self, client_no_auth: TestClient) -> None:
        r = client_no_auth.get("/healthz")
        assert r.status_code == 200
        body = r.json()
        assert body["status"] == "ok"


class TestAuth:
    def test_no_token_passes_when_disabled(self, client_no_auth: TestClient) -> None:
        with patch("src.api.LexwareClient") as lex_mock:
            instance = lex_mock.return_value.__enter__.return_value
            instance.find_or_create_contact.return_value = "c-1"
            instance.upload_voucher.return_value = LexwareUploadResult(
                voucher_id="v-1",
                contact_id="c-1",
                permalink_url="https://app.lexware.de/permalink/vouchers/view/v-1",
                file_attached=False,
            )
            r = client_no_auth.post("/lexware/push", json=_invoice_dict())
        assert r.status_code == 200

    def test_missing_bearer_when_required(self, client_with_auth: TestClient) -> None:
        r = client_with_auth.post("/lexware/push", json=_invoice_dict())
        assert r.status_code == 401

    def test_wrong_token_rejected(self, client_with_auth: TestClient) -> None:
        r = client_with_auth.post(
            "/lexware/push",
            json=_invoice_dict(),
            headers={"Authorization": "Bearer wrong"},
        )
        assert r.status_code == 403


class TestDetect:
    def test_detect_xml(self, client_no_auth: TestClient, ubl_invoice_xml: Path) -> None:
        with ubl_invoice_xml.open("rb") as fh:
            r = client_no_auth.post("/detect", files={"file": ("test.xml", fh, "application/xml")})
        assert r.status_code == 200
        assert r.json()["format"] == "xrechnung_xml"


class TestPipelineEndpoint:
    def test_pipeline_routes_through_orchestrator(
        self, client_no_auth: TestClient, ubl_invoice_xml: Path
    ) -> None:
        with (
            ubl_invoice_xml.open("rb") as fh,
            patch("src.api.ProcessInvoicePipeline") as orch_mock,
        ):
            orch_mock.return_value.run.return_value = _stub_pipeline_result()
            r = client_no_auth.post(
                "/pipeline?upload=false&archive=false",
                files={"file": ("test.xml", fh, "application/xml")},
            )
        assert r.status_code == 200
        body = r.json()
        assert body["overall_success"] is True
        assert body["pipeline_id"]
        assert isinstance(body["stages"], list)


class TestLexwarePushEndpoint:
    def test_lexware_push_calls_client(self, client_no_auth: TestClient) -> None:
        with patch("src.api.LexwareClient") as lex_mock:
            instance = lex_mock.return_value.__enter__.return_value
            instance.find_or_create_contact.return_value = "c-1"
            instance.upload_voucher.return_value = LexwareUploadResult(
                voucher_id="v-1",
                contact_id="c-1",
                permalink_url="https://app.lexware.de/permalink/vouchers/view/v-1",
                file_attached=False,
            )
            r = client_no_auth.post("/lexware/push", json=_invoice_dict())
        assert r.status_code == 200
        body = r.json()
        assert body["voucher_id"] == "v-1"
