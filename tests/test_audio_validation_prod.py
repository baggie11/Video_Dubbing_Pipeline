import numpy as np
import soundfile as sf

from bodhan_dub.audio_validation import validate_audio_file
from bodhan_dub.qa import qa_plan


def _write(path, audio, sr=24000):
    sf.write(str(path), np.asarray(audio, dtype=np.float32), sr, subtype="PCM_16")
    return path


def test_audio_validation_detects_silence_and_clipping(tmp_path):
    silent = _write(tmp_path / "silent.wav", np.zeros(24000))
    result = validate_audio_file(silent)
    assert not result.passed
    assert result.silent

    clipped = _write(tmp_path / "clipped.wav", np.ones(24000, dtype=np.float32))
    result = validate_audio_file(clipped)
    assert not result.passed
    assert result.clipped


def test_audio_validation_accepts_normal_speech_like_audio(tmp_path):
    t = np.linspace(0, 2 * np.pi * 220, 24000, endpoint=False)
    audio = (0.2 * np.sin(t)).astype(np.float32)
    result = validate_audio_file(_write(tmp_path / "ok.wav", audio), expected_duration_s=1.0)
    assert result.passed, result.reason
    assert result.duration_s > 0.9
    assert result.sample_rate == 24000


def test_selective_qa_samples_and_flags_failures():
    ids = ["s1", "s2", "s3", "s4"]
    plan = qa_plan(
        ids, mode="selective", sample_rate=0.25, sampling="stratified", seed=0,
        validation_results={"s2": {"passed": False}},
        synthesis_flags={"s3": "low_confidence"},
    )
    assert plan["s2"] == "audio_validation_failed"
    assert plan["s3"].startswith("synthesis_metadata")
    assert "s1" in plan
    assert qa_plan(ids, mode="off") == {}
    assert len(qa_plan(ids, mode="full")) == 4
