"""Speaker-to-voice assignment from the fixed Indic-Speak voice library."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from .clients import LLMClient
from .config import STYLES, VOICE_LIBRARY

# An explicit empty choice means "neutral delivery". Any style the API accepts
# can still be passed directly with --style.
STYLE_CHOICES = sorted(STYLES) + [""]


@dataclass
class VoicePlan:
    voice: str
    style: str | None
    gender: str

    def to_dict(self) -> dict[str, Any]:
        return {"voice": self.voice, "style": self.style, "gender": self.gender}


def load_voice_overrides(path: Path | None) -> dict[str, Any]:
    if not path or not path.exists():
        return {}
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return data if isinstance(data, dict) else {}


def _voice_slots(lang: str) -> list[str]:
    """Deterministic voice order for one language, independent of speaker traits."""
    library = VOICE_LIBRARY.get(lang) or {}
    ordered: list[str] = []
    for group in ("male", "female"):
        for name in library.get(group, []):
            if name not in ordered:
                ordered.append(name)
    if not ordered:
        ordered = [name for group in library.values() for name in group]
    return ordered


def choose_style(
    transcript_excerpt: str,
    configured: str | None,
    llm: LLMClient,
    logger: logging.Logger,
) -> str | None:
    """Choose a delivery style once per language.

    An explicit ``--style`` always wins. Otherwise the LLM may choose from the
    generic list, and a neutral delivery is used when it is unsure. The LLM sees
    only English transcript text and returns a style label, never target text.
    """
    if configured:
        return configured
    if not getattr(llm, "enabled", False):
        return None
    system = (
        "Choose one speaking style from the allowed list for a dubbed video. "
        "Return ONLY JSON: {\"style\": \"...\"}. Pick the empty string for a neutral delivery "
        "when unsure. Allowed values: " + ", ".join(repr(value) for value in STYLE_CHOICES) + "."
    )
    result = llm.ask_json(
        system, str(transcript_excerpt)[:2000], {"style": ""}, stage="voice",
    )
    proposed = str(result.get("style", "")).strip() if isinstance(result, dict) else ""
    if proposed in STYLE_CHOICES:
        logger.info("speaking style selected", extra={
            "stage": "voice", "style": proposed or None,
        })
        return proposed or None
    return None


def choose_voice(
    lang: str,
    speaker: int,
    style: str | None,
    overrides: dict[str, Any],
    llm: LLMClient,
    logger: logging.Logger,
    *,
    speaker_count: int = 2,
    single_voice_gender: str = "female",
    segment_id: str = "",
) -> VoicePlan:
    """Map a speaker ID to one fixed Indic-Speak library voice.

    Speaker IDs carry no gender information. The two-voice case uses a stable
    library order (male slot first, then female slot) purely as a deterministic
    convention; the one-voice case follows ``--voice-gender``. Explicit
    ``voices.yaml`` entries always win.
    """
    slots = _voice_slots(lang)
    if not slots:
        raise ValueError(f"No Indic-Speak voices configured for language {lang!r}")
    index = max(0, int(speaker)) % len(slots)
    if speaker_count == 1:
        preferred = VOICE_LIBRARY.get(lang, {}).get(single_voice_gender, [])
        voice = preferred[0] if preferred else slots[0]
    else:
        voice = slots[index]
    library_default = voice

    # Language-level "male"/"female" keys are voice-slot labels, not an assertion
    # about the detected speaker.
    lang_defaults = overrides.get(lang, {})
    if isinstance(lang_defaults, dict):
        if index == 0 and lang_defaults.get("male"):
            voice = str(lang_defaults["male"])
        elif index == 1 and lang_defaults.get("female"):
            voice = str(lang_defaults["female"])
        elif lang_defaults.get("voice"):
            voice = str(lang_defaults["voice"])

    # Per-speaker overrides are the most specific and therefore take priority.
    per_speaker = overrides.get(f"speaker_{speaker}") or overrides.get(str(speaker)) or {}
    if isinstance(per_speaker, dict):
        chosen = per_speaker.get(lang)
        if isinstance(chosen, dict):
            voice = str(
                chosen.get("voice") or chosen.get("male") or chosen.get("female") or voice
            )
        elif isinstance(chosen, str):
            voice = chosen

    known = {
        name for group in VOICE_LIBRARY.values()
        for names in group.values() for name in names
    }
    if voice not in known:
        logger.warning("unknown voice override; falling back to library", extra={
            "voice": voice, "lang": lang,
        })
        voice = library_default

    # Report the gender label of the library voice actually chosen. This is a
    # property of the fixed voice library, never a guess about the speaker.
    actual_gender = next(
        (
            candidate_gender
            for group in VOICE_LIBRARY.values()
            for candidate_gender, names in group.items()
            if voice in names
        ),
        "unknown",
    )
    return VoicePlan(voice=voice, style=style or None, gender=actual_gender)


def alternate_voice(plan: VoicePlan, lang: str, style: str | None) -> VoicePlan | None:
    """Return another library voice for QA-triggered regeneration.

    Re-synthesising a repeated or truncated clip with the exact same voice and
    style often reproduces the same failure. A different voice from the same
    language's fixed library is a generic recovery that works for every target
    language; ``None`` means only one voice is available.
    """
    slots = _voice_slots(lang)
    if len(slots) < 2 or plan.voice not in slots:
        return None
    candidate = slots[(slots.index(plan.voice) + 1) % len(slots)]
    if candidate == plan.voice:
        return None
    gender = next(
        (
            group_name
            for group in VOICE_LIBRARY.values()
            for group_name, names in group.items()
            if candidate in names
        ),
        "unknown",
    )
    return VoicePlan(voice=candidate, style=style, gender=gender)
