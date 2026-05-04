"""FastAPI HTTP layer for the e-invoice cockpit.

Endpoints:
    GET  /healthz              — liveness check
    POST /detect               — multipart upload, returns DetectionResult
    POST /extract              — multipart upload, returns InvoiceData
    POST /pipeline             — multipart upload, returns PipelineResult
    POST /lexware/push         — body: InvoiceData, returns LexwarePushResult
    POST /lexware/push-from-pipeline — multipart upload, runs pipeline + push if "ok"
"""

from __future__ import annotations

import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

import structlog
from fastapi import (
    Depends,
    FastAPI,
    File,
    HTTPException,
    Request,
    UploadFile,
)
from fastapi.responses import JSONResponse

from src.config import Settings, get_settings
from src.extractor_router import InvoiceExtractor
from src.format_detector import detect_format
from src.lexware import (
    LexwareClient,
    LexwareConfigError,
    LexwareError,
    LexwarePushResult,
)
from src.logging_setup import configure_logging
from src.models import InvoiceData
from src.pipeline import PipelineOrchestrator
from src.vision_extractor import VisionExtractionError
from src.xml_extractor import ExtractionError

logger = structlog.get_logger(__name__)


def _make_auth_dep(settings: Settings) -> Callable[[Request], None]:
    """Build a Bearer-token dependency bound to *settings*.

    Disabled when ``API_AUTH_TOKEN`` is empty.
    """

    expected = settings.api_auth_token.get_secret_value()

    def _dep(request: Request) -> None:
        if not expected:
            return
        header = request.headers.get("authorization", "")
        if not header.startswith("Bearer "):
            raise HTTPException(status_code=401, detail="missing bearer token")
        if header.removeprefix("Bearer ").strip() != expected:
            raise HTTPException(status_code=403, detail="invalid token")

    return _dep


def _save_upload(upload: UploadFile) -> Path:
    """Write *upload* to a NamedTemporaryFile, preserving suffix for sniffing."""
    suffix = Path(upload.filename or "uploaded").suffix or ""
    fd = tempfile.NamedTemporaryFile(delete=False, suffix=suffix)
    try:
        upload.file.seek(0)
        while chunk := upload.file.read(64 * 1024):
            fd.write(chunk)
    finally:
        fd.close()
    return Path(fd.name)


def create_app(settings: Settings | None = None) -> FastAPI:
    """Construct the FastAPI application.

    Args:
        settings: Optional settings override (used by tests).

    Returns:
        Configured :class:`FastAPI` app.
    """
    settings = settings or get_settings()
    configure_logging(level=settings.log_level, fmt=settings.log_format)

    app = FastAPI(
        title="E-Rechnungs-Cockpit API",
        version="0.4.0",
        description="Detect, extract, validate, push e-invoices.",
    )

    require_auth = _make_auth_dep(settings)

    def _settings_dep() -> Settings:
        return settings

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok", "version": app.version}

    @app.post("/detect", dependencies=[Depends(require_auth)])
    async def detect(file: UploadFile = File(...)) -> dict[str, Any]:
        path = _save_upload(file)
        try:
            return detect_format(path).model_dump(mode="json")
        finally:
            path.unlink(missing_ok=True)

    @app.post("/extract", dependencies=[Depends(require_auth)])
    async def extract(
        file: UploadFile = File(...),
        force_vision: bool = False,
        s: Settings = Depends(_settings_dep),
    ) -> JSONResponse:
        path = _save_upload(file)
        try:
            extractor = InvoiceExtractor(s)
            invoice = extractor.extract(path, force_vision=force_vision)
            return JSONResponse(invoice.model_dump(mode="json"))
        except (ExtractionError, VisionExtractionError) as exc:
            raise HTTPException(status_code=422, detail=f"extraction_failed: {exc}") from exc
        finally:
            path.unlink(missing_ok=True)

    @app.post("/pipeline", dependencies=[Depends(require_auth)])
    async def pipeline(
        file: UploadFile = File(...),
        s: Settings = Depends(_settings_dep),
    ) -> JSONResponse:
        path = _save_upload(file)
        try:
            orchestrator = PipelineOrchestrator(s)
            result = orchestrator.run(path)
            return JSONResponse(result.model_dump(mode="json"))
        finally:
            path.unlink(missing_ok=True)

    @app.post("/lexware/push", dependencies=[Depends(require_auth)])
    async def lexware_push(
        invoice: InvoiceData,
        s: Settings = Depends(_settings_dep),
    ) -> dict[str, Any]:
        try:
            with LexwareClient(s) as client:
                result = client.push_invoice(invoice)
        except LexwareConfigError as exc:
            raise HTTPException(status_code=503, detail=f"lexware_setup: {exc}") from exc
        except LexwareError as exc:
            raise HTTPException(status_code=502, detail=f"lexware_failed: {exc}") from exc
        return result.model_dump(mode="json")

    @app.post("/lexware/push-from-pipeline", dependencies=[Depends(require_auth)])
    async def lexware_push_from_pipeline(
        file: UploadFile = File(...),
        s: Settings = Depends(_settings_dep),
    ) -> JSONResponse:
        """Run pipeline; only push to Lexware on status="ok"."""
        path = _save_upload(file)
        try:
            orchestrator = PipelineOrchestrator(s)
            result = orchestrator.run(path)
            push_result: LexwarePushResult | None = None
            if result.pipeline_status == "ok" and result.invoice is not None:
                try:
                    with LexwareClient(s) as client:
                        push_result = client.push_invoice(result.invoice)
                except (LexwareConfigError, LexwareError) as exc:
                    logger.warning("api_lexware_push_failed", error=str(exc))
                    return JSONResponse(
                        status_code=502,
                        content={
                            "pipeline": result.model_dump(mode="json"),
                            "lexware_error": str(exc),
                        },
                    )
            return JSONResponse(
                {
                    "pipeline": result.model_dump(mode="json"),
                    "lexware": push_result.model_dump(mode="json") if push_result else None,
                    "pushed": push_result is not None,
                }
            )
        finally:
            path.unlink(missing_ok=True)

    return app


app = create_app()
