"""Small single-host deployment entrypoints.

This wires the durable adapters selected for ``deploy/small``:

- RabbitMQ for runnable tasks, retries and DLQ
- Postgres for job records, events, idempotency and rate limits
- Backblaze B2 through its S3-compatible API for artifacts (no Worker)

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
from .auth import BasicAuthProvider, OidcIntrospectionProvider
from .config import ServiceConfig, log_event
from .local import DevAuthProvider
from .postgres import (
    PostgresJobStore,
    PostgresRateLimiter,
    PostgresTaskClock,
    PostgresUserStore,
)
from .b2 import B2ObjectStore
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


def _split_api_key_entry(entry: str) -> tuple[list[str], str]:
    """Split ``key:user[:legacy-tenant]:scope`` while preserving scope colons.

    Scopes look like ``jobs:read`` and can be joined with ``|``. Splitting the
    whole entry on ``:`` would cut them apart, so take the last two colon
    segments as the first scope and keep an optional third field (the removed
    tenant) out of the identity.
    """
    head, separator, tail = entry.partition("|")
    segments = [segment.strip() for segment in head.split(":")]
    if separator:
        if len(segments) >= 4:
            return segments[:-2], f"{segments[-2]}:{segments[-1]}|{tail}"
        return segments, ""
    if len(segments) >= 4:
        return segments[:-2], f"{segments[-2]}:{segments[-1]}"
    return segments, ""


def parse_api_keys(keys: Iterable[str] | str) -> dict[str, AuthContext]:
    """Parse ``key[:user[:scope1|scope2]]`` dev-key entries.

    The old ``key:user:tenant:scopes`` form is still accepted; the tenant field
    is ignored because jobs are owned by ``user_id`` only.
    """
    entries = [keys] if isinstance(keys, str) else list(keys)
    parsed: dict[str, AuthContext] = {}
    for raw in entries:
        entry = str(raw).strip()
        if not entry:
            continue
        parts, raw_scopes = _split_api_key_entry(entry)
        key = parts[0] if parts else ""
        if not key:
            continue
        user = parts[1] if len(parts) > 1 and parts[1] else key
        scopes = frozenset(scope.strip() for scope in raw_scopes.split("|") if scope.strip())
        parsed[key] = AuthContext(principal=user, user_id=user, scopes=scopes)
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
        ("B2_REGION", config.b2_region),
        ("B2_KEY_ID", config.b2_key_id),
        ("B2_APPLICATION_KEY", config.b2_application_key),
        ("B2_BUCKET_NAME", config.b2_bucket_name),
    ):
        if not value:
            raise RuntimeError(f"{name} is required for direct B2 object storage")

    if config.basic_auth_enabled:
        auth: Any = BasicAuthProvider(PostgresUserStore(dsn))
    elif config.oidc_introspection_url:
        auth = OidcIntrospectionProvider(config)
    else:
        keys = parse_api_keys(config.api_keys)
        if not keys:
            raise RuntimeError(
                "configure BASIC_AUTH_ENABLED, OIDC_INTROSPECTION_URL or API_KEYS "
                "before exposing the API"
            )
        auth = DevAuthProvider(keys)

    store = PostgresJobStore(dsn)
    clock = PostgresTaskClock(dsn)
    queue = RabbitMQJobQueue(
        rabbitmq_url, max_attempts=config.worker_max_attempts, enqueue_clock=clock
    )
    objects = B2ObjectStore(
        b2_region=config.b2_region,
        b2_key_id=config.b2_key_id,
        b2_application_key=config.b2_application_key,
        b2_bucket_name=config.b2_bucket_name,
        b2_endpoint_url=config.b2_endpoint_url,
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
                status_code=401,
                detail="unauthorized",
                headers={"WWW-Authenticate": getattr(deps.auth, "challenge", "Bearer")},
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
