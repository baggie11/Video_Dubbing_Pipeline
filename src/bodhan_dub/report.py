"""Machine-readable run report, including cost and quality-target observations."""

from __future__ import annotations

import json
from datetime import datetime, timezone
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


def _language_quality_gates(
    payload: dict[str, Any], input_duration: float, *, degraded: bool
) -> dict[str, Any]:
    """Gate outcomes for one language payload, using the same rules as the run."""
    total = int(payload.get("total_segments", 0) or 0)
    sync_measured = int(payload.get("sync_measured_segments", 0) or 0)
    sync_ms = float(payload.get("max_start_offset_ms", 0) or 0)
    speed_violations = int(payload.get("speed_violations", 0) or 0)
    skipped = int(payload.get("skipped_segments", 0) or 0)
    dubbed = int(payload.get("dubbed_segments", 0) or 0)
    cer_measured = int(payload.get("cer_measured_segments", 0) or 0)
    alignment = payload.get("stream_alignment") or {}
    output_duration = payload.get("output_duration_s")
    length_delta = (
        abs(float(output_duration) - input_duration) * 1000
        if output_duration is not None else float("inf")
    )
    start_delta = abs(float(alignment.get("start_delta_ms", 0) or 0))
    lufs = payload.get("measured_lufs")

    statuses = {
        "segment_sync_ms": "fail" if sync_measured < total else "pass" if sync_ms <= 300 else "fail",
        "speed_change": "pass" if speed_violations == 0 else "fail",
        "coverage": "pass" if skipped == 0 else "fail",
        "content_fidelity": (
            "pass" if cer_measured >= dubbed and dubbed > 0 else
            "warn" if degraded and cer_measured == 0 else "fail"
        ),
        "total_length": "pass" if length_delta <= 100 and start_delta <= 20 else "fail",
        "loudness": (
            "pass" if lufs is not None and abs(float(lufs) + 16.0) <= 1.0 else "fail"
        ),
    }
    targets = {
        "segment_sync_ms": "<= 300",
        "speed_change": "0.85x - 1.20x",
        "coverage": "every segment dubbed or skipped with reason",
        "content_fidelity": "back-transcribe every dubbed segment and report per-segment CER",
        "total_length": "+/- 100 ms",
        "loudness": "-16 LUFS +/- 1",
    }
    observed = {
        "segment_sync_ms": sync_ms,
        "speed_change": payload.get("observed_max_speed", 1.0),
        "coverage": skipped,
        "content_fidelity": payload.get("mean_cer", 0),
        "total_length": round(length_delta, 1) if output_duration is not None else None,
        "loudness": lufs,
    }
    evidence = {
        "segment_sync_ms": {"measured_segments": sync_measured, "total_segments": total},
        "speed_change": {"violations": speed_violations},
        "coverage": {"dubbed": dubbed, "skipped": skipped},
        "content_fidelity": {
            "cer_measured_segments": cer_measured,
            "qa_calls": payload.get("qa_calls", 0),
            "qa_skipped": payload.get("qa_skipped", 0),
        },
        "total_length": {
            "input_duration_s": input_duration,
            "output_duration_s": output_duration,
            "stream_start_delta_ms": start_delta,
        },
        "loudness": {"measured_lufs": lufs},
    }
    return {
        name: {
            "status": status,
            "target": targets[name],
            "observed": observed[name],
            "evidence": evidence[name],
            "scope": "language",
        }
        for name, status in statuses.items()
    }


class Report:
    def __init__(
        self,
        settings: Settings,
        *,
        job_id: str | None = None,
        content_hash: str = "",
        config_hash: str = "",
        model_versions: dict[str, str] | None = None,
    ) -> None:
        self.path = settings.out / "report.json"
        self.settings = settings
        self.job_id = job_id or getattr(settings, "job_id", "")
        self.data: dict[str, Any] = {
            "schema_version": 2,
            "output_version": 2,
            "job_id": self.job_id,
            "content_hash": content_hash,
            "config_hash": config_hash,
            "model_versions": dict(model_versions or {}),
            "started_at": datetime.now(timezone.utc).isoformat(),
            "run": {
                "input": str(settings.input),
                "languages": settings.langs,
                "options": {
                    "code_mixed": settings.code_mixed,
                    "script": settings.script,
                    "style": settings.style,
                    "voice_gender": settings.voice_gender,
                    "speaker_detection": {
                        "backend": getattr(settings, "speaker_backend", "pitch"),
                        "model": "none",
                        "max_speakers": getattr(settings, "speaker_max_speakers", 2),
                        "window_s": getattr(settings, "speaker_window_s", 2.5),
                        "window_overlap_s": getattr(settings, "speaker_window_overlap_s", 0.5),
                        "min_window_s": getattr(settings, "speaker_min_window_s", 0.8),
                        "min_windows": getattr(settings, "speaker_min_windows", 4),
                        "min_windows_per_cluster": getattr(settings, "speaker_min_windows_per_cluster", 2),
                        "min_speech_s_per_cluster": getattr(settings, "speaker_min_speech_s_per_cluster", 2.0),
                        "pitch_fmin_hz": getattr(settings, "speaker_pitch_fmin_hz", 70.0),
                        "pitch_fmax_hz": getattr(settings, "speaker_pitch_fmax_hz", 400.0),
                        "min_rms": getattr(settings, "speaker_min_rms", 0.005),
                        "min_autocorrelation": getattr(settings, "speaker_min_autocorrelation", 0.35),
                        "min_voiced_fraction": getattr(settings, "speaker_min_voiced_fraction", 0.30),
                        "min_pitch_gap_semitones": getattr(settings, "speaker_min_pitch_gap_semitones", 2.5),
                        "max_pitch_spread_ratio": getattr(settings, "speaker_max_pitch_spread_ratio", 1.5),
                        "min_confidence": getattr(settings, "speaker_min_confidence", 0.60),
                    },
                    "max_workers": settings.max_workers,
                    "max_segment_workers": getattr(settings, "max_segment_workers", settings.max_workers),
                    "use_llm": settings.use_llm,
                    "qa_mode": getattr(settings, "qa_mode", "full"),
                    "qa_sample_rate": getattr(settings, "qa_sample_rate", 0.25),
                    "translation": {
                        "mode": (
                            "segment"
                            if getattr(settings, "translation_window_segments", 4) <= 1
                            else "window"
                        ),
                        "window_max_segments": getattr(settings, "translation_window_segments", 4),
                        "window_max_chars": getattr(settings, "translation_window_chars", 1000),
                    },
                    "fit": {
                        "max_speed": getattr(settings, "max_speed", 1.20),
                        "gentle_max_speed": getattr(settings, "gentle_max_speed", 1.12),
                        "words_per_second": getattr(settings, "condense_words_per_second", 2.6),
                    },
                    "qa_sampling": getattr(settings, "qa_sampling", "stratified"),
                    "resume": getattr(settings, "resume", False),
                    "retry_on_qa_failure": getattr(settings, "retry_on_qa_failure", False),
                    "max_qa_attempts": getattr(settings, "max_qa_attempts", 2),
                    "vad": {
                        "noise_percentile": getattr(settings, "vad_noise_percentile", 20.0),
                        "peak_percentile": getattr(settings, "vad_peak_percentile", 95.0),
                        "min_contrast_db": getattr(settings, "vad_min_contrast_db", 10.0),
                        "stationary_std_db": getattr(settings, "vad_stationary_std_db", 3.0),
                        "click_max_s": getattr(settings, "vad_click_max_s", 0.30),
                        "click_crest_db": getattr(settings, "vad_click_crest_db", 6.0),
                        "max_flatness": getattr(settings, "vad_max_flatness", 0.45),
                    },
                    "transcript_cleanup": getattr(settings, "use_llm", True),
                    "cleanup_max_tokens": getattr(settings, "cleanup_max_tokens", 3000),
                    "segmentation": {
                        "min_segment_s": getattr(settings, "min_segment_s", 1.0),
                        "max_segment_s": getattr(settings, "max_segment_s", 12.0),
                        "max_text_chars": getattr(settings, "max_text_chars", 180),
                        "comma_split_chars": getattr(settings, "comma_split_chars", 120),
                        "silence_threshold_s": getattr(settings, "segment_silence_threshold_s", 0.25),
                        "boundary_padding_s": getattr(settings, "boundary_padding_s", 0.08),
                    },
                },
                "status": "running",
            },
            "input_video": {},
            "speaker_detection": {},
            "transcript": {},
            "cleaned_transcript": {},
            "transcript_cleanup": {},
            "languages": {},
            "api_usage": {},
            "cost": {},
            "quality_targets": {},
            "errors": [],
        }

    def set_input(self, meta: dict[str, Any]) -> None:
        self.data["input_video"] = meta

    def set_speakers(self, detection: dict[str, Any]) -> None:
        self.data["speaker_detection"] = detection

    def set_transcript(
        self,
        transcript: dict[str, Any],
        *,
        cleaned: dict[str, Any] | None = None,
        cleanup: dict[str, Any] | None = None,
    ) -> None:
        self.data["transcript"] = {
            "path": "transcript.en.json",
            "segment_count": len(transcript.get("segments", [])),
            "chunk_count": len(transcript.get("chunks", [])),
        }
        if cleaned is not None:
            self.data["cleaned_transcript"] = {
                "path": "transcript.en.cleaned.json",
                "segment_count": len(cleaned.get("segments", [])),
                "chunk_count": len(cleaned.get("chunks", [])),
            }
        if cleanup is not None:
            self.data["transcript_cleanup"] = cleanup

    def add_language(self, lang: str, payload: dict[str, Any]) -> None:
        self.data["languages"][lang] = payload

    def fail_global(self, exc: BaseException) -> None:
        self.data["errors"].append(f"{type(exc).__name__}: {exc}")
        self.data["run"]["status"] = "failed"

    def finish(
        self,
        settings: Settings,
        clients: Any,
        elapsed_s: float,
        *,
        ledger: Any = None,
        logger: Any = None,
    ) -> dict[str, Any]:
        stats = {
            "transcribe": clients.transcribe.stats.as_dict(),
            "translate": clients.translate.stats.as_dict(),
            "speak": clients.speak.stats.as_dict(),
        }
        self.data["api_usage"] = stats
        ledger = ledger if ledger is not None else getattr(clients, "ledger", None)
        if ledger is not None:
            self.data["api_accounting"] = ledger.summary()
        else:  # compatibility with mocked clients in offline tests
            self.data["api_accounting"] = {"totals": {}, "operations": {}, "events": []}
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

        degradation: list[dict[str, str]] = []
        qa_mode = str(getattr(self.settings, "qa_mode", "full")).lower()
        if qa_mode != "full":
            degradation.append({"name": "qa_mode", "value": qa_mode})
        speaker_backend = str(getattr(self.settings, "speaker_backend", "pitch")).lower()
        if speaker_backend == "off":
            degradation.append({"name": "speaker_backend", "value": speaker_backend})
        if not bool(getattr(self.settings, "use_llm", True)):
            degradation.append({"name": "use_llm", "value": "off"})
        self.data["degradation"] = {
            "explicit": bool(degradation),
            "policy": "opt-in",
            "reasons": degradation,
        }

        durations = [p.get("output_duration_s", 0) for p in languages if p.get("output_duration_s")]
        input_duration = float(self.data["input_video"].get("duration") or 0)
        for payload in languages:
            payload["quality_gates"] = _language_quality_gates(
                payload, input_duration, degraded=bool(degradation)
            )
        lufs_values = [
            float(p["measured_lufs"]) for p in languages
            if p.get("measured_lufs") is not None
        ]
        observed_lufs = round(sum(lufs_values) / len(lufs_values), 1) if lufs_values else None
        sync_max = max((p.get("max_start_offset_ms", 0) for p in languages), default=0)
        speed_violations = sum(p.get("speed_violations", 0) for p in languages)
        cer_segments = sum(p.get("cer_measured_segments", 0) for p in languages)
        length_delta = round(max(
            [abs(d - input_duration) * 1000 for d in durations]
            + [abs(p.get("stream_alignment", {}).get("duration_delta_ms", 0)) for p in languages]
            or [0]
        ), 1)
        stream_start_delta = round(max(
            (abs(p.get("stream_alignment", {}).get("start_delta_ms", 0)) for p in languages), default=0
        ), 2)
        # Scale the documented 5-min x 3-lang / 30-min reference budget to this
        # job so a longer video or more languages is not judged against a
        # demo-length-specific constant.
        reference_duration = input_duration if input_duration > 0 else 300.0
        runtime_budget_s = max(
            300.0,
            1800.0 * reference_duration / 300.0 * max(1, len(languages)) / 3.0,
        )
        self.data["quality_targets"] = {
            "segment_sync_ms": {
                "target": "<= 300",
                "observed_max_ms": sync_max,
                "measured_segments": sum(p.get("sync_measured_segments", 0) for p in languages),
                "passed": sync_max <= 300,
                "note": "Source speech onset vs dubbed speech onset on the speech-only bus, measured with 10 ms frames after onset re-timing and final shift/trim correction.",
            },
            "speed_change": {
                "target": "0.85x - 1.20x",
                "violations": speed_violations,
                "observed_max_speed": round(max(
                    [p.get("observed_max_speed", 1.0) for p in languages] or [1.0]
                ), 4),
                "passed": speed_violations == 0,
                "note": "Enforced against the assignment range, not the configurable fit cap; overlong segments are condensed on the English side instead.",
            },
            "coverage": {
                "target": "every segment dubbed or skipped with reason",
                "dubbed": sum(p.get("dubbed_segments", 0) for p in languages),
                "skipped": sum(p.get("skipped_segments", 0) for p in languages),
            },
            "content_fidelity": {
                "target": "back-transcribe every dubbed segment and report per-segment CER",
                "mean_cer": round(
                    sum(p.get("mean_cer", 0) for p in languages) / max(1, len(languages)), 4
                ),
                "cer_measured_segments": cer_segments,
                "per_segment_cer": {
                    segment_id: value
                    for payload in languages
                    for segment_id, value in payload.get("per_segment_cer", {}).items()
                },
                "asr_qa_calls": sum(p.get("qa_calls", 0) for p in languages),
                "asr_qa_skipped": sum(p.get("qa_skipped", 0) for p in languages),
                "passed": cer_segments > 0,
                "note": "Full Indic-Transcribe back-transcription is the default; per-segment CER is stored under each language's per_segment_cer and in segments.<lang>.json.",
            },
            "total_length": {
                "target": "+/- 100 ms",
                "observed_delta_ms": length_delta,
                "stream_start_delta_ms": stream_start_delta,
                "passed": length_delta <= 100 and stream_start_delta <= 20,
            },
            "loudness": {
                "target": "-16 LUFS +/- 1",
                "observed_integrated_lufs": observed_lufs,
                "passed": observed_lufs is not None and abs(observed_lufs + 16.0) <= 1.0,
                "note": "Measured on the final MP4 with FFmpeg ebur128; the speech bus is normalized before mixing and original speech is suppressed across all VAD windows.",
            },
            "runtime": {
                "target": "scaled from 5 min video x 3 langs < 30 min",
                # The reference target must scale with the actual input length
                # and language count; a fixed 30-minute gate would be a
                # demo-length-specific claim on any other job.
                "budget_s": round(runtime_budget_s, 1),
                "elapsed_s": round(elapsed_s, 1),
                "passed": elapsed_s <= runtime_budget_s,
            },
        }
        total_segments = sum(p.get("total_segments", 0) for p in languages)
        targets = self.data["quality_targets"]
        gate_status: dict[str, str] = {}

        sync_measured = int(targets["segment_sync_ms"]["measured_segments"])
        gate_status["segment_sync_ms"] = (
            "fail" if sync_measured < total_segments else
            "pass" if targets["segment_sync_ms"]["passed"] else "fail"
        )
        gate_status["speed_change"] = (
            "pass" if targets["speed_change"]["passed"] else "fail"
        )
        skipped = int(targets["coverage"]["skipped"])
        gate_status["coverage"] = (
            "pass" if skipped == 0 else "fail"
        )
        cer_measured = int(targets["content_fidelity"]["cer_measured_segments"])
        dubbed = int(targets["coverage"]["dubbed"])
        gate_status["content_fidelity"] = (
            "pass" if cer_measured >= dubbed and dubbed > 0 else
            "warn" if degradation and cer_measured == 0 else "fail"
        )
        gate_status["total_length"] = (
            "pass" if targets["total_length"]["passed"] else "fail"
        )
        gate_status["loudness"] = (
            "pass" if targets["loudness"]["passed"] else "fail"
        )
        gate_status["runtime"] = (
            "pass" if targets["runtime"]["passed"] else "warn"
        )

        observed_keys = {
            "segment_sync_ms": "observed_max_ms",
            "speed_change": "observed_max_speed",
            "coverage": "skipped",
            "content_fidelity": "mean_cer",
            "total_length": "observed_delta_ms",
            "loudness": "observed_integrated_lufs",
            "runtime": "elapsed_s",
        }
        self.data["quality_gates"] = {
            name: {
                "status": status,
                "target": details.get("target", ""),
                "observed": details.get(observed_keys[name]),
                "evidence": {
                    key: value for key, value in details.items()
                    if key not in {"target", "note"}
                },
                "scope": "run",
            }
            for name, details in targets.items()
            for status in (gate_status[name],)
        }
        language_gate_statuses = [
            gate["status"]
            for payload in languages
            for gate in payload.get("quality_gates", {}).values()
        ]
        hard_failed = bool(failed or self.data["errors"]) or any(
            status == "fail" for status in [*gate_status.values(), *language_gate_statuses]
        )
        warned = any(
            status == "warn" for status in [*gate_status.values(), *language_gate_statuses]
        )
        self.data["run"]["status"] = "failed" if hard_failed else "warned" if warned else "ok"
        self.data["run"]["failed_languages"] = failed
        self.data["run"]["quality_gate_summary"] = {
            "pass": sum(status == "pass" for status in gate_status.values()),
            "warn": sum(status == "warn" for status in gate_status.values()),
            "fail": sum(status == "fail" for status in gate_status.values()),
        }

        totals = self.data.get("api_accounting", {}).get("totals", {})
        operations = self.data.get("api_accounting", {}).get("operations", {})
        failed_segments = sum(p.get("skipped_segments", 0) for p in languages)
        avg_segment_time = sum(p.get("avg_segment_processing_s", 0) for p in languages) / max(1, len(languages))
        qa_calls = sum(p.get("qa_calls", 0) for p in languages)
        qa_failed = sum(p.get("qa_failed", 0) for p in languages)
        input_minutes = max(0.0, float(self.data["input_video"].get("duration") or 0)) / 60.0
        total_cost = float(self.data["cost"].get("total_inr") or 0)
        self.data["job_summary"] = {
            "source_asr_calls": operations.get("source_transcribe", {}).get("provider_requests", 0),
            "qa_asr_calls": operations.get("qa_transcribe", {}).get("provider_requests", 0),
            "translation_calls": operations.get("translation", {}).get("provider_requests", 0),
            "tts_calls": operations.get("tts", {}).get("provider_requests", 0),
            "retry_attempts": totals.get("retries", 0),
            "cache_hits": totals.get("cache_hits", 0),
            "cache_misses": totals.get("cache_misses", 0),
            "cache_hit_ratio": totals.get("cache_hit_ratio", 0),
            "retry_rate": totals.get("retry_rate", 0),
            "segment_failure_rate": round(failed_segments / max(1, total_segments), 4),
            "qa_failure_rate": round(qa_failed / max(1, qa_calls), 4),
            "avg_segment_processing_s": round(avg_segment_time, 3),
            "total_api_cost_inr": total_cost,
            "processing_duration_s": round(elapsed_s, 3),
            "cost_per_video_minute_inr": round(total_cost / max(input_minutes, 1e-6), 4),
            "cost_per_target_language_inr": round(total_cost / max(1, len(languages)), 4),
        }
        self.path.write_text(json.dumps(self.data, ensure_ascii=False, indent=2), encoding="utf-8")
        if logger:
            logger.info("run report written", extra={"stage": "report", "path": str(self.path), "status": self.data["run"]["status"]})
        return self.data
