"""Invoice file format detection.

Classifies an input file into one of :class:`~src.models.InvoiceFormat`
by combining MIME-type sniffing, XML namespace inspection and PDF
attachment scanning.
"""

from __future__ import annotations

from pathlib import Path
from typing import Final

import magic
import structlog
from lxml import etree
from pypdf import PdfReader
from pypdf.errors import PdfReadError

from src.models import DetectionDetails, DetectionResult, InvoiceFormat

logger = structlog.get_logger(__name__)


XRECHNUNG_NAMESPACES: Final[frozenset[str]] = frozenset(
    {
        "urn:oasis:names:specification:ubl:schema:xsd:Invoice-2",
        "urn:un:unece:uncefact:data:standard:CrossIndustryInvoice:100",
        "urn:cen.eu:en16931:2017",
    }
)

ZUGFERD_ATTACHMENT_NAMES: Final[frozenset[str]] = frozenset(
    {
        "factur-x.xml",
        "ZUGFeRD-invoice.xml",
        "zugferd-invoice.xml",
        "xrechnung.xml",
    }
)

XML_MIMES: Final[frozenset[str]] = frozenset({"application/xml", "text/xml"})

IMAGE_MIMES: Final[frozenset[str]] = frozenset({"image/jpeg", "image/png", "image/tiff"})


def _sniff_mime(file_path: Path) -> str:
    """Return MIME type of *file_path* using libmagic.

    Args:
        file_path: Path to inspect.

    Returns:
        MIME type string. Empty string if libmagic raises.
    """
    try:
        return magic.from_file(str(file_path), mime=True)
    except Exception as exc:
        logger.debug("mime_sniff_failed", file=str(file_path), error=str(exc))
        return ""


def _detect_xml(file_path: Path, details: DetectionDetails) -> DetectionResult:
    """Inspect an XML file and classify it.

    Args:
        file_path: XML file path.
        details: Pre-populated details object (size + mime).

    Returns:
        DetectionResult with format set to XRECHNUNG_XML or UNKNOWN.
    """
    try:
        tree = etree.parse(str(file_path))
        root = tree.getroot()
        ns = etree.QName(root.tag).namespace
        details.xml_namespace = ns

        customization_id = ""
        for elem in root.iter():
            if not isinstance(elem.tag, str):
                continue
            local = etree.QName(elem.tag).localname
            if local == "CustomizationID" and elem.text:
                customization_id = elem.text
                break

        is_xrechnung = ns in XRECHNUNG_NAMESPACES or any(
            known in customization_id for known in XRECHNUNG_NAMESPACES
        )

        if is_xrechnung:
            logger.debug(
                "xrechnung_xml_detected",
                file=str(file_path),
                namespace=ns,
                customization_id=customization_id,
            )
            return DetectionResult(
                file_path=str(file_path),
                format=InvoiceFormat.XRECHNUNG_XML,
                confidence=1.0,
                details=details,
            )

        logger.debug("xml_unknown_namespace", file=str(file_path), namespace=ns)
        return DetectionResult(
            file_path=str(file_path),
            format=InvoiceFormat.UNKNOWN,
            confidence=0.0,
            details=details,
        )
    except etree.XMLSyntaxError as exc:
        details.error = f"XML parse error: {exc}"
        logger.debug("xml_parse_failed", file=str(file_path), error=str(exc))
        return DetectionResult(
            file_path=str(file_path),
            format=InvoiceFormat.UNKNOWN,
            confidence=0.0,
            details=details,
        )


def _detect_pdf(file_path: Path, details: DetectionDetails) -> DetectionResult:
    """Inspect a PDF file and classify ZUGFeRD vs PDF-only.

    Args:
        file_path: PDF file path.
        details: Pre-populated details object.

    Returns:
        DetectionResult with format set to ZUGFERD_PDF or PDF_ONLY (or UNKNOWN
        on read error).
    """
    try:
        with file_path.open("rb") as fh:
            reader = PdfReader(fh)
            details.pdf_page_count = len(reader.pages)

            attachments: dict[str, bytes | list[bytes]] = {}
            try:
                attachments = dict(reader.attachments)
            except Exception as exc:
                logger.debug(
                    "pdf_attachments_unavailable",
                    file=str(file_path),
                    error=str(exc),
                )

            embedded_match: str | None = None
            for name in attachments:
                if name.lower() in {n.lower() for n in ZUGFERD_ATTACHMENT_NAMES}:
                    embedded_match = name
                    break

            if embedded_match is not None:
                details.has_embedded_xml = True
                details.embedded_xml_filename = embedded_match
                logger.debug(
                    "zugferd_pdf_detected",
                    file=str(file_path),
                    embedded=embedded_match,
                )
                return DetectionResult(
                    file_path=str(file_path),
                    format=InvoiceFormat.ZUGFERD_PDF,
                    confidence=0.95,
                    details=details,
                )

            logger.debug("pdf_only_detected", file=str(file_path))
            return DetectionResult(
                file_path=str(file_path),
                format=InvoiceFormat.PDF_ONLY,
                confidence=0.9,
                details=details,
            )
    except (PdfReadError, ValueError, OSError) as exc:
        details.error = f"PDF read error: {exc}"
        logger.debug("pdf_read_failed", file=str(file_path), error=str(exc))
        return DetectionResult(
            file_path=str(file_path),
            format=InvoiceFormat.UNKNOWN,
            confidence=0.0,
            details=details,
        )


def detect_format(file_path: Path) -> DetectionResult:
    """Detect the invoice format of a file.

    Decision order:
        1. XML (by MIME or ``.xml`` suffix) → XRechnung namespace check.
        2. PDF → scan attachments for ZUGFeRD/Factur-X XML.
        3. Image (JPEG/PNG/TIFF) → IMAGE.
        4. Otherwise → UNKNOWN.

    Args:
        file_path: Path to the file to classify.

    Returns:
        Detection result with format, confidence and diagnostic details.

    Raises:
        FileNotFoundError: If *file_path* does not exist (programmer error).
    """
    if not file_path.exists():
        raise FileNotFoundError(f"File not found: {file_path}")

    file_size = file_path.stat().st_size
    mime = _sniff_mime(file_path)
    details = DetectionDetails(mime_type=mime, file_size_bytes=file_size)

    logger.debug(
        "detect_start",
        file=str(file_path),
        mime=mime,
        size=file_size,
    )

    if not mime:
        details.error = "MIME type sniffing failed"
        return DetectionResult(
            file_path=str(file_path),
            format=InvoiceFormat.UNKNOWN,
            confidence=0.0,
            details=details,
        )

    is_xml = mime in XML_MIMES or file_path.suffix.lower() == ".xml"
    if is_xml:
        return _detect_xml(file_path, details)

    if mime == "application/pdf":
        return _detect_pdf(file_path, details)

    if mime in IMAGE_MIMES:
        logger.debug("image_detected", file=str(file_path), mime=mime)
        return DetectionResult(
            file_path=str(file_path),
            format=InvoiceFormat.IMAGE,
            confidence=1.0,
            details=details,
        )

    logger.debug("unknown_mime", file=str(file_path), mime=mime)
    return DetectionResult(
        file_path=str(file_path),
        format=InvoiceFormat.UNKNOWN,
        confidence=0.0,
        details=details,
    )


__all__ = ["detect_format"]
