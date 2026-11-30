"""Per-language orchestration: voices, translation windows, segments and mux."""

from __future__ import annotations

import json
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from .audio_mix import Placement, build_audio_track
from .clients import Clients
from .config import STRETCH_MAX, STRETCH_MIN, Settings
from .media import measure_loudness, mux_video, read_wav, write_srt
from .qa import qa_plan
from .report import cost_breakdown
from .segment import SegmentProcessor
from .source import SourceData, distributed_segment_excerpt
from .state import JobState
from .sync import (
    correct_placement_sync,
    measure_segment_sync_from_file,
    measure_stream_alignment,
)
from .translation import TranslationPlan, WindowTranslator
from .voices import alternate_voice, choose_style, choose_voice


def _voice_plans(
    source: SourceData,
    lang: str,
    settings: Settings,
    clients: Clients,
    logger: logging.Logger,
) -> dict[int, Any]:
    excerpt = distributed_segment_excerpt(source.transcript.segments, limit=20)
    style = choose_style(excerpt, settings.style, clients.llm, logger)
    speakers = sorted({segment.speaker for segment in source.transcript.segments})
    plans = {
        speaker: choose_voice(
            lang, speaker, style, source.voice_overrides, clients.llm, logger,
            speaker_count=source.speaker_count,
            single_voice_gender=settings.voice_gender,
            segment_id=f"speaker_{speaker}",
        )
        for speaker in speakers
    }
    logger.info("voice plans selected", extra={
        "stage": "voice", "lang": lang, "speaker_count": source.speaker_count,
        "voice_gender_choice": settings.voice_gender if source.speaker_count == 1 else None,
        "voices": sorted({plan.voice for plan in plans.values()}),
        "style": style,
    })
    return plans


def _available_targets(source: SourceData) -> dict[str, float]:
    targets: dict[str, float] = {}
    segments = list(source.transcript.segments)
    duration = float(source.meta.get("duration") or 0)
    for index, segment in enumerate(segments):
        next_start = (
            float(segments[index + 1].start)
            if index + 1 < len(segments) else duration
        )
        targets[str(segment.id)] = max(0.2, next_start - float(segment.start))
    return targets


def _write_artifacts(
    settings: Settings,
    lang: str,
    records: list[dict[str, Any]],
    voice_plans: dict[int, Any],
    plan: TranslationPlan,
) -> tuple[Path, Path]:
    lang_dir = settings.out / lang
    segments_path = lang_dir / f"segments.{lang}.json"
    segments_path.write_text(json.dumps({
        "language": lang,
        "job_id": settings.job_id,
        "voice_plans": {str(key): value.to_dict() for key, value in voice_plans.items()},
        "qa_mode": settings.qa_mode,
        "translation_windows": plan.diagnostics,
        "segments": records,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    write_srt(records, lang_dir / f"subtitles.{lang}.srt")

    review_path = lang_dir / f"translations_review.{lang}.json"
    review_path.write_text(json.dumps({
        "language": lang,
        "source_cleaned_transcript": str(settings.out / "transcript.en.cleaned.json"),
        "max_speed": settings.max_speed,
        "entries": [
            {
                "id": record["id"],
                "start": record["start"],
                "end": record["end"],
                "source_text": record["source_text"],
                "source_condensed": record.get("source_condensed", ""),
                "translation": record["translation"],
                "translation_source": record.get("translation_source", ""),
                "status": (
                    "missing_translation"
                    if not str(record.get("translation", "")).strip()
                    else "needs_attention"
                    if any(
                        note.startswith("error_")
                        for note in record.get("translation_notes", [])
                    )
                    else "ok"
                ),
                "notes": record.get("translation_notes", []),
            }
            for record in records
        ],
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    return segments_path, review_path


def run_language(
    source: SourceData,
    lang: str,
    settings: Settings,
    clients: Clients,
    ledger: Any,
    state: JobState,
    logger: logging.Logger,
) -> dict[str, Any]:
    started = time.perf_counter()
    lang_dir = settings.out / lang
    lang_dir.mkdir(parents=True, exist_ok=True)
    work = lang_dir / ".work"
    work.mkdir(parents=True, exist_ok=True)
    usage = {"translation_tokens": 0, "tts_chars": 0, "qa_audio_s": 0.0}

    voice_plans = _voice_plans(source, lang, settings, clients, logger)
    # A QA failure can be a Speak repetition/omission. Regenerate with a
    # different library voice when one exists, for every target language.
    alternate_plans = {
        speaker: alternate_voice(plan, lang, plan.style)
        for speaker, plan in voice_plans.items()
    }
    sample_reasons = qa_plan(
        [str(segment.id) for segment in source.transcript.segments],
        mode=settings.qa_mode,
        sample_rate=settings.qa_sample_rate,
        sampling=settings.qa_sampling,
        seed=settings.qa_seed,
    )
    available_targets = _available_targets(source)

    plan = WindowTranslator(clients, settings, ledger, logger).prepare(
        source.transcript.segments, lang, state,
    )
    usage["translation_tokens"] += int(
        plan.diagnostics.get("unallocated_window_tokens", 0)
    )

    processor = SegmentProcessor(
        settings=settings,
        clients=clients,
        ledger=ledger,
        state=state,
        glossary=source.glossary,
        logger=logger,
        lang=lang,
        raw_texts=source.raw_texts,
        translation_overrides=source.translation_overrides,
    )
    ordered_segments = list(source.transcript.segments)
    with ThreadPoolExecutor(max_workers=settings.max_segment_workers) as pool:
        futures = [
            pool.submit(
                processor.process,
                segment,
                voice_plans[segment.speaker],
                available_targets[str(segment.id)],
                plan.primary.get(str(segment.id)),
                sample_reasons.get(str(segment.id)),
                alternate_plans.get(segment.speaker),
            )
            for segment in ordered_segments
        ]
        records = [future.result() for future in futures]

    for record, segment in zip(records, ordered_segments):
        usage["translation_tokens"] += int(record.get("translation_tokens", 0))
        if "tts" not in record.get("cached_stages", []):
            usage["tts_chars"] += int(record.get("tts_input_chars", 0))
        if record.get("qa") and "qa" not in record.get("cached_stages", []):
            usage["qa_audio_s"] += max(
                0.2,
                float(record.get("audio_duration_s") or 0.0)
                or (segment.end - segment.start),
            )

    segments_path, review_path = _write_artifacts(
        settings, lang, records, voice_plans, plan,
    )

    placements: list[Placement] = []
    paired: list[tuple[dict[str, Any], Placement]] = []
    for record in records:
        fitted = work / f"{record['id']}_fit.wav"
        if str(record.get("status", "")).startswith("ok") and fitted.exists():
            placed_s = float(record.get("placed_s") or 0.0)
            placement = Placement(
                float(record["start"]),
                float(record["start"]) + max(0.2, placed_s),
                fitted,
            )
            placements.append(placement)
            paired.append((record, placement))

    sync_passes = 0
    sync_threshold_ms = 250.0
    sync: dict[str, Any] = {
        "measured": 0, "max_abs_ms": None, "mean_abs_ms": None,
        "skipped": [], "offsets_ms": [], "per_segment": [],
    }
    alignment: dict[str, Any] = {"aligned": False}
    video_out = lang_dir / f"video.{lang}.mp4"
    while True:
        mixed = build_audio_track(
            placements, source.original_audio, work / "mixed.wav",
            float(source.meta["duration"]), logger,
            work_dir=work, source_intervals=source.intervals,
        )
        video_out = mux_video(
            settings.input, mixed, video_out, float(source.meta["duration"]),
        )
        try:
            dubbed_audio, dubbed_sr = read_wav(work / "speech_only.wav", target_sr=16000)
            sync = measure_segment_sync_from_file(
                source.wav16, source.audio_sr, dubbed_audio, dubbed_sr, records,
            )
            alignment = measure_stream_alignment(video_out).to_dict()
        except Exception as exc:  # pragma: no cover - diagnostic only
            logger.warning("sync measurement failed", extra={
                "stage": "sync", "lang": lang, "error": str(exc),
            })
            sync = {
                "measured": 0, "max_abs_ms": None, "mean_abs_ms": None,
                "skipped": [], "offsets_ms": [], "per_segment": [],
            }
            alignment = {"aligned": False, "error": str(exc)}

        logger.info("sync measured", extra={
            "stage": "sync", "lang": lang, "pass": sync_passes,
            "measured": sync["measured"], "max_offset_ms": sync["max_abs_ms"],
            "stream_aligned": alignment.get("aligned"),
        })
        if (
            sync["max_abs_ms"] is None
            or sync["max_abs_ms"] <= sync_threshold_ms
            or sync_passes >= 2
        ):
            break
        offsets = {
            str(item["id"]): float(item["offset_ms"])
            for item in sync.get("per_segment", [])
        }
        if not correct_placement_sync(
            paired, offsets, work, threshold_ms=sync_threshold_ms,
        ):
            break
        sync_passes += 1

    if sync_passes:
        segments_path, review_path = _write_artifacts(
            settings, lang, records, voice_plans, plan,
        )

    try:
        measured_lufs = measure_loudness(video_out)
    except Exception as exc:  # pragma: no cover - diagnostic only
        logger.warning("loudness measurement failed", extra={
            "stage": "sync", "lang": lang, "error": str(exc),
        })
        measured_lufs = None

    overlaps = sum(
        1 for first, second in zip(records, records[1:])
        if float(first.get("start", 0)) + float(first.get("placed_s") or 0)
        > float(second.get("start", 0)) + 0.001
    )
    qa_records = [record for record in records if record.get("qa")]
    cer_values = [
        record["qa"]["cer"] for record in qa_records if "cer" in record["qa"]
    ]
    cost = cost_breakdown(
        usage["qa_audio_s"], usage["translation_tokens"], usage["tts_chars"],
    )
    retries_by_stage: dict[str, int] = {}
    for record in records:
        for stage, count in record.get("retries_by_stage", {}).items():
            retries_by_stage[stage] = retries_by_stage.get(stage, 0) + count
    elapsed = time.perf_counter() - started
    logger.info("language complete", extra={
        "stage": "language", "lang": lang, "status": "ok", "segments": len(records),
        "elapsed_s": round(elapsed, 2), "cost_inr": cost["total_inr"],
        "qa_mode": settings.qa_mode,
    })
    return {
        "status": "ok",
        "job_id": settings.job_id,
        "output_duration_s": source.meta["duration"],
        "speaker_count": source.speaker_count,
        "voice_policy": "single" if source.speaker_count == 1 else "two_speaker_auto",
        "voice_gender_choice": settings.voice_gender if source.speaker_count == 1 else None,
        "voices_used": sorted({voice_plan.voice for voice_plan in voice_plans.values()}),
        "video": str(video_out.relative_to(settings.out)),
        "subtitles": str((lang_dir / f"subtitles.{lang}.srt").relative_to(settings.out)),
        "segments_file": str(segments_path.relative_to(settings.out)),
        "translation_review": str(review_path.relative_to(settings.out)),
        "translation_windows": {
            "mode": plan.diagnostics.get("mode"),
            "windows": plan.diagnostics.get("windows"),
            "window_calls": plan.diagnostics.get("window_calls"),
            "window_translations": plan.diagnostics.get("window_translations"),
            "fallback_calls": plan.diagnostics.get("fallback_calls"),
            "fallback_translations": plan.diagnostics.get("fallback_translations"),
            "reused_from_state": plan.diagnostics.get("reused_from_state"),
            "unallocated_window_tokens": plan.diagnostics.get("unallocated_window_tokens"),
            "window_failures": len(plan.diagnostics.get("window_failures") or []),
            "fallback_failures": len(plan.diagnostics.get("fallback_failures") or []),
        },
        "translation_sources": {
            source_name: sum(
                1 for record in records
                if record["translation_source"] == source_name
                and str(record.get("translation", "")).strip()
            )
            for source_name in sorted({
                record["translation_source"] for record in records
                if str(record.get("translation", "")).strip()
            })
        },
        "source_condensed_segments": sum(
            1 for record in records if record.get("source_condensed")
        ),
        "max_speed": settings.max_speed,
        "gentle_max_speed": settings.gentle_max_speed,
        "fit_actions": {
            action: sum(
                1 for record in records if record.get("fit_action") == action
            )
            for action in sorted({
                str(record.get("fit_action")) for record in records
                if record.get("fit_action")
            })
        },
        "hollow_risk_segments": sum(
            1 for record in records if record.get("hollow_risk")
        ),
        "overlaps": overlaps,
        "total_segments": len(records),
        "dubbed_segments": sum(
            1 for record in records if record["status"].startswith("ok")
        ),
        "skipped_segments": sum(
            1 for record in records if record["status"] == "skipped"
        ),
        "missing_translations": sum(
            1 for record in records if record.get("translation_status") == "missing"
        ),
        "skipped_with_translation": sum(
            1 for record in records
            if record.get("status") == "skipped"
            and str(record.get("translation", "")).strip()
        ),
        "max_start_offset_ms": sync["max_abs_ms"] or 0,
        "mean_start_offset_ms": sync["mean_abs_ms"] or 0,
        "sync_measured_segments": sync["measured"],
        "sync_offsets_ms": sync["offsets_ms"],
        "sync_per_segment": sync["per_segment"],
        "sync_correction_passes": sync_passes,
        "measured_lufs": measured_lufs,
        "stream_alignment": alignment,
        "observed_max_speed": round(max(
            [float(record["speed"]) for record in records if record.get("speed")]
            or [1.0]
        ), 4),
        "speed_violations": sum(
            1 for record in records
            if record.get("speed") and (
                float(record["speed"]) > STRETCH_MAX + 1e-6
                or float(record["speed"]) < STRETCH_MIN - 1e-6
            )
        ),
        "mean_cer": round(sum(cer_values) / max(1, len(cer_values)), 4),
        "cer_measured_segments": len(cer_values),
        "per_segment_cer": {
            str(record["id"]): record["qa"]["cer"]
            for record in qa_records if "cer" in record["qa"]
        },
        "qa_mode": settings.qa_mode,
        "qa_calls": len(qa_records),
        "qa_passed": sum(1 for record in qa_records if record["qa"].get("passed")),
        "qa_failed": sum(1 for record in qa_records if not record["qa"].get("passed")),
        "qa_skipped": sum(
            1 for record in records if record.get("qa_status") == "skipped"
        ),
        "audio_validation_failures": sum(
            1 for record in records
            if record.get("audio_validation")
            and not record["audio_validation"].get("passed")
        ),
        "retries": sum(int(record.get("retries", 0)) for record in records),
        "retries_by_stage": retries_by_stage,
        "avg_segment_processing_s": round(
            sum(float(record.get("processing_s", 0)) for record in records)
            / max(1, len(records)), 3,
        ),
        "latency_s": round(elapsed, 3),
        "cost": cost,
        "segments": records,
    }
