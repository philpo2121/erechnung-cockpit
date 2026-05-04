"""Unit + integration tests for xml_extractor."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from src.xml_extractor import (
    ExtractionError,
    extract_xrechnung,
    extract_zugferd,
)

# ─── Real KoSIT test-suite samples (UBL + CII pairs) ───────────────────────────

# 01.01a is a Zeitschrift-Abo: 2 lines, 7% VAT, totals 314.86 / 22.04 / 336.90.
# 01.02a and 01.03a are other business cases — assert structural correctness only.
EXPECTED_01_01A = {
    "rechnungsnummer": "123456XX",
    "rechnungsdatum": date(2016, 4, 4),
    "summe_netto": Decimal("314.86"),
    "summe_ust": Decimal("22.04"),
    "summe_brutto": Decimal("336.9"),
    "iban": "DE75512108001245126199",
    "ust_id_lieferant": "DE123456789",
    "n_positionen": 2,
}


def _bc_path(name: str, test_data_dir: Path) -> Path:
    return (
        test_data_dir
        / "xrechnung-testsuite"
        / "src"
        / "test"
        / "business-cases"
        / "standard"
        / name
    )


@pytest.fixture
def have_testsuite(test_data_dir: Path) -> bool:
    return _bc_path("01.01a-INVOICE_ubl.xml", test_data_dir).exists()


class TestUBLExtraction:
    def test_01_01a_ubl_field_values(self, test_data_dir: Path, have_testsuite: bool) -> None:
        if not have_testsuite:
            pytest.skip("KoSIT testsuite missing")
        invoice = extract_xrechnung(_bc_path("01.01a-INVOICE_ubl.xml", test_data_dir))
        e = EXPECTED_01_01A
        assert invoice.rechnungsnummer == e["rechnungsnummer"]
        assert invoice.rechnungsdatum == e["rechnungsdatum"]
        assert invoice.summe_netto == e["summe_netto"]
        assert invoice.summe_ust == e["summe_ust"]
        assert invoice.summe_brutto == e["summe_brutto"]
        assert invoice.lieferant.iban == e["iban"]
        assert invoice.lieferant.ust_id == e["ust_id_lieferant"]
        assert len(invoice.positionen) == e["n_positionen"]
        assert invoice.extraction_method == "xml_ubl"
        assert invoice.extraction_confidence == 1.0

    @pytest.mark.parametrize("name", ["01.02a-INVOICE_ubl.xml", "01.03a-INVOICE_ubl.xml"])
    def test_other_ubl_samples_parse(
        self, name: str, test_data_dir: Path, have_testsuite: bool
    ) -> None:
        if not have_testsuite:
            pytest.skip("KoSIT testsuite missing")
        invoice = extract_xrechnung(_bc_path(name, test_data_dir))
        assert invoice.rechnungsnummer
        assert invoice.summe_brutto > 0
        assert len(invoice.positionen) > 0


class TestCIIExtraction:
    def test_01_01a_cii_field_values(self, test_data_dir: Path, have_testsuite: bool) -> None:
        if not have_testsuite:
            pytest.skip("KoSIT testsuite missing")
        invoice = extract_xrechnung(_bc_path("01.01a-INVOICE_uncefact.xml", test_data_dir))
        e = EXPECTED_01_01A
        assert invoice.rechnungsnummer == e["rechnungsnummer"]
        assert invoice.rechnungsdatum == e["rechnungsdatum"]
        assert invoice.summe_netto == e["summe_netto"]
        assert invoice.summe_ust == e["summe_ust"]
        assert invoice.summe_brutto == e["summe_brutto"]
        assert invoice.lieferant.ust_id == e["ust_id_lieferant"]
        assert len(invoice.positionen) == e["n_positionen"]
        assert invoice.extraction_method == "xml_cii"

    @pytest.mark.parametrize(
        "name",
        ["01.02a-INVOICE_uncefact.xml", "01.03a-INVOICE_uncefact.xml"],
    )
    def test_other_cii_samples_parse(
        self, name: str, test_data_dir: Path, have_testsuite: bool
    ) -> None:
        if not have_testsuite:
            pytest.skip("KoSIT testsuite missing")
        invoice = extract_xrechnung(_bc_path(name, test_data_dir))
        assert invoice.rechnungsnummer
        assert invoice.summe_brutto > 0


class TestZUGFeRDExtraction:
    def test_zugferd_sample_if_available(self, sample_files: dict[str, Path]) -> None:
        path = sample_files["zugferd_sample"]
        if not path.exists():
            pytest.skip(f"No ZUGFeRD sample PDF at {path}")
        invoice = extract_zugferd(path)
        assert invoice.rechnungsnummer
        assert invoice.extraction_method in {"xml_ubl", "xml_cii"}


class TestExtractionErrors:
    def test_missing_file_raises(self, tmp_path: Path) -> None:
        with pytest.raises(ExtractionError):
            extract_xrechnung(tmp_path / "nope.xml")

    def test_missing_bt1_raises(self, tmp_path: Path) -> None:
        # Drop the cbc:ID element from a UBL skeleton.
        xml = (
            b'<?xml version="1.0" encoding="UTF-8"?>\n'
            b'<Invoice xmlns="urn:oasis:names:specification:ubl:schema:xsd:Invoice-2"\n'
            b' xmlns:cbc="urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2">\n'
            b"  <cbc:IssueDate>2024-01-01</cbc:IssueDate>\n"
            b"</Invoice>\n"
        )
        p = tmp_path / "no-bt1.xml"
        p.write_bytes(xml)
        with pytest.raises(ExtractionError, match="BT-1"):
            extract_xrechnung(p)

    def test_unsupported_namespace_raises(self, unknown_xml: Path) -> None:
        with pytest.raises(ExtractionError, match="namespace"):
            extract_xrechnung(unknown_xml)

    def test_corrupt_xml_raises(self, corrupt_xml: Path) -> None:
        with pytest.raises(ExtractionError, match="parse"):
            extract_xrechnung(corrupt_xml)
