"""Chunking, sentence segmentation and timestamp allocation (unit-testable)."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any

from .clients import LLMClient
from .config import CHUNK_TARGET_S, MAX_TRANSCRIBE_WINDOW_S
from .vad import SpeechInterval

SENTENCE_BOUNDARY = re.compile(r"(?<=[.!?।])\s+|\s*[;]\s+|\n+")


@dataclass(frozen=True)
class Chunk:
    id: str
    start: float
    end: float
    intervals: tuple[SpeechInterval, ...]

    @property
    def duration(self) -> float:
        return self.end - self.start

    def to_dict(self) -> dict:
        return {"id": self.id, "start": round(self.start, 3), "end": round(self.end, 3),
                "intervals": [i.to_dict() for i in self.intervals]}


@dataclass
class Segment:
    id: str
    chunk_id: str
    start: float
    end: float
    text: str
    speaker: int = 0

    def to_dict(self) -> dict:
        return {
            "id": self.id, "chunk_id": self.chunk_id,
            "start": round(self.start, 3), "end": round(self.end, 3),
            "text": self.text, "speaker": self.speaker,
        }


@dataclass
class Transcript:
    segments: list[Segment] = field(default_factory=list)
    chunks: list[Chunk] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "language": "en",
            "segments": [s.to_dict() for s in self.segments],
            "chunks": [c.to_dict() for c in self.chunks],
        }


def split_long_interval(interval: SpeechInterval, limit: float) -> list[SpeechInterval]:
    if interval.duration <= limit:
        return [interval]
    parts: list[SpeechInterval] = []
    start = interval.start
    while start < interval.end - 1e-3:
        end = min(interval.end, start + limit)
        parts.append(SpeechInterval(start, end))
        start = end
    return parts


def build_chunks(
    intervals: list[SpeechInterval],
    *,
    target_s: float = CHUNK_TARGET_S,
    max_s: float = MAX_TRANSCRIBE_WINDOW_S,
    gap_break_s: float = 0.9,
) -> list[Chunk]:
    """Group speech intervals into transcribe-sized chunks, never exceeding max_s."""
    expanded: list[SpeechInterval] = []
    for interval in intervals:
        expanded.extend(split_long_interval(interval, min(target_s, max_s)))
    chunks: list[Chunk] = []
    current: list[SpeechInterval] = []
    start = 0.0

    def flush() -> None:
        nonlocal current, start
        if current:
            chunks.append(Chunk(f"c{len(chunks) + 1:03d}", start, current[-1].end, tuple(current)))
            current = []

    for interval in expanded:
        if interval.duration > max_s:  # defensive: split_long_interval should prevent this
            flush()
            for part in split_long_interval(interval, max_s):
                chunks.append(Chunk(f"c{len(chunks) + 1:03d}", part.start, part.end, (part,)))
            continue
        if not current:
            start = interval.start
            current.append(interval)
            continue
        gap = interval.start - current[-1].end
        if current[-1].end - start + interval.duration > min(target_s, max_s) or gap > gap_break_s:
            flush()
            start = interval.start
        current.append(interval)
    flush()
    return chunks


def split_sentences(text: str) -> list[str]:
    text = text.strip()
    if not text:
        return []
    pieces = [piece.strip() for piece in SENTENCE_BOUNDARY.split(text) if piece.strip()]
    merged: list[str] = []
    for piece in pieces:
        if merged and len(piece) < 12:
            merged[-1] = f"{merged[-1]} {piece}"
        else:
            merged.append(piece)
    return merged or [text]


def _token_count(text: str) -> int:
    return len(re.findall(r"\w+", text, flags=re.UNICODE))


def llm_split(text: str, llm: LLMClient, logger: logging.Logger, segment_id: str = "") -> list[str]:
    """Let the LLM segment English text, with a strict content-coverage check."""
    fallback = split_sentences(text)
    if not text.strip() or not llm.enabled:
        return fallback
    system = (
        "You split an English transcript into sentence-like segments for dubbing. "
        "Return ONLY JSON: {\"segments\": [\"...\", \"...\"]}. "
        "Keep every word in the original order. Do not translate, rewrite, add or remove content. "
        "Join fragments that belong to the same sentence."
    )
    result = llm.ask_json(system, text, {"segments": fallback}, stage="segment", segment_id=segment_id)
    pieces = result.get("segments") if isinstance(result, dict) else None
    if not isinstance(pieces, list):
        return fallback
    cleaned = [str(p).strip() for p in pieces if str(p).strip()]
    if not cleaned:
        return fallback
    source_tokens, split_tokens = _token_count(text), sum(_token_count(p) for p in cleaned)
    if abs(source_tokens - split_tokens) > max(2, source_tokens * 0.05):
        logger.warning("LLM segmentation changed content; using deterministic split",
                       extra={"stage": "segment", "segment_id": segment_id})
        return fallback
    return cleaned


def allocate_timings(start: float, end: float, pieces: list[str]) -> list[tuple[float, float]]:
    """Allocate a chunk window across its pieces proportional to character count."""
    if not pieces:
        return []
    total = max(1e-6, end - start)
    weights = [float(max(1, len(piece))) for piece in pieces]
    weight_sum = float(sum(weights))
    allocated: list[tuple[float, float]] = []
    cursor = start
    for index, weight in enumerate(weights):
        if index == len(weights) - 1:
            piece_end = end
        else:
            piece_end = min(end, cursor + total * weight / weight_sum)
        allocated.append((round(cursor, 3), round(piece_end, 3)))
        cursor = piece_end
    return allocated


def build_segments(
    transcript_chunks: list[Chunk],
    texts: dict[str, str],
    speaker_labels: dict[str, int],
    llm: LLMClient,
    logger: logging.Logger,
) -> Transcript:
    segments: list[Segment] = []
    for chunk in transcript_chunks:
        text = texts.get(chunk.id, "").strip()
        if not text:
            logger.warning("empty transcript for chunk; skipping", extra={"stage": "segment", "chunk_id": chunk.id})
            continue
        pieces = llm_split(text, llm, logger, segment_id=chunk.id)
        timings = allocate_timings(chunk.start, chunk.end, pieces)
        speaker = speaker_labels.get(chunk.id, 0)
        for index, (piece, (start, end)) in enumerate(zip(pieces, timings), start=1):
            segments.append(Segment(
                id=f"{chunk.id}_s{index:02d}", chunk_id=chunk.id,
                start=start, end=end, text=piece, speaker=speaker,
            ))
    return Transcript(segments=segments, chunks=transcript_chunks)
