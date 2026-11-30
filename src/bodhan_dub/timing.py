"""Duration fitting with bounded time-stretch and silence padding.

The pipeline keeps every dubbed clip inside its source timing window. Short
clips are padded; long clips are sped up up to the assignment's 1.20x limit.
Anything that would need more than the cap is returned with
``needs_condense=True`` so the caller can shorten the English source and try
again instead of emitting an over-speed segment.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from .media import time_stretch, trim_silence


@dataclass(frozen=True)
class FitResult:
    audio: np.ndarray
    speed: float
    action: str
    trimmed_s: float
    target_s: float
    needs_condense: bool = False

    @property
    def hollow_risk(self) -> bool:
        return self.speed > 1.0 and self.action == "bounded_speed_up"

    def to_dict(self) -> dict:
        return {
            "action": self.action,
            "speed": round(self.speed, 4),
            "trimmed_s": round(self.trimmed_s, 3),
            "target_s": round(self.target_s, 3),
            "needs_condense": self.needs_condense,
        }


def fit_clip(
    audio: np.ndarray,
    sr: int,
    target_s: float,
    *,
    max_speed: float = 1.20,
    gentle_max_speed: float = 1.12,
    speed_override: float | None = None,
    action_override: str | None = None,
) -> FitResult:
    """Trim, optionally time-stretch and pad/truncate one clip to *target_s*."""
    target_s = max(0.2, float(target_s))
    target_samples = int(round(target_s * max(1, int(sr))))
    if len(audio) == 0:
        return FitResult(
            np.zeros(target_samples, dtype=np.float32), 0.0, "empty", 0.0, target_s,
        )

    trimmed, _ = trim_silence(np.asarray(audio, dtype=np.float32))
    trimmed_s = len(trimmed) / max(1, int(sr))
    if trimmed_s <= 0:
        return FitResult(
            np.zeros(target_samples, dtype=np.float32), 0.0, "empty", 0.0, target_s,
        )

    ratio = trimmed_s / target_s
    if speed_override is not None and float(speed_override) > 0:
        speed = max(1.0, float(speed_override))
        needs_condense = False
    else:
        needs_condense = ratio > float(max_speed) + 1e-6
        speed = max(1.0, ratio)
        if needs_condense:
            return FitResult(
                trimmed, speed, action_override or "needs_condense",
                trimmed_s, target_s, needs_condense=True,
            )

    if speed > 1.0:
        stretched = time_stretch(trimmed, int(sr), speed, backend="ffmpeg")
        default_action = (
            "speed_up" if speed <= float(gentle_max_speed) + 1e-6
            else "bounded_speed_up"
        )
    else:
        stretched = trimmed
        default_action = "pad"

    if len(stretched) < target_samples:
        stretched = np.pad(stretched, (0, target_samples - len(stretched)))
    else:
        stretched = stretched[:target_samples]
    return FitResult(
        np.asarray(stretched, dtype=np.float32),
        float(speed),
        action_override or default_action,
        trimmed_s,
        target_s,
        needs_condense=False,
    )
