"""Chunking, sentence segmentation and timestamp allocation (unit-testable).

The default path is deterministic and sentence-aware. The LLM splitter remains
available as an explicit experimental override; it is never used by default.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any

from .clients import LLMClient
from .config import CHUNK_TARGET_S, MAX_TRANSCRIBE_WINDOW_S
from .vad import SpeechInterval

SENTENCE_BOUNDARY = re.compile(r"(?<=[.!?।])\s+|\s*[;]\s+|\n+")
CLAUSE_BOUNDARY = re.compile(r"(?<=[,])\s+|\s+\b(?:and|but|while|although|because|so)\b\s+", flags=re.I)
COMMA_BOUNDARY = re.compile(r"(?<=,)\s+")
# A capital followed by a lowercase letter is a plausible sentence start in
# unpunctuated ASR text. All-caps acronyms and single letters are deliberately
# excluded.
CAPITALISED_WORD_RE = re.compile(r"^[A-Z][a-z]")
NUMBER_TOKENS = {
    "zero", "one", "two", "three", "four", "five", "six", "seven", "eight",
    "nine", "ten", "eleven", "twelve", "thirteen", "fourteen", "fifteen",
    "sixteen", "seventeen", "eighteen", "nineteen", "twenty", "thirty",
    "forty", "fifty", "sixty", "seventy", "eighty", "ninety", "hundred",
    "thousand", "lakh", "crore",
}


@dataclass(frozen=True)
class SegmentationConfig:
    min_duration_s: float = 1.0
    max_duration_s: float = 12.0
    max_chars: int = 180
    min_chars: int = 12
    comma_split_chars: int = 120
    silence_threshold_s: float = 0.25
    boundary_padding_s: float = 0.08

    @classmethod
    def from_settings(cls, settings: Any) -> "SegmentationConfig":
        return cls(
            min_duration_s=getattr(settings, "min_segment_s", 1.0),
            max_duration_s=getattr(settings, "max_segment_s", 12.0),
            max_chars=getattr(settings, "max_text_chars", 180),
            comma_split_chars=getattr(settings, "comma_split_chars", 120),
            silence_threshold_s=getattr(settings, "segment_silence_threshold_s", 0.25),
            boundary_padding_s=getattr(settings, "boundary_padding_s", 0.08),
        )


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
        return {
            "id": self.id, "start": round(self.start, 3), "end": round(self.end, 3),
            "intervals": [i.to_dict() for i in self.intervals],
        }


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
    config: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "language": "en",
            "segments": [s.to_dict() for s in self.segments],
            "chunks": [c.to_dict() for c in self.chunks],
            "segmentation": self.config,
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


def _is_number_token(word: str) -> bool:
    token = word.strip(".,;:!?()[]\"'").lower()
    return token.isdigit() or token in NUMBER_TOKENS


def split_on_capitals(text: str, *, min_chars: int = 12) -> list[str]:
    """Split an unpunctuated ASR run before likely new sentences.

    This is only a fallback for text with no sentence-ending punctuation. A
    capital followed by a lowercase letter starts a new piece; number phrases
    such as "ninety one eighty degrees" are never broken apart.
    """
    words = text.split()
    if len(words) < 2:
        return [text] if text else []
    pieces: list[str] = []
    start = 0
    for index in range(1, len(words)):
        word = words[index]
        if not CAPITALISED_WORD_RE.match(word):
            continue
        candidate = " ".join(words[start:index])
        if len(candidate) < min_chars:
            continue
        if _is_number_token(words[index - 1]) and _is_number_token(word):
            continue
        pieces.append(candidate)
        start = index
    tail = " ".join(words[start:])
    if tail:
        pieces.append(tail)
    return pieces or [text]


def split_sentences(text: str, *, min_chars: int = 12) -> list[str]:
    text = text.strip()
    if not text:
        return []
    if SENTENCE_BOUNDARY.search(text):
        pieces = [piece.strip() for piece in SENTENCE_BOUNDARY.split(text) if piece.strip()]
    else:
        pieces = split_on_capitals(text, min_chars=min_chars)
    merged: list[str] = []
    for piece in pieces:
        if merged and len(piece) < min_chars:
            merged[-1] = f"{merged[-1]} {piece}"
        else:
            merged.append(piece)
    return merged or [text]


def merge_short_pieces(pieces: list[str], *, min_chars: int, max_chars: int) -> list[str]:
    """Combine unnecessarily short adjacent sentences without exceeding max_chars."""
    merged: list[str] = []
    for piece in pieces:
        if merged and (len(piece) < min_chars or len(merged[-1]) < min_chars):
            candidate = f"{merged[-1]} {piece}"
            if len(candidate) <= max_chars:
                merged[-1] = candidate
                continue
        merged.append(piece)
    return merged


def _capital_cut(words: list[str], limit: int, *, min_chars: int) -> int | None:
    """Latest capital-led word index that can end a piece without splitting a number."""
    for index in range(min(limit, len(words) - 1), 0, -1):
        if not CAPITALISED_WORD_RE.match(words[index]):
            continue
        if _is_number_token(words[index - 1]) and _is_number_token(words[index]):
            continue
        if len(" ".join(words[:index])) >= min_chars:
            return index
    return None


def split_long_pieces(pieces: list[str], *, max_chars: int, min_chars: int = 12) -> list[str]:
    """Split overlong sentences at clause boundaries, capitals, then word groups."""
    output: list[str] = []
    for piece in pieces:
        if len(piece) <= max_chars:
            output.append(piece)
            continue
        clauses = [clause.strip() for clause in CLAUSE_BOUNDARY.split(piece) if clause.strip()]
        buffer = ""
        for clause in clauses:
            candidate = f"{buffer} {clause}".strip()
            if buffer and len(candidate) > max_chars:
                output.append(buffer)
                buffer = clause
            else:
                buffer = candidate
            while len(buffer) > max_chars:
                words = buffer.split()
                cut = 0
                length = 0
                for index, word in enumerate(words, start=1):
                    next_length = length + len(word) + (1 if length else 0)
                    if next_length > max_chars and length:
                        cut = index - 1
                        break
                    length = next_length
                    cut = index
                cut = max(1, cut)
                # Prefer a real sentence start over an arbitrary character cut;
                # this keeps phrases like "ninety one eighty degrees" intact.
                capital_cut = _capital_cut(words, cut, min_chars=min_chars)
                if capital_cut is not None:
                    cut = capital_cut
                output.append(" ".join(words[:cut]))
                buffer = " ".join(words[cut:])
        if buffer:
            output.append(buffer)
    return output


def split_on_commas(pieces: list[str], *, threshold: int, max_chars: int) -> list[str]:
    """Split long sentences at commas, keeping short clauses with their neighbour."""
    output: list[str] = []
    for piece in pieces:
        if len(piece) <= threshold:
            output.append(piece)
            continue
        buffer = ""
        for clause in COMMA_BOUNDARY.split(piece):
            clause = clause.strip()
            if not clause:
                continue
            candidate = f"{buffer} {clause}".strip() if buffer else clause
            if buffer and (len(buffer) >= threshold or len(candidate) > max_chars):
                output.append(buffer)
                buffer = clause
            else:
                buffer = candidate
        if buffer:
            min_tail = max(12, threshold // 4)
            if output and len(buffer) < min_tail:
                output[-1] = f"{output[-1]} {buffer}"
            else:
                output.append(buffer)
    return output


def _token_count(text: str) -> int:
    return len(re.findall(r"\w+", text, flags=re.UNICODE))


def llm_split(
    text: str,
    llm: LLMClient,
    logger: logging.Logger,
    segment_id: str = "",
    *,
    config: SegmentationConfig | None = None,
) -> list[str]:
    """Let the LLM segment English text, with a strict content-coverage check."""
    config = config or SegmentationConfig()
    fallback = split_sentences(text, min_chars=config.min_chars)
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


def _speech_boundaries(
    start: float,
    end: float,
    intervals: tuple[SpeechInterval, ...],
    silence_threshold_s: float,
    padding_s: float,
) -> list[float]:
    """Return usable wall-clock boundaries derived from VAD gaps."""
    clipped = [
        (max(start, float(i.start)), min(end, float(i.end)))
        for i in intervals
        if min(end, float(i.end)) > max(start, float(i.start))
    ]
    clipped.sort()
    boundaries: list[float] = []
    for index in range(len(clipped) - 1):
        gap_start, gap_end = clipped[index][1], clipped[index + 1][0]
        if 0 < gap_end - gap_start <= silence_threshold_s:
            candidate = (gap_start + gap_end) / 2.0
            candidate = max(gap_start + padding_s, min(gap_end - padding_s, candidate))
            if start + 0.01 < candidate < end - 0.01:
                boundaries.append(candidate)
    return boundaries


def allocate_timings(
    start: float,
    end: float,
    pieces: list[str],
    *,
    intervals: tuple[SpeechInterval, ...] | list[SpeechInterval] | None = None,
    silence_threshold_s: float = 0.25,
    boundary_padding_s: float = 0.08,
) -> list[tuple[float, float]]:
    """Allocate a chunk window across pieces, preferring VAD silence boundaries."""
    if not pieces:
        return []
    total = max(1e-6, end - start)
    weights = [float(max(1, len(piece))) for piece in pieces]
    weight_sum = float(sum(weights))
    gaps = _speech_boundaries(start, end, tuple(intervals or ()), silence_threshold_s, boundary_padding_s)

    internal: list[float] = []
    cursor = start
    for weight in weights[:-1]:
        candidate = min(end, cursor + total * weight / weight_sum)
        if gaps:
            nearest = min(gaps, key=lambda value: abs(value - candidate))
            if abs(nearest - candidate) <= max(silence_threshold_s, 0.35):
                candidate = nearest
        candidate = max(cursor + 1e-3, min(end - 1e-3, candidate))
        internal.append(candidate)
        cursor = candidate

    allocated: list[tuple[float, float]] = []
    piece_start = start
    for index, boundary in enumerate(internal):
        allocated.append((round(piece_start, 3), round(boundary, 3)))
        piece_start = boundary
    allocated.append((round(piece_start, 3), round(end, 3)))
    return allocated


def build_segments(
    transcript_chunks: list[Chunk],
    texts: dict[str, str],
    speaker_labels: dict[str, int] | None,
    llm: LLMClient,
    logger: logging.Logger,
    *,
    config: SegmentationConfig | None = None,
    split_with_llm: bool = True,
    speaker_map: Any | None = None,
) -> Transcript:
    config = config or SegmentationConfig()
    segments: list[Segment] = []
    for chunk in transcript_chunks:
        text = texts.get(chunk.id, "").strip()
        if not text:
            logger.warning("empty transcript for chunk; skipping", extra={"stage": "segment", "chunk_id": chunk.id})
            continue
        pieces = (
            llm_split(text, llm, logger, segment_id=chunk.id, config=config)
            if split_with_llm else split_sentences(text, min_chars=config.min_chars)
        )
        pieces = merge_short_pieces(pieces, min_chars=config.min_chars, max_chars=config.max_chars)
        pieces = split_on_commas(pieces, threshold=config.comma_split_chars, max_chars=config.max_chars)
        pieces = split_long_pieces(pieces, max_chars=config.max_chars, min_chars=config.min_chars)
        timings = allocate_timings(
            chunk.start, chunk.end, pieces,
            intervals=chunk.intervals,
            silence_threshold_s=config.silence_threshold_s,
            boundary_padding_s=config.boundary_padding_s,
        )
        for index, (piece, (start, end)) in enumerate(zip(pieces, timings), start=1):
            speaker = (
                int(speaker_map.assign(start, end))
                if speaker_map is not None
                else (speaker_labels or {}).get(chunk.id, 0)
            )
            segments.append(Segment(
                id=f"{chunk.id}_s{index:02d}", chunk_id=chunk.id,
                start=start, end=end, text=piece, speaker=speaker,
            ))
    return Transcript(
        segments=segments, chunks=transcript_chunks,
        config={
            "strategy": "sentence_aware_deterministic" if not (llm.enabled and split_with_llm) else "llm_optional",
            **config.__dict__,
        },
    )
