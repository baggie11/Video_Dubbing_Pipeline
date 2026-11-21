"""Conservative cleanup of the English transcript after source ASR.

The whole transcript (in chunk order) is sent to the LLM in one call. If it is
larger than the configured input budget it is split into ordered batches at
chunk boundaries. Chunk markers keep the rewrite mappable back to each VAD
chunk so timing allocation still works.

The LLM may only add punctuation and remove fillers or immediate stutters. It
is never allowed to change facts, wording or content. Every rewrite is checked
against a deterministic expectation before it is accepted.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass

WORD_RE = re.compile(r"[A-Za-z0-9]+(?:[-'][A-Za-z0-9]+)*")
FILLER_PHRASES = ("you know", "i mean", "um", "uh", "erm", "ah")
FILLER_RE = re.compile(
    r"\s*,?\s*\b(?:" + "|".join(re.escape(phrase) for phrase in FILLER_PHRASES) + r")\b[,.]?\s*",
    flags=re.IGNORECASE,
)
FRAGMENT_STUTTER_RE = re.compile(r"\b([A-Za-z]{1,4})-([A-Za-z]{2,})\b")
DUPLICATE_WORD_RE = re.compile(r"\b([A-Za-z]+)\s+\1\b", flags=re.IGNORECASE)
MARKER_RE = re.compile(r"\[([A-Za-z0-9_]+)\]\s*(.*?)\s*\[/\1\]", flags=re.DOTALL)

NUMBER_WORDS = {
    "zero": "0", "one": "1", "two": "2", "three": "3", "four": "4",
    "five": "5", "six": "6", "seven": "7", "eight": "8", "nine": "9",
    "ten": "10", "eleven": "11", "twelve": "12", "thirteen": "13",
    "fourteen": "14", "fifteen": "15", "sixteen": "16", "seventeen": "17",
    "eighteen": "18", "nineteen": "19", "twenty": "20", "thirty": "30",
    "forty": "40", "fifty": "50", "sixty": "60", "seventy": "70",
    "eighty": "80", "ninety": "90", "hundred": "100", "thousand": "1000",
}

# Character budget is a token proxy: ~4 characters per token, plus marker overhead.
CHARS_PER_TOKEN = 4
MARKER_OVERHEAD = 24

SYSTEM_PROMPT = (
    "You clean up an English automatic transcript for video dubbing. "
    "The input is a sequence of marked chunks written as [id] text [/id]. "
    "Add correct punctuation and capitalisation. Remove only filler words "
    "(um, uh, erm, you know, I mean) and immediate stutters such as repeated "
    "words ('the the') or broken word fragments ('ma-maths'). "
    "Keep every other word in the same order. Do not translate, paraphrase, "
    "summarise, add or remove any fact, name, number, acronym or technical term. "
    "Do not remove a sentence that was repeated for emphasis. "
    "Keep the [id] ... [/id] markers unchanged, in the same order, and put the "
    "cleaned English for that chunk inside its own markers. "
    "Return ONLY JSON: {\"text\": \"[id] cleaned text [/id]\\n[id2] ... [/id2]\"}. "
    "Output English only."
)


@dataclass(frozen=True)
class CleanupResult:
    """Outcome of one chunk's cleanup attempt."""

    text: str
    changed: bool
    reason: str
    raw_chars: int
    cleaned_chars: int

    def to_dict(self) -> dict[str, object]:
        return {
            "changed": self.changed,
            "reason": self.reason,
            "raw_chars": self.raw_chars,
            "cleaned_chars": self.cleaned_chars,
        }


@dataclass
class CleanupOutcome:
    """Per-chunk cleaned text with provenance for the run report."""

    texts: dict[str, str]
    results: dict[str, CleanupResult]
    batches: list[list[str]]


def canonical_tokens(text: str) -> list[str]:
    """Lower-case word tokens with number words normalised to digits."""
    return [NUMBER_WORDS.get(word, word) for word in WORD_RE.findall(text.lower())]


def expected_text(raw: str) -> str:
    """The text that results from the *only* deletions the LLM is allowed to make."""
    text = FILLER_RE.sub(" ", raw)
    text = FRAGMENT_STUTTER_RE.sub(
        lambda match: match.group(2)
        if match.group(2).lower().startswith(match.group(1).lower())
        else match.group(0),
        text,
    )
    while True:
        text, count = DUPLICATE_WORD_RE.subn(r"\1", text)
        if not count:
            break
    return re.sub(r"\s+", " ", text).strip()


def build_batches(chunks: list[object], texts: dict[str, str], char_budget: int) -> list[list[str]]:
    """Group whole chunks into ordered batches that fit the input budget."""
    batches: list[list[str]] = []
    current: list[str] = []
    size = 0
    for chunk in chunks:
        chunk_id = str(getattr(chunk, "id", ""))
        cost = len(texts.get(chunk_id, "").strip()) + MARKER_OVERHEAD
        if current and size + cost > char_budget:
            batches.append(current)
            current, size = [], 0
        current.append(chunk_id)
        size += cost
    if current:
        batches.append(current)
    return batches


def render_batch(batch: list[str], texts: dict[str, str]) -> str:
    return "\n".join(f"[{chunk_id}] {texts.get(chunk_id, '').strip()} [/{chunk_id}]" for chunk_id in batch)


def parse_batch(candidate: str, batch: list[str]) -> dict[str, str] | None:
    """Return per-chunk text only if markers are intact, complete and ordered."""
    pairs = MARKER_RE.findall(candidate)
    if [chunk_id for chunk_id, _ in pairs] != list(batch):
        return None
    if MARKER_RE.sub("", candidate).strip():
        return None
    return {chunk_id: body.strip() for chunk_id, body in pairs}


def cleanup_transcript(
    chunks: list[object],
    texts: dict[str, str],
    llm: object,
    logger: logging.Logger,
    *,
    max_tokens: int = 3000,
) -> CleanupOutcome:
    """Rewrite the whole transcript, batching only when the input is too large."""
    char_budget = max(1, int(max_tokens) * CHARS_PER_TOKEN)
    batches = build_batches(chunks, texts, char_budget)
    cleaned = dict(texts)
    results: dict[str, CleanupResult] = {}

    if not batches or not getattr(llm, "enabled", False):
        for chunk_id in texts:
            raw = texts[chunk_id].strip()
            results[chunk_id] = CleanupResult(raw, False, "llm_unavailable", len(raw), len(raw))
        return CleanupOutcome(cleaned, results, batches)

    for batch in batches:
        user = render_batch(batch, texts)
        response = llm.ask_json(  # type: ignore[attr-defined]
            SYSTEM_PROMPT, user, {"text": user}, stage="cleanup",
            segment_id=f"{batch[0]}..{batch[-1]}",
        )
        candidate = response.get("text", "") if isinstance(response, dict) else ""
        candidate = candidate.strip() if isinstance(candidate, str) else ""

        def reject(reason: str, *, log: bool = True) -> None:
            if log:
                logger.warning("transcript cleanup rejected batch", extra={
                    "stage": "cleanup", "chunks": batch, "reason": reason,
                })
            for chunk_id in batch:
                raw = texts.get(chunk_id, "").strip()
                results[chunk_id] = CleanupResult(raw, False, reason, len(raw), len(raw))

        if not candidate:
            reject("empty_llm_output")
            continue
        if candidate == user:
            for chunk_id in batch:
                raw = texts.get(chunk_id, "").strip()
                results[chunk_id] = CleanupResult(raw, False, "unchanged", len(raw), len(raw))
            continue
        if any(ord(char) > 127 for char in candidate):
            reject("rejected_non_english")
            continue

        parsed = parse_batch(candidate, batch)
        if parsed is None:
            reject("batch_parse_failed")
            continue

        raw_chars = sum(len(texts.get(chunk_id, "").strip()) for chunk_id in batch)
        clean_chars = sum(len(parsed[chunk_id]) for chunk_id in batch)
        ratio = clean_chars / max(1, raw_chars)
        if not 0.75 <= ratio <= 1.5:
            reject("rejected_length")
            continue

        for chunk_id in batch:
            raw = texts.get(chunk_id, "").strip()
            rewritten = parsed[chunk_id].strip()
            if canonical_tokens(rewritten) != canonical_tokens(expected_text(raw)):
                logger.warning("cleanup changed content; keeping raw transcript", extra={
                    "stage": "cleanup", "chunk_id": chunk_id,
                })
                results[chunk_id] = CleanupResult(raw, False, "rejected_content_change", len(raw), len(raw))
                continue
            cleaned[chunk_id] = rewritten
            results[chunk_id] = CleanupResult(
                rewritten, rewritten != raw, "accepted" if rewritten != raw else "unchanged",
                len(raw), len(rewritten),
            )

    logger.info("transcript cleanup complete", extra={
        "stage": "cleanup", "chunks": len(results), "batches": len(batches),
        "changed": sum(1 for result in results.values() if result.changed),
    })
    return CleanupOutcome(cleaned, results, batches)
