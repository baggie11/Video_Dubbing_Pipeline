"""Concurrency/backpressure and quality-under-load tests using local adapters only."""

from __future__ import annotations

import hashlib
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from bodhan_dub.service import (
    AuthContext,
    DevAuthProvider,
    InMemoryRateLimiter,
    JobStatus,
    LocalJobStore,
    LocalObjectStore,
    LocalQueue,
    ServiceConfig,
    ServiceDeps,
    Worker,
    create_app,
)

ALICE = {"Authorization": "Bearer key-alice"}
BOB = {"Authorization": "Bearer key-bob"}
INPUT_BYTES = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom"


@pytest.fixture
def load_service(tmp_path) -> SimpleNamespace:
    config = ServiceConfig(
        max_queue_depth=4,
        per_user_concurrency=2,
        daily_quota=100,
        temp_root=tmp_path / "tmp",
        temp_max_bytes=1024 * 1024,
        download_url_ttl_s=120,
        lease_s=30.0,
    )
    objects = LocalObjectStore(tmp_path / "objects")
    objects.put("inputs/example.mp4", INPUT_BYTES)
    store = LocalJobStore(tmp_path / "state")
    queue = LocalQueue(tmp_path / "queue", lease_s=30.0, max_attempts=2)
    auth = DevAuthProvider({
        "key-alice": AuthContext("alice", "tenant-a", "alice"),
        "key-bob": AuthContext("bob", "tenant-b", "bob"),
    })
    limiter = InMemoryRateLimiter(capacity=20, refill_per_s=0.0, daily_quota=100)
    deps = ServiceDeps(
        store=store, queue=queue, objects=objects, auth=auth,
        limiter=limiter, config=config,
    )
    return SimpleNamespace(
        config=config, objects=objects, store=store, queue=queue,
        limiter=limiter, deps=deps, client=TestClient(create_app(deps)),
        tmp_path=tmp_path,
    )


def _post(
    service: SimpleNamespace,
    content_hash: str,
    *,
    headers: dict[str, str],
    langs: list[str] | None = None,
):
    payload = {
        "object_key": "inputs/example.mp4",
        "langs": langs or ["hi", "ta"],
        "content_hash": content_hash,
        "config_hash": f"config-{content_hash}",
        "model_version": "v1",
        "settings": {},
    }
    return service.client.post("/api/jobs", json=payload, headers=headers)


def _report_bytes(job) -> bytes:
    digest = f"{job.tenant_id}|{job.content_hash}|{job.id}|report".encode("utf-8")
    return hashlib.sha256(digest).digest()


def _language_bytes(job, lang: str) -> bytes:
    digest = f"{lang}|{job.content_hash}|{job.id}".encode("utf-8")
    return hashlib.sha256(digest).digest()


def _quality_handler(ctx) -> dict:
    if ctx.job.content_hash == "load-fail":
        raise ValueError("simulated load failure")
    report_key = f"artifacts/{ctx.job.id}/report.json"
    ctx.objects.put(report_key, _report_bytes(ctx.job))
    artifacts = {"report.json": report_key}
    for lang in ctx.job.langs:
        name = f"audio.{lang}.bin"
        key = f"artifacts/{ctx.job.id}/{name}"
        ctx.objects.put(key, _language_bytes(ctx.job, lang))
        artifacts[name] = key
    return {
        "artifacts": artifacts,
        "stage": "finalize",
        "metadata": {"quality": {"cer": 0.0, "gates": {"content_fidelity": "pass"}}},
    }


def _drain(service: SimpleNamespace, *, limit: int = 24) -> int:
    worker = Worker(
        service.store, service.queue, service.objects, service.config,
        handlers={"pipeline": _quality_handler}, max_attempts=2,
    )
    processed = 0
    for _ in range(limit):
        if worker.run_once() == 0:
            break
        processed += 1
    return processed


def _assert_tenant_isolation(
    service: SimpleNamespace, job, owner_headers: dict[str, str], other_headers: dict[str, str]
) -> None:
    assert service.client.get(f"/api/jobs/{job.id}", headers=owner_headers).status_code == 200
    assert service.client.get(f"/api/jobs/{job.id}", headers=other_headers).status_code == 404
    assert service.client.get(
        f"/api/jobs/{job.id}/downloads", headers=other_headers
    ).status_code == 404
    listed = service.client.get("/api/jobs", headers=other_headers).json()["jobs"]
    assert job.id not in {item["id"] for item in listed}


def _assert_artifact_integrity(
    service: SimpleNamespace, job, headers: dict[str, str]
) -> None:
    assert job.status == JobStatus.SUCCEEDED
    assert job.metadata["quality"]["gates"]["content_fidelity"] == "pass"
    assert job.artifacts["report.json"] == f"artifacts/{job.id}/report.json"
    assert service.objects.get(job.artifacts["report.json"]) == _report_bytes(job)
    for lang in job.langs:
        name = f"audio.{lang}.bin"
        key = job.artifacts[name]
        assert key == f"artifacts/{job.id}/{name}"
        assert service.objects.get(key) == _language_bytes(job, lang)
    downloads = service.client.get(f"/api/jobs/{job.id}/downloads", headers=headers).json()
    assert {item["name"] for item in downloads["downloads"]} == set(job.artifacts)
    assert all(
        item["key"] == job.artifacts[item["name"]]
        and item["url"].startswith("local://download/")
        for item in downloads["downloads"]
    )


def test_queue_backpressure_under_concurrent_submissions_keeps_quality(
    load_service: SimpleNamespace,
) -> None:
    # Fill the queue deterministically before the concurrent burst so the
    # expected 429 count does not depend on request interleaving.
    prefilled = [
        _post(
            load_service,
            f"queued-{index}",
            headers=ALICE if index % 2 == 0 else BOB,
        )
        for index in range(load_service.config.max_queue_depth)
    ]
    assert all(response.status_code == 201 for response in prefilled)
    assert load_service.queue.depth() == 4

    with ThreadPoolExecutor(max_workers=4) as pool:
        responses = list(pool.map(
            lambda index: _post(
                load_service,
                f"burst-{index}",
                headers=ALICE if index % 2 == 0 else BOB,
            ),
            range(12),
        ))
    assert all(response.status_code == 429 for response in responses)
    assert all(int(response.headers["Retry-After"]) >= 1 for response in responses)
    assert load_service.queue.depth() == 4

    assert _drain(load_service) == 4
    assert load_service.queue.depth() == 0
    assert load_service.queue.dlq_depth() == 0
    for response in prefilled:
        job = load_service.store.get(response.json()["id"])
        assert job is not None
        owner_headers, other_headers = (
            (ALICE, BOB) if job.tenant_id == "tenant-a" else (BOB, ALICE)
        )
        assert job.tenant_id in {"tenant-a", "tenant-b"}
        _assert_tenant_isolation(load_service, job, owner_headers, other_headers)
        _assert_artifact_integrity(load_service, job, owner_headers)


def test_low_per_user_rate_limit_is_isolated_and_returns_retry_after(
    load_service: SimpleNamespace,
) -> None:
    limiter = InMemoryRateLimiter(capacity=2, refill_per_s=0.0, daily_quota=100)
    load_service.limiter = limiter
    load_service.deps.limiter = limiter

    with ThreadPoolExecutor(max_workers=4) as pool:
        responses = list(pool.map(
            lambda index: _post(load_service, f"rate-{index}", headers=ALICE),
            range(8),
        ))
    assert sum(response.status_code == 201 for response in responses) == 2
    limited = [response for response in responses if response.status_code == 429]
    assert len(limited) == 6
    assert all(int(response.headers["Retry-After"]) >= 1 for response in limited)
    assert load_service.queue.depth() == 2

    bob = _post(load_service, "rate-bob", headers=BOB)
    assert bob.status_code == 201
    assert load_service.store.get(bob.json()["id"]).tenant_id == "tenant-b"


def test_failing_handler_retries_then_dead_letters_without_crossing_tenants(
    load_service: SimpleNamespace,
) -> None:
    failed_response = _post(load_service, "load-fail", headers=ALICE)
    ok_response = _post(load_service, "load-ok", headers=BOB)
    assert failed_response.status_code == 201
    assert ok_response.status_code == 201

    assert _drain(load_service) == 3  # two attempts for the failure, one success
    assert load_service.queue.depth() == 0
    assert load_service.queue.dlq_depth() == 1

    failed = load_service.store.get(failed_response.json()["id"])
    assert failed is not None
    assert failed.status == JobStatus.FAILED
    assert "simulated load failure" in (failed.error or "")
    failed_events = [
        event for event in load_service.store.events(failed.id) if event.type == "task_failed"
    ]
    assert [event.data["attempt"] for event in failed_events] == [1, 2]
    _assert_tenant_isolation(load_service, failed, ALICE, BOB)

    succeeded = load_service.store.get(ok_response.json()["id"])
    assert succeeded is not None
    _assert_tenant_isolation(load_service, succeeded, BOB, ALICE)
    _assert_artifact_integrity(load_service, succeeded, BOB)
