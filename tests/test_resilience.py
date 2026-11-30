import logging
import threading
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime

import pytest
import requests

from bodhan_dub.clients import (
    BaseClient,
    BodhanError,
    CircuitBreaker,
    Clients,
    TokenBucket,
)
from bodhan_dub.config import Settings


def make_settings(tmp_path, **overrides):
    return Settings(
        input="sample.mp4",
        langs=["hi"],
        out=tmp_path / "out",
        cache_dir=tmp_path / "cache",
        use_llm=False,
        **overrides,
    )


class Response:
    def __init__(self, status, headers=None, payload=None):
        self.status_code = status
        self.ok = status < 400
        self.headers = headers or {}
        self.text = "denied" if not self.ok else "ok"
        self.content = b"body"
        self.payload = payload if payload is not None else {
            "error": {"code": "unauthorized", "message": "bad key"}
        }

    def json(self):
        return self.payload


def test_token_bucket_refills_and_rejects():
    now = [0.0]
    slept = []
    bucket = TokenBucket(2, 1.0, clock=lambda: now[0], sleep=slept.append)

    assert bucket.acquire(blocking=False)
    assert bucket.acquire(blocking=False)
    assert not bucket.acquire(blocking=False)

    now[0] = 1.0
    assert bucket.acquire(blocking=False)
    assert not bucket.acquire(blocking=False)

    now[0] = 3.0
    assert bucket.acquire(blocking=False)
    assert bucket.acquire(blocking=False)


def test_token_bucket_blocks_until_refill_and_honours_timeout():
    now = [0.0]
    slept = []

    def advance(seconds):
        slept.append(seconds)
        now[0] += seconds

    bucket = TokenBucket(1, 2.0, clock=lambda: now[0], sleep=advance)
    assert bucket.acquire(blocking=False)
    assert bucket.acquire(blocking=True, timeout=1.0)
    assert slept

    slow = TokenBucket(1, 0.5, clock=lambda: 0.0, sleep=lambda _: None)
    assert slow.acquire(blocking=False)
    assert not slow.acquire(blocking=True, timeout=0.1)


def test_token_bucket_is_thread_safe():
    bucket = TokenBucket(1, 0.0)
    barrier = threading.Barrier(8)
    results = []

    def worker():
        barrier.wait()
        results.append(bucket.acquire(blocking=False))

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sum(results) == 1


def test_circuit_breaker_opens_rejects_half_opens_and_closes():
    now = [0.0]
    breaker = CircuitBreaker(2, 1.0, 1, clock=lambda: now[0])

    assert breaker.allow()
    breaker.record_failure()
    assert breaker.allow()
    breaker.record_failure()
    assert breaker.state == "open"
    assert not breaker.allow()

    now[0] = 1.0
    assert breaker.allow()
    assert breaker.state == "half_open"
    assert not breaker.allow()  # one probe allowed at a time
    breaker.record_success()
    assert breaker.state == "closed"
    assert breaker.allow()


def test_circuit_breaker_reopens_on_half_open_failure():
    now = [0.0]
    breaker = CircuitBreaker(1, 1.0, 1, clock=lambda: now[0])
    breaker.allow()
    breaker.record_failure()
    assert breaker.state == "open"

    now[0] = 1.0
    assert breaker.allow()
    breaker.record_failure()
    assert breaker.state == "open"


def test_401_is_terminal_and_not_retried(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(
        requests, "request", lambda *a, **k: (calls.append(a), Response(401))[1]
    )
    client = BaseClient(
        make_settings(tmp_path), logging.getLogger("t"), threading.BoundedSemaphore(1)
    )
    with pytest.raises(BodhanError) as exc:
        client._request(
            "POST", "https://example.invalid", attempts=3,
            headers={"Authorization": "Bearer bad"},
        )
    assert exc.value.status == 401
    assert len(calls) == 1
    assert client.breaker.state == "closed"


def test_429_http_date_retry_after_is_honoured_outside_bulkhead(tmp_path, monkeypatch):
    retry_after = format_datetime(
        datetime.now(timezone.utc) + timedelta(seconds=5), usegmt=True
    )
    responses = [Response(429, {"Retry-After": retry_after}), Response(200, {})]
    monkeypatch.setattr(requests, "request", lambda *a, **k: responses.pop(0))

    client = BaseClient(
        make_settings(tmp_path), logging.getLogger("t"), threading.BoundedSemaphore(1)
    )
    slept = []

    def fake_sleep(delay):
        # A retry sleep must never happen while a bulkhead slot is held.
        assert client.semaphore.acquire(blocking=False)
        client.semaphore.release()
        slept.append(delay)

    monkeypatch.setattr("bodhan_dub.clients.time.sleep", fake_sleep)
    response = client._request(
        "POST", "https://example.invalid", attempts=2,
        headers={"Authorization": "Bearer key"},
    )

    assert response.ok
    assert len(slept) == 1
    assert slept[0] >= 4.0  # HTTP-date delay wins over exponential backoff
    assert client.stats.retries == 1
    assert client.breaker.state == "closed"  # a success closes the breaker


def test_per_api_bulkheads_are_independent(tmp_path):
    settings = make_settings(tmp_path, max_workers=1)
    clients = Clients(settings, logging.getLogger("t"))

    assert clients.transcribe.semaphore is not clients.translate.semaphore
    assert clients.translate.semaphore is not clients.speak.semaphore
    assert clients.breakers[clients.transcribe.api_name] is clients.transcribe.breaker

    held = clients.transcribe.semaphore
    assert held.acquire(blocking=False)
    assert not held.acquire(blocking=False)
    # Exhausting one API's bulkhead does not stall the other APIs.
    assert clients.translate.semaphore.acquire(blocking=False)
    assert clients.speak.semaphore.acquire(blocking=False)
    held.release()
