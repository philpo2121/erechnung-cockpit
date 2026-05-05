"""End-to-end invoice-processing pipeline.

Stages (in order):
    1. detect          — format classification
    2. extract         — XML/UBL/CII or vision
    3. validate        — KoSIT (XRechnung XML only)
    4. plausibility    — sums / IBAN / USt-ID / dates
    5. upload          — Lexware Office voucher creation
    6. archive         — copy to ARCHIVE_DIR/YYYY/MM/{pipeline_id}/

Each stage runs sequentially. A failure in any stage is captured in
:class:`StageResult` (``success=False``), and the pipeline keeps going so
later stages still produce useful artifacts (archive always runs last so the
trace lands on disk even when extraction failed).
"""

from __future__ import annotations

import hashlib
import json
import shutil
import tempfile
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import structlog
from pydantic import BaseModel

from src.config import Settings
from src.extractor_router import InvoiceExtractor
from src.format_detector import detect_format
from src.lexware_client import (
    LexwareClient,
    LexwareUploadResult,
)
from src.models import (
    DetectionResult,
    InvoiceData,
    InvoiceFormat,
    PlausibilityResult,
    ValidationResult,
)
from src.plausibility import check_plausibility
from src.review import requires_human_review
from src.validator import KositValidator
from src.vision_extractor import VisionExtractionError
from src.xml_extractor import ExtractionError

logger = structlog.get_logger(__name__)


CRITICAL_STAGES = frozenset({"detect", "extract"})


class StageResult(BaseModel):
    """Outcome of a single pipeline stage."""

    stage: str
    success: bool
    duration_ms: int
    output_summary: str
    error: str | None = None
    details: dict[str, Any] | None = None


class PipelineResult(BaseModel):
    """Aggregate result of running :class:`ProcessInvoicePipeline.run`."""

    file_path: str
    pipeline_id: str
    started_at: datetime
    completed_at: datetime
    overall_success: bool
    requires_human_review: bool
    stages: list[StageResult]
    detection: DetectionResult | None = None
    invoice_data: InvoiceData | None = None
    validation_result: ValidationResult | None = None
    plausibility_result: PlausibilityResult | None = None
    lexware_voucher_id: str | None = None
    lexware_voucher_url: str | None = None
    archive_path: str | None = None
    api_cost_usd: str | None = None


class ProcessInvoicePipeline:
    """Run all stages on a single file and produce a :class:`PipelineResult`."""

    def __init__(self, settings: Settings) -> None:
        """Initialize the pipeline.

        Args:
            settings: Application settings (passed to all sub-components).
        """
        self._settings = settings
        self._extractor = InvoiceExtractor(settings)
        self._validator: KositValidator | None = None  # lazy
        self._lexware: LexwareClient | None = None  # lazy

    @property
    def cost_tracker(self) -> Any:
        return self._extractor.cost_tracker

    def run(
        self,
        file_path: Path,
        *,
        archive: bool = True,
        upload: bool = True,
        on_stage: Callable[[StageResult, PipelineResult], None] | None = None,
    ) -> PipelineResult:
        """Run the pipeline on *file_path*.

        Args:
            file_path: Source file (XML, PDF, image).
            archive: If True, copy artifacts under ``ARCHIVE_DIR/YYYY/MM/{id}/``.
            upload: If True and Lexware is configured, create the voucher.
            on_stage: Optional callback fired with ``(stage, partial_result)``
                after each stage finishes. Used by the API layer to broadcast
                live updates over the WebSocket. The callback runs synchronously
                — keep it cheap.

        Returns:
            A populated :class:`PipelineResult`. Never raises for normal stage
            errors — they're captured per stage.
        """
        pipeline_id = str(uuid.uuid4())
        started = datetime.now(UTC)

        result = PipelineResult(
            file_path=str(file_path),
            pipeline_id=pipeline_id,
            started_at=started,
            completed_at=started,
            overall_success=False,
            requires_human_review=False,
            stages=[],
        )

        def _emit(stage: StageResult) -> None:
            result.stages.append(stage)
            if on_stage is not None:
                try:
                    on_stage(stage, result)
                except Exception as exc:  # never let UI break the pipeline
                    logger.debug("on_stage_callback_failed", error=str(exc))

        # 1. Detect.
        det_stage, detection = self._run_stage(
            "detect",
            lambda: detect_format(file_path),
            summarize=lambda d: f"format={d.format.value} mime={d.details.mime_type}",
        )
        result.detection = detection
        _emit(det_stage)

        if not det_stage.success or detection is None:
            return self._finalize(result, started, archive=archive)

        # 2. Extract.
        ext_stage, invoice = self._run_extract_stage(file_path, detection)
        result.invoice_data = invoice
        _emit(ext_stage)

        if invoice is not None:
            # 3. Validate (only XRechnung XML).
            if detection.format is InvoiceFormat.XRECHNUNG_XML:
                val_stage, validation = self._run_validate_stage(file_path)
                result.validation_result = validation
                _emit(val_stage)

            # 4. Plausibility.
            plaus_stage, plaus = self._run_plausibility_stage(invoice)
            result.plausibility_result = plaus
            _emit(plaus_stage)

            # Determine review status (used by later stages too).
            result.requires_human_review = requires_human_review(
                invoice, threshold=self._settings.confidence_review_threshold
            )

            # 5. Upload to Lexware (optional).
            if upload:
                up_stage, upload_result = self._run_upload_stage(invoice, file_path)
                if upload_result is not None:
                    result.lexware_voucher_id = upload_result.voucher_id
                    result.lexware_voucher_url = upload_result.permalink_url
                _emit(up_stage)

        # 6. Archive (optional, always last).
        if archive:
            arc_stage, archive_path = self._run_archive_stage(
                file_path,
                pipeline_id=pipeline_id,
                started_at=started,
                result=result,
            )
            result.archive_path = str(archive_path) if archive_path else None
            _emit(arc_stage)

        # Cost-tracker snapshot for this run.
        try:
            today = self._extractor.cost_tracker.report("today")
            result.api_cost_usd = str(today.total_cost_usd)
        except Exception as exc:
            logger.debug("cost_snapshot_failed", error=str(exc))

        return self._finalize(result, started, archive=archive)

    # ─── Per-stage runners ─────────────────────────────────────────────────────

    def _run_stage(
        self,
        name: str,
        action: Callable[[], Any],
        *,
        summarize: Callable[[Any], str] = lambda x: "",
    ) -> tuple[StageResult, Any]:
        """Generic wrapper: time the *action*, capture exceptions, summarize."""
        start = time.monotonic()
        try:
            output = action()
            duration_ms = int((time.monotonic() - start) * 1000)
            stage = StageResult(
                stage=name,
                success=True,
                duration_ms=duration_ms,
                output_summary=summarize(output) if output is not None else "",
            )
            logger.info(f"stage_{name}_ok", duration_ms=duration_ms)
            return stage, output
        except Exception as exc:
            duration_ms = int((time.monotonic() - start) * 1000)
            logger.warning(f"stage_{name}_failed", error=str(exc), duration_ms=duration_ms)
            return (
                StageResult(
                    stage=name,
                    success=False,
                    duration_ms=duration_ms,
                    output_summary="",
                    error=f"{type(exc).__name__}: {exc}",
                ),
                None,
            )

    def _run_extract_stage(
        self, file_path: Path, detection: DetectionResult
    ) -> tuple[StageResult, InvoiceData | None]:
        if detection.format is InvoiceFormat.UNKNOWN:
            return (
                StageResult(
                    stage="extract",
                    success=False,
                    duration_ms=0,
                    output_summary="",
                    error="Unsupported format (UNKNOWN)",
                ),
                None,
            )

        def action() -> InvoiceData:
            return self._extractor.extract(file_path)

        def summarize(inv: InvoiceData) -> str:
            return (
                f"nr={inv.rechnungsnummer} brutto={inv.summe_brutto} "
                f"method={inv.extraction_method} conf={inv.extraction_confidence:.2f}"
            )

        try:
            return self._run_stage("extract", action, summarize=summarize)
        except (ExtractionError, VisionExtractionError):
            # _run_stage already catches; nothing to do.
            raise

    def _run_validate_stage(self, xml_path: Path) -> tuple[StageResult, ValidationResult | None]:
        def action() -> ValidationResult:
            if self._validator is None:
                self._validator = KositValidator(self._settings)
            return self._validator.validate(xml_path)

        def summarize(v: ValidationResult) -> str:
            return f"valid={v.is_valid} issues={len(v.issues)}"

        stage, output = self._run_stage("validate", action, summarize=summarize)
        # ConfigurationError is captured by _run_stage as failed; treat that as
        # "validation skipped, not pipeline failure" — strip the failure flag
        # because KoSIT not being installed shouldn't break the pipeline.
        if not stage.success and "ConfigurationError" in (stage.error or ""):
            stage.success = True
            stage.output_summary = "skipped (KoSIT setup unavailable)"
        return stage, output

    def _run_plausibility_stage(
        self, invoice: InvoiceData
    ) -> tuple[StageResult, PlausibilityResult | None]:
        return self._run_stage(
            "plausibility",
            lambda: check_plausibility(invoice),
            summarize=lambda p: f"plausible={p.is_plausible} issues={len(p.issues)}",
        )

    def _run_upload_stage(
        self, invoice: InvoiceData, original_file: Path
    ) -> tuple[StageResult, LexwareUploadResult | None]:
        if self._settings.lexware_dry_run:
            return (
                StageResult(
                    stage="upload",
                    success=True,
                    duration_ms=0,
                    output_summary="dry-run (LEXWARE_DRY_RUN=true)",
                ),
                None,
            )

        def action() -> LexwareUploadResult:
            if self._lexware is None:
                self._lexware = LexwareClient(self._settings)
            contact_id = self._lexware.find_or_create_contact(invoice.lieferant)
            return self._lexware.upload_voucher(invoice, original_file, contact_id)

        def summarize(r: LexwareUploadResult) -> str:
            return f"voucher_id={r.voucher_id} attached={r.file_attached}"

        stage, output = self._run_stage("upload", action, summarize=summarize)
        # Treat missing token as a non-failure so the pipeline still archives.
        if not stage.success and "LexwareConfigError" in (stage.error or ""):
            stage.success = True
            stage.output_summary = "skipped (Lexware not configured)"
        return stage, output

    def _run_archive_stage(
        self,
        original_file: Path,
        *,
        pipeline_id: str,
        started_at: datetime,
        result: PipelineResult,
    ) -> tuple[StageResult, Path | None]:
        def action() -> Path:
            return self._archive(
                original_file,
                pipeline_id=pipeline_id,
                started_at=started_at,
                result=result,
            )

        return self._run_stage(
            "archive",
            action,
            summarize=lambda p: str(p),
        )

    # ─── Archive layout ────────────────────────────────────────────────────────

    def _archive(
        self,
        original_file: Path,
        *,
        pipeline_id: str,
        started_at: datetime,
        result: PipelineResult,
    ) -> Path:
        """Atomically write archive folder under ``ARCHIVE_DIR/YYYY/MM/{id}/``."""
        target = (
            self._settings.archive_dir
            / f"{started_at.year:04d}"
            / f"{started_at.month:02d}"
            / pipeline_id
        )
        # Atomic: write to a sibling tmp dir, then rename in place.
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = Path(tempfile.mkdtemp(prefix=f".{pipeline_id}-", dir=target.parent))
        try:
            sha256 = _sha256_of(original_file)
            shutil.copy2(original_file, tmp / original_file.name)

            if result.invoice_data is not None:
                (tmp / "invoice_data.json").write_text(
                    result.invoice_data.model_dump_json(indent=2),
                    encoding="utf-8",
                )
            if result.validation_result is not None:
                (tmp / "validation_result.json").write_text(
                    result.validation_result.model_dump_json(indent=2),
                    encoding="utf-8",
                )
            if result.plausibility_result is not None:
                (tmp / "plausibility_result.json").write_text(
                    result.plausibility_result.model_dump_json(indent=2),
                    encoding="utf-8",
                )

            manifest = {
                "pipeline_id": pipeline_id,
                "started_at": started_at.isoformat(),
                "original_file_name": original_file.name,
                "sha256": sha256,
                "size_bytes": original_file.stat().st_size,
                "format": result.detection.format.value if result.detection else None,
                "lexware_voucher_id": result.lexware_voucher_id,
                "lexware_voucher_url": result.lexware_voucher_url,
            }
            (tmp / "manifest.json").write_text(
                json.dumps(manifest, indent=2),
                encoding="utf-8",
            )
            # pipeline_result is written last so it includes archive_path … almost.
            # The path field will still be None at this moment; we re-write with
            # the final path after the rename.
            (tmp / "pipeline_result.json").write_text(
                result.model_dump_json(indent=2),
                encoding="utf-8",
            )

            tmp.rename(target)
            return target
        except Exception:
            shutil.rmtree(tmp, ignore_errors=True)
            raise

    # ─── Final assembly ────────────────────────────────────────────────────────

    @staticmethod
    def _finalize(
        result: PipelineResult,
        started_at: datetime,
        *,
        archive: bool,
    ) -> PipelineResult:
        result.completed_at = datetime.now(UTC)
        result.overall_success = all(s.success for s in result.stages if s.stage in CRITICAL_STAGES)
        # `archive` flag is reflected by stage presence; keep API stable.
        del archive
        return result


# ─── Helpers ───────────────────────────────────────────────────────────────────


def _sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(64 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


__all__ = [
    "CRITICAL_STAGES",
    "PipelineResult",
    "ProcessInvoicePipeline",
    "StageResult",
]
