"""Structured API accounting and cost estimation.

The old report only exposed aggregate counters per Bodhan client. This module
records one event per logical/provider operation so that retries, cache hits and
billable calls can be distinguished without reading provider dashboards or .env.
"""

from __future__ import annotations

import threading
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from .config import (
    COST_PER_10K_TTS_CHARS,
    COST_PER_10K_TRANSLATION_TOKENS,
    COST_PER_INPUT_AUDIO_MINUTE,
)

SOURCE_ASR = "source_transcribe"
QA_ASR = "qa_transcribe"
TRANSLATION = "translation"
TTS = "tts"


def estimate_cost(
    operation: str,
    *,
    audio_seconds: float = 0.0,
    tokens: int = 0,
    tts_chars: int = 0,
) -> float:
    """Estimate INR cost for one operation using the assignment price card."""
    if operation in {SOURCE_ASR, QA_ASR}:
        return COST_PER_INPUT_AUDIO_MINUTE * max(0.0, audio_seconds) / 60.0
    if operation == TRANSLATION:
        return COST_PER_10K_TRANSLATION_TOKENS * max(0, tokens) / 10_000.0
    if operation == TTS:
        return COST_PER_10K_TTS_CHARS * max(0, tts_chars) / 10_000.0
    return 0.0


@dataclass
class ApiEvent:
    job_id: str
    operation: str
    logical_id: str = ""
    segment_id: str = ""
    language: str = ""
    provider: str = "bodhan"
    model: str = ""
    attempt: int = 1
    input_size: int = 0
    output_size: int = 0
    input_seconds: float = 0.0
    output_seconds: float = 0.0
    translated_tokens: int = 0
    tts_chars: int = 0
    latency_s: float = 0.0
    cost_inr: float = 0.0
    cache_hit: bool = False
    provider_request: bool = True
    billable: bool = True
    success: bool = True
    error: str = ""
    timestamp: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        for key, value in self.__dict__.items():
            if isinstance(value, float):
                payload[key] = round(value, 4)
            else:
                payload[key] = value
        return payload


class CostLedger:
    """Thread-safe in-memory ledger; persisted through report.json."""

    def __init__(self, job_id: str) -> None:
        self.job_id = job_id
        self._events: list[ApiEvent] = []
        self._lock = threading.Lock()

    def record(self, **kwargs: Any) -> ApiEvent:
        event = ApiEvent(job_id=kwargs.pop("job_id", self.job_id), **kwargs)
        with self._lock:
            self._events.append(event)
        return event

    def events(self) -> list[ApiEvent]:
        with self._lock:
            return list(self._events)

    def as_dicts(self) -> list[dict[str, Any]]:
        return [event.to_dict() for event in self.events()]

    def summary(self) -> dict[str, Any]:
        events = self.events()
        by_operation: dict[str, dict[str, Any]] = defaultdict(
            lambda: {
                "logical_operations": 0,
                "provider_requests": 0,
                "billable_calls": 0,
                "cache_hits": 0,
                "cache_misses": 0,
                "retries": 0,
                "failed_requests": 0,
                "cost_inr": 0.0,
                "latency_s": 0.0,
            }
        )
        logical_ids: dict[str, set[str]] = defaultdict(set)
        for event in events:
            row = by_operation[event.operation]
            if event.success:
                logical_ids[event.operation].add(event.logical_id or f"anon-{len(events)}")
            row["provider_requests"] += int(event.provider_request)
            row["billable_calls"] += int(event.billable)
            row["cache_hits"] += int(event.cache_hit)
            row["cache_misses"] += int(not event.cache_hit and event.provider_request)
            row["retries"] += int(event.attempt > 1 and event.provider_request)
            row["failed_requests"] += int(not event.success)
            row["cost_inr"] += float(event.cost_inr)
            row["latency_s"] += float(event.latency_s)
        for operation, ids in logical_ids.items():
            by_operation[operation]["logical_operations"] = len(ids)

        request_count = sum(row["provider_requests"] for row in by_operation.values())
        cache_hits = sum(row["cache_hits"] for row in by_operation.values())
        cache_misses = sum(row["cache_misses"] for row in by_operation.values())
        retries = sum(row["retries"] for row in by_operation.values())
        failures = sum(row["failed_requests"] for row in by_operation.values())
        total_cost = sum(row["cost_inr"] for row in by_operation.values())
        logical_count = sum(row["logical_operations"] for row in by_operation.values())
        for row in by_operation.values():
            row["cost_inr"] = round(row["cost_inr"], 4)
            row["latency_s"] = round(row["latency_s"], 3)

        return {
            "job_id": self.job_id,
            "operations": dict(by_operation),
            "totals": {
                "logical_operations": logical_count,
                "provider_requests": request_count,
                "billable_calls": sum(row["billable_calls"] for row in by_operation.values()),
                "cache_hits": cache_hits,
                "cache_misses": cache_misses,
                "cache_hit_ratio": round(cache_hits / max(1, cache_hits + cache_misses), 4),
                "retries": retries,
                "retry_rate": round(retries / max(1, request_count), 4),
                "failed_requests": failures,
                "cost_inr": round(total_cost, 4),
            },
            "events": self.as_dicts(),
        }
