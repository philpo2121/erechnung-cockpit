"""FastAPI HTTP layer for the e-invoice cockpit (Step 5: dashboard + jobs).

Endpoints:
    GET  /            — HTML dashboard
    GET  /jobs/{id}/view — HTML detail page
    GET  /health      — liveness
    GET  /stats       — JSON daily summary
    POST /process     — multipart upload, kicks off pipeline (BackgroundTask)
    GET  /jobs        — JSON list of recent jobs
    GET  /jobs/{id}   — JSON single job

Auth: only ``POST /process`` requires ``X-API-Key`` (when ``API_KEY`` is set).
All read-only endpoints — including the dashboard, ``/jobs`` and ``/stats`` —
are public so the browser frontend works without injecting the key. For
production, gate read access via session-auth or a reverse proxy.
"""

from __future__ import annotations

import asyncio
import hashlib
import tempfile
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import structlog
from fastapi import (
    BackgroundTasks,
    Body,
    Depends,
    FastAPI,
    File,
    Header,
    HTTPException,
    Request,
    Response,
    UploadFile,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates

from src import admin_log
from src.admin_settings import AdminSettings, settings_path_for
from src.config import Settings, get_settings
from src.cost_tracker import CostTracker
from src.dashboard.format import humanize_stages
from src.job_store import JobStatus, JobStore
from src.logging_setup import configure_logging
from src.pipeline import PipelineResult, ProcessInvoicePipeline, StageResult
from src.websocket_manager import WebSocketManager

logger = structlog.get_logger(__name__)

TEMPLATES_DIR = Path(__file__).resolve().parent / "dashboard" / "templates"


def _sha256_of_bytes(data: bytes) -> str:
    h = hashlib.sha256()
    h.update(data)
    return h.hexdigest()


def _make_api_key_dep(settings: Settings) -> Callable[[str | None], Awaitable[None]]:
    """Build a dependency that enforces ``X-API-Key`` when configured."""

    expected = settings.api_key.get_secret_value()

    async def _dep(x_api_key: str | None = Header(default=None)) -> None:
        if not expected:
            return
        if not x_api_key:
            raise HTTPException(status_code=401, detail="missing X-API-Key")
        if x_api_key != expected:
            raise HTTPException(status_code=403, detail="invalid X-API-Key")

    return _dep


async def _run_pipeline_for_job(
    *,
    settings: Settings,
    admin: AdminSettings,
    job_id: str,
    file_path: Path,
    store: JobStore,
    manager: WebSocketManager,
) -> None:
    """BackgroundTask: run the pipeline and persist the result.

    Broadcasts incremental ``stage_completed`` events over the WebSocket while
    the pipeline runs, plus ``job_updated`` and ``job_completed`` / ``job_failed``
    at the end so clients can keep their local state in sync without polling.
    """
    await store.mark_running(job_id)
    job_after_running = await store.get(job_id)
    if job_after_running is not None:
        manager.broadcast_threadsafe(
            {"type": "job_updated", "job": job_after_running.model_dump(mode="json")}
        )

    def _on_stage(stage: StageResult, partial: PipelineResult) -> None:
        manager.broadcast_threadsafe(
            {
                "type": "stage_completed",
                "job_id": job_id,
                "stage": stage.model_dump(mode="json"),
                "partial": partial.model_dump(mode="json"),
            }
        )

    try:
        # Apply user-mutable admin overrides at run time so a slider tweak
        # in the dashboard takes effect on the next job without a restart.
        overlaid = settings.model_copy(
            update={
                "confidence_review_threshold": admin.confidence_threshold,
                "lexware_dry_run": admin.lexware_dry_run,
            }
        )
        pipeline = ProcessInvoicePipeline(overlaid)
        result = await asyncio.to_thread(
            pipeline.run, file_path, upload=True, archive=True, on_stage=_on_stage
        )
        await store.mark_completed(job_id, pipeline_result_json=result.model_dump(mode="json"))
        final = await store.get(job_id)
        if final is not None:
            manager.broadcast_threadsafe(
                {"type": "job_completed", "job": final.model_dump(mode="json")}
            )
        logger.info(
            "job_completed",
            job_id=job_id,
            overall_success=result.overall_success,
        )
    except Exception as exc:
        logger.exception("job_failed", job_id=job_id, error=str(exc))
        await store.mark_failed(job_id, error=f"{type(exc).__name__}: {exc}")
        final = await store.get(job_id)
        if final is not None:
            manager.broadcast_threadsafe(
                {"type": "job_failed", "job": final.model_dump(mode="json")}
            )


def create_app(settings: Settings | None = None) -> FastAPI:
    """Construct the FastAPI app."""
    settings = settings or get_settings()
    configure_logging(level=settings.log_level, fmt=settings.log_format)

    db_path = settings.archive_dir / "jobs.db"
    store = JobStore(db_path)
    manager = WebSocketManager()
    admin = AdminSettings(
        settings_path_for(settings.archive_dir),
        default_confidence=settings.confidence_review_threshold,
        default_lexware_dry_run=settings.lexware_dry_run,
    )
    admin_log_path = Path("logs") / "admin_actions.log"

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        await store.init()
        manager.bind_loop(asyncio.get_running_loop())
        yield

    app = FastAPI(
        title="E-Rechnungs-Cockpit API",
        version="0.5.0",
        description=(
            "Demo-tauglicher End-to-End-Service: detect, extract, validate, "
            "Lexware-Push (dry-run) — mit Inbox-Watcher und Web-Dashboard."
        ),
        lifespan=lifespan,
    )
    require_key = _make_api_key_dep(settings)
    templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

    # ─── HTML ──────────────────────────────────────────────────────────────────

    @app.get("/", response_class=HTMLResponse)
    async def dashboard_root(request: Request) -> HTMLResponse:
        return templates.TemplateResponse(
            request,
            "index.html",
            {"api_key": settings.api_key.get_secret_value()},
        )

    @app.get("/jobs/{job_id}/view", response_class=HTMLResponse)
    async def dashboard_job_detail(job_id: str, request: Request) -> HTMLResponse:
        job = await store.get(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="job not found")
        job_data = job.model_dump(mode="json")
        return templates.TemplateResponse(
            request,
            "job_detail.html",
            {
                "job": job_data,
                "human_stages": humanize_stages(job_data.get("pipeline_result_json")),
                "api_key": settings.api_key.get_secret_value(),
            },
        )

    # ─── JSON ──────────────────────────────────────────────────────────────────

    @app.get("/health")
    async def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "version": app.version,
            "lexware_dry_run": admin.lexware_dry_run,
        }

    @app.get("/stats")
    async def stats() -> dict[str, Any]:
        s = await store.stats_today()
        try:
            tracker = CostTracker(
                log_path=settings.cost_log_path, usd_eur_rate=settings.usd_eur_rate
            )
            today = tracker.report("today")
            s["api_cost_usd_today"] = str(today.total_cost_usd)
            s["api_cost_eur_today"] = str(today.total_cost_eur)
        except Exception:
            s["api_cost_usd_today"] = "0.00"
            s["api_cost_eur_today"] = "0.00"
        return s

    @app.get("/jobs")
    async def list_jobs(limit: int = 20) -> list[dict[str, Any]]:
        rows = await store.list_recent(limit=max(1, min(limit, 200)))
        return [r.model_dump(mode="json") for r in rows]

    @app.get("/jobs/{job_id}")
    async def get_job(job_id: str) -> dict[str, Any]:
        row = await store.get(job_id)
        if row is None:
            raise HTTPException(status_code=404, detail="job not found")
        return row.model_dump(mode="json")

    @app.post("/process", dependencies=[Depends(require_key)])
    async def process(
        background: BackgroundTasks,
        file: UploadFile = File(...),
    ) -> JSONResponse:
        body = await file.read()
        if not body:
            raise HTTPException(status_code=400, detail="empty file")
        file_hash = _sha256_of_bytes(body)
        file_name = file.filename or "uploaded"

        existing = await store.find_completed_by_hash(file_hash)
        if existing is not None:
            logger.info("duplicate_detected", existing_job_id=existing.id, hash=file_hash[:12])
            return JSONResponse(
                status_code=200,
                content={
                    "job_id": existing.id,
                    "status": JobStatus.DUPLICATE.value,
                    "duplicate_of": existing.id,
                    "file_hash": file_hash,
                },
            )

        # Persist the upload to a stable spot so the BackgroundTask can read it.
        suffix = Path(file_name).suffix or ""
        tmp_dir = settings.archive_dir / ".uploads"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        fd = tempfile.NamedTemporaryFile(delete=False, dir=tmp_dir, suffix=suffix)
        try:
            fd.write(body)
        finally:
            fd.close()
        upload_path = Path(fd.name)

        job_id = str(uuid.uuid4())
        new_row = await store.create(
            job_id=job_id,
            file_path=str(upload_path),
            file_hash=file_hash,
            file_name=file_name,
        )
        await manager.broadcast({"type": "job_created", "job": new_row.model_dump(mode="json")})
        background.add_task(
            _run_pipeline_for_job,
            settings=settings,
            admin=admin,
            job_id=job_id,
            file_path=upload_path,
            store=store,
            manager=manager,
        )
        return JSONResponse(
            status_code=202,
            content={
                "job_id": job_id,
                "status": JobStatus.PENDING.value,
                "file_hash": file_hash,
            },
        )

    # ─── Admin / settings ──────────────────────────────────────────────────────

    def _client_ip(request: Request) -> str:
        if request.client:
            return request.client.host
        return "-"

    @app.delete(
        "/jobs/{job_id}",
        status_code=204,
        dependencies=[Depends(require_key)],
    )
    async def delete_job(job_id: str, request: Request) -> Response:
        removed = await store.delete(job_id)
        if not removed:
            raise HTTPException(status_code=404, detail="job not found")
        admin_log.record(
            log_path=admin_log_path,
            action="job_delete",
            ip=_client_ip(request),
            detail={"job_id": job_id},
        )
        manager.broadcast_threadsafe({"type": "jobs_deleted", "job_ids": [job_id]})
        return Response(status_code=204)

    @app.delete("/jobs", dependencies=[Depends(require_key)])
    async def delete_jobs_bulk(
        request: Request,
        day: str | None = None,
        before: str | None = None,
        recent: int | None = None,
    ) -> dict[str, Any]:
        if recent is not None:
            if recent <= 0:
                raise HTTPException(status_code=400, detail="recent must be > 0")
            ids = await store.delete_recent(min(recent, 1000))
        elif day == "today":
            cutoff = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
            ids = await store.delete_since(cutoff)
        elif before:
            try:
                cutoff = datetime.fromisoformat(before)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail="invalid before") from exc

            # delete jobs strictly older than cutoff
            async def _delete_before() -> list[str]:
                import aiosqlite

                async with aiosqlite.connect(db_path) as db:
                    db.row_factory = aiosqlite.Row
                    async with db.execute(
                        "SELECT id FROM jobs WHERE created_at < ?", (cutoff.isoformat(),)
                    ) as cur:
                        rows = await cur.fetchall()
                    rids = [r["id"] for r in rows]
                    if rids:
                        await db.execute(
                            "DELETE FROM jobs WHERE created_at < ?", (cutoff.isoformat(),)
                        )
                        await db.commit()
                return rids

            ids = await _delete_before()
        else:
            raise HTTPException(
                status_code=400,
                detail="provide one of: ?day=today, ?before=<iso>, ?recent=<n>",
            )

        admin_log.record(
            log_path=admin_log_path,
            action="jobs_bulk_delete",
            ip=_client_ip(request),
            detail={
                "selector": {"day": day, "before": before, "recent": recent},
                "deleted": len(ids),
            },
        )
        if ids:
            manager.broadcast_threadsafe({"type": "jobs_deleted", "job_ids": ids})
        return {"deleted": len(ids), "job_ids": ids}

    @app.post("/system/reset", dependencies=[Depends(require_key)])
    async def system_reset(
        request: Request,
        body: dict[str, Any] = Body(default_factory=dict),
    ) -> dict[str, Any]:
        if body.get("confirm") != "RESET":
            raise HTTPException(
                status_code=400,
                detail='reset requires body {"confirm":"RESET"}',
            )
        # snapshot ids first so we can fan out the WS event
        recent = await store.list_recent(limit=10_000)
        ids = [r.id for r in recent]
        deleted = await store.delete_all()
        admin_log.record(
            log_path=admin_log_path,
            action="system_reset",
            ip=_client_ip(request),
            detail={"jobs_deleted": deleted},
        )
        if ids:
            manager.broadcast_threadsafe({"type": "jobs_deleted", "job_ids": ids})
        manager.broadcast_threadsafe({"type": "system_reset"})
        return {
            "jobs_deleted": deleted,
            "preserved": ["archive", "cost_tracker"],
        }

    @app.get("/settings")
    async def get_admin_settings() -> dict[str, Any]:
        return admin.as_dict()

    @app.patch("/settings", dependencies=[Depends(require_key)])
    async def patch_admin_settings(
        request: Request,
        body: dict[str, Any] = Body(default_factory=dict),
    ) -> dict[str, Any]:
        try:
            updated = admin.update(**body)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        admin_log.record(
            log_path=admin_log_path,
            action="settings_patch",
            ip=_client_ip(request),
            detail={"changes": body, "merged": updated},
        )
        manager.broadcast_threadsafe({"type": "settings_updated", "settings": updated})
        return updated

    @app.get("/system/info")
    async def system_info() -> dict[str, Any]:
        try:
            tracker = CostTracker(
                log_path=settings.cost_log_path, usd_eur_rate=settings.usd_eur_rate
            )
            today = tracker.report("all")
            cost_eur = str(today.total_cost_eur)
        except Exception:
            cost_eur = "0.00"
        return {
            "version": app.version,
            "total_jobs": await store.count(),
            "jobs_today": await store.count_today(),
            "total_cost_eur": cost_eur,
            "websocket_clients": manager.client_count(),
            "lexware_dry_run": admin.lexware_dry_run,
            "confidence_threshold": admin.confidence_threshold,
            "process_endpoint": "/process",
        }

    @app.websocket("/ws/jobs")
    async def ws_jobs(websocket: WebSocket) -> None:
        await websocket.accept()
        await manager.subscribe(websocket)
        try:
            # Push initial state so newly-connected clients have the current view.
            recent = await store.list_recent(limit=20)
            await websocket.send_json(
                {
                    "type": "snapshot",
                    "jobs": [r.model_dump(mode="json") for r in recent],
                }
            )
            while True:
                # We don't expect inbound messages; this just keeps the loop alive.
                await websocket.receive_text()
        except WebSocketDisconnect:
            pass
        except Exception as exc:
            logger.debug("ws_loop_error", error=str(exc))
        finally:
            await manager.unsubscribe(websocket)

    return app


app = create_app()
