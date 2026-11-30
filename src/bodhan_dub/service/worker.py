"""Worker with profile-based polling, leases, cancellation and a DLQ."""

from __future__ import annotations

import logging
import mimetypes
import shutil
import tempfile
import threading
import time
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any, Callable

from bodhan_dub import pipeline as pipeline_module
from bodhan_dub.config import Settings

from .adapters import (
    JobQueue,
    JobStore,
    ObjectStore,
    validate_object_key,
)
from .config import ServiceConfig, log_event
from .validation import validate_probe
from .models import (
    TERMINAL_STATUSES,
    Job,
    JobEvent,
    JobStatus,
    Task,
    TaskKind,
    can_transition,
)
from .stages import (
    finalize_handler,
    language_handler,
    source_asr_handler,
    source_prep_handler,
)

__all__ = ["HandlerContext", "Worker", "pipeline_handler"]

_logger = logging.getLogger("bodhan_dub.service.worker")
_pipeline_logger = logging.getLogger("bodhan_dub.service.pipeline")

Handler = Callable[["HandlerContext"], dict[str, Any] | None]


class CancelledError(RuntimeError):
    """Raised at a unit boundary when cancellation was requested."""


class TempBudgetExceeded(RuntimeError):
    """Raised when a job would exceed the temporary disk budget."""


@dataclass
class HandlerContext:
    job: Job
    task: Task
    objects: ObjectStore
    store: JobStore
    config: ServiceConfig
    temp_dir: Path
    checkpoint: Callable[[], None]
    log: Callable[..., None]

    def mark_degraded(self, name: str, detail: str = "") -> None:
        entries = self.job.metadata.setdefault("degraded", [])
        entries.append({"name": name, "detail": detail, "at": round(time.time(), 3)})


class Worker:
    """Poll one profile, drive tasks through handlers, and ack/nack durable work."""

    PROFILES = frozenset({"cpu", "api"})

    def __init__(
        self,
        store: JobStore,
        queue: JobQueue,
        objects: ObjectStore,
        config: ServiceConfig,
        *,
        handlers: dict[Any, Handler] | None = None,
        profile: str = "cpu",
        max_attempts: int | None = None,
        shutdown_deadline_s: float | None = None,
    ) -> None:
        self.store = store
        self.queue = queue
        self.objects = objects
        self.config = config
        self.profile = profile if profile in self.PROFILES else "cpu"
        self.max_attempts = max(1, int(max_attempts or config.worker_max_attempts))
        self.shutdown_deadline_s = float(
            shutdown_deadline_s if shutdown_deadline_s is not None
            else config.shutdown_deadline_s
        )
        self.handlers: dict[str, Handler] = {}
        self.register(TaskKind.PIPELINE, pipeline_handler)
        self.register(TaskKind.SOURCE_PREP, source_prep_handler)
        self.register(TaskKind.SOURCE_ASR, source_asr_handler)
        self.register(TaskKind.LANGUAGE, language_handler)
        self.register(TaskKind.FINALIZE, finalize_handler)
        for key, handler in (handlers or {}).items():
            self.register(key, handler)
        self._stop = threading.Event()
        self._active = 0
        self._lock = threading.Lock()

    def register(self, kind: Any, handler: Handler) -> None:
        key = kind.value if isinstance(kind, TaskKind) else str(kind).lower()
        self.handlers[key] = handler

    def stop(self, *, deadline_s: float | None = None) -> bool:
        """Signal shutdown and wait up to the graceful deadline for active work."""
        self._stop.set()
        deadline = time.monotonic() + (
            self.shutdown_deadline_s if deadline_s is None else max(0.0, float(deadline_s))
        )
        while True:
            with self._lock:
                active = self._active
            if active == 0 or time.monotonic() >= deadline:
                break
            time.sleep(0.01)
        if active:
            log_event(_logger, "shutdown_deadline_exceeded", job_id="", stage="shutdown",
                      active_tasks=active)
        self.sweep_temp_dirs()
        return active == 0

    def run_forever(self, profile: str | None = None, *, poll_s: float = 0.5) -> None:
        """Poll until :meth:`stop` is called; useful with a signal handler."""
        selected = profile or self.profile
        if selected not in self.PROFILES:
            raise ValueError(f"unknown worker profile: {selected}")
        while not self._stop.is_set():
            processed = self.run_once(selected)
            if processed == 0:
                self._stop.wait(max(0.01, float(poll_s)))

    def run_once(self, profile: str | None = None) -> int:
        """Receive and process at most one task from *profile*."""
        selected = profile or self.profile
        if selected not in self.PROFILES:
            raise ValueError(f"unknown worker profile: {selected}")
        tasks = self.queue.receive(
            selected, limit=1, lease_s=self.config.lease_s
        )
        for task in tasks:
            with self._lock:
                self._active += 1
            try:
                self._process(task)
            finally:
                with self._lock:
                    self._active -= 1
        return len(tasks)

    def check_cancellation(self, job_id: str) -> None:
        """Raise :class:`CancelledError` if the job has been cancelled."""
        job = self.store.get(job_id)
        if job is not None and (
            job.cancellation_requested or job.status == JobStatus.CANCELLED
        ):
            raise CancelledError(job_id)

    @staticmethod
    def _dependencies_ready(task: Task, job: Job) -> bool:
        """Return whether every prerequisite task has completed successfully."""
        completed = set(job.metadata.get("completed_tasks") or [])
        return all(str(dep) in completed for dep in (task.payload.get("depends_on") or []))

    def _defer(self, task: Task, job: Job) -> None:
        """Postpone a task whose prerequisites have not completed yet."""
        delay = getattr(self.queue, "delay", None)
        if callable(delay):
            delay(task, delay_s=0.2)
        else:
            self.queue.nack(task, error="stage dependencies not ready")
        self._log("task_deferred", task, job, depends_on=task.payload.get("depends_on") or [])

    def _log(self, event: str, task: Task, job: Job | None = None, **extra: Any) -> None:
        log_event(
            _logger,
            event,
            job_id=(job.id if job else task.job_id),
            stage=(job.stage if job else "worker"),
            task_id=task.id,
            attempt=task.attempts,
            **extra,
        )

    def _process(self, task: Task) -> None:
        job = self.store.get(task.job_id)
        if job is None:
            self._log("task_orphaned", task)
            self.queue.ack(task)
            return

        if job.cancellation_requested or job.status == JobStatus.CANCELLED:
            if can_transition(job.status, JobStatus.CANCELLED):
                job = self.store.transition(job.id, JobStatus.CANCELLED, stage="cancelled")
            self.store.append_event(JobEvent(
                job_id=job.id, type="cancelled", message="cancelled before execution",
                stage=job.stage,
            ))
            self._log("task_cancelled", task, job)
            self.queue.ack(task)
            return

        if job.status in TERMINAL_STATUSES:
            self._log("task_already_terminal", task, job)
            self.queue.ack(task)
            return

        if not self._dependencies_ready(task, job):
            self._defer(task, job)
            return

        if job.status in {JobStatus.QUEUED, JobStatus.PARTIAL}:
            job = self.store.transition(job.id, JobStatus.RUNNING, stage="running")
        elif job.status != JobStatus.RUNNING:
            self._log("task_skipped_unexpected_status", task, job)
            self.queue.ack(task)
            return

        key = task.kind.value if isinstance(task.kind, TaskKind) else str(task.kind).lower()
        handler = self.handlers.get(key, self.handlers.get("pipeline"))
        if handler is None:
            self._fail(task, job, LookupError(f"no handler for task kind {key}"))
            return

        temp_dir = Path(tempfile.mkdtemp(
            prefix=f"job-{job.id[:12]}-", dir=self.config.temp_root
        ))

        def handler_log(event: str, **extra: Any) -> None:
            fields_: dict[str, Any] = {
                "job_id": job.id, "stage": job.stage, "task_id": task.id,
            }
            fields_.update(extra)
            log_event(_logger, event, **fields_)

        ctx = HandlerContext(
            job=job,
            task=task,
            objects=self.objects,
            store=self.store,
            config=self.config,
            temp_dir=temp_dir,
            checkpoint=lambda: self.check_cancellation(job.id),
            log=handler_log,
        )
        try:
            self.check_cancellation(job.id)
            result = handler(ctx) or {}
            self.check_cancellation(job.id)
            self._succeed(task, job, ctx, result)
        except CancelledError:
            if can_transition(job.status, JobStatus.CANCELLED):
                self.store.transition(job.id, JobStatus.CANCELLED, stage="cancelled")
            self.store.append_event(JobEvent(
                job_id=job.id, type="cancelled", message="cancelled at unit boundary",
                stage=job.stage,
            ))
            self._log("task_cancelled", task, job)
            self.queue.ack(task)
        except (SystemExit, KeyboardInterrupt, Exception) as exc:
            self._fail(task, job, exc)
        finally:
            if not self.config.keep_temp:
                shutil.rmtree(temp_dir, ignore_errors=True)

    def _succeed(
        self, task: Task, job: Job, ctx: HandlerContext, result: dict[str, Any]
    ) -> None:
        artifacts = result.get("artifacts") or {}
        metadata = result.get("metadata") or {}
        job.artifacts.update(dict(artifacts))
        _merge_metadata(job.metadata, dict(metadata))
        degraded = ctx.job.metadata.get("degraded")
        if degraded:
            existing = job.metadata.setdefault("degraded", [])
            for entry in degraded:
                if entry not in existing:
                    existing.append(entry)
        stage = str(result.get("stage") or job.stage or "done")
        progress = float(result.get("progress", 1.0))
        self.store.update(job)

        raw_status = result.get("status")
        if raw_status is None:
            target = JobStatus.PARTIAL if result.get("partial") else JobStatus.SUCCEEDED
        elif hasattr(raw_status, "value"):
            target = JobStatus(str(raw_status.value))
        else:
            target = JobStatus(str(raw_status))
        if target in {JobStatus.SUCCEEDED, JobStatus.WARNED, JobStatus.PARTIAL}:
            completed = set(job.metadata.get("completed_tasks") or [])
            completed.add(task.id)
            job.metadata["completed_tasks"] = sorted(completed)
        self.store.update(job)
        self.store.transition(job.id, target, stage=stage, progress=progress)
        self.store.append_event(JobEvent(
            job_id=job.id, type="succeeded", message=target.value, stage=stage,
            data={"artifacts": sorted(job.artifacts)},
        ))
        self._log("task_succeeded", task, job, status=target.value)
        self.queue.ack(task)

    def _fail(self, task: Task, job: Job, exc: BaseException) -> None:
        error = f"{type(exc).__name__}: {exc}"
        current = self.store.get(job.id) or job
        self.store.append_event(JobEvent(
            job_id=job.id, type="task_failed", message=error[:500], stage=current.stage,
            data={"attempt": task.attempts, "kind": task.kind.value},
        ))
        if task.attempts >= self.max_attempts:
            self.queue.to_dlq(task, error=error)
            if can_transition(current.status, JobStatus.FAILED):
                self.store.transition(job.id, JobStatus.FAILED, error=error, stage="failed")
            self._log("task_dead_lettered", task, current, error=error[:500])
        else:
            self.queue.nack(task, error=error)
            self._log("task_retried", task, current, error=error[:500])

    def sweep_temp_dirs(self, max_age_s: float = 3600.0) -> int:
        """Remove orphaned ``job-*`` temp directories older than *max_age_s*."""
        root = self.config.temp_root
        if not root.is_dir():
            return 0
        now = time.time()
        removed = 0
        for path in root.iterdir():
            if not path.name.startswith("job-") or path.is_symlink() or not path.is_dir():
                continue
            try:
                age = now - path.stat().st_mtime
            except OSError:
                continue
            if age >= max_age_s:
                shutil.rmtree(path, ignore_errors=True)
                removed += 1
        if removed:
            log_event(_logger, "temp_swept", job_id="", stage="sweeper", removed=removed)
        return removed


def pipeline_handler(ctx: HandlerContext) -> dict[str, Any] | None:
    """Compatibility handler: run the existing pipeline on isolated temp files."""
    key = ctx.job.input_key or str(ctx.task.payload.get("input_key") or "")
    validate_object_key(key)
    ctx.checkpoint()

    head = ctx.objects.head(key)
    declared = int(head.get("size", 0) or 0)
    if declared > ctx.config.temp_max_bytes:
        raise TempBudgetExceeded(
            f"input object ({declared} bytes) exceeds temp budget {ctx.config.temp_max_bytes}"
        )
    data = ctx.objects.get(key)
    used = len(data)
    if used > ctx.config.temp_max_bytes:
        raise TempBudgetExceeded("downloaded input exceeds temp budget")

    input_path = ctx.temp_dir / "input" / (Path(key).name or "input.bin")
    input_path.parent.mkdir(parents=True, exist_ok=True)
    input_path.write_bytes(data)
    probe = validate_probe(input_path, ctx.config)
    ctx.job.metadata["probe"] = {
        key: value for key, value in probe.items() if key != "streams"
    }
    out_dir = ctx.temp_dir / "out"
    out_dir.mkdir(parents=True, exist_ok=True)
    ctx.checkpoint()

    allowed = {item.name for item in fields(Settings)}
    overrides = {
        k: v for k, v in ctx.job.settings.items()
        if k in allowed and k not in {
            "input", "out", "work_dir", "cache_dir", "langs", "job_id",
        }
    }
    settings = Settings(
        input=input_path,
        out=out_dir,
        langs=list(ctx.job.langs),
        job_id=ctx.job.id,
        work_dir=ctx.temp_dir / "work",
        cache_dir=ctx.temp_dir / "cache",
        **overrides,
    )
    for reason in _degraded_reasons(overrides):
        ctx.mark_degraded("pipeline", reason)

    result = pipeline_module.run_pipeline(settings, logger=_pipeline_logger) or {}
    ctx.checkpoint()

    outputs = sorted(
        path for path in out_dir.rglob("*")
        if path.is_file() and not any(part.startswith(".") for part in path.relative_to(out_dir).parts)
    )
    output_bytes = sum(path.stat().st_size for path in outputs)
    if used + output_bytes > ctx.config.temp_max_bytes:
        raise TempBudgetExceeded("pipeline outputs exceed temp budget")

    artifacts: dict[str, str] = {}
    staged: list[tuple[str, bytes, str | None]] = []
    for path in outputs:
        relative = path.relative_to(out_dir).as_posix()
        object_key = f"artifacts/{ctx.job.id}/{relative}"
        validate_object_key(object_key)
        artifacts[relative] = object_key
        content_type = mimetypes.guess_type(path.name)[0]
        staged.append((object_key, path.read_bytes(), content_type))

    written: list[str] = []
    try:
        for object_key, payload, content_type in staged:
            ctx.objects.put(object_key, payload, content_type=content_type)
            written.append(object_key)
    except BaseException:
        for object_key in written:
            try:
                ctx.objects.delete(object_key)
            except Exception:
                pass
        raise
    ctx.checkpoint()

    pipeline_status = str(result.get("status", "completed")).lower()
    if pipeline_status in {"failed", "error"}:
        status = JobStatus.FAILED
    elif pipeline_status == "warned":
        status = JobStatus.WARNED
    else:
        status = JobStatus.SUCCEEDED
    metadata: dict[str, Any] = {}
    if result.get("degraded"):
        for reason in result["degraded"]:
            ctx.mark_degraded("pipeline", str(reason))
    if result:
        metadata["pipeline_result"] = {
            key: value for key, value in result.items()
            if key in {"status", "cost_inr", "warnings"}
        }
    return {
        "status": status,
        "stage": "finalize",
        "progress": 1.0,
        "artifacts": artifacts,
        "metadata": metadata,
    }


def _degraded_reasons(settings: dict[str, Any]) -> list[str]:
    reasons: list[str] = []
    qa_mode = str(settings.get("qa_mode", "full")).lower()
    if qa_mode != "full":
        reasons.append(f"qa_mode={qa_mode}")
    if str(settings.get("speaker_backend", "pitch")).lower() == "off":
        reasons.append("speaker_backend=off")
    use_llm = settings.get("use_llm", True)
    if use_llm is False or str(use_llm).lower() in {"false", "0", "no"}:
        reasons.append("use_llm=off")
    return reasons


def _merge_metadata(target: dict[str, Any], incoming: dict[str, Any]) -> None:
    """Merge stage metadata without clobbering sibling stage results."""
    for key, value in incoming.items():
        current = target.get(key)
        if isinstance(current, dict) and isinstance(value, dict):
            _merge_metadata(current, value)
        else:
            target[key] = value
