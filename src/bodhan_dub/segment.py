"""Per-segment dubbing state machine: translate -> synthesize -> fit -> QA."""

from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Any

from .accounting import QA_ASR
from .audio_validation import validate_audio_file
from .clients import Clients
from .config import Settings
from .glossary import Glossary
from .media import read_wav, write_wav
from .qa import assess
from .retries import stage_retry
from .segmentation import Segment
from .state import JobState
from .text import condense_english, normalize_whitespace, protected_terms
from .timing import fit_clip
from .translation import (
    PreparedTranslation,
    resolve_translation_override,
    translate_with_truncation_check,
    validate_translation,
)
from .voices import VoicePlan


class SynthesisValidationError(RuntimeError):
    status = 500
    code = "invalid_audio"


class TranslationValidationError(RuntimeError):
    status = 422
    code = "invalid_translation"


class SpeedLimitError(RuntimeError):
    status = 422
    code = "speed_limit_exceeded"


def keep_translation_on_record(
    record: dict[str, Any],
    translation: str,
    english: str,
    notes: list[str] | None = None,
) -> None:
    """Store target text as soon as Indic-Translate returns it.

    A later stage (TTS, timing fit, QA) may still fail or skip the segment. The
    translation is billable, deterministic output and must not vanish from
    segments.<lang>.json because of a downstream failure.
    """
    record["translation"] = translation
    record["expected_text"] = english
    record["expected_translated_text"] = translation
    if notes is not None:
        record["translation_notes"] = list(notes)


class SegmentProcessor:
    def __init__(
        self,
        *,
        settings: Settings,
        clients: Clients,
        ledger: Any,
        state: JobState,
        glossary: Glossary,
        logger: logging.Logger,
        lang: str,
        raw_texts: dict[str, str],
        translation_overrides: dict[str, str],
    ) -> None:
        self.settings = settings
        self.clients = clients
        self.ledger = ledger
        self.state = state
        self.glossary = glossary
        self.logger = logger
        self.lang = lang
        self.raw_texts = raw_texts
        self.overrides = translation_overrides

    # ----- translation -------------------------------------------------

    def _translate_stage(self, english: str, segment_id: str) -> tuple[str, int]:
        def call(_: int) -> tuple[str, int]:
            result = translate_with_truncation_check(
                self.clients, english, self.lang, self.settings.script, segment_id,
            )
            text = str(result.get("translation", "")).strip()
            if not text:
                raise RuntimeError("Indic-Translate returned empty text")
            return text, int(result.get("usage", {}).get("completion_tokens", 0))

        return stage_retry(
            "translation", call,
            attempts=self.settings.max_translate_attempts,
            base_delay_s=self.settings.retry_base_delay_s,
            max_delay_s=self.settings.retry_max_delay_s,
            ledger=self.ledger,
            logger=self.logger,
            segment_id=segment_id,
            language=self.lang,
            logical_id=f"{self.lang}:{segment_id}:translation",
        )

    def _finalize_translation(
        self,
        segment: Segment,
        translation: str,
        notes: list[str] | None = None,
    ) -> tuple[str, list[str]]:
        translation, override_source = resolve_translation_override(
            str(segment.id), str(segment.text), translation, self.overrides,
        )
        final_notes = validate_translation(
            str(segment.text), translation, self.lang, script=self.settings.script,
        )
        if override_source:
            final_notes.append(f"translation_override:{override_source}")
        if notes:
            final_notes.extend(notes)
        blocking = [note for note in final_notes if note.startswith("error_")]
        if blocking:
            raise TranslationValidationError("; ".join(sorted(set(blocking))))
        return translation, sorted(set(final_notes))

    # ----- TTS and timing ---------------------------------------------

    def _synthesize(
        self,
        translation: str,
        voice: VoicePlan,
        segment_id: str,
        synth_path: Path,
    ) -> Path:
        def call(_: int) -> Path:
            audio = self.clients.speak.speak(
                translation, voice.voice, self.lang, voice.style,
                segment_id=segment_id,
            )
            synth_path.write_bytes(audio)
            validation = validate_audio_file(synth_path, expected_sr=24000)
            if not validation.passed:
                raise SynthesisValidationError(
                    f"synthesized audio invalid: {validation.reason}",
                )
            return synth_path

        path = stage_retry(
            "tts", call,
            attempts=self.settings.max_synth_attempts,
            base_delay_s=self.settings.retry_base_delay_s,
            max_delay_s=self.settings.retry_max_delay_s,
            ledger=self.ledger,
            logger=self.logger,
            segment_id=segment_id,
            language=self.lang,
            logical_id=f"{self.lang}:{segment_id}:tts:{voice.voice}",
        )
        self.state.set(
            self.lang, segment_id, "SYNTHESIZED", voice=voice.voice, synth=str(path),
        )
        return path

    def _condense(
        self,
        english: str,
        segment_id: str,
        target_s: float,
    ) -> str:
        target_words = max(4, int(target_s * self.settings.condense_words_per_second))
        protected = protected_terms(self.glossary, english)
        shortened = condense_english(
            english, self.clients, self.logger, segment_id,
            target_s=target_s, max_words=target_words, protected=protected,
        )
        if shortened.strip() == english.strip():
            # The word budget may already be above the source length. Fall back
            # to proportion-based shortening before giving up.
            shortened = condense_english(
                english, self.clients, self.logger, segment_id,
                target_s=target_s, max_words=None, protected=protected,
            )
        return shortened

    def _render_audio(
        self,
        segment: Segment,
        voice: VoicePlan,
        available_s: float,
        record: dict[str, Any],
        translation: str,
        english: str,
    ) -> tuple[Path, str, str, str, float]:
        """Synthesize and fit, condensing English when it is too long.

        Returns ``(fitted_path, fitted_rel, translation, english, speed)``.
        A QA retry can call this again with the translation already paid for.
        """
        segment_id = str(segment.id)
        work = self.settings.out / self.lang / ".work"
        work.mkdir(parents=True, exist_ok=True)
        synth_path = work / f"{segment_id}_synth.wav"
        fitted_path = work / f"{segment_id}_fit.wav"
        fitted_rel = f"{self.lang}/.work/{segment_id}_fit.wav"
        source_for_translation = english

        for attempt in range(1, self.settings.max_seg_attempts + 1):
            record["tts_input_chars"] += len(translation)
            self.logger.debug("fit attempt synth", extra={
                "stage": "fit", "segment_id": segment_id, "lang": self.lang,
                "attempt": attempt, "translation_chars": len(translation),
                "english": source_for_translation[:80],
            })
            self._synthesize(translation, voice, segment_id, synth_path)
            audio_raw, sr_raw = read_wav(synth_path, target_sr=24000)
            fit = fit_clip(
                audio_raw, sr_raw, available_s,
                max_speed=self.settings.max_speed,
                gentle_max_speed=self.settings.gentle_max_speed,
            )
            record["tts_duration_s"] = round(fit.trimmed_s, 3)
            record["fit_target_s"] = round(max(0.2, available_s), 3)
            record["hollow_risk"] = fit.hollow_risk

            if fit.needs_condense:
                if attempt >= self.settings.max_seg_attempts:
                    raise SpeedLimitError(
                        f"segment needs {fit.speed:.3f}x to fit {available_s:.2f}s "
                        f"(max {self.settings.max_speed:.3f}x)",
                    )
                shortened = self._condense(
                    source_for_translation, segment_id, max(0.2, available_s),
                )
                if (
                    not shortened.strip()
                    or shortened.strip() == source_for_translation.strip()
                ):
                    raise SpeedLimitError(
                        f"segment needs {fit.speed:.3f}x to fit {available_s:.2f}s "
                        f"(max {self.settings.max_speed:.3f}x); no shorter English available",
                    )
                translation, english = self._apply_condensed_translation(
                    segment, record, shortened,
                )
                source_for_translation = shortened
                continue

            if fit.hollow_risk and attempt < self.settings.max_seg_attempts:
                shortened = self._condense(
                    source_for_translation, segment_id, max(0.2, available_s),
                )
                if (
                    shortened.strip()
                    and shortened.strip() != source_for_translation.strip()
                ):
                    translation, english = self._apply_condensed_translation(
                        segment, record, shortened,
                    )
                    source_for_translation = shortened
                    continue

            write_wav(fitted_path, fit.audio, sr_raw)
            record["fit_action"] = fit.action
            record["placed_s"] = round(len(fit.audio) / max(1, sr_raw), 3)
            return fitted_path, fitted_rel, translation, english, fit.speed

        raise SpeedLimitError("no shorter rendering succeeded")

    def _apply_condensed_translation(
        self,
        segment: Segment,
        record: dict[str, Any],
        shortened: str,
    ) -> tuple[str, str]:
        segment_id = str(segment.id)
        record["retries_by_stage"]["timing"] = (
            record["retries_by_stage"].get("timing", 0) + 1
        )
        record["retries"] += 1
        record["source_condensed"] = shortened
        record["english_versions_tried"] += 1
        translation, tokens = self._translate_stage(shortened, segment_id)
        translation, notes = self._finalize_translation(
            segment, translation, ["warn_source_condensed"],
        )
        record["translation_tokens"] = record.get("translation_tokens", 0) + tokens
        record["translation_source"] = "segment_condensed"
        record["translation_notes"] = notes
        keep_translation_on_record(record, translation, shortened, notes)
        self.state.set(
            self.lang, segment_id, "TRANSLATED",
            translation=translation, source_text=str(segment.text),
            translation_notes=notes, translation_source="segment_condensed",
        )
        return translation, shortened

    # ----- QA ----------------------------------------------------------

    def _transcribe_for_qa(self, qa_wav: Path, segment_id: str) -> str:
        def call(_: int) -> str:
            try:
                return self.clients.transcribe.transcribe(
                    qa_wav, self.lang, segment_id=f"{segment_id}_qa", qa=True,
                )
            except TypeError:
                # Test doubles and older integrations may not accept qa=.
                return self.clients.transcribe.transcribe(
                    qa_wav, self.lang, segment_id=f"{segment_id}_qa",
                )

        return stage_retry(
            QA_ASR, call,
            attempts=self.settings.max_transcribe_attempts,
            base_delay_s=self.settings.retry_base_delay_s,
            max_delay_s=self.settings.retry_max_delay_s,
            ledger=self.ledger,
            logger=self.logger,
            segment_id=segment_id,
            language=self.lang,
            logical_id=f"{self.lang}:{segment_id}:qa_transcribe",
        )

    def _validate_fit(self, fitted_path: Path, available_s: float, segment_id: str) -> Any:
        validation = validate_audio_file(
            fitted_path, expected_sr=24000,
            expected_duration_s=max(0.2, available_s), duration_tolerance_s=0.5,
        )
        if not validation.passed:
            self.state.fail(self.lang, segment_id, "FAILED", validation.reason)
            raise SynthesisValidationError(f"fitted audio invalid: {validation.reason}")
        return validation

    def _run_qa(
        self,
        segment: Segment,
        qa_reason: str | None,
        fitted_path: Path,
        available_s: float,
        translation: str,
        english: str,
        voice: VoicePlan,
        record: dict[str, Any],
        alternate: VoicePlan | None = None,
    ) -> tuple[str, str, str, float]:
        """Return updated ``(fitted_path, translation, english, speed)``."""
        segment_id = str(segment.id)
        work = self.settings.out / self.lang / ".work"
        needs_qa = self.settings.qa_mode != "off" and bool(qa_reason)
        record["qa_reason"] = qa_reason or ""
        if not needs_qa:
            record["qa_status"] = "skipped"
            self.state.set(self.lang, segment_id, "COMPLETED")
            return fitted_path, translation, english, float(record.get("speed") or 1.0)

        prior = self.state.get(self.lang, segment_id) if self.settings.resume else {}
        max_qa_attempts = (
            self.settings.max_qa_attempts if self.settings.retry_on_qa_failure else 1
        )
        speed = float(record.get("speed") or 1.0)
        while True:
            record["qa_attempts"] += 1
            cached_qa = (
                record["qa_attempts"] == 1
                and "qa" not in record["cached_stages"]
                and self.state.reached(self.lang, segment_id, "VALIDATED")
                and prior.get("qa")
            )
            if cached_qa:
                qa_data = dict(prior["qa"])
                record["cached_stages"].append("qa")
            else:
                qa_wav = work / f"{segment_id}_qa.wav"
                audio16, sr16 = read_wav(fitted_path, target_sr=16000)
                write_wav(qa_wav, audio16, sr16)
                back = self._transcribe_for_qa(qa_wav, segment_id)
                qa_data = assess(translation, back).to_dict()
                self.state.set(
                    self.lang, segment_id, "VALIDATED",
                    qa=qa_data, back_transcript=back,
                )

            record.update({
                "qa": qa_data,
                "back_transcript": qa_data.get("back_transcript", ""),
                "similarity": qa_data.get("similarity"),
            })
            if qa_data.get("passed"):
                record["qa_status"] = "passed"
                self.state.set(self.lang, segment_id, "COMPLETED")
                return fitted_path, translation, english, speed

            record["qa_status"] = "failed"
            if record["qa_attempts"] >= max_qa_attempts:
                self.state.fail(
                    self.lang, segment_id, "QA_FAILED",
                    str(qa_data.get("reason", "QA failed")),
                )
                return fitted_path, translation, english, speed

            record["retries_by_stage"]["qa"] = (
                record["retries_by_stage"].get("qa", 0) + 1
            )
            record["retries_by_stage"]["tts"] = (
                record["retries_by_stage"].get("tts", 0) + 1
            )
            record["retries"] += 1
            self.logger.info("regenerating audio after QA failure", extra={
                "stage": "qa", "lang": self.lang, "segment_id": segment_id,
                "attempt": record["qa_attempts"], "reason": qa_data.get("reason", ""),
            })
            retry_voice = alternate or voice
            if retry_voice is not voice:
                record["voice"] = retry_voice.voice
                record["voice_recovery"] = retry_voice.voice
            fitted_path, _, translation, english, speed = self._render_audio(
                segment, retry_voice, available_s, record, translation, english,
            )
            validation = self._validate_fit(fitted_path, available_s, segment_id)
            record["audio_validation"] = validation.to_dict()
            audio, sr = read_wav(fitted_path, target_sr=24000)
            record.update({
                "speed": round(speed, 4),
                "audio_duration_s": round(len(audio) / sr, 3),
                "placed_s": round(len(audio) / sr, 3),
            })
            self.state.set(
                self.lang, segment_id, "VALIDATED",
                fitted=str(fitted_path.relative_to(self.settings.out)).replace("\\", "/"),
                translation=translation,
            )

    # ----- public entry point -----------------------------------------

    def process(
        self,
        segment: Segment,
        voice: VoicePlan,
        available_s: float,
        prepared: PreparedTranslation | None,
        qa_reason: str | None,
        alternate: VoicePlan | None = None,
    ) -> dict[str, Any]:
        settings = self.settings
        segment_id = str(segment.id)
        started = time.perf_counter()
        work = settings.out / self.lang / ".work"
        work.mkdir(parents=True, exist_ok=True)
        fitted_path = work / f"{segment_id}_fit.wav"
        fitted_rel = f"{self.lang}/.work/{segment_id}_fit.wav"

        record: dict[str, Any] = {
            "id": segment_id, "start": segment.start, "end": segment.end,
            "source_text": segment.text,
            "raw_source_text": self.raw_texts.get(segment.chunk_id, ""),
            "speaker": segment.speaker,
            "voice": voice.voice, "voice_recovery": "", "translation": "", "expected_text": "",
            "translation_notes": [], "translation_source": "segment",
            "translation_tokens": 0, "source_condensed": "",
            "audio_duration_s": 0.0, "speed": 1.0, "fit_action": "", "placed_s": 0.0,
            "tts_duration_s": 0.0, "fit_target_s": 0.0, "hollow_risk": False,
            "english_versions_tried": 1,
            "qa": None, "qa_status": "not_selected", "qa_reason": "", "qa_attempts": 0,
            "expected_translated_text": "", "back_transcript": "",
            "similarity": None, "audio_validation": None,
            "translation_status": "missing", "tts_input_chars": 0,
            "retries": 0, "retries_by_stage": {}, "status": "failed", "error": "",
            "cached_stages": [], "processing_s": 0.0,
        }

        english = normalize_whitespace(str(segment.text))
        translation = ""
        record["expected_text"] = english

        try:
            state = self.state.get(self.lang, segment_id)
            translation = str(state.get("translation", "")) if settings.resume else ""
            if translation and self.state.reached(self.lang, segment_id, "TRANSLATED"):
                record["cached_stages"].append("translation")
                record["translation_source"] = str(
                    state.get("translation_source") or "resumed"
                )
                record["translation_notes"] = list(state.get("translation_notes") or [])
            elif prepared is not None:
                translation, notes = self._finalize_translation(segment, prepared.text)
                record["translation_tokens"] = prepared.tokens
                record["translation_source"] = prepared.source
                record["translation_notes"] = notes
            else:
                translation, tokens = self._translate_stage(english, segment_id)
                translation, notes = self._finalize_translation(segment, translation)
                record["translation_tokens"] = tokens
                record["translation_notes"] = notes
                record["translation_source"] = "segment"

            keep_translation_on_record(
                record, translation, english, record["translation_notes"],
            )
            if "translation" not in record["cached_stages"]:
                # Persist billable target text before any TTS/fit attempt so a
                # later failure never loses it on resume.
                self.state.set(
                    self.lang, segment_id, "TRANSLATED",
                    translation=translation, source_text=str(segment.text),
                    translation_notes=record["translation_notes"],
                    translation_source=record["translation_source"],
                )

            reused = self._reuse_fitted(segment_id)
            if reused is not None and self.state.reached(self.lang, segment_id, "SYNTHESIZED"):
                record["cached_stages"].append("tts")
                fitted_path = reused
                fitted_rel = str(fitted_path.relative_to(settings.out)).replace("\\", "/")
                audio, sr = read_wav(fitted_path, target_sr=24000)
                record["audio_duration_s"] = round(len(audio) / sr, 3)
                record["placed_s"] = round(len(audio) / sr, 3)
            else:
                fitted_path, fitted_rel, translation, english, speed = self._render_audio(
                    segment, voice, available_s, record, translation, english,
                )
                record["speed"] = round(speed, 4)
                audio, sr = read_wav(fitted_path, target_sr=24000)
                record["audio_duration_s"] = round(len(audio) / sr, 3)
                record["placed_s"] = round(len(audio) / sr, 3)

            validation = self._validate_fit(fitted_path, available_s, segment_id)
            record["audio_validation"] = validation.to_dict()
            self.state.set(
                self.lang, segment_id, "VALIDATED",
                fitted=fitted_rel, translation=translation,
            )
            keep_translation_on_record(
                record, translation, english, record["translation_notes"],
            )

            fitted_path, translation, english, speed = self._run_qa(
                segment, qa_reason, fitted_path, available_s,
                translation, english, voice, record, alternate,
            )
            record["speed"] = round(speed, 4)
            keep_translation_on_record(
                record, translation, english, record["translation_notes"],
            )
            record["status"] = "ok" if record["qa_status"] != "failed" else "ok_qa_flagged"
        except Exception as exc:
            record["status"] = "skipped"
            code = str(getattr(exc, "code", "") or "")
            record["error"] = f"{code}: {exc}" if code else f"{type(exc).__name__}: {exc}"
            self.state.fail(self.lang, segment_id, "FAILED", record["error"])
            self.logger.error("segment attempt failed", extra={
                "stage": "segment", "lang": self.lang, "segment_id": segment_id,
                "error": record["error"],
            })
        finally:
            record["translation_status"] = (
                "ok" if str(record.get("translation", "")).strip() else "missing"
            )
            record["retries_by_stage"] = record.get("retries_by_stage", {})
            record["processing_s"] = round(time.perf_counter() - started, 3)
        return record

    def _reuse_fitted(self, segment_id: str) -> Path | None:
        raw = self.state.get(self.lang, segment_id).get("fitted", "")
        if not raw:
            return None
        path = Path(raw)
        if not path.is_absolute():
            path = self.settings.out / path
        return path if path.exists() else None
