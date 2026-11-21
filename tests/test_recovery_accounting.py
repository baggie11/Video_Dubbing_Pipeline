import requests

from bodhan_dub.accounting import QA_ASR, TTS, TRANSLATION, CostLedger, estimate_cost
from bodhan_dub.clients import BodhanError, BaseClient
from bodhan_dub.retries import is_retryable, stage_retry
from bodhan_dub.state import JobState


def test_stage_retry_only_retries_retryable_errors():
    calls = []

    def flaky(attempt):
        calls.append(attempt)
        if attempt == 1:
            raise BodhanError(429, "rate_limited", "slow down")
        return "ok"

    ledger = CostLedger("job1")
    assert stage_retry(
        TRANSLATION, flaky, attempts=2, base_delay_s=0, max_delay_s=0, ledger=ledger,
    ) == "ok"
    assert calls == [1, 2]
    summary = ledger.summary()
    assert summary["totals"]["retries"] == 0  # no provider request on stage-level failure event
    assert any(not event["success"] for event in summary["events"])

    calls.clear()
    try:
        stage_retry(
            TTS,
            lambda attempt: (_ for _ in ()).throw(BodhanError(400, "bad_request", "no")),
            attempts=3, base_delay_s=0, max_delay_s=0,
        )
    except Exception:
        pass
    assert calls == []


def test_job_state_resumes_from_last_stage(tmp_path):
    state = JobState(tmp_path, "job1", ["hi"], ["c001_s01"])
    state.set("hi", "c001_s01", "TRANSLATED", translation="नमस्ते")
    state.set("hi", "c001_s01", "SYNTHESIZED", fitted="hi/.work/c001_s01_fit.wav")

    resumed = JobState(tmp_path, "job1", ["hi"], ["c001_s01"], resume=True)
    assert resumed.stage("hi", "c001_s01") == "SYNTHESIZED"
    assert resumed.reached("hi", "c001_s01", "TRANSLATED")
    assert not resumed.reached("hi", "c001_s01", "COMPLETED")
    assert resumed.get("hi", "c001_s01")["translation"] == "नमस्ते"


def test_cost_estimation_and_ledger_totals():
    ledger = CostLedger("job2")
    ledger.record(operation=TRANSLATION, provider_request=True, billable=True,
                  translated_tokens=1000, cost_inr=estimate_cost(TRANSLATION, tokens=1000))
    ledger.record(operation=QA_ASR, provider_request=True, billable=True,
                  input_seconds=60, cost_inr=estimate_cost(QA_ASR, audio_seconds=60))
    ledger.record(operation=TTS, cache_hit=True, provider_request=False, billable=False, cost_inr=0)
    summary = ledger.summary()
    assert summary["totals"]["provider_requests"] == 2
    assert summary["totals"]["cache_hits"] == 1
    assert abs(summary["totals"]["cost_inr"] - 0.12) < 1e-6


def test_rate_limit_response_is_retried_and_honours_retry_after(monkeypatch):
    import logging
    import threading

    class Response:
        def __init__(self, status, headers=None):
            self.status_code = status
            self.ok = status < 400
            self.text = ""
            self.content = b"ok"
            self.headers = headers or {}

        def json(self):
            return {"error": {"code": "rate_limited", "message": "slow"}} if not self.ok else {}

    responses = [Response(429, {"Retry-After": "0"}), Response(200)]
    monkeypatch.setattr(requests, "request", lambda *a, **k: responses.pop(0))
    monkeypatch.setattr("bodhan_dub.clients.time.sleep", lambda _: None)

    class Settings:
        max_translate_retries = 2
        cache_dir = None

    client = BaseClient(Settings(), logging.getLogger("t"), threading.BoundedSemaphore(1))
    response = client._request("POST", "https://example.invalid", attempts=2)
    assert response.ok
    assert client.stats.calls == 1
    assert client.stats.retries == 1
    assert is_retryable(BodhanError(429, "rate_limited", "x"))
    assert not is_retryable(BodhanError(400, "bad_request", "x"))
