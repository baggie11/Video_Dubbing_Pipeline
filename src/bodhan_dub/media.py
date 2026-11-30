"""Media helpers: probe, WAV I/O, stretching, loudness, muxing and subtitles."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Any

import numpy as np
import soundfile as sf


def run(cmd: list[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, check=check, text=True, capture_output=True)


def probe(path: Path) -> dict:
    result = run([
        "ffprobe", "-v", "error", "-show_format", "-show_streams", "-of", "json", str(path)
    ])
    info = json.loads(result.stdout)
    video = next((s for s in info.get("streams", []) if s.get("codec_type") == "video"), None)
    audio = next((s for s in info.get("streams", []) if s.get("codec_type") == "audio"), None)
    if video is None:
        raise ValueError(f"{path} has no video stream")
    duration = float(info.get("format", {}).get("duration") or video.get("duration") or 0)
    return {
        "duration": duration,
        "has_audio": audio is not None,
        "width": int(video.get("width", 0)),
        "height": int(video.get("height", 0)),
        "video_codec": video.get("codec_name", ""),
        "streams": [
            {"codec_type": stream.get("codec_type", ""), "codec_name": stream.get("codec_name", "")}
            for stream in info.get("streams", [])
        ],
    }


def extract_wav(video: Path, out: Path, *, sample_rate: int = 16000) -> Path:
    out.parent.mkdir(parents=True, exist_ok=True)
    run([
        "ffmpeg", "-y", "-v", "error", "-i", str(video),
        "-vn", "-ac", "1", "-ar", str(sample_rate), "-c:a", "pcm_s16le", str(out),
    ])
    return out


def extract_audio_48k(video: Path, out: Path) -> Path | None:
    """Extract the original audio bed at 48 kHz mono; None when there is no audio."""
    if not probe(video)["has_audio"]:
        return None
    out.parent.mkdir(parents=True, exist_ok=True)
    run([
        "ffmpeg", "-y", "-v", "error", "-i", str(video),
        "-vn", "-ac", "1", "-ar", "48000", "-c:a", "pcm_s16le", str(out),
    ])
    return out


def read_wav(path: Path, *, target_sr: int | None = None) -> tuple[np.ndarray, int]:
    audio, sr = sf.read(str(path), dtype="float32", always_2d=False)
    if audio.ndim > 1:
        audio = audio.mean(axis=1)
    if target_sr and sr != target_sr:
        audio = resample(audio, sr, target_sr)
        sr = target_sr
    return np.asarray(audio, dtype=np.float32), sr


def wav_info(path: Path) -> tuple[int, int, float]:
    """Return ``(sample_rate, frames, duration)`` without loading samples."""
    info = sf.info(str(path))
    return int(info.samplerate), int(info.frames), float(info.duration)


def read_wav_window(
    path: Path,
    start_s: float,
    end_s: float | None = None,
    *,
    target_sr: int | None = None,
) -> tuple[np.ndarray, int]:
    """Read only ``[start_s, end_s)`` from a WAV file.

    SoundFile seeks directly to the requested frame range, so memory stays
    bounded for long inputs.
    """
    sr, frames, _ = wav_info(path)
    first = max(0, int(float(start_s) * sr))
    last = int(float(end_s) * sr) if end_s is not None else frames
    last = min(frames, max(first, last))
    if last <= first:
        return np.zeros(0, dtype=np.float32), sr
    audio, read_sr = sf.read(
        str(path), start=first, frames=last - first,
        dtype="float32", always_2d=False,
    )
    if np.asarray(audio).ndim > 1:
        audio = np.asarray(audio).mean(axis=1)
    if target_sr and read_sr != target_sr:
        audio = resample(np.asarray(audio, dtype=np.float32), read_sr, target_sr)
        read_sr = int(target_sr)
    return np.asarray(audio, dtype=np.float32), read_sr


def write_wav(path: Path, audio: np.ndarray, sr: int) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    sf.write(str(path), np.asarray(audio, dtype=np.float32), sr, subtype="PCM_16")
    return path


def resample(audio: np.ndarray, src_sr: int, dst_sr: int) -> np.ndarray:
    if src_sr == dst_sr:
        return audio
    import librosa

    return librosa.resample(audio, orig_sr=src_sr, target_sr=dst_sr).astype(np.float32)


def slice_wav(source: Path, out: Path, start: float, end: float) -> Path:
    audio, sr = read_wav_window(source, start, end)
    return write_wav(out, audio, sr)


def trim_silence(audio: np.ndarray, top_db: float = 25.0) -> tuple[np.ndarray, tuple[int, int]]:
    """Trim leading/trailing silence without changing speech rate."""
    import librosa

    return librosa.effects.trim(audio, top_db=float(top_db))


def time_stretch(
    audio: np.ndarray,
    sr: int,
    speed: float,
    *,
    backend: str = "librosa",
) -> np.ndarray:
    """Change playback rate without changing pitch. speed>1 speeds up.

    FFmpeg's atempo is preferred because it sounds less phasey/hollow than the
    librosa phase vocoder for the modest 1.0-1.20x ratios used here. Falls back
    to librosa when ffmpeg is unavailable or fails.
    """
    if abs(speed - 1.0) < 1e-3 or len(audio) == 0:
        return audio
    if backend == "ffmpeg":
        import tempfile

        try:
            with tempfile.TemporaryDirectory(prefix="bodhan_stretch_") as tmp:
                source = Path(tmp) / "in.wav"
                target = Path(tmp) / "out.wav"
                sf.write(str(source), np.asarray(audio, dtype=np.float32), int(sr))
                run([
                    "ffmpeg", "-y", "-v", "error", "-i", str(source),
                    "-af", f"atempo={float(speed):.6f}",
                    "-ar", str(int(sr)), "-ac", "1", "-c:a", "pcm_s16le", str(target),
                ])
                stretched, _ = sf.read(str(target), dtype="float32")
                return np.asarray(stretched, dtype=np.float32)
        except Exception:
            pass
    import librosa

    return librosa.effects.time_stretch(audio, rate=float(speed)).astype(np.float32)


def loudness_normalize(source: Path, out: Path, *, target: float = -16.0) -> Path:
    """Two-pass EBU R128 normalization; falls back to single-pass on parse failure."""
    base = f"loudnorm=I={target}:TP=-1.5:LRA=11"
    first = run(["ffmpeg", "-y", "-v", "info", "-i", str(source), "-af", f"{base}:print_format=json", "-f", "null", "-"], check=False)
    params = ""
    match = re.findall(r"\{\s*\"input_i\".*?\}", first.stderr, flags=re.S)
    if match:
        try:
            data = json.loads(match[-1])
            params = (
                f":measured_I={data['input_i']}:measured_TP={data['input_tp']}"
                f":measured_LRA={data['input_lra']}:measured_thresh={data['input_thresh']}"
                f":offset={data['target_offset']}:linear=true"
            )
        except (KeyError, ValueError, json.JSONDecodeError):
            params = ""
    run(["ffmpeg", "-y", "-v", "error", "-i", str(source), "-af", f"{base}{params}", "-ar", "48000", "-ac", "1", "-c:a", "pcm_s16le", str(out)])
    return out


def measure_loudness(path: Path) -> float | None:
    """Measure the integrated loudness of a media file with FFmpeg ebur128.

    Returns LUFS, or None when the stream has no audio or FFmpeg cannot parse
    it. Kept separate from normalization so the report records the *measured*
    output instead of merely describing the intended target.
    """
    result = run([
        "ffmpeg", "-hide_banner", "-nostats", "-i", str(path),
        "-map", "0:a:0", "-af", "ebur128=peak=true", "-f", "null", "-",
    ], check=False)
    if result.returncode != 0:
        return None
    match = re.search(
        r"Integrated loudness:\s*\n\s*I:\s*(-?\d+(?:\.\d+)?)\s*LUFS",
        result.stderr,
        flags=re.IGNORECASE,
    )
    if match is None:
        return None
    return float(match.group(1))


def mux_video(video: Path, audio: Path, out: Path, duration: float) -> Path:
    out.parent.mkdir(parents=True, exist_ok=True)
    run([
        "ffmpeg", "-y", "-v", "error", "-i", str(video), "-i", str(audio),
        "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
        "-t", f"{duration:.3f}", "-movflags", "+faststart", str(out),
    ])
    return out


def wav_duration(path: Path) -> float:
    return float(sf.info(str(path)).duration)


def srt_timestamp(seconds: float) -> str:
    milliseconds = max(0, int(round(float(seconds) * 1000)))
    hours, milliseconds = divmod(milliseconds, 3_600_000)
    minutes, milliseconds = divmod(milliseconds, 60_000)
    secs, milliseconds = divmod(milliseconds, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{milliseconds:03d}"


def write_srt(records: list[dict[str, Any]], path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    blocks: list[str] = []
    for index, record in enumerate(records, start=1):
        if not record.get("translation"):
            continue
        blocks.append(
            f"{index}\n{srt_timestamp(record['start'])} --> {srt_timestamp(record['end'])}\n"
            f"{record['translation']}\n"
        )
    path.write_text("\n".join(blocks), encoding="utf-8")
    return path
