import logging
from pathlib import Path

import numpy as np
from bodhan_dub.config import Settings
from bodhan_dub.speaker import SpeakerDetection, identify_speakers
from bodhan_dub.vad import SpeechInterval, cluster_speakers


A = np.array([1.0, 0.0], dtype=np.float32)
B = np.array([-1.0, 0.0], dtype=np.float32)
C = np.array([0.0, 1.0], dtype=np.float32)


class FakeEmbedder:
    def __init__(self, vectors: list[np.ndarray], *, fail: bool = False) -> None:
        self.vectors = vectors
        self.fail = fail
        self.calls = 0

    def encode(self, waveforms: list[np.ndarray], sample_rate: int) -> list[np.ndarray | None]:
        self.calls += 1
        if self.fail:
            raise RuntimeError("simulated model failure")
        return [np.asarray(vector, dtype=np.float32) for vector in self.vectors]


def _settings(tmp_path: Path, **kwargs) -> Settings:
    defaults = dict(
        input=tmp_path / "input.mp4", langs=["hi"], out=tmp_path / "out",
        speaker_backend="ecapa", speaker_window_s=1.0,
        speaker_window_overlap_s=0.0, speaker_min_window_s=0.5,
        speaker_min_windows=4, speaker_min_windows_per_cluster=2,
        speaker_min_speech_s_per_cluster=0.5, speaker_split_margin=0.10,
        speaker_split_threshold=0.95, speaker_min_confidence=0.50,
        use_llm=False,
    )
    defaults.update(kwargs)
    return Settings(**defaults)


def _intervals(count: int, duration: float = 1.0) -> list[SpeechInterval]:
    return [
        SpeechInterval(index * 1.5, index * 1.5 + duration)
        for index in range(count)
    ]


def _detect(tmp_path, vectors, intervals=None, **kwargs):
    fail_model = kwargs.pop("fail_model", False)
    settings = _settings(tmp_path, **kwargs)
    audio = np.zeros(int(settings.speaker_sample_rate * 30), dtype=np.float32)
    intervals = intervals if intervals is not None else _intervals(len(vectors))
    embedder = FakeEmbedder(vectors, fail=fail_model)
    return identify_speakers(
        audio, settings.speaker_sample_rate, intervals, settings,
        embedder=embedder, logger=logging.getLogger("test"),
    ), embedder


def test_single_speaker_across_many_chunks(tmp_path) -> None:
    detection, embedder = _detect(tmp_path, [A, A, A, A, A, A])
    assert detection.speaker_count == 1
    assert all(label == 0 for _, _, label in detection.assignments)
    assert embedder.calls == 1
    assert detection.diagnostics["fallback"] == ""


def test_two_alternating_speakers_get_stable_ids(tmp_path) -> None:
    vectors = [A, B, A, B, A, B]
    detection, _ = _detect(tmp_path, vectors)
    assert detection.speaker_count == 2
    labels = [detection.assign(interval.start + 0.2, interval.end - 0.2) for interval in _intervals(6)]
    expected_first = labels[0]
    assert labels[0] != labels[1]
    assert labels[::2] == [expected_first] * 3
    assert labels[1::2] == [1 - expected_first] * 3


def test_same_speaker_in_separated_chunks_is_not_split(tmp_path) -> None:
    vectors = [A, A, A, A]
    # Short, unreliable windows sit between the reliable ones.
    intervals = [
        SpeechInterval(0.0, 1.0), SpeechInterval(1.1, 1.3),
        SpeechInterval(1.5, 2.5), SpeechInterval(2.6, 2.8),
        SpeechInterval(3.0, 4.0), SpeechInterval(4.1, 4.3),
        SpeechInterval(4.5, 5.5),
    ]
    detection, embedder = _detect(tmp_path, vectors, intervals=intervals)
    assert detection.speaker_count == 1
    assert len(embedder.vectors) == 4
    assert all(label == 0 for _, _, label in detection.assignments)


def test_similar_voices_split_only_with_enough_separation(tmp_path) -> None:
    nearby = np.array([np.cos(0.5), np.sin(0.5)], dtype=np.float32)
    detection, _ = _detect(tmp_path, [A, A, A, nearby, nearby, nearby])
    assert detection.speaker_count == 2
    assert detection.diagnostics["between_similarity"]

    too_close = np.array([np.cos(0.1), np.sin(0.1)], dtype=np.float32)
    weak, _ = _detect(tmp_path, [A, A, A, too_close, too_close, too_close])
    assert weak.speaker_count == 1
    assert weak.fallback == "low_confidence" or weak.fallback == ""


def test_single_odd_utterance_does_not_create_a_second_speaker(tmp_path) -> None:
    detection, _ = _detect(tmp_path, [A, A, A, A, A, B])
    assert detection.speaker_count == 1


def test_background_noise_and_one_outlier_do_not_create_a_second_speaker(tmp_path) -> None:
    settings = _settings(tmp_path)
    sr = settings.speaker_sample_rate
    timeline = np.arange(sr * 30, dtype=np.float32) / sr
    rng = np.random.default_rng(7)
    audio = 0.01 * np.sin(2 * np.pi * 100 * timeline) + 0.001 * rng.standard_normal(sr * 30)
    detection = identify_speakers(
        audio.astype(np.float32), sr, _intervals(6), settings,
        embedder=FakeEmbedder([A, A, A, A, A, B]),
        logger=logging.getLogger("test"),
    )
    assert detection.speaker_count == 1


def test_very_short_segments_fall_back_to_one_speaker(tmp_path) -> None:
    intervals = [SpeechInterval(i * 0.3, i * 0.3 + 0.2) for i in range(8)]
    detection, embedder = _detect(tmp_path, [A] * 8, intervals=intervals)
    assert detection.speaker_count == 1
    assert detection.fallback == "insufficient_embeddings"
    assert embedder.calls == 0


def test_empty_audio_and_invalid_intervals_fall_back(tmp_path) -> None:
    settings = _settings(tmp_path)
    detection = identify_speakers(
        np.zeros(0, dtype=np.float32), settings.speaker_sample_rate, [], settings,
        embedder=FakeEmbedder([]),
    )
    assert detection.speaker_count == 1
    assert detection.fallback == "insufficient_audio"


def test_more_than_two_speakers_respects_configured_maximum(tmp_path) -> None:
    vectors = [A, A, A, B, B, B, C, C, C]
    default, _ = _detect(tmp_path, vectors)
    assert default.speaker_count == 2

    three, _ = _detect(tmp_path, vectors, speaker_max_speakers=3)
    assert three.speaker_count == 3
    assert len(three.speakers) == 3


def test_model_failure_never_stops_speaker_detection(tmp_path) -> None:
    detection, _ = _detect(tmp_path, [A, A, A, A], fail_model=True)
    assert detection.speaker_count == 1
    assert detection.fallback.startswith("model_error")


def test_detection_is_deterministic_across_runs(tmp_path) -> None:
    vectors = [A, B, A, B, C, C]
    first, _ = _detect(tmp_path, vectors, speaker_max_speakers=3)
    second, _ = _detect(tmp_path, vectors, speaker_max_speakers=3)
    assert first.to_dict() == second.to_dict()


def test_backend_off_forces_one_speaker_without_embedding(tmp_path) -> None:
    detection, embedder = _detect(tmp_path, [A, B, C, A], speaker_backend="off")
    assert detection.speaker_count == 1
    assert embedder.calls == 0


def test_synthetic_comparison_with_legacy_heuristic(tmp_path) -> None:
    """Offline synthetic comparison; these are not real-video accuracy claims."""
    # Case 1: pitch spread looks bimodal, embeddings say one speaker.
    pitch_split = cluster_speakers([8.0, 8.1, 7.9, 10.5, 10.6, 10.4])
    embedding_single, _ = _detect(tmp_path, [A, A, A, A, A, A])
    assert pitch_split == [0, 0, 0, 1, 1, 1]
    assert embedding_single.speaker_count == 1

    # Case 2: flat pitch scores, embeddings clearly show two speakers.
    pitch_single = cluster_speakers([8.0, 8.1, 8.0, 8.1, 8.0, 8.1])
    embedding_two, _ = _detect(tmp_path, [A, B, A, B, A, B])
    assert pitch_single == [0] * 6
    assert embedding_two.speaker_count == 2
