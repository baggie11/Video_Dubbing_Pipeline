import bodhan_dub.state as state_module
from bodhan_dub.state import JobState


def test_save_retries_transient_windows_replace_lock(monkeypatch, tmp_path):
    real_replace = state_module.os.replace
    calls = []

    def flaky_replace(src, dst):
        calls.append((src, dst))
        if len(calls) == 1:
            raise PermissionError("destination temporarily locked")
        return real_replace(src, dst)

    monkeypatch.setattr(state_module.os, "replace", flaky_replace)
    monkeypatch.setattr(state_module.time, "sleep", lambda _: None)

    state = JobState(tmp_path, "job-1", ["ta"], ["s1"])
    state.set("ta", "s1", "TRANSLATED", translation="ok")

    # init save fails once and retries, then set() saves again
    assert len(calls) == 3
    assert state.stage("ta", "s1") == "TRANSLATED"
    assert JobState(tmp_path, "job-1", ["ta"], ["s1"], resume=True).get("ta", "s1")["translation"] == "ok"
