"""Pydantic data models for invoice format detection."""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, Field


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
