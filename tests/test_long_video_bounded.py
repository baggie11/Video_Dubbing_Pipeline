"""Long-input paths stay bounded and quality-equivalent to short inputs."""

from __future__ import annotations

import numpy as np
import soundfile as sf

from bodhan_dub import pipeline, source as source_module
from bodhan_dub.config import Settings
from bodhan_dub.media import write_wav
from bodhan_dub.vad import detect_speech, detect_speech_file
from conftest import RecordingClients, make_test_video


def _gated_speech_wav(tmp_path):
    sr = 16000
    audio = np.zeros(int(6 * sr), dtype=np.float32)
    for start, end in ((1.0, 2.0), (3.5, 4.5)):
        first, last = int(start * sr), int(end * sr)
        ramp = np.linspace(0.0, 1.0, min(400, last - first))
        tone = 0.35 * np.sin(2 * np.pi * 180 * np.arange(last - first) / sr)
        tone[:len(ramp)] *= ramp
        tone[-len(ramp):] *= ramp[::-1]
        audio[first:last] = tone
    return write_wav(tmp_path / "speech.wav", audio, sr)


def test_detect_speech_file_matches_in_memory_detector(tmp_path):
    path = _gated_speech_wav(tmp_path)
    audio, sr = sf.read(str(path), dtype="float32")
    expected = detect_speech(audio, sr)
    actual = detect_speech_file(path, sr, window_s=2.0, overlap_s=0.5)
    assert len(expected) == len(actual) == 2
    for left, right in zip(expected, actual):
        assert abs(left.start - right.start) < 0.15
        assert abs(left.end - right.end) < 0.15


def test_pipeline_never_reads_whole_source_wav(tmp_path, monkeypatch):
    monkeypatch.setenv("BODHAN_TRANSCRIBE_KEY", "test-key")
    monkeypatch.setenv("BODHAN_TRANSLATE_KEY", "test-key")
    monkeypatch.setenv("BODHAN_SPEAK_KEY", "test-key")
    monkeypatch.setattr(pipeline, "Clients", RecordingClients)

    def forbidden(*args, **kwargs):
        raise AssertionError("full source WAV read is forbidden on the streaming path")

    monkeypatch.setattr(source_module, "read_wav", forbidden)
    settings = Settings(
        input=make_test_video(tmp_path / "input.mp4"),
        langs=["hi"],
        out=tmp_path / "out",
        work_dir=tmp_path / "work",
        cache_dir=tmp_path / "cache",
        use_llm=False,
        max_workers=2,
    )
    result = pipeline.run_pipeline(settings)
    assert result["run"]["status"] in {"ok", "warned"}, result["run"]
    assert (settings.out / "hi" / "video.hi.mp4").exists()
