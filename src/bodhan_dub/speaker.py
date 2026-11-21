"""Lightweight, embedding-based speaker grouping with conservative fallbacks.

This module is intentionally *not* a research-grade diarizer. It answers one
question: how many distinct voices should the dubbing pipeline keep stable for
this video? It never infers gender, clones a voice or changes target-language
text.

The embedder is optional. SpeechBrain is imported lazily, the model is cached
per process, and every failure path degrades to a single default speaker so
speaker detection can never stop dubbing.
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, Sequence

import numpy as np

from .config import DEFAULT_SPEAKER_MODEL, Settings

DEFAULT_MODEL = DEFAULT_SPEAKER_MODEL
DEFAULT_SAMPLE_RATE = 16_000


class SpeakerModelUnavailable(RuntimeError):
    """Raised when the optional embedding backend cannot be used."""


class SpeakerEmbedder(Protocol):
    """Encode mono waveforms at ``sample_rate`` into L2-normalized vectors."""

    def encode(self, waveforms: list[np.ndarray], sample_rate: int) -> list[np.ndarray | None]: ...


@dataclass(frozen=True)
class SpeechWindow:
    """A speaker-identification window taken from a VAD speech interval."""

    start: float
    end: float
    embedding: np.ndarray | None = None

    @property
    def duration(self) -> float:
        return max(0.0, self.end - self.start)

    @property
    def center(self) -> float:
        return (self.start + self.end) / 2.0

    @property
    def reliable(self) -> bool:
        return self.embedding is not None


def normalize(vector: np.ndarray) -> np.ndarray:
    """L2-normalize a vector; a zero vector is returned unchanged."""
    values = np.asarray(vector, dtype=np.float32).reshape(-1)
    norm = float(np.linalg.norm(values))
    if norm <= 1e-12:
        return np.zeros_like(values)
    return values / norm


class ECAPASpeakerEmbedder:
    """Cached SpeechBrain ECAPA-TDNN embedder.

    ``torch`` and ``speechbrain`` are optional dependencies. The model is loaded
    once per (model name, cache directory, device) combination and reused for
    every window and every video in the process.
    """

    _cache: dict[tuple[str, str, str], Any] = {}
    _lock = threading.Lock()

    def __init__(
        self,
        model_name: str = DEFAULT_MODEL,
        *,
        cache_dir: Path | None = None,
        device: str = "cpu",
    ) -> None:
        self.model_name = model_name
        self.cache_dir = Path(cache_dir) if cache_dir else Path.home() / ".cache" / "bodhan_dub"
        self.device = device

    @classmethod
    def _model_for(cls, embedder: "ECAPASpeakerEmbedder") -> Any:
        key = (embedder.model_name, str(embedder.cache_dir), embedder.device)
        with cls._lock:
            if key in cls._cache:
                return cls._cache[key]
            try:
                import speechbrain  # noqa: F401  # verifies the optional dependency
                from speechbrain.inference.speaker import EncoderClassifier
            except Exception as exc:  # pragma: no cover - depends on optional install
                raise SpeakerModelUnavailable(
                    f"SpeechBrain is not installed or could not be imported: {exc}"
                ) from exc

            savedir = embedder.cache_dir / "ecapa"
            try:
                savedir.mkdir(parents=True, exist_ok=True)
                model = EncoderClassifier.from_hparams(
                    source=embedder.model_name,
                    savedir=str(savedir),
                    run_opts={"device": embedder.device},
                )
            except Exception as exc:  # pragma: no cover - network/download failure
                raise SpeakerModelUnavailable(
                    f"could not load speaker model {embedder.model_name!r}: {exc}"
                ) from exc
            cls._cache[key] = model
            return model

    def encode(self, waveforms: list[np.ndarray], sample_rate: int) -> list[np.ndarray | None]:
        if not waveforms:
            return []
        try:
            import torch
        except Exception as exc:  # pragma: no cover - depends on optional install
            raise SpeakerModelUnavailable(f"torch is not installed: {exc}") from exc

        model = self._model_for(self)
        length = max(int(wave.shape[0]) for wave in waveforms)
        if length <= 0:
            return [None] * len(waveforms)
        device = torch.device(self.device)
        batch = torch.zeros((len(waveforms), length), dtype=torch.float32, device=device)
        for index, wave in enumerate(waveforms):
            values = np.asarray(wave, dtype=np.float32).reshape(-1)[:length]
            if values.size:
                batch[index, : values.size] = torch.from_numpy(values).to(device)
        with torch.no_grad():
            encoded = model.encode_batch(batch)
        result: list[np.ndarray | None] = []
        for item in encoded:
            vector = normalize(item.detach().cpu().numpy())
            result.append(vector if vector.size and float(np.linalg.norm(vector)) > 1e-6 else None)
        return result


def resample_mono(audio: np.ndarray, source_sr: int, target_sr: int) -> np.ndarray:
    """Resample mono audio to the embedder's sample rate."""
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
        raise SpeakerModelUnavailable(f"audio resampling failed: {exc}") from exc


def build_speaker_windows(
    audio: np.ndarray,
    sr: int,
    intervals: Sequence[Any],
    settings: Settings,
) -> list[SpeechWindow]:
    """Create overlapping windows from VAD speech intervals.

    Transcription chunks are deliberately not reused: they are optimized for
    ASR and can contain several speaker turns. Windows here are short (with a
    small overlap) and are capped so a long video stays bounded.
    """
    target_sr = max(1, int(settings.speaker_sample_rate))
    resampled = resample_mono(audio, sr, target_sr)
    window_s = max(settings.speaker_min_window_s, float(settings.speaker_window_s))
    overlap = min(max(0.0, float(settings.speaker_window_overlap_s)), window_s * 0.9)
    step = max(0.1, window_s - overlap)

    candidates: list[SpeechWindow] = []
    for interval in intervals:
        start = max(0.0, float(interval.start))
        end = min(len(resampled) / target_sr, float(interval.end))
        if end - start <= 0:
            continue
        if end - start <= window_s:
            candidates.append(SpeechWindow(start, end))
            continue
        cursor = start
        while cursor + settings.speaker_min_window_s <= end + 1e-6:
            stop = min(cursor + window_s, end)
            candidates.append(SpeechWindow(cursor, stop))
            if stop >= end - 1e-6:
                break
            cursor += step

    limit = max(1, int(settings.speaker_max_windows))
    if len(candidates) > limit:
        picked = sorted({
            int(round(value)) for value in np.linspace(0, len(candidates) - 1, limit)
        })
        candidates = [candidates[index] for index in picked]

    for index, window in enumerate(candidates):
        first = int(round(window.start * target_sr))
        last = int(round(window.end * target_sr))
        if last <= first:
            continue
        reliable = window.duration >= settings.speaker_min_window_s
        if not reliable:
            continue
        candidates[index] = SpeechWindow(window.start, window.end, np.zeros(1, dtype=np.float32))
    return candidates


def _mean_pairwise_similarity(embeddings: np.ndarray, members: Sequence[int]) -> float:
    if len(members) < 2:
        return 1.0
    subset = embeddings[list(members)]
    scores = subset @ subset.T
    upper = scores[np.triu_indices(len(members), k=1)]
    return float(np.mean(upper)) if upper.size else 1.0


def _cluster_embeddings(
    embeddings: np.ndarray,
    windows: Sequence[SpeechWindow],
    settings: Settings,
) -> tuple[list[list[int]], dict[str, Any]]:
    """Conservative agglomerative split, at most ``max_speakers`` clusters."""
    n = len(embeddings)
    clusters: list[list[int]] = [list(range(n))]
    diagnostics: dict[str, Any] = {
        "within_similarity": [],
        "between_similarity": [],
        "separation": [],
        "cluster_sizes": [],
    }
    similarity = embeddings @ embeddings.T
    min_per_cluster = max(2, int(settings.speaker_min_windows_per_cluster))
    min_speech = max(0.5, float(settings.speaker_min_speech_s_per_cluster))
    margin = max(0.0, float(settings.speaker_split_margin))
    max_between = float(settings.speaker_split_threshold)

    while len(clusters) < max(1, int(settings.speaker_max_speakers)):
        best: tuple[float, int, list[int], list[int], float, float, float] | None = None
        for cluster_index, members in enumerate(clusters):
            if len(members) < 2 * min_per_cluster:
                continue
            centroid = normalize(np.mean(embeddings[list(members)], axis=0))
            affinity = embeddings[np.asarray(members)] @ centroid
            outlier = members[int(np.argmin(affinity))]
            remaining = [member for member in members if member != outlier]
            ordered = sorted(remaining, key=lambda member: (-float(similarity[outlier, member]), member))
            group_a = [outlier] + ordered[: min_per_cluster - 1]
            group_b = [member for member in members if member not in set(group_a)]
            if len(group_a) < min_per_cluster or len(group_b) < min_per_cluster:
                continue
            for _ in range(3):
                centre_a = normalize(np.mean(embeddings[group_a], axis=0))
                centre_b = normalize(np.mean(embeddings[group_b], axis=0))
                scores_a = embeddings[np.asarray(members)] @ centre_a
                scores_b = embeddings[np.asarray(members)] @ centre_b
                new_a = [
                    member for position, member in enumerate(members)
                    if float(scores_a[position]) >= float(scores_b[position])
                ]
                new_b = [member for member in members if member not in new_a]
                if len(new_a) < min_per_cluster or len(new_b) < min_per_cluster:
                    break
                if new_a == group_a and new_b == group_b:
                    break
                group_a, group_b = new_a, new_b
            if len(group_a) < min_per_cluster or len(group_b) < min_per_cluster:
                continue
            within = min(
                _mean_pairwise_similarity(embeddings, group_a),
                _mean_pairwise_similarity(embeddings, group_b),
            )
            between = float(np.mean([
                similarity[a, b] for a in group_a for b in group_b
            ]))
            separation = within - between
            speech_a = sum(windows[member].duration for member in group_a)
            speech_b = sum(windows[member].duration for member in group_b)
            if separation < margin or between > max_between:
                continue
            if speech_a < min_speech or speech_b < min_speech:
                continue
            candidate = (separation, cluster_index, group_a, group_b, within, between, separation)
            if best is None or candidate[0] > best[0]:
                best = candidate
        if best is None:
            break
        _, cluster_index, group_a, group_b, within, between, separation = best
        clusters[cluster_index] = group_a
        clusters.append(group_b)
        diagnostics["within_similarity"].append(round(within, 4))
        diagnostics["between_similarity"].append(round(between, 4))
        diagnostics["separation"].append(round(separation, 4))

    clusters.sort(key=lambda members: (windows[members[0]].start, members[0]))
    diagnostics["cluster_sizes"] = [len(members) for members in clusters]
    return clusters, diagnostics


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
            "backend": settings.speaker_backend,
            "model": settings.speaker_model if settings.speaker_backend != "off" else "disabled",
            "speech_windows": len(windows),
            "embedding_windows": 0,
            "cluster_sizes": [len(windows)] if windows else [],
            "within_similarity": [],
            "between_similarity": [],
            "confidence": round(confidence, 4),
            "fallback": reason,
        },
        fallback=reason,
    )


def identify_speakers(
    audio: np.ndarray,
    sr: int,
    intervals: Sequence[Any],
    settings: Settings,
    *,
    embedder: SpeakerEmbedder | None = None,
    logger: logging.Logger | None = None,
) -> SpeakerDetection:
    """Group speech windows into stable speaker IDs, never raising on failure."""
    try:
        windows = build_speaker_windows(audio, sr, intervals, settings)
        if not windows:
            return _fallback_result("insufficient_audio", windows, settings)
        if settings.speaker_backend == "off" or int(settings.speaker_max_speakers) <= 1:
            return _fallback_result("disabled", windows, settings, confidence=1.0)

        reliable = [index for index, window in enumerate(windows) if window.reliable]
        if len(reliable) < int(settings.speaker_min_windows):
            return _fallback_result("insufficient_embeddings", windows, settings, confidence=0.5)

        if embedder is None:
            embedder = ECAPASpeakerEmbedder(
                settings.speaker_model,
                cache_dir=settings.speaker_cache_dir,
                device=settings.speaker_device,
            )
        target_sr = int(settings.speaker_sample_rate)
        resampled_audio = resample_mono(audio, sr, target_sr)
        waveforms = [
            resampled_audio[
                int(round(windows[index].start * target_sr)):
                int(round(windows[index].end * target_sr))
            ]
            for index in reliable
        ]
        vectors = embedder.encode(waveforms, target_sr)
        encoded: dict[int, np.ndarray] = {}
        for index, vector in zip(reliable, vectors):
            if vector is None:
                continue
            normalized = normalize(vector)
            if normalized.size and float(np.linalg.norm(normalized)) > 1e-6:
                encoded[index] = normalized
        if len(encoded) < int(settings.speaker_min_windows):
            return _fallback_result("insufficient_embeddings", windows, settings, confidence=0.5)

        reliable_indices = sorted(encoded)
        embeddings = np.stack([encoded[index] for index in reliable_indices])
        clusters, cluster_info = _cluster_embeddings(
            embeddings, [windows[index] for index in reliable_indices], settings
        )
        labels = [0] * len(reliable_indices)
        for label, members in enumerate(clusters):
            for member in members:
                labels[member] = label

        separation_values = cluster_info["separation"]
        # A split at the margin scores 0.5; a separation of twice the margin is
        # treated as full confidence. This keeps weak-but-admissible splits from
        # being discarded while still rejecting marginal ones below min_confidence.
        confidence = 1.0 if len(clusters) == 1 else float(
            np.clip(
                max(separation_values) / max(0.05, 2.0 * settings.speaker_split_margin),
                0.0,
                1.0,
            )
        )
        if len(clusters) > 1 and confidence < settings.speaker_min_confidence:
            labels = [0] * len(reliable_indices)
            clusters = [list(range(len(reliable_indices)))]
            cluster_info["cluster_sizes"] = [len(reliable_indices)]
            fallback = "low_confidence"
        else:
            fallback = ""

        assignments: list[tuple[float, float, int]] = []
        for member, index in enumerate(reliable_indices):
            window = windows[index]
            assignments.append((window.start, window.end, labels[member]))
        for index, window in enumerate(windows):
            if index in encoded:
                continue
            label = 0
            best_overlap = 0.0
            for win_start, win_end, assigned in assignments:
                overlap = max(0.0, min(window.end, win_end) - max(window.start, win_start))
                if overlap > best_overlap + 1e-9:
                    best_overlap, best_overlap_label = overlap, assigned
                    label = best_overlap_label
            if best_overlap <= 0.0 and assignments:
                nearest = min(
                    assignments,
                    key=lambda item: abs(window.center - (item[0] + item[1]) / 2.0),
                )
                label = nearest[2]
            assignments.append((window.start, window.end, label))

        speakers = {
            f"speaker_{label}": {
                "confidence": round(
                    confidence if len(clusters) == 1 else
                    float(np.clip(confidence * min(1.0, len(members) / max(1, settings.speaker_min_windows_per_cluster * 2)), 0.0, 1.0)),
                    4,
                )
            }
            for label, members in enumerate(clusters)
        }
        detection = SpeakerDetection(
            speaker_count=max(1, len(clusters)),
            speakers=speakers,
            assignments=assignments,
            diagnostics={
                "backend": settings.speaker_backend,
                "model": settings.speaker_model,
                "speech_windows": len(windows),
                "embedding_windows": len(encoded),
                "cluster_sizes": cluster_info["cluster_sizes"],
                "within_similarity": cluster_info["within_similarity"],
                "between_similarity": cluster_info["between_similarity"],
                "separation": cluster_info["separation"],
                "confidence": round(confidence, 4),
                "fallback": fallback,
            },
            fallback=fallback,
        )
        if fallback and logger is not None:
            logger.warning("speaker clustering fell back to one speaker", extra={
                "stage": "speaker", "reason": fallback,
            })
        if logger is not None:
            logger.info("speaker detection complete", extra={
                "stage": "speaker",
                "speaker_count": detection.speaker_count,
                "embedding_windows": len(encoded),
                "cluster_sizes": cluster_info["cluster_sizes"],
                "confidence": detection.diagnostics["confidence"],
            })
        return detection
    except Exception as exc:
        if logger is not None:
            logger.warning("speaker detection failed; using one speaker", extra={
                "stage": "speaker", "error": f"{type(exc).__name__}: {exc}",
            })
        return _fallback_result(
            f"model_error:{type(exc).__name__}",
            locals().get("windows", []),
            settings,
            confidence=0.0,
        )
