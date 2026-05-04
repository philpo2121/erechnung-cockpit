"""Shared pytest fixtures."""

from __future__ import annotations

import struct
import zlib
from pathlib import Path

import pytest
from pypdf import PdfWriter

from src.config import get_settings


@pytest.fixture(scope="session")
def test_data_dir() -> Path:
    """Return the configured TEST_DATA_DIR path (may not exist on disk)."""
    return get_settings().test_data_dir


@pytest.fixture(scope="session")
def sample_files(test_data_dir: Path) -> dict[str, Path]:
    """Map known sample-file shortcuts to absolute paths.

    The mapping is computed lazily — individual tests should ``pytest.skip``
    if a specific file is missing on the developer's machine.
    """
    base = test_data_dir
    bc = base / "xrechnung-testsuite" / "src" / "test" / "business-cases" / "standard"
    return {
        "xrechnung_ubl": bc / "01.13a-INVOICE_ubl.xml",
        "xrechnung_cii": bc / "01.13a-INVOICE_uncefact.xml",
        "zugferd_sample": base / "zugferd" / "sample-zugferd.pdf",
        "pdf_only_sample": base / "pdf-only" / "sample.pdf",
        "image_sample": base / "images" / "sample.png",
    }


@pytest.fixture
def empty_file(tmp_path: Path) -> Path:
    """Return path to a 0-byte file."""
    p = tmp_path / "empty.bin"
    p.touch()
    return p


@pytest.fixture
def corrupt_pdf(tmp_path: Path) -> Path:
    """Return path to a file that pretends to be PDF but is malformed."""
    p = tmp_path / "corrupt.pdf"
    p.write_bytes(b"%PDF-1.4\n<garbage>not a real pdf</garbage>")
    return p


@pytest.fixture
def corrupt_xml(tmp_path: Path) -> Path:
    """Return path to malformed XML content."""
    p = tmp_path / "corrupt.xml"
    p.write_bytes(b"<root><unclosed></root>")
    return p


@pytest.fixture
def empty_xml(tmp_path: Path) -> Path:
    """Return path to an empty .xml file (zero bytes)."""
    p = tmp_path / "empty.xml"
    p.touch()
    return p


@pytest.fixture
def hello_pdf(tmp_path: Path) -> Path:
    """Return path to a minimal valid PDF (1 blank page) generated with pypdf."""
    p = tmp_path / "hello.pdf"
    writer = PdfWriter()
    writer.add_blank_page(width=595, height=842)
    with p.open("wb") as fh:
        writer.write(fh)
    return p


@pytest.fixture
def png_file(tmp_path: Path) -> Path:
    """Return path to a minimal valid 1x1 PNG."""
    p = tmp_path / "tiny.png"
    p.write_bytes(_minimal_png_bytes())
    return p


@pytest.fixture
def ubl_invoice_xml(tmp_path: Path) -> Path:
    """Return path to a minimal UBL Invoice XML (XRechnung-eligible namespace)."""
    p = tmp_path / "ubl.xml"
    p.write_bytes(
        b'<?xml version="1.0" encoding="UTF-8"?>\n'
        b'<Invoice xmlns="urn:oasis:names:specification:ubl:schema:xsd:Invoice-2"'
        b' xmlns:cbc="urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2">\n'
        b"  <cbc:ID>INV-001</cbc:ID>\n"
        b"</Invoice>\n"
    )
    return p


@pytest.fixture
def cii_invoice_xml(tmp_path: Path) -> Path:
    """Return path to a minimal CII Invoice XML."""
    p = tmp_path / "cii.xml"
    p.write_bytes(
        b'<?xml version="1.0" encoding="UTF-8"?>\n'
        b"<rsm:CrossIndustryInvoice"
        b' xmlns:rsm="urn:un:unece:uncefact:data:standard:CrossIndustryInvoice:100">\n'
        b"  <ID>CII-001</ID>\n"
        b"</rsm:CrossIndustryInvoice>\n"
    )
    return p


@pytest.fixture
def unknown_xml(tmp_path: Path) -> Path:
    """Return path to a syntactically-valid XML with an unrelated namespace."""
    p = tmp_path / "unknown.xml"
    p.write_bytes(
        b'<?xml version="1.0" encoding="UTF-8"?>\n'
        b'<root xmlns="urn:example:not-an-invoice"><x/></root>\n'
    )
    return p


def _minimal_png_bytes() -> bytes:
    """Build a minimal valid 1x1 grayscale PNG without external deps."""

    def chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    sig = b"\x89PNG\r\n\x1a\n"
    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 0, 0, 0, 0)
    raw = b"\x00\x00"
    idat = zlib.compress(raw, 9)
    return sig + chunk(b"IHDR", ihdr) + chunk(b"IDAT", idat) + chunk(b"IEND", b"")
