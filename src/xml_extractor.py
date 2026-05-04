"""Extract canonical invoice data from XRechnung XML and ZUGFeRD PDF.

Maps EN 16931 BT/BG codes to :class:`~src.models.InvoiceData`.
Handles both UBL (``urn:oasis:names:specification:ubl:schema:xsd:Invoice-2``)
and UN/CEFACT CII (``urn:un:unece:uncefact:data:standard:CrossIndustryInvoice:100``).
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Final

import structlog
from lxml import etree
from pypdf import PdfReader

from src.models import (
    Adresse,
    Empfaenger,
    InvoiceData,
    Lieferant,
    Position,
)

logger = structlog.get_logger(__name__)


UBL_NS: Final[str] = "urn:oasis:names:specification:ubl:schema:xsd:Invoice-2"
CII_NS: Final[str] = "urn:un:unece:uncefact:data:standard:CrossIndustryInvoice:100"

UBL_NSMAP: Final[dict[str, str]] = {
    "ubl": UBL_NS,
    "cac": "urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2",
    "cbc": "urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2",
}

CII_NSMAP: Final[dict[str, str]] = {
    "rsm": CII_NS,
    "ram": "urn:un:unece:uncefact:data:standard:ReusableAggregateBusinessInformationEntity:100",
    "udt": "urn:un:unece:uncefact:data:standard:UnqualifiedDataType:100",
}

ZUGFERD_ATTACHMENT_NAMES: Final[frozenset[str]] = frozenset(
    {"factur-x.xml", "zugferd-invoice.xml", "xrechnung.xml"}
)


class ExtractionError(Exception):
    """Raised when a required field is missing or unreadable."""


# ─── Public API ────────────────────────────────────────────────────────────────


def extract_xrechnung(xml_path: Path) -> InvoiceData:
    """Parse an XRechnung XML file into :class:`InvoiceData`.

    Args:
        xml_path: Path to a UBL or CII XRechnung XML file.

    Returns:
        Canonical invoice payload.

    Raises:
        ExtractionError: If the file is unreadable or required BT-fields are missing.
    """
    if not xml_path.exists():
        raise ExtractionError(f"File not found: {xml_path}")
    xml_bytes = xml_path.read_bytes()
    return _extract_from_xml_bytes(xml_bytes, xml_path)


def extract_zugferd(pdf_path: Path) -> InvoiceData:
    """Extract embedded XRechnung XML from a ZUGFeRD/Factur-X PDF.

    Args:
        pdf_path: Path to a PDF file containing an embedded XRechnung XML.

    Returns:
        Canonical invoice payload (extraction_method reflects the embedded
        XML's actual format — UBL or CII).

    Raises:
        ExtractionError: If no embedded invoice XML is found, or the embedded
            XML is unreadable.
    """
    if not pdf_path.exists():
        raise ExtractionError(f"File not found: {pdf_path}")

    with pdf_path.open("rb") as fh:
        reader = PdfReader(fh)
        try:
            attachments = dict(reader.attachments)
        except Exception as exc:
            raise ExtractionError(f"Cannot read PDF attachments: {exc}") from exc

        embedded_name: str | None = None
        for name in attachments:
            if name.lower() in ZUGFERD_ATTACHMENT_NAMES:
                embedded_name = name
                break

        if embedded_name is None:
            raise ExtractionError(
                f"No ZUGFeRD/Factur-X XML attachment found in {pdf_path.name} "
                f"(saw: {sorted(attachments)})"
            )

        attachment_data = attachments[embedded_name]
        xml_bytes = attachment_data[0] if isinstance(attachment_data, list) else attachment_data
        if not isinstance(xml_bytes, bytes):
            raise ExtractionError(f"Embedded XML attachment {embedded_name!r} is not raw bytes")

        # Log extra attachments so we don't silently drop second invoices.
        extras = [n for n in attachments if n != embedded_name]
        if extras:
            logger.info("zugferd_extra_attachments", file=str(pdf_path), extras=extras)

        return _extract_from_xml_bytes(xml_bytes, pdf_path)


def _extract_from_xml_bytes(xml_bytes: bytes, source_path: Path) -> InvoiceData:
    """Parse XML bytes and dispatch to the correct mapper based on namespace.

    Args:
        xml_bytes: Raw XML payload.
        source_path: Original file (used as ``raw_source_path`` on the result).

    Returns:
        Canonical invoice payload.

    Raises:
        ExtractionError: On unsupported namespace or parse failure.
    """
    try:
        root = etree.fromstring(xml_bytes)
    except etree.XMLSyntaxError as exc:
        raise ExtractionError(f"XML parse error: {exc}") from exc

    ns = etree.QName(root.tag).namespace
    if ns == UBL_NS:
        invoice = _map_ubl(root)
        invoice.extraction_method = "xml_ubl"
    elif ns == CII_NS:
        invoice = _map_cii(root)
        invoice.extraction_method = "xml_cii"
    else:
        raise ExtractionError(f"Unsupported XML root namespace: {ns!r}")

    invoice.raw_source_path = str(source_path)
    return invoice


# ─── UBL mapping ───────────────────────────────────────────────────────────────


def _map_ubl(root: etree._Element) -> InvoiceData:
    """Map a UBL ``<Invoice>`` element to :class:`InvoiceData`."""
    nsmap = UBL_NSMAP

    rechnungsnummer = _xpath_text(root, "cbc:ID", nsmap, required="BT-1 (cbc:ID)")
    rechnungsdatum = _parse_iso_date(
        _xpath_text(root, "cbc:IssueDate", nsmap, required="BT-2 (cbc:IssueDate)")
    )
    faelligkeitsdatum = _xpath_optional_date(root, "cbc:DueDate", nsmap)
    liefer_datum = _xpath_optional_date(root, "cac:Delivery/cbc:ActualDeliveryDate", nsmap)
    waehrung = _xpath_text(root, "cbc:DocumentCurrencyCode", nsmap, default="EUR") or "EUR"

    # Supplier
    supplier_party = _xpath_first(root, "cac:AccountingSupplierParty/cac:Party", nsmap)
    if supplier_party is None:
        raise ExtractionError("Missing AccountingSupplierParty/Party (BT-27 area)")
    lieferant = Lieferant(
        adresse=_ubl_party_address(supplier_party, "BT-27"),
        ust_id=_ubl_party_tax_company_id(supplier_party),
        steuer_nr=None,
        iban=_xpath_optional(
            root,
            "cac:PaymentMeans/cac:PayeeFinancialAccount/cbc:ID",
            nsmap,
        ),
        bic=_xpath_optional(
            root,
            "cac:PaymentMeans/cac:PayeeFinancialAccount/cac:FinancialInstitutionBranch/cbc:ID",
            nsmap,
        ),
    )

    # Customer
    customer_party = _xpath_first(root, "cac:AccountingCustomerParty/cac:Party", nsmap)
    if customer_party is None:
        raise ExtractionError("Missing AccountingCustomerParty/Party (BT-44 area)")
    empfaenger = Empfaenger(
        adresse=_ubl_party_address(customer_party, "BT-44"),
        ust_id=_ubl_party_tax_company_id(customer_party),
    )

    # Lines (BG-25)
    positionen: list[Position] = []
    for idx, line in enumerate(root.findall("cac:InvoiceLine", nsmap), start=1):
        pos_id_text = _xpath_optional(line, "cbc:ID", nsmap)
        try:
            pos_nummer = int(pos_id_text) if pos_id_text and pos_id_text.isdigit() else idx
        except ValueError:
            pos_nummer = idx

        beschreibung = (
            _xpath_optional(line, "cac:Item/cbc:Name", nsmap)
            or _xpath_optional(line, "cbc:Note", nsmap)
            or pos_id_text
            or f"Line {idx}"
        )
        menge = _to_decimal(_xpath_text(line, "cbc:InvoicedQuantity", nsmap, default="0") or "0")
        einheit = _xpath_attr(line, "cbc:InvoicedQuantity", "unitCode", nsmap)
        einzelpreis = _to_decimal(
            _xpath_text(line, "cac:Price/cbc:PriceAmount", nsmap, default="0") or "0"
        )
        gesamtpreis = _to_decimal(
            _xpath_text(line, "cbc:LineExtensionAmount", nsmap, default="0") or "0"
        )
        ust_satz = _to_decimal(
            _xpath_text(
                line,
                "cac:Item/cac:ClassifiedTaxCategory/cbc:Percent",
                nsmap,
                default="0",
            )
            or "0"
        )
        positionen.append(
            Position(
                pos_nummer=pos_nummer,
                beschreibung=beschreibung,
                menge=menge,
                einheit=einheit,
                einzelpreis_netto=einzelpreis,
                gesamtpreis_netto=gesamtpreis,
                ust_satz_prozent=ust_satz,
            )
        )

    monetary = "cac:LegalMonetaryTotal"
    summe_netto = _to_decimal(
        _xpath_text(root, f"{monetary}/cbc:TaxExclusiveAmount", nsmap, required="BT-109")
    )
    summe_ust = _to_decimal(
        _xpath_text(root, "cac:TaxTotal/cbc:TaxAmount", nsmap, required="BT-110")
    )
    summe_brutto = _to_decimal(
        _xpath_text(root, f"{monetary}/cbc:TaxInclusiveAmount", nsmap, required="BT-112")
    )

    return InvoiceData(
        rechnungsnummer=rechnungsnummer,
        rechnungsdatum=rechnungsdatum,
        liefer_oder_leistungsdatum=liefer_datum,
        faelligkeitsdatum=faelligkeitsdatum,
        waehrung=waehrung,
        lieferant=lieferant,
        empfaenger=empfaenger,
        positionen=positionen,
        summe_netto=summe_netto,
        summe_ust=summe_ust,
        summe_brutto=summe_brutto,
        zahlungsbedingungen=_xpath_optional(root, "cac:PaymentTerms/cbc:Note", nsmap),
        extraction_method="xml_ubl",
        extraction_confidence=1.0,
    )


def _ubl_party_address(party: etree._Element, bt_label: str) -> Adresse:
    nsmap = UBL_NSMAP
    name = (
        _xpath_optional(party, "cac:PartyName/cbc:Name", nsmap)
        or _xpath_optional(party, "cac:PartyLegalEntity/cbc:RegistrationName", nsmap)
        or ""
    )
    if not name:
        raise ExtractionError(f"Missing party name ({bt_label})")
    addr = _xpath_first(party, "cac:PostalAddress", nsmap)
    if addr is None:
        return Adresse(name=name)
    return Adresse(
        name=name,
        strasse=_xpath_optional(addr, "cbc:StreetName", nsmap),
        plz=_xpath_optional(addr, "cbc:PostalZone", nsmap),
        ort=_xpath_optional(addr, "cbc:CityName", nsmap),
        land_iso=_xpath_optional(addr, "cac:Country/cbc:IdentificationCode", nsmap),
    )


def _ubl_party_tax_company_id(party: etree._Element) -> str | None:
    nsmap = UBL_NSMAP
    for tax_scheme in party.findall("cac:PartyTaxScheme", nsmap):
        scheme_id = _xpath_optional(tax_scheme, "cac:TaxScheme/cbc:ID", nsmap)
        company_id = _xpath_optional(tax_scheme, "cbc:CompanyID", nsmap)
        if scheme_id and scheme_id.upper() == "VAT" and company_id:
            return company_id.replace(" ", "")
    return None


# ─── CII mapping ───────────────────────────────────────────────────────────────


def _map_cii(root: etree._Element) -> InvoiceData:
    """Map a CII ``<CrossIndustryInvoice>`` element to :class:`InvoiceData`."""
    nsmap = CII_NSMAP

    doc = _xpath_first(root, "rsm:ExchangedDocument", nsmap)
    if doc is None:
        raise ExtractionError("Missing rsm:ExchangedDocument")
    rechnungsnummer = _xpath_text(doc, "ram:ID", nsmap, required="BT-1 (ram:ID)")
    rechnungsdatum = _parse_cii_date(
        _xpath_text(
            doc,
            "ram:IssueDateTime/udt:DateTimeString",
            nsmap,
            required="BT-2 (IssueDateTime)",
        )
    )

    transaction = _xpath_first(root, "rsm:SupplyChainTradeTransaction", nsmap)
    if transaction is None:
        raise ExtractionError("Missing rsm:SupplyChainTradeTransaction")

    agreement = _xpath_first(transaction, "ram:ApplicableHeaderTradeAgreement", nsmap)
    delivery = _xpath_first(transaction, "ram:ApplicableHeaderTradeDelivery", nsmap)
    settlement = _xpath_first(transaction, "ram:ApplicableHeaderTradeSettlement", nsmap)
    if agreement is None or settlement is None:
        raise ExtractionError("Missing trade agreement or settlement")

    # Supplier
    supplier = _xpath_first(agreement, "ram:SellerTradeParty", nsmap)
    if supplier is None:
        raise ExtractionError("Missing SellerTradeParty (BT-27 area)")
    customer = _xpath_first(agreement, "ram:BuyerTradeParty", nsmap)
    if customer is None:
        raise ExtractionError("Missing BuyerTradeParty (BT-44 area)")

    iban = _xpath_optional(
        settlement,
        "ram:SpecifiedTradeSettlementPaymentMeans/ram:PayeePartyCreditorFinancialAccount/ram:IBANID",
        nsmap,
    )
    bic = _xpath_optional(
        settlement,
        "ram:SpecifiedTradeSettlementPaymentMeans/ram:PayeeSpecifiedCreditorFinancialInstitution/ram:BICID",
        nsmap,
    )

    lieferant = Lieferant(
        adresse=_cii_party_address(supplier, "BT-27"),
        ust_id=_cii_party_vat_id(supplier),
        iban=iban,
        bic=bic,
    )
    empfaenger = Empfaenger(
        adresse=_cii_party_address(customer, "BT-44"),
        ust_id=_cii_party_vat_id(customer),
    )

    waehrung = _xpath_optional(settlement, "ram:InvoiceCurrencyCode", nsmap) or "EUR"

    liefer_datum = None
    if delivery is not None:
        liefer_datum_text = _xpath_optional(
            delivery,
            "ram:ActualDeliverySupplyChainEvent/ram:OccurrenceDateTime/udt:DateTimeString",
            nsmap,
        )
        if liefer_datum_text:
            liefer_datum = _parse_cii_date(liefer_datum_text)

    faelligkeitsdatum = None
    payment_terms_node = _xpath_first(settlement, "ram:SpecifiedTradePaymentTerms", nsmap)
    if payment_terms_node is not None:
        due_text = _xpath_optional(
            payment_terms_node, "ram:DueDateDateTime/udt:DateTimeString", nsmap
        )
        if due_text:
            faelligkeitsdatum = _parse_cii_date(due_text)

    # Lines
    positionen: list[Position] = []
    for idx, line in enumerate(
        transaction.findall("ram:IncludedSupplyChainTradeLineItem", nsmap), start=1
    ):
        line_doc = _xpath_first(line, "ram:AssociatedDocumentLineDocument", nsmap)
        line_id = _xpath_optional(line_doc, "ram:LineID", nsmap) if line_doc is not None else None
        try:
            pos_nummer = int(line_id) if line_id and line_id.isdigit() else idx
        except ValueError:
            pos_nummer = idx

        beschreibung = (
            _xpath_optional(line, "ram:SpecifiedTradeProduct/ram:Name", nsmap)
            or _xpath_optional(line, "ram:SpecifiedTradeProduct/ram:Description", nsmap)
            or line_id
            or f"Line {idx}"
        )
        line_delivery = _xpath_first(line, "ram:SpecifiedLineTradeDelivery", nsmap)
        menge_text = (
            _xpath_optional(line_delivery, "ram:BilledQuantity", nsmap)
            if line_delivery is not None
            else "0"
        )
        einheit = (
            _xpath_attr(line_delivery, "ram:BilledQuantity", "unitCode", nsmap)
            if line_delivery is not None
            else None
        )
        line_agreement = _xpath_first(line, "ram:SpecifiedLineTradeAgreement", nsmap)
        einzelpreis_text = (
            _xpath_optional(
                line_agreement,
                "ram:NetPriceProductTradePrice/ram:ChargeAmount",
                nsmap,
            )
            if line_agreement is not None
            else "0"
        )
        line_settle = _xpath_first(line, "ram:SpecifiedLineTradeSettlement", nsmap)
        gesamtpreis_text = (
            _xpath_optional(
                line_settle,
                "ram:SpecifiedTradeSettlementLineMonetarySummation/ram:LineTotalAmount",
                nsmap,
            )
            if line_settle is not None
            else "0"
        )
        ust_satz_text = (
            _xpath_optional(line_settle, "ram:ApplicableTradeTax/ram:RateApplicablePercent", nsmap)
            if line_settle is not None
            else "0"
        )

        positionen.append(
            Position(
                pos_nummer=pos_nummer,
                beschreibung=beschreibung,
                menge=_to_decimal(menge_text or "0"),
                einheit=einheit,
                einzelpreis_netto=_to_decimal(einzelpreis_text or "0"),
                gesamtpreis_netto=_to_decimal(gesamtpreis_text or "0"),
                ust_satz_prozent=_to_decimal(ust_satz_text or "0"),
            )
        )

    monetary = _xpath_first(
        settlement, "ram:SpecifiedTradeSettlementHeaderMonetarySummation", nsmap
    )
    if monetary is None:
        raise ExtractionError(
            "Missing SpecifiedTradeSettlementHeaderMonetarySummation (BT-106 area)"
        )
    summe_netto = _to_decimal(
        _xpath_text(monetary, "ram:TaxBasisTotalAmount", nsmap, required="BT-109")
    )
    summe_ust = _to_decimal(_xpath_text(monetary, "ram:TaxTotalAmount", nsmap, required="BT-110"))
    summe_brutto = _to_decimal(
        _xpath_text(monetary, "ram:GrandTotalAmount", nsmap, required="BT-112")
    )

    zahlungsbedingungen = (
        _xpath_optional(payment_terms_node, "ram:Description", nsmap)
        if payment_terms_node is not None
        else None
    )

    return InvoiceData(
        rechnungsnummer=rechnungsnummer,
        rechnungsdatum=rechnungsdatum,
        liefer_oder_leistungsdatum=liefer_datum,
        faelligkeitsdatum=faelligkeitsdatum,
        waehrung=waehrung,
        lieferant=lieferant,
        empfaenger=empfaenger,
        positionen=positionen,
        summe_netto=summe_netto,
        summe_ust=summe_ust,
        summe_brutto=summe_brutto,
        zahlungsbedingungen=zahlungsbedingungen,
        extraction_method="xml_cii",
        extraction_confidence=1.0,
    )


def _cii_party_address(party: etree._Element, bt_label: str) -> Adresse:
    nsmap = CII_NSMAP
    name = _xpath_optional(party, "ram:Name", nsmap)
    if not name:
        raise ExtractionError(f"Missing party name ({bt_label})")
    addr = _xpath_first(party, "ram:PostalTradeAddress", nsmap)
    if addr is None:
        return Adresse(name=name)
    return Adresse(
        name=name,
        strasse=_xpath_optional(addr, "ram:LineOne", nsmap),
        plz=_xpath_optional(addr, "ram:PostcodeCode", nsmap),
        ort=_xpath_optional(addr, "ram:CityName", nsmap),
        land_iso=_xpath_optional(addr, "ram:CountryID", nsmap),
    )


def _cii_party_vat_id(party: etree._Element) -> str | None:
    nsmap = CII_NSMAP
    for reg in party.findall("ram:SpecifiedTaxRegistration", nsmap):
        identifier = _xpath_first(reg, "ram:ID", nsmap)
        if identifier is None:
            continue
        scheme = identifier.get("schemeID", "")
        if scheme.upper() == "VA" and identifier.text:
            return identifier.text.replace(" ", "")
    return None


# ─── XPath helpers ─────────────────────────────────────────────────────────────


def _xpath_first(
    parent: etree._Element | None,
    xpath: str,
    nsmap: dict[str, str],
) -> etree._Element | None:
    if parent is None:
        return None
    return parent.find(xpath, nsmap)


def _xpath_text(
    parent: etree._Element,
    xpath: str,
    nsmap: dict[str, str],
    *,
    required: str | None = None,
    default: str | None = None,
) -> str:
    elem = parent.find(xpath, nsmap)
    if elem is None or elem.text is None or not elem.text.strip():
        if required:
            raise ExtractionError(f"Missing required field: {required} (xpath: {xpath})")
        return default or ""
    return elem.text.strip()


def _xpath_optional(
    parent: etree._Element | None,
    xpath: str,
    nsmap: dict[str, str],
) -> str | None:
    if parent is None:
        return None
    elem = parent.find(xpath, nsmap)
    if elem is None or elem.text is None or not elem.text.strip():
        return None
    return elem.text.strip()


def _xpath_optional_date(
    parent: etree._Element,
    xpath: str,
    nsmap: dict[str, str],
) -> date | None:
    text = _xpath_optional(parent, xpath, nsmap)
    if text is None:
        return None
    return _parse_iso_date(text)


def _xpath_attr(
    parent: etree._Element | None,
    xpath: str,
    attr: str,
    nsmap: dict[str, str],
) -> str | None:
    if parent is None:
        return None
    elem = parent.find(xpath, nsmap)
    if elem is None:
        return None
    return elem.get(attr)


def _to_decimal(text: str) -> Decimal:
    try:
        return Decimal(text.strip())
    except (InvalidOperation, AttributeError) as exc:
        raise ExtractionError(f"Cannot parse decimal {text!r}: {exc}") from exc


def _parse_iso_date(text: str) -> date:
    try:
        return date.fromisoformat(text.strip())
    except ValueError as exc:
        raise ExtractionError(f"Cannot parse ISO date {text!r}: {exc}") from exc


def _parse_cii_date(text: str) -> date:
    """Parse CII format-102 ``YYYYMMDD`` date strings."""
    text = text.strip()
    try:
        return datetime.strptime(text, "%Y%m%d").date()
    except ValueError:
        try:
            return date.fromisoformat(text)
        except ValueError as exc:
            raise ExtractionError(f"Cannot parse CII date {text!r}: {exc}") from exc


__all__ = [
    "ExtractionError",
    "extract_xrechnung",
    "extract_zugferd",
]
