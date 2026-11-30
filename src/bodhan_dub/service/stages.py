"""Stage handlers and DAG planning for CPU/API-separated jobs.

The one-shot ``pipeline`` task remains the compatibility path. Jobs created
with ``settings.execution_mode = "stages"`` instead use a durable DAG:

    source_prep (cpu) -> source_asr (api) -> language:<lang> (api, per language)
                                      -> finalize (cpu)

Each stage stores bounded intermediates in the object store and records the
result in job metadata so dependent tasks can be scheduled only when their
prerequisites complete.
"""

from __future__ import annotations

import copy
import json
import logging
import mimetypes
import time
from dataclasses import fields
from pathlib import Path
from typing import TYPE_CHECKING, Any

from bodhan_dub.accounting import SOURCE_ASR, CostLedger
from bodhan_dub.clients import Clients
from bodhan_dub.config import Settings
from bodhan_dub.glossary import Glossary, build_glossary
from bodhan_dub.language import run_language
from bodhan_dub.media import extract_audio_48k, extract_wav, slice_wav, wav_info
from bodhan_dub.report import Report
from bodhan_dub.retries import stage_retry
from bodhan_dub.rewrite import rewrite_segments
from bodhan_dub.segmentation import (
    Chunk, SegmentationConfig, Segment, Transcript, build_chunks, build_segments,
)
from bodhan_dub.source import distributed_transcript_excerpt
from bodhan_dub.speaker import SpeakerDetection, identify_speakers_from_file
from bodhan_dub.state import JobState
from bodhan_dub.sync import retime_segments_to_onsets_from_file
from bodhan_dub.translation import load_job_overrides
from bodhan_dub.vad import SpeechInterval, detect_speech_file
from bodhan_dub.voices import load_voice_overrides

from .adapters import validate_object_key
from .models import Job, Task, TaskKind, TaskStatus
from .validation import validate_probe

if TYPE_CHECKING:  # pragma: no cover - annotations only
    from .worker import HandlerContext

__all__ = [
    "build_stage_tasks",
    "finalize_handler",
    "language_handler",
    "source_asr_handler",
    "source_prep_handler",
]

_logger = logging.getLogger("bodhan_dub.service.stages")


def _json_bytes(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")


def _write_json(path: Path, value: Any) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(_json_bytes(value))
    return path


def _stage_key(job_id: str, name: str) -> str:
    key = f"stages/{job_id}/{name}"
    validate_object_key(key)
    return key


def _artifact_key(job_id: str, relative: str) -> str:
    key = f"artifacts/{job_id}/{relative}"
    validate_object_key(key)
    return key


def _download(ctx: "HandlerContext", key: str, destination: Path) -> Path:
    validate_object_key(key)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(ctx.objects.get(key))
    return destination


def _put_object(ctx: "HandlerContext", key: str, path: Path) -> None:
    validate_object_key(key)
    content_type = mimetypes.guess_type(path.name)[0]
    ctx.objects.put(key, path.read_bytes(), content_type=content_type)


def _settings_from_job(ctx: "HandlerContext", input_path: Path, out_dir: Path) -> Settings:
    allowed = {item.name for item in fields(Settings)}
    overrides = {
        key: value for key, value in ctx.job.settings.items()
        if key in allowed and key not in {
            "input", "out", "work_dir", "cache_dir", "langs", "job_id",
            "execution_mode",
        }
    }
    return Settings(
        input=input_path,
        out=out_dir,
        langs=list(ctx.job.langs),
        job_id=ctx.job.id,
        work_dir=ctx.temp_dir / "work",
        cache_dir=ctx.temp_dir / "cache",
        **overrides,
    )


def _clients(settings: Settings, logger: logging.Logger, ledger: CostLedger) -> Clients:
    try:
        return Clients(settings, logger, ledger)
    except TypeError:
        clients = Clients(settings, logger)
        if hasattr(clients, "ledger"):
            clients.ledger = ledger
        return clients


def _chunk_from_dict(value: dict[str, Any]) -> Chunk:
    intervals = tuple(
        SpeechInterval(float(item["start"]), float(item["end"]))
        for item in value.get("intervals", [])
    )
    return Chunk(
        str(value["id"]), float(value["start"]), float(value["end"]), intervals
    )


def _transcript_from_dict(value: dict[str, Any]) -> Transcript:
    return Transcript(
        segments=[Segment(**dict(item)) for item in value.get("segments", [])],
        chunks=[_chunk_from_dict(item) for item in value.get("chunks", [])],
        config=dict(value.get("segmentation") or {}),
    )


def _speaker_from_dict(value: dict[str, Any]) -> SpeakerDetection:
    return SpeakerDetection(
        speaker_count=int(value.get("speaker_count", 1)),
        speakers={str(key): dict(item) for key, item in (value.get("speakers") or {}).items()},
        assignments=[
            (float(item["start"]), float(item["end"]), int(item["speaker"]))
            for item in value.get("assignments", [])
        ],
        diagnostics=dict(value.get("diagnostics") or {}),
        fallback=str(value.get("fallback") or ""),
    )


def _retry_settings(settings: Settings) -> dict[str, Any]:
    return {
        "base_delay_s": settings.retry_base_delay_s,
        "max_delay_s": settings.retry_max_delay_s,
    }


def build_stage_tasks(job: Job, settings: dict[str, Any], *, now: float | None = None) -> list[Task]:
    """Create the durable CPU/API task DAG for one job."""
    timestamp = time.time() if now is None else float(now)
    prep = Task(
        job_id=job.id, kind=TaskKind.SOURCE_PREP, profile="cpu",
        status=TaskStatus.QUEUED, created_at=timestamp, updated_at=timestamp,
        available_at=timestamp, payload={"job_id": job.id, "input_key": job.input_key},
    )
    asr = Task(
        job_id=job.id, kind=TaskKind.SOURCE_ASR, profile="api",
        status=TaskStatus.QUEUED, created_at=timestamp, updated_at=timestamp,
        available_at=timestamp, depends_on=[prep.id],
        payload={"job_id": job.id, "depends_on": [prep.id]},
    )
    languages: list[Task] = []
    for lang in job.langs:
        task = Task(
            job_id=job.id, kind=TaskKind.LANGUAGE, profile="api",
            status=TaskStatus.QUEUED, created_at=timestamp, updated_at=timestamp,
            available_at=timestamp, depends_on=[asr.id],
            payload={"job_id": job.id, "lang": lang, "depends_on": [asr.id]},
        )
        languages.append(task)
    finalize = Task(
        job_id=job.id, kind=TaskKind.FINALIZE, profile="cpu",
        status=TaskStatus.QUEUED, created_at=timestamp, updated_at=timestamp,
        available_at=timestamp,
        depends_on=[task.id for task in languages],
        payload={
            "job_id": job.id,
            "depends_on": [task.id for task in languages],
        },
    )
    return [prep, asr, *languages, finalize]


def source_prep_handler(ctx: "HandlerContext") -> dict[str, Any] | None:
    """CPU: ingest, validate, extract bounded audio, VAD and stable chunks."""
    key = ctx.job.input_key or str(ctx.task.payload.get("input_key") or "")
    validate_object_key(key)
    ctx.checkpoint()
    declared = int(ctx.objects.head(key).get("size", 0) or 0)
    if declared > ctx.config.temp_max_bytes:
        raise ValueError("input object exceeds temporary disk budget")
    data = ctx.objects.get(key)
    input_path = ctx.temp_dir / "input" / (Path(key).name or "input.bin")
    input_path.parent.mkdir(parents=True, exist_ok=True)
    input_path.write_bytes(data)
    probe_meta = validate_probe(input_path, ctx.config)
    settings = _settings_from_job(ctx, input_path, ctx.temp_dir / "out")
    settings.work_dir.mkdir(parents=True, exist_ok=True)

    wav16 = settings.work_dir / "audio16.wav"
    extract_wav(input_path, wav16)
    sr, frames, duration = wav_info(wav16)
    intervals = detect_speech_file(
        wav16, sr,
        noise_percentile=settings.vad_noise_percentile,
        peak_percentile=settings.vad_peak_percentile,
        min_contrast_db=settings.vad_min_contrast_db,
        stationary_std_db=settings.vad_stationary_std_db,
        click_max_s=settings.vad_click_max_s,
        click_crest_db=settings.vad_click_crest_db,
        max_flatness=settings.vad_max_flatness,
    )
    chunks = build_chunks(intervals)
    chunks_path = _write_json(settings.work_dir / "chunks.json", {
        "chunks": [chunk.to_dict() for chunk in chunks],
        "audio_sr": sr, "audio_frames": frames, "audio_duration_s": duration,
    })
    original = extract_audio_48k(input_path, settings.work_dir / "original48k.wav")

    keys = {
        "audio_key": _stage_key(ctx.job.id, "audio16.wav"),
        "chunks_key": _stage_key(ctx.job.id, "chunks.json"),
    }
    _put_object(ctx, keys["audio_key"], wav16)
    _put_object(ctx, keys["chunks_key"], chunks_path)
    if original is not None:
        keys["original_key"] = _stage_key(ctx.job.id, "original48k.wav")
        _put_object(ctx, keys["original_key"], original)
    ctx.checkpoint()
    return {
        "status": "partial", "stage": "source_prep", "progress": 0.15,
        "metadata": {"stages": {"source_prep": {
            **keys,
            "meta": {k: v for k, v in probe_meta.items() if k != "streams"},
            "audio_sr": sr, "audio_frames": frames, "audio_duration_s": duration,
            "chunk_count": len(chunks),
        }}},
    }


def source_asr_handler(ctx: "HandlerContext") -> dict[str, Any] | None:
    """API: transcribe bounded chunks and build reusable English source context."""
    prepared = (ctx.job.metadata.get("stages") or {}).get("source_prep") or {}
    if not prepared:
        raise RuntimeError("source_prep stage metadata missing")
    work = ctx.temp_dir / "work"
    work.mkdir(parents=True, exist_ok=True)
    audio_path = _download(ctx, prepared["audio_key"], work / "audio16.wav")
    chunks_path = _download(ctx, prepared["chunks_key"], work / "chunks.json")
    payload = json.loads(chunks_path.read_text(encoding="utf-8"))
    chunks = [_chunk_from_dict(item) for item in payload["chunks"]]
    sr = int(payload["audio_sr"])
    frames = int(payload["audio_frames"])
    duration = float(payload["audio_duration_s"])

    settings = _settings_from_job(ctx, ctx.temp_dir / "input" / "input.bin", ctx.temp_dir / "out")
    ledger = CostLedger(ctx.job.id)
    clients = _clients(settings, _logger, ledger)
    ctx.checkpoint()
    clients.settings.transcribe_key()
    clients.settings.translate_key()
    clients.settings.speak_key()

    texts: dict[str, str] = {}
    for chunk in chunks:
        ctx.checkpoint()
        chunk_wav = work / f"{chunk.id}.wav"
        slice_wav(audio_path, chunk_wav, chunk.start, chunk.end)
        texts[chunk.id] = stage_retry(
            SOURCE_ASR,
            lambda attempt, c=chunk, path=chunk_wav: clients.transcribe.transcribe(
                path, "en", segment_id=c.id
            ),
            attempts=settings.max_transcribe_attempts,
            ledger=ledger, logger=_logger, segment_id=chunk.id, language="en",
            logical_id=f"en:{chunk.id}:source_transcribe", **_retry_settings(settings),
        )
    intervals = [interval for chunk in chunks for interval in chunk.intervals]
    speakers = identify_speakers_from_file(audio_path, sr, intervals, settings, logger=_logger)
    config = SegmentationConfig.from_settings(settings)
    raw_transcript = build_segments(
        chunks, texts, None, clients.llm, _logger,
        config=config, split_with_llm=False, speaker_map=speakers,
    )
    transcript = copy.deepcopy(raw_transcript)
    rewrite = rewrite_segments(
        transcript.segments, clients.llm, _logger,
        max_tokens=settings.cleanup_max_tokens,
    )
    for segment in transcript.segments:
        segment.text = rewrite.texts.get(segment.id, segment.text)
    retime_segments_to_onsets_from_file(raw_transcript.segments, audio_path, sr)
    retime_segments_to_onsets_from_file(transcript.segments, audio_path, sr)
    glossary = build_glossary(
        distributed_transcript_excerpt(chunks, texts),
        settings.glossary, clients.llm, _logger,
    )
    source_payload = {
        "meta": dict(prepared["meta"]), "work_key": ctx.job.id,
        "audio_sr": sr, "audio_frames": frames, "audio_duration_s": duration,
        "intervals": [item.to_dict() for item in intervals],
        "chunks": [chunk.to_dict() for chunk in chunks],
        "transcript": transcript.to_dict(), "raw_transcript": raw_transcript.to_dict(),
        "raw_texts": texts, "glossary": {
            "terms": glossary.terms, "user_terms": glossary.user_terms,
        },
        "speakers": speakers.to_dict(),
        "speaker_count": speakers.speaker_count,
        "voice_overrides": load_voice_overrides(settings.voices),
        "translation_overrides": load_job_overrides(settings.translation_overrides),
    }
    source_path = _write_json(work / "source.json", source_payload)
    source_key = _stage_key(ctx.job.id, "source.json")
    _put_object(ctx, source_key, source_path)
    ctx.checkpoint()
    return {
        "status": "partial", "stage": "source_asr", "progress": 0.35,
        "metadata": {
            "stages": {"source_asr": {"source_key": source_key}},
            "stage_stats": {"source_asr": ledger.summary()},
        },
    }


def _restore_source(
    payload: dict[str, Any], *, audio_path: Path, original_path: Path | None
) -> Any:
    from bodhan_dub.source import SourceData  # local import avoids a cycle

    glossary_value = payload.get("glossary") or {}
    return SourceData(
        meta=dict(payload["meta"]),
        work_key=str(payload.get("work_key") or ""),
        wav16=audio_path,
        audio_sr=int(payload.get("audio_sr", 16000)),
        audio_frames=int(payload.get("audio_frames", 0)),
        audio_duration_s=float(payload.get("audio_duration_s", 0)),
        intervals=[
            SpeechInterval(float(item["start"]), float(item["end"]))
            for item in payload.get("intervals", [])
        ],
        chunks=[_chunk_from_dict(item) for item in payload.get("chunks", [])],
        transcript=_transcript_from_dict(payload["transcript"]),
        raw_transcript=_transcript_from_dict(payload["raw_transcript"]),
        raw_texts=dict(payload.get("raw_texts") or {}),
        glossary=Glossary(
            terms=list(glossary_value.get("terms") or []),
            user_terms=list(glossary_value.get("user_terms") or []),
        ),
        original_audio=original_path,
        speakers=_speaker_from_dict(payload.get("speakers") or {}),
        speaker_count=int(payload.get("speaker_count", 1)),
        voice_overrides=dict(payload.get("voice_overrides") or {}),
        translation_overrides=dict(payload.get("translation_overrides") or {}),
    )


def language_handler(ctx: "HandlerContext") -> dict[str, Any] | None:
    """API: translate, synthesize and QA one target language."""
    lang = str(ctx.task.payload.get("lang") or "").lower()
    if not lang:
        raise ValueError("language task is missing its language")
    prepared = (ctx.job.metadata.get("stages") or {}).get("source_prep") or {}
    asr = (ctx.job.metadata.get("stages") or {}).get("source_asr") or {}
    if not prepared or not asr:
        raise RuntimeError("source stages have not completed")
    work = ctx.temp_dir / "work"
    work.mkdir(parents=True, exist_ok=True)
    audio_path = _download(ctx, prepared["audio_key"], work / "audio16.wav")
    original_path = None
    if prepared.get("original_key"):
        original_path = _download(ctx, prepared["original_key"], work / "original48k.wav")
    source_path = _download(ctx, asr["source_key"], work / "source.json")
    payload = json.loads(source_path.read_text(encoding="utf-8"))
    source = _restore_source(payload, audio_path=audio_path, original_path=original_path)

    out_dir = ctx.temp_dir / "out"
    out_dir.mkdir(parents=True, exist_ok=True)
    settings = _settings_from_job(ctx, ctx.temp_dir / "input" / "input.bin", out_dir)
    # The source stage owns the input file; the language stage only needs the
    # settings shape for segment/timing work.
    settings.input = audio_path.parent / "input.bin"
    ledger = CostLedger(ctx.job.id)
    clients = _clients(settings, _logger, ledger)
    ctx.checkpoint()
    state = JobState(
        out_dir, ctx.job.id, [lang],
        [str(segment.id) for segment in source.transcript.segments],
        resume=bool(getattr(settings, "resume", False)),
    )
    result = run_language(source, lang, settings, clients, ledger, state, _logger)
    ctx.checkpoint()

    artifacts: dict[str, str] = {}
    staged: list[tuple[str, bytes, str | None]] = []
    for path in sorted(out_dir.rglob("*")):
        if not path.is_file() or ".work" in path.parts or ".state" in path.parts:
            continue
        relative = path.relative_to(out_dir).as_posix()
        key = _artifact_key(ctx.job.id, relative)
        artifacts[relative] = key
        staged.append((key, path.read_bytes(), mimetypes.guess_type(path.name)[0]))
    written: list[str] = []
    try:
        for key, body, content_type in staged:
            ctx.objects.put(key, body, content_type=content_type)
            written.append(key)
    except BaseException:
        for key in written:
            try:
                ctx.objects.delete(key)
            except Exception:
                pass
        raise
    status = "failed" if str(result.get("status")) == "failed" else "partial"
    return {
        "status": status, "stage": f"language:{lang}", "progress": 0.8,
        "partial": True,
        "artifacts": artifacts,
        "metadata": {
            "language_results": {lang: result},
            "stage_stats": {lang: ledger.summary()},
        },
    }


def _stats_from_summaries(summaries: dict[str, dict[str, Any]]) -> dict[str, Any]:
    totals = {"audio_seconds": 0.0, "translated_tokens": 0, "tts_chars": 0}
    for summary in summaries.values():
        for name in totals:
            totals[name] += float((summary.get("totals") or {}).get(name, 0) or 0)
    as_dict = {
        "calls": 0, "retries": 0, "cache_hits": 0, "cache_misses": 0,
        "provider_requests": 0, "billable_calls": 0, "failed_requests": 0,
        "latency_s": 0.1, "audio_seconds": totals["audio_seconds"],
        "translated_tokens": int(totals["translated_tokens"]),
        "tts_chars": int(totals["tts_chars"]),
    }
    return as_dict


def finalize_handler(ctx: "HandlerContext") -> dict[str, Any] | None:
    """CPU: aggregate language results into the v2 report and upload it."""
    prepared = (ctx.job.metadata.get("stages") or {}).get("source_prep") or {}
    asr = (ctx.job.metadata.get("stages") or {}).get("source_asr") or {}
    languages = dict(ctx.job.metadata.get("language_results") or {})
    if not prepared or not asr or not languages:
        raise RuntimeError("stage results are incomplete")
    source_path = _download(ctx, asr["source_key"], ctx.temp_dir / "source.json")
    source_payload = json.loads(source_path.read_text(encoding="utf-8"))
    settings = _settings_from_job(ctx, ctx.temp_dir / "input.bin", ctx.temp_dir / "out")
    settings.out.mkdir(parents=True, exist_ok=True)
    report = Report(
        settings, job_id=ctx.job.id,
        content_hash=ctx.job.content_hash, config_hash=ctx.job.config_hash,
        model_versions={
            "transcribe": getattr(settings, "transcribe_model_version", "1"),
            "translate": getattr(settings, "translate_model_version", "1"),
            "speak": getattr(settings, "speak_model_version", "1"),
            "cache_schema": getattr(settings, "cache_schema_version", "v4"),
        },
    )
    report.set_input(dict(prepared.get("meta") or {}))
    report.set_speakers(dict(source_payload.get("speakers") or {}))
    report.set_transcript(
        dict(source_payload.get("raw_transcript") or {}),
        cleaned=dict(source_payload.get("transcript") or {}),
    )
    for lang, payload in languages.items():
        report.add_language(lang, payload)
    stats = _stats_from_summaries(dict(ctx.job.metadata.get("stage_stats") or {}))
    clients = type("StageClients", (), {
        "transcribe": type("StatsHolder", (), {"stats": type("Stats", (), {
            "as_dict": staticmethod(lambda: stats),
        })()})(),
        "translate": type("StatsHolder", (), {"stats": type("Stats", (), {
            "as_dict": staticmethod(lambda: stats),
        })()})(),
        "speak": type("StatsHolder", (), {"stats": type("Stats", (), {
            "as_dict": staticmethod(lambda: stats),
        })()})(),
    })()
    result = report.finish(
        settings, clients, float(ctx.job.metadata.get("stage_elapsed_s") or 0.0),
        ledger=None, logger=_logger,
    )
    report_key = _artifact_key(ctx.job.id, "report.json")
    _put_object(ctx, report_key, report.path)
    ctx.checkpoint()
    status = {
        "ok": "succeeded", "warned": "warned", "failed": "failed",
    }.get(str(result["run"]["status"]), "succeeded")
    return {
        "status": status, "stage": "finalize", "progress": 1.0,
        "artifacts": {"report.json": report_key},
        "metadata": {"final_report": {
            "status": result["run"]["status"],
            "quality_gate_summary": result["run"].get("quality_gate_summary"),
        }},
    }
