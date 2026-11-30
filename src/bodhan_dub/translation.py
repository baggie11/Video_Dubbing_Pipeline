"""Window translation, deterministic validation and reviewed overrides.

Indic-Translate takes a single ``text`` field and has no context parameter. To
give each segment surrounding English context, consecutive segments are grouped
into a window and translated in one request. Each segment is wrapped in a stable
``[id] ... [/id]`` marker. The response is parsed back by marker id. If a marker
is missing, duplicated or the target text fails a generic script/content check,
only that segment is retried on its own.

The module contains no target-language text and no video-specific phrase maps.
Target text comes from Indic-Translate or from an explicit user-supplied
``--translation-overrides`` file.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence

import yaml

from .clients import Clients
from .config import Settings
from .retries import stage_retry
from .state import JobState
from .text import canonical_tokens, numeric_tokens, normalize_whitespace

# Unicode blocks used by the languages this recipe accepts. Keys are lower-case
# script names; values are inclusive code-point ranges.
SCRIPT_RANGES: dict[str, tuple[int, int]] = {
    "devanagari": (0x0900, 0x097F),
    "bengali": (0x0980, 0x09FF),
    "gurmukhi": (0x0A00, 0x0A7F),
    "gujarati": (0x0A80, 0x0AFF),
    "oriya": (0x0B00, 0x0B7F),
    "tamil": (0x0B80, 0x0BFF),
    "telugu": (0x0C00, 0x0C7F),
    "kannada": (0x0C80, 0x0CFF),
    "malayalam": (0x0D00, 0x0D7F),
    "arabic": (0x0600, 0x06FF),
    "meetei": (0xABC0, 0xABFF),
    "ol_chiki": (0x1C50, 0x1C7F),
}

# Some languages share a script or support a documented script variant.
SCRIPT_BY_LANGUAGE: dict[str, tuple[str, ...]] = {
    "as": ("bengali",),
    "bn": ("bengali",),
    "brx": ("devanagari",),
    "doi": ("devanagari",),
    "gu": ("gujarati",),
    "hi": ("devanagari",),
    "kn": ("kannada",),
    "kok": ("devanagari",),
    "ks": ("arabic",),
    "ks-deva": ("devanagari",),
    "mai": ("devanagari",),
    "ml": ("malayalam",),
    "mni": ("meetei", "bengali"),
    "mni-beng": ("bengali",),
    "mr": ("devanagari",),
    "ne": ("devanagari",),
    "or": ("oriya",),
    "pa": ("gurmukhi",),
    "sa": ("devanagari",),
    "sat": ("ol_chiki",),
    "sd": ("arabic",),
    "sd-arab": ("arabic",),
    "ta": ("tamil",),
    "te": ("telugu",),
    "ur": ("arabic",),
}

DANDA = {0x0964, 0x0965}
LATIN_RE = re.compile(r"[A-Za-z]")
MARKER_RE = re.compile(
    r"\[\s*(?P<id>[A-Za-z0-9_]+)\s*\]\s*(?P<text>.*?)\s*\[\s*/\s*(?P=id)\s*\]",
    flags=re.IGNORECASE | re.DOTALL,
)
TAG_RE = re.compile(r"\[/?\s*[A-Za-z0-9_]+\s*\]")


@dataclass(frozen=True)
class PreparedTranslation:
    text: str
    tokens: int
    source: str


@dataclass
class TranslationPlan:
    primary: dict[str, PreparedTranslation] = field(default_factory=dict)
    diagnostics: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class TranslationWindow:
    id: str
    segment_ids: tuple[str, ...]
    text: str


def normalize_english_for_translation(text: str) -> str:
    """Collapse whitespace only; no phrase or number rewriting."""
    return normalize_whitespace(text)


def normalize_key(text: str) -> str:
    """Case/whitespace-insensitive key used for reusable phrase overrides."""
    return normalize_whitespace(text).lower()


def load_job_overrides(path: Path | None) -> dict[str, str]:
    """Load optional overrides keyed by segment id or full English text."""
    if not path or not path.exists():
        return {}
    raw = path.read_text(encoding="utf-8")
    data: Any = yaml.safe_load(raw) if path.suffix.lower() in {".yaml", ".yml"} else json.loads(raw)
    if not isinstance(data, dict):
        return {}
    # A blank override means "no reviewed translation available"; keeping it
    # would blank out a perfectly good model result later in the pipeline.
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
    """Return ``(translation, override_source)``.

    A segment-id key wins over a full-English-text key; both win over the model
    output. Overrides are always supplied by the caller.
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


def _script_of(char: str) -> str | None:
    code = ord(char)
    if code in DANDA:
        return None
    for name, (low, high) in SCRIPT_RANGES.items():
        if low <= code <= high:
            return name
    return None


def scripts_present(text: str) -> set[str]:
    return {script for char in str(text) if (script := _script_of(char))}


def has_latin(text: str) -> bool:
    return bool(LATIN_RE.search(str(text)))


def validate_translation(
    source: str,
    translation: str,
    lang: str,
    *,
    script: str = "native",
) -> list[str]:
    """Return blocking ``error_*`` and advisory ``warn_*`` notes.

    The checks are generic: required target script, foreign-script detection,
    untranslated-source detection and a numeric-preservation advisory. There is
    no target-language word list here.
    """
    notes: list[str] = []
    text = str(translation).strip()
    if not text:
        return ["error_empty_translation"]

    language = str(lang).lower()
    targets = SCRIPT_BY_LANGUAGE.get(language, ())
    present = scripts_present(text)
    latin = has_latin(text)
    mode = str(script or "native").lower()

    if targets:
        target_present = bool(present & set(targets))
        foreign = sorted(present - set(targets))
        if mode == "roman":
            if not latin:
                notes.append("warn_no_latin_script")
        elif mode == "codemix":
            if not target_present:
                if latin:
                    notes.append("warn_no_target_script_codemix")
                else:
                    notes.append("error_no_target_script")
            if foreign:
                notes.append(f"error_foreign_script:{foreign[0]}")
        else:
            if not target_present:
                if foreign:
                    notes.append(f"error_foreign_script:{foreign[0]}")
                else:
                    notes.append("error_no_target_script")
            elif foreign:
                notes.append(f"warn_foreign_script:{foreign[0]}")

    source_tokens = canonical_tokens(source)
    if (
        language != "en"
        and source_tokens
        and source_tokens == canonical_tokens(text)
        and not any(char > "\x7f" for char in str(source))
    ):
        notes.append("error_untranslated_source")

    if numeric_tokens(source) and not any(char.isdigit() for char in text):
        notes.append("warn_numbers_not_preserved")

    source_len = max(1, len(str(source).strip()))
    ratio = len(text) / source_len
    if ratio < 0.20 or ratio > 6.0:
        notes.append("warn_length_ratio")

    return sorted(set(notes))


def translate_with_truncation_check(
    clients: Clients,
    english: str,
    lang: str,
    script: str,
    segment_id: str,
) -> dict[str, Any]:
    """Call Indic-Translate, retrying once or twice if the output was truncated."""
    translation_input = normalize_english_for_translation(english)
    result = clients.translate.translate(
        translation_input, lang, script=script, segment_id=segment_id,
    )
    for _ in range(2):
        if not result.get("truncated"):
            break
        budget = max(256, len(translation_input) * 6)
        result = clients.translate.translate(
            translation_input, lang, script=script, segment_id=segment_id,
            max_output_tokens=budget,
        )
    if result.get("truncated"):
        raise RuntimeError("Indic-Translate output was truncated")
    return result


def build_translation_windows(
    segments: Sequence[Any],
    *,
    max_segments: int,
    max_chars: int,
) -> list[TranslationWindow]:
    """Group consecutive segments into marker-wrapped translation requests."""
    windows: list[TranslationWindow] = []
    current: list[Any] = []
    current_chars = 0

    def flush() -> None:
        if not current:
            return
        ids = tuple(str(segment.id) for segment in current)
        body = "\n".join(
            f"[{segment.id}] {normalize_english_for_translation(segment.text)} [/{segment.id}]"
            for segment in current
        )
        windows.append(TranslationWindow(
            id=f"w{len(windows) + 1:03d}", segment_ids=ids, text=body,
        ))
        current.clear()

    for segment in segments:
        unit = (
            f"[{segment.id}] {normalize_english_for_translation(segment.text)} "
            f"[/{segment.id}]"
        )
        if current and (
            len(current) >= max(1, int(max_segments))
            or current_chars + len(unit) + 1 > max(200, int(max_chars))
        ):
            flush()
            current_chars = 0
        current.append(segment)
        current_chars += len(unit) + 1
    flush()
    return windows


def parse_window_translation(text: str, expected_ids: Sequence[str]) -> dict[str, str]:
    """Extract target text by marker id, ignoring stray or malformed markers."""
    expected = {str(segment_id).lower(): str(segment_id) for segment_id in expected_ids}
    parsed: dict[str, str] = {}
    for match in MARKER_RE.finditer(text or ""):
        segment_id = expected.get(match.group("id").lower())
        if segment_id is None or segment_id in parsed:
            continue
        cleaned = TAG_RE.sub(" ", match.group("text") or "")
        cleaned = normalize_whitespace(cleaned)
        if cleaned:
            parsed[segment_id] = cleaned
    return parsed


def split_tokens(total: int, count: int) -> dict[int, int]:
    """Distribute a window token count deterministically across its segments."""
    if count <= 0:
        return {}
    total = max(0, int(total))
    base, remainder = divmod(total, count)
    return {index: base + (1 if index < remainder else 0) for index in range(count)}


class WindowTranslator:
    """Translate segments in windows, falling back per segment when needed."""

    def __init__(
        self,
        clients: Clients,
        settings: Settings,
        ledger: Any,
        logger: logging.Logger,
    ) -> None:
        self.clients = clients
        self.settings = settings
        self.ledger = ledger
        self.logger = logger

    def _retry(
        self,
        call: Any,
        *,
        language: str,
        segment_id: str,
        logical_id: str,
    ) -> Any:
        return stage_retry(
            "translation", call,
            attempts=self.settings.max_translate_attempts,
            base_delay_s=self.settings.retry_base_delay_s,
            max_delay_s=self.settings.retry_max_delay_s,
            ledger=self.ledger,
            logger=self.logger,
            segment_id=segment_id,
            language=language,
            logical_id=logical_id,
        )

    def _translate_text(self, english: str, lang: str, segment_id: str) -> tuple[str, int]:
        def call(_: int) -> tuple[str, int]:
            result = translate_with_truncation_check(
                self.clients, english, lang, self.settings.script, segment_id,
            )
            text = str(result.get("translation", "")).strip()
            if not text:
                raise RuntimeError("Indic-Translate returned empty text")
            return text, int(result.get("usage", {}).get("completion_tokens", 0))

        return self._retry(
            call,
            language=lang,
            segment_id=segment_id,
            logical_id=f"{lang}:{segment_id}:translation",
        )

    def prepare(
        self,
        segments: Sequence[Any],
        lang: str,
        state: JobState,
    ) -> TranslationPlan:
        diagnostics: dict[str, Any] = {
            "mode": "window",
            "window_max_segments": self.settings.translation_window_segments,
            "window_max_chars": self.settings.translation_window_chars,
            "windows": 0,
            "window_calls": 0,
            "window_translations": 0,
            "window_tokens": 0,
            "unallocated_window_tokens": 0,
            "fallback_calls": 0,
            "fallback_translations": 0,
            "window_failures": [],
            "fallback_failures": [],
            "reused_from_state": 0,
        }
        pending: list[Any] = []
        for segment in segments:
            prior = state.get(lang, segment.id) if self.settings.resume else {}
            if (
                self.settings.resume
                and state.reached(lang, segment.id, "TRANSLATED")
                and str(prior.get("translation", "")).strip()
            ):
                diagnostics["reused_from_state"] += 1
                continue
            pending.append(segment)

        primary: dict[str, PreparedTranslation] = {}
        if not pending:
            return TranslationPlan(primary, diagnostics)

        if self.settings.translation_window_segments <= 1:
            diagnostics["mode"] = "segment"
            for segment in pending:
                segment_id = str(segment.id)
                try:
                    text, tokens = self._translate_text(str(segment.text), lang, segment_id)
                    diagnostics["window_calls"] += 1
                    diagnostics["window_tokens"] += tokens
                    primary[segment_id] = PreparedTranslation(text, tokens, "segment")
                except Exception as exc:
                    diagnostics["window_failures"].append({
                        "segment_id": segment_id, "error": str(exc),
                    })
            self.logger.info("segment translations prepared", extra={
                "stage": "translation", "lang": lang, "mode": "segment",
                "segments": len(primary), "failures": len(diagnostics["window_failures"]),
            })
            return TranslationPlan(primary, diagnostics)

        windows = build_translation_windows(
            pending,
            max_segments=self.settings.translation_window_segments,
            max_chars=self.settings.translation_window_chars,
        )
        diagnostics["windows"] = len(windows)
        by_id = {str(segment.id): segment for segment in pending}

        for window in windows:
            # A one-segment window needs no markers: the whole response belongs
            # to that segment. This keeps isolated translation exact and avoids
            # a pointless fallback call.
            if len(window.segment_ids) == 1:
                segment = by_id[window.segment_ids[0]]
                try:
                    candidate, tokens = self._translate_text(
                        str(segment.text), lang, str(segment.id),
                    )
                    diagnostics["window_calls"] += 1
                    diagnostics["window_tokens"] += tokens
                    notes = validate_translation(
                        str(segment.text), candidate, lang, script=self.settings.script,
                    )
                    if any(note.startswith("error_") for note in notes):
                        diagnostics["window_failures"].append({
                            "window": window.id, "error": "; ".join(notes),
                        })
                    else:
                        primary[str(segment.id)] = PreparedTranslation(
                            candidate, tokens, "window",
                        )
                        diagnostics["window_translations"] += 1
                except Exception as exc:
                    diagnostics["window_failures"].append({
                        "window": window.id, "error": str(exc),
                    })
                    try:
                        candidate, own_tokens = self._translate_text(
                            str(segment.text), lang, str(segment.id),
                        )
                        diagnostics["fallback_calls"] += 1
                        notes = validate_translation(
                            str(segment.text), candidate, lang,
                            script=self.settings.script,
                        )
                        if any(note.startswith("error_") for note in notes):
                            diagnostics["fallback_failures"].append({
                                "segment_id": str(segment.id),
                                "error": "; ".join(notes),
                            })
                        else:
                            diagnostics["fallback_translations"] += 1
                            primary[str(segment.id)] = PreparedTranslation(
                                candidate, own_tokens, "window_fallback",
                            )
                    except Exception as fallback_exc:
                        diagnostics["fallback_failures"].append({
                            "segment_id": str(segment.id),
                            "error": str(fallback_exc),
                        })
                continue

            window_text = ""
            tokens = 0
            try:
                window_text, tokens = self._translate_text(window.text, lang, window.id)
                diagnostics["window_calls"] += 1
            except Exception as exc:
                diagnostics["window_failures"].append({
                    "window": window.id, "error": str(exc),
                })
            diagnostics["window_tokens"] += tokens
            parsed = parse_window_translation(window_text, window.segment_ids)

            accepted: list[tuple[Any, str]] = []
            rejected: list[Any] = []
            for segment_id in window.segment_ids:
                segment = by_id.get(segment_id)
                if segment is None:
                    continue
                candidate = parsed.get(segment_id, "").strip()
                notes = (
                    validate_translation(
                        str(segment.text), candidate, lang, script=self.settings.script,
                    )
                    if candidate else ["error_missing_marker"]
                )
                if any(note.startswith("error_") for note in notes):
                    rejected.append(segment)
                else:
                    accepted.append((segment, candidate))

            allocations = split_tokens(tokens, len(accepted))
            diagnostics["unallocated_window_tokens"] += tokens - sum(allocations.values())
            for index, (segment, candidate) in enumerate(accepted):
                primary[str(segment.id)] = PreparedTranslation(
                    candidate, allocations.get(index, 0), "window",
                )
            diagnostics["window_translations"] += len(accepted)

            for segment in rejected:
                try:
                    candidate, own_tokens = self._translate_text(
                        str(segment.text), lang, str(segment.id),
                    )
                    diagnostics["fallback_calls"] += 1
                    notes = validate_translation(
                        str(segment.text), candidate, lang, script=self.settings.script,
                    )
                    if any(note.startswith("error_") for note in notes):
                        diagnostics["fallback_failures"].append({
                            "segment_id": str(segment.id),
                            "error": "; ".join(notes),
                        })
                        continue
                    diagnostics["fallback_translations"] += 1
                    primary[str(segment.id)] = PreparedTranslation(
                        candidate, own_tokens, "window_fallback",
                    )
                except Exception as exc:
                    diagnostics["fallback_failures"].append({
                        "segment_id": str(segment.id), "error": str(exc),
                    })

        self.logger.info("window translations prepared", extra={
            "stage": "translation", "lang": lang,
            "windows": diagnostics["windows"],
            "window_translations": diagnostics["window_translations"],
            "fallback_calls": diagnostics["fallback_calls"],
            "fallback_failures": len(diagnostics["fallback_failures"]),
        })
        return TranslationPlan(primary, diagnostics)
