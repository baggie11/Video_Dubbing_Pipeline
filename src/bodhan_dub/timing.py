"""Duration fitting with bounded time-stretch and silence padding."""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from .config import STRETCH_MAX, STRETCH_MIN
from .media import time_stretch


@dataclass(frozen=True)
class FitPlan:
    action: str  # "stretch", "pad", "condense" or "empty"
    speed: float | None
    reason: str

    def to_dict(self) -> dict:
        return {"action": self.action, "speed": self.speed, "reason": self.reason}


def plan_fit(actual_s: float, target_s: float) -> FitPlan:
    if actual_s <= 0 or target_s <= 0:
        return FitPlan("empty", None, "no audio or no target duration")
    ratio = actual_s / target_s
    if ratio > 1.0:
        if ratio <= STRETCH_MAX:
            return FitPlan("stretch", ratio, f"speech {ratio:.2f}x too long; speed within budget")
        return FitPlan("condense", None, f"speech {ratio:.2f}x too long; needs English condensation")
    if ratio >= STRETCH_MIN and (target_s - actual_s) <= 0.4 * target_s:
        return FitPlan("stretch", ratio, f"speech {ratio:.2f}x target; slowdown within budget")
    return FitPlan("pad", None, f"speech {ratio:.2f}x target; pad with silence")


def apply_fit(
    audio: np.ndarray,
    sr: int,
    target_s: float,
    plan: FitPlan,
    *,
    backend: str = "librosa",
) -> tuple[np.ndarray, float]:
    target_samples = int(round(target_s * sr))
    if plan.action == "empty" or len(audio) == 0:
        return np.zeros(target_samples, dtype=np.float32), 0.0
    speed = plan.speed if plan.action == "stretch" else 1.0
    result = time_stretch(audio, sr, speed, backend=backend) if speed else audio
    if len(result) < target_samples:
        result = np.pad(result, (0, target_samples - len(result)))
    else:
        result = result[:target_samples]
    return np.asarray(result, dtype=np.float32), float(speed or 1.0)
