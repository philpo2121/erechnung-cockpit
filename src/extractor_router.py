"""Single entry-point that dispatches extraction by detected format."""

from __future__ import annotations

from pathlib import Path

import structlog

from src.config import Settings
from src.cost_tracker import CostTracker
from src.format_detector import detect_format
from src.models import InvoiceData, InvoiceFormat
from src.vision_extractor import VisionExtractor
from src.xml_extractor import (
    ExtractionError,
    extract_xrechnung,
    extract_zugferd,
)

logger = structlog.get_logger(__name__)


class InvoiceExtractor:
    """Detect a file's format and dispatch to the appropriate extractor."""

    def __init__(self, settings: Settings) -> None:
        """Initialize the router.

        Args:
            settings: Application settings (passed through to the vision
                extractor and cost tracker).
        """
        self._settings = settings
        self._cost_tracker = CostTracker(
            log_path=settings.cost_log_path,
            usd_eur_rate=settings.usd_eur_rate,
        )
        self._vision: VisionExtractor | None = None  # lazy

    @property
    def cost_tracker(self) -> CostTracker:
        """Return the shared cost tracker."""
        return self._cost_tracker

    def extract(self, file_path: Path, *, force_vision: bool = False) -> InvoiceData:
        """Extract :class:`InvoiceData` from any supported file.

        Args:
            file_path: Path to the invoice file.
            force_vision: If True, always run vision extraction (even on XML
                or ZUGFeRD PDFs). Useful for comparison / fallback testing.

        Raises:
            ExtractionError: On unsupported format or extractor failure.
        """
        detection = detect_format(file_path)
        logger.info(
            "router_dispatch",
            file=str(file_path),
            format=detection.format.value,
            force_vision=force_vision,
        )

        if force_vision:
            return (
                self._vision_extractor().extract_from_pdf(file_path)
                if (detection.format in {InvoiceFormat.PDF_ONLY, InvoiceFormat.ZUGFERD_PDF})
                else self._vision_extractor().extract_from_image(file_path)
            )

        if detection.format is InvoiceFormat.XRECHNUNG_XML:
            return extract_xrechnung(file_path)
        if detection.format is InvoiceFormat.ZUGFERD_PDF:
            return extract_zugferd(file_path)
        if detection.format is InvoiceFormat.PDF_ONLY:
            return self._vision_extractor().extract_from_pdf(file_path)
        if detection.format is InvoiceFormat.IMAGE:
            return self._vision_extractor().extract_from_image(file_path)

        raise ExtractionError(
            f"Cannot extract from format {detection.format.value!r} (unknown file type)"
        )

    def _vision_extractor(self) -> VisionExtractor:
        if self._vision is None:
            self._vision = VisionExtractor(self._settings, self._cost_tracker)
        return self._vision


__all__ = ["InvoiceExtractor"]
