"""Generate ZUGFeRD/Factur-X PDFs from a plain PDF + :class:`InvoiceData`.

Builds an EN 16931 CII-compliant XML (BASIC profile) from the canonical
invoice payload and embeds it into the source PDF as the standard
``factur-x.xml`` attachment using the ``factur-x`` library.
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Final

import structlog
from facturx import generate_from_file
from lxml import etree

from src.models import InvoiceData, Position

logger = structlog.get_logger(__name__)


CII_NS: Final[str] = "urn:un:unece:uncefact:data:standard:CrossIndustryInvoice:100"
RAM_NS: Final[str] = (
    "urn:un:unece:uncefact:data:standard:ReusableAggregateBusinessInformationEntity:100"
)
UDT_NS: Final[str] = "urn:un:unece:uncefact:data:standard:UnqualifiedDataType:100"

NSMAP: Final[dict[str, str]] = {"rsm": CII_NS, "ram": RAM_NS, "udt": UDT_NS}

GUIDELINE_BASIC: Final[str] = "urn:cen.eu:en16931:2017#compliant#urn:factur-x.eu:1p0:basic"


class ZUGFeRDGenerationError(Exception):
    """Raised when CII generation or PDF embedding fails."""


def generate_zugferd_from_pdf(
    original_pdf: Path,
    invoice_data: InvoiceData,
    output_path: Path,
) -> Path:
    """Embed a CII XML built from *invoice_data* into *original_pdf*.

    Args:
        original_pdf: Source PDF (any version; will be rewritten as PDF/A-3).
        invoice_data: Canonical invoice payload (drives the CII XML).
        output_path: Destination ZUGFeRD PDF.

    Returns:
        ``output_path`` once the file is written.

    Raises:
        ZUGFeRDGenerationError: On invalid input or embedding failure.
    """
    if not original_pdf.exists():
        raise ZUGFeRDGenerationError(f"Source PDF missing: {original_pdf}")

    xml_bytes = build_cii_xml(invoice_data)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        # factur-x writes the result back into the source PDF unless we copy
        # first; mutate a copy so the caller's input stays untouched.
        import shutil

        shutil.copy2(original_pdf, output_path)
        generate_from_file(
            str(output_path),
            xml_bytes,
            check_xsd=False,
            attachments={},
        )
    except Exception as exc:
        raise ZUGFeRDGenerationError(f"factur-x embedding failed: {exc}") from exc

    logger.info("zugferd_generated", output=str(output_path), bytes=len(xml_bytes))
    return output_path


# ─── CII XML builder ───────────────────────────────────────────────────────────


def build_cii_xml(invoice: InvoiceData) -> bytes:
    """Build a CII (BASIC profile) invoice XML from *invoice*."""

    rsm = etree.Element(_q("rsm", "CrossIndustryInvoice"), nsmap=NSMAP)

    # ExchangedDocumentContext
    ctx = etree.SubElement(rsm, _q("rsm", "ExchangedDocumentContext"))
    guideline = etree.SubElement(ctx, _q("ram", "GuidelineSpecifiedDocumentContextParameter"))
    etree.SubElement(guideline, _q("ram", "ID")).text = GUIDELINE_BASIC

    # ExchangedDocument
    doc = etree.SubElement(rsm, _q("rsm", "ExchangedDocument"))
    etree.SubElement(doc, _q("ram", "ID")).text = invoice.rechnungsnummer
    etree.SubElement(doc, _q("ram", "TypeCode")).text = "380"
    issue = etree.SubElement(doc, _q("ram", "IssueDateTime"))
    _date_string(issue, invoice.rechnungsdatum.strftime("%Y%m%d"))

    # SupplyChainTradeTransaction
    txn = etree.SubElement(rsm, _q("rsm", "SupplyChainTradeTransaction"))

    # Lines
    for pos in invoice.positionen:
        line = etree.SubElement(txn, _q("ram", "IncludedSupplyChainTradeLineItem"))
        line_doc = etree.SubElement(line, _q("ram", "AssociatedDocumentLineDocument"))
        etree.SubElement(line_doc, _q("ram", "LineID")).text = str(pos.pos_nummer)

        product = etree.SubElement(line, _q("ram", "SpecifiedTradeProduct"))
        etree.SubElement(product, _q("ram", "Name")).text = pos.beschreibung[:512]

        agreement = etree.SubElement(line, _q("ram", "SpecifiedLineTradeAgreement"))
        net_price = etree.SubElement(agreement, _q("ram", "NetPriceProductTradePrice"))
        etree.SubElement(net_price, _q("ram", "ChargeAmount")).text = _money(pos.einzelpreis_netto)

        delivery = etree.SubElement(line, _q("ram", "SpecifiedLineTradeDelivery"))
        billed = etree.SubElement(delivery, _q("ram", "BilledQuantity"))
        billed.text = _decimal_str(pos.menge)
        billed.set("unitCode", pos.einheit or "C62")

        settle = etree.SubElement(line, _q("ram", "SpecifiedLineTradeSettlement"))
        tax = etree.SubElement(settle, _q("ram", "ApplicableTradeTax"))
        etree.SubElement(tax, _q("ram", "TypeCode")).text = "VAT"
        etree.SubElement(tax, _q("ram", "CategoryCode")).text = "S"
        etree.SubElement(tax, _q("ram", "RateApplicablePercent")).text = _decimal_str(
            pos.ust_satz_prozent
        )
        line_sum = etree.SubElement(
            settle, _q("ram", "SpecifiedTradeSettlementLineMonetarySummation")
        )
        etree.SubElement(line_sum, _q("ram", "LineTotalAmount")).text = _money(
            pos.gesamtpreis_netto
        )

    # Header agreement (parties)
    agreement = etree.SubElement(txn, _q("ram", "ApplicableHeaderTradeAgreement"))
    seller = etree.SubElement(agreement, _q("ram", "SellerTradeParty"))
    etree.SubElement(seller, _q("ram", "Name")).text = invoice.lieferant.adresse.name
    if any(
        v
        for v in [
            invoice.lieferant.adresse.strasse,
            invoice.lieferant.adresse.plz,
            invoice.lieferant.adresse.ort,
            invoice.lieferant.adresse.land_iso,
        ]
    ):
        addr = etree.SubElement(seller, _q("ram", "PostalTradeAddress"))
        if invoice.lieferant.adresse.plz:
            etree.SubElement(addr, _q("ram", "PostcodeCode")).text = invoice.lieferant.adresse.plz
        if invoice.lieferant.adresse.strasse:
            etree.SubElement(addr, _q("ram", "LineOne")).text = invoice.lieferant.adresse.strasse
        if invoice.lieferant.adresse.ort:
            etree.SubElement(addr, _q("ram", "CityName")).text = invoice.lieferant.adresse.ort
        etree.SubElement(addr, _q("ram", "CountryID")).text = (
            invoice.lieferant.adresse.land_iso or "DE"
        )
    if invoice.lieferant.ust_id:
        reg = etree.SubElement(seller, _q("ram", "SpecifiedTaxRegistration"))
        vat_id = etree.SubElement(reg, _q("ram", "ID"))
        vat_id.set("schemeID", "VA")
        vat_id.text = invoice.lieferant.ust_id

    buyer = etree.SubElement(agreement, _q("ram", "BuyerTradeParty"))
    etree.SubElement(buyer, _q("ram", "Name")).text = invoice.empfaenger.adresse.name
    # PostalTradeAddress is mandatory in EN 16931 BASIC profile.
    buyer_addr = etree.SubElement(buyer, _q("ram", "PostalTradeAddress"))
    if invoice.empfaenger.adresse.plz:
        etree.SubElement(buyer_addr, _q("ram", "PostcodeCode")).text = (
            invoice.empfaenger.adresse.plz
        )
    if invoice.empfaenger.adresse.strasse:
        etree.SubElement(buyer_addr, _q("ram", "LineOne")).text = (
            invoice.empfaenger.adresse.strasse
        )
    if invoice.empfaenger.adresse.ort:
        etree.SubElement(buyer_addr, _q("ram", "CityName")).text = (
            invoice.empfaenger.adresse.ort
        )
    etree.SubElement(buyer_addr, _q("ram", "CountryID")).text = (
        invoice.empfaenger.adresse.land_iso or "DE"
    )
    if invoice.empfaenger.ust_id:
        reg = etree.SubElement(buyer, _q("ram", "SpecifiedTaxRegistration"))
        vat_id = etree.SubElement(reg, _q("ram", "ID"))
        vat_id.set("schemeID", "VA")
        vat_id.text = invoice.empfaenger.ust_id

    # Header delivery (mandatory empty event)
    delivery = etree.SubElement(txn, _q("ram", "ApplicableHeaderTradeDelivery"))
    if invoice.liefer_oder_leistungsdatum is not None:
        event = etree.SubElement(delivery, _q("ram", "ActualDeliverySupplyChainEvent"))
        occ = etree.SubElement(event, _q("ram", "OccurrenceDateTime"))
        _date_string(occ, invoice.liefer_oder_leistungsdatum.strftime("%Y%m%d"))

    # Header settlement (totals + VAT breakdown)
    settle = etree.SubElement(txn, _q("ram", "ApplicableHeaderTradeSettlement"))
    etree.SubElement(settle, _q("ram", "InvoiceCurrencyCode")).text = invoice.waehrung

    # VAT breakdown — collapse positions by USt rate.
    by_rate: dict[Decimal, list[Position]] = {}
    for pos in invoice.positionen:
        by_rate.setdefault(pos.ust_satz_prozent, []).append(pos)
    for rate, group in by_rate.items():
        net = sum((p.gesamtpreis_netto for p in group), Decimal("0"))
        vat = net * rate / Decimal("100")
        tax = etree.SubElement(settle, _q("ram", "ApplicableTradeTax"))
        etree.SubElement(tax, _q("ram", "CalculatedAmount")).text = _money(vat)
        etree.SubElement(tax, _q("ram", "TypeCode")).text = "VAT"
        etree.SubElement(tax, _q("ram", "BasisAmount")).text = _money(net)
        etree.SubElement(tax, _q("ram", "CategoryCode")).text = "S"
        etree.SubElement(tax, _q("ram", "RateApplicablePercent")).text = _decimal_str(rate)

    if invoice.faelligkeitsdatum is not None:
        terms = etree.SubElement(settle, _q("ram", "SpecifiedTradePaymentTerms"))
        due = etree.SubElement(terms, _q("ram", "DueDateDateTime"))
        _date_string(due, invoice.faelligkeitsdatum.strftime("%Y%m%d"))

    summation = etree.SubElement(
        settle, _q("ram", "SpecifiedTradeSettlementHeaderMonetarySummation")
    )
    line_total = sum((p.gesamtpreis_netto for p in invoice.positionen), Decimal("0"))
    etree.SubElement(summation, _q("ram", "LineTotalAmount")).text = _money(line_total)
    etree.SubElement(summation, _q("ram", "TaxBasisTotalAmount")).text = _money(invoice.summe_netto)
    tax_total = etree.SubElement(summation, _q("ram", "TaxTotalAmount"))
    tax_total.set("currencyID", invoice.waehrung)
    tax_total.text = _money(invoice.summe_ust)
    etree.SubElement(summation, _q("ram", "GrandTotalAmount")).text = _money(invoice.summe_brutto)
    etree.SubElement(summation, _q("ram", "DuePayableAmount")).text = _money(invoice.summe_brutto)

    return etree.tostring(
        rsm,
        xml_declaration=True,
        encoding="UTF-8",
        pretty_print=True,
    )


# ─── XML helpers ───────────────────────────────────────────────────────────────


def _q(prefix: str, local: str) -> str:
    return f"{{{NSMAP[prefix]}}}{local}"


def _date_string(parent: etree._Element, yyyymmdd: str) -> None:
    el = etree.SubElement(parent, _q("udt", "DateTimeString"))
    el.set("format", "102")
    el.text = yyyymmdd


def _money(value: Decimal) -> str:
    return f"{value.quantize(Decimal('0.01'))}"


def _decimal_str(value: Decimal) -> str:
    return format(value.normalize(), "f")


__all__ = [
    "ZUGFeRDGenerationError",
    "build_cii_xml",
    "generate_zugferd_from_pdf",
]
