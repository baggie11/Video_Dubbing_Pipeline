"""Service-layer tests using local adapters only (no network, no provider SDK)."""

from __future__ import annotations

import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from bodhan_dub.service import (
    AuthContext,
    DevAuthProvider,
    InMemoryRateLimiter,
    InvalidObjectKeyError,
    JobStatus,
    LocalJobStore,
    LocalObjectStore,
    LocalQueue,
    ServiceConfig,
    ServiceDeps,
    Worker,
    create_app,
)

AUTH = {"Authorization": "Bearer key-alice"}


@pytest.fixture
def service(tmp_path):
    config = ServiceConfig(
        max_queue_depth=5,
        per_user_concurrency=2,
        daily_quota=50,
        temp_root=tmp_path / "tmp",
        temp_max_bytes=5 * 1024 * 1024,
        download_url_ttl_s=120,
    )
    objects = LocalObjectStore(tmp_path / "objects")
    objects.put("inputs/example.mp4", b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom")
    store = LocalJobStore(tmp_path / "state")
    queue = LocalQueue(tmp_path / "queue", lease_s=30.0, max_attempts=2)
    auth = DevAuthProvider({
        "key-alice": AuthContext("alice", "tenant-a", "alice"),
        "key-bob": AuthContext("bob", "tenant-b", "bob"),
    })
    limiter = InMemoryRateLimiter(capacity=50, refill_per_s=1.0, daily_quota=50)
    deps = ServiceDeps(
        store=store, queue=queue, objects=objects, auth=auth,
        limiter=limiter, config=config,
    )
    return SimpleNamespace(
        config=config, objects=objects, store=store, queue=queue,
        limiter=limiter, client=TestClient(create_app(deps)), tmp_path=tmp_path,
    )


def post_job(service, **overrides):
    payload = {
        "object_key": "inputs/example.mp4",
        "langs": ["hi"],
        "content_hash": "content-default",
        "config_hash": "config-default",
        "model_version": "v1",
        "settings": {},
    }
    payload.update(overrides)
    return service.client.post("/api/jobs", json=payload, headers=AUTH)


def worker_for(service, handler, *, max_attempts=2):
    return Worker(
        service.store, service.queue, service.objects, service.config,
        handlers={"pipeline": handler}, max_attempts=max_attempts,
    )


def test_create_job_transition_and_signed_downloads(service):
    created = post_job(service, content_hash="create-job")
    assert created.status_code == 201
    job_id = created.json()["id"]
    assert created.json()["status"] == "queued"
    assert created.json()["queue_position"] == 1

    def handler(ctx):
        key = f"artifacts/{ctx.job.id}/video.hi.mp4"
        ctx.objects.put(key, b"rendered-video")
        return {"artifacts": {"video.hi.mp4": key}, "stage": "finalize"}

    worker = worker_for(service, handler)
    assert worker.run_once() == 1

    status = service.client.get(f"/api/jobs/{job_id}", headers=AUTH).json()
    assert status["status"] == "succeeded"
    assert status["artifacts"]["video.hi.mp4"] == f"artifacts/{job_id}/video.hi.mp4"

    downloads = service.client.get(f"/api/jobs/{job_id}/downloads", headers=AUTH).json()
    assert len(downloads["downloads"]) == 1
    signed = downloads["downloads"][0]
    assert signed["key"] == f"artifacts/{job_id}/video.hi.mp4"
    assert signed["url"].startswith("local://download/")
    assert signed["expires_in"] <= service.config.download_url_ttl_s

    events = service.client.get(f"/api/jobs/{job_id}/events", headers=AUTH).json()["events"]
    seen = {event["message"] for event in events}
    assert {"job created", "job queued", "running", "succeeded"}.issubset(seen)


def test_duplicate_content_config_model_reuses_job(service):
    first = post_job(service, content_hash="same-content", config_hash="same-config")
    second = post_job(service, content_hash="same-content", config_hash="same-config")
    assert first.status_code == 201
    assert second.status_code == 200
    assert first.json()["id"] == second.json()["id"]
    assert service.queue.depth() == 1


def test_queue_depth_oldest_age_and_429_at_limit(service):
    service.config.max_queue_depth = 2
    assert post_job(service, content_hash="q1").status_code == 201
    time.sleep(0.01)
    assert post_job(service, content_hash="q2").status_code == 201
    limited = post_job(service, content_hash="q3")
    assert limited.status_code == 429
    assert "Retry-After" in limited.headers
    assert service.queue.depth() == 2
    assert service.queue.oldest_age() > 0


def test_cancellation_moves_job_to_cancelled_and_skips_handler(service):
    job_id = post_job(service, content_hash="cancel-me").json()["id"]
    calls = []

    def handler(ctx):
        calls.append(ctx.job.id)

    worker = worker_for(service, handler)
    cancelled = service.client.post(f"/api/jobs/{job_id}/cancel", headers=AUTH)
    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == "cancelled"
    assert cancelled.json()["cancellation_requested"] is True

    assert worker.run_once() == 1
    assert calls == []
    assert service.queue.depth() == 0
    assert service.store.get(job_id).status == JobStatus.CANCELLED


def test_dlq_after_max_attempts(service):
    job_id = post_job(service, content_hash="dlq-job").json()["id"]

    def handler(ctx):
        raise ValueError("boom")

    worker = worker_for(service, handler, max_attempts=2)
    assert worker.run_once() == 1
    assert service.store.get(job_id).status == JobStatus.RUNNING
    assert service.queue.dlq_depth() == 0

    assert worker.run_once() == 1
    assert service.queue.dlq_depth() == 1
    failed = service.store.get(job_id)
    assert failed.status == JobStatus.FAILED
    assert "boom" in (failed.error or "")


def test_system_exit_is_retried_without_duplicate_outputs(service):
    job_id = post_job(service, content_hash="kill-job").json()["id"]
    artifact_key = f"artifacts/{job_id}/final.txt"
    calls = []

    def handler(ctx):
        calls.append(1)
        if len(calls) == 1:
            raise SystemExit("simulated kill")
        ctx.objects.put(artifact_key, b"final-output")
        return {"artifacts": {"final.txt": artifact_key}}

    worker = worker_for(service, handler, max_attempts=2)
    worker.run_once()
    assert service.store.get(job_id).status == JobStatus.RUNNING

    duplicate = post_job(service, content_hash="kill-job")
    assert duplicate.status_code == 200
    assert duplicate.json()["id"] == job_id
    assert service.queue.depth() == 1

    worker.run_once()
    assert service.store.get(job_id).status == JobStatus.SUCCEEDED
    assert len(calls) == 2
    artifact_dir = service.objects.root / "artifacts" / job_id
    assert len(list(artifact_dir.glob("*"))) == 1
    assert service.store.get(job_id).artifacts == {"final.txt": artifact_key}


def test_auth_401_and_per_user_rate_limit(service):
    response = service.client.post("/api/jobs", json={"object_key": "x"})
    assert response.status_code == 401

    service.client.app.state.deps.limiter = InMemoryRateLimiter(
        capacity=1, refill_per_s=0.0
    )
    assert post_job(service, content_hash="limit-1").status_code == 201
    limited = post_job(service, content_hash="limit-2")
    assert limited.status_code == 429
    assert int(limited.headers["Retry-After"]) >= 1


def test_object_key_path_traversal_is_rejected(service):
    upload = service.client.post(
        "/api/uploads", json={"key": "../etc/passwd"}, headers=AUTH
    )
    assert upload.status_code == 400

    created = post_job(service, object_key="../../etc/passwd")
    assert created.status_code == 400

    with pytest.raises(InvalidObjectKeyError):
        service.objects.put("../escape.bin", b"nope")
