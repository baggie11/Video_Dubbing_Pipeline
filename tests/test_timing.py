import numpy as np

from bodhan_dub.timing import apply_fit, plan_fit


def test_plan_fit_overflow_uses_stretch_within_budget():
    plan = plan_fit(10.0, 9.0)
    assert plan.action == "stretch"
    assert abs(plan.speed - 10 / 9) < 1e-6


def test_plan_fit_large_overflow_condenses():
    plan = plan_fit(10.0, 7.0)
    assert plan.action == "condense"
    assert plan.speed is None


def test_plan_fit_short_audio_pads():
    assert plan_fit(4.0, 10.0).action == "pad"
    assert plan_fit(9.2, 10.0).action == "stretch"


def test_apply_fit_produces_exact_target_length():
    audio = np.ones(24000, dtype=np.float32)
    plan = plan_fit(1.0, 0.8)
    fitted, speed = apply_fit(audio, 24000, 0.8, plan)
    assert len(fitted) == int(0.8 * 24000)
    assert 0.85 <= speed <= 1.2


def test_apply_fit_pad_keeps_speed_at_one():
    audio = np.ones(24000, dtype=np.float32)
    fitted, speed = apply_fit(audio, 24000, 10.0, plan_fit(1.0, 10.0))
    assert len(fitted) == 240000
    assert speed == 1.0
