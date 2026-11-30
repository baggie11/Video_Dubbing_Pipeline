"""Stdlib-only golden-set CER harness with quality-gate exit semantics.

No provider clients, API keys, or optional third-party packages are used.
"""

from __future__ import annotations

import argparse
import json
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_FIXTURE = ROOT / "tests" / "fixtures" / "golden" / "arithmetic_fake_clients.json"

DEFAULT_WARN_ABOVE = 0.10
DEFAULT_FAIL_ABOVE = 0.25
EXIT_BY_STATUS = {"ok": 0, "warned": 2, "failed": 1}
GATE_BY_STATUS = {"ok": "pass", "warned": "warn", "failed": "fail"}

_PUNCT = re.compile(r"[^\w\s]", flags=re.UNICODE)
_WHITESPACE = re.compile(r"\s+")
_CER_DIGITS = 4


def normalize(text: str, *, caseless: bool = False) -> str:
    """Local equivalent of bodhan_dub.qa.normalize (NFKC + punctuation removal)."""
    value = unicodedata.normalize("NFKC", text or "")
    value = _PUNCT.sub(" ", value)
    value = _WHITESPACE.sub(" ", value).strip()
    return value.lower() if caseless else value


def edit_distance(reference: str, hypothesis: str) -> int:
    """Levenshtein distance with O(min(n, m)) space."""
    if reference == hypothesis:
        return 0
    if not reference:
        return len(hypothesis)
    if not hypothesis:
        return len(reference)
    previous = list(range(len(hypothesis) + 1))
    for index, char in enumerate(reference, 1):
        current = [index]
        for offset, other in enumerate(hypothesis, 1):
            current.append(min(
                previous[offset] + 1,
                current[offset - 1] + 1,
                previous[offset - 1] + (char != other),
            ))
        previous = current
    return previous[-1]


def character_error_rate(reference: str, hypothesis: str, *, caseless: bool = False) -> float:
    """Normalized edit distance, clipped to [0, 1] and divided by reference length."""
    ref = normalize(reference, caseless=caseless)
    hyp = normalize(hypothesis, caseless=caseless)
    if not ref:
        return 0.0 if not hyp else 1.0
    return min(1.0, edit_distance(ref, hyp) / len(ref))


@dataclass(frozen=True)
class GateThresholds:
    """Inclusive upper bounds; exceeding ``fail_above`` is a hard failure."""

    warn_above: float = DEFAULT_WARN_ABOVE
    fail_above: float = DEFAULT_FAIL_ABOVE

    def __post_init__(self) -> None:
        if not 0.0 <= self.warn_above <= self.fail_above <= 1.0:
            raise ValueError("thresholds must satisfy 0 <= warn_above <= fail_above <= 1")

    def as_dict(self) -> dict[str, float]:
        return {"warn_above": self.warn_above, "fail_above": self.fail_above}


def status_for_cer(cer: float, thresholds: GateThresholds) -> str:
    """Map a rounded CER to the report status vocabulary."""
    if cer > thresholds.fail_above:
        return "failed"
    if cer > thresholds.warn_above:
        return "warned"
    return "ok"


def load_fixture(path: Path | str) -> dict[str, Any]:
    """Read a JSON fixture without importing optional packages."""
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("golden fixture must be a JSON object")
    return payload


def cases_from_fixture(fixture: dict[str, Any]) -> list[dict[str, Any]]:
    """Expand the source and per-language references into CER cases."""
    cases: list[dict[str, Any]] = []
    source = fixture.get("source")
    if isinstance(source, dict):
        cases.append({
            "id": "source.transcript",
            "reference": source.get("normalized_text"),
            "candidate": source.get("text"),
            "expected_cer": source.get("expected_cer"),
        })
    for entry in fixture.get("languages", []):
        lang = str(entry.get("lang", "unknown"))
        for kind in ("translation", "back_transcript"):
            cases.append({
                "id": f"{lang}.{kind}",
                "reference": entry.get(f"normalized_{kind}"),
                "candidate": entry.get(kind),
                "expected_cer": entry.get("expected_cer"),
            })
    if not cases:
        raise ValueError("golden fixture has no source or languages to evaluate")
    return cases


def evaluate_case(case: dict[str, Any], thresholds: GateThresholds) -> dict[str, Any]:
    """Score one case; missing measurements and CER drift are hard failures."""
    case_id = str(case.get("id") or "unnamed")
    reference = case.get("reference")
    candidate = case.get("candidate")
    if not isinstance(reference, str) or not isinstance(candidate, str):
        return {
            "id": case_id,
            "cer": None,
            "status": "failed",
            "reason": "missing_measurement",
        }

    cer = round(character_error_rate(reference, candidate), _CER_DIGITS)
    result: dict[str, Any] = {
        "id": case_id,
        "cer": cer,
        "status": status_for_cer(cer, thresholds),
        "reference_normalized": normalize(reference),
        "candidate_normalized": normalize(candidate),
    }
    expected = case.get("expected_cer")
    if expected is not None and abs(cer - round(float(expected), _CER_DIGITS)) > 1e-4:
        result.update({
            "status": "failed",
            "reason": "expected_cer_mismatch",
            "expected_cer": round(float(expected), _CER_DIGITS),
        })
    return result


def evaluate_fixture(
    fixture: dict[str, Any], thresholds: GateThresholds | None = None
) -> dict[str, Any]:
    """Evaluate all cases and aggregate to the strict worst-case status."""
    thresholds = thresholds or GateThresholds()
    cases = [evaluate_case(case, thresholds) for case in cases_from_fixture(fixture)]
    statuses = [case["status"] for case in cases]
    status = (
        "failed" if "failed" in statuses else
        "warned" if "warned" in statuses else "ok"
    )
    return {
        "schema_version": 1,
        "fixture": str(fixture.get("id", "unknown")),
        "thresholds": thresholds.as_dict(),
        "cases": cases,
        "summary": {
            "ok": statuses.count("ok"),
            "warned": statuses.count("warned"),
            "failed": statuses.count("failed"),
        },
        "gate_status": GATE_BY_STATUS[status],
        "status": status,
        "exit_code": EXIT_BY_STATUS[status],
    }


def _self_test() -> None:
    """Deterministic assertions that need neither a fixture file nor a provider."""
    reference = "four plus five equals nine"
    assert normalize("  Four,  plus five equals nine! ") == "Four plus five equals nine"
    assert normalize("  Four,  plus five equals nine! ", caseless=True) == reference
    assert character_error_rate(reference, reference) == 0.0
    assert round(character_error_rate(reference, "four plus six equals nine"), 4) == 0.1154
    assert character_error_rate(reference, "two plus two equals four") > 0.25

    thresholds = GateThresholds()
    assert status_for_cer(0.0, thresholds) == "ok"
    assert status_for_cer(0.1, thresholds) == "ok"
    assert status_for_cer(0.1001, thresholds) == "warned"
    assert status_for_cer(0.25, thresholds) == "warned"
    assert status_for_cer(0.2501, thresholds) == "failed"

    summary = evaluate_fixture(load_fixture(DEFAULT_FIXTURE), thresholds)
    assert summary["status"] == "ok"
    assert summary["exit_code"] == 0
    assert all(case["status"] == "ok" for case in summary["cases"])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixture", type=Path, default=DEFAULT_FIXTURE)
    parser.add_argument("--warn-above", type=float, default=None)
    parser.add_argument("--fail-above", type=float, default=None)
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args(argv)

    if args.self_test:
        _self_test()
        fixture = load_fixture(DEFAULT_FIXTURE)
        thresholds = GateThresholds()
    else:
        fixture = load_fixture(args.fixture)
        configured = fixture.get("thresholds") or {}
        thresholds = GateThresholds(
            warn_above=(
                args.warn_above if args.warn_above is not None
                else float(configured.get("warn_above", DEFAULT_WARN_ABOVE))
            ),
            fail_above=(
                args.fail_above if args.fail_above is not None
                else float(configured.get("fail_above", DEFAULT_FAIL_ABOVE))
            ),
        )

    summary = evaluate_fixture(fixture, thresholds)
    if args.self_test:
        summary["self_test"] = "passed"
    # ensure_ascii keeps the CLI usable on Windows consoles with non-UTF-8 code pages.
    print(json.dumps(summary, sort_keys=True))
    return summary["exit_code"]


if __name__ == "__main__":
    raise SystemExit(main())
