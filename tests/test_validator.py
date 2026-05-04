"""KositValidator integration + error-path tests."""

from __future__ import annotations

import shutil
from pathlib import Path
from unittest.mock import patch

import pytest

from src.config import get_settings
from src.validator import (
    ConfigurationError,
    KositValidator,
)


@pytest.fixture(scope="module")
def kosit_available() -> bool:
    settings = get_settings()
    return (
        shutil.which("java") is not None
        and settings.kosit_validator_jar.exists()
        and settings.kosit_scenarios_xml.exists()
    )


@pytest.fixture(scope="module")
def validator(kosit_available: bool) -> KositValidator:
    if not kosit_available:
        pytest.skip("KoSIT setup unavailable (Java / JAR / scenarios.xml missing)")
    return KositValidator(get_settings())


class TestKositSetup:
    def test_init_succeeds(self, validator: KositValidator) -> None:
        # KositValidator JAR does not always respond to --version; the version is
        # reliably reported on each validate() call (parsed from the report).
        # Here we just confirm the constructor verified setup successfully.
        assert validator is not None

    def test_missing_java_raises(self, kosit_available: bool) -> None:
        if not kosit_available:
            pytest.skip("KoSIT setup unavailable")
        with (
            patch("src.validator.shutil.which", return_value=None),
            pytest.raises(ConfigurationError, match="java"),
        ):
            KositValidator(get_settings())

    def test_missing_jar_raises(self, tmp_path: Path) -> None:
        from src.config import Settings

        settings = get_settings()
        bad = settings.model_copy(update={"kosit_validator_jar": tmp_path / "nope.jar"})
        assert isinstance(bad, Settings)
        with pytest.raises(ConfigurationError, match="JAR"):
            KositValidator(bad)


class TestValidationGood:
    def test_valid_ubl_passes(self, validator: KositValidator, test_data_dir: Path) -> None:
        path = (
            test_data_dir
            / "xrechnung-testsuite/src/test/business-cases/standard/01.01a-INVOICE_ubl.xml"
        )
        if not path.exists():
            pytest.skip("KoSIT testsuite missing")
        result = validator.validate(path)
        assert result.is_valid is True
        assert result.schema_valid is True
        assert result.business_valid is True
        assert result.duration_ms > 0
        assert result.validator_version


class TestValidationBad:
    def test_corrupt_invoice_rejected(
        self, validator: KositValidator, tmp_path: Path, test_data_dir: Path
    ) -> None:
        src = (
            test_data_dir
            / "xrechnung-testsuite/src/test/business-cases/standard/01.01a-INVOICE_ubl.xml"
        )
        if not src.exists():
            pytest.skip("KoSIT testsuite missing")
        # Force a Schematron/business failure: zero out the GrandTotal.
        broken_xml = (
            src.read_text(encoding="utf-8").replace(">336.9<", ">0<").replace(">22.04<", ">0<")
        )
        broken_path = tmp_path / "broken.xml"
        broken_path.write_text(broken_xml, encoding="utf-8")

        result = validator.validate(broken_path)
        assert result.is_valid is False
        assert any(i.severity.value == "error" for i in result.issues)
