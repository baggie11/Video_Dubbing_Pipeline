import logging
from pathlib import Path

import numpy as np
from bodhan_dub.config import Settings
from bodhan_dub.speaker import identify_speakers
from bodhan_dub.vad import SpeechInterval


def _settings(tmp_path: Path, **kwargs) -> Settings:
    defaults = dict(
        input=tmp_path / "input.mp4", langs=["hi"], out=tmp_path / "out",
        speaker_backend="pitch", speaker_window_s=1.0,
        speaker_window_overlap_s=0.0, speaker_min_window_s=0.5,
        speaker_min_windows=4, speaker_min_windows_per_cluster=2,
        speaker_min_speech_s_per_cluster=0.5,
        speaker_min_pitch_gap_semitones=2.5,
        speaker_max_pitch_spread_ratio=1.5,
        speaker_min_confidence=0.50,
        use_llm=False,
    )
    defaults.update(kwargs)
    return Settings(**defaults)


def _intervals(frequencies: list[float], duration: float = 1.0) -> list[SpeechInterval]:
    step = duration + 0.5
    return [
        SpeechInterval(index * step, index * step + duration)
        for index in range(len(frequencies))
    ]


def _tone_audio(frequencies: list[float], sr: int, duration: float = 1.0) -> np.ndarray:
    intervals = _intervals(frequencies, duration)
    total = int((intervals[-1].end + 0.5) * sr) if intervals else sr
    timeline = np.arange(total, dtype=np.float32) / sr
    audio = np.zeros(total, dtype=np.float32)
    for frequency, interval in zip(frequencies, intervals):
        start, end = int(interval.start * sr), int(interval.end * sr)
        audio[start:end] = (
            0.2 * np.sin(2.0 * np.pi * frequency * timeline[start:end])
        ).astype(np.float32)
    return audio


def _detect(tmp_path, frequencies, **kwargs):
    settings = _settings(tmp_path, **kwargs)
    sr = settings.speaker_sample_rate
    return identify_speakers(
        _tone_audio(frequencies, sr), sr, _intervals(frequencies), settings,
        logger=logging.getLogger("test"),
    )


def test_single_pitch_across_many_intervals(tmp_path) -> None:
    detection = _detect(tmp_path, [120.0] * 6)
    assert detection.speaker_count == 1
    assert detection.fallback == ""
    assert detection.diagnostics["backend"] == "pitch"
    assert detection.diagnostics["pitch_windows"] == 6
    assert all(label == 0 for _, _, label in detection.assignments)


def test_two_alternating_pitches_get_stable_ids(tmp_path) -> None:
    detection = _detect(tmp_path, [120.0, 220.0] * 3)
    assert detection.speaker_count == 2
    labels = [detection.assign(iv.start + 0.2, iv.end - 0.2) for iv in _intervals([120.0] * 6)]
    assert labels[0] != labels[1]
    assert labels[::2] == [labels[0]] * 3
    assert labels[1::2] == [labels[1]] * 3


def test_close_pitches_do_not_create_a_second_speaker(tmp_path) -> None:
    detection = _detect(tmp_path, [120.0, 124.0] * 3)
    assert detection.speaker_count == 1
    assert detection.diagnostics["pitch_gap_semitones"] == []


def test_single_odd_utterance_does_not_create_a_second_speaker(tmp_path) -> None:
    detection = _detect(tmp_path, [120.0] * 5 + [220.0])
    assert detection.speaker_count == 1


def test_short_intervals_fall_back_to_one_speaker(tmp_path) -> None:
    settings = _settings(tmp_path, speaker_min_window_s=0.8)
    sr = settings.speaker_sample_rate
    intervals = [SpeechInterval(i * 0.3, i * 0.3 + 0.2) for i in range(8)]
    audio = _tone_audio([120.0] * 8, sr, duration=0.2)
    detection = identify_speakers(audio, sr, intervals, settings)
    assert detection.speaker_count == 1
    assert detection.fallback == "insufficient_pitch"
    assert detection.diagnostics["pitch_windows"] == 0


def test_background_noise_does_not_create_a_second_speaker(tmp_path) -> None:
    settings = _settings(tmp_path)
    sr = settings.speaker_sample_rate
    timeline = np.arange(sr * 10, dtype=np.float32) / sr
    rng = np.random.default_rng(7)
    audio = (
        0.002 * np.sin(2 * np.pi * 100 * timeline)
        + 0.0005 * rng.standard_normal(sr * 10)
    ).astype(np.float32)
    detection = identify_speakers(audio, sr, _intervals([120.0] * 6), settings)
    assert detection.speaker_count == 1
    assert detection.diagnostics["pitch_windows"] < settings.speaker_min_windows


def test_empty_audio_falls_back(tmp_path) -> None:
    settings = _settings(tmp_path)
    detection = identify_speakers(
        np.zeros(0, dtype=np.float32), settings.speaker_sample_rate, [], settings,
    )
    assert detection.speaker_count == 1
    assert detection.fallback == "insufficient_audio"


def test_three_pitches_respect_configured_maximum(tmp_path) -> None:
    frequencies = [120.0, 220.0, 330.0] * 3
    default = _detect(tmp_path, frequencies)
    assert default.speaker_count == 2

    three = _detect(tmp_path, frequencies, speaker_max_speakers=3)
    assert three.speaker_count == 3
    assert len(three.speakers) == 3


def test_low_confidence_split_falls_back_to_one_speaker(tmp_path) -> None:
    detection = _detect(
        tmp_path,
        [120.0, 200.0] * 3,
        speaker_min_pitch_gap_semitones=5.0,
        speaker_min_confidence=0.95,
    )
    assert detection.speaker_count == 1
    assert detection.fallback == "low_confidence"


def test_detection_is_deterministic_across_runs(tmp_path) -> None:
    first = _detect(tmp_path, [120.0, 220.0, 330.0] * 2, speaker_max_speakers=3)
    second = _detect(tmp_path, [120.0, 220.0, 330.0] * 2, speaker_max_speakers=3)
    assert first.to_dict() == second.to_dict()


def test_backend_off_forces_one_speaker_without_pitch_analysis(tmp_path) -> None:
    detection = _detect(tmp_path, [120.0, 220.0] * 3, speaker_backend="off")
    assert detection.speaker_count == 1
    assert detection.fallback == "disabled"
    assert detection.diagnostics["pitch_windows"] == 0
