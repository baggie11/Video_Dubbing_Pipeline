import subprocess
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import numpy as np

from bodhan_dub import media
from bodhan_dub.media import read_wav, write_wav
from bodhan_dub.sync import (
    correct_placement_sync,
    measure_segment_sync,
    measure_stream_alignment,
    retime_segments_to_onsets,
)

SR = 16000


def burst(start: float, end: float, duration: float = 2.0) -> np.ndarray:
    audio = np.zeros(int(duration * SR), dtype=np.float32)
    a, b = int(start * SR), int(end * SR)
    audio[a:b] = 0.4 * np.sin(np.linspace(0, 2 * np.pi * 200, b - a))
    return audio


def test_onset_offset_is_measured_from_waveforms():
    source = burst(1.00, 1.30)
    dubbed = burst(1.05, 1.35)
    segments = [
        {"id": "s1", "start": 0.9, "end": 1.5, "status": "ok", "translation": "x"},
        {"id": "s2", "start": 1.6, "end": 1.9, "status": "skipped", "translation": ""},
    ]
    result = measure_segment_sync(source, SR, dubbed, SR, segments)
    assert result["measured"] == 1
    assert result["skipped"] == ["s2"]
    assert abs(result["offsets_ms"][0] - 50) <= 15
    assert result["max_abs_ms"] <= 300


def test_retime_snaps_segment_start_to_speech_onset():
    # Source is silent for the first 0.4 s of the allocated window.
    source = burst(0.4, 0.9)
    segments = [
        {"id": "s1", "chunk_id": "c1", "start": 0.0, "end": 1.0},
        {"id": "s2", "chunk_id": "c1", "start": 1.0, "end": 2.0},
    ]
    changed = retime_segments_to_onsets(segments, source, SR)
    assert changed == 1
    assert 0.35 <= segments[0]["start"] <= 0.42
    assert segments[1]["start"] == 1.0
    assert segments[0]["end"] <= segments[1]["start"]


@dataclass
class FakePlacement:
    start: float
    end: float
    wav_path: Path


def test_sync_correction_shifts_and_trims_early_dub(tmp_path):
    source = burst(1.00, 1.30)
    clip = tmp_path / "clip.wav"
    write_wav(clip, burst(0.40, 0.70), SR)
    placement = FakePlacement(0.0, 2.0, clip)
    record = {"id": "s1", "start": 0.0, "end": 2.0, "status": "ok", "translation": "x"}
    changed = correct_placement_sync(
        [(record, placement)], {"s1": -600.0}, tmp_path,
    )
    assert changed == 1
    assert placement.start == 0.6
    dubbed, dubbed_sr = read_wav(placement.wav_path)
    bus = np.zeros(int(2.0 * SR), dtype=np.float32)
    start = int(placement.start * dubbed_sr)
    bus[start:start + len(dubbed)] = dubbed
    result = measure_segment_sync(source, SR, bus, dubbed_sr, [record])
    assert result["max_abs_ms"] is not None and result["max_abs_ms"] <= 50


def test_loudness_is_measured_from_ebur128(monkeypatch):
    stderr = "Summary:\n\n  Integrated loudness:\n    I:   -16.0 LUFS\n    Threshold: -26.0 LUFS\n"
    monkeypatch.setattr(
        media, "run",
        lambda cmd, *, check=True: SimpleNamespace(returncode=0, stdout="", stderr=stderr),
    )
    assert media.measure_loudness(Path("video.mp4")) == -16.0


def test_stream_alignment_on_generated_video(tmp_path):
    video = tmp_path / "clip.mp4"
    subprocess.run([
        "ffmpeg", "-y", "-v", "error",
        "-f", "lavfi", "-i", "color=c=black:s=160x120:d=1",
        "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(video),
    ], check=True)
    alignment = measure_stream_alignment(video)
    assert abs(alignment.duration_delta_ms) < 100
    assert abs(alignment.start_delta_ms) < 50
    assert alignment.to_dict()["aligned"]
