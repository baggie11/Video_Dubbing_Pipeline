"""FastAPI application for uploads, jobs, events, and downloads."""

from __future__ import annotations

import hashlib
import json
import logging
import time
import uuid
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from typing import Any

from fastapi import Body, Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse

from bodhan_dub.config import SUPPORTED_LANGUAGES

from .adapters import (
    AuthContext,
    AuthProvider,
    InvalidObjectKeyError,
    JobQueue,
    JobStore,
    ObjectStore,
    RateLimiter,
    validate_object_key,
)
from .config import ServiceConfig, log_event
from .validation import UploadValidationError, validate_metadata
from .stages import build_stage_tasks
from .models import (
    TERMINAL_STATUSES,
    InvalidTransitionError,
    Job,
    JobEvent,
    JobStatus,
    Task,
    TaskKind,
    TaskStatus,
    can_transition,
)

__all__ = ["ServiceDeps", "create_app"]

_logger = logging.getLogger("bodhan_dub.service.api")
_SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
    "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'",
}


@dataclass
class ServiceDeps:
    """Collaborators injected into :func:`create_app`."""

    store: JobStore
    queue: JobQueue
    objects: ObjectStore
    auth: AuthProvider
    limiter: RateLimiter
    config: ServiceConfig


def _digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()


def _retry_response(detail: str, retry_after: float) -> JSONResponse:
    return JSONResponse(
        status_code=429,
        content={"detail": detail},
        headers={"Retry-After": str(max(1, int(retry_after)))},
    )


def _headers(response: JSONResponse | StreamingResponse, request: Request) -> None:
    response.headers["X-Request-ID"] = getattr(request.state, "request_id", "")
    response.headers["X-Trace-ID"] = getattr(request.state, "trace_id", "")
    for name, value in _SECURITY_HEADERS.items():
        response.headers[name] = value


def create_app(
    deps: ServiceDeps,
    *,
    lifespan: Callable[[FastAPI], AsyncIterator[None]] | None = None,
) -> FastAPI:
    """Build a deterministic FastAPI app from injected adapters."""
    app = FastAPI(title="Bodhan Dub Service", version="0.2.0", lifespan=lifespan)
    app.state.deps = deps

    def current_auth(request: Request) -> AuthContext:
        context = deps.auth.authenticate(dict(request.headers))
        if context is None:
            log_event(_logger, "auth_denied", trace_id=getattr(request.state, "trace_id", ""))
            raise HTTPException(
                status_code=401,
                detail="unauthorized",
                headers={"WWW-Authenticate": "Bearer"},
            )
        return context

    def require_scope(auth: AuthContext, scope: str) -> None:
        # Empty scopes are the documented dev-key compatibility mode. Real OIDC
        # providers always return a scope set, which is enforced here.
        if auth.scopes and scope not in auth.scopes:
            log_event(_logger, "scope_denied", principal=auth.principal, required_scope=scope)
            raise HTTPException(status_code=403, detail="insufficient scope")

    @app.middleware("http")
    async def context_and_security(request: Request, call_next: Any) -> Any:
        request_id = request.headers.get("x-request-id") or uuid.uuid4().hex
        trace_id = request.headers.get("x-trace-id") or request_id
        request.state.request_id = request_id
        request.state.trace_id = trace_id
        started = time.perf_counter()
        try:
            response = await call_next(request)
        except Exception as exc:
            log_event(
                _logger,
                "request_failed",
                trace_id=trace_id,
                request_id=request_id,
                path=request.url.path,
                error=f"{type(exc).__name__}: {exc}",
            )
            response = JSONResponse(status_code=500, content={"detail": "internal error"})
        duration_ms = round((time.perf_counter() - started) * 1000, 3)
        _headers(response, request)
        response.headers["X-Response-Time-Ms"] = str(duration_ms)
        log_event(
            _logger,
            "request",
            trace_id=trace_id,
            request_id=request_id,
            method=request.method,
            path=request.url.path,
            status_code=response.status_code,
            duration_ms=duration_ms,
        )
        return response

    @app.exception_handler(InvalidObjectKeyError)
    async def invalid_key_handler(request: Request, exc: InvalidObjectKeyError) -> JSONResponse:
        log_event(_logger, "invalid_object_key", trace_id=getattr(request.state, "trace_id", ""),
                  detail=str(exc))
        return JSONResponse(status_code=400, content={"detail": str(exc)})

    @app.exception_handler(UploadValidationError)
    async def invalid_upload_handler(request: Request, exc: UploadValidationError) -> JSONResponse:
        log_event(_logger, "upload_rejected", trace_id=getattr(request.state, "trace_id", ""),
                  detail=str(exc))
        return JSONResponse(status_code=400, content={"detail": str(exc)})

    @app.exception_handler(InvalidTransitionError)
    async def invalid_transition_handler(
        request: Request, exc: InvalidTransitionError
    ) -> JSONResponse:
        log_event(_logger, "invalid_transition", trace_id=getattr(request.state, "trace_id", ""),
                  detail=str(exc))
        return JSONResponse(status_code=409, content={"detail": str(exc)})

    def trace(request: Request) -> str:
        return getattr(request.state, "trace_id", "")

    def job_payload(job: Job, *, refresh: bool = False) -> dict[str, Any]:
        data = job.to_dict()
        if refresh and job.status == JobStatus.QUEUED:
            position = max(1, deps.queue.depth())
            data["queue_position"] = position
            data["eta_s"] = round(max(0, position - 1) * deps.config.eta_per_job_s, 3)
        return data

    def owned_job(job_id: str, auth: AuthContext) -> Job:
        job = deps.store.get(job_id)
        if job is None or job.tenant_id != auth.tenant_id or job.user_id != auth.user_id:
            raise HTTPException(status_code=404, detail="job not found")
        return job

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz")
    def readyz(request: Request) -> JSONResponse:
        try:
            deps.store.list(limit=1)
            depth = deps.queue.depth()
        except Exception as exc:
            log_event(_logger, "readiness_failed", trace_id=trace(request),
                      error=f"{type(exc).__name__}: {exc}")
            return JSONResponse(status_code=503, content={"status": "not_ready"})
        return JSONResponse(content={"status": "ready", "queue_depth": depth})

    @app.post("/api/uploads")
    def create_upload(
        request: Request,
        payload: dict[str, Any] = Body(...),
        auth: AuthContext = Depends(current_auth),
    ) -> dict[str, Any]:
        require_scope(auth, "jobs:write")
        if not deps.limiter.allow(auth.principal):
            return _retry_response("rate limit exceeded", deps.limiter.retry_after(auth.principal))
        key = str(payload.get("key") or f"uploads/{uuid.uuid4().hex}")
        validate_object_key(key)
        content_type = payload.get("content_type")
        ttl = min(int(payload.get("expires_in", deps.config.upload_url_ttl_s)),
                  deps.config.upload_url_ttl_s)
        signed = deps.objects.presigned_upload(
            key, expires_in=ttl, content_type=str(content_type) if content_type else None
        )
        log_event(_logger, "upload_signed", trace_id=trace(request), job_id="",
                  stage="upload", object_key=key)
        return {"object_key": key, **signed}

    @app.post("/api/jobs")
    def create_job(
        request: Request,
        payload: dict[str, Any] = Body(...),
        auth: AuthContext = Depends(current_auth),
    ) -> JSONResponse:
        require_scope(auth, "jobs:write")
        if not deps.limiter.allow(auth.principal):
            return _retry_response("rate limit exceeded", deps.limiter.retry_after(auth.principal))

        key = str(payload.get("object_key") or payload.get("input_key") or "")
        validate_object_key(key)
        head = deps.objects.head(key)
        if not head.get("exists", True):
            raise HTTPException(status_code=400, detail="object key does not exist")
        detected_type, _ = validate_metadata(
            head,
            deps.objects.peek(key, n=64),
            payload.get("content_type") or head.get("content_type"),
            deps.config,
        )

        raw_langs = payload.get("langs")
        if not isinstance(raw_langs, list) or not raw_langs:
            raise HTTPException(status_code=400, detail="langs must be a non-empty list")
        langs = list(dict.fromkeys(str(lang).strip().lower() for lang in raw_langs))
        unknown = [lang for lang in langs if lang not in SUPPORTED_LANGUAGES]
        if unknown:
            raise HTTPException(status_code=400, detail=f"unsupported language(s): {unknown}")

        settings = payload.get("settings") or {}
        if not isinstance(settings, dict):
            raise HTTPException(status_code=400, detail="settings must be an object")
        content_hash = str(payload.get("content_hash") or head.get("etag") or key)
        config_hash = str(payload.get("config_hash") or _digest({"langs": langs, "settings": settings}))
        model_version = str(payload.get("model_version") or deps.config.default_model_version)
        idem_key = (
            f"{auth.tenant_id}|{auth.user_id}|{content_hash}|{config_hash}|{model_version}"
        )

        now = time.time()
        job = Job(
            tenant_id=auth.tenant_id,
            user_id=str(auth.user_id),
            content_hash=content_hash,
            config_hash=config_hash,
            model_version=model_version,
            status=JobStatus.QUEUED,
            stage="queued",
            input_key=key,
            langs=langs,
            settings=dict(settings),
            metadata={
                "upload": {
                    "object_key": key,
                    "content_type": detected_type,
                    "size": int(head.get("size", 0) or 0),
                }
            },
            created_at=now,
            updated_at=now,
        )
        claimed = deps.store.claim_idempotent("jobs", idem_key, job.id)
        if claimed != job.id:
            existing = deps.store.get(claimed)
            if existing is not None:
                if (existing.tenant_id, str(existing.user_id)) != (
                    auth.tenant_id, str(auth.user_id)
                ):
                    raise HTTPException(status_code=404, detail="job not found")
                log_event(_logger, "job_idempotent_hit", trace_id=trace(request),
                          job_id=existing.id, stage=existing.stage)
                return JSONResponse(status_code=200, content=job_payload(existing))
            job.id = claimed

        depth = deps.queue.depth()
        if depth >= deps.config.max_queue_depth:
            return _retry_response("queue is at capacity", deps.config.eta_per_job_s)

        job.queue_position = depth + 1
        job.eta_s = round(max(0, depth) * deps.config.eta_per_job_s, 3)
        deps.store.create(job)
        if str(settings.get("execution_mode", "pipeline")).lower() == "stages":
            tasks = build_stage_tasks(job, settings, now=now)
        else:
            tasks = [Task(
                job_id=job.id,
                kind=TaskKind.PIPELINE,
                profile="cpu",
                status=TaskStatus.QUEUED,
                payload={
                    "job_id": job.id, "input_key": key,
                    "langs": langs, "settings": dict(settings),
                },
                created_at=now,
                updated_at=now,
                available_at=now,
            )]
        for task in tasks:
            deps.queue.enqueue(task)
        deps.store.append_event(JobEvent(
            job_id=job.id,
            type="queued",
            message="job queued",
            stage="queued",
            data={"queue_position": job.queue_position, "trace_id": trace(request)},
        ))
        log_event(_logger, "job_created", trace_id=trace(request), job_id=job.id,
                  stage=job.stage, status=job.status.value)
        return JSONResponse(status_code=201, content=job_payload(job))

    @app.get("/api/jobs")
    def list_jobs(
        request: Request,
        cursor: str | None = None,
        limit: int = Query(default=50, ge=1, le=100),
        auth: AuthContext = Depends(current_auth),
    ) -> dict[str, Any]:
        require_scope(auth, "jobs:read")
        jobs, next_cursor = deps.store.list(
            cursor, limit, tenant_id=auth.tenant_id, user_id=str(auth.user_id)
        )
        log_event(_logger, "jobs_listed", trace_id=trace(request), job_id="",
                  stage="list", count=len(jobs))
        return {"jobs": [job_payload(job) for job in jobs], "next_cursor": next_cursor}

    @app.get("/api/jobs/{job_id}")
    def get_job(
        request: Request,
        job_id: str,
        auth: AuthContext = Depends(current_auth),
    ) -> dict[str, Any]:
        require_scope(auth, "jobs:read")
        job = owned_job(job_id, auth)
        log_event(_logger, "job_read", trace_id=trace(request), job_id=job.id, stage=job.stage)
        return job_payload(job, refresh=True)

    @app.post("/api/jobs/{job_id}/cancel")
    def cancel_job(
        request: Request,
        job_id: str,
        auth: AuthContext = Depends(current_auth),
    ) -> dict[str, Any]:
        require_scope(auth, "jobs:write")
        job = owned_job(job_id, auth)
        if job.status in TERMINAL_STATUSES:
            return job_payload(job)
        job.cancellation_requested = True
        deps.store.update(job)
        deps.store.append_event(JobEvent(
            job_id=job.id, type="cancel_requested", message="cancellation requested",
            stage=job.stage, data={"trace_id": trace(request)},
        ))
        if can_transition(job.status, JobStatus.CANCELLED):
            job = deps.store.transition(job.id, JobStatus.CANCELLED, stage="cancelled")
        log_event(_logger, "job_cancelled", trace_id=trace(request), job_id=job.id,
                  stage=job.stage)
        return job_payload(job)

    @app.get("/api/jobs/{job_id}/events")
    def job_events(
        request: Request,
        job_id: str,
        auth: AuthContext = Depends(current_auth),
    ) -> Any:
        require_scope(auth, "jobs:read")
        job = owned_job(job_id, auth)
        events = deps.store.events(job.id)
        wants_stream = (
            request.query_params.get("stream", "").lower() in {"1", "true", "yes"}
            or "text/event-stream" in request.headers.get("accept", "")
        )
        if not wants_stream:
            return {"job_id": job.id, "events": [event.to_dict() for event in events]}

        timeout_s = min(60.0, max(1.0, float(request.query_params.get("timeout", "30"))))

        def stream() -> Any:
            seen = {event.id for event in events}
            for event in events:
                yield f"data: {json.dumps(event.to_dict(), default=str)}\n\n"
            deadline = time.monotonic() + timeout_s
            while time.monotonic() < deadline:
                time.sleep(0.2)
                current = deps.store.get(job.id)
                for event in deps.store.events(job.id):
                    if event.id not in seen:
                        seen.add(event.id)
                        yield f"data: {json.dumps(event.to_dict(), default=str)}\n\n"
                if current is None or current.status in TERMINAL_STATUSES:
                    break
            yield "event: end\ndata: {}\n\n"

        return StreamingResponse(stream(), media_type="text/event-stream")

    @app.get("/api/jobs/{job_id}/downloads")
    def job_downloads(
        request: Request,
        job_id: str,
        auth: AuthContext = Depends(current_auth),
    ) -> dict[str, Any]:
        require_scope(auth, "jobs:read")
        job = owned_job(job_id, auth)
        downloads: list[dict[str, Any]] = []
        for name, key in job.artifacts.items():
            validate_object_key(key)
            signed = deps.objects.presigned_download(key, expires_in=deps.config.download_url_ttl_s)
            downloads.append({"name": name, **signed})
        log_event(_logger, "downloads_signed", trace_id=trace(request), job_id=job.id,
                  stage=job.stage, count=len(downloads))
        return {"job_id": job.id, "downloads": downloads}

    return app
