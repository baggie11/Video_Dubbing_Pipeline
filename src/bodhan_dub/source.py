"""Source-video ingest: probe, VAD, ASR, English cleanup and glossary.

This stage is language-agnostic. It produces the cleaned English transcript and
all source-derived artefacts that every target language reuses, so the more
expensive source work is done exactly once per job.
"""

from __future__ import annotations

import copy
import json
import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .accounting import SOURCE_ASR
from .clients import Clients, digest
from .config import Settings
from .glossary import Glossary, build_glossary
from .media import (
    extract_audio_48k, extract_wav, probe, read_wav, slice_wav, wav_info,
)
from .report import Report
from .retries import stage_retry
from .rewrite import rewrite_segments
from .segmentation import Chunk, SegmentationConfig, Transcript, build_chunks, build_segments
from .speaker import SpeakerDetection, identify_speakers_from_file
from .sync import retime_segments_to_onsets_from_file
from .translation import load_job_overrides
from .vad import SpeechInterval, detect_speech_file
from .voices import load_voice_overrides


@dataclass
class SourceData:
    meta: dict[str, Any]
    work_key: str
    wav16: Path
    audio_sr: int
    audio_frames: int
    audio_duration_s: float
    intervals: list[SpeechInterval]
    chunks: list[Chunk]
    transcript: Transcript
    raw_transcript: Transcript
    raw_texts: dict[str, str]
    glossary: Glossary
    original_audio: Path | None
    speakers: SpeakerDetection
    speaker_count: int
    voice_overrides: dict[str, Any]
    translation_overrides: dict[str, str]


def ordered_transcript_text(chunks: list[Chunk], texts: dict[str, str]) -> str:
    """Join ASR results in chunk order, not concurrent completion order."""
    return " ".join(texts.get(chunk.id, "") for chunk in chunks)


def _distributed_indices(count: int, limit: int) -> list[int]:
    if count <= 0:
        return []
    if count <= limit:
        return list(range(count))
    if limit <= 1:
        return [0]
    return sorted({int(round(index * (count - 1) / (limit - 1))) for index in range(limit)})


def distributed_transcript_excerpt(
    chunks: list[Chunk],
    texts: dict[str, str],
    *,
    max_pieces: int = 48,
    max_chars: int = 12000,
) -> str:
    """Sample ASR text across the full timeline for glossary/style context."""
    pieces = [str(texts.get(chunk.id, "")).strip() for chunk in chunks]
    pieces = [piece for piece in pieces if piece]
    result: list[str] = []
    used = 0
    for index in _distributed_indices(len(pieces), max_pieces):
        piece = pieces[index]
        if used and used + len(piece) + 1 > max_chars:
            break
        result.append(piece)
        used += len(piece) + (1 if result else 0)
    return " ".join(result)


def distributed_segment_excerpt(
    segments: list[Any],
    *,
    limit: int = 20,
    max_chars: int = 3000,
) -> str:
    """Sample segment text across the timeline for style/voice selection."""
    pieces = [str(getattr(segment, "text", "")).strip() for segment in segments]
    pieces = [piece for piece in pieces if piece]
    result: list[str] = []
    used = 0
    for index in _distributed_indices(len(pieces), limit):
        piece = pieces[index]
        if used and used + len(piece) + 1 > max_chars:
            break
        result.append(piece)
        used += len(piece) + (1 if result else 0)
    return " ".join(result)


def _retry_settings(settings: Settings) -> dict[str, Any]:
    return {
        "base_delay_s": settings.retry_base_delay_s,
        "max_delay_s": settings.retry_max_delay_s,
    }


def load_source(
    settings: Settings,
    logger: logging.Logger,
    clients: Clients,
    report: Report,
    ledger: Any,
    *,
    speaker_detector: Any = None,
) -> SourceData:
    meta = probe(settings.input)
    report.set_input(meta)
    work_key = digest({"input": str(settings.input), "size": settings.input.stat().st_size})
    wav16 = settings.work_dir / f"{work_key}_16k.wav"
    extract_wav(settings.input, wav16)
    sr, audio_frames, audio_duration_s = wav_info(wav16)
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
    logger.info("speech detected", extra={
        "stage": "vad", "intervals": len(intervals),
        "audio_s": round(audio_duration_s, 2), "streamed": True,
    })
    chunks = build_chunks(intervals)
    logger.info("chunks built", extra={
        "stage": "chunk", "chunks": len(chunks),
        "max_s": round(max((chunk.duration for chunk in chunks), default=0), 2),
    })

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
                    p, "en", segment_id=c.id,
                ),
                attempts=settings.max_transcribe_attempts,
                ledger=ledger,
                logger=logger,
                segment_id=chunk.id,
                language="en",
                logical_id=f"en:{chunk.id}:source_transcribe",
                **_retry_settings(settings),
            )
            futures[future] = chunk.id
        for future in as_completed(futures):
            chunk_id = futures[future]
            try:
                texts[chunk_id] = future.result()
            except Exception as exc:
                logger.error("chunk transcription failed", extra={
                    "stage": SOURCE_ASR, "chunk_id": chunk_id, "error": str(exc),
                })
                texts[chunk_id] = ""

    detector = speaker_detector or identify_speakers_from_file
    if getattr(detector, "supports_file", False):
        speakers = detector(wav16, sr, intervals, settings, logger=logger)
    else:
        audio, audio_sr = read_wav(wav16)
        speakers = detector(audio, audio_sr, intervals, settings, logger=logger)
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
            segment_id: result.to_dict()
            for segment_id, result in rewrite.results.items()
        },
    }
    retime_segments_to_onsets_from_file(raw_transcript.segments, wav16, sr)
    retimed = retime_segments_to_onsets_from_file(transcript.segments, wav16, sr)
    if retimed:
        logger.info("segment starts snapped to speech onsets", extra={
            "stage": "segment", "retimed": retimed,
        })

    raw_path = settings.out / "transcript.en.json"
    cleaned_path = settings.out / "transcript.en.cleaned.json"
    raw_path.write_text(
        json.dumps(raw_transcript.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8",
    )
    cleaned_path.write_text(
        json.dumps(transcript.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8",
    )
    report.set_transcript(
        raw_transcript.to_dict(), cleaned=transcript.to_dict(), cleanup=rewrite_stats,
    )
    logger.info("transcripts written", extra={
        "stage": "segment", "segments": len(transcript.segments),
        "batches": len(rewrite.batches),
        "raw_path": str(raw_path), "cleaned_path": str(cleaned_path),
    })

    glossary = build_glossary(
        distributed_transcript_excerpt(chunks, texts),
        settings.glossary, clients.llm, logger,
    )
    original_audio = extract_audio_48k(
        settings.input, settings.work_dir / f"{work_key}_original48k.wav",
    )
    return SourceData(
        meta=meta,
        work_key=work_key,
        wav16=wav16,
        audio_sr=sr,
        audio_frames=audio_frames,
        audio_duration_s=audio_duration_s,
        intervals=intervals,
        chunks=chunks,
        transcript=transcript,
        raw_transcript=raw_transcript,
        raw_texts=texts,
        glossary=glossary,
        original_audio=original_audio,
        speakers=speakers,
        speaker_count=speaker_count,
        voice_overrides=load_voice_overrides(settings.voices),
        translation_overrides=load_job_overrides(settings.translation_overrides),
    )
