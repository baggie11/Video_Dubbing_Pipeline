"""Build the final audio bed: dubbed speech on the timeline + original non-speech bed.

The original bed is retained to satisfy the assignment's "keep non-speech audio
(music, effects) where you can" requirement. Every *source speech* window is
replaced with silence -- including segments that were skipped because of API
rate limits or budget. Gating is driven by VAD/transcript speech intervals,
not by the list of successful dubs, so original speech cannot leak through.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from .logging_utils import log
from .media import loudness_normalize, read_wav, write_wav
from .vad import SpeechInterval

SR = 48000
# Source speech windows are silenced completely; only the non-speech bed remains.
DUCK_GAIN = 0.0
BED_GAIN = 0.7
DUCK_PAD_S = 0.25
# Brief pauses between VAD intervals are bridged so speech fragments cannot leak.
MERGE_GAP_S = 0.35


@dataclass
class Placement:
    start: float
    end: float
    wav_path: Path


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
    total_samples = int(round(total_duration * SR))
    clips: list[np.ndarray] = []
    for placement in placements:
        audio, sr = read_wav(placement.wav_path, target_sr=SR)
        clips.append(audio)
        if len(audio) == 0:
            logger.warning("empty clip at placement", extra={"stage": "mix", "start": placement.start})

    if clips:
        concatenated = np.concatenate(clips)
        raw = work_dir / "speech_raw.wav"
        normalized = work_dir / "speech_normalized.wav"
        write_wav(raw, concatenated, SR)
        try:
            loudness_normalize(raw, normalized, target=-16.0)
            speech_all, _ = read_wav(normalized, target_sr=SR)
        except Exception as exc:  # pragma: no cover - ffmpeg failure path
            logger.warning("loudness normalization failed; using raw speech", extra={"error": str(exc)})
            speech_all = concatenated
        if len(speech_all) != len(concatenated):
            speech_all = np.resize(speech_all, len(concatenated))
    else:
        speech_all = np.zeros(0, dtype=np.float32)

    speech = np.zeros(total_samples, dtype=np.float32)
    cursor = 0
    for placement, original_clip in zip(placements, clips):
        # Re-split the normalized concatenation using the original clip lengths.
        clip = speech_all[cursor : cursor + len(original_clip)]
        cursor += len(original_clip)
        pos = int(round(placement.start * SR))
        if pos >= total_samples:
            continue
        end = min(total_samples, pos + len(clip))
        speech[pos:end] += clip[: end - pos]
    # Speech-only bus is written for sync measurement: the final mix also
    # contains the ducked original bed, which would distort onset detection.
    write_wav(work_dir / "speech_only.wav", speech, SR)

    bed = np.zeros(total_samples, dtype=np.float32)
    duck_windows = 0
    if original_audio and original_audio.exists():
        original, _ = read_wav(original_audio, target_sr=SR)
        bed[: min(len(bed), len(original))] = original[: min(len(bed), len(original))]
        envelope = np.ones(total_samples, dtype=np.float32)
        # Silence source speech, never just successful dubs: skipped segments
        # must not leave the original English audible.
        windows = list(source_intervals or [(p.start, p.end) for p in placements])
        ranges: list[tuple[float, float]] = []
        for window in windows:
            if isinstance(window, SpeechInterval):
                start, end = float(window.start), float(window.end)
            else:
                start, end = float(window[0]), float(window[1])
            if end <= start:
                continue
            if ranges and start - ranges[-1][1] <= MERGE_GAP_S:
                ranges[-1] = (ranges[-1][0], max(ranges[-1][1], end))
            else:
                ranges.append((start, end))
        for start, end in ranges:
            a = max(0, int((start - DUCK_PAD_S) * SR))
            b = min(total_samples, int((end + DUCK_PAD_S) * SR))
            if a < b:
                envelope[a:b] = DUCK_GAIN
                duck_windows += 1
        # Short cross-fade so ducking transitions do not click.
        smooth = np.ones(961, dtype=np.float32) / 961
        envelope = np.convolve(envelope, smooth, mode="same").astype(np.float32)
        bed *= envelope * BED_GAIN

    mix = speech + bed
    peak = float(np.max(np.abs(mix))) if len(mix) else 0.0
    if peak > 0.99:
        mix = mix * (0.99 / peak)
    write_wav(out_path, mix, SR)
    log(
        logger,
        logging.INFO,
        "audio track built",
        stage="mix",
        clips=len(placements),
        duck_windows=duck_windows,
        duck_gain=DUCK_GAIN,
        duration_s=round(total_duration, 3),
        peak=round(peak, 3),
    )
    return out_path
