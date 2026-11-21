"""Persistent per-job and per-segment state for interrupted-job recovery."""

from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

STAGES = ("PENDING", "TRANSCRIBED", "TRANSLATED", "SYNTHESIZED", "VALIDATED", "COMPLETED")
FAILURE_STATES = {"FAILED", "RETRYING", "QA_FAILED"}
STAGE_ORDER = {stage: index for index, stage in enumerate(STAGES)}


class JobState:
    """Small JSON state machine with atomic writes and a process-local lock."""

    def __init__(
        self,
        out: Path,
        job_id: str,
        languages: list[str],
        segment_ids: list[str],
        *,
        resume: bool = False,
    ) -> None:
        self.path = out / ".state" / f"{job_id}.json"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.job_id = job_id
        self.resume = resume
        self._lock = threading.Lock()
        if resume and self.path.exists():
            try:
                self.data = json.loads(self.path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                self.data = self._fresh(languages, segment_ids)
        else:
            self.data = self._fresh(languages, segment_ids)
        self.data.setdefault("languages", {})
        for lang in languages:
            lang_data = self.data["languages"].setdefault(lang, {"segments": {}})
            lang_data.setdefault("segments", {})
            for segment_id in segment_ids:
                lang_data["segments"].setdefault(segment_id, {"stage": "PENDING"})
        self.save()

    @staticmethod
    def _fresh(languages: list[str], segment_ids: list[str]) -> dict[str, Any]:
        return {
            "schema_version": 2,
            "job_id": "",
            "created_at": datetime.now(timezone.utc).isoformat(),
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "languages": {
                lang: {"segments": {sid: {"stage": "PENDING"} for sid in segment_ids}}
                for lang in languages
            },
        }

    def save(self) -> None:
        with self._lock:
            self.data["job_id"] = self.job_id
            self.data["updated_at"] = datetime.now(timezone.utc).isoformat()
            payload = json.dumps(self.data, ensure_ascii=False, indent=2)
            tmp = self.path.with_suffix(f".tmp-{os.getpid()}-{threading.get_ident()}")
            last_error: OSError | None = None
            # On Windows an antivirus/indexer can briefly hold the destination
            # file open, making os.replace() fail with WinError 5. Retry briefly
            # before falling back to an in-place write so a transient lock never
            # skips a segment.
            for attempt in range(6):
                try:
                    tmp.write_text(payload, encoding="utf-8")
                    os.replace(tmp, self.path)
                    return
                except OSError as exc:
                    last_error = exc
                    time.sleep(0.05 * (2 ** attempt))
            try:
                self.path.write_text(payload, encoding="utf-8")
                tmp.unlink(missing_ok=True)
                return
            except OSError:
                assert last_error is not None
                raise last_error

    def get(self, lang: str, segment_id: str) -> dict[str, Any]:
        with self._lock:
            return dict(
                self.data["languages"]
                .setdefault(lang, {"segments": {}})
                .setdefault("segments", {})
                .setdefault(segment_id, {"stage": "PENDING"})
            )

    def stage(self, lang: str, segment_id: str) -> str:
        return str(self.get(lang, segment_id).get("stage", "PENDING"))

    def reached(self, lang: str, segment_id: str, stage: str) -> bool:
        if not self.resume:
            return False
        current = self.stage(lang, segment_id)
        return STAGE_ORDER.get(current, -1) >= STAGE_ORDER.get(stage, 0)

    def set(self, lang: str, segment_id: str, stage: str, **fields: Any) -> None:
        with self._lock:
            record = (
                self.data["languages"]
                .setdefault(lang, {"segments": {}})
                .setdefault("segments", {})
                .setdefault(segment_id, {"stage": "PENDING"})
            )
            record.update(fields)
            record["stage"] = stage
            record["updated_at"] = datetime.now(timezone.utc).isoformat()
        self.save()

    def fail(self, lang: str, segment_id: str, stage: str, error: str) -> None:
        self.set(lang, segment_id, stage, error=str(error)[:500])

    def mark_finished(self) -> None:
        with self._lock:
            self.data["finished_at"] = datetime.now(timezone.utc).isoformat()
        self.save()
