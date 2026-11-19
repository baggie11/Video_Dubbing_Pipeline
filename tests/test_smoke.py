"""Offline end-to-end smoke test on a synthetic 3-second clip.

Uses fake Bodhan clients so it runs without keys. Set RUN_LIVE_SMOKE=1 and
provide keys/LLM env vars plus a 30 s clip to exercise the hosted APIs.
"""

from __future__ import annotations

import io
import os
import subprocess
from pathlib import Path

import numpy as np
import pytest
import soundfile as sf

from bodhan_dub import pipeline
from bodhan_dub.config import Settings

HINDI = "नमस्ते शिक्षक"


class FakeStats:
    def __init__(self):
        self.audio_seconds = 0.0
        self.translated_tokens = 0
        self.tts_chars = 0

    def as_dict(self):
        return {"calls": 1, "retries": 0, "cache_hits": 0, "latency_s": 0.1,
                "translated_tokens": self.translated_tokens, "tts_chars": self.tts_chars,
                "audio_seconds": self.audio_seconds}


class FakeTranscribe:
    def __init__(self):
        self.stats = FakeStats()

    def transcribe(self, wav_path, language, *, segment_id=""):
        return "four plus five equals nine" if language == "en" else HINDI


class FakeTranslate:
    def __init__(self):
        self.stats = FakeStats()

    def translate(self, text, target_language, *, script, segment_id="", max_output_tokens=None):
        self.stats.translated_tokens += 10
        return {"translation": HINDI, "truncated": False, "usage": {"completion_tokens": 10}}


class FakeSpeak:
    def __init__(self):
        self.stats = FakeStats()

    def speak(self, text, voice, language, style, *, segment_id=""):
        self.stats.tts_chars += len(text)
        audio = (0.2 * np.sin(np.linspace(0, 2 * np.pi * 220, 12000))).astype(np.float32)
        buffer = io.BytesIO()
        sf.write(buffer, audio, 24000, subtype="PCM_16", format="WAV")
        return buffer.getvalue()


class FakeLLM:
    enabled = False

    def ask_json(self, *args, **kwargs):
        return kwargs.get("fallback")


class FakeClients:
    def __init__(self, settings, logger):
        self.settings = settings
        self.transcribe = FakeTranscribe()
        self.translate = FakeTranslate()
        self.speak = FakeSpeak()
        self.llm = FakeLLM()


def make_video(path: Path, seconds: float = 3.0) -> Path:
    subprocess.run([
        "ffmpeg", "-y", "-v", "error",
        "-f", "lavfi", "-i", f"color=c=black:s=320x240:d={seconds}",
        "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(path),
    ], check=True)
    return path


def test_offline_smoke(tmp_path, monkeypatch):
    monkeypatch.setenv("BODHAN_TRANSCRIBE_KEY", "test-key")
    monkeypatch.setenv("BODHAN_TRANSLATE_KEY", "test-key")
    monkeypatch.setenv("BODHAN_SPEAK_KEY", "test-key")
    monkeypatch.setattr(pipeline, "Clients", FakeClients)
    video = make_video(tmp_path / "input.mp4")
    settings = Settings(input=video, langs=["hi"], out=tmp_path / "out", use_llm=False, max_workers=2)
    result = pipeline.run_pipeline(settings)

    assert result["run"]["status"] == "ok", result["run"]
    assert (settings.out / "transcript.en.json").exists()
    assert (settings.out / "hi" / "video.hi.mp4").exists()
    assert (settings.out / "hi" / "subtitles.hi.srt").exists()
    assert (settings.out / "hi" / "segments.hi.json").exists()
    assert (settings.out / "report.json").exists()
    assert result["languages"]["hi"]["dubbed_segments"] >= 1
    hi = result["languages"]["hi"]
    assert hi["sync_measured_segments"] >= 1
    assert 0 <= hi["max_start_offset_ms"] <= 300
    assert hi["stream_alignment"]["aligned"], hi["stream_alignment"]
    assert result["quality_targets"]["segment_sync_ms"]["measured_segments"] >= 1


@pytest.mark.skipif(os.environ.get("RUN_LIVE_SMOKE") != "1", reason="requires real keys and a 30 s clip")
def test_live_smoke():
    video = Path(os.environ["SMOKE_VIDEO"])
    settings = Settings(input=video, langs=["hi"], out=Path("out/smoke_live"), max_workers=2)
    result = pipeline.run_pipeline(settings)
    assert result["run"]["status"] == "ok", result["run"]
