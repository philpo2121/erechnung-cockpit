"""KoSIT XRechnung validator subprocess wrapper.

Wraps the standalone Java validator JAR
(`<https://github.com/itplr-kosit/validator>`_) and parses its XML report
into :class:`~src.models.ValidationResult`.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

import structlog
from lxml import etree

from src.config import Settings
from src.models import ValidationIssue, ValidationResult, ValidationSeverity

logger = structlog.get_logger(__name__)


REPORT_NS: dict[str, str] = {
    "rep": "http://www.xoev.de/de/validator/varl/1",
    "s": "http://www.xoev.de/de/validator/framework/1/scenarios",
    "svrl": "http://purl.oclc.org/dsdl/svrl",
}

VALIDATOR_TIMEOUT_SECONDS = 60


class ConfigurationError(Exception):
    """Raised when KoSIT validator setup is missing or broken."""


class ValidationError(Exception):
    """Raised when running the validator or parsing its report fails."""


class KositValidator:
    """Subprocess-based wrapper around the KoSIT XRechnung validator."""

    def __init__(self, settings: Settings) -> None:
        """Initialize and verify the local KoSIT setup.

        Args:
            settings: Application settings (validator JAR path, scenarios.xml,
                resources dir).

        Raises:
            ConfigurationError: If the JAR, scenarios.xml, resources dir, or
                ``java`` binary cannot be found.
        """
        self._jar = settings.kosit_validator_jar
        self._scenarios = settings.kosit_scenarios_xml
        self._resources = settings.kosit_resources_dir
        self._java = shutil.which("java")
        self._verify_setup()
        logger.debug(
            "kosit_validator_initialized",
            jar=str(self._jar),
            scenarios=str(self._scenarios),
        )

    def _verify_setup(self) -> None:
        if self._java is None:
            raise ConfigurationError("java executable not found on PATH (install OpenJDK 11+)")
        if not self._jar.exists():
            raise ConfigurationError(f"KoSIT validator JAR not found: {self._jar}")
        if not self._scenarios.exists():
            raise ConfigurationError(f"KoSIT scenarios.xml not found: {self._scenarios}")
        if not self._resources.exists():
            raise ConfigurationError(f"KoSIT resources dir not found: {self._resources}")

    def get_validator_version(self) -> str | None:
        """Return the JAR's reported version, or ``None`` if not detectable."""
        if self._java is None:
            return None
        try:
            proc = subprocess.run(
                [self._java, "-jar", str(self._jar), "--version"],
                capture_output=True,
                text=True,
                check=False,
                timeout=15,
            )
        except (subprocess.TimeoutExpired, OSError) as exc:
            logger.debug("kosit_version_failed", error=str(exc))
            return None
        out = (proc.stdout or "") + (proc.stderr or "")
        match = re.search(r"(\d+\.\d+\.\d+(?:[-.\w]+)?)", out)
        return match.group(1) if match else None

    def validate(self, xml_path: Path) -> ValidationResult:
        """Run the KoSIT validator over a single XML file.

        Args:
            xml_path: Path to the XRechnung / ZUGFeRD-CII XML to check.

        Returns:
            Parsed :class:`ValidationResult`.

        Raises:
            FileNotFoundError: If *xml_path* does not exist.
            ValidationError: If the validator subprocess fails to produce a
                parseable report (timeouts, crashes, etc.).
        """
        if not xml_path.exists():
            raise FileNotFoundError(f"XML file not found: {xml_path}")
        if self._java is None:
            raise ConfigurationError("java executable not found on PATH")

        tmpdir = Path(tempfile.mkdtemp(prefix="kosit-validate-"))
        try:
            cmd = [
                self._java,
                "-jar",
                str(self._jar),
                "-s",
                str(self._scenarios),
                "-r",
                str(self._resources),
                "-o",
                str(tmpdir),
                str(xml_path),
            ]
            start = time.monotonic()
            try:
                proc = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=VALIDATOR_TIMEOUT_SECONDS,
                )
            except subprocess.TimeoutExpired as exc:
                raise ValidationError(
                    f"KoSIT validator timed out after {VALIDATOR_TIMEOUT_SECONDS}s"
                ) from exc

            duration_ms = int((time.monotonic() - start) * 1000)
            logger.debug(
                "kosit_validator_done",
                file=str(xml_path),
                returncode=proc.returncode,
                duration_ms=duration_ms,
                stdout_tail=proc.stdout[-400:] if proc.stdout else "",
                stderr_tail=proc.stderr[-400:] if proc.stderr else "",
            )

            report_path = self._find_report(tmpdir, xml_path)
            if report_path is None:
                raise ValidationError(
                    f"KoSIT validator produced no report. "
                    f"stdout: {proc.stdout[-300:]!r} stderr: {proc.stderr[-300:]!r}"
                )

            return self._parse_report(report_path, duration_ms)
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    @staticmethod
    def _find_report(tmpdir: Path, xml_path: Path) -> Path | None:
        # KoSIT names the report ``<input-stem>-report.xml`` next to the input,
        # but with ``-o`` it goes into the output dir.
        candidates = [
            tmpdir / f"{xml_path.stem}-report.xml",
            *sorted(tmpdir.glob("*-report.xml")),
            *sorted(tmpdir.glob("*.xml")),
        ]
        for cand in candidates:
            if cand.exists() and cand.is_file():
                return cand
        return None

    def _parse_report(self, report_path: Path, duration_ms: int) -> ValidationResult:
        try:
            tree = etree.parse(str(report_path))
        except etree.XMLSyntaxError as exc:
            raise ValidationError(f"Cannot parse KoSIT report {report_path}: {exc}") from exc

        root = tree.getroot()
        version = self._extract_version(root)
        is_accepted = (root.get("valid") or "").strip().lower() == "true"

        schema_valid, schema_issues = self._extract_step_findings(
            root, prefix="val-xsd", code_label="schema"
        )
        business_valid, business_issues = self._extract_step_findings(
            root, prefix="val-sch", code_label="schematron"
        )

        issues = schema_issues + business_issues

        return ValidationResult(
            is_valid=is_accepted and schema_valid and business_valid,
            schema_valid=schema_valid,
            business_valid=business_valid,
            issues=issues,
            validator_version=version,
            duration_ms=duration_ms,
        )

    @staticmethod
    def _extract_version(root: etree._Element) -> str | None:
        engine_name = root.find(".//rep:engine/rep:name", REPORT_NS)
        if engine_name is not None and engine_name.text:
            return engine_name.text.strip()
        return root.get("frameworkVersion") or root.get("varlVersion") or root.get("version")

    @classmethod
    def _extract_step_findings(
        cls, root: etree._Element, *, prefix: str, code_label: str
    ) -> tuple[bool, list[ValidationIssue]]:
        valid = True
        issues: list[ValidationIssue] = []
        for step in root.findall(".//rep:validationStepResult", REPORT_NS):
            step_id = step.get("id") or ""
            if not step_id.startswith(prefix):
                continue
            if (step.get("valid") or "").strip().lower() == "false":
                valid = False
            issues.extend(cls._collect_findings_in_step(step, code_label=code_label))
        return valid, issues

    @staticmethod
    def _collect_findings_in_step(
        step: etree._Element, *, code_label: str
    ) -> list[ValidationIssue]:
        issues: list[ValidationIssue] = []

        for assert_el in step.iter("{http://purl.oclc.org/dsdl/svrl}failed-assert"):
            flag = (assert_el.get("flag") or assert_el.get("role") or "fatal").lower()
            severity = (
                ValidationSeverity.WARNING
                if flag in {"warning", "info"}
                else ValidationSeverity.ERROR
            )
            text_el = assert_el.find("svrl:text", REPORT_NS)
            message = (text_el.text or "").strip() if text_el is not None and text_el.text else ""
            issues.append(
                ValidationIssue(
                    severity=severity,
                    code=assert_el.get("id") or code_label,
                    message=message or "failed-assert (no message)",
                    location=assert_el.get("location"),
                )
            )

        for report_el in step.iter("{http://purl.oclc.org/dsdl/svrl}successful-report"):
            text_el = report_el.find("svrl:text", REPORT_NS)
            message = (text_el.text or "").strip() if text_el is not None and text_el.text else ""
            issues.append(
                ValidationIssue(
                    severity=ValidationSeverity.WARNING,
                    code=report_el.get("id") or f"{code_label}-report",
                    message=message,
                    location=report_el.get("location"),
                )
            )

        for xsd_msg in step.iter():
            local = etree.QName(xsd_msg.tag).localname
            if local in {"schemaError", "error", "message"} and xsd_msg.text:
                text = xsd_msg.text.strip()
                if not text:
                    continue
                if any(text == i.message for i in issues):
                    continue
                issues.append(
                    ValidationIssue(
                        severity=ValidationSeverity.ERROR,
                        code=code_label,
                        message=text,
                    )
                )

        return issues


__all__ = [
    "ConfigurationError",
    "KositValidator",
    "ValidationError",
]
