"""English text helpers: normalization, rewrite validation and shortening.

Everything here is content-agnostic and operates on English only. It normalizes
ASR text, tokenizes it for rewrite validation, strips only the filler words and
immediate stutters that the LLM rewrite is allowed to remove, and shortens
overlong English while preserving numbers and protected glossary terms. No
target-language text or phrase list lives here.
"""

from __future__ import annotations

import logging
import re
from collections import Counter

from .clients import Clients
from .glossary import Glossary

WORD_RE = re.compile(r"[A-Za-z0-9]+(?:[-'][A-Za-z0-9]+)*")
FILLER_PHRASES = ("you know", "i mean", "um", "uh", "erm", "ah")
FILLER_RE = re.compile(
    r"\s*,?\s*\b(?:" + "|".join(re.escape(phrase) for phrase in FILLER_PHRASES) + r")\b[,.]?\s*",
    flags=re.IGNORECASE,
)
FRAGMENT_STUTTER_RE = re.compile(r"\b([A-Za-z]{1,4})-([A-Za-z]{2,})\b")
DUPLICATE_WORD_RE = re.compile(r"\b([A-Za-z]+)\s+\1\b", flags=re.IGNORECASE)

NUMBER_WORDS = {
    "zero": "0", "one": "1", "two": "2", "three": "3", "four": "4",
    "five": "5", "six": "6", "seven": "7", "eight": "8", "nine": "9",
    "ten": "10", "eleven": "11", "twelve": "12", "thirteen": "13",
    "fourteen": "14", "fifteen": "15", "sixteen": "16", "seventeen": "17",
    "eighteen": "18", "nineteen": "19", "twenty": "20", "thirty": "30",
    "forty": "40", "fifty": "50", "sixty": "60", "seventy": "70",
    "eighty": "80", "ninety": "90", "hundred": "100", "thousand": "1000",
}

# Condensation helpers. Sentence starters are often captured as "proper nouns"
# by deterministic glossary extraction; they must not block shortening. Explicit
# user glossary terms are still protected.
_FILLER_WORDS = {"blah", "um", "uh", "erm", "well"}
_CLAUSE_SPLIT_RE = re.compile(r"\s*[,;:]\s*")
_STOPWORDS = {
    "a", "an", "and", "are", "as", "at", "be", "been", "being", "blah", "but", "by",
    "erm", "uh", "um", "well", "for", "from", "he", "her", "here", "hers", "him",
    "his", "how", "i", "if", "in", "is", "it", "its", "me", "my", "now", "of",
    "on", "or", "our", "she", "so", "that", "the", "their", "them", "then",
    "there", "these", "they", "this", "those", "to", "today", "us", "was",
    "we", "were", "what", "when", "where", "which", "who", "why", "with",
    "you", "your",
}


def normalize_whitespace(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def canonical_tokens(text: str) -> list[str]:
    """Lower-case word tokens with number words normalized to digits."""
    return [NUMBER_WORDS.get(word, word) for word in WORD_RE.findall(str(text).lower())]


def expected_text(raw: str) -> str:
    """The text that results from the only deletions the rewrite may make."""
    text = FILLER_RE.sub(" ", str(raw or ""))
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
    return normalize_whitespace(text)


def numeric_tokens(text: str) -> list[str]:
    """Digit-bearing tokens, e.g. ``["120", "3.5", "90"]``."""
    return [token for token in WORD_RE.findall(str(text)) if any(char.isdigit() for char in token)]


def is_ascii(text: str) -> bool:
    return all(ord(char) < 128 for char in str(text or ""))


def protected_terms(glossary: Glossary, text: str) -> list[str]:
    """High-value terms that condensation must not drop."""
    explicit = {term.strip().lower() for term in glossary.user_terms if term.strip()}
    protected: list[str] = []
    for term in glossary.relevant_terms(text):
        key = term.strip().lower()
        if key in _STOPWORDS and key not in explicit:
            continue
        protected.append(term)
    return protected


def _numeric_signature(text: str) -> Counter[str]:
    return Counter(
        token for token in canonical_tokens(text) if any(char.isdigit() for char in token)
    )


def _valid(source: str, candidate: str, protected: list[str] | None, *, strict: bool = True) -> bool:
    candidate = candidate.strip()
    if not candidate or len(candidate) >= len(source):
        return False
    if any(ord(char) > 127 for char in candidate):
        return False
    if not strict:
        return True
    if _numeric_signature(source) - _numeric_signature(candidate):
        return False
    lowered = candidate.lower()
    return all(str(term).strip().lower() in lowered for term in (protected or []) if str(term).strip())


def _fallback(text: str, *, max_words: int | None, protected: list[str] | None) -> str:
    """Conservative clause-wise shortening; returns the source if unsafe."""
    words = text.split()
    while words and len(words) > 2 and words[0].strip(",.;:").lower() in _FILLER_WORDS:
        words = words[1:]
    if max_words is None or max_words <= 0 or len(words) <= max_words:
        return " ".join(words)

    clauses = [clause.strip() for clause in _CLAUSE_SPLIT_RE.split(" ".join(words)) if clause.strip()]
    for count in range(len(clauses), 0, -1):
        candidate = ". ".join(clauses[:count]).strip()
        if not candidate.endswith((".", "!", "?")):
            candidate += "."
        if len(candidate.split()) <= max_words and _valid(text, candidate, protected):
            return candidate

    candidate = " ".join(words[:max_words]).strip()
    return candidate if _valid(text, candidate, protected) else text


def condense_english(
    text: str,
    clients: Clients,
    logger: logging.Logger,
    segment_id: str,
    target_s: float | None = None,
    *,
    max_words: int | None = None,
    protected: list[str] | None = None,
) -> str:
    """Return a shorter English version of *text*, or *text* itself."""
    source = normalize_whitespace(text)
    fallback = _fallback(source, max_words=max_words, protected=protected)
    if max_words is None and len(source.split()) > 4:
        words = source.split()
        keep = max(2, int(len(words) * 0.7))
        fallback = " ".join(words[:keep]).strip()
        if target_s is not None and target_s < 2.0 and len(words) > 2:
            fallback = " ".join(words[: max(2, len(words) - 1)])
        if not _valid(source, fallback, protected, strict=True):
            fallback = source

    system = (
        "Shorten the following English sentence for a dubbing time slot. Keep the facts, names, "
        "numbers and terminology. Return ONLY JSON: {\"text\": \"...\"}. Output English only."
    )
    if target_s is not None:
        system += f" Aim for about {max(1, round(target_s))} seconds of speech."
    if max_words is not None:
        system += f" Use at most {max(1, int(max_words))} words."
    if protected:
        system += " Keep these English terms and numbers unchanged: " + ", ".join(protected) + "."
    result = clients.llm.ask_json(
        system, source, {"text": fallback}, stage="condense", segment_id=segment_id,
    )
    candidate = str(result.get("text", "")).strip() if isinstance(result, dict) else ""
    if not _valid(source, candidate, protected, strict=True):
        return fallback
    logger.info("English source condensed", extra={
        "stage": "condense", "segment_id": segment_id,
        "from": len(source), "to": len(candidate), "target_s": target_s,
        "max_words": max_words,
    })
    return candidate
