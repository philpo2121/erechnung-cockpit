"""Tests for src.plausibility."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

import pytest

from src.models import (
    Adresse,
    Empfaenger,
    InvoiceData,
    Lieferant,
    Position,
    ValidationSeverity,
)
from src.plausibility import (
    check_plausibility,
    is_valid_iban,
    is_valid_vat_id_format,
)


def _make_invoice(
    *,
    positionen: list[Position] | None = None,
    summe_netto: Decimal = Decimal("100.00"),
    summe_ust: Decimal = Decimal("19.00"),
    summe_brutto: Decimal = Decimal("119.00"),
    rechnungsdatum: date = date(2024, 1, 1),
    faelligkeitsdatum: date | None = None,
    iban: str | None = None,
    ust_id_lieferant: str | None = None,
    ust_id_empfaenger: str | None = None,
) -> InvoiceData:
    return InvoiceData(
        rechnungsnummer="INV-001",
        rechnungsdatum=rechnungsdatum,
        faelligkeitsdatum=faelligkeitsdatum,
        waehrung="EUR",
        lieferant=Lieferant(
            adresse=Adresse(name="Seller GmbH"),
            ust_id=ust_id_lieferant,
            iban=iban,
        ),
        empfaenger=Empfaenger(
            adresse=Adresse(name="Buyer GmbH"),
            ust_id=ust_id_empfaenger,
        ),
        positionen=positionen
        or [
            Position(
                pos_nummer=1,
                beschreibung="Item",
                menge=Decimal("10"),
                einzelpreis_netto=Decimal("10.00"),
                gesamtpreis_netto=Decimal("100.00"),
                ust_satz_prozent=Decimal("19"),
            )
        ],
        summe_netto=summe_netto,
        summe_ust=summe_ust,
        summe_brutto=summe_brutto,
        extraction_method="xml_ubl",
    )


class TestTotals:
    def test_clean_invoice_passes(self) -> None:
        result = check_plausibility(_make_invoice())
        assert result.is_plausible is True
        assert result.issues == []

    def test_line_total_mismatch_flagged(self) -> None:
        inv = _make_invoice(
            positionen=[
                Position(
                    pos_nummer=1,
                    beschreibung="X",
                    menge=Decimal("10"),
                    einzelpreis_netto=Decimal("9.00"),  # would yield 90
                    gesamtpreis_netto=Decimal("90.00"),
                    ust_satz_prozent=Decimal("19"),
                )
            ],
            summe_netto=Decimal("100.00"),  # claims 100, lines sum to 90
            summe_ust=Decimal("19.00"),
            summe_brutto=Decimal("119.00"),
        )
        result = check_plausibility(inv)
        codes = {i.code for i in result.issues}
        assert "totals.lines_vs_net" in codes

    def test_brutto_mismatch_flagged(self) -> None:
        inv = _make_invoice(summe_brutto=Decimal("999.00"))
        result = check_plausibility(inv)
        assert any(i.code == "totals.net_plus_vat" for i in result.issues)


class TestPositions:
    def test_qty_x_price_mismatch_flagged(self) -> None:
        inv = _make_invoice(
            positionen=[
                Position(
                    pos_nummer=1,
                    beschreibung="X",
                    menge=Decimal("3"),
                    einzelpreis_netto=Decimal("10.00"),
                    gesamtpreis_netto=Decimal("100.00"),  # should be 30
                    ust_satz_prozent=Decimal("19"),
                )
            ],
            summe_netto=Decimal("100.00"),
            summe_ust=Decimal("19.00"),
            summe_brutto=Decimal("119.00"),
        )
        result = check_plausibility(inv)
        assert any(i.code == "position.qty_x_price" for i in result.issues)


class TestVatConsistency:
    def test_mismatched_vat_total_flagged(self) -> None:
        inv = _make_invoice(summe_ust=Decimal("99.00"), summe_brutto=Decimal("199.00"))
        result = check_plausibility(inv)
        assert any(i.code == "vat.rate_consistency" for i in result.issues)


class TestDates:
    def test_future_invoice_warning(self) -> None:
        future = date(2030, 1, 1)
        inv = _make_invoice(rechnungsdatum=future)
        result = check_plausibility(inv, today=date(2024, 1, 1))
        assert any(
            i.code == "date.future_invoice" and i.severity is ValidationSeverity.WARNING
            for i in result.issues
        )

    def test_due_before_invoice_error(self) -> None:
        inv = _make_invoice(
            rechnungsdatum=date(2024, 1, 10),
            faelligkeitsdatum=date(2024, 1, 1),
        )
        result = check_plausibility(inv, today=date(2024, 1, 15))
        assert any(
            i.code == "date.due_before_invoice" and i.severity is ValidationSeverity.ERROR
            for i in result.issues
        )

    def test_due_after_invoice_ok(self) -> None:
        inv = _make_invoice(
            rechnungsdatum=date(2024, 1, 1),
            faelligkeitsdatum=date(2024, 1, 1) + timedelta(days=14),
        )
        result = check_plausibility(inv, today=date(2024, 1, 15))
        assert not any(i.code == "date.due_before_invoice" for i in result.issues)


class TestIban:
    @pytest.mark.parametrize(
        "iban",
        [
            "DE89370400440532013000",
            "DE75512108001245126199",
            "DE02120300000000202051",
            "DE02100500000054540402",
            "DE02300209000106531065",
        ],
    )
    def test_valid_german_ibans(self, iban: str) -> None:
        assert is_valid_iban(iban) is True

    @pytest.mark.parametrize(
        "iban",
        [
            "DE89370400440532013001",  # mod-97 break
            "DE0000000000000000",  # too short
            "DE00ABCDEFGHIJKLMNOPQRSTUVWXYZ",  # too long
            "XX89370400440532013000",  # unknown country
            "12345",  # nonsense
        ],
    )
    def test_invalid_ibans(self, iban: str) -> None:
        assert is_valid_iban(iban) is False

    def test_iban_check_in_invoice_pipeline(self) -> None:
        inv = _make_invoice(iban="DE89370400440532013001")
        result = check_plausibility(inv)
        assert any(i.code == "iban.invalid" for i in result.issues)


class TestVatIdFormat:
    @pytest.mark.parametrize(
        "vat_id,ok",
        [
            ("DE123456789", True),
            ("ATU12345678", True),
            ("DE12345", False),
            ("FOO123", True),  # unknown country → not flagged
        ],
    )
    def test_format_match(self, vat_id: str, ok: bool) -> None:
        assert is_valid_vat_id_format(vat_id) is ok

    def test_invalid_vat_id_warning_in_pipeline(self) -> None:
        inv = _make_invoice(ust_id_lieferant="DE12345")
        result = check_plausibility(inv)
        assert any(
            i.code == "ust_id.format" and i.severity is ValidationSeverity.WARNING
            for i in result.issues
        )
