"""End-to-end orchestrator: detect → extract → validate → plausibility → review.

Returns a single :class:`PipelineResult` summarising every stage's outcome.
"""

from __future__ import annotations

from pathlib import Path
from typing import Literal

import structlog
from pydantic import BaseModel

from src.config import Settings
from src.extractor_router import InvoiceExtractor
from src.format_detector import detect_format
from src.models import (
    DetectionResult,
    InvoiceData,
    InvoiceFormat,
    PlausibilityResult,
    ValidationResult,
)
from src.plausibility import check_plausibility
from src.review import requires_human_review
from src.validator import ConfigurationError, KositValidator
from src.vision_extractor import VisionExtractionError
from src.xml_extractor import ExtractionError

logger = structlog.get_logger(__name__)


PipelineStatus = Literal["ok", "review", "validation_failed", "extraction_failed", "skipped"]


class PipelineResult(BaseModel):
    """Aggregated result of running all extraction + validation stages."""

    file_path: str
    pipeline_status: PipelineStatus
    requires_human_review: bool
    detection: DetectionResult
    invoice: InvoiceData | None = None
    validation: ValidationResult | None = None
    plausibility: PlausibilityResult | None = None
    error: str | None = None


class PipelineOrchestrator:
    """Run the complete extraction + validation pipeline on a single file."""

    def __init__(self, settings: Settings) -> None:
        """Initialize the orchestrator.

        Args:
            settings: Application settings (passed to extractor + validator).
        """
        self._settings = settings
        self._extractor = InvoiceExtractor(settings)
        self._validator: KositValidator | None = None

    @property
    def extractor(self) -> InvoiceExtractor:
        return self._extractor

    def run(self, file_path: Path) -> PipelineResult:
        """Run detect → extract → validate → plausibility on *file_path*.

        Returns a :class:`PipelineResult` with all stage outputs filled in.
        Never raises for normal failures (extraction error, KoSIT setup
        missing, validation reject) — they're captured in
        ``pipeline_status`` and ``error``.
        """
        detection = detect_format(file_path)
        logger.info(
            "pipeline_start",
            file=str(file_path),
            format=detection.format.value,
        )

        if detection.format is InvoiceFormat.UNKNOWN:
            return PipelineResult(
                file_path=str(file_path),
                detection=detection,
                pipeline_status="extraction_failed",
                requires_human_review=True,
                error=f"Unsupported format: {detection.format.value}",
            )

        # Extract.
        try:
            invoice = self._extractor.extract(file_path)
        except (ExtractionError, VisionExtractionError) as exc:
            logger.warning("pipeline_extract_failed", error=str(exc))
            return PipelineResult(
                file_path=str(file_path),
                detection=detection,
                pipeline_status="extraction_failed",
                requires_human_review=True,
                error=f"Extraction failed: {exc}",
            )

        # Validate (XML-only — KoSIT does not accept PDFs/images directly).
        validation = self._maybe_validate(file_path, detection)

        # Plausibility (always runs once we have InvoiceData).
        plausibility = check_plausibility(invoice)

        review = requires_human_review(
            invoice, threshold=self._settings.confidence_review_threshold
        )

        status = self._derive_status(
            invoice=invoice,
            validation=validation,
            plausibility=plausibility,
            review=review,
        )

        return PipelineResult(
            file_path=str(file_path),
            detection=detection,
            pipeline_status=status,
            requires_human_review=review,
            invoice=invoice,
            validation=validation,
            plausibility=plausibility,
        )

    def _maybe_validate(
        self, file_path: Path, detection: DetectionResult
    ) -> ValidationResult | None:
        """Run KoSIT only on raw XRechnung XML; skip otherwise."""
        if detection.format is not InvoiceFormat.XRECHNUNG_XML:
            return None
        try:
            if self._validator is None:
                self._validator = KositValidator(self._settings)
            return self._validator.validate(file_path)
        except ConfigurationError as exc:
            logger.warning("pipeline_kosit_unavailable", error=str(exc))
            return None

    @staticmethod
    def _derive_status(
        *,
        invoice: InvoiceData,
        validation: ValidationResult | None,
        plausibility: PlausibilityResult,
        review: bool,
    ) -> PipelineStatus:
        if validation is not None and not validation.is_valid:
            return "validation_failed"
        if not plausibility.is_plausible:
            return "validation_failed"
        if review:
            return "review"
        return "ok"


__all__ = ["PipelineOrchestrator", "PipelineResult", "PipelineStatus"]
