"""Small single-host deployment entrypoints.

This wires the durable adapters selected for ``deploy/small``:

- RabbitMQ for runnable tasks, retries and DLQ
- Postgres for job records, events, idempotency and rate limits
- Cloudflare R2 through its S3-compatible API for artifacts (no Worker)

The pipeline code is unchanged. The default CLI and local ``--web`` path keep
using local adapters.
"""

from __future__ import annotations

import argparse
import logging
import os
import signal
import sys
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles

from .adapters import AuthContext
from .api import ServiceDeps, create_app
from .auth import OidcIntrospectionProvider
from .config import ServiceConfig, log_event
from .local import DevAuthProvider
from .postgres import PostgresJobStore, PostgresRateLimiter, PostgresTaskClock
from .r2 import R2ObjectStore
from .rabbitmq import RabbitMQJobQueue
from .worker import Worker

__all__ = [
    "api_main",
    "build_service_deps",
    "create_deployment_app",
    "main",
    "parse_api_keys",
    "worker_main",
]

_logger = logging.getLogger("bodhan_dub.service.small")
_DIST = Path(__file__).resolve().parents[2] / "frontend" / "dist"
_BUILD_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>Bodhan Dub</title>
<meta name="viewport" content="width=device-width,initial-scale=1"></head>
<body><main><h1>Bodhan Dub API is running</h1>
<p>Build the frontend with <code>npm ci &amp;&amp; npm run build</code> in
<code>frontend/</code>, or use the image built from <code>deploy/small</code>.</p>
<p>API docs are available at <a href="/docs">/docs</a>.</p>
</main></body></html>"""


def parse_api_keys(keys: Iterable[str] | str) -> dict[str, AuthContext]:
    """Parse ``key[:user[:tenant[:scope1|scope2]]]`` dev-key entries."""
    entries = [keys] if isinstance(keys, str) else list(keys)
    parsed: dict[str, AuthContext] = {}
    for raw in entries:
        entry = str(raw).strip()
        if not entry:
            continue
        parts = entry.split(":", 3)
        key = parts[0].strip()
        if not key:
            continue
        user = (parts[1].strip() if len(parts) > 1 and parts[1].strip() else key)
        tenant = (parts[2].strip() if len(parts) > 2 and parts[2].strip() else "default")
        scopes = frozenset(
            scope.strip()
            for scope in (parts[3].split("|") if len(parts) > 3 else [])
            if scope.strip()
        )
        parsed[key] = AuthContext(
            principal=user, tenant_id=tenant, user_id=user, scopes=scopes
        )
    return parsed


def build_service_deps(config: ServiceConfig | None = None) -> ServiceDeps:
    """Construct the small-deployment adapters from environment variables."""
    config = config or ServiceConfig.from_env()
    dsn = os.environ.get("POSTGRES_DSN", "")
    rabbitmq_url = os.environ.get("RABBITMQ_URL", "")
    if not dsn:
        raise RuntimeError("POSTGRES_DSN is required for the small deployment")
    if not rabbitmq_url:
        raise RuntimeError("RABBITMQ_URL is required for the small deployment")
    for name, value in (
        ("R2_ACCOUNT_ID", config.r2_account_id),
        ("R2_ACCESS_KEY_ID", config.r2_access_key_id),
        ("R2_SECRET_ACCESS_KEY", config.r2_secret_access_key),
        ("R2_BUCKET_NAME", config.r2_bucket_name),
    ):
        if not value:
            raise RuntimeError(f"{name} is required for direct R2 object storage")

    if config.oidc_introspection_url:
        auth: Any = OidcIntrospectionProvider(config)
    else:
        keys = parse_api_keys(config.api_keys)
        if not keys:
            raise RuntimeError(
                "configure OIDC_INTROSPECTION_URL or API_KEYS before exposing the API"
            )
        auth = DevAuthProvider(keys)

    store = PostgresJobStore(dsn)
    clock = PostgresTaskClock(dsn)
    queue = RabbitMQJobQueue(
        rabbitmq_url, max_attempts=config.worker_max_attempts, enqueue_clock=clock
    )
    objects = R2ObjectStore(
        r2_account_id=config.r2_account_id,
        r2_access_key_id=config.r2_access_key_id,
        r2_secret_access_key=config.r2_secret_access_key,
        r2_bucket_name=config.r2_bucket_name,
        r2_region=config.r2_region,
        r2_endpoint_url=config.r2_endpoint_url,
    )
    limiter = PostgresRateLimiter(
        dsn,
        capacity=int(os.environ.get("RATE_LIMIT_CAPACITY", "30")),
        refill_per_s=float(os.environ.get("RATE_LIMIT_REFILL_PER_S", "2")),
        daily_quota=config.daily_quota,
    )
    return ServiceDeps(
        store=store, queue=queue, objects=objects, auth=auth,
        limiter=limiter, config=config,
    )


def create_deployment_app(deps: ServiceDeps, config: ServiceConfig) -> FastAPI:
    """Build the production app with the React build and queue status route."""
    app = create_app(deps)

    def require_auth(request: Request) -> AuthContext:
        context = deps.auth.authenticate(dict(request.headers))
        if context is None:
            raise HTTPException(
                status_code=401, detail="unauthorized",
                headers={"WWW-Authenticate": "Bearer"},
            )
        return context

    @app.get("/", include_in_schema=False)
    def frontend() -> Any:
        index = _DIST / "index.html"
        if index.is_file():
            return FileResponse(index)
        return HTMLResponse(_BUILD_PAGE)

    assets = _DIST / "assets"
    if assets.is_dir():
        app.mount("/assets", StaticFiles(directory=assets), name="assets")

    @app.get("/api/queue")
    def queue_stats(request: Request) -> dict[str, Any]:
        require_auth(request)
        return deps.queue.stats().to_dict()

    return app


def api_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="bodhan-dub-api")
    parser.add_argument("--host", default=os.environ.get("API_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("API_PORT", "8000")))
    args = parser.parse_args(argv)

    import uvicorn

    config = ServiceConfig.from_env()
    deps = build_service_deps(config)
    log_event(_logger, "api_starting", host=args.host, port=args.port, mode="small")
    uvicorn.run(
        create_deployment_app(deps, config),
        host=args.host,
        port=args.port,
        log_level="info",
    )
    return 0


def worker_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="bodhan-dub-worker")
    parser.add_argument("--profile", choices=("cpu", "api"), required=True)
    parser.add_argument("--poll-s", type=float, default=0.5)
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args(argv)

    config = ServiceConfig.from_env()
    deps = build_service_deps(config)
    worker = Worker(
        deps.store, deps.queue, deps.objects, config, profile=args.profile
    )

    def handle_signal(signum: int, frame: Any) -> None:
        log_event(_logger, "worker_signal", signal=signum, profile=args.profile)
        worker.stop()

    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, handle_signal)

    try:
        if args.once:
            worker.run_once(args.profile)
        else:
            log_event(_logger, "worker_starting", profile=args.profile, mode="small")
            worker.run_forever(args.profile, poll_s=args.poll_s)
    finally:
        worker.stop()
        close = getattr(deps.queue, "close", None)
        if callable(close):
            close()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m bodhan_dub.service.small")
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("api", help="serve the FastAPI app")
    subparsers.add_parser("worker", help="run a profile worker")
    raw = list(argv if argv is not None else sys.argv[1:])
    if not raw:
        raw = ["api"]
    if raw[0] in {"api", "worker"}:
        command = raw.pop(0)
    else:
        parser.parse_args(raw)
        return 2
    if command == "api":
        return api_main(raw)
    return worker_main(raw)


if __name__ == "__main__":
    raise SystemExit(main())
