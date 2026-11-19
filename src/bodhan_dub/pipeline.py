"""Orchestration: stages, per-language isolation, retries and reporting."""

from __future__ import annotations

import json
import logging
import random
import shutil
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from .audio_mix import Placement, build_audio_track
from .clients import Clients, digest
from .config import Settings, env_key
from .glossary import Glossary, build_glossary
from .logging_utils import setup_logging
from .media import (
    extract_audio_48k,
    extract_wav,
    mux_video,
    probe,
    read_wav,
    slice_wav,
    write_wav,
)
from .qa import assess
from .report import Report, cost_breakdown
from .segmentation import Chunk, Transcript, build_chunks, build_segments
from .sync import measure_segment_sync, measure_stream_alignment, retime_segments_to_onsets
from .timing import apply_fit, plan_fit
from .vad import SpeechInterval, cluster_speakers, detect_speech, pitch_score
from .voices import choose_voice, load_voice_overrides


@dataclass
class Context:
    settings: Settings
    logger: logging.Logger
    clients: Clients
    report: Report
    meta: dict[str, Any]
    wav16: Path
    audio: np.ndarray
    sr: int
    transcript: Transcript
    glossary: Glossary
    voice_overrides: dict[str, Any]
    original_audio: Path | None
    intervals: list[SpeechInterval]
    speaker_count: int


def srt_timestamp(seconds: float) -> str:
    milliseconds = max(0, int(round(seconds * 1000)))
    hours, milliseconds = divmod(milliseconds, 3_600_000)
    minutes, milliseconds = divmod(milliseconds, 60_000)
    secs, milliseconds = divmod(milliseconds, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{milliseconds:03d}"


def ordered_transcript_text(chunks: list[Chunk], texts: dict[str, str]) -> str:
    """Join ASR results in chunk order, not concurrent completion order."""
    return " ".join(texts.get(chunk.id, "") for chunk in chunks)


def write_srt(records: list[dict[str, Any]], path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    blocks: list[str] = []
    for index, record in enumerate(records, start=1):
        if not record.get("translation"):
            continue
        blocks.append(
            f"{index}\n{srt_timestamp(record['start'])} --> {srt_timestamp(record['end'])}\n"
            f"{record['translation']}\n"
        )
    path.write_text("\n".join(blocks), encoding="utf-8")
    return path


def condense_english(text: str, clients: Clients, logger: logging.Logger, segment_id: str) -> str:
    """Ask the LLM for a shorter ENGLISH sentence; never let it write target text."""
    words = text.split()
    fallback = " ".join(words[: max(4, int(len(words) * 0.7))])
    system = (
        "Shorten the following English sentence for a dubbing time slot. Keep the facts, names, "
        "numbers and terminology. Return ONLY JSON: {\"text\": \"...\"}. Output English only."
    )
    result = clients.llm.ask_json(system, text, {"text": fallback}, stage="condense", segment_id=segment_id)
    candidate = str(result.get("text", "")).strip() if isinstance(result, dict) else ""
    if not candidate or len(candidate) >= len(text) or any(ord(char) > 127 for char in candidate):
        return fallback
    logger.info("English source condensed", extra={"stage": "condense", "segment_id": segment_id, "from": len(text), "to": len(candidate)})
    return candidate


def translate_with_truncation_check(clients: Clients, english: str, lang: str, script: str, segment_id: str) -> dict[str, Any]:
    result = clients.translate.translate(english, lang, script=script, segment_id=segment_id)
    for _ in range(2):
        if not result.get("truncated"):
            break
        budget = max(256, len(english) * 6)
        result = clients.translate.translate(english, lang, script=script, segment_id=segment_id, max_output_tokens=budget)
    return result


def build_context(settings: Settings, logger: logging.Logger, clients: Clients, report: Report) -> Context:
    meta = probe(settings.input)
    report.set_input(meta)
    work_key = digest({"input": str(settings.input), "size": settings.input.stat().st_size})
    wav16 = settings.work_dir / f"{work_key}_16k.wav"
    extract_wav(settings.input, wav16)
    audio, sr = read_wav(wav16)
    intervals = detect_speech(audio, sr)
    logger.info("speech detected", extra={"stage": "vad", "intervals": len(intervals), "audio_s": round(len(audio) / sr, 2)})
    chunks = build_chunks(intervals)
    logger.info("chunks built", extra={"stage": "chunk", "chunks": len(chunks), "max_s": round(max((c.duration for c in chunks), default=0), 2)})

    texts: dict[str, str] = {}
    with ThreadPoolExecutor(max_workers=settings.max_workers) as pool:
        futures = {}
        for chunk in chunks:
            chunk_wav = settings.work_dir / f"{work_key}_{chunk.id}.wav"
            slice_wav(wav16, chunk_wav, chunk.start, chunk.end)
            future = pool.submit(clients.transcribe.transcribe, chunk_wav, "en", segment_id=chunk.id)
            futures[future] = chunk.id
        for future in as_completed(futures):
            chunk_id = futures[future]
            try:
                texts[chunk_id] = future.result()
            except Exception as exc:
                logger.error("chunk transcription failed", extra={"stage": "transcribe", "chunk_id": chunk_id, "error": str(exc)})
                texts[chunk_id] = ""

    scores = {chunk.id: pitch_score(audio[int(chunk.start * sr) : int(chunk.end * sr)], sr) for chunk in chunks}
    labels_list = cluster_speakers(list(scores.values()))
    speaker_count = len(set(labels_list)) or 1
    logger.info("speaker count resolved", extra={"stage": "speaker", "count": speaker_count})
    speaker_labels = {chunk.id: label for chunk, label in zip(chunks, labels_list)}
    transcript = build_segments(chunks, texts, speaker_labels, clients.llm, logger)
    retimed = retime_segments_to_onsets(transcript.segments, audio, sr)
    if retimed:
        logger.info("segment starts snapped to speech onsets", extra={
            "stage": "segment", "retimed": retimed,
        })
    transcript_path = settings.out / "transcript.en.json"
    transcript_path.write_text(json.dumps(transcript.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
    report.set_transcript(transcript.to_dict())
    logger.info("transcript written", extra={"stage": "segment", "segments": len(transcript.segments), "path": str(transcript_path)})

    glossary = build_glossary(ordered_transcript_text(chunks, texts), settings.glossary, clients.llm, logger)
    original_audio = extract_audio_48k(settings.input, settings.work_dir / f"{work_key}_original48k.wav")
    return Context(
        settings=settings, logger=logger, clients=clients, report=report, meta=meta,
        wav16=wav16, audio=audio, sr=sr, transcript=transcript, glossary=glossary,
        voice_overrides=load_voice_overrides(settings.voices), original_audio=original_audio,
        intervals=intervals, speaker_count=speaker_count,
    )


def run_language(ctx: Context, lang: str) -> dict[str, Any]:
    settings, logger, clients = ctx.settings, ctx.logger, ctx.clients
    started = time.perf_counter()
    lang_dir = settings.out / lang
    lang_dir.mkdir(parents=True, exist_ok=True)
    work = lang_dir / ".work"
    work.mkdir(parents=True, exist_ok=True)
    usage = {"translation_tokens": 0, "tts_chars": 0, "qa_audio_s": 0.0}
    retries = 0
    records: list[dict[str, Any]] = []
    placements: list[Placement] = []

    speakers = sorted({segment.speaker for segment in ctx.transcript.segments})
    voice_plans = {
        speaker: choose_voice(
            lang, speaker, settings.style or "", ctx.voice_overrides, clients.llm, logger,
            speaker_count=ctx.speaker_count,
            single_voice_gender=settings.voice_gender,
            segment_id=f"speaker_{speaker}",
        )
        for speaker in speakers
    }
    logger.info("voice plans selected", extra={
        "stage": "voice", "lang": lang, "speaker_count": ctx.speaker_count,
        "voice_gender_choice": settings.voice_gender if ctx.speaker_count == 1 else None,
        "voices": sorted({plan.voice for plan in voice_plans.values()}),
    })

    for segment in ctx.transcript.segments:
        target_s = max(0.2, segment.end - segment.start)
        voice = voice_plans[segment.speaker]
        english = ctx.glossary.english_side(segment.text)
        record: dict[str, Any] = {
            "id": segment.id, "start": segment.start, "end": segment.end,
            "source_text": segment.text, "speaker": segment.speaker,
            "voice": voice.voice, "translation": "", "audio_duration_s": 0.0,
            "speed": 1.0, "fit_action": "", "qa": None, "retries": 0,
            "status": "failed", "error": "",
        }
        fitted_path: Path | None = None
        for attempt in range(1, settings.max_seg_attempts + 1):
            try:
                translated = translate_with_truncation_check(clients, english, lang, settings.script, segment.id)
                translation = str(translated["translation"]).strip()
                usage["translation_tokens"] += int(translated.get("usage", {}).get("completion_tokens", 0))
                if not translation:
                    raise RuntimeError("Indic-Translate returned empty text")

                synth = clients.speak.speak(translation, voice.voice, lang, voice.style or None, segment_id=segment.id)
                usage["tts_chars"] += len(translation)
                synth_path = work / f"{segment.id}_take{attempt}.wav"
                synth_path.write_bytes(synth)
                audio, sr = read_wav(synth_path, target_sr=24000)
                plan = plan_fit(len(audio) / max(sr, 1), target_s)
                record["fit_action"] = plan.action

                if plan.action == "condense" and attempt < settings.max_seg_attempts:
                    english = condense_english(segment.text, clients, logger, segment.id)
                    record["retries"] += 1
                    retries += 1
                    logger.info("retrying segment after duration overflow", extra={"stage": "timing", "segment_id": segment.id, "attempt": attempt})
                    continue

                fitted, speed = apply_fit(audio, sr, target_s, plan)
                fitted_path = work / f"{segment.id}_fit{attempt}.wav"
                write_wav(fitted_path, fitted, sr)
                record.update({"speed": round(speed, 4), "audio_duration_s": round(len(fitted) / sr, 3)})

                qa_wav = work / f"{segment.id}_qa{attempt}.wav"
                audio16, sr16 = read_wav(fitted_path, target_sr=16000)
                write_wav(qa_wav, audio16, sr16)
                back = clients.transcribe.transcribe(qa_wav, lang, segment_id=f"{segment.id}_qa")
                usage["qa_audio_s"] += target_s
                qa = assess(translation, back)
                record["qa"] = qa.to_dict()
                record["back_transcript"] = back
                if not qa.passed and attempt < settings.max_seg_attempts:
                    english = condense_english(segment.text, clients, logger, segment.id)
                    record["retries"] += 1
                    retries += 1
                    logger.warning("retrying segment after QA failure", extra={
                        "stage": "qa", "segment_id": segment.id, "attempt": attempt, "reason": qa.reason,
                    })
                    continue

                record.update({"translation": translation, "status": "ok" if qa.passed else "ok_qa_flagged"})
                if not qa.passed:
                    logger.warning("QA flagged segment after retries", extra={"stage": "qa", "segment_id": segment.id, "reason": qa.reason})
                break
            except Exception as exc:
                record["error"] = f"{type(exc).__name__}: {exc}"
                record["retries"] += 1
                retries += 1
                logger.error("segment attempt failed", extra={
                    "stage": "segment", "lang": lang, "segment_id": segment.id,
                    "attempt": attempt, "error": record["error"],
                })
                if attempt < settings.max_seg_attempts:
                    time.sleep(min(2.0, 0.4 * attempt) + random.uniform(0, 0.2))

        if fitted_path and record["translation"]:
            placements.append(Placement(segment.start, segment.end, fitted_path))
        else:
            record["status"] = "skipped"
            logger.warning("segment skipped", extra={"stage": "segment", "lang": lang, "segment_id": segment.id, "reason": record["error"] or "no usable audio"})
        records.append(record)

    segments_path = lang_dir / f"segments.{lang}.json"
    segments_path.write_text(json.dumps({
        "language": lang, "voice_plans": {str(k): v.to_dict() for k, v in voice_plans.items()},
        "segments": records,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    write_srt(records, lang_dir / f"subtitles.{lang}.srt")

    mixed = build_audio_track(
        placements, ctx.original_audio, work / "mixed.wav", ctx.meta["duration"], logger,
        work_dir=work, source_intervals=ctx.intervals,
    )
    video_out = mux_video(settings.input, mixed, lang_dir / f"video.{lang}.mp4", ctx.meta["duration"])

    # Independent sync checks: waveform onsets and ffprobe stream alignment.
    try:
        dubbed_audio, dubbed_sr = read_wav(work / "speech_only.wav", target_sr=16000)
        sync = measure_segment_sync(ctx.audio, ctx.sr, dubbed_audio, dubbed_sr, records)
        alignment = measure_stream_alignment(video_out).to_dict()
    except Exception as exc:  # pragma: no cover - diagnostic only
        logger.warning("sync measurement failed", extra={"stage": "sync", "lang": lang, "error": str(exc)})
        sync = {"measured": 0, "max_abs_ms": None, "mean_abs_ms": None, "skipped": [], "offsets_ms": []}
        alignment = {"aligned": False, "error": str(exc)}
    logger.info("sync measured", extra={
        "stage": "sync", "lang": lang, "measured": sync["measured"],
        "max_offset_ms": sync["max_abs_ms"], "stream_aligned": alignment.get("aligned"),
    })

    qa_records = [r for r in records if r.get("qa")]
    cer_values = [r["qa"]["cer"] for r in qa_records]
    cost = cost_breakdown(usage["qa_audio_s"], usage["translation_tokens"], usage["tts_chars"])
    elapsed = time.perf_counter() - started
    logger.info("language complete", extra={
        "stage": "language", "lang": lang, "status": "ok", "segments": len(records),
        "elapsed_s": round(elapsed, 2), "cost_inr": cost["total_inr"],
    })
    return {
        "status": "ok",
        "output_duration_s": ctx.meta["duration"],
        "speaker_count": ctx.speaker_count,
        "voice_policy": "single" if ctx.speaker_count == 1 else "two_speaker_auto",
        "voice_gender_choice": settings.voice_gender if ctx.speaker_count == 1 else None,
        "voices_used": sorted({plan.voice for plan in voice_plans.values()}),
        "video": str(video_out.relative_to(settings.out)),
        "subtitles": str((lang_dir / f"subtitles.{lang}.srt").relative_to(settings.out)),
        "segments_file": str(segments_path.relative_to(settings.out)),
        "total_segments": len(records),
        "dubbed_segments": sum(1 for r in records if r["status"].startswith("ok")),
        "skipped_segments": sum(1 for r in records if r["status"] == "skipped"),
        "max_start_offset_ms": sync["max_abs_ms"] or 0,
        "mean_start_offset_ms": sync["mean_abs_ms"] or 0,
        "sync_measured_segments": sync["measured"],
        "sync_offsets_ms": sync["offsets_ms"],
        "sync_per_segment": sync["per_segment"],
        "stream_alignment": alignment,
        "speed_violations": sum(1 for r in records if r.get("speed") and not (0.85 <= r["speed"] <= 1.20)),
        "mean_cer": round(sum(cer_values) / max(1, len(cer_values)), 4),
        "qa_passed": sum(1 for r in qa_records if r["qa"]["passed"]),
        "qa_failed": sum(1 for r in qa_records if not r["qa"]["passed"]),
        "retries": retries,
        "latency_s": round(elapsed, 3),
        "cost": cost,
        "segments": records,
    }


def cleanup_intermediates(settings: Settings, work_key: str) -> None:
    for path in settings.work_dir.glob(f"{work_key}_*"):
        try:
            path.unlink()
        except OSError:
            pass
    for lang in settings.langs:
        work = settings.out / lang / ".work"
        if work.exists():
            shutil.rmtree(work, ignore_errors=True)


def run_pipeline(settings: Settings, logger: logging.Logger | None = None) -> dict[str, Any]:
    logger = logger or setup_logging(settings.log_level)
    clients = Clients(settings, logger)
    report = Report(settings)
    started = time.perf_counter()
    try:
        # Validate keys up front so a missing key fails clearly instead of mid-run.
        clients.settings.transcribe_key()
        clients.settings.translate_key()
        clients.settings.speak_key()
        ctx = build_context(settings, logger, clients, report)
        with ThreadPoolExecutor(max_workers=settings.max_workers) as pool:
            futures = {pool.submit(run_language, ctx, lang): lang for lang in settings.langs}
            for future in as_completed(futures):
                lang = futures[future]
                try:
                    report.add_language(lang, future.result())
                except Exception as exc:
                    logger.exception("language failed", extra={"stage": "language", "lang": lang})
                    report.add_language(lang, {
                        "status": "failed", "error": f"{type(exc).__name__}: {exc}",
                        "latency_s": round(time.perf_counter() - started, 3),
                    })
    except Exception as exc:
        logger.exception("pipeline failed", extra={"stage": "pipeline"})
        report.fail_global(exc)
    result = report.finish(settings, clients, time.perf_counter() - started, logger=logger)
    if not settings.keep_intermediate:
        try:
            cleanup_intermediates(settings, digest({"input": str(settings.input), "size": settings.input.stat().st_size}))
        except OSError:
            pass
    return result
