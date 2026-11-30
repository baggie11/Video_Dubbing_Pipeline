"""Cloud-agnostic boundaries used by the service layer.

Implementations must be replaceable without changing API or worker code. The
direct R2 adapter uses Cloudflare's S3-compatible API; the Cloudflare shim
adapter remains a reference implementation. Local adapters are for tests and
development only.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Mapping, Protocol, runtime_checkable

from .models import Job, JobEvent, QueueStats, Task

__all__ = [
    "AuthContext",
    "AuthProvider",
    "InvalidObjectKeyError",
    "JobQueue",
    "JobStore",
    "ObjectStore",
    "RateLimiter",
    "validate_object_key",
]


class InvalidObjectKeyError(ValueError):
    """Raised for unsafe or malformed object keys."""


_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/\-=]*$")
_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")


def validate_object_key(key: str) -> str:
    """Validate a relative object key and reject traversal/absolute paths."""
    if not isinstance(key, str) or not key or len(key) > 1024:
        raise InvalidObjectKeyError("object key must be a non-empty string of at most 1024 chars")
    if "\x00" in key or "\\" in key:
        raise InvalidObjectKeyError("object key contains forbidden characters")
    if key.startswith("/") or re.match(r"^[A-Za-z]:", key):
        raise InvalidObjectKeyError("object key must be relative")
    parts = key.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise InvalidObjectKeyError("object key contains an empty or traversal segment")
    if not _KEY_RE.match(key):
        raise InvalidObjectKeyError("object key contains unsupported characters")
    return key


def validate_identifier(value: str, label: str = "identifier") -> str:
    """Validate an opaque id used in filesystem or shim paths."""
    if not isinstance(value, str) or not _ID_RE.match(value):
        raise ValueError(f"invalid {label}")
    return value


@runtime_checkable
class ObjectStore(Protocol):
    """Blob storage with presigned URLs and direct CRUD helpers."""

    def presigned_upload(
        self, key: str, *, expires_in: int = 900, content_type: str | None = None
    ) -> dict[str, Any]:
        """Return ``{"key", "url", "method", "headers", "expires_in"}``."""
        ...

    def presigned_download(self, key: str, *, expires_in: int = 300) -> dict[str, Any]:
        """Return a short-lived download descriptor for *key*."""
        ...

    def put(self, key: str, data: bytes, *, content_type: str | None = None) -> None:
        """Atomically replace the object at *key*."""
        ...

    def get(self, key: str) -> bytes:
        """Return object bytes; raise ``KeyError`` when absent."""
        ...

    def delete(self, key: str) -> None:
        """Delete *key* if present."""
        ...

    def head(self, key: str) -> dict[str, Any]:
        """Return ``{"exists", "size", "etag"}`` without downloading the body."""
        ...

    def peek(self, key: str, *, n: int = 64) -> bytes:
        """Return a leading byte sample for MIME sniffing without a full read."""
        ...


@runtime_checkable
class JobStore(Protocol):
    """Durable job records, events, and idempotency claims."""

    def create(self, job: Job) -> Job: ...

    def get(self, job_id: str) -> Job | None: ...

    def update(self, job: Job) -> Job: ...

    def transition(
        self,
        job_id: str,
        status: Any,
        *,
        error: str | None = None,
        stage: str | None = None,
        progress: float | None = None,
    ) -> Job: ...

    def list(
        self,
        cursor: str | None = None,
        limit: int = 50,
        *,
        tenant_id: str | None = None,
        user_id: str | None = None,
    ) -> tuple[list[Job], str | None]: ...

    def append_event(self, event: JobEvent) -> JobEvent: ...

    def events(self, job_id: str) -> list[JobEvent]: ...

    def claim_idempotent(self, scope: str, key: str, job_id: str) -> str:
        """Return the job id already claimed for *scope/key*, or *job_id* if new."""
        ...


@runtime_checkable
class JobQueue(Protocol):
    """At-least-once task queue with leases, attempts and a dead-letter queue."""

    def enqueue(self, task: Task) -> Task: ...

    def receive(
        self, profile: str, *, limit: int = 1, lease_s: float = 30.0
    ) -> list[Task]: ...

    def ack(self, task: Task) -> None: ...

    def nack(self, task: Task, *, error: str | None = None) -> None: ...

    def to_dlq(self, task: Task, *, error: str | None = None) -> None: ...

    def depth(self, profile: str | None = None) -> int: ...

    def oldest_age(self, profile: str | None = None) -> float: ...

    def dlq_depth(self) -> int: ...

    def stats(self) -> QueueStats: ...


@runtime_checkable
class RateLimiter(Protocol):
    """Per-principal admission limiter."""

    def allow(self, principal: str, *, cost: int = 1) -> bool: ...

    def retry_after(self, principal: str) -> float: ...


@dataclass(frozen=True)
class AuthContext:
    principal: str
    tenant_id: str = "default"
    user_id: str | None = None
    scopes: frozenset[str] = field(default_factory=frozenset)

    def __post_init__(self) -> None:
        if not self.user_id:
            object.__setattr__(self, "user_id", self.principal)


@runtime_checkable
class AuthProvider(Protocol):
    """Authenticate request headers into a tenant-scoped identity."""

    def authenticate(self, headers: Mapping[str, str]) -> AuthContext | None: ...


__all__.extend(["QueueStats", "Task", "Job", "JobEvent"])
