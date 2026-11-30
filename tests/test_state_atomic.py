import json
import threading

import pytest

import bodhan_dub.state as state_module
from bodhan_dub.state import JobState


def _state_path(tmp_path, job_id="job-1"):
    return tmp_path / ".state" / f"{job_id}.json"


def test_all_replace_failures_keep_original_parseable(monkeypatch, tmp_path):
    state = JobState(tmp_path, "job-1", ["hi"], ["s1"])
    state.set("hi", "s1", "TRANSLATED", translation="keep me")
    path = _state_path(tmp_path)
    before = json.loads(path.read_text(encoding="utf-8"))

    def always_fail(_src, _dst):
        raise PermissionError("destination locked")

    monkeypatch.setattr(state_module.os, "replace", always_fail)
    monkeypatch.setattr(state_module.time, "sleep", lambda _: None)

    with pytest.raises(PermissionError):
        state.set("hi", "s1", "COMPLETED")

    assert json.loads(path.read_text(encoding="utf-8")) == before
    assert not path.with_suffix(".lock").exists()


def test_different_fingerprint_starts_fresh_and_legacy_fingerprint_is_written(tmp_path):
    first = JobState(tmp_path, "fp-job", ["hi"], ["s1"], fingerprint="v1")
    first.set("hi", "s1", "TRANSLATED", translation="stale")

    second = JobState(
        tmp_path, "fp-job", ["hi"], ["s1"], resume=True, fingerprint="v2"
    )
    assert second.stage("hi", "s1") == "PENDING"
    assert second.get("hi", "s1").get("translation") is None
    assert second.data["fingerprint"] == "v2"

    path = _state_path(tmp_path, "fp-job")
    legacy = json.loads(path.read_text(encoding="utf-8"))
    legacy.pop("fingerprint")
    legacy["languages"]["hi"]["segments"]["s1"]["stage"] = "VALIDATED"
    path.write_text(json.dumps(legacy), encoding="utf-8")

    resumed = JobState(
        tmp_path, "fp-job", ["hi"], ["s1"], resume=True, fingerprint="v3"
    )
    assert resumed.stage("hi", "s1") == "VALIDATED"
    assert resumed.data["fingerprint"] == "v3"


def test_get_and_get_all_return_deep_copies(tmp_path):
    state = JobState(tmp_path, "deep", ["hi"], ["s1"])
    state.set("hi", "s1", "TRANSLATED", translation="original", notes=["a"])

    record = state.get("hi", "s1")
    record["translation"] = "mutated"
    record["notes"].append("b")

    assert state.get("hi", "s1")["translation"] == "original"
    assert state.get("hi", "s1")["notes"] == ["a"]

    everything = state.get_all()
    everything["hi"]["s1"]["translation"] = "mutated again"
    assert state.get("hi", "s1")["translation"] == "original"
    assert state.get_all("hi")["s1"]["translation"] == "original"


def test_job_status_transitions_are_validated(tmp_path):
    state = JobState(tmp_path, "status", ["hi"], ["s1"])
    assert state.job_status() == "QUEUED"
    assert state.can_transition("RUNNING")
    assert not state.can_transition("QUEUED", "SUCCEEDED")

    state.set_job_status("RUNNING")
    assert state.job_status() == "RUNNING"
    assert state.can_transition("RUNNING", "SUCCEEDED")
    assert not state.can_transition("RUNNING", "QUEUED")

    with pytest.raises(ValueError):
        state.set_job_status("QUEUED")

    state.set_job_status("SUCCEEDED")
    assert state.job_status() == "SUCCEEDED"
    assert json.loads(_state_path(tmp_path, "status").read_text(encoding="utf-8"))[
        "job"
    ]["status"] == "SUCCEEDED"

    with pytest.raises(ValueError):
        state.set_job_status("RUNNING")
    assert state.job_status() == "SUCCEEDED"


def test_concurrent_instances_leave_parseable_final_json(tmp_path):
    first = JobState(tmp_path, "race", ["hi"], ["s1", "s2"])
    second = JobState(tmp_path, "race", ["hi"], ["s1", "s2"], resume=True)

    def update(state, segment_id, field, value):
        for index in range(20):
            state.set("hi", segment_id, "TRANSLATED", **{field: f"{value}-{index}"})

    threads = [
        threading.Thread(target=update, args=(first, "s1", "translation", "one")),
        threading.Thread(target=update, args=(second, "s2", "source_text", "two")),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
        assert not thread.is_alive()

    path = _state_path(tmp_path, "race")
    stored = json.loads(path.read_text(encoding="utf-8"))
    segments = stored["languages"]["hi"]["segments"]
    assert segments["s1"]["translation"] == "one-19"
    assert segments["s2"]["source_text"] == "two-19"
    assert not path.with_suffix(".lock").exists()
    assert list(path.parent.glob("*.tmp-*")) == []


def test_schema_v2_state_is_readable_and_upgraded(tmp_path):
    path = _state_path(tmp_path, "legacy")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({
            "schema_version": 2,
            "job_id": "legacy",
            "languages": {
                "hi": {"segments": {"s1": {"stage": "TRANSLATED", "translation": "old"}}}
            },
        }),
        encoding="utf-8",
    )

    state = JobState(tmp_path, "legacy", ["hi"], ["s1"], resume=True)

    assert state.stage("hi", "s1") == "TRANSLATED"
    assert state.state_version == 3
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert stored["schema_version"] == 3
    assert stored["state_version"] == 3
