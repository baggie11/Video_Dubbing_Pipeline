"""Voice-activity detection (plus legacy speaker helpers).

Energy-based VAD with hysteresis keeps this recipe dependency-light and fully
deterministic. Indic-Transcribe has no diarization or word timestamps, so VAD
boundaries are the source of timing; see README for the rationale.

``pitch_score`` and ``cluster_speakers`` are retained only for backwards
compatibility. The pipeline uses ``speaker.py`` embeddings instead; the legacy
functions are not called anywhere in the dubbing flow.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from .config import MIN_SILENCE_S, MIN_SPEECH_S


@dataclass(frozen=True)
class SpeechInterval:
    start: float
    end: float

    @property
    def duration(self) -> float:
        return self.end - self.start

    def to_dict(self) -> dict:
        return {"start": round(self.start, 3), "end": round(self.end, 3)}


def detect_speech(
    audio: np.ndarray,
    sr: int,
    *,
    frame_ms: int = 20,
    pad_s: float = 0.10,
) -> list[SpeechInterval]:
    if len(audio) == 0:
        return []
    frame = max(1, int(sr * frame_ms / 1000))
    count = len(audio) // frame
    if count == 0:
        return [SpeechInterval(0.0, len(audio) / sr)]
    frames = audio[: count * frame].reshape(count, frame)
    rms = np.sqrt(np.mean(frames ** 2, axis=1)) + 1e-8
    db = 20 * np.log10(rms)
    db = np.convolve(db, np.ones(5) / 5, mode="same")

    noise = float(np.percentile(db, 20))
    peak = float(np.percentile(db, 95))
    hi = max(noise + 8.0, peak - 28.0)
    lo = noise + max(4.0, (peak - noise) * 0.15)
    if peak - noise < 6.0:  # nearly silent or uniformly loud: keep everything
        return [SpeechInterval(0.0, len(audio) / sr)]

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

    padded: list[SpeechInterval] = []
    for interval in intervals:
        padded.append(SpeechInterval(max(0.0, interval.start - pad_s), min(len(audio) / sr, interval.end + pad_s)))
    return merge_close(padded, gap=0.05) or ([SpeechInterval(0.0, len(audio) / sr)] if float(np.mean(rms)) > 1e-4 else [])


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
