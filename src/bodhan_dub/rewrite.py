"""Batched LLM rewriting of English segments with their timings preserved.

Segmentation already produces correctly timed segments from VAD windows. This
stage only improves the *text* inside each segment: it asks the LLM to turn the
ASR run-on into properly punctuated, capitalised sentences. Markers wrap each
segment id so many segments can share one LLM call while every rewrite maps
back to the exact segment (and therefore its original start/end timestamps).
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass

from .cleanup import CHARS_PER_TOKEN, MARKER_OVERHEAD, canonical_tokens, expected_text

MARKER_RE = re.compile(r"\[([A-Za-z0-9_]+)\]\s*(.*?)\s*\[/\1\]", flags=re.DOTALL)

# The local LLM reliably rewrites small batches; large ones produce empty or
# echoed output. Cap both dimensions so a long video still costs only a handful
# of calls instead of one call per segment.
MAX_SEGMENTS_PER_BATCH = 10
MAX_CHARS_PER_BATCH = 900

# ASR often merges two quoted degree values ("ninety one eighty" for 90 and
# 180). Restoring the missing "and" is the one extra word the LLM may insert.
ALLOWED_NUMBER_CONNECTORS = {"and"}
DEGREE_MERGE_RE = re.compile(
    r"\b(ninety|eighty|seventy|sixty|fifty|forty|thirty|twenty)\s+one\s+eighty\b",
    flags=re.IGNORECASE,
)


def fix_merged_degree_values(text: str) -> str:
    """Deterministically restore 'and' in merged values like 'ninety one eighty'."""
    return DEGREE_MERGE_RE.sub(lambda match: f"{match.group(1)} and one eighty", text)


def validation_tokens(text: str) -> list[str]:
    """Canonical tokens, ignoring only connectors between two number tokens."""
    tokens = canonical_tokens(text)
    kept: list[str] = []
    for index, token in enumerate(tokens):
        if (
            token in ALLOWED_NUMBER_CONNECTORS
            and 0 < index < len(tokens) - 1
            and kept
            and kept[-1].isdigit()
            and tokens[index + 1].isdigit()
        ):
            continue
        kept.append(token)
    return kept

SYSTEM_PROMPT = (
    "You rewrite English transcript segments for video dubbing. "
    "Each segment is wrapped in markers like [c001_s01] text [/c001_s01]. "
    "Rewrite the text inside each marker into properly formatted sentences: "
    "add correct punctuation and capitalisation and split run-on text into "
    "clear sentences. You may split one segment into two or three sentences, "
    "but keep all of them inside the same marker. "
    "Keep every word in the original order. Do not add, remove, translate, "
    "paraphrase, summarise or change any word, fact, name, number, acronym or "
    "technical term. Remove only filler words (um, uh, erm, you know, I mean) "
    "and immediate stutters such as repeated words or broken fragments. "
    "Special rule for spoken degree values: when ASR merges two values such as "
    "'ninety one eighty degrees' meaning 90 and 180, restore the missing "
    "connector: 'ninety and one eighty degrees'. Keep every digit, number word "
    "and the word 'degrees' unchanged; insert 'and' only between the two "
    "numbers. Do not insert 'and' anywhere else. "
    "Keep all markers unchanged, complete and in the same order. "
    'Return ONLY JSON: {"text": "[c001_s01] Rewritten text. [/c001_s01]\\n..."} '
    "Output English only."
)


@dataclass(frozen=True)
class RewriteResult:
    """Outcome of one segment's rewrite attempt."""

    text: str
    changed: bool
    reason: str
    raw_chars: int
    rewritten_chars: int

    def to_dict(self) -> dict[str, object]:
        return {
            "changed": self.changed,
            "reason": self.reason,
            "raw_chars": self.raw_chars,
            "rewritten_chars": self.rewritten_chars,
        }


@dataclass
class RewriteOutcome:
    """Rewritten text per segment id, with provenance for the run report."""

    texts: dict[str, str]
    results: dict[str, RewriteResult]
    batches: list[list[str]]
    calls: int = 0


def build_batches(segments: list[object], max_tokens: int) -> list[list[str]]:
    """Group whole segments into ordered batches that fit the input budget."""
    budget = min(max(1, int(max_tokens) * CHARS_PER_TOKEN), MAX_CHARS_PER_BATCH)
    batches: list[list[str]] = []
    current: list[str] = []
    size = 0
    for segment in segments:
        segment_id = str(getattr(segment, "id", ""))
        cost = len(str(getattr(segment, "text", "")).strip()) + MARKER_OVERHEAD
        if current and (
            size + cost > budget or len(current) >= MAX_SEGMENTS_PER_BATCH
        ):
            batches.append(current)
            current, size = [], 0
        current.append(segment_id)
        size += cost
    if current:
        batches.append(current)
    return batches


def render_batch(batch: list[str], texts: dict[str, str]) -> str:
    return "\n".join(
        f"[{segment_id}] {texts.get(segment_id, '').strip()} [/{segment_id}]"
        for segment_id in batch
    )


def parse_batch(candidate: str, batch: list[str]) -> dict[str, str] | None:
    """Return per-segment text only if markers are intact, complete and ordered."""
    pairs = MARKER_RE.findall(candidate)
    if [segment_id for segment_id, _ in pairs] != list(batch):
        return None
    if MARKER_RE.sub("", candidate).strip():
        return None
    return {segment_id: body.strip() for segment_id, body in pairs}


def _apply_degree_fix(
    texts: dict[str, str], results: dict[str, RewriteResult],
) -> None:
    """Guarantee the degree fix even when the LLM misses it in a batch."""
    for segment_id, text in list(texts.items()):
        fixed = fix_merged_degree_values(text)
        if fixed == text:
            continue
        texts[segment_id] = fixed
        prior = results.get(segment_id)
        raw_chars = prior.raw_chars if prior else len(text)
        reason = "degree_connector_fixed"
        if prior and prior.changed:
            reason = f"{prior.reason}+degree_connector_fixed"
        results[segment_id] = RewriteResult(fixed, True, reason, raw_chars, len(fixed))


def rewrite_segments(
    segments: list[object],
    llm: object,
    logger: logging.Logger,
    *,
    max_tokens: int = 3000,
) -> RewriteOutcome:
    """Rewrite segmented English text in batches; keep timings untouched."""
    texts = {
        str(getattr(segment, "id", "")): str(getattr(segment, "text", "")).strip()
        for segment in segments
    }
    batches = build_batches(segments, max_tokens)
    results: dict[str, RewriteResult] = {}
    calls = 0

    if not batches or not getattr(llm, "enabled", False):
        for segment_id, raw in texts.items():
            results[segment_id] = RewriteResult(raw, False, "llm_unavailable", len(raw), len(raw))
        _apply_degree_fix(texts, results)
        return RewriteOutcome(dict(texts), results, batches, calls)

    def process(batch: list[str]) -> None:
        nonlocal calls
        calls += 1
        user = render_batch(batch, texts)
        response = llm.ask_json(  # type: ignore[attr-defined]
            SYSTEM_PROMPT, user, {"text": user}, stage="rewrite",
            segment_id=f"{batch[0]}..{batch[-1]}",
        )
        candidate = response.get("text", "") if isinstance(response, dict) else ""
        candidate = candidate.strip() if isinstance(candidate, str) else ""

        def reject(reason: str) -> None:
            for segment_id in batch:
                raw = texts.get(segment_id, "")
                results[segment_id] = RewriteResult(raw, False, reason, len(raw), len(raw))

        if not candidate and len(batch) > 1:
            logger.warning("empty rewrite batch; retrying smaller halves", extra={
                "stage": "rewrite", "segments": len(batch),
            })
            middle = len(batch) // 2
            process(batch[:middle])
            process(batch[middle:])
            return
        if not candidate:
            reject("empty_llm_output")
            return
        if any(ord(char) > 127 for char in candidate):
            reject("rejected_non_english")
            return

        parsed = parse_batch(candidate, batch)
        if parsed is None:
            reject("batch_parse_failed")
            return

        raw_chars = sum(len(texts.get(segment_id, "")) for segment_id in batch)
        rewritten_chars = sum(len(parsed[segment_id]) for segment_id in batch)
        ratio = rewritten_chars / max(1, raw_chars)
        if not 0.75 <= ratio <= 1.5:
            reject("rejected_length")
            return

        for segment_id in batch:
            raw = texts.get(segment_id, "")
            rewritten = parsed[segment_id]
            expected = canonical_tokens(expected_text(raw))
            if not rewritten or validation_tokens(rewritten) != expected:
                logger.warning("segment rewrite changed content; keeping source text", extra={
                    "stage": "rewrite", "segment_id": segment_id,
                })
                results[segment_id] = RewriteResult(
                    raw, False, "rejected_content_change", len(raw), len(raw),
                )
                continue
            texts[segment_id] = rewritten
            results[segment_id] = RewriteResult(
                rewritten, rewritten != raw,
                "accepted" if rewritten != raw else "unchanged",
                len(raw), len(rewritten),
            )

    for batch in batches:
        process(batch)
    _apply_degree_fix(texts, results)

    logger.info("segment rewrite complete", extra={
        "stage": "rewrite", "segments": len(results),
        "batches": len(batches), "calls": calls,
        "changed": sum(1 for result in results.values() if result.changed),
    })
    return RewriteOutcome(texts, results, batches, calls)
