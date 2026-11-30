"""Independent A/V sync checks.

Two complementary measurements:

1. Stream alignment from ffprobe (audio/video start times and total duration).
2. Speech-onset offset between the source audio and the final dubbed audio,
   measured per segment from the waveform rather than inferred from placement.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from .media import read_wav, read_wav_window, run, wav_info, write_wav


@dataclass(frozen=True)
class StreamAlignment:
    audio_start_s: float
    video_start_s: float
    duration_delta_ms: float
    start_delta_ms: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "audio_start_s": round(self.audio_start_s, 4),
            "video_start_s": round(self.video_start_s, 4),
            "duration_delta_ms": round(self.duration_delta_ms, 2),
            "start_delta_ms": round(self.start_delta_ms, 2),
            "aligned": abs(self.duration_delta_ms) <= 100 and abs(self.start_delta_ms) <= 20,
        }


def measure_stream_alignment(video: Path) -> StreamAlignment:
    info = json.loads(run([
        "ffprobe", "-v", "error", "-show_format", "-show_streams", "-of", "json", str(video)
    ]).stdout)
    video_stream = next((s for s in info.get("streams", []) if s.get("codec_type") == "video"), {})
    audio_stream = next((s for s in info.get("streams", []) if s.get("codec_type") == "audio"), {})
    v_start = float(video_stream.get("start_time") or 0.0)
    a_start = float(audio_stream.get("start_time") or 0.0)
    v_duration = float(video_stream.get("duration") or info.get("format", {}).get("duration") or 0.0)
    a_duration = float(audio_stream.get("duration") or info.get("format", {}).get("duration") or 0.0)
    return StreamAlignment(a_start, v_start, (a_duration - v_duration) * 1000.0, (a_start - v_start) * 1000.0)


def speech_onset(
    audio: np.ndarray,
    sr: int,
    start_s: float,
    end_s: float,
    *,
    pad_s: float = 0.15,
    frame_ms: int = 10,
) -> float | None:
    """Return the absolute time of the first speech-like frame in a window."""
    first = max(0, int((start_s - pad_s) * sr))
    last = min(len(audio), int(end_s * sr))
    if last - first < int(0.05 * sr):
        return None
    window = np.asarray(audio[first:last], dtype=np.float32)
    frame = max(1, int(sr * frame_ms / 1000))
    count = len(window) // frame
    if count == 0:
        return None
    rms = np.sqrt(np.mean(window[: count * frame].reshape(count, frame) ** 2, axis=1))
    peak = float(np.percentile(rms, 90))
    if peak < 1e-4:
        return None
    floor = float(np.percentile(rms, 10))
    # A constant-amplitude signal has floor ~= peak; cap the noise-based
    # threshold below the peak so its first frame is still detected as onset.
    threshold = min(peak * 0.5, max(floor * 3.0, peak * 0.15))
    above = np.flatnonzero(rms > threshold)
    if len(above) == 0:
        return None
    return first / sr + int(above[0]) * frame / sr


def speech_onset_from_file(
    path: Path,
    sr: int | None,
    start_s: float,
    end_s: float,
    *,
    pad_s: float = 0.15,
    frame_ms: int = 10,
) -> float | None:
    """Bounded-file variant of :func:`speech_onset` with identical semantics."""
    file_sr, frames, _ = wav_info(Path(path))
    sample_rate = int(sr or file_sr)
    first = max(0, int((float(start_s) - pad_s) * sample_rate))
    last = min(frames, int(float(end_s) * sample_rate))
    if last <= first:
        return None
    audio, read_sr = read_wav_window(Path(path), first / sample_rate, last / sample_rate)
    if len(audio) < int(0.05 * read_sr):
        return None
    onset = speech_onset(
        audio, read_sr, 0.0, len(audio) / read_sr, pad_s=0.0, frame_ms=frame_ms
    )
    return None if onset is None else first / sample_rate + onset


def measure_segment_sync_from_file(
    source_path: Path,
    source_sr: int | None,
    dubbed_audio: np.ndarray,
    dubbed_sr: int,
    segments: list[dict[str, Any]],
) -> dict[str, Any]:
    """Bounded-file variant of :func:`measure_segment_sync`."""
    offsets: list[float] = []
    skipped: list[str] = []
    per_segment: list[dict[str, Any]] = []
    for segment in segments:
        if not segment.get("translation") or not str(segment.get("status", "")).startswith("ok"):
            skipped.append(str(segment.get("id")))
            continue
        start, end = float(segment["start"]), float(segment["end"])
        source_onset = speech_onset_from_file(source_path, source_sr, start, end, pad_s=0.0)
        dubbed_onset = speech_onset(dubbed_audio, dubbed_sr, start, end, pad_s=0.0)
        if source_onset is None or dubbed_onset is None:
            skipped.append(str(segment.get("id")))
            continue
        offset = (dubbed_onset - source_onset) * 1000.0
        offsets.append(offset)
        per_segment.append({
            "id": str(segment.get("id")),
            "offset_ms": round(offset, 2),
            "source_onset_s": round(source_onset, 3),
            "dubbed_onset_s": round(dubbed_onset, 3),
        })
    if not offsets:
        return {
            "measured": 0, "max_abs_ms": None, "mean_abs_ms": None,
            "skipped": skipped, "offsets_ms": [], "per_segment": per_segment,
        }
    return {
        "measured": len(offsets),
        "max_abs_ms": round(float(np.max(np.abs(offsets))), 2),
        "mean_abs_ms": round(float(np.mean(np.abs(offsets))), 2),
        "skipped": skipped,
        "offsets_ms": [round(value, 2) for value in offsets],
        "per_segment": per_segment,
    }


def measure_segment_sync(
    source_audio: np.ndarray,
    source_sr: int,
    dubbed_audio: np.ndarray,
    dubbed_sr: int,
    segments: list[dict[str, Any]],
) -> dict[str, Any]:
    """Compare source and dubbed speech onsets inside each segment window.

    Only segments with usable dubbed audio are measured; skipped segments are
    reported in `skipped`. `dubbed_audio` should be the speech-only bus, since
    the ducked original bed in the final mix would distort onset detection.
    """
    offsets: list[float] = []
    skipped: list[str] = []
    per_segment: list[dict[str, Any]] = []
    for segment in segments:
        if not segment.get("translation") or not str(segment.get("status", "")).startswith("ok"):
            skipped.append(str(segment.get("id")))
            continue
        start = float(segment["start"])
        end = float(segment["end"])
        source_onset = speech_onset(source_audio, source_sr, start, end, pad_s=0.0)
        dubbed_onset = speech_onset(dubbed_audio, dubbed_sr, start, end, pad_s=0.0)
        if source_onset is None or dubbed_onset is None:
            skipped.append(str(segment.get("id")))
            continue
        offset = (dubbed_onset - source_onset) * 1000.0
        offsets.append(offset)
        per_segment.append({
            "id": str(segment.get("id")),
            "offset_ms": round(offset, 2),
            "source_onset_s": round(source_onset, 3),
            "dubbed_onset_s": round(dubbed_onset, 3),
        })
    if not offsets:
        return {
            "measured": 0, "max_abs_ms": None, "mean_abs_ms": None,
            "skipped": skipped, "offsets_ms": [], "per_segment": per_segment,
        }
    return {
        "measured": len(offsets),
        "max_abs_ms": round(float(np.max(np.abs(offsets))), 2),
        "mean_abs_ms": round(float(np.mean(np.abs(offsets))), 2),
        "skipped": skipped,
        "offsets_ms": [round(value, 2) for value in offsets],
        "per_segment": per_segment,
    }


def correct_placement_sync(
    paired: list[tuple[dict[str, Any], Any]],
    offsets: dict[str, float],
    work_dir: Path,
    *,
    threshold_ms: float = 250.0,
    max_shift_s: float = 1.0,
    min_gap_s: float = 0.05,
) -> int:
    """Shift and trim over-early/late dubbed clips to match source onsets.

    `paired` contains (segment record, placement) in timeline order. A negative
    measured offset means the dub leads the source, so the placement moves later
    by the same amount. Clips are trimmed so a corrected start cannot overlap the
    following segment. Mutates records and placements; returns the fix count.
    """
    work_dir.mkdir(parents=True, exist_ok=True)
    changed = 0
    for index, (record, placement) in enumerate(paired):
        offset = offsets.get(str(record.get("id")))
        if offset is None or abs(offset) <= threshold_ms:
            continue
        shift = max(-max_shift_s, min(max_shift_s, -float(offset) / 1000.0))
        start = float(placement.start)
        end = float(placement.end)
        new_start = round(start + shift, 3)
        if index > 0:
            previous = paired[index - 1][0]
            previous_end = max(
                float(previous.get("end", paired[index - 1][1].end)),
                float(previous.get("start", 0.0)) + float(previous.get("placed_s") or 0.0),
            )
            new_start = max(new_start, round(previous_end + min_gap_s, 3))
        if index + 1 < len(paired):
            next_start = float(paired[index + 1][0].get("start", paired[index + 1][1].start))
            new_end = min(end, round(next_start - min_gap_s, 3))
        else:
            new_end = end
        if new_end - new_start < 0.2:
            continue
        audio, sr = read_wav(placement.wav_path)
        target_samples = max(1, int(round((new_end - new_start) * sr)))
        if len(audio) > target_samples:
            audio = audio[:target_samples]
        elif len(audio) < target_samples:
            audio = np.pad(audio, (0, target_samples - len(audio)))
        corrected_path = work_dir / f"{record.get('id', 'segment')}_sync.wav"
        write_wav(corrected_path, audio, sr)
        placement.start = new_start
        placement.end = new_end
        placement.wav_path = corrected_path
        record["start"] = new_start
        record["end"] = new_end
        record["placed_s"] = round(len(audio) / sr, 3)
        record["sync_corrected_ms"] = round(shift * 1000.0, 1)
        changed += 1
    return changed


def retime_segments_to_onsets(segments: list[Any], audio: np.ndarray, sr: int) -> int:
    """Snap each segment start to the first speech frame in its window.

    Long VAD intervals can be split inside a pause, and proportional sentence
    allocation can place a boundary before the next utterance. Starting the dub
    at that boundary makes it lead the source speech; shifting to the measured
    onset keeps the segment within the +/-300 ms target. Mutates in place and
    returns the number of starts that changed.
    """
    def value(item: Any, key: str) -> Any:
        return item[key] if isinstance(item, dict) else getattr(item, key)

    def assign(item: Any, key: str, new_value: Any) -> None:
        if isinstance(item, dict):
            item[key] = new_value
        else:
            setattr(item, key, new_value)

    changed = 0
    groups: dict[str, list[Any]] = {}
    for segment in segments:
        chunk_id = value(segment, "chunk_id") if (
            isinstance(segment, dict) and "chunk_id" in segment
        ) else str(value(segment, "id")).rsplit("_s", 1)[0]
        groups.setdefault(str(chunk_id), []).append(segment)
    for group in groups.values():
        previous: Any | None = None
        for segment in group:
            start, end = float(value(segment, "start")), float(value(segment, "end"))
            onset = speech_onset(audio, sr, start, end, pad_s=0.0)
            if onset is None:
                previous = segment
                continue
            new_start = round(max(start, onset - 0.02), 3)
            if previous is not None:
                new_start = max(new_start, round(float(value(previous, "end")) + 0.05, 3))
            if new_start >= end - 0.3:
                previous = segment
                continue
            if new_start > start + 0.02:
                if previous is not None and float(value(previous, "end")) > new_start:
                    assign(previous, "end", round(new_start - 0.05, 3))
                assign(segment, "start", new_start)
                changed += 1
            previous = segment
    return changed


def retime_segments_to_onsets_from_file(
    segments: list[Any],
    path: Path,
    sr: int | None = None,
) -> int:
    """Bounded-file variant of :func:`retime_segments_to_onsets`."""

    def value(item: Any, key: str) -> Any:
        return item[key] if isinstance(item, dict) else getattr(item, key)

    def assign(item: Any, key: str, new_value: Any) -> None:
        if isinstance(item, dict):
            item[key] = new_value
        else:
            setattr(item, key, new_value)

    changed = 0
    groups: dict[str, list[Any]] = {}
    for segment in segments:
        chunk_id = value(segment, "chunk_id") if (
            isinstance(segment, dict) and "chunk_id" in segment
        ) else str(value(segment, "id")).rsplit("_s", 1)[0]
        groups.setdefault(str(chunk_id), []).append(segment)
    for group in groups.values():
        previous: Any | None = None
        for segment in group:
            start, end = float(value(segment, "start")), float(value(segment, "end"))
            onset = speech_onset_from_file(path, sr, start, end, pad_s=0.0)
            if onset is None:
                previous = segment
                continue
            new_start = round(max(start, onset - 0.02), 3)
            if previous is not None:
                new_start = max(new_start, round(float(value(previous, "end")) + 0.05, 3))
            if new_start >= end - 0.3:
                previous = segment
                continue
            if new_start > start + 0.02:
                if previous is not None and float(value(previous, "end")) > new_start:
                    assign(previous, "end", round(new_start - 0.05, 3))
                assign(segment, "start", new_start)
                changed += 1
            previous = segment
    return changed
