import numpy as np

from bodhan_dub.timing import fit_clip


def _tone(seconds: float = 1.0, sr: int = 24000) -> np.ndarray:
    t = np.arange(int(seconds * sr)) / sr
    return (0.2 * np.sin(2 * np.pi * 220 * t)).astype(np.float32)


def test_fit_clip_pads_short_audio_to_target_length():
    result = fit_clip(_tone(), 24000, 10.0)
    assert result.action == "pad"
    assert result.speed == 1.0
    assert len(result.audio) == 10 * 24000


def test_fit_clip_speeds_up_within_budget():
    result = fit_clip(_tone(), 24000, 0.9)
    assert result.action == "speed_up"
    assert 1.0 < result.speed <= 1.12
    assert len(result.audio) == int(round(0.9 * 24000))
    assert result.needs_condense is False


def test_fit_clip_marks_overflow_for_condensation():
    result = fit_clip(_tone(), 24000, 0.7, max_speed=1.2)
    assert result.needs_condense is True
    assert result.speed > 1.2


def test_fit_clip_can_reconstruct_a_recorded_fit():
    result = fit_clip(
        _tone(), 24000, 0.9,
        speed_override=1.1, action_override="speed_up",
    )
    assert result.speed == 1.1
    assert result.action == "speed_up"
    assert len(result.audio) == int(round(0.9 * 24000))
