"""Voice-activity detection.

Energy-based VAD with hysteresis keeps this recipe dependency-light and fully
deterministic. Indic-Transcribe has no diarization or word timestamps, so VAD
boundaries are the source of timing; see README for the rationale. Speaker
grouping uses the explicit F0 estimator in ``speaker.py``.

``detect_speech_file`` applies the same detector to bounded windows with a
global noise/peak calibration sampled across the whole timeline. This keeps a
three-hour input on the same quality path as a short clip without loading the
whole waveform into memory.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import numpy as np

from .config import (
    MIN_SILENCE_S,
    MIN_SPEECH_S,
    VAD_CLICK_CREST_DB,
    VAD_CLICK_MAX_S,
    VAD_MAX_FLATNESS,
    VAD_MIN_CONTRAST_DB,
    VAD_NOISE_PERCENTILE,
    VAD_STATIONARY_STD_DB,
    VAD_PEAK_PERCENTILE,
)
from .media import read_wav_window, wav_info


@dataclass(frozen=True)
class SpeechInterval:
    start: float
    end: float

    @property
    def duration(self) -> float:
        return self.end - self.start

    def to_dict(self) -> dict:
        return {"start": round(self.start, 3), "end": round(self.end, 3)}


@dataclass(frozen=True)
class _Features:
    db_raw: np.ndarray
    db: np.ndarray
    flatness: np.ndarray
    frame: int
    count: int


@dataclass(frozen=True)
class _Calibration:
    noise: float
    peak: float


def _spectral_flatness(frames: np.ndarray) -> np.ndarray:
    """Wiener flatness per frame: ~1 for broadband noise, lower for tonal speech."""
    if frames.size == 0:
        return np.zeros(0)
    window = np.hanning(frames.shape[1])
    spectrum = np.abs(np.fft.rfft(frames * window, axis=1)) ** 2 + 1e-10
    return np.exp(np.mean(np.log(spectrum), axis=1)) / np.mean(spectrum, axis=1)


def _features(audio: np.ndarray, sr: int, frame_ms: int) -> _Features:
    if len(audio) == 0:
        return _Features(np.zeros(0), np.zeros(0), np.zeros(0), max(1, int(sr * frame_ms / 1000)), 0)
    frame = max(1, int(sr * frame_ms / 1000))
    count = len(audio) // frame
    if count == 0:
        return _Features(np.zeros(0), np.zeros(0), np.zeros(0), frame, 0)
    frames = audio[:count * frame].reshape(count, frame).astype(np.float64, copy=False)
    rms = np.sqrt(np.mean(frames ** 2, axis=1)) + 1e-8
    db_raw = 20 * np.log10(rms)
    db = np.convolve(db_raw, np.ones(5) / 5, mode="same")
    return _Features(db_raw, db, _spectral_flatness(frames), frame, count)


def _detect_from_features(
    features: _Features,
    sr: int,
    frame_ms: int,
    total_s: float,
    *,
    noise: float,
    peak: float,
    min_contrast_db: float,
    stationary_std_db: float,
    click_max_s: float,
    click_crest_db: float,
    max_flatness: float,
    pad_s: float,
) -> list[SpeechInterval]:
    db_raw, db, flatness, frame, count = (
        features.db_raw, features.db, features.flatness, features.frame, features.count
    )
    if count == 0 or peak - noise < min_contrast_db:
        return []

    hi = noise + max(min_contrast_db, 0.5 * (peak - noise))
    lo = noise + max(min_contrast_db * 0.5, 0.25 * (peak - noise))
    lo = min(lo, hi - 1.0)

    intervals: list[SpeechInterval] = []
    active = False
    start_frame = 0
    quiet_frames = 0
    min_silence_frames = max(1, int(MIN_SILENCE_S * 1000 / frame_ms))
    min_speech_frames = max(1, int(MIN_SPEECH_S * 1000 / frame_ms))

    for index, value in enumerate(db):
        if not active and value > hi:
            active, start_frame, quiet_frames = True, index, 0
        elif active:
            if value > lo:
                quiet_frames = 0
            else:
                quiet_frames += 1
                if quiet_frames >= min_silence_frames:
                    if index - quiet_frames - start_frame >= min_speech_frames:
                        intervals.append(SpeechInterval(
                            start_frame * frame / sr,
                            (index - quiet_frames) * frame / sr,
                        ))
                    active = False
    if active and count - start_frame >= min_speech_frames:
        intervals.append(SpeechInterval(start_frame * frame / sr, count * frame / sr))

    def looks_like_speech(interval: SpeechInterval) -> bool:
        first = max(0, int(round(interval.start * sr / frame)))
        last = min(count, int(round(interval.end * sr / frame)))
        if last <= first or interval.duration < MIN_SPEECH_S:
            return False
        segment_db = db_raw[first:last]
        segment_flatness = flatness[first:last]
        std = float(np.std(segment_db))
        median_db = float(np.median(segment_db))
        crest = float(np.percentile(segment_db, 95) - median_db)
        if interval.duration <= click_max_s and (
            std <= stationary_std_db or crest >= click_crest_db
        ):
            return False
        if median_db <= noise + 1.5 * min_contrast_db and std <= stationary_std_db:
            return False
        if float(np.median(segment_flatness)) > max_flatness and std <= stationary_std_db + 2.0:
            return False
        return True

    padded: list[SpeechInterval] = []
    for interval in intervals:
        if not looks_like_speech(interval):
            continue
        padded.append(SpeechInterval(
            max(0.0, interval.start - pad_s),
            min(total_s, interval.end + pad_s),
        ))
    return merge_close(padded, gap=0.05)


def detect_speech(
    audio: np.ndarray,
    sr: int,
    *,
    frame_ms: int = 20,
    pad_s: float = 0.10,
    noise_percentile: float = VAD_NOISE_PERCENTILE,
    peak_percentile: float = VAD_PEAK_PERCENTILE,
    min_contrast_db: float = VAD_MIN_CONTRAST_DB,
    stationary_std_db: float = VAD_STATIONARY_STD_DB,
    click_max_s: float = VAD_CLICK_MAX_S,
    click_crest_db: float = VAD_CLICK_CREST_DB,
    max_flatness: float = VAD_MAX_FLATNESS,
) -> list[SpeechInterval]:
    """Detect speech without promoting a steady background bed to foreground.

    Energy hysteresis finds candidates; a second pass rejects candidates that
    look like a stationary noise/music bed or a broadband click. This is
    deliberately conservative: an ambiguous clip is skipped rather than sent to
    Indic-Transcribe, where it could produce hallucinated narration.
    """
    features = _features(np.asarray(audio, dtype=np.float32), int(sr), int(frame_ms))
    if features.count == 0:
        return []
    noise = float(np.percentile(features.db, noise_percentile))
    peak = float(np.percentile(features.db, peak_percentile))
    return _detect_from_features(
        features, int(sr), int(frame_ms), len(audio) / sr,
        noise=noise, peak=peak, min_contrast_db=min_contrast_db,
        stationary_std_db=stationary_std_db, click_max_s=click_max_s,
        click_crest_db=click_crest_db, max_flatness=max_flatness, pad_s=pad_s,
    )


def _file_windows(duration_s: float, window_s: float, overlap_s: float):
    step = max(1.0, float(window_s) - max(0.0, float(overlap_s)))
    window = max(step, float(window_s))
    start = 0.0
    while start < duration_s:
        end = min(duration_s, start + window)
        yield start, end
        if end >= duration_s:
            break
        start += step


def _calibrate_file(
    path: Path,
    sr: int,
    *,
    window_s: float,
    overlap_s: float,
    frame_ms: int,
    noise_percentile: float,
    peak_percentile: float,
) -> _Calibration:
    samples: list[np.ndarray] = []
    for start, end in _file_windows(wav_info(path)[2], window_s, overlap_s):
        audio, _ = read_wav_window(path, start, end)
        features = _features(audio, sr, frame_ms)
        if features.count == 0:
            continue
        stride = max(1, features.count // 256)
        samples.append(features.db[::stride])
    if not samples:
        return _Calibration(0.0, 0.0)
    db = np.concatenate(samples)
    return _Calibration(
        float(np.percentile(db, noise_percentile)),
        float(np.percentile(db, peak_percentile)),
    )


def detect_speech_file(
    path: Path,
    sr: int | None = None,
    *,
    window_s: float = 60.0,
    overlap_s: float = 1.0,
    frame_ms: int = 20,
    pad_s: float = 0.10,
    noise_percentile: float = VAD_NOISE_PERCENTILE,
    peak_percentile: float = VAD_PEAK_PERCENTILE,
    min_contrast_db: float = VAD_MIN_CONTRAST_DB,
    stationary_std_db: float = VAD_STATIONARY_STD_DB,
    click_max_s: float = VAD_CLICK_MAX_S,
    click_crest_db: float = VAD_CLICK_CREST_DB,
    max_flatness: float = VAD_MAX_FLATNESS,
) -> list[SpeechInterval]:
    """Apply :func:`detect_speech` to bounded file windows.

    Timing thresholds and model inputs are identical to the in-memory path;
    only the read unit and the global calibration are streaming.
    """
    file_sr, _, duration = wav_info(Path(path))
    sample_rate = int(sr or file_sr)
    if duration <= 0:
        return []
    calibration = _calibrate_file(
        Path(path), sample_rate,
        window_s=window_s, overlap_s=overlap_s, frame_ms=frame_ms,
        noise_percentile=noise_percentile, peak_percentile=peak_percentile,
    )
    intervals: list[SpeechInterval] = []
    for start, end in _file_windows(duration, window_s, overlap_s):
        audio, _ = read_wav_window(Path(path), start, end)
        features = _features(audio, sample_rate, int(frame_ms))
        if features.count == 0:
            continue
        local = _detect_from_features(
            features, sample_rate, int(frame_ms), end - start,
            noise=calibration.noise, peak=calibration.peak,
            min_contrast_db=min_contrast_db,
            stationary_std_db=stationary_std_db, click_max_s=click_max_s,
            click_crest_db=click_crest_db, max_flatness=max_flatness, pad_s=pad_s,
        )
        for interval in local:
            absolute = SpeechInterval(start + interval.start, min(duration, start + interval.end))
            if absolute.duration > 0:
                intervals.append(absolute)
    return merge_close(intervals, gap=0.05)


def merge_close(intervals: list[SpeechInterval], *, gap: float = 0.05) -> list[SpeechInterval]:
    if not intervals:
        return []
    result = [intervals[0]]
    for interval in intervals[1:]:
        if interval.start <= result[-1].end + gap:
            result[-1] = SpeechInterval(result[-1].start, max(result[-1].end, interval.end))
        else:
            result.append(interval)
    return result
