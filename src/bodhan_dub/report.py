"""Machine-readable run report, including cost and quality-target observations."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import (
    COST_PER_10K_TTS_CHARS,
    COST_PER_10K_TRANSLATION_TOKENS,
    COST_PER_INPUT_AUDIO_MINUTE,
    Settings,
)


def cost_breakdown(audio_seconds: float, tokens: int, tts_chars: int) -> dict[str, Any]:
    transcribe = COST_PER_INPUT_AUDIO_MINUTE * audio_seconds / 60.0
    translate = COST_PER_10K_TRANSLATION_TOKENS * tokens / 10_000.0
    speak = COST_PER_10K_TTS_CHARS * tts_chars / 10_000.0
    return {
        "transcribe_inr": round(transcribe, 4),
        "translate_inr": round(translate, 4),
        "speak_inr": round(speak, 4),
        "total_inr": round(transcribe + translate + speak, 4),
        "inputs": {"audio_seconds": round(audio_seconds, 2), "output_tokens": tokens, "tts_chars": tts_chars},
    }


class Report:
    def __init__(self, settings: Settings) -> None:
        self.path = settings.out / "report.json"
        self.data: dict[str, Any] = {
            "schema_version": 1,
            "started_at": datetime.now(timezone.utc).isoformat(),
            "run": {
                "input": str(settings.input),
                "languages": settings.langs,
                "options": {
                    "code_mixed": settings.code_mixed,
                    "script": settings.script,
                    "style": settings.style,
                    "voice_gender": settings.voice_gender,
                    "max_workers": settings.max_workers,
                    "use_llm": settings.use_llm,
                },
                "status": "running",
            },
            "input_video": {},
            "transcript": {},
            "languages": {},
            "api_usage": {},
            "cost": {},
            "quality_targets": {},
            "errors": [],
        }

    def set_input(self, meta: dict[str, Any]) -> None:
        self.data["input_video"] = meta

    def set_transcript(self, transcript: dict[str, Any]) -> None:
        self.data["transcript"] = {
            "segment_count": len(transcript.get("segments", [])),
            "chunk_count": len(transcript.get("chunks", [])),
        }

    def add_language(self, lang: str, payload: dict[str, Any]) -> None:
        self.data["languages"][lang] = payload

    def fail_global(self, exc: BaseException) -> None:
        self.data["errors"].append(f"{type(exc).__name__}: {exc}")
        self.data["run"]["status"] = "failed"

    def finish(self, settings: Settings, clients: Any, elapsed_s: float, *, logger: Any = None) -> dict[str, Any]:
        stats = {
            "transcribe": clients.transcribe.stats.as_dict(),
            "translate": clients.translate.stats.as_dict(),
            "speak": clients.speak.stats.as_dict(),
        }
        self.data["api_usage"] = stats
        total_audio = stats["transcribe"]["audio_seconds"]
        total_tokens = stats["translate"]["translated_tokens"]
        total_chars = stats["speak"]["tts_chars"]
        self.data["cost"] = cost_breakdown(total_audio, total_tokens, total_chars)
        self.data["run"]["finished_at"] = datetime.now(timezone.utc).isoformat()
        self.data["run"]["elapsed_s"] = round(elapsed_s, 3)

        languages = list(self.data["languages"].values())
        failed = [lang for lang, payload in self.data["languages"].items() if payload.get("status") != "ok"]
        self.data["run"]["status"] = "failed" if (failed or self.data["errors"]) else "ok"
        self.data["run"]["failed_languages"] = failed

        durations = [p.get("output_duration_s", 0) for p in languages if p.get("output_duration_s")]
        input_duration = float(self.data["input_video"].get("duration") or 0)
        self.data["quality_targets"] = {
            "segment_sync_ms": {
                "target": "<= 300",
                "observed_max_ms": max((p.get("max_start_offset_ms", 0) for p in languages), default=0),
                "measured_segments": sum(p.get("sync_measured_segments", 0) for p in languages),
                "note": "Source speech onset vs dubbed speech onset on the speech-only bus, measured with 10 ms frames after onset-based re-timing.",
            },
            "speed_change": {
                "target": "0.85x - 1.20x",
                "violations": sum(p.get("speed_violations", 0) for p in languages),
                "note": "Stretch is clamped to the allowed range; overlong segments are condensed on the English side instead.",
            },
            "coverage": {
                "target": "every segment dubbed or skipped with reason",
                "dubbed": sum(p.get("dubbed_segments", 0) for p in languages),
                "skipped": sum(p.get("skipped_segments", 0) for p in languages),
            },
            "content_fidelity": {
                "target": "CER reported for every segment",
                "mean_cer": round(
                    sum(p.get("mean_cer", 0) for p in languages) / max(1, len(languages)), 4
                ),
                "note": "Indic-Transcribe back-transcription of each dubbed clip vs the Indic-Translate output.",
            },
            "total_length": {
                "target": "+/- 100 ms",
                "observed_delta_ms": round(max(
                    [abs(d - input_duration) * 1000 for d in durations]
                    + [abs(p.get("stream_alignment", {}).get("duration_delta_ms", 0)) for p in languages]
                    or [0]
                ), 1),
                "stream_start_delta_ms": round(max(
                    (abs(p.get("stream_alignment", {}).get("start_delta_ms", 0)) for p in languages), default=0
                ), 2),
            },
            "loudness": {
                "target": "-16 LUFS +/- 1",
                "note": "Speech bus is loudness-normalized before mixing; original speech is suppressed across all VAD speech windows.",
            },
            "runtime": {"target": "5 min video x 3 langs < 30 min", "elapsed_s": round(elapsed_s, 1)},
        }
        self.path.write_text(json.dumps(self.data, ensure_ascii=False, indent=2), encoding="utf-8")
        if logger:
            logger.info("run report written", extra={"stage": "report", "path": str(self.path), "status": self.data["run"]["status"]})
        return self.data
