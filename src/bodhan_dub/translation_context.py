"""Paragraph-level translation helpers.

Indic-Translate has no separate context field, so additional context is supplied
only through the ``text`` field. Adjacent English segments are wrapped in stable
markers and translated together; the markers let us map the target text back to
each original segment. If the model drops or corrupts a marker, that segment
falls back to the existing single-segment call.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Sequence

from .translation_guard import normalize_english_for_translation

MARKER_RE = re.compile(
    r"\[\s*(?P<id>[A-Za-z0-9_]+)\s*\]\s*(?P<text>.*?)\s*\[/\s*(?P=id)\s*\]",
    flags=re.IGNORECASE | re.DOTALL,
)
TAG_RE = re.compile(r"\[/?\s*[A-Za-z0-9_]+\s*\]")
WHITESPACE_RE = re.compile(r"\s+")


@dataclass(frozen=True)
class ParagraphBatch:
    id: str
    segment_ids: tuple[str, ...]
    text: str


def build_paragraph_batches(
    segments: Sequence[Any],
    *,
    max_segments: int,
    max_chars: int,
    text_overrides: dict[str, str] | None = None,
) -> list[ParagraphBatch]:
    """Group consecutive segments into marker-wrapped translation requests."""
    batches: list[ParagraphBatch] = []
    current: list[Any] = []
    current_chars = 0
    overrides = text_overrides or {}

    def source(segment: Any) -> str:
        return str(overrides.get(str(segment.id), segment.text))

    def flush() -> None:
        if not current:
            return
        ids = tuple(str(segment.id) for segment in current)
        batches.append(ParagraphBatch(
            id=f"p{len(batches) + 1:03d}",
            segment_ids=ids,
            text="\n".join(
                f"[{segment.id}] {normalize_english_for_translation(source(segment))} [/{segment.id}]"
                for segment in current
            ),
        ))
        current.clear()

    for segment in segments:
        unit = (
            f"[{segment.id}] {normalize_english_for_translation(source(segment))} "
            f"[/{segment.id}]"
        )
        if current and (
            len(current) >= max_segments
            or current_chars + len(unit) + 1 > max_chars
        ):
            flush()
            current_chars = 0
        current.append(segment)
        current_chars += len(unit) + 1
    flush()
    return batches


def parse_paragraph_translation(text: str, expected_ids: Sequence[str]) -> dict[str, str]:
    """Extract target text by marker id, ignoring stray or malformed markers."""
    expected = {str(segment_id) for segment_id in expected_ids}
    parsed: dict[str, str] = {}
    for match in MARKER_RE.finditer(text or ""):
        segment_id = match.group("id")
        if segment_id not in expected:
            continue
        cleaned = TAG_RE.sub(" ", match.group("text") or "")
        cleaned = WHITESPACE_RE.sub(" ", cleaned).strip()
        if cleaned:
            parsed.setdefault(segment_id, cleaned)
    return parsed


def split_tokens(total: int, count: int) -> dict[int, int]:
    """Distribute a batch token count deterministically across its segments."""
    if count <= 0:
        return {}
    total = max(0, int(total))
    base, remainder = divmod(total, count)
    return {index: base + (1 if index < remainder else 0) for index in range(count)}
