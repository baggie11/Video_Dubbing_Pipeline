"""Top-level pipeline orchestration.

The heavy lifting lives in focused modules: ``source`` prepares the English
transcript, ``language`` runs one target language, ``segment`` owns the
per-segment state machine, and ``translation`` owns window translation.
"""

from __future__ import annotations

import hashlib
import logging
import shutil
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any

from .accounting import CostLedger
from .clients import Clients, digest
from .config import Settings
from .language import run_language
from .logging_utils import setup_logging
from .report import Report
from .segment import (
    SpeedLimitError,
    SynthesisValidationError,
    TranslationValidationError,
)
from .source import load_source, ordered_transcript_text
from .speaker import identify_speakers_from_file as identify_speakers
from .media import srt_timestamp, write_srt
from .state import JobState

__all__ = [
    "SpeedLimitError",
    "SynthesisValidationError",
    "job_fingerprints",
    "TranslationValidationError",
    "ordered_transcript_text",
    "run_pipeline",
    "srt_timestamp",
    "write_srt",
]


def cleanup_intermediates(settings: Settings, work_key: str) -> None:
    for path in settings.work_dir.glob(f"{work_key}_*"):
        try:
            path.unlink()
        except OSError:
            pass
    if settings.keep_intermediate or settings.resume:
        return
    for lang in settings.langs:
        work = settings.out / lang / ".work"
        if work.exists():
            shutil.rmtree(work, ignore_errors=True)


_FINGERPRINT_EXCLUDED = frozenset({
    "input", "out", "work_dir", "cache_dir", "job_id", "log_level",
    "resume", "force", "keep_intermediate",
})


def job_fingerprints(settings: Settings) -> dict[str, str]:
    """Return stable content/config hashes used for resume and cache identity."""
    content = hashlib.sha256()
    with settings.input.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            content.update(chunk)
    content_hash = content.hexdigest()
    config = {
        key: value for key, value in sorted(vars(settings).items())
        if key not in _FINGERPRINT_EXCLUDED
    }
    config_hash = digest({"schema": "v4", "config": config})
    return {
        "content_hash": content_hash,
        "config_hash": config_hash,
        "fingerprint": digest({
            "content_hash": content_hash,
            "config_hash": config_hash,
            "schema": "v4",
        }),
    }


def run_pipeline(settings: Settings, logger: logging.Logger | None = None) -> dict[str, Any]:
    logger = logger or setup_logging(settings.log_level)
    ledger = CostLedger(settings.job_id)
    try:
        clients = Clients(settings, logger, ledger)
    except TypeError:
        # Test doubles and older integrations may use the two-argument form.
        clients = Clients(settings, logger)
        if hasattr(clients, "ledger"):
            clients.ledger = ledger
    fingerprints = job_fingerprints(settings)
    report = Report(
        settings,
        job_id=settings.job_id,
        content_hash=fingerprints["content_hash"],
        config_hash=fingerprints["config_hash"],
        model_versions={
            "transcribe": getattr(settings, "transcribe_model_version", "1"),
            "translate": getattr(settings, "translate_model_version", "1"),
            "speak": getattr(settings, "speak_model_version", "1"),
            "cache_schema": getattr(settings, "cache_schema_version", "v4"),
        },
    )
    started = time.perf_counter()
    source = None
    state = None
    try:
        # Validate keys up front so a missing key fails clearly instead of mid-run.
        clients.settings.transcribe_key()
        clients.settings.translate_key()
        clients.settings.speak_key()
        source = load_source(
            settings, logger, clients, report, ledger,
            speaker_detector=identify_speakers,
        )
        state = JobState(
            settings.out, settings.job_id, settings.langs,
            [str(segment.id) for segment in source.transcript.segments],
            resume=settings.resume,
            fingerprint=fingerprints["fingerprint"],
        )
        with ThreadPoolExecutor(max_workers=settings.max_workers) as pool:
            futures = {
                pool.submit(
                    run_language,
                    source, lang, settings, clients, ledger, state, logger,
                ): lang
                for lang in settings.langs
            }
            for future in as_completed(futures):
                lang = futures[future]
                try:
                    report.add_language(lang, future.result())
                except Exception as exc:
                    logger.exception("language failed", extra={
                        "stage": "language", "lang": lang,
                    })
                    report.add_language(lang, {
                        "status": "failed",
                        "error": f"{type(exc).__name__}: {exc}",
                        "latency_s": round(time.perf_counter() - started, 3),
                    })
        state.mark_finished()
    except Exception as exc:
        logger.exception("pipeline failed", extra={"stage": "pipeline"})
        report.fail_global(exc)
    result = report.finish(
        settings, clients, time.perf_counter() - started,
        ledger=ledger, logger=logger,
    )
    if not settings.keep_intermediate:
        try:
            work_key = (
                source.work_key if source is not None
                else digest({
                    "input": str(settings.input),
                    "size": settings.input.stat().st_size,
                })
            )
            cleanup_intermediates(settings, work_key)
        except OSError:
            pass
    return result
