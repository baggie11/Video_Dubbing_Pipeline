"""Level-1 audio integrity validation for synthesized segments.

These checks are cheap and run for every segment. They detect bad files,
silence, clipping and truncation but intentionally do *not* claim semantic
verification; that remains the job of optional ASR-based QA.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
import soundfile as sf

from .media import read_wav


@dataclass
class AudioValidationResult:
    passed: bool
    reasons: list[str] = field(default_factory=list)
    duration_s: float = 0.0
    sample_rate: int = 0
    channels: int = 0
    peak: float = 0.0
    rms: float = 0.0
    clipped: bool = False
    silent: bool = False
    truncated: bool = False

    @property
    def reason(self) -> str:
        return "; ".join(self.reasons) if self.reasons else "ok"

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "reasons": list(self.reasons),
            "reason": self.reason,
            "duration_s": round(self.duration_s, 4),
            "sample_rate": self.sample_rate,
            "channels": self.channels,
            "peak": round(self.peak, 4),
            "rms": round(self.rms, 5),
            "clipped": self.clipped,
            "silent": self.silent,
            "truncated": self.truncated,
        }


def validate_audio_file(
    path: Path | str,
    *,
    expected_sr: int | None = 24000,
    expected_duration_s: float | None = None,
    duration_tolerance_s: float = 0.35,
    min_duration_s: float = 0.08,
    max_duration_s: float = 90.0,
    silence_rms: float = 0.001,
    peak_floor: float = 0.01,
    clip_ceiling: float = 0.999,
) -> AudioValidationResult:
    path = Path(path)
    reasons: list[str] = []
    result = AudioValidationResult(passed=False)

    if not path.exists():
        return AudioValidationResult(False, ["file missing"])
    if path.stat().st_size < 44:
        return AudioValidationResult(False, ["empty or invalid WAV header"])

    try:
        info = sf.info(str(path))
    except Exception as exc:
        return AudioValidationResult(False, [f"unreadable audio: {type(exc).__name__}"])

    result.sample_rate = int(getattr(info, "samplerate", 0))
    result.channels = int(getattr(info, "channels", 0))
    result.duration_s = float(getattr(info, "duration", 0.0))
    if result.duration_s < min_duration_s:
        reasons.append("empty or too short")
    if result.duration_s > max_duration_s:
        reasons.append("unexpectedly long")
    if expected_sr and result.sample_rate != expected_sr:
        reasons.append(f"sample rate {result.sample_rate} != {expected_sr}")
    if result.channels < 1:
        reasons.append("no audio channels")

    if expected_duration_s and result.duration_s:
        delta = abs(result.duration_s - expected_duration_s)
        if delta > duration_tolerance_s:
            result.truncated = True
            reasons.append(f"duration {result.duration_s:.2f}s differs by {delta:.2f}s")

    try:
        audio, _ = read_wav(path)
    except Exception as exc:
        reasons.append(f"decode failed: {type(exc).__name__}")
        audio = np.zeros(1, dtype=np.float32)

    if audio.size:
        peak = float(np.max(np.abs(audio)))
        rms = float(np.sqrt(np.mean(np.square(audio, dtype=np.float64))))
        result.peak, result.rms = peak, rms
        if peak < peak_floor or rms < silence_rms:
            result.silent = True
            reasons.append("silent or near-silent audio")
        if peak >= clip_ceiling:
            result.clipped = True
            reasons.append("possible clipping")
    else:
        result.silent = True
        reasons.append("no samples decoded")

    result.reasons = reasons
    result.passed = not reasons
    return result
