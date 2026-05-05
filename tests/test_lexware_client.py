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

    def test_vat_normalization_handles_swiss_format(self, settings_with_token) -> None:
        # CHE VAT comes in two formats: "CHE-123.456.789" vs "CHE123456789".
        inv = _invoice()
        inv.lieferant.adresse.name = "Schweizer AG"
        inv.lieferant.adresse.land_iso = "CH"
        inv.lieferant.ust_id = "CHE-123.456.789"
        fake = _mk_client(
            [
                _mk_response(
                    body={
                        "content": [
                            _contact_entry(
                                "c-ch",
                                name="Schweizer AG",
                                vat="CHE123456789",
                            )
                        ]
                    }
                )
            ]
        )
        client = LexwareClient(settings_with_token, http_client=fake)
        cid = client.find_or_create_contact(inv.lieferant)
        assert cid == "c-ch"

    def test_vat_normalization_handles_austrian_format(self, settings_with_token) -> None:
        # ATU prefix with optional spaces/dashes.
        inv = _invoice()
        inv.lieferant.adresse.name = "Österreich GmbH"
        inv.lieferant.adresse.land_iso = "AT"
        inv.lieferant.ust_id = "ATU 12345678"
        fake = _mk_client(
            [
                _mk_response(
                    body={
                        "content": [
                            _contact_entry(
                                "c-at",
                                name="Österreich GmbH",
                                vat="atu-12345678",
                            )
                        ]
                    }
                )
            ]
        )
        client = LexwareClient(settings_with_token, http_client=fake)
        cid = client.find_or_create_contact(inv.lieferant)
        assert cid == "c-at"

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


class TestVoucherPayload:
    """Direct tests on _build_voucher_payload — no HTTP."""

    @staticmethod
    def _payload(positionen: list[Position], **inv_overrides) -> dict:
        from src.lexware_client import LexwareClient as _LX

        inv = _invoice()
        inv.positionen = positionen
        # Extractor totals are intentionally wrong here — payload must
        # ignore them and derive from items.
        inv.summe_netto = inv_overrides.get("summe_netto", Decimal("0"))
        inv.summe_ust = inv_overrides.get("summe_ust", Decimal("0"))
        inv.summe_brutto = inv_overrides.get("summe_brutto", Decimal("0"))
        return _LX._build_voucher_payload(inv, contact_id="c-x")

    @staticmethod
    def _items_consistent(payload: dict) -> None:
        items = payload["voucherItems"]
        net_sum = sum(Decimal(str(i["amount"])) for i in items)
        tax_sum = sum(Decimal(str(i["taxAmount"])) for i in items)
        assert Decimal(str(payload["totalTaxAmount"])) == tax_sum
        assert Decimal(str(payload["totalGrossAmount"])) == net_sum + tax_sum

    def test_totals_derived_from_items_not_extractor(self) -> None:
        positionen = [
            Position(
                pos_nummer=1,
                beschreibung="A",
                menge=Decimal("1"),
                einzelpreis_netto=Decimal("100.00"),
                gesamtpreis_netto=Decimal("100.00"),
                ust_satz_prozent=Decimal("19"),
            )
        ]
        # Extractor says 999/999/999 — payload must ignore.
        body = self._payload(
            positionen,
            summe_netto=Decimal("999"),
            summe_ust=Decimal("999"),
            summe_brutto=Decimal("999"),
        )
        assert body["totalTaxAmount"] == 19.00
        assert body["totalGrossAmount"] == 119.00

    def test_rounding_half_up_at_two_decimals(self) -> None:
        # 33.335 must round to 33.34 (HALF_UP, not banker's).
        positionen = [
            Position(
                pos_nummer=1,
                beschreibung="A",
                menge=Decimal("1"),
                einzelpreis_netto=Decimal("33.335"),
                gesamtpreis_netto=Decimal("33.335"),
                ust_satz_prozent=Decimal("19"),
            )
        ]
        body = self._payload(positionen)
        assert body["voucherItems"][0]["amount"] == 33.34
        # 33.335 * 0.19 = 6.33365 → 6.33
        assert body["voucherItems"][0]["taxAmount"] == 6.33
        self._items_consistent(body)

    def test_multi_vat_rates_consistent_totals(self) -> None:
        # 7% + 19% mixed — common edge case (food + non-food).
        positionen = [
            Position(
                pos_nummer=1,
                beschreibung="Books",
                menge=Decimal("1"),
                einzelpreis_netto=Decimal("50.00"),
                gesamtpreis_netto=Decimal("50.00"),
                ust_satz_prozent=Decimal("7"),
            ),
            Position(
                pos_nummer=2,
                beschreibung="Tools",
                menge=Decimal("1"),
                einzelpreis_netto=Decimal("100.00"),
                gesamtpreis_netto=Decimal("100.00"),
                ust_satz_prozent=Decimal("19"),
            ),
        ]
        body = self._payload(positionen)
        assert body["voucherItems"][0]["taxRatePercent"] == 7.0
        assert body["voucherItems"][1]["taxRatePercent"] == 19.0
        assert body["totalTaxAmount"] == 3.50 + 19.00
        assert body["totalGrossAmount"] == 50.00 + 100.00 + 22.50
        self._items_consistent(body)

    def test_zero_vat_reverse_charge(self) -> None:
        # §13b reverse-charge: 0% VAT.
        positionen = [
            Position(
                pos_nummer=1,
                beschreibung="Bauleistung §13b",
                menge=Decimal("1"),
                einzelpreis_netto=Decimal("1234.56"),
                gesamtpreis_netto=Decimal("1234.56"),
                ust_satz_prozent=Decimal("0"),
            )
        ]
        body = self._payload(positionen)
        assert body["voucherItems"][0]["taxRatePercent"] == 0.0
        assert body["voucherItems"][0]["taxAmount"] == 0.00
        assert body["totalTaxAmount"] == 0.00
        assert body["totalGrossAmount"] == 1234.56

    def test_negative_line_item_preserves_sign(self) -> None:
        # Refund/credit line within an otherwise-positive purchaseinvoice.
        positionen = [
            Position(
                pos_nummer=1,
                beschreibung="Service",
                menge=Decimal("1"),
                einzelpreis_netto=Decimal("100.00"),
                gesamtpreis_netto=Decimal("100.00"),
                ust_satz_prozent=Decimal("19"),
            ),
            Position(
                pos_nummer=2,
                beschreibung="Refund",
                menge=Decimal("1"),
                einzelpreis_netto=Decimal("-12.00"),
                gesamtpreis_netto=Decimal("-12.00"),
                ust_satz_prozent=Decimal("19"),
            ),
        ]
        body = self._payload(positionen)
        assert body["voucherItems"][1]["amount"] == -12.00
        assert body["voucherItems"][1]["taxAmount"] == -2.28
        # Totals must still net out correctly.
        self._items_consistent(body)
        assert body["totalGrossAmount"] == (100.00 + 19.00) + (-12.00 + -2.28)

    def test_all_negative_switches_to_purchasecreditnote(self) -> None:
        # Vendor credit note: every line negative → flip type, send positive.
        positionen = [
            Position(
                pos_nummer=1,
                beschreibung="Gutschrift Pos 1",
                menge=Decimal("1"),
                einzelpreis_netto=Decimal("-100.00"),
                gesamtpreis_netto=Decimal("-100.00"),
                ust_satz_prozent=Decimal("19"),
            ),
            Position(
                pos_nummer=2,
                beschreibung="Gutschrift Pos 2",
                menge=Decimal("1"),
                einzelpreis_netto=Decimal("-50.00"),
                gesamtpreis_netto=Decimal("-50.00"),
                ust_satz_prozent=Decimal("19"),
            ),
        ]
        body = self._payload(positionen)
        assert body["type"] == "purchasecreditnote"
        # Lexware credit notes carry positive amounts.
        assert body["voucherItems"][0]["amount"] == 100.00
        assert body["voucherItems"][1]["amount"] == 50.00
        assert body["totalTaxAmount"] == 28.50
        assert body["totalGrossAmount"] == 178.50
        self._items_consistent(body)

    def test_mixed_with_negative_line_stays_purchaseinvoice(self) -> None:
        # Net total is still positive, so it's a normal invoice with a refund line.
        positionen = [
            Position(
                pos_nummer=1,
                beschreibung="Service",
                menge=Decimal("1"),
                einzelpreis_netto=Decimal("100.00"),
                gesamtpreis_netto=Decimal("100.00"),
                ust_satz_prozent=Decimal("19"),
            ),
            Position(
                pos_nummer=2,
                beschreibung="Refund",
                menge=Decimal("1"),
                einzelpreis_netto=Decimal("-12.00"),
                gesamtpreis_netto=Decimal("-12.00"),
                ust_satz_prozent=Decimal("19"),
            ),
        ]
        body = self._payload(positionen)
        assert body["type"] == "purchaseinvoice"
        assert body["voucherItems"][1]["amount"] == -12.00

    def test_many_items_sum_matches_to_the_cent(self) -> None:
        # Worst-case rounding: many items with sub-cent residuals.
        positionen = [
            Position(
                pos_nummer=i,
                beschreibung=f"Item {i}",
                menge=Decimal("1"),
                einzelpreis_netto=Decimal("0.01"),
                gesamtpreis_netto=Decimal("0.01"),
                ust_satz_prozent=Decimal("19"),
            )
            for i in range(1, 101)
        ]
        body = self._payload(positionen)
        # Each item: tax = 0.01 * 0.19 = 0.0019 → 0.00
        # Sum tax = 0.00 (NOT 0.19) — totals must mirror what we send.
        self._items_consistent(body)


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
