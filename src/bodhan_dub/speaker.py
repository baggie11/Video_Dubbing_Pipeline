"""Pitch-based speaker grouping with conservative fallbacks.

This module is intentionally *not* a research-grade diarizer. It answers one
question: how many distinct voices should the dubbing pipeline keep stable for
this video? It never infers gender, clones a voice or changes target-language
text.

Speaker grouping uses only fundamental frequency (F0) estimated from short,
overlapping windows of VAD speech. There is no embedding model, no SpeechBrain
dependency and no voice printing. Every failure path degrades to a single
default speaker so speaker detection can never stop dubbing.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

import numpy as np
import soundfile as sf

from .config import Settings
from .media import read_wav_window

DEFAULT_SAMPLE_RATE = 16_000
PITCH_FMIN_HZ = 70.0
PITCH_FMAX_HZ = 400.0
_FRAME_S = 0.04
_HOP_S = 0.02


@dataclass(frozen=True)
class SpeechWindow:
    """A speaker-analysis window taken from a VAD speech interval."""

    start: float
    end: float
    pitch_hz: float | None = None

    @property
    def duration(self) -> float:
        return max(0.0, self.end - self.start)

    @property
    def center(self) -> float:
        return (self.start + self.end) / 2.0

    @property
    def reliable(self) -> bool:
        return self.pitch_hz is not None and self.pitch_hz > 0.0


def resample_mono(audio: np.ndarray, source_sr: int, target_sr: int) -> np.ndarray:
    """Resample mono audio to the pitch-analysis sample rate."""
    values = np.asarray(audio, dtype=np.float32).reshape(-1)
    if source_sr == target_sr or values.size == 0:
        return values
    try:
        import librosa

        return np.asarray(
            librosa.resample(values, orig_sr=source_sr, target_sr=target_sr),
            dtype=np.float32,
        )
    except Exception as exc:  # pragma: no cover - librosa is a pinned dependency
        raise ValueError(f"audio resampling failed: {exc}") from exc


def _yin_pitch(
    frame: np.ndarray,
    sr: int,
    *,
    fmin: float,
    fmax: float,
    min_autocorrelation: float,
) -> float | None:
    """Estimate one frame's F0 with a small YIN-style difference function."""
    values = np.asarray(frame, dtype=np.float32).reshape(-1).copy()
    if values.size < 128:
        return None
    values -= float(np.mean(values))
    energy = float(np.dot(values, values))
    if energy <= 1e-8:
        return None

    min_lag = max(2, int(sr / fmax))
    max_lag = min(int(sr / fmin), values.size // 2)
    if max_lag <= min_lag:
        return None

    size = 1 << (2 * values.size - 1).bit_length()
    spectrum = np.fft.rfft(values, n=size)
    autocorrelation = np.fft.irfft(spectrum * np.conj(spectrum), n=size)[: values.size]
    difference = 2.0 * energy - 2.0 * autocorrelation[: max_lag + 1]
    cumulative = np.cumsum(difference[1 : max_lag + 1])
    lags = np.arange(1, max_lag + 1, dtype=np.float64)
    cmnd = difference[1 : max_lag + 1] * lags / np.maximum(cumulative, 1e-12)

    search = cmnd[min_lag - 1 : max_lag]
    if search.size == 0:
        return None
    tau = int(np.argmin(search)) + min_lag

    peak = float(autocorrelation[tau]) / (energy + 1e-12)
    if peak < float(min_autocorrelation):
        return None

    refined = float(tau)
    if 1 < tau < max_lag:
        left, middle, right = (
            float(difference[tau - 1]),
            float(difference[tau]),
            float(difference[tau + 1]),
        )
        denominator = 2.0 * (left - 2.0 * middle + right)
        if abs(denominator) > 1e-12:
            shift = (left - right) / denominator
            refined = tau + float(np.clip(shift, -1.0, 1.0))

    pitch = sr / max(refined, 1.0)
    if pitch < fmin * 0.9 or pitch > fmax * 1.1:
        return None
    return float(pitch)


def estimate_pitch(audio: np.ndarray, sr: int, settings: Settings) -> float | None:
    """Return a robust median F0 for one window, or ``None`` when unvoiced."""
    values = np.asarray(audio, dtype=np.float32).reshape(-1)
    frame_length = max(256, int(round(_FRAME_S * sr)))
    hop = max(64, int(round(_HOP_S * sr)))
    if values.size < frame_length:
        return None

    global_rms = float(np.sqrt(np.mean(values * values) + 1e-12))
    rms_floor = max(float(settings.speaker_min_rms), global_rms * 0.25)
    pitches: list[float] = []
    frames = 0
    for start in range(0, values.size - frame_length + 1, hop):
        frame = values[start : start + frame_length]
        frames += 1
        rms = float(np.sqrt(np.mean(frame * frame) + 1e-12))
        if rms < rms_floor:
            continue
        pitch = _yin_pitch(
            frame,
            sr,
            fmin=float(settings.speaker_pitch_fmin_hz),
            fmax=float(settings.speaker_pitch_fmax_hz),
            min_autocorrelation=float(settings.speaker_min_autocorrelation),
        )
        if pitch is not None:
            pitches.append(pitch)

    if frames == 0 or len(pitches) / frames < float(settings.speaker_min_voiced_fraction):
        return None
    return float(np.median(pitches))


def _speaker_candidates(
    intervals: Sequence[Any],
    duration_s: float,
    settings: Settings,
) -> list[tuple[float, float]]:
    """Choose bounded, timeline-distributed analysis windows from VAD intervals."""
    window_s = max(float(settings.speaker_min_window_s), float(settings.speaker_window_s))
    overlap = min(max(0.0, float(settings.speaker_window_overlap_s)), window_s * 0.9)
    step = max(0.1, window_s - overlap)

    candidates: list[tuple[float, float]] = []
    for interval in intervals:
        start = max(0.0, float(interval.start))
        end = min(duration_s, float(interval.end))
        if end - start <= 0:
            continue
        if end - start <= window_s:
            candidates.append((start, end))
            continue
        cursor = start
        while cursor + settings.speaker_min_window_s <= end + 1e-6:
            stop = min(cursor + window_s, end)
            candidates.append((cursor, stop))
            if stop >= end - 1e-6:
                break
            cursor += step

    limit = max(1, int(settings.speaker_max_windows))
    if len(candidates) > limit:
        picked = sorted({
            int(round(value)) for value in np.linspace(0, len(candidates) - 1, limit)
        })
        candidates = [candidates[index] for index in picked]
    return candidates


def build_speaker_windows(
    audio: np.ndarray,
    sr: int,
    intervals: Sequence[Any],
    settings: Settings,
) -> list[SpeechWindow]:
    """Create overlapping pitch-analysis windows from VAD speech intervals."""
    target_sr = max(1, int(settings.speaker_sample_rate))
    resampled = resample_mono(audio, sr, target_sr)
    candidates = _speaker_candidates(intervals, len(resampled) / target_sr, settings)
    windows: list[SpeechWindow] = []
    for start, end in candidates:
        pitch = None
        if end - start >= settings.speaker_min_window_s:
            first = int(round(start * target_sr))
            last = int(round(end * target_sr))
            if last > first:
                pitch = estimate_pitch(resampled[first:last], target_sr, settings)
        windows.append(SpeechWindow(start, end, pitch))
    return windows


def build_speaker_windows_from_file(
    path: Path,
    sr: int,
    intervals: Sequence[Any],
    settings: Settings,
) -> list[SpeechWindow]:
    """Same windows as :func:`build_speaker_windows`, but reads only each window."""
    target_sr = max(1, int(settings.speaker_sample_rate))
    duration_s = float(sf.info(str(path)).duration)
    candidates = _speaker_candidates(intervals, duration_s, settings)
    windows: list[SpeechWindow] = []
    for start, end in candidates:
        pitch = None
        if end - start >= settings.speaker_min_window_s:
            audio, read_sr = read_wav_window(path, start, end)
            values = resample_mono(audio, read_sr, target_sr)
            if len(values) > 0:
                pitch = estimate_pitch(values, target_sr, settings)
        windows.append(SpeechWindow(start, end, pitch))
    return windows


def _window_duration(windows: Sequence[SpeechWindow], members: Sequence[int]) -> float:
    return float(sum(windows[index].duration for index in members))


def _cluster_pitches(
    windows: Sequence[SpeechWindow],
    settings: Settings,
) -> tuple[list[list[int]], dict[str, Any]]:
    """Conservative 1-D split of log-pitch values, at most max_speakers clusters."""
    reliable = [index for index, window in enumerate(windows) if window.reliable]
    if not reliable:
        return [[]], {"pitch_gap_semitones": [], "within_spread_semitones": [], "cluster_sizes": []}
    log_pitch = np.log2(np.array([windows[i].pitch_hz for i in reliable], dtype=float))
    clusters: list[list[int]] = [list(range(len(reliable)))]
    diagnostics: dict[str, Any] = {
        "pitch_gap_semitones": [],
        "within_spread_semitones": [],
        "cluster_sizes": [],
    }

    min_per_cluster = max(2, int(settings.speaker_min_windows_per_cluster))
    min_speech = max(0.5, float(settings.speaker_min_speech_s_per_cluster))
    min_gap = max(0.5, float(settings.speaker_min_pitch_gap_semitones))
    spread_ratio = max(1.0, float(settings.speaker_max_pitch_spread_ratio))

    while len(clusters) < max(1, int(settings.speaker_max_speakers)):
        best: tuple[float, int, int, float, list[int], list[int]] | None = None
        for cluster_index, members in enumerate(clusters):
            if len(members) < 2 * min_per_cluster:
                continue
            ordered = sorted(members, key=lambda member: log_pitch[member])
            for cut in range(min_per_cluster, len(ordered) - min_per_cluster + 1):
                left, right = ordered[:cut], ordered[cut:]
                gap = float(12.0 * (log_pitch[right[0]] - log_pitch[left[-1]]))
                if gap < min_gap:
                    continue
                left_spread = float(12.0 * (log_pitch[left[-1]] - log_pitch[left[0]]))
                right_spread = float(12.0 * (log_pitch[right[-1]] - log_pitch[right[0]]))
                # Use the tighter side as the local noise estimate. A wider
                # remaining side may contain another speaker cluster; requiring
                # it to be tight would prevent ever finding more than two voices.
                within_spread = min(left_spread, right_spread)
                if gap < spread_ratio * within_spread:
                    continue
                if (
                    _window_duration(windows, [reliable[i] for i in left]) < min_speech
                    or _window_duration(windows, [reliable[i] for i in right]) < min_speech
                ):
                    continue
                candidate = (gap, cluster_index, cut, within_spread, left, right)
                if best is None or candidate[0] > best[0]:
                    best = candidate
        if best is None:
            break

        gap, cluster_index, _, within_spread, left, right = best
        clusters[cluster_index] = [reliable[index] for index in left]
        clusters.append([reliable[index] for index in right])
        diagnostics["pitch_gap_semitones"].append(round(gap, 3))
        diagnostics["within_spread_semitones"].append(round(within_spread, 3))

    ordered_clusters = []
    for members in clusters:
        window_members = [reliable[index] for index in members]
        ordered_clusters.append(
            sorted(window_members, key=lambda index: (windows[index].start, index))
        )
    ordered_clusters.sort(key=lambda members: (windows[members[0]].start, members[0]))
    diagnostics["cluster_sizes"] = [len(members) for members in ordered_clusters]
    return ordered_clusters, diagnostics


@dataclass
class SpeakerDetection:
    """Stable speaker IDs plus the diagnostics needed to audit the decision."""

    speaker_count: int
    speakers: dict[str, dict[str, float]]
    assignments: list[tuple[float, float, int]]
    diagnostics: dict[str, Any]
    fallback: str = ""

    def assign(self, start: float, end: float) -> int:
        """Map a timestamped segment/window to the closest reliable speaker."""
        best_label = 0
        best_overlap = 0.0
        best_distance = float("inf")
        for win_start, win_end, label in self.assignments:
            overlap = max(0.0, min(float(end), win_end) - max(float(start), win_start))
            if overlap > best_overlap + 1e-9:
                best_overlap, best_label = overlap, int(label)
        if best_overlap <= 0.0:
            center = (float(start) + float(end)) / 2.0
            for win_start, win_end, label in self.assignments:
                distance = abs(center - (win_start + win_end) / 2.0)
                if distance < best_distance:
                    best_distance, best_label = distance, int(label)
        return best_label

    def to_dict(self) -> dict[str, Any]:
        return {
            "speaker_count": self.speaker_count,
            "speakers": self.speakers,
            "fallback": self.fallback,
            "diagnostics": self.diagnostics,
            "assignments": [
                {"start": round(start, 3), "end": round(end, 3), "speaker": label}
                for start, end, label in self.assignments
            ],
        }


def _fallback_result(
    reason: str,
    windows: Sequence[SpeechWindow],
    settings: Settings,
    *,
    confidence: float = 0.0,
) -> SpeakerDetection:
    assignments = [(window.start, window.end, 0) for window in windows]
    return SpeakerDetection(
        speaker_count=1,
        speakers={"speaker_0": {"confidence": round(confidence, 4)}},
        assignments=assignments,
        diagnostics={
            "backend": "pitch" if settings.speaker_backend != "off" else "disabled",
            "model": "none",
            "speech_windows": len(windows),
            "pitch_windows": 0,
            "pitch_hz": [],
            "cluster_sizes": [len(windows)] if windows else [],
            "pitch_gap_semitones": [],
            "confidence": round(confidence, 4),
            "fallback": reason,
        },
        fallback=reason,
    )


def _identify_from_windows(
    windows: Sequence[SpeechWindow],
    settings: Settings,
    *,
    logger: logging.Logger | None = None,
) -> SpeakerDetection:
    """Group prebuilt speech windows by pitch, never raising on failure."""
    try:
        if not windows:
            return _fallback_result("insufficient_audio", windows, settings)
        if settings.speaker_backend == "off" or int(settings.speaker_max_speakers) <= 1:
            return _fallback_result("disabled", windows, settings, confidence=1.0)

        reliable_indices = [index for index, window in enumerate(windows) if window.reliable]
        if len(reliable_indices) < int(settings.speaker_min_windows):
            return _fallback_result("insufficient_pitch", windows, settings, confidence=0.5)

        clusters, cluster_info = _cluster_pitches(windows, settings)
        labels = [0] * len(windows)
        for label, members in enumerate(clusters):
            for member in members:
                labels[member] = label

        gaps = cluster_info["pitch_gap_semitones"]
        confidence = 1.0 if len(clusters) == 1 else float(
            np.clip(
                max(gaps) / max(0.5, 2.0 * float(settings.speaker_min_pitch_gap_semitones)),
                0.0,
                1.0,
            )
        )
        if len(clusters) > 1 and confidence < float(settings.speaker_min_confidence):
            clusters = [list(reliable_indices)]
            labels = [0] * len(windows)
            cluster_info["cluster_sizes"] = [len(reliable_indices)]
            fallback = "low_confidence"
        else:
            fallback = ""

        assignments: list[tuple[float, float, int]] = []
        for index in reliable_indices:
            window = windows[index]
            assignments.append((window.start, window.end, labels[index]))
        for index, window in enumerate(windows):
            if index in reliable_indices:
                continue
            label = 0
            best_overlap = 0.0
            for win_start, win_end, assigned in assignments:
                overlap = max(0.0, min(window.end, win_end) - max(window.start, win_start))
                if overlap > best_overlap + 1e-9:
                    best_overlap, label = overlap, assigned
            if best_overlap <= 0.0 and assignments:
                nearest = min(
                    assignments,
                    key=lambda item: abs(window.center - (item[0] + item[1]) / 2.0),
                )
                label = nearest[2]
            assignments.append((window.start, window.end, label))

        speakers = {
            f"speaker_{label}": {"confidence": round(confidence, 4)}
            for label in range(len(clusters))
        }
        detection = SpeakerDetection(
            speaker_count=max(1, len(clusters)),
            speakers=speakers,
            assignments=assignments,
            diagnostics={
                "backend": "pitch",
                "model": "none",
                "speech_windows": len(windows),
                "pitch_windows": len(reliable_indices),
                "pitch_hz": [
                    round(windows[index].pitch_hz, 2)
                    for index in reliable_indices
                    if windows[index].pitch_hz is not None
                ],
                "cluster_sizes": cluster_info["cluster_sizes"],
                "pitch_gap_semitones": cluster_info["pitch_gap_semitones"],
                "within_spread_semitones": cluster_info["within_spread_semitones"],
                "confidence": round(confidence, 4),
                "fallback": fallback,
            },
            fallback=fallback,
        )
        if fallback and logger is not None:
            logger.warning("pitch speaker clustering fell back to one speaker", extra={
                "stage": "speaker", "reason": fallback,
            })
        if logger is not None:
            logger.info("speaker detection complete", extra={
                "stage": "speaker",
                "backend": "pitch",
                "speaker_count": detection.speaker_count,
                "pitch_windows": len(reliable_indices),
                "cluster_sizes": cluster_info["cluster_sizes"],
                "confidence": detection.diagnostics["confidence"],
            })
        return detection
    except Exception as exc:
        if logger is not None:
            logger.warning("pitch speaker detection failed; using one speaker", extra={
                "stage": "speaker", "error": f"{type(exc).__name__}: {exc}",
            })
        return _fallback_result(
            f"pitch_error:{type(exc).__name__}",
            windows,
            settings,
            confidence=0.0,
        )


def identify_speakers(
    audio: np.ndarray,
    sr: int,
    intervals: Sequence[Any],
    settings: Settings,
    *,
    logger: logging.Logger | None = None,
) -> SpeakerDetection:
    """In-memory compatibility entry point for pitch speaker grouping."""
    windows = build_speaker_windows(audio, sr, intervals, settings)
    return _identify_from_windows(windows, settings, logger=logger)


def identify_speakers_from_file(
    path: Path,
    sr: int,
    intervals: Sequence[Any],
    settings: Settings,
    *,
    logger: logging.Logger | None = None,
) -> SpeakerDetection:
    """Bounded-memory entry point used by the long-video source path."""
    windows = build_speaker_windows_from_file(path, sr, intervals, settings)
    return _identify_from_windows(windows, settings, logger=logger)


identify_speakers_from_file.supports_file = True
