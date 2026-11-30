"""Stage DAG planning, dependency gating, and CPU/API profile dispatch."""

from __future__ import annotations

import json
import time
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
    TaskKind,
    Worker,
    build_stage_tasks,
    create_app,
)
from bodhan_dub.service.models import Job

AUTH = {"Authorization": "Bearer stage-key"}


@pytest.fixture
def staged_service(tmp_path):
    config = ServiceConfig(
        max_queue_depth=10,
        per_user_concurrency=4,
        daily_quota=100,
        temp_root=tmp_path / "tmp",
        temp_max_bytes=8 * 1024 * 1024,
    )
    objects = LocalObjectStore(tmp_path / "objects")
    objects.put("inputs/example.mp4", b"\x00\x00\x00\x18ftypmp42isom")
    store = LocalJobStore(tmp_path / "state")
    queue = LocalQueue(tmp_path / "queue", lease_s=30.0, max_attempts=2)
    auth = DevAuthProvider({"stage-key": AuthContext("alice", "tenant-a", "alice")})
    limiter = InMemoryRateLimiter(capacity=100, refill_per_s=10.0, daily_quota=100)
    deps = ServiceDeps(
        store=store, queue=queue, objects=objects, auth=auth,
        limiter=limiter, config=config,
    )
    return SimpleNamespace(
        config=config, objects=objects, store=store, queue=queue,
        client=TestClient(create_app(deps)),
    )


def _job(job_id: str = "job-stages") -> Job:
    now = time.time()
    return Job(
        id=job_id, tenant_id="tenant-a", user_id="alice", langs=["hi", "bn"],
        input_key="inputs/example.mp4", content_hash="c", config_hash="g",
        model_version="v1", created_at=now, updated_at=now,
    )


def _queued_tasks(queue):
    from bodhan_dub.service.models import Task
    return [
        Task.from_dict(json.loads(path.read_text(encoding="utf-8")))
        for path in queue.queued_dir.glob("*/*.json")
    ]


def test_build_stage_tasks_has_dependency_dag_and_profiles():
    tasks = build_stage_tasks(_job(), {}, now=100.0)
    by_kind = {task.kind: task for task in tasks}
    assert len(tasks) == 5
    assert by_kind[TaskKind.SOURCE_PREP].profile == "cpu"
    assert by_kind[TaskKind.SOURCE_PREP].depends_on == []
    assert by_kind[TaskKind.SOURCE_ASR].profile == "api"
    assert by_kind[TaskKind.SOURCE_ASR].depends_on == [by_kind[TaskKind.SOURCE_PREP].id]
    languages = [task for task in tasks if task.kind == TaskKind.LANGUAGE]
    assert {task.payload["lang"] for task in languages} == {"hi", "bn"}
    assert all(task.profile == "api" for task in languages)
    assert all(task.depends_on == [by_kind[TaskKind.SOURCE_ASR].id] for task in languages)
    assert by_kind[TaskKind.FINALIZE].profile == "cpu"
    assert set(by_kind[TaskKind.FINALIZE].depends_on) == {task.id for task in languages}


def test_api_creates_stage_tasks_when_opted_in(staged_service):
    response = staged_service.client.post("/api/jobs", json={
        "object_key": "inputs/example.mp4",
        "langs": ["hi"],
        "settings": {"execution_mode": "stages"},
    }, headers=AUTH)
    assert response.status_code == 201
    assert staged_service.queue.depth() == 4
    kinds = [task.kind for task in _queued_tasks(staged_service.queue)]
    assert TaskKind.PIPELINE not in kinds
    assert {TaskKind.SOURCE_PREP, TaskKind.SOURCE_ASR, TaskKind.LANGUAGE,
            TaskKind.FINALIZE}.issubset(set(kinds))


def test_worker_runs_dag_by_profile_without_crossing_dependencies(staged_service):
    response = staged_service.client.post("/api/jobs", json={
        "object_key": "inputs/example.mp4",
        "langs": ["hi", "bn"],
        "settings": {"execution_mode": "stages"},
    }, headers=AUTH)
    assert response.status_code == 201
    job_id = response.json()["id"]
    task_ids = {task.id for task in _queued_tasks(staged_service.queue)}
    assert len(task_ids) == 5

    def prep(ctx):
        assert ctx.task.kind == TaskKind.SOURCE_PREP
        return {
            "status": "partial", "stage": "source_prep",
            "metadata": {"stages": {"source_prep": {"prepared": True}}},
        }

    def asr(ctx):
        assert ctx.job.metadata["stages"]["source_prep"]["prepared"] is True
        return {
            "status": "partial", "stage": "source_asr",
            "metadata": {"stages": {"source_asr": {"source": True}}},
        }

    def language(ctx):
        lang = ctx.task.payload["lang"]
        assert ctx.job.metadata["stages"]["source_asr"]["source"] is True
        key = f"artifacts/{ctx.job.id}/{lang}/dummy.txt"
        ctx.objects.put(key, lang.encode("utf-8"))
        return {
            "status": "partial", "stage": f"language:{lang}",
            "artifacts": {f"{lang}/dummy.txt": key},
            "metadata": {"language_results": {lang: {"status": "ok"}}},
        }

    def finalize(ctx):
        assert set(ctx.job.metadata["language_results"]) == {"hi", "bn"}
        key = f"artifacts/{ctx.job.id}/report.json"
        ctx.objects.put(key, b"{}\n")
        return {
            "status": "succeeded", "stage": "finalize",
            "artifacts": {"report.json": key},
        }

    worker = Worker(
        staged_service.store, staged_service.queue, staged_service.objects,
        staged_service.config, handlers={
            "source_prep": prep, "source_asr": asr,
            "language": language, "finalize": finalize,
        },
    )

    def run_until(profile: str, predicate) -> None:
        deadline = time.time() + 3.0
        while time.time() < deadline:
            worker.run_once(profile=profile)
            if predicate(staged_service.store.get(job_id)):
                return
            time.sleep(0.01)
        pytest.fail(f"profile {profile} did not reach the expected stage")

    run_until("cpu", lambda job: "source_prep" in job.metadata.get("stages", {}))
    run_until("api", lambda job: len(job.metadata.get("language_results") or {}) == 2)
    run_until("cpu", lambda job: job.status in {
        JobStatus.SUCCEEDED, JobStatus.WARNED, JobStatus.FAILED,
    })
    job = staged_service.store.get(job_id)
    assert job.status == JobStatus.SUCCEEDED
    assert set(job.metadata["completed_tasks"]) == task_ids
    assert "report.json" in job.artifacts
    assert "hi/dummy.txt" in job.artifacts
    assert "bn/dummy.txt" in job.artifacts
