"""Business-logic plausibility checks on canonical InvoiceData."""

from __future__ import annotations

import re
from datetime import date
from decimal import Decimal
from typing import Final

import structlog

from src.models import (
    InvoiceData,
    PlausibilityResult,
    Position,
    ValidationIssue,
    ValidationSeverity,
)

logger = structlog.get_logger(__name__)


SUM_TOLERANCE: Final[Decimal] = Decimal("0.01")
TAX_TOLERANCE: Final[Decimal] = Decimal("0.02")
HUNDRED: Final[Decimal] = Decimal("100")


# ─── EU IBAN length table (used for structural check) ──────────────────────────
IBAN_LENGTHS: Final[dict[str, int]] = {
    "AD": 24,
    "AE": 23,
    "AL": 28,
    "AT": 20,
    "AZ": 28,
    "BA": 20,
    "BE": 16,
    "BG": 22,
    "BH": 22,
    "BR": 29,
    "CH": 21,
    "CR": 22,
    "CY": 28,
    "CZ": 24,
    "DE": 22,
    "DK": 18,
    "DO": 28,
    "EE": 20,
    "EG": 29,
    "ES": 24,
    "FI": 18,
    "FO": 18,
    "FR": 27,
    "GB": 22,
    "GE": 22,
    "GI": 23,
    "GL": 18,
    "GR": 27,
    "GT": 28,
    "HR": 21,
    "HU": 28,
    "IE": 22,
    "IL": 23,
    "IS": 26,
    "IT": 27,
    "JO": 30,
    "KW": 30,
    "KZ": 20,
    "LB": 28,
    "LC": 32,
    "LI": 21,
    "LT": 20,
    "LU": 20,
    "LV": 21,
    "MC": 27,
    "MD": 24,
    "ME": 22,
    "MK": 19,
    "MR": 27,
    "MT": 31,
    "MU": 30,
    "NL": 18,
    "NO": 15,
    "PK": 24,
    "PL": 28,
    "PS": 29,
    "PT": 25,
    "QA": 29,
    "RO": 24,
    "RS": 22,
    "SA": 24,
    "SE": 24,
    "SI": 19,
    "SK": 24,
    "SM": 27,
    "TN": 24,
    "TR": 26,
    "UA": 29,
    "VG": 24,
    "XK": 20,
}


# ─── VAT-ID structural patterns (basic format check, no VIES call) ─────────────
VAT_ID_PATTERNS: Final[dict[str, re.Pattern[str]]] = {
    "DE": re.compile(r"^DE\d{9}$"),
    "AT": re.compile(r"^ATU\d{8}$"),
    "CH": re.compile(r"^CHE\d{9}(MWST|TVA|IVA)?$", re.IGNORECASE),
    "FR": re.compile(r"^FR[0-9A-HJ-NP-Z]{2}\d{9}$"),
    "IT": re.compile(r"^IT\d{11}$"),
    "ES": re.compile(r"^ES[0-9A-Z]\d{7}[0-9A-Z]$"),
    "NL": re.compile(r"^NL\d{9}B\d{2}$"),
    "PL": re.compile(r"^PL\d{10}$"),
    "BE": re.compile(r"^BE\d{10}$"),
    "DK": re.compile(r"^DK\d{8}$"),
    "FI": re.compile(r"^FI\d{8}$"),
    "SE": re.compile(r"^SE\d{12}$"),
    "GB": re.compile(r"^GB(\d{9}|\d{12})$"),
    "LU": re.compile(r"^LU\d{8}$"),
    "PT": re.compile(r"^PT\d{9}$"),
}


def check_plausibility(invoice: InvoiceData, *, today: date | None = None) -> PlausibilityResult:
    """Run all plausibility checks against an :class:`InvoiceData` instance.

    Args:
        invoice: Canonical invoice data.
        today: Override "today" — used for testing date checks deterministically.

    Returns:
        :class:`PlausibilityResult` aggregating per-check findings.
    """
    today = today or date.today()
    issues: list[ValidationIssue] = []

    issues.extend(_check_totals(invoice))
    issues.extend(_check_positions(invoice))
    issues.extend(_check_vat_consistency(invoice))
    issues.extend(_check_dates(invoice, today=today))
    issues.extend(_check_iban(invoice))
    issues.extend(_check_vat_ids(invoice))

    has_error = any(i.severity is ValidationSeverity.ERROR for i in issues)
    return PlausibilityResult(is_plausible=not has_error, issues=issues)


# ─── Individual checks ─────────────────────────────────────────────────────────


def _check_totals(invoice: InvoiceData) -> list[ValidationIssue]:
    issues: list[ValidationIssue] = []
    line_total = sum((p.gesamtpreis_netto for p in invoice.positionen), Decimal("0"))
    if (line_total - invoice.summe_netto).copy_abs() > SUM_TOLERANCE:
        issues.append(
            ValidationIssue(
                severity=ValidationSeverity.ERROR,
                code="totals.lines_vs_net",
                message=(
                    f"Σ Position-Netto ({line_total}) ≠ Rechnungssumme-Netto "
                    f"({invoice.summe_netto}); Differenz "
                    f"{(line_total - invoice.summe_netto).copy_abs()}"
                ),
            )
        )
    expected_brutto = invoice.summe_netto + invoice.summe_ust
    if (expected_brutto - invoice.summe_brutto).copy_abs() > SUM_TOLERANCE:
        issues.append(
            ValidationIssue(
                severity=ValidationSeverity.ERROR,
                code="totals.net_plus_vat",
                message=(f"Netto + USt ({expected_brutto}) ≠ Brutto ({invoice.summe_brutto})"),
            )
        )
    return issues


def _check_positions(invoice: InvoiceData) -> list[ValidationIssue]:
    issues: list[ValidationIssue] = []
    for pos in invoice.positionen:
        expected = pos.menge * pos.einzelpreis_netto
        if (expected - pos.gesamtpreis_netto).copy_abs() > SUM_TOLERANCE:
            issues.append(
                ValidationIssue(
                    severity=ValidationSeverity.ERROR,
                    code="position.qty_x_price",
                    message=(
                        f"Position {pos.pos_nummer}: menge*einzelpreis "
                        f"({expected}) ≠ gesamtpreis ({pos.gesamtpreis_netto})"
                    ),
                    location=f"position[{pos.pos_nummer}]",
                )
            )
    return issues


def _check_vat_consistency(invoice: InvoiceData) -> list[ValidationIssue]:
    issues: list[ValidationIssue] = []
    by_rate: dict[Decimal, list[Position]] = {}
    for pos in invoice.positionen:
        by_rate.setdefault(pos.ust_satz_prozent, []).append(pos)

    expected_total_vat = Decimal("0")
    for rate, positions in by_rate.items():
        net = sum((p.gesamtpreis_netto for p in positions), Decimal("0"))
        expected_total_vat += net * rate / HUNDRED

    if (expected_total_vat - invoice.summe_ust).copy_abs() > TAX_TOLERANCE:
        issues.append(
            ValidationIssue(
                severity=ValidationSeverity.ERROR,
                code="vat.rate_consistency",
                message=(
                    f"Erwartete USt aus Positions-Sätzen ({expected_total_vat}) "
                    f"≠ summe_ust ({invoice.summe_ust})"
                ),
            )
        )
    return issues


def _check_dates(invoice: InvoiceData, *, today: date) -> list[ValidationIssue]:
    issues: list[ValidationIssue] = []
    if invoice.rechnungsdatum > today:
        issues.append(
            ValidationIssue(
                severity=ValidationSeverity.WARNING,
                code="date.future_invoice",
                message=(
                    f"Rechnungsdatum {invoice.rechnungsdatum.isoformat()} liegt in der "
                    f"Zukunft (heute: {today.isoformat()})"
                ),
            )
        )
    if invoice.faelligkeitsdatum is not None and invoice.faelligkeitsdatum < invoice.rechnungsdatum:
        issues.append(
            ValidationIssue(
                severity=ValidationSeverity.ERROR,
                code="date.due_before_invoice",
                message=(
                    f"Fälligkeitsdatum {invoice.faelligkeitsdatum.isoformat()} liegt "
                    f"vor Rechnungsdatum {invoice.rechnungsdatum.isoformat()}"
                ),
            )
        )
    return issues


def _check_iban(invoice: InvoiceData) -> list[ValidationIssue]:
    iban = invoice.lieferant.iban
    if iban is None:
        return []
    if not is_valid_iban(iban):
        return [
            ValidationIssue(
                severity=ValidationSeverity.ERROR,
                code="iban.invalid",
                message=f"IBAN {iban!r} ist strukturell oder per Mod-97 ungültig",
                location="lieferant.iban",
            )
        ]
    return []


def _check_vat_ids(invoice: InvoiceData) -> list[ValidationIssue]:
    issues: list[ValidationIssue] = []
    for owner, vat_id in (
        ("lieferant", invoice.lieferant.ust_id),
        ("empfaenger", invoice.empfaenger.ust_id),
    ):
        if vat_id is None:
            continue
        if not is_valid_vat_id_format(vat_id):
            issues.append(
                ValidationIssue(
                    severity=ValidationSeverity.WARNING,
                    code="ust_id.format",
                    message=f"USt-ID {vat_id!r} hat ungültiges Format",
                    location=f"{owner}.ust_id",
                )
            )
    return issues


# ─── IBAN / USt-ID primitives ──────────────────────────────────────────────────


def is_valid_iban(iban: str) -> bool:
    """Return True if *iban* passes structural length + ISO-7064 mod-97 check.

    The check is a pure-Python implementation — no external service is called.
    """
    candidate = iban.replace(" ", "").upper()
    if len(candidate) < 4 or not candidate[:2].isalpha() or not candidate[2:4].isdigit():
        return False
    country = candidate[:2]
    expected_len = IBAN_LENGTHS.get(country)
    if expected_len is None or len(candidate) != expected_len:
        return False
    rearranged = candidate[4:] + candidate[:4]
    digits = []
    for ch in rearranged:
        if ch.isdigit():
            digits.append(ch)
        elif ch.isalpha():
            digits.append(str(ord(ch) - 55))
        else:
            return False
    return int("".join(digits)) % 97 == 1


def is_valid_vat_id_format(vat_id: str) -> bool:
    """Return True if *vat_id* matches the structural pattern for its country."""
    candidate = vat_id.replace(" ", "").upper()
    if len(candidate) < 3:
        return False
    country = candidate[:2]
    pattern = VAT_ID_PATTERNS.get(country)
    if pattern is None:
        return True  # unknown country → don't flag
    return pattern.match(candidate) is not None


__all__ = [
    "check_plausibility",
    "is_valid_iban",
    "is_valid_vat_id_format",
]
