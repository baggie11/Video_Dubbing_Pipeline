"""Offline conformance tests for the small-deployment adapters."""

from __future__ import annotations

import sqlite3
import time
from typing import Any

import pytest

from bodhan_dub.service.models import Job, JobStatus, Task, TaskStatus
from bodhan_dub.service.postgres import (
    PostgresJobStore,
    PostgresRateLimiter,
    PostgresTaskClock,
)
from bodhan_dub.service.rabbitmq import DLX, EXCHANGE, RabbitMQJobQueue
from bodhan_dub.service.small import parse_api_keys


@pytest.fixture
def sqlite_factory(tmp_path: Any) -> Any:
    path = tmp_path / "service.sqlite3"

    def factory() -> sqlite3.Connection:
        return sqlite3.connect(path, check_same_thread=False, timeout=5)

    return factory


def test_postgres_job_store_conformance(sqlite_factory: Any) -> None:
    store = PostgresJobStore(connection_factory=sqlite_factory, paramstyle="qmark")
    created = store.create(Job(id="job-1", user_id="alice"))
    assert created.status is JobStatus.QUEUED
    assert store.get("job-1") is not None

    running = store.transition("job-1", JobStatus.RUNNING, stage="running")
    assert running.status is JobStatus.RUNNING
    assert running.stage == "running"

    events = store.events("job-1")
    assert [event.type for event in events] == ["created", "transitioned"]

    store.create(Job(id="job-2", user_id="alice"))
    store.create(Job(id="job-3", user_id="carol"))
    page, cursor = store.list(limit=1, user_id="alice")
    assert [job.id for job in page] == ["job-1"]
    assert cursor == "job-1"
    page, cursor = store.list(cursor, limit=10, user_id="alice")
    assert [job.id for job in page] == ["job-2"]
    assert cursor is None
    assert [job.id for job in store.list(user_id="carol")[0]] == ["job-3"]

    assert store.claim_idempotent("upload", "key-1", "job-1") == "job-1"
    assert store.claim_idempotent("upload", "key-1", "job-2") == "job-1"
    assert store.claim_idempotent("upload", "key-2", "job-2") == "job-2"


def test_postgres_rate_limiter_is_shared(sqlite_factory: Any) -> None:
    limiter = PostgresRateLimiter(
        capacity=2, refill_per_s=0.0,
        connection_factory=sqlite_factory, paramstyle="qmark",
    )
    other = PostgresRateLimiter(
        capacity=2, refill_per_s=0.0,
        connection_factory=sqlite_factory, paramstyle="qmark",
    )
    assert limiter.allow("alice") is True
    assert limiter.allow("alice") is True
    assert other.allow("alice") is False
    assert other.allow("bob") is True
    assert limiter.retry_after("alice") == 3600.0


def test_postgres_task_clock_reports_durable_age(sqlite_factory: Any) -> None:
    clock = PostgresTaskClock(connection_factory=sqlite_factory, paramstyle="qmark")
    clock.put("task-1", "cpu", time.time() - 12)
    assert clock.oldest(("cpu",)) >= 11
    assert clock.oldest(("api",)) == 0.0
    clock.remove("task-1")
    assert clock.oldest(("cpu",)) == 0.0


class _FakeMethod:
    def __init__(self, *, delivery_tag: int | None = None, message_count: int = 0) -> None:
        self.delivery_tag = delivery_tag
        self.message_count = message_count


class _FakeChannel:
    def __init__(self) -> None:
        self.is_closed = False
        self.queues: dict[str, list[str | bytes]] = {}
        self._tag = 0

    def exchange_declare(self, **_: Any) -> None:
        return None

    def queue_declare(self, queue: str, passive: bool = False, **_: Any) -> tuple[Any, None]:
        messages = self.queues.setdefault(queue, [])
        if passive:
            return _FakeMethod(message_count=len(messages)), None
        return _FakeMethod(), None

    def queue_bind(self, **_: Any) -> None:
        return None

    def basic_qos(self, **_: Any) -> None:
        return None

    def basic_publish(
        self, *, exchange: str, routing_key: str, body: str | bytes, properties: Any
    ) -> None:
        assert properties.delivery_mode == 2
        if exchange in {"", EXCHANGE, DLX}:
            self.queues.setdefault(routing_key, []).append(body)

    def basic_get(self, queue: str, auto_ack: bool) -> tuple[Any, None, str | bytes] | None:
        messages = self.queues.get(queue) or []
        if not messages:
            return None
        self._tag += 1
        return _FakeMethod(delivery_tag=self._tag), None, messages.pop(0)

    def basic_ack(self, **_: Any) -> None:
        return None

    def close(self) -> None:
        self.is_closed = True


class _FakeConnection:
    def __init__(self, channel: _FakeChannel) -> None:
        self.is_closed = False
        self._channel = channel

    def channel(self) -> _FakeChannel:
        return self._channel

    def close(self) -> None:
        self.is_closed = True


def test_rabbitmq_queue_retry_and_dlq() -> None:
    channel = _FakeChannel()
    connection = _FakeConnection(channel)
    queue = RabbitMQJobQueue(
        "amqp://unused",
        connection_factory=lambda: connection,
        properties_factory=lambda: type("Props", (), {"delivery_mode": 2})(),
    )

    queue.enqueue(Task(id="task-1", job_id="job-1", profile="cpu"))
    assert queue.depth("cpu") == 1
    received = queue.receive("cpu")
    assert len(received) == 1
    assert received[0].attempts == 1
    assert received[0].status is TaskStatus.RUNNING
    assert queue.stats().in_flight == 1

    queue.nack(received[0], error="provider timeout")
    assert queue.depth("cpu") == 0
    assert queue.dlq_depth() == 0
    retry_name = "bodhan.retry.cpu.5s"
    assert len(channel.queues[retry_name]) == 1
    assert queue.stats().in_flight == 0

    # Simulate the TTL dead-lettering back to the profile queue.
    channel.queues["bodhan.cpu"].extend(channel.queues.pop(retry_name))
    retried = queue.receive("cpu")[0]
    assert retried.attempts == 2
    queue.to_dlq(retried, error="max attempts reached")
    assert queue.dlq_depth() == 1

    second = queue.receive("api", limit=1)
    assert second == []
    api_task = queue.enqueue(Task(id="task-2", job_id="job-1", profile="api"))
    assert queue.depth("api") == 1
    got = queue.receive("api")[0]
    queue.ack(got)
    assert api_task.id == got.id
    assert queue.depth("api") == 0
    queue.close()


def test_parse_api_keys_with_scopes() -> None:
    keys = parse_api_keys((
        "plain-key",
        "scoped-key:alice:jobs:read|jobs:write",
        "legacy-key:alice:ignored-tenant:jobs:read|jobs:write",
    ))
    assert keys["plain-key"].principal == "plain-key"
    assert keys["scoped-key"].user_id == "alice"
    assert keys["scoped-key"].scopes == frozenset({"jobs:read", "jobs:write"})
    assert keys["legacy-key"].user_id == "alice"
    assert keys["legacy-key"].scopes == frozenset({"jobs:read", "jobs:write"})
