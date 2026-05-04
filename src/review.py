"""Confidence-based review-flag helper for the extraction pipeline."""

from __future__ import annotations

from src.models import InvoiceData


def requires_human_review(invoice: InvoiceData, threshold: float) -> bool:
    """Return True when *invoice* should be flagged for manual review.

    XML-extracted invoices (UBL/CII) are always trusted at confidence 1.0,
    so they never trigger the flag. Vision-extracted invoices below
    ``threshold`` do.

    Args:
        invoice: Canonical invoice payload.
        threshold: Minimum confidence to skip review (e.g. 0.7).

    Returns:
        True if confidence < threshold (vision case), else False.
    """
    if invoice.extraction_method in {"xml_ubl", "xml_cii"}:
        return False
    return invoice.extraction_confidence < threshold


__all__ = ["requires_human_review"]
