"""Domain models and job state machine for the Phase 2 service."""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field, fields
from enum import Enum
from typing import Any

__all__ = [
    "ALLOWED_TRANSITIONS",
    "Job",
    "JobEvent",
    "JobStatus",
    "QueueStats",
    "Task",
    "TaskKind",
    "TaskStatus",
    "InvalidTransitionError",
    "can_transition",
]


class JobStatus(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    PARTIAL = "partial"
    WARNED = "warned"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


class TaskStatus(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


class TaskKind(str, Enum):
    SOURCE_PREP = "source_prep"
    SOURCE_ASR = "source_asr"
    TRANSLATE = "translate"
    TTS = "tts"
    MUX = "mux"
    FINALIZE = "finalize"
    LANGUAGE = "language"
    PIPELINE = "pipeline"


ALLOWED_TRANSITIONS: dict[JobStatus, frozenset[JobStatus]] = {
    JobStatus.QUEUED: frozenset({
        JobStatus.RUNNING, JobStatus.FAILED, JobStatus.CANCELLED, JobStatus.WARNED,
    }),
    JobStatus.RUNNING: frozenset({
        JobStatus.PARTIAL,
        JobStatus.SUCCEEDED,
        JobStatus.WARNED,
        JobStatus.FAILED,
        JobStatus.CANCELLED,
    }),
    JobStatus.PARTIAL: frozenset({
        JobStatus.RUNNING,
        JobStatus.SUCCEEDED,
        JobStatus.WARNED,
        JobStatus.FAILED,
        JobStatus.CANCELLED,
    }),
    JobStatus.SUCCEEDED: frozenset(),
    JobStatus.WARNED: frozenset(),
    JobStatus.FAILED: frozenset(),
    JobStatus.CANCELLED: frozenset(),
}

TERMINAL_STATUSES = frozenset(
    status for status, targets in ALLOWED_TRANSITIONS.items() if not targets
)


class InvalidTransitionError(ValueError):
    """Raised when a job attempts an illegal status change."""

    def __init__(self, current: JobStatus, target: JobStatus) -> None:
        self.current = current
        self.target = target
        super().__init__(f"invalid job transition: {current.value} -> {target.value}")


def can_transition(current: JobStatus, target: JobStatus) -> bool:
    """Return whether *current* may legally move to *target*."""
    try:
        current_enum = current if isinstance(current, JobStatus) else JobStatus(str(current))
        target_enum = target if isinstance(target, JobStatus) else JobStatus(str(target))
    except ValueError:
        return False
    return target_enum in ALLOWED_TRANSITIONS.get(current_enum, frozenset())


def _enum_value(value: Any) -> Any:
    return value.value if isinstance(value, Enum) else value


def _coerce_enum(value: Any, enum_type: type[Enum], default: Any) -> Any:
    if value is None or value == "":
        return default
    if isinstance(value, enum_type):
        return value
    try:
        return enum_type(str(value))
    except ValueError:
        return default


@dataclass
class Job:
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    tenant_id: str = "default"
    user_id: str = "default"
    content_hash: str = ""
    config_hash: str = ""
    model_version: str = ""
    status: JobStatus = JobStatus.QUEUED
    stage: str = "queued"
    progress: float = 0.0
    queue_position: int | None = None
    eta_s: float | None = None
    attempts: int = 0
    error: str | None = None
    artifacts: dict[str, str] = field(default_factory=dict)
    cancellation_requested: bool = False
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    input_key: str = ""
    langs: list[str] = field(default_factory=list)
    settings: dict[str, Any] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {item.name: getattr(self, item.name) for item in fields(self)}
        data["status"] = _enum_value(self.status)
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Job:
        allowed = {item.name for item in fields(cls)}
        values = {key: value for key, value in data.items() if key in allowed}
        values["status"] = _coerce_enum(data.get("status"), JobStatus, JobStatus.QUEUED)
        values["langs"] = list(values.get("langs") or [])
        values["artifacts"] = dict(values.get("artifacts") or {})
        values["settings"] = dict(values.get("settings") or {})
        values["metadata"] = dict(values.get("metadata") or {})
        values["attempts"] = int(values.get("attempts") or 0)
        values["progress"] = float(values.get("progress") or 0.0)
        values["cancellation_requested"] = bool(values.get("cancellation_requested"))
        return cls(**values)


@dataclass
class Task:
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    job_id: str = ""
    kind: TaskKind = TaskKind.PIPELINE
    profile: str = "cpu"
    status: TaskStatus = TaskStatus.QUEUED
    attempts: int = 0
    depends_on: list[str] = field(default_factory=list)
    payload: dict[str, Any] = field(default_factory=dict)
    error: str | None = None
    result: dict[str, Any] = field(default_factory=dict)
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    available_at: float = field(default_factory=time.time)
    lease_until: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {item.name: getattr(self, item.name) for item in fields(self)}
        data["kind"] = _enum_value(self.kind)
        data["status"] = _enum_value(self.status)
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Task:
        allowed = {item.name for item in fields(cls)}
        values = {key: value for key, value in data.items() if key in allowed}
        values["kind"] = _coerce_enum(data.get("kind"), TaskKind, TaskKind.PIPELINE)
        values["status"] = _coerce_enum(data.get("status"), TaskStatus, TaskStatus.QUEUED)
        values["depends_on"] = [str(item) for item in values.get("depends_on") or []]
        values["payload"] = dict(values.get("payload") or {})
        values["result"] = dict(values.get("result") or {})
        values["attempts"] = int(values.get("attempts") or 0)
        return cls(**values)


@dataclass
class JobEvent:
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    job_id: str = ""
    type: str = "info"
    message: str = ""
    stage: str = ""
    timestamp: float = field(default_factory=time.time)
    data: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {item.name: getattr(self, item.name) for item in fields(self)}
        data["data"] = dict(self.data)
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> JobEvent:
        allowed = {item.name for item in fields(cls)}
        values = {key: value for key, value in data.items() if key in allowed}
        values["data"] = dict(values.get("data") or {})
        return cls(**values)


@dataclass
class QueueStats:
    depth: int = 0
    oldest_age_s: float = 0.0
    dlq_depth: int = 0
    in_flight: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "depth": self.depth,
            "oldest_age_s": self.oldest_age_s,
            "dlq_depth": self.dlq_depth,
            "in_flight": self.in_flight,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> QueueStats:
        allowed = {item.name for item in fields(cls)}
        return cls(**{key: value for key, value in data.items() if key in allowed})
