"""Content-fidelity QA using Indic-Transcribe back-transcription."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

PUNCT = re.compile(r"[^\w\s]", flags=re.UNICODE)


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

    def to_dict(self) -> dict:
        return {
            "passed": self.passed,
            "cer": round(self.cer, 4),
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
    return QAResult(not reasons, cer, repetition, length_ratio, "; ".join(reasons) or "ok", back_transcript)
