"""Pydantic data models for invoice detection, extraction, and validation."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, Field

# ─── Format detection ──────────────────────────────────────────────────────────


class InvoiceFormat(StrEnum):
    """Supported invoice file format classifications."""

    XRECHNUNG_XML = "xrechnung_xml"
    ZUGFERD_PDF = "zugferd_pdf"
    PDF_ONLY = "pdf_only"
    IMAGE = "image"
    UNKNOWN = "unknown"


class DetectionDetails(BaseModel):
    """Auxiliary diagnostic info gathered during format detection."""

    mime_type: str
    file_size_bytes: int
    xml_namespace: str | None = None
    has_embedded_xml: bool = False
    embedded_xml_filename: str | None = None
    pdf_page_count: int | None = None
    error: str | None = None


class DetectionResult(BaseModel):
    """Result of format detection for a single file."""

    file_path: str
    format: InvoiceFormat
    confidence: float = Field(ge=0.0, le=1.0)
    details: DetectionDetails


# ─── Invoice content ───────────────────────────────────────────────────────────


class Adresse(BaseModel):
    """Postal address (used by both supplier and customer)."""

    name: str
    strasse: str | None = None
    plz: str | None = None
    ort: str | None = None
    land_iso: str | None = None


class Lieferant(BaseModel):
    """Invoice supplier (AccountingSupplierParty / SellerTradeParty)."""

    adresse: Adresse
    ust_id: str | None = None
    steuer_nr: str | None = None
    iban: str | None = None
    bic: str | None = None


class Empfaenger(BaseModel):
    """Invoice customer (AccountingCustomerParty / BuyerTradeParty)."""

    adresse: Adresse
    ust_id: str | None = None


class Position(BaseModel):
    """A single invoice line (BG-25)."""

    pos_nummer: int
    beschreibung: str
    menge: Decimal
    einheit: str | None = None
    einzelpreis_netto: Decimal
    gesamtpreis_netto: Decimal
    ust_satz_prozent: Decimal


ExtractionMethod = Literal["xml_ubl", "xml_cii", "vision", "manual"]


class InvoiceData(BaseModel):
    """Canonical invoice payload extracted from any supported source."""

    rechnungsnummer: str
    rechnungsdatum: date
    liefer_oder_leistungsdatum: date | None = None
    faelligkeitsdatum: date | None = None
    waehrung: str = "EUR"
    lieferant: Lieferant
    empfaenger: Empfaenger
    positionen: list[Position]
    summe_netto: Decimal
    summe_ust: Decimal
    summe_brutto: Decimal
    zahlungsbedingungen: str | None = None
    extraction_method: ExtractionMethod
    extraction_confidence: float = Field(ge=0.0, le=1.0, default=1.0)
    raw_source_path: str | None = None


# ─── Validation / plausibility ─────────────────────────────────────────────────


class ValidationSeverity(StrEnum):
    """Severity classification of a validation finding."""

    ERROR = "error"
    WARNING = "warning"
    INFO = "info"


class ValidationIssue(BaseModel):
    """A single finding from XSD/Schematron/plausibility checks."""

    severity: ValidationSeverity
    code: str | None = None
    message: str
    location: str | None = None


class ValidationResult(BaseModel):
    """Outcome of running an XML payload through the KoSIT validator."""

    is_valid: bool
    schema_valid: bool
    business_valid: bool
    issues: list[ValidationIssue]
    validator_version: str | None = None
    duration_ms: int


class PlausibilityResult(BaseModel):
    """Outcome of business-logic plausibility checks on InvoiceData."""

    is_plausible: bool
    issues: list[ValidationIssue]
