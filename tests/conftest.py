import io
import subprocess
import sys
from pathlib import Path

import numpy as np
import soundfile as sf

from bodhan_dub.clients import BodhanError

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))


def make_test_video(path: Path, seconds: float = 3.0, tone: str = "four plus five equals nine") -> Path:
    """Create a tiny clip with gated tone bursts and real silences.

    A continuous sine looks like a background bed to the stricter VAD, so the
    fixture now imitates short speech bursts separated by quiet gaps.
    """
    sr = 16_000
    samples = int(sr * seconds)
    times = np.arange(samples, dtype=np.float32) / sr
    envelope = np.zeros(samples, dtype=np.float32)
    for start in np.arange(0.0, seconds, 0.5):
        first = int(start * sr)
        last = min(samples, int((start + 0.35) * sr))
        if last > first:
            envelope[first:last] = np.hanning(last - first)
    audio = (0.35 * np.sin(2 * np.pi * 440 * times) * envelope).astype(np.float32)

    wav = path.parent / f"{path.stem}_speech.wav"
    sf.write(wav, audio, sr, subtype="PCM_16")
    subprocess.run([
        "ffmpeg", "-y", "-v", "error",
        "-f", "lavfi", "-i", f"color=c=black:s=320x240:d={seconds}",
        "-i", str(wav),
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(path),
    ], check=True)
    wav.unlink(missing_ok=True)
    return path


def wav_bytes(duration_s: float = 0.5, *, silent: bool = False, peak: float = 0.2) -> bytes:
    if silent:
        audio = np.zeros(int(24000 * duration_s), dtype=np.float32)
    else:
        audio = (peak * np.sin(np.linspace(0, 2 * np.pi * 220, int(24000 * duration_s)))).astype(np.float32)
    buffer = io.BytesIO()
    sf.write(buffer, audio, 24000, subtype="PCM_16", format="WAV")
    return buffer.getvalue()


class RecordingStats:
    def __init__(self) -> None:
        self.audio_seconds = 0.0
        self.translated_tokens = 0
        self.tts_chars = 0

    def as_dict(self):
        return {
            "calls": 0, "retries": 0, "cache_hits": 0, "cache_misses": 0,
            "provider_requests": 0, "billable_calls": 0, "failed_requests": 0,
            "latency_s": 0.1, "translated_tokens": self.translated_tokens,
            "tts_chars": self.tts_chars, "audio_seconds": self.audio_seconds,
        }


class _FakeTranscribe:
    def __init__(self, parent: "RecordingClients") -> None:
        self.parent = parent
        self.stats = parent.stats

    def transcribe(self, wav_path, language, *, segment_id="", qa=False):
        return self.parent._transcribe(wav_path, language, segment_id=segment_id, qa=qa)


class _FakeTranslate:
    def __init__(self, parent: "RecordingClients") -> None:
        self.parent = parent
        self.stats = parent.stats

    def translate(self, text, target_language, *, script, segment_id="", max_output_tokens=None):
        return self.parent._translate(
            text, target_language, script=script, segment_id=segment_id,
            max_output_tokens=max_output_tokens,
        )


class _FakeSpeak:
    def __init__(self, parent: "RecordingClients") -> None:
        self.parent = parent
        self.stats = parent.stats

    def speak(self, text, voice, language, style, *, segment_id=""):
        return self.parent._speak(text, voice, language, style, segment_id=segment_id)


class RecordingClients:
    """Configurable fake clients. No network calls are possible."""

    def __init__(
        self,
        settings=None,
        logger=None,
        ledger=None,
        *,
        source_text="four plus five equals nine",
        translation="नमस्ते शिक्षक",
        back_transcript=None,
        translate_failures=0,
        speak_failures=0,
        qa_failures=0,
    ) -> None:
        self.settings = settings
        self.logger = logger
        self.ledger = ledger
        self.source_text = source_text
        self.translation = translation
        self.back_transcript = back_transcript if back_transcript is not None else translation
        self.translate_failures = translate_failures
        self.speak_failures = speak_failures
        self.qa_failures = qa_failures
        self.source_calls = 0
        self.qa_calls = 0
        self.translate_calls = 0
        self.speak_calls = 0
        self.stats = RecordingStats()
        self.transcribe = _FakeTranscribe(self)
        self.translate = _FakeTranslate(self)
        self.speak = _FakeSpeak(self)
        self.llm = type("FakeLLM", (), {"enabled": False, "ask_json": lambda *a, **k: k.get("fallback")})()

    def _transcribe(self, wav_path, language, *, segment_id="", qa=False):
        if qa:
            self.qa_calls += 1
            if self.qa_calls <= self.qa_failures:
                raise BodhanError(500, "simulated", "QA transport failure")
            return self.back_transcript
        self.source_calls += 1
        return self.source_text

    def _translate(self, text, target_language, *, script, segment_id="", max_output_tokens=None):
        self.translate_calls += 1
        if self.translate_calls <= self.translate_failures:
            raise BodhanError(500, "simulated", "translation failure")
        self.stats.translated_tokens += 10
        translation = (
            "நமஸ்தே ஆசிரியர்" if target_language == "ta" and self.translation == "नमस्ते शिक्षक"
            else self.translation
        )
        return {"translation": translation, "truncated": False, "usage": {"completion_tokens": 10}}

    def _speak(self, text, voice, language, style, *, segment_id=""):
        self.speak_calls += 1
        if self.speak_calls <= self.speak_failures:
            raise BodhanError(500, "simulated", "TTS failure")
        self.stats.tts_chars += len(text)
        return wav_bytes()
