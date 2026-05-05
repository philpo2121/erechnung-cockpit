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


def _contact_entry(
    cid: str, *, name: str | None = None, vat: str | None = None
) -> dict:
    """Build a Lexware contact response entry shaped like the live API."""
    company: dict = {}
    if name is not None:
        company["name"] = name
    if vat is not None:
        company["vatRegistrationId"] = vat
    return {"id": cid, "company": company}


def _invoice_no_vat() -> InvoiceData:
    inv = _invoice()
    inv.lieferant.ust_id = None
    return inv


class TestContactLookup:
    def test_finds_existing_by_exact_vat_id(self, settings_with_token) -> None:
        # Single candidate with matching VAT → reuse.
        fake = _mk_client(
            [
                _mk_response(
                    body={
                        "content": [
                            _contact_entry(
                                "c-existing-1",
                                name="Seller GmbH",
                                vat="DE123456789",
                            )
                        ]
                    }
                )
            ]
        )
        client = LexwareClient(settings_with_token, http_client=fake)
        cid = client.find_or_create_contact(_invoice().lieferant)
        assert cid == "c-existing-1"
        # Lookup is by name (Lexware has no vatRegistrationNumber filter).
        call = fake.request.call_args_list[0]
        assert call.kwargs["params"]["name"] == "Seller GmbH"

    def test_creates_new_when_no_candidates(self, settings_with_token) -> None:
        fake = _mk_client(
            [
                _mk_response(body={"content": []}),
                _mk_response(status=201, body={"id": "c-new"}),
            ]
        )
        client = LexwareClient(settings_with_token, http_client=fake)
        cid = client.find_or_create_contact(_invoice().lieferant)
        assert cid == "c-new"
        post_call = fake.request.call_args_list[1]
        assert post_call.args[0] == "POST"
        body = post_call.kwargs["json"]
        assert body["roles"] == {"vendor": {}}
        assert body["company"]["vatRegistrationId"] == "DE123456789"

    def test_creates_new_when_name_matches_but_vat_differs(
        self, settings_with_token
    ) -> None:
        # Same company name, different VAT → must create new (VAT priority).
        fake = _mk_client(
            [
                _mk_response(
                    body={
                        "content": [
                            _contact_entry(
                                "c-other",
                                name="Seller GmbH",
                                vat="DE999999999",
                            )
                        ]
                    }
                ),
                _mk_response(status=201, body={"id": "c-new"}),
            ]
        )
        client = LexwareClient(settings_with_token, http_client=fake)
        cid = client.find_or_create_contact(_invoice().lieferant)
        assert cid == "c-new"
        # Verify a POST /contacts was made.
        post_call = fake.request.call_args_list[1]
        assert post_call.args[0] == "POST"

    def test_creates_new_when_multiple_candidates_no_vat_match(
        self, settings_with_token
    ) -> None:
        # Lexware substring match returns several contacts, none with our VAT.
        fake = _mk_client(
            [
                _mk_response(
                    body={
                        "content": [
                            _contact_entry("c-a", name="Berliner Bauhandel GmbH", vat="DE111"),
                            _contact_entry("c-b", name="Berliner Möbel GmbH", vat="DE222"),
                            _contact_entry("c-c", name="Seller Different", vat="DE333"),
                        ]
                    }
                ),
                _mk_response(status=201, body={"id": "c-new"}),
            ]
        )
        client = LexwareClient(settings_with_token, http_client=fake)
        cid = client.find_or_create_contact(_invoice().lieferant)
        assert cid == "c-new"

    def test_creates_new_when_multiple_vat_matches(self, settings_with_token) -> None:
        # Ambiguous: two contacts with the same VAT → can't pick safely.
        fake = _mk_client(
            [
                _mk_response(
                    body={
                        "content": [
                            _contact_entry("c-1", name="Seller GmbH", vat="DE123456789"),
                            _contact_entry("c-2", name="Seller GmbH (alt)", vat="DE123456789"),
                        ]
                    }
                ),
                _mk_response(status=201, body={"id": "c-new"}),
            ]
        )
        client = LexwareClient(settings_with_token, http_client=fake)
        cid = client.find_or_create_contact(_invoice().lieferant)
        assert cid == "c-new"

    def test_vat_normalization_matches_spaces_and_case(self, settings_with_token) -> None:
        # Lexware stores "de 123 456 789", lieferant has "DE123456789" — match.
        fake = _mk_client(
            [
                _mk_response(
                    body={
                        "content": [
                            _contact_entry(
                                "c-existing", name="Seller GmbH", vat="de 123 456 789"
                            )
                        ]
                    }
                )
            ]
        )
        client = LexwareClient(settings_with_token, http_client=fake)
        cid = client.find_or_create_contact(_invoice().lieferant)
        assert cid == "c-existing"

    def test_no_vat_id_uses_name_match_strictly(self, settings_with_token) -> None:
        # No VAT id → exact name match required.
        fake = _mk_client(
            [
                _mk_response(
                    body={
                        "content": [
                            _contact_entry("c-by-name", name="Seller GmbH"),
                            _contact_entry("c-substring", name="Seller GmbH Berlin"),
                        ]
                    }
                )
            ]
        )
        client = LexwareClient(settings_with_token, http_client=fake)
        cid = client.find_or_create_contact(_invoice_no_vat().lieferant)
        assert cid == "c-by-name"

    def test_no_vat_id_creates_when_no_exact_name(self, settings_with_token) -> None:
        fake = _mk_client(
            [
                _mk_response(
                    body={
                        "content": [
                            _contact_entry("c-substring", name="Seller GmbH Berlin"),
                        ]
                    }
                ),
                _mk_response(status=201, body={"id": "c-new"}),
            ]
        )
        client = LexwareClient(settings_with_token, http_client=fake)
        cid = client.find_or_create_contact(_invoice_no_vat().lieferant)
        assert cid == "c-new"

    def test_regression_unrelated_supplier_does_not_match(
        self, settings_with_token
    ) -> None:
        # Reproduces the original bug: searching for "Autoteile Europa GmbH"
        # against a server that returns "Berliner Bauhandel GmbH" (first row
        # in an unfiltered list) must NOT reuse that contact.
        autoteile = _invoice()
        autoteile.lieferant.adresse.name = "Autoteile Europa GmbH"
        autoteile.lieferant.ust_id = "DE987654321"
        fake = _mk_client(
            [
                _mk_response(
                    body={
                        "content": [
                            _contact_entry(
                                "c-berliner-bauhandel",
                                name="Berliner Bauhandel GmbH",
                                vat="DE201458963",
                            )
                        ]
                    }
                ),
                _mk_response(status=201, body={"id": "c-autoteile-new"}),
            ]
        )
        client = LexwareClient(settings_with_token, http_client=fake)
        cid = client.find_or_create_contact(autoteile.lieferant)
        assert cid == "c-autoteile-new"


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
