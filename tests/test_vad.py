import numpy as np

from bodhan_dub.vad import cluster_speakers, detect_speech


def _times(seconds: float, sr: int = 16_000) -> np.ndarray:
    return np.arange(int(seconds * sr)) / sr


def test_two_clear_speakers_are_split():
    scores = [8.0, 8.1, 7.9, 8.05, 10.5, 10.6, 10.4, 10.55]
    assert cluster_speakers(scores) == [0, 0, 0, 0, 1, 1, 1, 1]


def test_single_speaker_continuum_is_not_split():
    # Matches the real sample: continuous variation, small between-cluster gap.
    scores = [8.286, 8.413, 7.685, 8.08, 8.214, 8.086, 7.766, 8.196, 8.046, 7.933, 7.986, 7.727, 7.994]
    assert cluster_speakers(scores) == [0] * len(scores)


def test_tiny_score_range_is_not_split():
    assert cluster_speakers([8.01, 8.02, 8.00, 8.03]) == [0, 0, 0, 0]


def test_steady_background_bed_is_not_promoted_to_speech():
    sr = 16_000
    audio = (0.02 * np.sin(2 * np.pi * 220 * _times(3.0, sr))).astype(np.float32)
    assert detect_speech(audio, sr) == []


def test_broadband_noise_bursts_are_not_promoted_to_speech():
    sr = 16_000
    rng = np.random.default_rng(7)
    audio = np.zeros(int(3.0 * sr), dtype=np.float32)
    for start in (0.2, 1.2, 2.2):
        first = int(start * sr)
        length = int(0.2 * sr)
        audio[first:first + length] = rng.normal(0.0, 0.3, length)
    assert detect_speech(audio, sr) == []


def test_speech_bursts_above_music_are_kept_without_whole_clip():
    sr = 16_000
    times = _times(3.0, sr)
    bed = 0.02 * np.sin(2 * np.pi * 220 * times)
    speech = np.zeros_like(times)
    for start in (0.25, 1.15, 2.05):
        first = int(start * sr)
        length = int(0.5 * sr)
        envelope = np.hanning(length)
        speech[first:first + length] = envelope * (
            0.30 * np.sin(2 * np.pi * 180 * times[first:first + length])
            + 0.12 * np.sin(2 * np.pi * 360 * times[first:first + length])
            + 0.05 * np.sin(2 * np.pi * 720 * times[first:first + length])
        )
    intervals = detect_speech((bed + speech).astype(np.float32), sr)

    assert intervals
    assert sum(interval.duration for interval in intervals) < 2.6
    assert any(interval.start < 0.5 for interval in intervals)
    assert all(interval.duration >= 0.12 for interval in intervals)


def test_leading_click_is_rejected_but_following_speech_is_kept():
    sr = 16_000
    times = _times(3.0, sr)
    audio = np.zeros_like(times)
    click_end = int(0.15 * sr)
    audio[:click_end] = 0.8 * np.sin(2 * np.pi * 900 * times[:click_end])
    speech_start, speech_end = int(1.0 * sr), int(1.6 * sr)
    length = speech_end - speech_start
    audio[speech_start:speech_end] = np.hanning(length) * 0.35 * np.sin(
        2 * np.pi * 200 * times[speech_start:speech_end]
    )

    intervals = detect_speech(audio.astype(np.float32), sr)

    assert intervals
    assert all(interval.end > 0.8 for interval in intervals)
    assert any(interval.start < 1.2 for interval in intervals)
