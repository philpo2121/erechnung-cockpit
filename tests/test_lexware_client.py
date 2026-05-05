"""LexwareClient tests — fully mocked HTTP, no real API calls."""

from __future__ import annotations

import time
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock

import httpx
import pytest
from pydantic import SecretStr

from src.config import get_settings
from src.lexware_client import (
    LexwareClient,
    LexwareConfigError,
    LexwareError,
)
from src.models import (
    Adresse,
    Empfaenger,
    InvoiceData,
    Lieferant,
    Position,
)


def _invoice() -> InvoiceData:
    return InvoiceData(
        rechnungsnummer="LX-001",
        rechnungsdatum=date(2024, 5, 1),
        faelligkeitsdatum=date(2024, 5, 15),
        waehrung="EUR",
        lieferant=Lieferant(
            adresse=Adresse(
                name="Seller GmbH",
                strasse="Musterweg 1",
                plz="10115",
                ort="Berlin",
                land_iso="DE",
            ),
            ust_id="DE123456789",
        ),
        empfaenger=Empfaenger(adresse=Adresse(name="Buyer GmbH")),
        positionen=[
            Position(
                pos_nummer=1,
                beschreibung="Service",
                menge=Decimal("1"),
                einzelpreis_netto=Decimal("100.00"),
                gesamtpreis_netto=Decimal("100.00"),
                ust_satz_prozent=Decimal("19"),
            )
        ],
        summe_netto=Decimal("100.00"),
        summe_ust=Decimal("19.00"),
        summe_brutto=Decimal("119.00"),
        extraction_method="xml_ubl",
    )


def _mk_response(*, status: int = 200, body: dict | None = None) -> MagicMock:
    response = MagicMock(spec=httpx.Response)
    response.status_code = status
    response.is_success = 200 <= status < 300
    response.json.return_value = body or {}
    response.text = "" if body is None else str(body)
    response.headers = {"x-request-id": "req_test"}
    return response


def _mk_client(responses: list[MagicMock]) -> MagicMock:
    fake = MagicMock(spec=httpx.Client)
    fake.request.side_effect = responses
    fake.post.side_effect = responses  # for file attach
    return fake


@pytest.fixture
def settings_with_token():
    return get_settings().model_copy(
        update={
            "lexware_api_token": SecretStr("test-token-12345"),
            "lexware_rate_limit_per_sec": 100.0,  # don't sleep in tests
        }
    )


class TestSetup:
    def test_missing_token_raises(self) -> None:
        s = get_settings().model_copy(update={"lexware_api_token": SecretStr("")})
        with pytest.raises(LexwareConfigError, match="LEXWARE_API_TOKEN"):
            LexwareClient(s)


class TestConnection:
    def test_test_connection_success(self, settings_with_token) -> None:
        fake = _mk_client([_mk_response(status=200, body={"organizationId": "x"})])
        client = LexwareClient(settings_with_token, http_client=fake)
        assert client.test_connection() is True

    def test_test_connection_failure(self, settings_with_token) -> None:
        fake = _mk_client([_mk_response(status=401)])
        client = LexwareClient(settings_with_token, http_client=fake)
        assert client.test_connection() is False


class TestContactLookup:
    def test_finds_existing_by_vat_id(self, settings_with_token) -> None:
        fake = _mk_client([_mk_response(body={"content": [{"id": "c-existing-1"}]})])
        client = LexwareClient(settings_with_token, http_client=fake)
        cid = client.find_or_create_contact(_invoice().lieferant)
        assert cid == "c-existing-1"
        # Verify it queried by vatRegistrationNumber.
        call = fake.request.call_args_list[0]
        assert "vatRegistrationNumber" in call.kwargs["params"]

    def test_falls_back_to_name_lookup(self, settings_with_token) -> None:
        fake = _mk_client(
            [
                _mk_response(body={"content": []}),  # vat-id miss
                _mk_response(body={"content": [{"id": "c-by-name"}]}),  # name hit
            ]
        )
        client = LexwareClient(settings_with_token, http_client=fake)
        cid = client.find_or_create_contact(_invoice().lieferant)
        assert cid == "c-by-name"

    def test_creates_new_when_no_match(self, settings_with_token) -> None:
        fake = _mk_client(
            [
                _mk_response(body={"content": []}),  # vat-id miss
                _mk_response(body={"content": []}),  # name miss
                _mk_response(status=201, body={"id": "c-new"}),
            ]
        )
        client = LexwareClient(settings_with_token, http_client=fake)
        cid = client.find_or_create_contact(_invoice().lieferant)
        assert cid == "c-new"
        post_call = fake.request.call_args_list[2]
        assert post_call.args[0] == "POST"
        body = post_call.kwargs["json"]
        assert body["roles"] == {"vendor": {}}
        assert body["company"]["vatRegistrationId"] == "DE123456789"


class TestVoucherUpload:
    def test_upload_voucher_success(self, settings_with_token, tmp_path: Path) -> None:
        original = tmp_path / "src.xml"
        original.write_text("<x/>")
        # 1 request for voucher creation, 1 for file attach
        fake = MagicMock(spec=httpx.Client)
        fake.request.return_value = _mk_response(status=201, body={"id": "v-123"})
        fake.post.return_value = _mk_response(status=204, body={})
        client = LexwareClient(settings_with_token, http_client=fake)
        result = client.upload_voucher(_invoice(), original, contact_id="c-1")
        assert result.voucher_id == "v-123"
        assert result.contact_id == "c-1"
        assert result.permalink_url.endswith("/v-123")
        assert result.file_attached is True
        # Verify body structure
        body = fake.request.call_args.kwargs["json"]
        assert body["type"] == "purchaseinvoice"
        assert body["contactId"] == "c-1"
        assert body["totalGrossAmount"] == 119.00
        # Lexware rejects shippingDate for purchaseinvoice — must be absent.
        assert "shippingDate" not in body

    def test_upload_voucher_400_raises(self, settings_with_token, tmp_path: Path) -> None:
        original = tmp_path / "src.xml"
        original.write_text("<x/>")
        fake = MagicMock(spec=httpx.Client)
        fake.request.return_value = _mk_response(status=400, body={"error": "x"})
        client = LexwareClient(settings_with_token, http_client=fake)
        with pytest.raises(LexwareError, match="400"):
            client.upload_voucher(_invoice(), original, contact_id="c-1")

    def test_upload_continues_when_file_attach_fails(
        self, settings_with_token, tmp_path: Path
    ) -> None:
        original = tmp_path / "src.xml"
        original.write_text("<x/>")
        fake = MagicMock(spec=httpx.Client)
        fake.request.return_value = _mk_response(status=201, body={"id": "v-1"})
        fake.post.return_value = _mk_response(status=500)
        client = LexwareClient(settings_with_token, http_client=fake)
        result = client.upload_voucher(_invoice(), original, contact_id="c-1")
        assert result.voucher_id == "v-1"
        assert result.file_attached is False


class TestRateLimit:
    def test_rate_limiter_throttles_below_limit(self) -> None:
        from src.lexware_client import _RateLimiter

        rl = _RateLimiter(rate_per_sec=2.0)
        start = time.monotonic()
        for _ in range(3):
            rl.wait()
        elapsed = time.monotonic() - start
        # 3 calls @ 2/sec → ≥1.0s (between 1st and 2nd, and 2nd and 3rd, each 0.5s)
        assert elapsed >= 0.9


class TestPermalinkUrl:
    def test_url_format(self, settings_with_token) -> None:
        fake = _mk_client([])
        client = LexwareClient(settings_with_token, http_client=fake)
        url = client.get_voucher_url("abc-123")
        assert url == "https://app.lexware.de/permalink/vouchers/view/abc-123"
