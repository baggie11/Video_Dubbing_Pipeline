"""Offline golden-set checks: fixture parity, CER calibration, and gate alignment."""

from __future__ import annotations

import json
import sys
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest

from bodhan_dub.__main__ import exit_code_for_status
from bodhan_dub.config import Settings
from bodhan_dub.qa import character_error_rate as runtime_cer
from bodhan_dub.report import Report
from conftest import RecordingClients

ROOT = Path(__file__).resolve().parents[1]
GOLDEN_PATH = ROOT / "tests" / "fixtures" / "golden" / "arithmetic_fake_clients.json"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.eval_gates import (  # noqa: E402
    EXIT_BY_STATUS,
    GATE_BY_STATUS,
    GateThresholds,
    character_error_rate,
    evaluate_case,
    evaluate_fixture,
    load_fixture,
    main,
    normalize,
    status_for_cer,
)

SOURCE = "four plus five equals nine"


@pytest.fixture
def golden() -> dict:
    return load_fixture(GOLDEN_PATH)


def _clients() -> SimpleNamespace:
    stats = SimpleNamespace(as_dict=lambda: {
        "audio_seconds": 1.0, "translated_tokens": 10, "tts_chars": 10,
    })
    return SimpleNamespace(
        transcribe=SimpleNamespace(stats=stats),
        translate=SimpleNamespace(stats=stats),
        speak=SimpleNamespace(stats=stats),
    )


def _report(tmp_path, golden: dict, *, cer: float, cer_measured_segments: int, qa_mode: str) -> dict:
    settings = Settings(
        input=tmp_path / "input.mp4",
        langs=[entry["lang"] for entry in golden["languages"]],
        out=tmp_path / "out",
        work_dir=tmp_path / "work",
        cache_dir=tmp_path / "cache",
        use_llm=True,
        qa_mode=qa_mode,
    )
    payload = {
        "status": "ok",
        "total_segments": 1,
        "dubbed_segments": 1,
        "skipped_segments": 0,
        "sync_measured_segments": 1,
        "max_start_offset_ms": 20.0,
        "speed_violations": 0,
        "observed_max_speed": 1.0,
        "cer_measured_segments": cer_measured_segments,
        "mean_cer": cer,
        "per_segment_cer": {"c001_s01": cer},
        "qa_calls": 1 if cer_measured_segments else 0,
        "qa_skipped": 0 if qa_mode == "full" else 1,
        "output_duration_s": 3.0,
        "stream_alignment": {"duration_delta_ms": 0, "start_delta_ms": 0},
        "measured_lufs": -16.0,
        "avg_segment_processing_s": 0.1,
        "qa_failed": 0,
    }
    report = Report(settings)
    report.set_input({"duration": 3.0})
    for entry in golden["languages"]:
        report.add_language(entry["lang"], dict(payload))
    return report.finish(settings, _clients(), elapsed_s=0.5)


def test_golden_fixture_matches_deterministic_fake_clients(golden: dict) -> None:
    assert golden["source"]["text"] == SOURCE
    assert golden["fake_client"]["source_text"] == SOURCE
    assert normalize(SOURCE) == golden["source"]["normalized_text"]

    by_lang = {entry["lang"]: entry for entry in golden["languages"]}
    assert set(by_lang) == {"hi", "ta"}
    assert by_lang["hi"]["translation"] == golden["fake_client"]["translation_hi"]
    assert by_lang["ta"]["translation"] == golden["fake_client"]["translation_ta"]

    clients = {
        "hi": RecordingClients(),
        "ta": RecordingClients(back_transcript=golden["fake_client"]["translation_ta"]),
    }
    scripts = {"hi": "devanagari", "ta": "tamil"}
    for lang, client in clients.items():
        reference = by_lang[lang]
        assert client.source_text == SOURCE
        translated = client.translate.translate(SOURCE, lang, script=scripts[lang])["translation"]
        assert translated == reference["translation"]
        assert normalize(translated) == reference["normalized_translation"]
        assert client.back_transcript == reference["back_transcript"]
        assert normalize(client.back_transcript) == reference["normalized_back_transcript"]
        assert reference["expected_cer"] == 0.0


def test_cer_matches_runtime_and_detects_imperfect_matches() -> None:
    imperfect = "four plus six equals nine"
    poor = "two plus two equals four"
    assert normalize("  Four,  plus five equals nine! ", caseless=True) == SOURCE
    assert character_error_rate(SOURCE, SOURCE) == runtime_cer(SOURCE, SOURCE) == 0.0
    assert character_error_rate(SOURCE, imperfect) == runtime_cer(SOURCE, imperfect)
    assert character_error_rate(SOURCE, poor) == runtime_cer(SOURCE, poor)
    assert round(character_error_rate(SOURCE, imperfect), 4) == 0.1154
    assert round(character_error_rate(SOURCE, poor), 4) == 0.4615


def test_gate_thresholds_and_missing_measurements() -> None:
    thresholds = GateThresholds(warn_above=0.1, fail_above=0.25)
    expected_by_cer = {
        0.0: "ok",
        0.1: "ok",
        0.1001: "warned",
        0.25: "warned",
        0.2501: "failed",
    }
    for cer, expected in expected_by_cer.items():
        assert status_for_cer(cer, thresholds) == expected
    with pytest.raises(ValueError):
        GateThresholds(warn_above=0.3, fail_above=0.2)
    with pytest.raises(ValueError):
        GateThresholds(warn_above=-0.1, fail_above=0.2)

    missing = evaluate_case({"id": "missing", "reference": None, "candidate": "x"}, thresholds)
    assert missing["status"] == "failed"
    assert missing["cer"] is None
    assert missing["reason"] == "missing_measurement"
    drift = evaluate_case(
        {"id": "drift", "reference": "abc", "candidate": "abc", "expected_cer": 0.5},
        thresholds,
    )
    assert drift["status"] == "failed"
    assert drift["reason"] == "expected_cer_mismatch"


def test_fixture_evaluation_is_green_and_detects_drift(golden: dict) -> None:
    summary = evaluate_fixture(golden, GateThresholds(**golden["thresholds"]))
    assert summary["status"] == "ok"
    assert summary["gate_status"] == "pass"
    assert summary["exit_code"] == 0
    assert summary["summary"] == {"ok": 5, "warned": 0, "failed": 0}
    assert all(case["cer"] == 0.0 for case in summary["cases"])

    warned = deepcopy(golden)
    warned["source"]["text"] = "four plus six equals nine"
    warned["source"]["expected_cer"] = 0.1154
    warned_summary = evaluate_fixture(warned, GateThresholds(**golden["thresholds"]))
    assert warned_summary["status"] == "warned"
    assert warned_summary["gate_status"] == "warn"
    assert warned_summary["exit_code"] == 2
    assert next(case for case in warned_summary["cases"] if case["id"] == "source.transcript")["cer"] == 0.1154

    failed = deepcopy(golden)
    failed["source"]["text"] = "two plus two equals four"
    failed["source"]["expected_cer"] = 0.4615
    failed_summary = evaluate_fixture(failed, GateThresholds(**golden["thresholds"]))
    assert failed_summary["status"] == "failed"
    assert failed_summary["gate_status"] == "fail"
    assert failed_summary["exit_code"] == 1


def test_self_test_entry_point_is_offline_and_green(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--self-test"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["self_test"] == "passed"
    assert payload["status"] == "ok"
    assert payload["exit_code"] == 0


def test_cli_prints_json_and_uses_warned_and_failed_exit_codes(
    tmp_path, golden: dict, capsys: pytest.CaptureFixture[str]
) -> None:
    warned = deepcopy(golden)
    warned["source"]["text"] = "four plus six equals nine"
    warned["source"]["expected_cer"] = 0.1154
    warned_path = tmp_path / "warned.json"
    warned_path.write_text(json.dumps(warned), encoding="utf-8")
    assert main(["--fixture", str(warned_path)]) == 2
    warned_payload = json.loads(capsys.readouterr().out)
    assert warned_payload["status"] == "warned"
    assert warned_payload["exit_code"] == 2

    failed = deepcopy(golden)
    failed["source"]["text"] = "two plus two equals four"
    failed["source"]["expected_cer"] = 0.4615
    failed_path = tmp_path / "failed.json"
    failed_path.write_text(json.dumps(failed), encoding="utf-8")
    assert main(["--fixture", str(failed_path)]) == 1
    failed_payload = json.loads(capsys.readouterr().out)
    assert failed_payload["status"] == "failed"
    assert failed_payload["exit_code"] == 1


def test_report_gates_align_with_harness_exit_contract(tmp_path, golden: dict) -> None:
    assert GATE_BY_STATUS == {"ok": "pass", "warned": "warn", "failed": "fail"}
    assert EXIT_BY_STATUS == {"ok": 0, "warned": 2, "failed": 1}
    for status, code in EXIT_BY_STATUS.items():
        assert exit_code_for_status(status) == code

    summary = evaluate_fixture(golden)
    report = _report(tmp_path / "perfect", golden, cer=0.0, cer_measured_segments=1, qa_mode="full")
    assert report["run"]["status"] == summary["status"] == "ok"
    assert report["quality_gates"]["content_fidelity"]["status"] == summary["gate_status"] == "pass"
    assert exit_code_for_status(report["run"]["status"]) == summary["exit_code"] == 0

    incomplete = deepcopy(golden)
    del incomplete["languages"][0]["back_transcript"]
    missing_summary = evaluate_fixture(incomplete)
    missing_report = _report(
        tmp_path / "missing", golden, cer=0.0, cer_measured_segments=0, qa_mode="full"
    )
    assert missing_summary["status"] == "failed"
    assert missing_report["run"]["status"] == "failed"
    assert missing_report["quality_gates"]["content_fidelity"]["status"] == GATE_BY_STATUS["failed"]
    assert exit_code_for_status(missing_report["run"]["status"]) == missing_summary["exit_code"] == 1

    warned_report = _report(
        tmp_path / "warned", golden, cer=0.0, cer_measured_segments=0, qa_mode="selective"
    )
    assert warned_report["run"]["status"] == "warned"
    assert warned_report["quality_gates"]["content_fidelity"]["status"] == GATE_BY_STATUS["warned"]
    assert exit_code_for_status(warned_report["run"]["status"]) == EXIT_BY_STATUS["warned"] == 2
