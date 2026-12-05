"""Service configuration and structured, secret-safe logging."""

from __future__ import annotations

import json
import logging
import os
import tempfile
import time
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any

__all__ = ["ServiceConfig", "log_event"]


_SENSITIVE_KEYS = frozenset({
    "api_key", "api_keys", "authorization", "cf_shim_token", "token",
    "secret", "secrets", "password", "headers", "payload", "body",
    "oidc_client_secret", "b2_key_id", "b2_application_key",
})


def _redact(key: str, value: Any) -> Any:
    return "***" if key.lower() in _SENSITIVE_KEYS else value


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name, "")
    text = raw.strip().lower()
    if not text:
        return default
    return text in {"1", "true", "yes", "on"}


def log_event(logger: logging.Logger, event: str, **fields_: Any) -> None:
    """Emit a single JSON log line, redacting credential-shaped fields."""
    record = {
        "ts": round(time.time(), 3),
        "event": event,
        **{key: _redact(key, value) for key, value in fields_.items()},
    }
    try:
        message = json.dumps(record, default=str, sort_keys=True)
    except (TypeError, ValueError):
        message = json.dumps({"event": event, "log_encoding_error": True})
    logger.info(message)


@dataclass
class ServiceConfig:
    """Environment-driven service settings.

    Secret-bearing fields are excluded from ``repr`` and from ``redacted()``.
    """

    b2_region: str = ""
    b2_key_id: str = field(default="", repr=False)
    b2_application_key: str = field(default="", repr=False)
    b2_bucket_name: str = ""
    b2_endpoint_url: str = ""
    cf_shim_url: str = ""
    cf_shim_token: str = field(default="", repr=False)
    oidc_introspection_url: str = ""
    oidc_audience: str = ""
    oidc_issuer: str = ""
    oidc_client_id: str = ""
    oidc_client_secret: str = field(default="", repr=False)
    oidc_scopes_required: tuple[str, ...] = field(default_factory=tuple)
    oidc_cache_ttl_s: float = 60.0
    oidc_clock_skew_s: float = 30.0
    oidc_user_claim: str = "sub"
    basic_auth_enabled: bool = False
    api_keys: tuple[str, ...] = field(default_factory=tuple, repr=False)
    max_queue_depth: int = 100
    per_user_concurrency: int = 2
    daily_quota: int = 100
    max_upload_bytes: int = 2 * 1024**3
    max_duration_s: float = 3 * 3600.0
    min_duration_s: float = 0.1
    temp_root: Path = field(
        default_factory=lambda: Path(tempfile.gettempdir()) / "bodhan_dub_service"
    )
    temp_max_bytes: int = 2 * 1024**3
    worker_max_attempts: int = 3
    shim_timeout_s: float = 10.0
    request_timeout_s: float = 15.0
    upload_url_ttl_s: int = 900
    download_url_ttl_s: int = 300
    lease_s: float = 60.0
    shutdown_deadline_s: float = 30.0
    eta_per_job_s: float = 60.0
    default_model_version: str = "v1"
    keep_temp: bool = False

    def __post_init__(self) -> None:
        self.temp_root = Path(self.temp_root).expanduser().resolve()
        self.temp_root.mkdir(parents=True, exist_ok=True)
        self.max_queue_depth = max(1, int(self.max_queue_depth))
        self.per_user_concurrency = max(1, int(self.per_user_concurrency))
        self.daily_quota = max(1, int(self.daily_quota))
        self.max_upload_bytes = max(1, int(self.max_upload_bytes))
        self.max_duration_s = max(0.1, float(self.max_duration_s))
        self.min_duration_s = max(0.0, float(self.min_duration_s))
        self.temp_max_bytes = max(1024, int(self.temp_max_bytes))
        self.worker_max_attempts = max(1, int(self.worker_max_attempts))
        self.shim_timeout_s = max(0.1, float(self.shim_timeout_s))
        self.oidc_cache_ttl_s = max(0.0, float(self.oidc_cache_ttl_s))
        self.oidc_clock_skew_s = max(0.0, float(self.oidc_clock_skew_s))
        self.upload_url_ttl_s = max(30, int(self.upload_url_ttl_s))
        self.download_url_ttl_s = max(30, int(self.download_url_ttl_s))
        self.lease_s = max(1.0, float(self.lease_s))
        self.shutdown_deadline_s = max(0.0, float(self.shutdown_deadline_s))
        self.eta_per_job_s = max(0.0, float(self.eta_per_job_s))

    def redacted(self) -> dict[str, Any]:
        """Return a JSON-safe copy safe for logs and diagnostics."""
        result: dict[str, Any] = {}
        for item in fields(self):
            value = getattr(self, item.name)
            if isinstance(value, Path):
                value = str(value)
            result[item.name] = _redact(item.name, value)
        return result

    @classmethod
    def from_env(cls) -> ServiceConfig:
        """Build configuration from process environment variables."""
        raw_keys = os.environ.get("API_KEYS", "")
        api_keys = tuple(key.strip() for key in raw_keys.split(",") if key.strip())
        raw_scopes = os.environ.get("OIDC_SCOPES_REQUIRED", "")
        required_scopes = tuple(scope.strip() for scope in raw_scopes.split(",") if scope.strip())
        return cls(
            b2_region=os.environ.get("B2_REGION", ""),
            b2_key_id=os.environ.get("B2_KEY_ID", ""),
            b2_application_key=os.environ.get("B2_APPLICATION_KEY", ""),
            b2_bucket_name=os.environ.get("B2_BUCKET_NAME", ""),
            b2_endpoint_url=os.environ.get("B2_ENDPOINT_URL", ""),
            cf_shim_url=os.environ.get("CF_SHIM_URL", ""),
            cf_shim_token=os.environ.get("CF_SHIM_TOKEN", ""),
            oidc_introspection_url=os.environ.get("OIDC_INTROSPECTION_URL", ""),
            oidc_audience=os.environ.get("OIDC_AUDIENCE", ""),
            oidc_issuer=os.environ.get("OIDC_ISSUER", ""),
            oidc_client_id=os.environ.get("OIDC_CLIENT_ID", ""),
            oidc_client_secret=os.environ.get("OIDC_CLIENT_SECRET", ""),
            oidc_scopes_required=required_scopes,
            oidc_cache_ttl_s=float(os.environ.get("OIDC_CACHE_TTL_S", "60")),
            oidc_clock_skew_s=float(os.environ.get("OIDC_CLOCK_SKEW_S", "30")),
            basic_auth_enabled=_env_bool("BASIC_AUTH_ENABLED"),
            oidc_user_claim=os.environ.get("OIDC_USER_CLAIM", "sub"),
            api_keys=api_keys,
            max_queue_depth=int(os.environ.get("MAX_QUEUE_DEPTH", "100")),
            per_user_concurrency=int(os.environ.get("PER_USER_CONCURRENCY", "2")),
            daily_quota=int(os.environ.get("DAILY_QUOTA", "100")),
            max_upload_bytes=int(os.environ.get("MAX_UPLOAD_BYTES", str(2 * 1024**3))),
            max_duration_s=float(os.environ.get("MAX_DURATION_S", str(3 * 3600))),
            min_duration_s=float(os.environ.get("MIN_DURATION_S", "0.1")),
            temp_root=Path(os.environ.get("TEMP_ROOT", tempfile.gettempdir()))
            / "bodhan_dub_service",
            temp_max_bytes=int(os.environ.get("TEMP_MAX_BYTES", str(2 * 1024**3))),
            worker_max_attempts=int(os.environ.get("WORKER_MAX_ATTEMPTS", "3")),
            shutdown_deadline_s=float(os.environ.get("SHUTDOWN_DEADLINE_S", "30")),
        )
