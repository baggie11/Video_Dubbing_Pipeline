"""Backward-compatible ``--web`` entry point backed by the durable service.

The inline HTML job board was removed. This module now assembles local dev
adapters, starts a worker, and serves the separate React/Vite build from
``frontend/dist``. The production deployment swaps in Cloudflare adapters
without changing this entry point.
"""

from __future__ import annotations

import argparse
import logging
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from .service.adapters import AuthContext, validate_object_key
from .service.api import ServiceDeps, create_app
from .service.config import ServiceConfig, log_event
from .service.local import (
    DevAuthProvider,
    InMemoryRateLimiter,
    LocalJobStore,
    LocalObjectStore,
    LocalQueue,
)
from .service.models import TaskKind
from .service.worker import Handler, Worker

__all__ = ["FRONTEND_DIST", "WEB_ROOT", "app", "create_local_app", "main"]

_logger = logging.getLogger("bodhan_dub.webui")
WEB_ROOT = Path("web_outputs")
FRONTEND_DIST = Path(__file__).resolve().parents[2] / "frontend" / "dist"
DEV_TOKEN = "local-dev-key"
_BUILD_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>Bodhan Dub</title>
<meta name="viewport" content="width=device-width,initial-scale=1"></head>
<body><main><h1>Bodhan Dub API is running</h1>
<p>The React frontend has not been built yet. From the project root run:</p>
<pre>cd frontend &amp;&amp; npm install &amp;&amp; npm run build</pre>
<p>Then reload this page. API docs are available at <a href="/docs">/docs</a>.</p>
</main></body></html>"""


def _require_auth(deps: ServiceDeps, request: Request) -> AuthContext:
    context = deps.auth.authenticate(dict(request.headers))
    if context is None:
        raise ValueError("unauthorized")
    return context


def create_local_app(
    root: Path | str = WEB_ROOT,
    *,
    config: ServiceConfig | None = None,
    handler: Handler | None = None,
    auth: DevAuthProvider | None = None,
    start_worker: bool = True,
) -> FastAPI:
    """Build the local development app with durable adapters and a worker."""
    base = Path(root).expanduser().resolve()
    base.mkdir(parents=True, exist_ok=True)
    config = config or ServiceConfig(temp_root=base / "tmp")
    deps = ServiceDeps(
        store=LocalJobStore(base / "state"),
        queue=LocalQueue(
            base / "queue", lease_s=config.lease_s, max_attempts=config.worker_max_attempts
        ),
        objects=LocalObjectStore(base / "objects"),
        auth=auth or DevAuthProvider({DEV_TOKEN: AuthContext(principal=DEV_TOKEN)}),
        limiter=InMemoryRateLimiter(
            capacity=30, refill_per_s=2.0, daily_quota=config.daily_quota
        ),
        config=config,
    )
    handlers = {TaskKind.PIPELINE: handler} if handler is not None else None
    worker = Worker(
        deps.store, deps.queue, deps.objects, config,
        handlers=handlers, profile="cpu",
    )

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        thread: threading.Thread | None = None
        if start_worker:
            thread = threading.Thread(
                target=worker.run_forever,
                kwargs={"profile": "cpu", "poll_s": 0.02},
                name="bodhan-dub-worker",
                daemon=True,
            )
            thread.start()
            application.state.worker_thread = thread
        try:
            yield
        finally:
            worker.stop()
            if thread is not None:
                thread.join(timeout=config.shutdown_deadline_s + 1)

    app = create_app(deps, lifespan=lifespan)
    app.state.worker = worker
    app.state.service = deps

    @app.get("/", include_in_schema=False)
    def frontend() -> Any:
        index = FRONTEND_DIST / "index.html"
        if index.is_file():
            return FileResponse(index)
        return HTMLResponse(_BUILD_PAGE)

    assets = FRONTEND_DIST / "assets"
    if assets.is_dir():
        app.mount("/assets", StaticFiles(directory=assets), name="assets")

    @app.put("/local-upload/{key:path}", include_in_schema=False)
    async def local_upload(key: str, request: Request) -> JSONResponse:
        try:
            validate_object_key(key)
            _require_auth(deps, request)
        except ValueError as exc:
            return JSONResponse(
                {"detail": str(exc)}, status_code=401 if str(exc) == "unauthorized" else 400
            )
        body = await request.body()
        if len(body) > config.max_upload_bytes:
            return JSONResponse({"detail": "upload exceeds size limit"}, status_code=413)
        deps.objects.put(key, bytes(body), content_type=request.headers.get("content-type"))
        log_event(_logger, "local_upload", trace_id=request.headers.get("x-request-id", ""),
                  object_key=key, size=len(body))
        return JSONResponse({"object_key": key, "size": len(body)})

    @app.get("/local-object/{key:path}", include_in_schema=False)
    def local_object(key: str, request: Request) -> Any:
        try:
            validate_object_key(key)
            _require_auth(deps, request)
        except ValueError as exc:
            return JSONResponse(
                {"detail": str(exc)}, status_code=401 if str(exc) == "unauthorized" else 400
            )
        try:
            payload = deps.objects.get(key)
        except KeyError:
            return JSONResponse({"detail": "object not found"}, status_code=404)
        head = deps.objects.head(key)
        content_type = str(head.get("content_type") or "application/octet-stream").split(";", 1)[0]
        return Response(content=payload, media_type=content_type)

    @app.get("/api/queue")
    def queue_stats(request: Request) -> dict[str, Any]:
        _require_auth(deps, request)
        return deps.queue.stats().to_dict()

    return app


app = create_local_app()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m bodhan_dub.webui")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args(argv)
    import uvicorn

    uvicorn.run(app, host=args.host, port=args.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
