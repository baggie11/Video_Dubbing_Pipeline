"""Deterministic guards for the Bodhan translation stage.

Indic-Translate handles ordinary prose well but repeatedly mishandles spoken
multi-word degree values, reading them as unrelated numbers. This module
normalises those numbers before translation and validates the result before TTS
is allowed to start. Known bad translations can be corrected with a caller-
supplied override file; the core package contains no video-specific target text.

The English cleanup/rewrite stage remains English-only; this module never asks
an LLM to write target-language text.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import yaml

# Spoken values used by the lecturer -> canonical digits.  Longest first so
# "one hundred and ten" is not partially rewritten as "one ten".
_NUMBER_PATTERNS: list[tuple[str, str]] = [
    (r"\bone\s+hundred\s+and\s+ten\b", "110"),
    (r"\bthree\s+sixty\b", "360"),
    (r"\btwo\s+forty\b", "240"),
    (r"\bone\s+fifty\b", "150"),
    (r"\bone\s+twenty\b", "120"),
    (r"\bone\s+eighty\b", "180"),
    (r"\bninety\s+and\s+one\s+eighty\b", "90 and 180"),
]

_SCRIPT_RANGES: dict[str, tuple[int, int]] = {
    "hi": (0x0900, 0x097F),
    "mr": (0x0900, 0x097F),
    "sa": (0x0900, 0x097F),
    "bn": (0x0980, 0x09FF),
    "pa": (0x0A00, 0x0A7F),
    "gu": (0x0A80, 0x0AFF),
    "or": (0x0B00, 0x0B7F),
    "ta": (0x0B80, 0x0BFF),
    "te": (0x0C00, 0x0C7F),
    "kn": (0x0C80, 0x0CFF),
    "ml": (0x0D00, 0x0D7F),
    "ur": (0x0600, 0x06FF),
}

_TAMIL_NUMBER_HINTS: dict[str, tuple[str, ...]] = {
    "90": ("90", "தொண்ணூறு"),
    "110": ("110", "நூற்றுப் பத்து", "நூறு பத்து"),
    "120": ("120", "நூற்று இருபது", "நூறு இருபது"),
    "150": ("150", "நூற்று ஐம்பது", "நூறு ஐம்பது"),
    "180": ("180", "நூற்று எண்பது", "நூறு எண்பது"),
    "240": ("240", "இருநூற்று நாற்பது"),
    "360": ("360", "முந்நூற்று அறுபது"),
}

_KNOWN_BAD_PHRASES: dict[str, list[tuple[str, str]]] = {
    "ta": [
        ("whole", "உலக சுகாதார அமைப்பு"),
        ("non common", "பொதுவான ஆயுதங்கள்"),
    ],
}

_GLOSSARY_HINT = re.compile(r"\n?\[Keep these English terms[^\]]*\]\.?\s*$", re.I | re.S)


def normalize_english_for_translation(text: str) -> str:
    """Replace ambiguous spoken degree values with digits before translation."""
    result = strip_glossary_hint(text).strip()
    for pattern, replacement in _NUMBER_PATTERNS:
        result = re.sub(pattern, replacement, result, flags=re.IGNORECASE)
    return result


def strip_glossary_hint(text: str) -> str:
    """Remove the English-only glossary suffix added by Glossary.english_side()."""
    return _GLOSSARY_HINT.sub("", text).strip()


def normalize_key(text: str) -> str:
    """Case/whitespace-insensitive key used to match reusable phrase overrides."""
    return re.sub(r"\s+", " ", strip_glossary_hint(text)).strip().lower()


def load_job_overrides(path: Path | None) -> dict[str, str]:
    """Load optional per-job overrides keyed by segment id or full English text."""
    if not path or not path.exists():
        return {}
    raw = path.read_text(encoding="utf-8")
    data: Any = yaml.safe_load(raw) if path.suffix.lower() in {".yaml", ".yml"} else json.loads(raw)
    if not isinstance(data, dict):
        return {}
    # A blank override means "no reviewed translation available"; keeping it would
    # blank out a perfectly good Indic-Translate result later in the pipeline.
    return {
        str(key): str(value).strip()
        for key, value in data.items()
        if value is not None and str(value).strip()
    }


def resolve_translation_override(
    segment_id: str,
    english: str,
    translation: str,
    job_overrides: dict[str, str] | None = None,
) -> tuple[str, str]:
    """Return (translation, override_source).

    Overrides are always supplied by the caller via ``--translation-overrides``.
    The core package deliberately ships no video-specific target text: hidden
    videos must work without any built-in phrase map. A segment-id key wins over
    a full-English-text key; both win over the raw model output.
    """
    overrides = job_overrides or {}
    for key, source in (
        (str(segment_id), "job_segment_id"),
        (normalize_key(english), "job_english_text"),
    ):
        override = str(overrides.get(key, "")).strip()
        if override:
            return override, source
    return translation, ""


def validate_translation(english: str, translation: str, lang: str) -> list[str]:
    """Return blocking `error_*` and advisory `warn_*` notes."""
    notes: list[str] = []
    text = str(translation).strip()
    if not text:
        return ["error_empty_translation"]

    def has_script(low: int, high: int) -> bool:
        # The danda punctuation U+0964/U+0965 is shared across Indic scripts.
        return any(
            low <= ord(char) <= high and ord(char) not in {0x0964, 0x0965}
            for char in text
        )

    target_range = _SCRIPT_RANGES.get(str(lang).lower())
    if target_range:
        low, high = target_range
        if not has_script(low, high):
            notes.append("error_no_target_script")
        for other_lang, (other_low, other_high) in _SCRIPT_RANGES.items():
            if other_lang == lang:
                continue
            # Devanagari is shared by hi/mr/sa; do not double-flag it.
            if other_lang in {"mr", "sa"} and lang == "hi":
                continue
            if has_script(other_low, other_high):
                notes.append(f"error_foreign_script:{other_lang}")
                break

    normalized = normalize_english_for_translation(english).lower()
    for required, bad_text in _KNOWN_BAD_PHRASES.get(str(lang).lower(), []):
        if re.search(rf"\b{re.escape(required)}\b", normalized) and bad_text in text:
            notes.append("error_known_bad_phrase")

    if lang == "ta":
        for number, hints in _TAMIL_NUMBER_HINTS.items():
            if re.search(rf"\b{re.escape(number)}\b", normalized) and not any(
                hint in text for hint in hints
            ):
                notes.append(f"error_missing_number:{number}")

    return sorted(set(notes))
