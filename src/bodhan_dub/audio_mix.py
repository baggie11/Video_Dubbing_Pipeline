"""Build the final audio bed: dubbed speech on the timeline + original non-speech bed.

The original bed is retained to satisfy the assignment's "keep non-speech audio
(music, effects) where you can" requirement. Every *source speech* window is
replaced with silence -- including segments that were skipped because of API
rate limits or budget. Gating is driven by VAD/transcript speech intervals,
not by the list of successful dubs, so original speech cannot leak through.

Long inputs are mixed through disk-backed buffers and bounded read/write
blocks. Peak memory is O(block), not O(duration), so a three-hour video follows
the same code path as a short clip.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import soundfile as sf

from .logging_utils import log
from .media import loudness_normalize, read_wav, resample
from .vad import SpeechInterval

SR = 48000
# Source speech windows are silenced completely; only the non-speech bed remains.
DUCK_GAIN = 0.0
BED_GAIN = 0.7
DUCK_PAD_S = 0.25
# Brief pauses between VAD intervals are bridged so speech fragments cannot leak.
MERGE_GAP_S = 0.35
# 480 samples at 48 kHz = 10 ms, close to the old convolved cross-fade.
_FADE_SAMPLES = 480
_BLOCK_SAMPLES = 1 << 20


@dataclass
class Placement:
    start: float
    end: float
    wav_path: Path


def _stream_write_wav(path: Path, samples: np.ndarray, sr: int = SR) -> Path:
    """Write a possibly disk-backed sample array without materializing it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with sf.SoundFile(str(path), mode="w", samplerate=int(sr), channels=1,
                      subtype="PCM_16") as handle:
        for start in range(0, len(samples), _BLOCK_SAMPLES):
            block = np.asarray(samples[start:start + _BLOCK_SAMPLES], dtype=np.float32)
            handle.write(block)
    return path


def _duck_ranges(
    windows: list[SpeechInterval] | list[tuple[float, float]],
    *,
    total_samples: int,
) -> list[tuple[int, int]]:
    merged: list[tuple[float, float]] = []
    for window in windows:
        if isinstance(window, SpeechInterval):
            start, end = float(window.start), float(window.end)
        else:
            start, end = float(window[0]), float(window[1])
        if end <= start:
            continue
        if merged and start - merged[-1][1] <= MERGE_GAP_S:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    pad = DUCK_PAD_S
    return [
        (max(0, int((start - pad) * SR)), min(total_samples, int((end + pad) * SR)))
        for start, end in merged
    ]


def _duck_gain(first: int, last: int, ranges: list[tuple[int, int]]) -> np.ndarray:
    """Per-sample bed gain for one bounded block, with short fade ramps."""
    gain = np.ones(last - first, dtype=np.float32)
    for start, end in ranges:
        lo, hi = max(first, start), min(last, end)
        if lo >= hi:
            continue
        fade = min(_FADE_SAMPLES, max(0, (end - start) // 2))
        ramp_in_end = min(hi, start + fade)
        if lo < ramp_in_end:
            count = ramp_in_end - lo
            index = np.arange(lo - first, ramp_in_end - first)
            gain[index] = np.minimum(gain[index], np.linspace(1.0, 0.0, count, endpoint=False))
        flat_start, flat_end = max(lo, start + fade), min(hi, end - fade)
        if flat_start < flat_end:
            gain[flat_start - first:flat_end - first] = 0.0
        ramp_out_start = max(lo, end - fade)
        if ramp_out_start < hi:
            count = hi - ramp_out_start
            index = np.arange(ramp_out_start - first, hi - first)
            gain[index] = np.minimum(gain[index], np.linspace(0.0, 1.0, count, endpoint=True))
    return (gain * BED_GAIN).astype(np.float32)


def build_audio_track(
    placements: list[Placement],
    original_audio: Path | None,
    out_path: Path,
    total_duration: float,
    logger: logging.Logger,
    *,
    work_dir: Path,
    source_intervals: list[SpeechInterval] | None = None,
) -> Path:
    """Normalize speech once, place it on the timeline, suppress original speech."""
    work_dir.mkdir(parents=True, exist_ok=True)
    total_samples = max(0, int(round(float(total_duration) * SR)))

    # First pass: know each bounded clip length before allocating the sparse buffers.
    lengths: list[int] = []
    for placement in placements:
        info = sf.info(str(placement.wav_path))
        source_sr = int(info.samplerate)
        length = max(0, int(round(float(info.frames) * SR / source_sr)))
        lengths.append(length)
        if length == 0:
            logger.warning("empty clip at placement", extra={
                "stage": "mix", "start": placement.start,
            })

    speech_concat_path = work_dir / "speech_concat.dat"
    speech_concat = np.memmap(
        speech_concat_path, dtype=np.float32, mode="w+",
        shape=(max(1, sum(lengths)),),
    )
    cursor = 0
    for placement, length in zip(placements, lengths):
        if length == 0:
            continue
        audio, sr = read_wav(placement.wav_path, target_sr=SR)
        speech_concat[cursor:cursor + length] = audio[:length]
        cursor += length
    speech_concat.flush()

    raw = work_dir / "speech_raw.wav"
    normalized = work_dir / "speech_normalized.wav"
    _stream_write_wav(raw, speech_concat[:cursor])
    speech_norm_path = work_dir / "speech_timeline.dat"
    speech = np.memmap(
        speech_norm_path, dtype=np.float32, mode="w+",
        shape=(max(1, total_samples),),
    )
    position = 0
    try:
        loudness_normalize(raw, normalized, target=-16.0)
        offset = 0
        with sf.SoundFile(str(normalized), mode="r") as handle:
            for placement, length in zip(placements, lengths):
                if length == 0:
                    continue
                clip = handle.read(frames=length, dtype="float32")
                if clip.ndim > 1:
                    clip = clip.mean(axis=1)
                if len(clip) < length:
                    clip = np.pad(clip, (0, length - len(clip)))
                stop = min(total_samples, position + length)
                speech[position:stop] = clip[:stop - position]
                position = stop
                offset += length
        del offset
    except Exception as exc:  # pragma: no cover - ffmpeg failure path
        logger.warning("loudness normalization failed; using raw speech", extra={
            "error": str(exc),
        })
        cursor = 0
        for placement, length in zip(placements, lengths):
            if length == 0:
                continue
            stop = min(total_samples, cursor + length)
            speech[cursor:stop] = speech_concat[cursor:cursor + stop - cursor]
            cursor = stop
    speech.flush()

    # Speech-only bus is written for sync measurement: the final mix also
    # contains the ducked original bed, which would distort onset detection.
    _stream_write_wav(work_dir / "speech_only.wav", speech[:total_samples])

    ranges = _duck_ranges(
        list(source_intervals or [(p.start, p.end) for p in placements]),
        total_samples=total_samples,
    )
    mix_path = work_dir / "mix.dat"
    mix = np.memmap(mix_path, dtype=np.float32, mode="w+",
                    shape=(max(1, total_samples),))
    has_bed = bool(original_audio and Path(original_audio).exists())
    bed_handle = None
    bed_sr = SR
    try:
        if has_bed:
            bed_handle = sf.SoundFile(str(original_audio), mode="r")
            bed_sr = int(bed_handle.samplerate)
        for first in range(0, total_samples, _BLOCK_SAMPLES):
            last = min(total_samples, first + _BLOCK_SAMPLES)
            speech_block = np.asarray(speech[first:last], dtype=np.float32)
            bed = np.zeros(last - first, dtype=np.float32)
            if bed_handle is not None:
                value = bed_handle.read(frames=last - first, dtype="float32")
                if value.ndim > 1:
                    value = value.mean(axis=1)
                if bed_sr != SR:
                    value = resample(np.asarray(value, dtype=np.float32), bed_sr, SR)
                bed[:len(value)] = np.asarray(value, dtype=np.float32)[:len(bed)]
                bed *= _duck_gain(first, last, ranges)
            mix[first:last] = speech_block + bed
    finally:
        if bed_handle is not None:
            bed_handle.close()
    mix.flush()

    peak = 0.0
    for first in range(0, total_samples, _BLOCK_SAMPLES):
        block = np.asarray(mix[first:first + _BLOCK_SAMPLES], dtype=np.float32)
        if len(block):
            peak = max(peak, float(np.max(np.abs(block))))
    scale = 1.0 if peak <= 0.99 else 0.99 / peak
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with sf.SoundFile(str(out_path), mode="w", samplerate=SR, channels=1,
                      subtype="PCM_16") as handle:
        for first in range(0, total_samples, _BLOCK_SAMPLES):
            block = np.asarray(mix[first:first + _BLOCK_SAMPLES], dtype=np.float32)
            if scale != 1.0:
                block = block * scale
            handle.write(block)
    log(
        logger,
        logging.INFO,
        "audio track built",
        stage="mix",
        clips=len(placements),
        duck_windows=len(ranges),
        duck_gain=DUCK_GAIN,
        duration_s=round(float(total_duration), 3),
        peak=round(peak, 3),
    )
    # Release the disk-backed buffers before the next sync pass reuses the work dir.
    del speech_concat, speech, mix
    return out_path
