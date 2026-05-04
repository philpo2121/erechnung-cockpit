"""Tests for src.review.requires_human_review."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from src.models import (
    Adresse,
    Empfaenger,
    InvoiceData,
    Lieferant,
)
from src.review import requires_human_review


def _make(method: str, confidence: float) -> InvoiceData:
    return InvoiceData(
        rechnungsnummer="X",
        rechnungsdatum=date(2024, 1, 1),
        waehrung="EUR",
        lieferant=Lieferant(adresse=Adresse(name="A")),
        empfaenger=Empfaenger(adresse=Adresse(name="B")),
        positionen=[],
        summe_netto=Decimal("0"),
        summe_ust=Decimal("0"),
        summe_brutto=Decimal("0"),
        extraction_method=method,  # type: ignore[arg-type]
        extraction_confidence=confidence,
    )


@pytest.mark.parametrize("method", ["xml_ubl", "xml_cii"])
def test_xml_never_flagged(method: str) -> None:
    inv = _make(method, 0.0)  # even 0.0 doesn't matter for XML
    assert requires_human_review(inv, threshold=0.7) is False


def test_vision_below_threshold_flagged() -> None:
    inv = _make("vision", 0.62)
    assert requires_human_review(inv, threshold=0.7) is True


def test_vision_above_threshold_clean() -> None:
    inv = _make("vision", 0.95)
    assert requires_human_review(inv, threshold=0.7) is False


def test_vision_at_threshold_clean() -> None:
    # Strict less-than: confidence == threshold passes.
    inv = _make("vision", 0.7)
    assert requires_human_review(inv, threshold=0.7) is False


def test_manual_below_threshold_flagged() -> None:
    inv = _make("manual", 0.3)
    assert requires_human_review(inv, threshold=0.7) is True
