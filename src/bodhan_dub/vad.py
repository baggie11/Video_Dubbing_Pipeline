"""Voice-activity detection (plus legacy speaker helpers).

Energy-based VAD with hysteresis keeps this recipe dependency-light and fully
deterministic. Indic-Transcribe has no diarization or word timestamps, so VAD
boundaries are the source of timing; see README for the rationale.

``pitch_score`` and ``cluster_speakers`` are retained only for backwards
compatibility. The pipeline uses the explicit F0 estimator in ``speaker.py``
instead; these legacy spectral-centroid/ZCR helpers are not called in the
dubbing flow.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from .config import (
    MIN_SILENCE_S,
    MIN_SPEECH_S,
    VAD_CLICK_CREST_DB,
    VAD_CLICK_MAX_S,
    VAD_MAX_FLATNESS,
    VAD_MIN_CONTRAST_DB,
    VAD_NOISE_PERCENTILE,
    VAD_PEAK_PERCENTILE,
    VAD_STATIONARY_STD_DB,
)


@dataclass(frozen=True)
class SpeechInterval:
    start: float
    end: float

    @property
    def duration(self) -> float:
        return self.end - self.start

    def to_dict(self) -> dict:
        return {"start": round(self.start, 3), "end": round(self.end, 3)}


def _spectral_flatness(frames: np.ndarray) -> np.ndarray:
    """Wiener flatness per frame: ~1 for broadband noise, lower for tonal speech."""
    if frames.size == 0:
        return np.zeros(0)
    window = np.hanning(frames.shape[1])
    spectrum = np.abs(np.fft.rfft(frames * window, axis=1)) ** 2 + 1e-10
    return np.exp(np.mean(np.log(spectrum), axis=1)) / np.mean(spectrum, axis=1)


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
    if len(audio) == 0:
        return []
    frame = max(1, int(sr * frame_ms / 1000))
    count = len(audio) // frame
    if count == 0:
        return []
    frames = audio[: count * frame].reshape(count, frame).astype(np.float64, copy=False)
    rms = np.sqrt(np.mean(frames ** 2, axis=1)) + 1e-8
    db_raw = 20 * np.log10(rms)
    db = np.convolve(db_raw, np.ones(5) / 5, mode="same")
    flatness = _spectral_flatness(frames)

    noise = float(np.percentile(db, noise_percentile))
    peak = float(np.percentile(db, peak_percentile))
    dynamic = peak - noise
    if dynamic < min_contrast_db:
        return []  # near-silence or a uniformly loud bed: no reliable foreground

    hi = noise + max(min_contrast_db, 0.5 * dynamic)
    lo = noise + max(min_contrast_db * 0.5, 0.25 * dynamic)
    lo = min(lo, hi - 1.0)

    intervals: list[SpeechInterval] = []
    active = False
    start_frame = 0
    quiet_frames = 0
    min_silence_frames = max(1, int(MIN_SILENCE_S * 1000 / frame_ms))
    min_speech_frames = max(1, int(MIN_SPEECH_S * 1000 / frame_ms))

    for i, value in enumerate(db):
        if not active and value > hi:
            active, start_frame, quiet_frames = True, i, 0
        elif active:
            if value > lo:
                quiet_frames = 0
            else:
                quiet_frames += 1
                if quiet_frames >= min_silence_frames:
                    if i - quiet_frames - start_frame >= min_speech_frames:
                        intervals.append(SpeechInterval(start_frame * frame / sr, (i - quiet_frames) * frame / sr))
                    active = False
    if active and count - start_frame >= min_speech_frames:
        intervals.append(SpeechInterval(start_frame * frame / sr, count * frame / sr))

    def looks_like_speech(interval: SpeechInterval) -> bool:
        first = max(0, int(round(interval.start * sr / frame)))
        last = min(count, int(round(interval.end * sr / frame)))
        if last <= first or interval.duration < MIN_SPEECH_S:
            return False
        # Use unsmoothed dB for evidence: smoothing hides the flatness of a
        # pure-tone click at the region edges.
        segment_db = db_raw[first:last]
        segment_flatness = flatness[first:last]
        std = float(np.std(segment_db))
        median_db = float(np.median(segment_db))
        crest = float(np.percentile(segment_db, 95) - median_db)
        # Short, level transients (clicks, leading music hits) are not words.
        if interval.duration <= click_max_s and (
            std <= stationary_std_db or crest >= click_crest_db
        ):
            return False
        # A long, steady region close to the floor is the background bed itself.
        if median_db <= noise + 1.5 * min_contrast_db and std <= stationary_std_db:
            return False
        # Broadband, stationary energy is noise (hiss), not speech.
        if float(np.median(segment_flatness)) > max_flatness and std <= stationary_std_db + 2.0:
            return False
        return True

    padded: list[SpeechInterval] = []
    for interval in intervals:
        if not looks_like_speech(interval):
            continue
        padded.append(SpeechInterval(
            max(0.0, interval.start - pad_s),
            min(len(audio) / sr, interval.end + pad_s),
        ))
    return merge_close(padded, gap=0.05)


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


def pitch_score(audio: np.ndarray, sr: int) -> float:
    """Coarse voiced/pitch proxy: spectral centroid + zero-crossing rate."""
    if len(audio) < 512:
        return 0.0
    window = np.hanning(len(audio))
    spectrum = np.abs(np.fft.rfft(audio * window))
    freqs = np.fft.rfftfreq(len(audio), 1 / sr)
    centroid = float(np.sum(spectrum * freqs) / (np.sum(spectrum) + 1e-8))
    zcr = float(np.mean(np.abs(np.diff(np.signbit(audio)))))
    return np.log1p(centroid) + 4.0 * zcr


def cluster_speakers(scores: list[float]) -> list[int]:
    """Two-way split of segments by pitch proxy; deterministic k-means."""
    if len(scores) < 2:
        return [0] * len(scores)
    values = np.asarray(scores, dtype=float)
    low, high = float(values.min()), float(values.max())
    if high - low < 0.15:
        return [0] * len(scores)
    centers = np.array([low + (high - low) * 0.33, low + (high - low) * 0.66])
    labels = np.zeros(len(values), dtype=int)
    for _ in range(12):
        new_labels = np.argmin(np.abs(values[:, None] - centers[None, :]), axis=1)
        if np.array_equal(new_labels, labels):
            break
        labels = new_labels
        for k in (0, 1):
            points = values[labels == k]
            if len(points):
                centers[k] = float(points.mean())
    if min(int(np.sum(labels == 0)), int(np.sum(labels == 1))) < max(1, len(values) // 10):
        return [0] * len(scores)
    # A 2-way k-means always produces two clusters, even for a single speaker
    # with natural pitch variation. Only accept the split when the gap between
    # cluster centres is clearly larger than the spread inside each cluster.
    separation = abs(float(centers[1] - centers[0]))
    spreads = []
    for cluster in (0, 1):
        points = values[labels == cluster]
        spreads.append(float(points.max() - points.min()) if len(points) > 1 else 0.0)
    if separation < max(0.35, 1.5 * max(spreads)):
        return [0] * len(scores)
    # Label 1 = higher pitch = conventionally female voice.
    return [int(label) for label in labels]
