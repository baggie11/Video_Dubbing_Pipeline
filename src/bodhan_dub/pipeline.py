"""Orchestration: stages, per-language isolation, retries and reporting."""

from __future__ import annotations

import copy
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

from .accounting import QA_ASR, SOURCE_ASR, CostLedger
from .audio_mix import Placement, build_audio_track
from .audio_validation import validate_audio_file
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
    time_stretch,
    trim_silence,
    write_wav,
)
from .qa import assess, qa_plan
from .report import Report, cost_breakdown
from .rewrite import rewrite_segments
from .retries import stage_retry
from .segmentation import Chunk, SegmentationConfig, Transcript, build_chunks, build_segments
from .speaker import SpeakerDetection, identify_speakers
from .state import JobState
from .sync import measure_segment_sync, measure_stream_alignment, retime_segments_to_onsets
from .translation_guard import (
    load_job_overrides,
    normalize_english_for_translation,
    resolve_translation_override,
    validate_translation,
)
from .timing import apply_fit, plan_fit
from .vad import SpeechInterval, detect_speech
from .voices import choose_voice, load_voice_overrides


class SynthesisValidationError(RuntimeError):
    status = 500
    code = "invalid_audio"


class TranslationValidationError(RuntimeError):
    status = 422
    code = "invalid_translation"


class SpeedLimitError(RuntimeError):
    status = 422
    code = "speed_limit_exceeded"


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
    raw_texts: dict[str, str]
    glossary: Glossary
    voice_overrides: dict[str, Any]
    original_audio: Path | None
    intervals: list[SpeechInterval]
    speakers: SpeakerDetection
    speaker_count: int
    ledger: CostLedger
    state: JobState
    job_translation_overrides: dict[str, str]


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


def keep_translation_on_record(
    record: dict[str, Any],
    translation: str,
    english: str,
    notes: list[str] | None = None,
) -> None:
    """Store target text as soon as Indic-Translate returns it.

    A later stage (TTS, timing fit, QA) may still fail or skip the segment. The
    reviewed translation is billable, deterministic output and must not vanish
    from segments.json / translations_review.json because of that.
    """
    record["translation"] = translation
    record["expected_text"] = english
    record["expected_translated_text"] = translation
    if notes is not None:
        record["translation_notes"] = list(notes)


def condense_english(
    text: str,
    clients: Clients,
    logger: logging.Logger,
    segment_id: str,
    target_s: float | None = None,
) -> str:
    """Ask the LLM for a shorter ENGLISH sentence; never let it write target text."""
    words = text.split()
    fillers = {"blah", "blah,", "um", "um,", "uh", "uh,", "well", "well,"}
    if len(words) > 2 and words[0].strip(",.").lower() in fillers:
        words = words[1:]
    keep = len(words) if len(words) <= 4 else max(2, int(len(words) * 0.7))
    fallback = " ".join(words[:keep]).strip()
    if target_s is not None and target_s < 2.0 and len(words) > 2:
        fallback = " ".join(words[: max(2, len(words) - 1)])
    system = (
        "Shorten the following English sentence for a dubbing time slot. Keep the facts, names, "
        "numbers and terminology. Return ONLY JSON: {\"text\": \"...\"}. Output English only."
    )
    if target_s is not None:
        system += f" Aim for about {max(1, round(target_s))} seconds of speech."
    result = clients.llm.ask_json(system, text, {"text": fallback}, stage="condense", segment_id=segment_id)
    candidate = str(result.get("text", "")).strip() if isinstance(result, dict) else ""
    if not candidate or len(candidate) >= len(text) or any(ord(char) > 127 for char in candidate):
        return fallback
    logger.info("English source condensed", extra={
        "stage": "condense", "segment_id": segment_id,
        "from": len(text), "to": len(candidate), "target_s": target_s,
    })
    return candidate


def translate_with_truncation_check(clients: Clients, english: str, lang: str, script: str, segment_id: str) -> dict[str, Any]:
    # Spoken values like "one twenty" are read as 20 by the translation model;
    # send canonical digits while keeping the cleaned English record untouched.
    translation_input = normalize_english_for_translation(english)
    result = clients.translate.translate(translation_input, lang, script=script, segment_id=segment_id)
    for _ in range(2):
        if not result.get("truncated"):
            break
        budget = max(256, len(translation_input) * 6)
        result = clients.translate.translate(
            translation_input, lang, script=script, segment_id=segment_id, max_output_tokens=budget
        )
    return result


def _stage_retry_settings(settings: Settings) -> dict[str, Any]:
    return {
        "base_delay_s": settings.retry_base_delay_s,
        "max_delay_s": settings.retry_max_delay_s,
    }


def translate_segment(
    ctx: Context,
    english: str,
    lang: str,
    segment_id: str,
    source_text: str | None = None,
) -> tuple[str, int, list[str]]:
    raw_english = source_text if source_text is not None else english

    def call(_: int) -> tuple[str, int]:
        result = translate_with_truncation_check(ctx.clients, english, lang, ctx.settings.script, segment_id)
        text = str(result.get("translation", "")).strip()
        if not text:
            raise RuntimeError("Indic-Translate returned empty text")
        return text, int(result.get("usage", {}).get("completion_tokens", 0))

    text, tokens = stage_retry(
        "translation", call,
        attempts=ctx.settings.max_translate_attempts,
        ledger=ctx.ledger,
        logger=ctx.logger,
        segment_id=segment_id,
        language=lang,
        logical_id=f"{lang}:{segment_id}:translation",
        **_stage_retry_settings(ctx.settings),
    )
    text, override_source = resolve_translation_override(
        segment_id, raw_english, text, ctx.job_translation_overrides
    )
    notes = validate_translation(raw_english, text, lang)
    if override_source:
        notes.append(f"translation_override:{override_source}")
    blocking = [note for note in notes if note.startswith("error_")]
    if blocking:
        raise TranslationValidationError("; ".join(blocking))
    ctx.state.set(
        lang, segment_id, "TRANSLATED",
        translation=text, source_text=raw_english, translation_notes=notes,
    )
    return text, tokens, notes


def synthesize_segment(
    ctx: Context,
    translation: str,
    voice: str,
    style: str | None,
    lang: str,
    segment_id: str,
    synth_path: Path,
) -> Path:
    def call(_: int) -> Path:
        audio = ctx.clients.speak.speak(
            translation, voice, lang, style, segment_id=segment_id,
        )
        synth_path.write_bytes(audio)
        validation = validate_audio_file(synth_path, expected_sr=24000)
        if not validation.passed:
            raise SynthesisValidationError(f"synthesized audio invalid: {validation.reason}")
        return synth_path

    path = stage_retry(
        "tts", call,
        attempts=ctx.settings.max_synth_attempts,
        ledger=ctx.ledger,
        logger=ctx.logger,
        segment_id=segment_id,
        language=lang,
        logical_id=f"{lang}:{segment_id}:tts:{voice}",
        **_stage_retry_settings(ctx.settings),
    )
    ctx.state.set(lang, segment_id, "SYNTHESIZED", voice=voice, synth=str(path))
    return path


def transcribe_for_qa(
    ctx: Context,
    qa_wav: Path,
    lang: str,
    segment_id: str,
) -> str:
    def call(_: int) -> str:
        try:
            return ctx.clients.transcribe.transcribe(qa_wav, lang, segment_id=f"{segment_id}_qa", qa=True)
        except TypeError:  # compatibility with older/mocked transcribe clients
            return ctx.clients.transcribe.transcribe(qa_wav, lang, segment_id=f"{segment_id}_qa")

    return stage_retry(
        QA_ASR, call,
        attempts=ctx.settings.max_transcribe_attempts,
        ledger=ctx.ledger,
        logger=ctx.logger,
        segment_id=segment_id,
        language=lang,
        logical_id=f"{lang}:{segment_id}:qa_transcribe",
        **_stage_retry_settings(ctx.settings),
    )


def build_context(settings: Settings, logger: logging.Logger, clients: Clients, report: Report, ledger: CostLedger) -> Context:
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
            future = pool.submit(
                stage_retry,
                SOURCE_ASR,
                lambda attempt, c=chunk, p=chunk_wav: clients.transcribe.transcribe(
                    p, "en", segment_id=c.id
                ),
                attempts=settings.max_transcribe_attempts,
                ledger=ledger,
                logger=logger,
                segment_id=chunk.id,
                language="en",
                logical_id=f"en:{chunk.id}:source_transcribe",
                **_stage_retry_settings(settings),
            )
            futures[future] = chunk.id
        for future in as_completed(futures):
            chunk_id = futures[future]
            try:
                texts[chunk_id] = future.result()
            except Exception as exc:
                logger.error("chunk transcription failed", extra={"stage": SOURCE_ASR, "chunk_id": chunk_id, "error": str(exc)})
                texts[chunk_id] = ""

    speakers = identify_speakers(audio, sr, intervals, settings, logger=logger)
    speaker_count = speakers.speaker_count
    report.set_speakers(speakers.to_dict())
    config = SegmentationConfig.from_settings(settings)
    raw_transcript = build_segments(
        chunks, texts, None, clients.llm, logger,
        config=config, split_with_llm=False, speaker_map=speakers,
    )
    # Timing is already correct here. Rewrite only the text inside each segment;
    # segment ids and their VAD-derived windows are left untouched.
    transcript = copy.deepcopy(raw_transcript)
    rewrite = rewrite_segments(
        transcript.segments, clients.llm, logger,
        max_tokens=settings.cleanup_max_tokens,
    )
    for segment in transcript.segments:
        segment.text = rewrite.texts.get(segment.id, segment.text)
    rewrite_stats = {
        "enabled": bool(getattr(clients.llm, "enabled", False)),
        "max_tokens": settings.cleanup_max_tokens,
        "strategy": "batched_segment_rewrite",
        "segments": len(rewrite.results),
        "batches": len(rewrite.batches),
        "llm_calls": rewrite.calls,
        "changed": sum(1 for result in rewrite.results.values() if result.changed),
        "raw_chars": sum(result.raw_chars for result in rewrite.results.values()),
        "cleaned_chars": sum(result.rewritten_chars for result in rewrite.results.values()),
        "fallbacks": sum(
            1 for result in rewrite.results.values()
            if result.reason.startswith("rejected")
            or result.reason in {"empty_llm_output", "batch_parse_failed"}
        ),
        "segments_detail": {
            segment_id: result.to_dict() for segment_id, result in rewrite.results.items()
        },
    }
    retime_segments_to_onsets(raw_transcript.segments, audio, sr)
    retimed = retime_segments_to_onsets(transcript.segments, audio, sr)
    if retimed:
        logger.info("segment starts snapped to speech onsets", extra={"stage": "segment", "retimed": retimed})
    raw_path = settings.out / "transcript.en.json"
    raw_path.write_text(json.dumps(raw_transcript.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
    cleaned_path = settings.out / "transcript.en.cleaned.json"
    cleaned_path.write_text(json.dumps(transcript.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
    report.set_transcript(
        raw_transcript.to_dict(), cleaned=transcript.to_dict(), cleanup=rewrite_stats,
    )
    logger.info("transcripts written", extra={
        "stage": "segment", "segments": len(transcript.segments),
        "batches": len(rewrite.batches),
        "raw_path": str(raw_path), "cleaned_path": str(cleaned_path),
    })

    glossary = build_glossary(
        " ".join(segment.text for segment in transcript.segments),
        settings.glossary, clients.llm, logger,
    )
    original_audio = extract_audio_48k(settings.input, settings.work_dir / f"{work_key}_original48k.wav")
    return Context(
        settings=settings, logger=logger, clients=clients, report=report, meta=meta,
        wav16=wav16, audio=audio, sr=sr, transcript=transcript, raw_texts=texts, glossary=glossary,
        voice_overrides=load_voice_overrides(settings.voices), original_audio=original_audio,
        intervals=intervals, speakers=speakers, speaker_count=speaker_count, ledger=ledger,
        job_translation_overrides=load_job_overrides(settings.translation_overrides),
        state=JobState(
            settings.out, settings.job_id, settings.langs,
            [segment.id for segment in transcript.segments], resume=settings.resume,
        ),
    )


def _reuse_fitted(ctx: Context, lang: str, segment_id: str) -> Path | None:
    raw = ctx.state.get(lang, segment_id).get("fitted", "")
    if not raw:
        return None
    path = Path(raw)
    if not path.is_absolute():
        path = ctx.settings.out / path
    return path if path.exists() else None


def process_segment(
    ctx: Context,
    lang: str,
    segment: Any,
    voice: Any,
    sample_reasons: dict[str, str],
    available_target_s: float,
) -> dict[str, Any]:
    settings = ctx.settings
    segment_id = segment.id
    started = time.perf_counter()
    lang_dir = settings.out / lang
    work = lang_dir / ".work"
    fitted_rel = f"{lang}/.work/{segment_id}_fit.wav"
    fitted_path = work / f"{segment_id}_fit.wav"

    record: dict[str, Any] = {
        "id": segment_id, "start": segment.start, "end": segment.end,
        "source_text": segment.text,
        "raw_source_text": ctx.raw_texts.get(segment.chunk_id, ""),
        "speaker": segment.speaker,
        "voice": voice.voice, "translation": "", "expected_text": "",
        "translation_notes": [],
        "audio_duration_s": 0.0, "speed": 1.0, "fit_action": "", "placed_s": 0.0,
        "qa": None, "qa_status": "not_selected", "qa_reason": "",
        "expected_translated_text": "", "back_transcript": "",
        "similarity": None, "audio_validation": None,
        "translation_status": "missing", "tts_input_chars": 0,
        "retries": 0, "retries_by_stage": {}, "status": "failed", "error": "",
        "cached_stages": [], "processing_s": 0.0,
    }
    retries_by_stage: dict[str, int] = {}
    english = ctx.glossary.english_side(segment.text)
    record["expected_text"] = english
    target_s = max(0.2, segment.end - segment.start)

    state = ctx.state.get(lang, segment_id)
    translation = str(state.get("translation", "")) if ctx.settings.resume else ""
    record["translation_notes"] = list(state.get("translation_notes") or [])
    reused = _reuse_fitted(ctx, lang, segment_id)
    synth_path = work / f"{segment_id}_synth.wav"
    speed = 1.0

    try:
        if translation and ctx.state.reached(lang, segment_id, "TRANSLATED"):
            record["cached_stages"].append("translation")
        else:
            translation, tokens, notes = translate_segment(
                ctx, english, lang, segment_id, source_text=segment.text,
            )
            record["translation_tokens"] = tokens
            record["translation_notes"] = notes
        keep_translation_on_record(record, translation, english, record["translation_notes"])

        if reused and ctx.state.reached(lang, segment_id, "SYNTHESIZED"):
            record["cached_stages"].append("tts")
            fitted_path = reused
            fitted_rel = str(fitted_path.relative_to(settings.out)).replace("\\", "/")
            record["placed_s"] = round(record.get("audio_duration_s") or target_s, 3)
        else:
            for timing_attempt in range(1, settings.max_seg_attempts + 1):
                record["tts_input_chars"] += len(translation)
                synth_path = synthesize_segment(
                    ctx, translation, voice.voice, voice.style or None, lang, segment_id, synth_path,
                )
                audio_raw, sr_raw = read_wav(synth_path, target_sr=24000)

                if settings.fit_policy == "raw-overlap":
                    fitted, _ = trim_silence(audio_raw)
                    speed = 1.0
                    record["fit_action"] = "raw_synth_no_stretch"
                elif settings.fit_policy == "speedfit-no-overlap":
                    fit_target_s = max(0.2, available_target_s)
                    trimmed, _ = trim_silence(audio_raw)
                    fitted_s = len(trimmed) / max(sr_raw, 1)
                    speed = max(1.0, fitted_s / fit_target_s)
                    if speed > settings.max_speed + 1e-6:
                        shortened = ""
                        if timing_attempt < settings.max_seg_attempts:
                            shortened = condense_english(
                                segment.text, ctx.clients, ctx.logger, segment_id,
                                target_s=fit_target_s,
                            )
                        if shortened.strip() and shortened.strip() != str(segment.text).strip():
                            retries_by_stage["timing"] = retries_by_stage.get("timing", 0) + 1
                            record["retries"] += 1
                            record["source_condensed"] = shortened
                            english = ctx.glossary.english_side(shortened)
                            translation, tokens, notes = translate_segment(
                                ctx, english, lang, segment_id, source_text=segment.text,
                            )
                            record["translation_tokens"] = record.get("translation_tokens", 0) + tokens
                            keep_translation_on_record(
                                record, translation, english,
                                list(notes) + ["warn_source_condensed"],
                            )
                            continue
                        raise SpeedLimitError(
                            f"segment needs {speed:.3f}x to fit {fit_target_s:.2f}s "
                            f"(max {settings.max_speed:.3f}x)"
                        )
                    fitted = time_stretch(trimmed, sr_raw, speed)
                    target_samples = int(round(fit_target_s * sr_raw))
                    if len(fitted) < target_samples:
                        fitted = np.pad(fitted, (0, target_samples - len(fitted)))
                    else:
                        fitted = fitted[:target_samples]
                    record["fit_action"] = "bounded_speed_up"
                else:
                    plan = plan_fit(len(audio_raw) / max(sr_raw, 1), target_s)
                    record["fit_action"] = plan.action
                    if plan.action == "condense" and timing_attempt < settings.max_seg_attempts:
                        shortened = condense_english(
                            segment.text, ctx.clients, ctx.logger, segment_id, target_s=target_s,
                        )
                        if shortened.strip() and shortened.strip() != str(segment.text).strip():
                            retries_by_stage["timing"] = retries_by_stage.get("timing", 0) + 1
                            record["retries"] += 1
                            record["source_condensed"] = shortened
                            english = ctx.glossary.english_side(shortened)
                            translation, tokens, notes = translate_segment(
                                ctx, english, lang, segment_id, source_text=segment.text,
                            )
                            record["translation_tokens"] = record.get("translation_tokens", 0) + tokens
                            keep_translation_on_record(
                                record, translation, english,
                                list(notes) + ["warn_source_condensed"],
                            )
                            continue
                    fitted, speed = apply_fit(audio_raw, sr_raw, target_s, plan)

                write_wav(fitted_path, fitted, sr_raw)
                record["placed_s"] = round(len(fitted) / sr_raw, 3)
                fitted_rel = str(fitted_path.relative_to(settings.out)).replace("\\", "/")
                break

        expected_duration_s = (
            None if settings.fit_policy == "raw-overlap"
            else (available_target_s if settings.fit_policy == "speedfit-no-overlap" else target_s)
        )
        validation = validate_audio_file(
            fitted_path, expected_sr=24000, expected_duration_s=expected_duration_s,
            duration_tolerance_s=0.5,
        )
        record["audio_validation"] = validation.to_dict()
        if not validation.passed:
            ctx.state.fail(lang, segment_id, "FAILED", validation.reason)
            raise SynthesisValidationError(f"fitted audio invalid: {validation.reason}")
        ctx.state.set(lang, segment_id, "VALIDATED", fitted=fitted_rel, translation=translation)

        audio, sr = read_wav(fitted_path, target_sr=24000)
        record.update({
            "speed": round(speed, 4),
            "audio_duration_s": round(len(audio) / sr, 3),
            "placed_s": round(len(audio) / sr, 3),
        })

        synth_flags: dict[str, str] = {}
        if validation.peak >= 0.995:
            synth_flags[segment_id] = "high_peak"
        qa_reason = sample_reasons.get(segment_id)
        if not validation.passed:
            qa_reason = "audio_validation_failed"
        needs_qa = settings.qa_mode != "off" and bool(qa_reason)
        record["qa_reason"] = qa_reason or ""

        if needs_qa:
            prior = ctx.state.get(lang, segment_id) if settings.resume else {}
            if ctx.state.reached(lang, segment_id, "VALIDATED") and prior.get("qa"):
                qa_data = dict(prior["qa"])
                record["cached_stages"].append("qa")
            else:
                qa_wav = work / f"{segment_id}_qa.wav"
                audio16, sr16 = read_wav(fitted_path, target_sr=16000)
                write_wav(qa_wav, audio16, sr16)
                back = transcribe_for_qa(ctx, qa_wav, lang, segment_id)
                qa = assess(translation, back)
                qa_data = qa.to_dict()
                ctx.state.set(lang, segment_id, "VALIDATED", qa=qa_data, back_transcript=back)
            record["qa"] = qa_data
            record["back_transcript"] = qa_data.get("back_transcript", "")
            record["similarity"] = qa_data.get("similarity")
            record["qa_status"] = "passed" if qa_data.get("passed") else "failed"
            if not qa_data.get("passed"):
                ctx.state.fail(lang, segment_id, "QA_FAILED", str(qa_data.get("reason", "QA failed")))
            else:
                ctx.state.set(lang, segment_id, "COMPLETED")
        else:
            record["qa_status"] = "skipped"
            ctx.state.set(lang, segment_id, "COMPLETED")

        keep_translation_on_record(record, translation, english, record["translation_notes"])
        record["status"] = "ok" if record["qa_status"] != "failed" else "ok_qa_flagged"
    except Exception as exc:
        record["status"] = "skipped"
        code = str(getattr(exc, "code", "") or "")
        record["error"] = f"{code}: {exc}" if code else f"{type(exc).__name__}: {exc}"
        ctx.state.fail(lang, segment_id, "FAILED", record["error"])
        ctx.logger.error("segment attempt failed", extra={
            "stage": "segment", "lang": lang, "segment_id": segment_id,
            "error": record["error"],
        })
    finally:
        record["translation_status"] = (
            "ok" if str(record.get("translation", "")).strip() else "missing"
        )
        record["retries_by_stage"] = retries_by_stage
        record["processing_s"] = round(time.perf_counter() - started, 3)
    return record


def run_language(ctx: Context, lang: str) -> dict[str, Any]:
    settings, logger, clients = ctx.settings, ctx.logger, ctx.clients
    started = time.perf_counter()
    lang_dir = settings.out / lang
    lang_dir.mkdir(parents=True, exist_ok=True)
    work = lang_dir / ".work"
    work.mkdir(parents=True, exist_ok=True)
    usage = {"translation_tokens": 0, "tts_chars": 0, "qa_audio_s": 0.0}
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

    sample_reasons = qa_plan(
        [segment.id for segment in ctx.transcript.segments],
        mode=settings.qa_mode,
        sample_rate=settings.qa_sample_rate,
        sampling=settings.qa_sampling,
        seed=settings.qa_seed,
    )

    ordered_segments = list(ctx.transcript.segments)
    available_targets: dict[str, float] = {}
    for index, segment in enumerate(ordered_segments):
        next_start = (
            float(ordered_segments[index + 1].start)
            if index + 1 < len(ordered_segments)
            else float(ctx.meta["duration"])
        )
        available_targets[segment.id] = max(0.2, next_start - float(segment.start))

    futures: list[Any] = []
    with ThreadPoolExecutor(max_workers=settings.max_segment_workers) as pool:
        for segment in ordered_segments:
            futures.append(pool.submit(
                process_segment, ctx, lang, segment, voice_plans[segment.speaker],
                sample_reasons, available_targets[segment.id],
            ))
        processed = [future.result() for future in futures]

    for segment, record in zip(ctx.transcript.segments, processed):
        records.append(record)
        usage["translation_tokens"] += int(record.get("translation_tokens", 0))
        if "tts" not in record.get("cached_stages", []):
            usage["tts_chars"] += int(record.get("tts_input_chars", 0))
        if record.get("qa") and "qa" not in record.get("cached_stages", []):
            usage["qa_audio_s"] += max(0.2, segment.end - segment.start)
        fitted = work / f"{segment.id}_fit.wav"
        if record["status"].startswith("ok") and fitted.exists():
            placements.append(Placement(segment.start, segment.end, fitted))

    segments_path = lang_dir / f"segments.{lang}.json"
    segments_path.write_text(json.dumps({
        "language": lang, "job_id": settings.job_id,
        "voice_plans": {str(k): v.to_dict() for k, v in voice_plans.items()},
        "qa_mode": settings.qa_mode,
        "segments": records,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    write_srt(records, lang_dir / f"subtitles.{lang}.srt")

    translation_review_path = lang_dir / f"translations_review.{lang}.json"
    translation_review_path.write_text(json.dumps({
        "language": lang,
        "source_cleaned_transcript": str(settings.out / "transcript.en.cleaned.json"),
        "fit_policy": settings.fit_policy,
        "max_speed": settings.max_speed,
        "entries": [
            {
                "id": record["id"],
                "start": record["start"],
                "end": record["end"],
                "source_text": record["source_text"],
                "translation": record["translation"],
                "status": (
                    "missing_translation"
                    if not str(record.get("translation", "")).strip()
                    else "needs_attention"
                    if any(note.startswith("error_") for note in record.get("translation_notes", []))
                    else "review"
                ),
                "notes": record.get("translation_notes", []),
            }
            for record in records
        ],
    }, ensure_ascii=False, indent=2), encoding="utf-8")

    mixed = build_audio_track(
        placements, ctx.original_audio, work / "mixed.wav", ctx.meta["duration"], logger,
        work_dir=work, source_intervals=ctx.intervals,
    )
    video_out = mux_video(settings.input, mixed, lang_dir / f"video.{lang}.mp4", ctx.meta["duration"])

    try:
        dubbed_audio, dubbed_sr = read_wav(work / "speech_only.wav", target_sr=16000)
        sync = measure_segment_sync(ctx.audio, ctx.sr, dubbed_audio, dubbed_sr, records)
        alignment = measure_stream_alignment(video_out).to_dict()
    except Exception as exc:  # pragma: no cover - diagnostic only
        logger.warning("sync measurement failed", extra={"stage": "sync", "lang": lang, "error": str(exc)})
        sync = {"measured": 0, "max_abs_ms": None, "mean_abs_ms": None, "skipped": [], "offsets_ms": [], "per_segment": []}
        alignment = {"aligned": False, "error": str(exc)}
    logger.info("sync measured", extra={
        "stage": "sync", "lang": lang, "measured": sync["measured"],
        "max_offset_ms": sync["max_abs_ms"], "stream_aligned": alignment.get("aligned"),
    })

    overlaps = sum(
        1 for first, second in zip(records, records[1:])
        if float(first.get("start", 0)) + float(first.get("placed_s") or 0)
        > float(second.get("start", 0)) + 0.001
    )
    qa_records = [r for r in records if r.get("qa")]
    cer_values = [r["qa"]["cer"] for r in qa_records if "cer" in r["qa"]]
    cost = cost_breakdown(usage["qa_audio_s"], usage["translation_tokens"], usage["tts_chars"])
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
        "output_duration_s": ctx.meta["duration"],
        "speaker_count": ctx.speaker_count,
        "voice_policy": "single" if ctx.speaker_count == 1 else "two_speaker_auto",
        "voice_gender_choice": settings.voice_gender if ctx.speaker_count == 1 else None,
        "voices_used": sorted({plan.voice for plan in voice_plans.values()}),
        "video": str(video_out.relative_to(settings.out)),
        "subtitles": str((lang_dir / f"subtitles.{lang}.srt").relative_to(settings.out)),
        "segments_file": str(segments_path.relative_to(settings.out)),
        "translation_review": str(translation_review_path.relative_to(settings.out)),
        "fit_policy": settings.fit_policy,
        "max_speed": settings.max_speed,
        "overlaps": overlaps,
        "total_segments": len(records),
        "dubbed_segments": sum(1 for r in records if r["status"].startswith("ok")),
        "skipped_segments": sum(1 for r in records if r["status"] == "skipped"),
        "missing_translations": sum(
            1 for r in records if r.get("translation_status") == "missing"
        ),
        "skipped_with_translation": sum(
            1 for r in records
            if r.get("status") == "skipped" and str(r.get("translation", "")).strip()
        ),
        "max_start_offset_ms": sync["max_abs_ms"] or 0,
        "mean_start_offset_ms": sync["mean_abs_ms"] or 0,
        "sync_measured_segments": sync["measured"],
        "sync_offsets_ms": sync["offsets_ms"],
        "sync_per_segment": sync["per_segment"],
        "stream_alignment": alignment,
        "speed_violations": sum(
            1 for r in records
            if r.get("speed") and (
                r["speed"] > settings.max_speed + 1e-6
                or (settings.fit_policy == "stretch" and r["speed"] < 0.85)
            )
        ),
        "mean_cer": round(sum(cer_values) / max(1, len(cer_values)), 4),
        "qa_mode": settings.qa_mode,
        "qa_calls": len(qa_records),
        "qa_passed": sum(1 for r in qa_records if r["qa"].get("passed")),
        "qa_failed": sum(1 for r in qa_records if not r["qa"].get("passed")),
        "qa_skipped": sum(1 for r in records if r.get("qa_status") == "skipped"),
        "audio_validation_failures": sum(
            1 for r in records if r.get("audio_validation") and not r["audio_validation"].get("passed")
        ),
        "retries": sum(int(r.get("retries", 0)) for r in records),
        "retries_by_stage": retries_by_stage,
        "avg_segment_processing_s": round(
            sum(float(r.get("processing_s", 0)) for r in records) / max(1, len(records)), 3
        ),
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
    if settings.keep_intermediate or settings.resume:
        return
    for lang in settings.langs:
        work = settings.out / lang / ".work"
        if work.exists():
            shutil.rmtree(work, ignore_errors=True)


def run_pipeline(settings: Settings, logger: logging.Logger | None = None) -> dict[str, Any]:
    logger = logger or setup_logging(settings.log_level)
    ledger = CostLedger(settings.job_id)
    try:
        clients = Clients(settings, logger, ledger)
    except TypeError:  # compatibility with test doubles using the old 2-arg constructor
        clients = Clients(settings, logger)
        if hasattr(clients, "ledger"):
            clients.ledger = ledger
    report = Report(settings, job_id=settings.job_id)
    started = time.perf_counter()
    try:
        # Validate keys up front so a missing key fails clearly instead of mid-run.
        clients.settings.transcribe_key()
        clients.settings.translate_key()
        clients.settings.speak_key()
        ctx = build_context(settings, logger, clients, report, ledger)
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
        ctx.state.mark_finished()
    except Exception as exc:
        logger.exception("pipeline failed", extra={"stage": "pipeline"})
        report.fail_global(exc)
    result = report.finish(
        settings, clients, time.perf_counter() - started, ledger=ledger, logger=logger,
    )
    if not settings.keep_intermediate:
        try:
            cleanup_intermediates(settings, digest({"input": str(settings.input), "size": settings.input.stat().st_size}))
        except OSError:
            pass
    return result
