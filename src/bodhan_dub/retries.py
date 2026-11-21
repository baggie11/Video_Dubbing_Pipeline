"""Stage-specific retry helpers with rate-limit-aware backoff."""

from __future__ import annotations

import logging
import random
import time
from typing import Any, Callable, TypeVar

from .accounting import CostLedger

T = TypeVar("T")

RETRYABLE_STATUSES = {408, 409, 425, 429, 500, 502, 503, 504}
NETWORK_CODES = {"network_error", "rate_limited", "timeout"}


class StageRetryExhausted(RuntimeError):
    """Raised when a stage exhausts its own independent retry budget."""


def is_retryable(exc: BaseException) -> bool:
    """Classify provider/stage failures. Auth, validation and 404s are terminal."""
    status = int(getattr(exc, "status", 0) or 0)
    code = str(getattr(exc, "code", "") or "")
    if status in RETRYABLE_STATUSES:
        return True
    if code in NETWORK_CODES:
        return True
    if status == 401:  # transient key propagation/rotation issue
        return True
    return False


def retry_delay(attempt: int, *, base: float, maximum: float, retry_after: float | None = None) -> float:
    if retry_after is not None and retry_after > 0:
        return min(maximum, float(retry_after)) + random.uniform(0, 0.05)
    return min(maximum, base * (2 ** (attempt - 1))) + random.uniform(0, 0.1)


def stage_retry(
    operation: str,
    call: Callable[[int], T],
    *,
    attempts: int,
    base_delay_s: float,
    max_delay_s: float,
    ledger: CostLedger | None = None,
    logger: logging.Logger | None = None,
    segment_id: str = "",
    language: str = "",
    logical_id: str = "",
    retryable: Callable[[BaseException], bool] = is_retryable,
) -> T:
    """Retry one stage only. Successful stages are never re-entered by this helper."""
    attempts = max(1, int(attempts))
    last: BaseException | None = None
    for attempt in range(1, attempts + 1):
        started = time.perf_counter()
        try:
            return call(attempt)
        except Exception as exc:
            last = exc
            elapsed = time.perf_counter() - started
            if ledger is not None:
                ledger.record(
                    operation=operation,
                    logical_id=logical_id or f"{language}:{segment_id}:{operation}",
                    segment_id=segment_id,
                    language=language,
                    attempt=attempt,
                    latency_s=elapsed,
                    provider_request=False,
                    billable=False,
                    success=False,
                    error=f"{type(exc).__name__}: {exc}",
                )
            if attempt >= attempts or not retryable(exc):
                raise StageRetryExhausted(
                    f"{operation} failed after {attempt} attempt(s): {type(exc).__name__}: {exc}"
                ) from exc
            delay = retry_delay(
                attempt,
                base=base_delay_s,
                maximum=max_delay_s,
                retry_after=getattr(exc, "retry_after_s", None),
            )
            if logger is not None:
                logger.warning(
                    "stage retry scheduled",
                    extra={
                        "stage": operation,
                        "segment_id": segment_id,
                        "lang": language,
                        "attempt": attempt,
                        "next_attempt": attempt + 1,
                        "delay_s": round(delay, 3),
                        "error": str(exc),
                    },
                )
            time.sleep(delay)
    raise StageRetryExhausted(f"{operation} exhausted retries: {last}")
