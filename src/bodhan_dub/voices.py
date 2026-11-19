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
    """Choose a voice from the detected speaker count and user preference.

    Two detected speakers switch automatically: lower-pitch label 0 uses the male
    voice, higher-pitch label 1 the female voice. A single detected presenter uses
    the preferred gender voice instead of the pitch-derived label.
    """
    if speaker_count == 1:
        gender = "female" if single_voice_gender == "female" else "male"
    else:
        gender = "female" if speaker == 1 else "male"
    candidates = VOICE_LIBRARY.get(lang, {}).get(gender, [])
    if not candidates:
        candidates = VOICE_LIBRARY[lang]["male"] + VOICE_LIBRARY[lang]["female"]
    voice = candidates[0]

    per_speaker = overrides.get(f"speaker_{speaker}") or overrides.get(str(speaker)) or {}
    if isinstance(per_speaker, dict):
        chosen = per_speaker.get(lang)
        if isinstance(chosen, dict):
            voice = str(chosen.get(gender) or chosen.get("voice") or voice)
        elif isinstance(chosen, str):
            voice = chosen
    lang_defaults = overrides.get(lang, {})
    if speaker == 0 and isinstance(lang_defaults, dict) and lang_defaults.get("male"):
        voice = str(lang_defaults["male"])
    elif speaker == 1 and isinstance(lang_defaults, dict) and lang_defaults.get("female"):
        voice = str(lang_defaults["female"])

    if voice not in {v for group in VOICE_LIBRARY.values() for voices in group.values() for v in voices}:
        logger.warning("unknown voice override; falling back to library", extra={"voice": voice, "lang": lang})
        voice = candidates[0]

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
    # Report the gender of the voice actually chosen, not of the cluster label:
    # an override may deliberately map a male-labelled cluster to a female voice.
    actual_gender = next(
        (
            candidate_gender
            for group in VOICE_LIBRARY.values()
            for candidate_gender, names in group.items()
            if voice in names
        ),
        gender,
    )
    return VoicePlan(voice=voice, style=chosen_style, gender=actual_gender)
