"""Quality gates are measured, aggregated, and mapped to the CLI contract."""

from __future__ import annotations

from types import SimpleNamespace

from bodhan_dub.__main__ import exit_code_for_status
from bodhan_dub.config import Settings
from bodhan_dub.report import Report
from conftest import make_test_video


def _stats() -> SimpleNamespace:
    return SimpleNamespace(
        as_dict=lambda: {"audio_seconds": 1.0, "translated_tokens": 10, "tts_chars": 10}
    )


def _clients() -> SimpleNamespace:
    stats = _stats()
    return SimpleNamespace(
        transcribe=SimpleNamespace(stats=stats),
        translate=SimpleNamespace(stats=stats),
        speak=SimpleNamespace(stats=stats),
    )


def _run(tmp_path, *, elapsed_s: float = 1.0, qa_mode: str = "full", **overrides):
    settings = Settings(
        input=make_test_video(tmp_path / "input.mp4"),
        langs=["hi"],
        out=tmp_path / "out",
        work_dir=tmp_path / "work",
        cache_dir=tmp_path / "cache",
        use_llm=False,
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
        "cer_measured_segments": 1,
        "mean_cer": 0.1,
        "per_segment_cer": {"c001_s01": 0.1},
        "qa_calls": 1,
        "qa_skipped": 0,
        "output_duration_s": 3.0,
        "stream_alignment": {"duration_delta_ms": 0, "start_delta_ms": 0},
        "measured_lufs": -16.0,
        "avg_segment_processing_s": 0.5,
        "qa_failed": 0,
    }
    payload.update(overrides)
    report = Report(settings)
    report.set_input({"duration": 3.0})
    report.add_language("hi", payload)
    return report.finish(settings, _clients(), elapsed_s)


def test_all_gates_pass_is_ok(tmp_path) -> None:
    result = _run(tmp_path)
    assert result["output_version"] == 2
    assert result["run"]["status"] == "ok"
    assert result["run"]["quality_gate_summary"] == {"pass": 7, "warn": 0, "fail": 0}
    assert all(gate["status"] == "pass" for gate in result["quality_gates"].values())
    assert set(next(iter(result["quality_gates"].values()))) >= {
        "status", "target", "observed", "evidence", "scope",
    }


def test_failed_gate_blocks_success(tmp_path) -> None:
    result = _run(
        tmp_path,
        skipped_segments=1,
        dubbed_segments=0,
        sync_measured_segments=0,
        cer_measured_segments=0,
    )
    assert result["run"]["status"] == "failed"
    assert result["quality_gates"]["coverage"]["status"] == "fail"
    assert result["quality_gates"]["segment_sync_ms"]["status"] == "fail"
    assert result["run"]["quality_gate_summary"]["fail"] >= 2


def test_explicit_degradation_is_warned_not_ok(tmp_path) -> None:
    result = _run(tmp_path, qa_mode="selective", cer_measured_segments=0, qa_skipped=1)
    assert result["run"]["status"] == "warned"
    assert result["quality_gates"]["content_fidelity"]["status"] == "warn"
    assert result["degradation"]["explicit"] is True
    assert result["degradation"]["reasons"][0]["name"] == "qa_mode"


def test_missing_sync_measurement_is_a_hard_failure(tmp_path) -> None:
    result = _run(tmp_path, sync_measured_segments=0)
    assert result["quality_gates"]["segment_sync_ms"]["status"] == "fail"
    assert result["run"]["status"] == "failed"


def test_runtime_overrun_is_warned_with_floor_for_small_inputs(tmp_path) -> None:
    result = _run(tmp_path, elapsed_s=301.0)
    assert result["quality_targets"]["runtime"]["budget_s"] == 300.0
    assert result["quality_gates"]["runtime"]["status"] == "warn"
    assert result["run"]["status"] == "warned"


def test_cli_exit_codes_follow_status() -> None:
    assert exit_code_for_status("ok") == 0
    assert exit_code_for_status("warned") == 2
    assert exit_code_for_status("failed") == 1
    assert exit_code_for_status("unexpected") == 1
