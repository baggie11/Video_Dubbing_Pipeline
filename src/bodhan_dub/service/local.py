"""Filesystem/in-memory adapters for development and deterministic tests.

These are intentionally simple and are not a production storage tier.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Mapping

from .adapters import (
    AuthContext,
    InvalidObjectKeyError,
    validate_identifier,
    validate_object_key,
)
from .models import (
    InvalidTransitionError,
    Job,
    JobEvent,
    JobStatus,
    QueueStats,
    Task,
    TaskStatus,
    can_transition,
)

__all__ = [
    "DevAuthProvider",
    "InMemoryRateLimiter",
    "LocalJobStore",
    "LocalObjectStore",
    "LocalQueue",
]


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = tempfile.NamedTemporaryFile(
        mode="wb", dir=path.parent, prefix=f".{path.name}.", suffix=".tmp", delete=False
    )
    temp_path = Path(handle.name)
    try:
        with handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
    finally:
        temp_path.unlink(missing_ok=True)


def _encode(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, default=str).encode("utf-8")


def _decode(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


class LocalObjectStore:
    """Object store rooted at a local directory (test/dev only)."""

    def __init__(self, root: Path | str) -> None:
        self.root = Path(root).expanduser().resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, key: str) -> Path:
        validate_object_key(key)
        candidate = (self.root / key).resolve()
        if not candidate.is_relative_to(self.root):
            raise InvalidObjectKeyError("object key escapes storage root")
        return candidate

    def presigned_upload(
        self, key: str, *, expires_in: int = 900, content_type: str | None = None
    ) -> dict[str, Any]:
        self._path(key)
        ttl = max(1, int(expires_in))
        return {
            "key": key,
            "url": f"local://upload/{key}?expires_in={ttl}",
            "method": "PUT",
            "headers": {"Content-Type": content_type} if content_type else {},
            "expires_in": ttl,
            "expires_at": round(time.time() + ttl, 3),
        }

    def presigned_download(self, key: str, *, expires_in: int = 300) -> dict[str, Any]:
        self._path(key)
        ttl = max(1, int(expires_in))
        return {
            "key": key,
            "url": f"local://download/{key}?expires_in={ttl}",
            "method": "GET",
            "headers": {},
            "expires_in": ttl,
            "expires_at": round(time.time() + ttl, 3),
        }

    def put(self, key: str, data: bytes, *, content_type: str | None = None) -> None:
        path = self._path(key)
        _atomic_write(path, bytes(data))

    def get(self, key: str) -> bytes:
        path = self._path(key)
        if not path.is_file():
            raise KeyError(key)
        return path.read_bytes()

    def delete(self, key: str) -> None:
        self._path(key).unlink(missing_ok=True)

    def head(self, key: str) -> dict[str, Any]:
        path = self._path(key)
        if not path.is_file():
            return {"exists": False, "size": 0, "etag": ""}
        stat = path.stat()
        etag = hashlib.sha256(f"{stat.st_size}:{stat.st_mtime_ns}".encode()).hexdigest()
        return {"exists": True, "size": stat.st_size, "etag": etag}

    def peek(self, key: str, *, n: int = 64) -> bytes:
        path = self._path(key)
        if not path.is_file():
            raise KeyError(key)
        with path.open("rb") as handle:
            return handle.read(max(1, int(n)))


class LocalJobStore:
    """Durable atomic JSON job records with cursor listing and events."""

    def __init__(self, root: Path | str) -> None:
        self.root = Path(root).expanduser().resolve()
        self.jobs_dir = self.root / "jobs"
        self.events_dir = self.root / "events"
        self.idempotency_dir = self.root / "idempotency"
        for directory in (self.jobs_dir, self.events_dir, self.idempotency_dir):
            directory.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()

    def _job_path(self, job_id: str) -> Path:
        return self.jobs_dir / f"{validate_identifier(job_id, 'job id')}.json"

    def create(self, job: Job) -> Job:
        with self._lock:
            now = time.time()
            if not job.created_at:
                job.created_at = now
            job.updated_at = now
            _atomic_write(self._job_path(job.id), _encode(job.to_dict()))
            self.append_event(JobEvent(
                job_id=job.id, type="created", message="job created", stage=job.stage,
            ))
        return job

    def get(self, job_id: str) -> Job | None:
        try:
            path = self._job_path(job_id)
        except ValueError:
            return None
        if not path.is_file():
            return None
        return Job.from_dict(_decode(path))

    def update(self, job: Job) -> Job:
        with self._lock:
            job.updated_at = time.time()
            _atomic_write(self._job_path(job.id), _encode(job.to_dict()))
        return job

    def transition(
        self,
        job_id: str,
        status: JobStatus,
        *,
        error: str | None = None,
        stage: str | None = None,
        progress: float | None = None,
    ) -> Job:
        with self._lock:
            job = self.get(job_id)
            if job is None:
                raise KeyError(job_id)
            target = status if isinstance(status, JobStatus) else JobStatus(str(status))
            if job.status != target and not can_transition(job.status, target):
                raise InvalidTransitionError(job.status, target)
            job.status = target
            if error is not None:
                job.error = error
            if stage is not None:
                job.stage = stage
            if progress is not None:
                job.progress = float(progress)
            job.updated_at = time.time()
            _atomic_write(self._job_path(job.id), _encode(job.to_dict()))
            self.append_event(JobEvent(
                job_id=job.id,
                type="transitioned",
                message=f"{job.status.value}",
                stage=job.stage,
                data={"status": job.status.value, "progress": job.progress},
            ))
        return job

    def list(
        self,
        cursor: str | None = None,
        limit: int = 50,
        *,
        user_id: str | None = None,
    ) -> tuple[list[Job], str | None]:
        with self._lock:
            jobs: list[Job] = []
            for path in self.jobs_dir.glob("*.json"):
                try:
                    job = Job.from_dict(_decode(path))
                except (OSError, ValueError):
                    continue
                if user_id is not None and job.user_id != user_id:
                    continue
                jobs.append(job)
            jobs.sort(key=lambda item: (item.created_at, item.id))
            if cursor:
                start = next(
                    (index + 1 for index, job in enumerate(jobs) if job.id == cursor), None
                )
                if start is None:
                    return [], None
                jobs = jobs[start:]
            page_size = max(1, min(100, int(limit)))
            page = jobs[:page_size]
            next_cursor = page[-1].id if len(jobs) > page_size else None
        return page, next_cursor

    def append_event(self, event: JobEvent) -> JobEvent:
        with self._lock:
            validate_identifier(event.job_id, "job id")
            if not event.id:
                event.id = uuid.uuid4().hex
            if not event.timestamp:
                event.timestamp = time.time()
            path = self.events_dir / f"{event.job_id}.jsonl"
            with path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(event.to_dict(), sort_keys=True, default=str) + "\n")
        return event

    def events(self, job_id: str) -> list[JobEvent]:
        try:
            path = self.events_dir / f"{validate_identifier(job_id, 'job id')}.jsonl"
        except ValueError:
            return []
        if not path.is_file():
            return []
        events: list[JobEvent] = []
        with self._lock:
            for line in path.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                try:
                    events.append(JobEvent.from_dict(json.loads(line)))
                except ValueError:
                    continue
        return events

    def claim_idempotent(self, scope: str, key: str, job_id: str) -> str:
        digest = hashlib.sha256(f"{scope}\x00{key}".encode("utf-8")).hexdigest()
        with self._lock:
            path = self.idempotency_dir / f"{digest}.json"
            if path.is_file():
                return str(_decode(path).get("job_id", job_id))
            validate_identifier(job_id, "job id")
            _atomic_write(path, _encode({"scope": scope, "key": key, "job_id": job_id}))
        return job_id


class LocalQueue:
    """Durable directory-based queue with leases, attempts, and a DLQ."""

    def __init__(
        self,
        root: Path | str,
        *,
        lease_s: float = 30.0,
        max_attempts: int = 3,
    ) -> None:
        self.root = Path(root).expanduser().resolve()
        self.queued_dir = self.root / "queued"
        self.dlq_dir = self.root / "dlq"
        self.queued_dir.mkdir(parents=True, exist_ok=True)
        self.dlq_dir.mkdir(parents=True, exist_ok=True)
        self.lease_s = max(0.1, float(lease_s))
        self.max_attempts = max(1, int(max_attempts))
        self._lock = threading.RLock()

    def _profile_dir(self, profile: str, *, dlq: bool = False) -> Path:
        name = validate_identifier(profile, "worker profile")
        base = self.dlq_dir if dlq else self.queued_dir
        path = base / name
        path.mkdir(parents=True, exist_ok=True)
        return path

    def _task_path(self, task: Task, *, dlq: bool = False) -> Path:
        task_id = validate_identifier(task.id, "task id")
        return self._profile_dir(task.profile, dlq=dlq) / f"{task_id}.json"

    @staticmethod
    def _load(path: Path) -> Task | None:
        try:
            return Task.from_dict(_decode(path))
        except (OSError, ValueError):
            return None

    def enqueue(self, task: Task) -> Task:
        with self._lock:
            task.status = TaskStatus.QUEUED
            task.updated_at = time.time()
            _atomic_write(self._task_path(task), _encode(task.to_dict()))
        return task

    def receive(
        self, profile: str, *, limit: int = 1, lease_s: float | None = None
    ) -> list[Task]:
        lease = self.lease_s if lease_s is None else max(0.1, float(lease_s))
        with self._lock:
            now = time.time()
            directory = self._profile_dir(profile)
            paths = sorted(directory.glob("*.json"), key=lambda path: path.name)
            received: list[Task] = []
            for path in paths:
                task = self._load(path)
                if task is None or task.profile != profile:
                    continue
                if task.available_at > now:
                    continue
                if task.status == TaskStatus.RUNNING and task.lease_until > now:
                    continue
                if task.attempts >= self.max_attempts:
                    self._move_to_dlq(path, task, "max attempts reached before ack")
                    continue
                task.status = TaskStatus.RUNNING
                task.attempts += 1
                task.lease_until = now + lease
                task.updated_at = now
                _atomic_write(path, _encode(task.to_dict()))
                received.append(task)
                if len(received) >= max(1, int(limit)):
                    break
        return received

    def ack(self, task: Task) -> None:
        with self._lock:
            self._task_path(task).unlink(missing_ok=True)

    def nack(self, task: Task, *, error: str | None = None) -> None:
        with self._lock:
            path = self._task_path(task)
            current = self._load(path)
            if current is None:
                return
            if current.attempts >= self.max_attempts:
                self._move_to_dlq(path, current, error or "max attempts reached")
                return
            current.status = TaskStatus.QUEUED
            current.error = error
            current.lease_until = 0.0
            current.available_at = time.time()
            current.updated_at = current.available_at
            _atomic_write(path, _encode(current.to_dict()))

    def delay(self, task: Task, *, delay_s: float = 0.2) -> None:
        """Keep a task queued but postpone its next receive attempt."""
        with self._lock:
            path = self._task_path(task)
            current = self._load(path)
            if current is None:
                return
            now = time.time()
            current.status = TaskStatus.QUEUED
            current.lease_until = 0.0
            current.available_at = now + max(0.0, float(delay_s))
            current.updated_at = now
            _atomic_write(path, _encode(current.to_dict()))

    def to_dlq(self, task: Task, *, error: str | None = None) -> None:
        with self._lock:
            path = self._task_path(task)
            current = self._load(path)
            if current is None:
                current = Task.from_dict(task.to_dict())
            self._move_to_dlq(path, current, error or "moved to DLQ")

    def _move_to_dlq(self, path: Path, task: Task, error: str) -> None:
        task.status = TaskStatus.FAILED
        task.error = error
        task.lease_until = 0.0
        task.updated_at = time.time()
        _atomic_write(self._task_path(task, dlq=True), _encode(task.to_dict()))
        path.unlink(missing_ok=True)

    def depth(self, profile: str | None = None) -> int:
        with self._lock:
            if profile is not None:
                return len(list(self._profile_dir(profile).glob("*.json")))
            return sum(len(list(path.glob("*.json"))) for path in self.queued_dir.iterdir()
                       if path.is_dir())

    def oldest_age(self, profile: str | None = None) -> float:
        with self._lock:
            now = time.time()
            oldest = now
            directories = (
                [self._profile_dir(profile)] if profile is not None
                else [path for path in self.queued_dir.iterdir() if path.is_dir()]
            )
            for directory in directories:
                for path in directory.glob("*.json"):
                    task = self._load(path)
                    if task is not None:
                        oldest = min(oldest, task.created_at)
            return max(0.0, round(now - oldest, 3)) if oldest < now else 0.0

    def dlq_depth(self) -> int:
        with self._lock:
            return sum(len(list(path.glob("*.json"))) for path in self.dlq_dir.iterdir()
                       if path.is_dir())

    def stats(self) -> QueueStats:
        with self._lock:
            return QueueStats(
                depth=self.depth(),
                oldest_age_s=self.oldest_age(),
                dlq_depth=self.dlq_depth(),
                in_flight=self._in_flight(),
            )

    def _in_flight(self) -> int:
        count = 0
        for directory in self.queued_dir.iterdir():
            if not directory.is_dir():
                continue
            for path in directory.glob("*.json"):
                task = self._load(path)
                if task is not None and task.status == TaskStatus.RUNNING:
                    count += 1
        return count


class InMemoryRateLimiter:
    """Per-principal token bucket with an optional rolling daily quota."""

    def __init__(
        self,
        capacity: int = 10,
        refill_per_s: float = 1.0,
        daily_quota: int | None = None,
    ) -> None:
        self.capacity = float(max(0, int(capacity)))
        self.refill_per_s = max(0.0, float(refill_per_s))
        self.daily_quota = daily_quota
        self._buckets: dict[str, dict[str, Any]] = {}
        self._lock = threading.Lock()

    def _bucket(self, principal: str) -> dict[str, Any]:
        bucket = self._buckets.get(principal)
        if bucket is None:
            bucket = {
                "tokens": self.capacity,
                "last": time.monotonic(),
                "day": "",
                "used": 0,
            }
            self._buckets[principal] = bucket
        return bucket

    def allow(self, principal: str, *, cost: int = 1) -> bool:
        amount = max(1, int(cost))
        with self._lock:
            bucket = self._bucket(principal)
            now = time.monotonic()
            elapsed = max(0.0, now - float(bucket["last"]))
            bucket["tokens"] = min(
                self.capacity, float(bucket["tokens"]) + elapsed * self.refill_per_s
            )
            bucket["last"] = now
            day = time.strftime("%Y-%m-%d", time.gmtime())
            if bucket["day"] != day:
                bucket["day"] = day
                bucket["used"] = 0
            if self.daily_quota is not None and int(bucket["used"]) + amount > self.daily_quota:
                return False
            if float(bucket["tokens"]) < amount:
                return False
            bucket["tokens"] = float(bucket["tokens"]) - amount
            bucket["used"] = int(bucket["used"]) + amount
            return True

    def retry_after(self, principal: str) -> float:
        with self._lock:
            bucket = self._bucket(principal)
            missing = max(0.0, 1.0 - float(bucket["tokens"]))
            if self.refill_per_s <= 0:
                return 3600.0
            return round(missing / self.refill_per_s, 3)


class DevAuthProvider:
    """Development auth provider using constant-time API key comparison.

    Bearer tokens and ``X-API-Key`` keep working for CLIs and tests. For the
    React UI, Basic credentials are also accepted when ``password`` is a
    configured key and ``username`` matches that key's user. This keeps the
    local ``--web`` path usable without a live identity provider.
    """

    def __init__(self, api_keys: Mapping[str, AuthContext | str] | None = None) -> None:
        self._keys = dict(api_keys or {})

    @staticmethod
    def _token(headers: Mapping[str, str]) -> str | None:
        raw = headers.get("authorization") or headers.get("Authorization") or ""
        if raw:
            parts = raw.split(" ", 1)
            if len(parts) == 2 and parts[0].lower() == "bearer":
                return parts[1].strip()
            return raw.strip()
        return headers.get("x-api-key") or headers.get("X-API-Key")

    @staticmethod
    def _basic(headers: Mapping[str, str]) -> tuple[str, str] | None:
        raw = headers.get("authorization") or headers.get("Authorization") or ""
        parts = raw.split(" ", 1)
        if len(parts) != 2 or parts[0].lower() != "basic":
            return None
        try:
            decoded = base64.b64decode(parts[1].strip(), validate=True).decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            return None
        username, separator, password = decoded.partition(":")
        if not separator or not username:
            return None
        return username, password

    def authenticate(self, headers: Mapping[str, str]) -> AuthContext | None:
        credentials = self._basic(headers)
        if credentials is not None:
            username, password = credentials
            for key, context in self._keys.items():
                if not hmac.compare_digest(password, key):
                    continue
                if not isinstance(context, AuthContext):
                    context = AuthContext(principal=str(context), user_id=str(context))
                return context if context.user_id == username else None
            return None

        token = self._token(headers)
        if not token:
            return None
        for key, context in self._keys.items():
            if hmac.compare_digest(token, key):
                if isinstance(context, AuthContext):
                    return context
                return AuthContext(principal=str(context), user_id=str(context))
        return None

    def __repr__(self) -> str:
        return f"DevAuthProvider(keys={len(self._keys)}, values=***)"
