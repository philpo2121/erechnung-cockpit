"""Tests for src.zugferd_generator."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from lxml import etree
from pypdf import PdfReader, PdfWriter

from src.models import (
    Adresse,
    Empfaenger,
    InvoiceData,
    Lieferant,
    Position,
)
from src.zugferd_generator import (
    CII_NS,
    ZUGFeRDGenerationError,
    build_cii_xml,
    generate_zugferd_from_pdf,
)


def _invoice() -> InvoiceData:
    return InvoiceData(
        rechnungsnummer="ZF-001",
        rechnungsdatum=date(2024, 5, 1),
        faelligkeitsdatum=date(2024, 5, 31),
        liefer_oder_leistungsdatum=date(2024, 5, 1),
        waehrung="EUR",
        lieferant=Lieferant(
            adresse=Adresse(
                name="Müller Maschinenbau GmbH",
                strasse="Industriestraße 12",
                plz="10115",
                ort="Berlin",
                land_iso="DE",
            ),
            ust_id="DE123456789",
        ),
        empfaenger=Empfaenger(
            adresse=Adresse(name="ACME GmbH", land_iso="DE"),
            ust_id="DE987654321",
        ),
        positionen=[
            Position(
                pos_nummer=1,
                beschreibung="Beratungsleistung",
                menge=Decimal("10"),
                einheit="HUR",
                einzelpreis_netto=Decimal("150.00"),
                gesamtpreis_netto=Decimal("1500.00"),
                ust_satz_prozent=Decimal("19"),
            )
        ],
        summe_netto=Decimal("1500.00"),
        summe_ust=Decimal("285.00"),
        summe_brutto=Decimal("1785.00"),
        extraction_method="manual",
    )


@pytest.fixture
def source_pdf(tmp_path: Path) -> Path:
    p = tmp_path / "src.pdf"
    writer = PdfWriter()
    writer.add_blank_page(width=595, height=842)
    with p.open("wb") as fh:
        writer.write(fh)
    return p


class TestBuildCiiXml:
    def test_xml_parses(self) -> None:
        xml = build_cii_xml(_invoice())
        root = etree.fromstring(xml)
        assert etree.QName(root.tag).namespace == CII_NS

    def test_required_fields_present(self) -> None:
        xml = build_cii_xml(_invoice())
        root = etree.fromstring(xml)
        ns = {
            "rsm": CII_NS,
            "ram": (
                "urn:un:unece:uncefact:data:standard:ReusableAggregateBusinessInformationEntity:100"
            ),
        }
        # BT-1
        bt1 = root.find(".//rsm:ExchangedDocument/ram:ID", ns)
        assert bt1 is not None and bt1.text == "ZF-001"
        # BT-112 GrandTotalAmount
        gt = root.find(".//ram:GrandTotalAmount", ns)
        assert gt is not None and gt.text == "1785.00"
        # BT-31 Seller VAT
        vat = root.find(".//ram:SellerTradeParty//ram:SpecifiedTaxRegistration/ram:ID", ns)
        assert vat is not None and vat.text == "DE123456789"


class TestGenerateZugferdFromPdf:
    def test_creates_pdf_with_factur_x_attachment(self, source_pdf: Path, tmp_path: Path) -> None:
        out = tmp_path / "out-zugferd.pdf"
        result_path = generate_zugferd_from_pdf(source_pdf, _invoice(), out)
        assert result_path == out
        assert out.exists()
        assert out.stat().st_size > 0

        # Verify the embedded XML is reachable via pypdf attachments.
        with out.open("rb") as fh:
            reader = PdfReader(fh)
            attachments = dict(reader.attachments)
        names = {n.lower() for n in attachments}
        assert "factur-x.xml" in names

    def test_missing_source_raises(self, tmp_path: Path) -> None:
        with pytest.raises(ZUGFeRDGenerationError, match="missing"):
            generate_zugferd_from_pdf(tmp_path / "nope.pdf", _invoice(), tmp_path / "out.pdf")
