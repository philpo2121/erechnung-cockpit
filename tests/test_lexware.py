"""Lexware client tests — fully mocked HTTP."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from unittest.mock import MagicMock

import httpx
import pytest
from pydantic import SecretStr

from src.config import get_settings
from src.lexware import (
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
        lieferant=Lieferant(adresse=Adresse(name="Seller GmbH"), ust_id="DE123456789"),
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


@pytest.fixture
def settings_with_token():
    return get_settings().model_copy(update={"lexware_api_token": SecretStr("test-token-12345")})


def _fake_http(*, json_body: dict | None = None, status: int = 201) -> MagicMock:
    fake = MagicMock(spec=httpx.Client)
    response = MagicMock()
    response.status_code = status
    response.is_success = 200 <= status < 300
    response.text = "" if json_body is None else str(json_body)
    response.json.return_value = json_body or {}
    fake.post.return_value = response
    return fake


class TestSetup:
    def test_missing_token_raises(self) -> None:
        settings = get_settings().model_copy(update={"lexware_api_token": SecretStr("")})
        with pytest.raises(LexwareConfigError, match="LEXWARE_API_TOKEN"):
            LexwareClient(settings)


class TestPushHappyPath:
    def test_returns_voucher_id(self, settings_with_token) -> None:
        fake = _fake_http(json_body={"id": "vch_123", "resourceUri": "https://x"})
        client = LexwareClient(settings_with_token, http_client=fake)
        result = client.push_invoice(_invoice())
        assert result.voucher_id == "vch_123"
        assert result.resource_uri == "https://x"
        # Validate request body shape
        call_kwargs = fake.post.call_args.kwargs
        body = call_kwargs["json"]
        assert body["type"] == "purchaseinvoice"
        assert body["voucherNumber"] == "LX-001"
        assert body["totalGrossAmount"] == 119.00
        assert body["totalTaxAmount"] == 19.00
        assert len(body["voucherItems"]) == 1
        assert body["voucherItems"][0]["amount"] == 100.00
        assert body["voucherItems"][0]["taxRatePercent"] == 19.0

    def test_url_uses_base_url_from_settings(self, settings_with_token) -> None:
        fake = _fake_http(json_body={"id": "x"})
        client = LexwareClient(settings_with_token, http_client=fake)
        client.push_invoice(_invoice())
        url = fake.post.call_args.args[0]
        assert url.endswith("/vouchers")
        assert "lexoffice.io" in url


class TestPushErrors:
    def test_4xx_raises(self, settings_with_token) -> None:
        fake = _fake_http(json_body={"error": "bad"}, status=400)
        client = LexwareClient(settings_with_token, http_client=fake)
        with pytest.raises(LexwareError, match="400"):
            client.push_invoice(_invoice())

    def test_5xx_raises(self, settings_with_token) -> None:
        fake = _fake_http(json_body={}, status=500)
        client = LexwareClient(settings_with_token, http_client=fake)
        with pytest.raises(LexwareError, match="500"):
            client.push_invoice(_invoice())

    def test_missing_id_raises(self, settings_with_token) -> None:
        fake = _fake_http(json_body={"foo": "bar"})
        client = LexwareClient(settings_with_token, http_client=fake)
        with pytest.raises(LexwareError, match="missing voucher id"):
            client.push_invoice(_invoice())
