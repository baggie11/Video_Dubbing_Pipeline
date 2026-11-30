"""Persistent per-job and per-segment state for interrupted-job recovery."""

from __future__ import annotations

import copy
import json
import os
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

SCHEMA_VERSION = 3
LEGACY_SCHEMA_VERSION = 2
STAGES = ("PENDING", "TRANSCRIBED", "TRANSLATED", "SYNTHESIZED", "VALIDATED", "COMPLETED")
FAILURE_STATES = {"FAILED", "RETRYING", "QA_FAILED"}
STAGE_ORDER = {stage: index for index, stage in enumerate(STAGES)}

JOB_STATUSES = ("QUEUED", "RUNNING", "PARTIAL", "SUCCEEDED", "FAILED", "CANCELLED")
JOB_TRANSITIONS: dict[str, set[str]] = {
    "QUEUED": {"RUNNING", "FAILED", "CANCELLED"},
    "RUNNING": {"PARTIAL", "SUCCEEDED", "FAILED", "CANCELLED"},
    "PARTIAL": {"RUNNING", "SUCCEEDED", "FAILED", "CANCELLED"},
    "FAILED": {"QUEUED", "RUNNING", "CANCELLED"},
    "CANCELLED": {"QUEUED"},
    "SUCCEEDED": set(),
}

LOCK_TIMEOUT_S = 5.0
LOCK_STALE_S = 30.0
LOCK_POLL_S = 0.01
REPLACE_ATTEMPTS = 6


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _overlay_changes(
    target: dict[str, Any],
    baseline: dict[str, Any],
    current: dict[str, Any],
) -> None:
    """Apply local changes onto a snapshot that may contain other processes' edits."""
    for key, value in current.items():
        if key not in baseline:
            target[key] = copy.deepcopy(value)
            continue
        previous = baseline[key]
        if isinstance(value, dict) and isinstance(previous, dict):
            child = target.get(key)
            if not isinstance(child, dict):
                child = {}
                target[key] = child
            _overlay_changes(child, previous, value)
        elif value != previous:
            target[key] = copy.deepcopy(value)


class JobState:
    """Small JSON state machine with atomic writes and a cross-process lock."""

    SCHEMA_VERSION = SCHEMA_VERSION
    STATE_VERSION = SCHEMA_VERSION

    def __init__(
        self,
        out: Path,
        job_id: str,
        languages: list[str],
        segment_ids: list[str],
        *,
        resume: bool = False,
        fingerprint: str | None = None,
    ) -> None:
        self.path = out / ".state" / f"{job_id}.json"
        self.lock_path = self.path.with_suffix(".lock")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.job_id = job_id
        self.resume = resume
        self.fingerprint = fingerprint
        self._lock = threading.RLock()
        self._lock_depth = 0
        self._replace_on_disk = False

        # Load and initial save share one file lock so a second process cannot
        # observe a half-written state file or clobber the first process's init.
        with self._transition():
            loaded = self._load_state() if self.resume else None
            stored_fingerprint = loaded.get("fingerprint") if loaded else None
            fingerprint_mismatch = (
                loaded is not None
                and fingerprint is not None
                and stored_fingerprint is not None
                and str(stored_fingerprint) != fingerprint
            )
            if loaded is None or fingerprint_mismatch:
                self.data = self._fresh(languages, segment_ids, fingerprint)
                self._replace_on_disk = True
            else:
                self.data = copy.deepcopy(loaded)
                if fingerprint is not None and stored_fingerprint is None:
                    self.data["fingerprint"] = fingerprint
            # Keep the raw disk snapshot: only explicit later edits should be
            # merged onto concurrent writes from other processes.
            self._baseline = copy.deepcopy(loaded if loaded is not None else self.data)
            self._normalise(languages, segment_ids)
            self._write_state()

    @staticmethod
    def _fresh(
        languages: list[str],
        segment_ids: list[str],
        fingerprint: str | None = None,
    ) -> dict[str, Any]:
        now = _now()
        data: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "state_version": SCHEMA_VERSION,
            "job_id": "",
            "created_at": now,
            "updated_at": now,
            "job": {"status": "QUEUED", "updated_at": now},
            "languages": {
                lang: {"segments": {sid: {"stage": "PENDING"} for sid in segment_ids}}
                for lang in languages
            },
        }
        if fingerprint is not None:
            data["fingerprint"] = fingerprint
        return data

    def _normalise(self, languages: list[str], segment_ids: list[str]) -> None:
        """Upgrade older state files in memory without dropping their progress."""
        try:
            version = int(self.data.get("schema_version", LEGACY_SCHEMA_VERSION))
        except (TypeError, ValueError):
            version = LEGACY_SCHEMA_VERSION
        if version <= SCHEMA_VERSION:
            self.data["schema_version"] = SCHEMA_VERSION
            self.data["state_version"] = SCHEMA_VERSION
        else:
            self.data.setdefault("state_version", version)
        self.data.setdefault("job_id", self.job_id)
        self.data.setdefault("created_at", _now())
        self.data.setdefault("updated_at", _now())

        job = self.data.get("job")
        if not isinstance(job, dict):
            job = {}
            self.data["job"] = job
        job.setdefault("status", "QUEUED")

        all_languages = self.data.get("languages")
        if not isinstance(all_languages, dict):
            all_languages = {}
            self.data["languages"] = all_languages
        for lang in languages:
            segments = self._segments_for(lang)
            for segment_id in segment_ids:
                record = segments.setdefault(segment_id, {"stage": "PENDING"})
                if not isinstance(record, dict):
                    record = {"stage": "PENDING"}
                    segments[segment_id] = record
                record.setdefault("stage", "PENDING")

    def _read_state_file(self) -> dict[str, Any] | None:
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return payload if isinstance(payload, dict) else None

    def _load_state(self) -> dict[str, Any] | None:
        return self._read_state_file()

    @contextmanager
    def _transition(self) -> Iterator[None]:
        """Serialise local threads and processes around load/modify/save steps."""
        with self._lock:
            with self._file_lock():
                yield

    @contextmanager
    def _file_lock(self) -> Iterator[None]:
        # Nested helpers may call save() while the outer transition still owns
        # the file lock; RLock handles the local side, this handles the file.
        if self._lock_depth:
            self._lock_depth += 1
            try:
                yield
            finally:
                self._lock_depth -= 1
            return

        deadline = time.monotonic() + LOCK_TIMEOUT_S
        fd: int | None = None
        while True:
            if time.monotonic() >= deadline:
                raise TimeoutError(f"timed out waiting for state lock: {self.lock_path}")
            try:
                fd = os.open(
                    self.lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644
                )
                break
            except FileExistsError:
                self._clear_stale_lock()
                time.sleep(LOCK_POLL_S)
            except OSError:
                # Windows sharing violations are transient; keep polling.
                time.sleep(LOCK_POLL_S)

        try:
            self._lock_depth = 1
            try:
                handle = os.fdopen(fd, "w", encoding="utf-8")
            except OSError:
                os.close(fd)
                raise
            with handle:
                handle.write(str(os.getpid()))
            yield
        finally:
            self._lock_depth = 0
            try:
                self.lock_path.unlink(missing_ok=True)
            except OSError:
                pass

    def _clear_stale_lock(self) -> bool:
        try:
            before = self.lock_path.stat()
        except FileNotFoundError:
            return True
        except OSError:
            return False
        if time.time() - before.st_mtime <= LOCK_STALE_S:
            return False
        try:
            after = self.lock_path.stat()
        except FileNotFoundError:
            return True
        except OSError:
            return False
        if after.st_mtime_ns != before.st_mtime_ns or after.st_size != before.st_size:
            return True
        try:
            self.lock_path.unlink()
        except FileNotFoundError:
            return True
        except OSError:
            return False
        return True

    def _write_state(self) -> None:
        """Atomically persist state; caller must hold both locks."""
        self.data["job_id"] = self.job_id
        self.data["updated_at"] = _now()

        current = self.data
        if not self._replace_on_disk:
            disk = self._read_state_file()
            if disk is not None:
                _overlay_changes(disk, self._baseline, current)
                current = disk

        payload = json.dumps(current, ensure_ascii=False, indent=2)
        tmp = self.path.with_name(
            f"{self.path.name}.tmp-{os.getpid()}-{threading.get_ident()}-{uuid.uuid4().hex}"
        )
        last_error: OSError | None = None
        for attempt in range(REPLACE_ATTEMPTS):
            try:
                tmp.write_text(payload, encoding="utf-8")
                # Never write in place: a crash or a locked destination must
                # leave the previous complete JSON file intact.
                os.replace(tmp, self.path)
                self.data = current
                self._baseline = copy.deepcopy(current)
                self._replace_on_disk = False
                return
            except OSError as exc:
                last_error = exc
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
                if attempt < REPLACE_ATTEMPTS - 1:
                    time.sleep(0.05 * (2**attempt))
        raise last_error if last_error is not None else OSError("state write failed")

    @property
    def state_version(self) -> int:
        with self._lock:
            value = self.data.get(
                "state_version", self.data.get("schema_version", SCHEMA_VERSION)
            )
            try:
                return int(value)
            except (TypeError, ValueError):
                return LEGACY_SCHEMA_VERSION

    @staticmethod
    def _segments_for_languages(data: dict[str, Any], lang: str) -> dict[str, Any]:
        languages = data.setdefault("languages", {})
        lang_data = languages.setdefault(lang, {})
        if not isinstance(lang_data, dict):
            lang_data = {}
            languages[lang] = lang_data
        segments = lang_data.setdefault("segments", {})
        if not isinstance(segments, dict):
            segments = {}
            lang_data["segments"] = segments
        return segments

    def _segments_for(self, lang: str) -> dict[str, Any]:
        return self._segments_for_languages(self.data, lang)

    def _record(self, lang: str, segment_id: str) -> dict[str, Any]:
        return self._segments_for(lang).setdefault(segment_id, {"stage": "PENDING"})

    def get(self, lang: str, segment_id: str) -> dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self._record(lang, segment_id))

    def get_all(self, lang: str | None = None) -> dict[str, Any]:
        """Return deep copies of all segment records, optionally for one language."""
        with self._lock:
            if lang is not None:
                return copy.deepcopy(self._segments_for(lang))
            languages = self.data.get("languages", {})
            return {
                str(name): copy.deepcopy(self._segments_for(str(name)))
                for name in languages
            }

    def stage(self, lang: str, segment_id: str) -> str:
        return str(self.get(lang, segment_id).get("stage", "PENDING"))

    def reached(self, lang: str, segment_id: str, stage: str) -> bool:
        if not self.resume:
            return False
        current = self.stage(lang, segment_id)
        return STAGE_ORDER.get(current, -1) >= STAGE_ORDER.get(stage, 0)

    def set(self, lang: str, segment_id: str, stage: str, **fields: Any) -> None:
        with self._transition():
            record = self._record(lang, segment_id)
            record.update(fields)
            record["stage"] = stage
            record["updated_at"] = _now()
            self._write_state()

    def fail(self, lang: str, segment_id: str, stage: str, error: str) -> None:
        self.set(lang, segment_id, stage, error=str(error)[:500])

    def _job_status_unlocked(self) -> str:
        job = self.data.get("job")
        status = job.get("status", "QUEUED") if isinstance(job, dict) else "QUEUED"
        status = str(status).upper()
        return status if status in JOB_STATUSES else "QUEUED"

    @staticmethod
    def _can_transition_unlocked(current: str, target: str) -> bool:
        if current not in JOB_STATUSES or target not in JOB_STATUSES:
            return False
        return current == target or target in JOB_TRANSITIONS.get(current, set())

    def job_status(self) -> str:
        with self._lock:
            return self._job_status_unlocked()

    def can_transition(self, status: str, target: str | None = None) -> bool:
        """Check a transition.

        With one argument, check from the current job status to ``status``.
        With two arguments, check from ``status`` to ``target``.
        """
        if target is None:
            return self._can_transition_unlocked(
                self.job_status(), str(status).upper()
            )
        return self._can_transition_unlocked(str(status).upper(), str(target).upper())

    def _set_job_status_unlocked(self, status: str, **fields: Any) -> None:
        job = self.data.get("job")
        if not isinstance(job, dict):
            job = {}
            self.data["job"] = job
        job.update(fields)
        job["status"] = status
        job["updated_at"] = _now()

    def set_job_status(self, status: str, **fields: Any) -> None:
        target = str(status).upper()
        if target not in JOB_STATUSES:
            raise ValueError(f"unknown job status: {status}")
        with self._transition():
            current = self._job_status_unlocked()
            if not self._can_transition_unlocked(current, target):
                raise ValueError(f"invalid job status transition: {current} -> {target}")
            self._set_job_status_unlocked(target, **fields)
            self._write_state()

    def mark_finished(self) -> None:
        with self._transition():
            self.data["finished_at"] = _now()
            if self._can_transition_unlocked(self._job_status_unlocked(), "SUCCEEDED"):
                self._set_job_status_unlocked("SUCCEEDED")
            self._write_state()
