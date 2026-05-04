"""FastAPI endpoint tests via TestClient (no live server, no real Lexware)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from src.api import create_app
from src.config import get_settings
from src.models import (
    Adresse,
    Empfaenger,
    InvoiceData,
    Lieferant,
    Position,
)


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


@pytest.fixture
def client_no_auth(tmp_path: Path) -> TestClient:
    settings = get_settings().model_copy(
        update={
            "cost_log_path": tmp_path / "costs.jsonl",
            "api_auth_token": SecretStr(""),
        }
    )
    return TestClient(create_app(settings))


@pytest.fixture
def client_with_auth(tmp_path: Path) -> TestClient:
    settings = get_settings().model_copy(
        update={
            "cost_log_path": tmp_path / "costs.jsonl",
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
        assert "version" in body


class TestAuth:
    def test_no_token_passes_when_disabled(self, client_no_auth: TestClient) -> None:
        # Endpoint that needs no body/file: lexware/push with stubbed client.
        with patch("src.api.LexwareClient") as lex_mock:
            lex_mock.return_value.__enter__.return_value.push_invoice.return_value = __import__(
                "src.lexware", fromlist=["LexwarePushResult"]
            ).LexwarePushResult(voucher_id="vch", raw={"id": "vch"})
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

    def test_correct_token_passes(self, client_with_auth: TestClient) -> None:
        with patch("src.api.LexwareClient") as lex_mock:
            from src.lexware import LexwarePushResult

            lex_mock.return_value.__enter__.return_value.push_invoice.return_value = (
                LexwarePushResult(voucher_id="vch", raw={"id": "vch"})
            )
            r = client_with_auth.post(
                "/lexware/push",
                json=_invoice_dict(),
                headers={"Authorization": "Bearer super-secret"},
            )
        assert r.status_code == 200


class TestDetect:
    def test_detect_xml(self, client_no_auth: TestClient, ubl_invoice_xml: Path) -> None:
        with ubl_invoice_xml.open("rb") as fh:
            r = client_no_auth.post("/detect", files={"file": ("test.xml", fh, "application/xml")})
        assert r.status_code == 200
        assert r.json()["format"] == "xrechnung_xml"


class TestPipeline:
    def test_pipeline_xml_routes_through_orchestrator(
        self, client_no_auth: TestClient, ubl_invoice_xml: Path
    ) -> None:
        from src.pipeline import PipelineResult

        stub = PipelineResult(
            file_path="x",
            detection=__import__("src.models", fromlist=["DetectionResult"]).DetectionResult(
                file_path="x",
                format=__import__(
                    "src.models", fromlist=["InvoiceFormat"]
                ).InvoiceFormat.XRECHNUNG_XML,
                confidence=1.0,
                details=__import__("src.models", fromlist=["DetectionDetails"]).DetectionDetails(
                    mime_type="text/xml", file_size_bytes=200
                ),
            ),
            pipeline_status="ok",
            requires_human_review=False,
        )
        with (
            ubl_invoice_xml.open("rb") as fh,
            patch("src.api.PipelineOrchestrator") as orch_mock,
        ):
            orch_mock.return_value.run.return_value = stub
            r = client_no_auth.post(
                "/pipeline",
                files={"file": ("test.xml", fh, "application/xml")},
            )
        assert r.status_code == 200
        body = r.json()
        assert body["pipeline_status"] == "ok"
        assert body["detection"]["format"] == "xrechnung_xml"


class TestLexwarePushFromPipeline:
    def test_skips_push_when_review_needed(
        self, client_no_auth: TestClient, hello_pdf: Path
    ) -> None:
        with (
            hello_pdf.open("rb") as fh,
            patch("src.pipeline.PipelineOrchestrator.run") as run_mock,
        ):
            from src.models import (
                DetectionDetails,
                DetectionResult,
                InvoiceFormat,
            )
            from src.pipeline import PipelineResult

            run_mock.return_value = PipelineResult(
                file_path=str(hello_pdf),
                detection=DetectionResult(
                    file_path=str(hello_pdf),
                    format=InvoiceFormat.PDF_ONLY,
                    confidence=0.9,
                    details=DetectionDetails(mime_type="application/pdf", file_size_bytes=400),
                ),
                pipeline_status="review",
                requires_human_review=True,
                invoice=InvoiceData.model_validate(_invoice_dict()),
            )
            r = client_no_auth.post(
                "/lexware/push-from-pipeline",
                files={"file": ("test.pdf", fh, "application/pdf")},
            )
        assert r.status_code == 200
        body = r.json()
        assert body["pushed"] is False
        assert body["lexware"] is None
