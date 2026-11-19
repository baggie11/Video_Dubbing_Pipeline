from bodhan_dub.vad import cluster_speakers


def test_two_clear_speakers_are_split():
    scores = [8.0, 8.1, 7.9, 8.05, 10.5, 10.6, 10.4, 10.55]
    assert cluster_speakers(scores) == [0, 0, 0, 0, 1, 1, 1, 1]


def test_single_speaker_continuum_is_not_split():
    # Matches the real sample: continuous variation, small between-cluster gap.
    scores = [8.286, 8.413, 7.685, 8.08, 8.214, 8.086, 7.766, 8.196, 8.046, 7.933, 7.986, 7.727, 7.994]
    assert cluster_speakers(scores) == [0] * len(scores)


def test_tiny_score_range_is_not_split():
    assert cluster_speakers([8.01, 8.02, 8.00, 8.03]) == [0, 0, 0, 0]
