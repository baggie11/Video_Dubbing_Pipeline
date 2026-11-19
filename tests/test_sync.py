import subprocess
from pathlib import Path

import numpy as np

from bodhan_dub.sync import measure_segment_sync, measure_stream_alignment, retime_segments_to_onsets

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
