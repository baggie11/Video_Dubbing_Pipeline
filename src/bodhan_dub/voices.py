"""Speaker-to-voice assignment from the fixed Indic-Speak voice library."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from .config import VOICE_LIBRARY
from .clients import LLMClient


@dataclass
class VoicePlan:
    voice: str
    style: str
    gender: str

    def to_dict(self) -> dict:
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


def choose_voice(
    lang: str,
    speaker: int,
    style: str,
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
    convention; the one-voice case follows --voice-gender. Explicit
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
    # about the detected speaker, and are kept for backwards compatibility.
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
        logger.warning("unknown voice override; falling back to library", extra={"voice": voice, "lang": lang})
        voice = library_default

    chosen_style = style
    if llm.enabled:
        system = (
            "Choose one speaking style from the allowed list for an English lesson dubbing segment. "
            "Return ONLY JSON: {\"style\": \"...\"}. Pick the neutral option when unsure."
        )
        allowed = ["educational lecture", "news", "single person narration audiobook", "children's stories", ""]
        result = llm.ask_json(system, "Style for a classroom lesson narration", {"style": style}, stage="voice", segment_id=segment_id)
        proposed = str(result.get("style", "")) if isinstance(result, dict) else ""
        if proposed in allowed:
            chosen_style = proposed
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
    return VoicePlan(voice=voice, style=chosen_style, gender=actual_gender)
