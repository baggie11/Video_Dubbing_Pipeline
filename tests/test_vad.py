import numpy as np

from bodhan_dub.vad import detect_speech


def test_vad_ignores_silence():
    audio = np.zeros(16000, dtype=np.float32)
    assert detect_speech(audio, 16000) == []


def test_vad_finds_a_clear_speech_like_burst():
    sr = 16000
    audio = np.zeros(sr * 2, dtype=np.float32)
    t = np.arange(int(0.6 * sr)) / sr
    burst = (0.3 * np.sin(2 * np.pi * 220 * t)).astype(np.float32)
    audio[sr // 2: sr // 2 + len(burst)] = burst
    intervals = detect_speech(audio, sr)
    assert intervals
    assert intervals[0].start < 0.6
    assert intervals[0].end > 0.8
