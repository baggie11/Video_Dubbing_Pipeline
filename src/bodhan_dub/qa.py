"""Content-fidelity QA using Indic-Transcribe back-transcription.

Level 1 audio validation lives in :mod:`audio_validation`. This module provides
the optional semantic check plus the policy that decides which segments are
worth a paid ASR call.
"""

from __future__ import annotations

import math
import random
import re
import unicodedata
from dataclasses import dataclass
from typing import Any, Iterable

PUNCT = re.compile(r"[^\w\s]", flags=re.UNICODE)
QA_MODES = {"full", "selective", "off"}
SAMPLING_MODES = {"stratified", "random"}


def normalize(text: str, *, caseless: bool = False) -> str:
    text = unicodedata.normalize("NFKC", text or "")
    text = PUNCT.sub(" ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text.lower() if caseless else text


def edit_distance(a: str, b: str) -> int:
    if a == b:
        return 0
    if not a:
        return len(b)
    if not b:
        return len(a)
    previous = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        current = [i]
        for j, cb in enumerate(b, 1):
            current.append(min(previous[j] + 1, current[j - 1] + 1, previous[j - 1] + (ca != cb)))
        previous = current
    return previous[-1]


def character_error_rate(reference: str, hypothesis: str, *, caseless: bool = False) -> float:
    ref, hyp = normalize(reference, caseless=caseless), normalize(hypothesis, caseless=caseless)
    if not ref:
        return 0.0 if not hyp else 1.0
    return min(1.0, edit_distance(ref, hyp) / len(ref))


def repetition_ratio(text: str, n: int = 4) -> float:
    tokens = normalize(text, caseless=True).split()
    if len(tokens) < n * 2:
        return 0.0
    grams = [tuple(tokens[i : i + n]) for i in range(len(tokens) - n + 1)]
    repeated = sum(1 for gram in grams if grams.count(gram) > 1)
    return repeated / len(grams)


@dataclass
class QAResult:
    passed: bool
    cer: float
    repetition: float
    length_ratio: float
    reason: str
    back_transcript: str
    similarity: float = 1.0

    def to_dict(self) -> dict:
        return {
            "passed": self.passed,
            "cer": round(self.cer, 4),
            "similarity": round(self.similarity, 4),
            "repetition": round(self.repetition, 4),
            "length_ratio": round(self.length_ratio, 4),
            "reason": self.reason,
            "back_transcript": self.back_transcript,
        }


def assess(reference: str, back_transcript: str, *, max_cer: float = 0.55) -> QAResult:
    cer = character_error_rate(reference, back_transcript)
    repetition = repetition_ratio(back_transcript)
    ref_len, hyp_len = len(normalize(reference)), len(normalize(back_transcript))
    length_ratio = hyp_len / max(1, ref_len)
    reasons: list[str] = []
    if cer > max_cer:
        reasons.append(f"CER {cer:.2f} above {max_cer:.2f}")
    if repetition > 0.25:
        reasons.append(f"repetition {repetition:.2f}")
    if length_ratio < 0.45:
        reasons.append(f"possible omission (length ratio {length_ratio:.2f})")
    if length_ratio > 1.8:
        reasons.append(f"possible repetition/insertion (length ratio {length_ratio:.2f})")
    return QAResult(
        not reasons, cer, repetition, length_ratio,
        "; ".join(reasons) or "ok", back_transcript, 1.0 - cer,
    )


def qa_plan(
    segment_ids: Iterable[str],
    *,
    mode: str = "selective",
    sample_rate: float = 0.25,
    sampling: str = "stratified",
    seed: int = 0,
    validation_results: dict[str, dict[str, Any]] | None = None,
    synthesis_flags: dict[str, str] | None = None,
) -> dict[str, str]:
    """Return ``segment_id -> reason`` for segments that need a paid ASR QA call.

    ``full`` selects every segment, ``off`` selects none, and ``selective``
    selects audio-validation failures, low-confidence synthesis metadata and a
    deterministic random or stratified sample. Audio validation alone is never
    treated as semantic verification.
    """
    mode = mode.lower()
    if mode not in QA_MODES:
        raise ValueError(f"Unsupported QA mode {mode!r}. Choose from: {', '.join(sorted(QA_MODES))}")
    sampling = sampling.lower()
    if sampling not in SAMPLING_MODES:
        raise ValueError(f"Unsupported QA sampling {sampling!r}. Choose from: {', '.join(sorted(SAMPLING_MODES))}")
    ids = list(segment_ids)
    if mode == "off":
        return {}
    if mode == "full":
        return {segment_id: "full_qa" for segment_id in ids}

    plan: dict[str, str] = {}
    validation_results = validation_results or {}
    synthesis_flags = synthesis_flags or {}
    for segment_id in ids:
        validation = validation_results.get(segment_id, {})
        if not validation.get("passed", True):
            plan[segment_id] = "audio_validation_failed"
        elif synthesis_flags.get(segment_id):
            plan[segment_id] = f"synthesis_metadata:{synthesis_flags[segment_id]}"

    rate = min(1.0, max(0.0, float(sample_rate)))
    if rate and ids:
        count = math.ceil(len(ids) * rate)
        if sampling == "random":
            sampled = random.Random(seed).sample(ids, min(count, len(ids)))
        else:
            step = max(1, int(round(1.0 / rate)))
            sampled = ids[::step][:count]
        for segment_id in sampled:
            plan.setdefault(segment_id, "sampled_stratified" if sampling == "stratified" else "sampled_random")
    return plan
