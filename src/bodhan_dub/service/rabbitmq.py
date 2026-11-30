"""RabbitMQ task queue behind the existing :class:`JobQueue` boundary.

The broker owns durable queues, retries and dead-lettering; Postgres remains
the source of truth for job state. pika is imported lazily so CLI/test paths
that do not use the queue need no service dependencies installed.
"""

from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable

from .adapters import validate_identifier
from .models import QueueStats, Task, TaskStatus

__all__ = ["RabbitMQJobQueue"]


EXCHANGE = "bodhan.direct"
DLX = "bodhan.dlx"
PROFILES = ("cpu", "api")
RETRY_DELAYS_S = (1, 5, 30, 300)
RETRY_DELAY_S = 5


def _require_pika() -> Any:
    try:
        import pika
    except ImportError as exc:  # pragma: no cover - environment dependent
        raise RuntimeError(
            "pika is required for the RabbitMQ adapter; install the service "
            "dependencies from requirements.txt"
        ) from exc
    return pika


@dataclass(frozen=True)
class _TestProperties:
    """Minimal delivery properties used by injected test connections."""

    delivery_mode: int = 2


class RabbitMQJobQueue:
    """Durable, at-least-once queue with per-profile consumers and a DLQ."""

    def __init__(
        self,
        url: str | None = None,
        *,
        connection_factory: Callable[[], Any] | None = None,
        properties_factory: Callable[[], Any] | None = None,
        max_attempts: int = 3,
        enqueue_clock: Any | None = None,
    ) -> None:
        self.url = str(url or os.environ.get("RABBITMQ_URL") or "")
        self.max_attempts = max(1, int(max_attempts))
        self._connect = connection_factory or self._open
        self._properties_factory = properties_factory
        self._clock = enqueue_clock
        self._conn: Any = None
        self._channel: Any = None
        self._lock = threading.RLock()
        self._inflight: dict[str, tuple[str, Any]] = {}
        self._enqueued: dict[str, tuple[float, str]] = {}

    def _open(self) -> Any:
        if not self.url:
            raise RuntimeError("RABBITMQ_URL is required for the RabbitMQ adapter")
        pika = _require_pika()
        return pika.BlockingConnection(pika.URLParameters(self.url))

    def _properties(self) -> Any:
        if self._properties_factory is not None:
            return self._properties_factory()
        return _require_pika().BasicProperties(delivery_mode=2)

    @staticmethod
    def _profile(profile: str | None) -> str:
        name = str(profile or "").strip().lower()
        return name if name in PROFILES else "cpu"

    @classmethod
    def _queue(cls, profile: str | None) -> str:
        return f"bodhan.{cls._profile(profile)}"

    @classmethod
    def _retry_queue(cls, delay_s: float, profile: str | None) -> str:
        delay = max(0.0, float(delay_s))
        selected = next((value for value in RETRY_DELAYS_S if delay <= value), RETRY_DELAYS_S[-1])
        return f"bodhan.retry.{cls._profile(profile)}.{selected}s"

    @staticmethod
    def _pack(task: Task, enqueued_at: float) -> str:
        return json.dumps(
            {"task": task.to_dict(), "enqueued_at": enqueued_at}, sort_keys=True, default=str
        )

    @staticmethod
    def _unpack(body: str | bytes) -> tuple[Task, float]:
        payload = json.loads(body)
        if not isinstance(payload, dict):
            raise ValueError("queue message is not an object")
        return Task.from_dict(payload.get("task") or {}), float(payload.get("enqueued_at") or 0.0)

    def _channel_locked(self) -> Any:
        if self._channel is None or self._channel.is_closed:
            self._conn = self._connect()
            self._channel = self._conn.channel()
            self._channel.basic_qos(prefetch_count=1)
            self._declare_topology(self._channel)
        return self._channel

    def _declare_topology(self, channel: Any) -> None:
        channel.exchange_declare(exchange=EXCHANGE, exchange_type="direct", durable=True)
        channel.exchange_declare(exchange=DLX, exchange_type="direct", durable=True)
        dead_letter = {
            "x-dead-letter-exchange": DLX,
            "x-dead-letter-routing-key": "bodhan.dlq",
        }
        for profile in PROFILES:
            name = f"bodhan.{profile}"
            channel.queue_declare(queue=name, durable=True, arguments=dead_letter)
            channel.queue_bind(queue=name, exchange=EXCHANGE, routing_key=name)
            for delay in RETRY_DELAYS_S:
                retry = self._retry_queue(delay, profile)
                channel.queue_declare(queue=retry, durable=True, arguments={
                    "x-dead-letter-exchange": EXCHANGE,
                    "x-dead-letter-routing-key": name,
                    "x-message-ttl": int(delay * 1000),
                })
        channel.queue_declare(queue="bodhan.dlq", durable=True)
        channel.queue_bind(queue="bodhan.dlq", exchange=DLX, routing_key="bodhan.dlq")

    def _publish(self, routing_key: str, body: str, *, exchange: str = EXCHANGE) -> None:
        with self._lock:
            channel = self._channel_locked()
            channel.basic_publish(
                exchange=exchange,
                routing_key=routing_key,
                body=body,
                properties=self._properties(),
            )

    def _message_count(self, queue_name: str) -> int:
        with self._lock:
            result = self._channel_locked().queue_declare(queue=queue_name, passive=True)
        method = result[0] if isinstance(result, tuple) else result
        return max(0, int(getattr(method, "message_count", 0) or 0))

    def _ack_delivery(self, task: Task) -> None:
        entry = self._inflight.pop(task.id, None)
        if entry is None:
            return
        with self._lock:
            channel = self._channel_locked()
            channel.basic_ack(delivery_tag=entry[1])
        self._enqueued.pop(task.id, None)
        if self._clock is not None:
            self._clock.remove(task.id)

    def enqueue(self, task: Task) -> Task:
        validate_identifier(task.id, "task id")
        profile = self._profile(task.profile)
        task.profile = profile
        task.status = TaskStatus.QUEUED
        task.updated_at = time.time()
        now = time.time()
        self._publish(self._queue(profile), self._pack(task, now))
        with self._lock:
            self._enqueued[task.id] = (now, profile)
        if self._clock is not None:
            self._clock.put(task.id, profile, now)
        return task

    def receive(
        self, profile: str, *, limit: int = 1, lease_s: float = 60.0
    ) -> list[Task]:
        selected = self._profile(profile)
        queue_name = self._queue(selected)
        received: list[Task] = []
        for _ in range(max(1, int(limit))):
            with self._lock:
                channel = self._channel_locked()
                result = channel.basic_get(queue=queue_name, auto_ack=False)
            if not result or result[2] is None:
                break
            method, _properties, body = result
            delivery_tag = getattr(method, "delivery_tag", None)
            try:
                task, enqueued_at = self._unpack(body)
            except (ValueError, TypeError, json.JSONDecodeError):
                if delivery_tag is not None:
                    with self._lock:
                        channel.basic_ack(delivery_tag=delivery_tag)
                continue
            if task.profile != selected:
                task.profile = selected
            now = time.time()
            task.status = TaskStatus.RUNNING
            task.attempts += 1
            task.lease_until = now + max(1.0, float(lease_s))
            task.updated_at = now
            if delivery_tag is not None:
                self._inflight[task.id] = (queue_name, delivery_tag)
            self._enqueued[task.id] = (enqueued_at or now, selected)
            if self._clock is not None:
                self._clock.put(task.id, selected, enqueued_at or now)
            received.append(task)
        return received

    def _retry(self, task: Task, *, delay_s: float, error: str | None) -> None:
        profile = self._profile(task.profile)
        now = time.time()
        task.profile = profile
        task.status = TaskStatus.QUEUED
        task.error = error
        task.lease_until = 0.0
        task.available_at = now + max(0.0, float(delay_s))
        task.updated_at = now
        self._publish(
            self._retry_queue(delay_s, profile),
            self._pack(task, now + max(0.0, delay_s)),
            exchange="",
        )
        self._ack_delivery(task)
        with self._lock:
            self._enqueued[task.id] = (task.available_at, profile)
        if self._clock is not None:
            self._clock.put(task.id, profile, task.available_at)

    def ack(self, task: Task) -> None:
        self._ack_delivery(task)

    def nack(self, task: Task, *, error: str | None = None) -> None:
        self._retry(task, delay_s=RETRY_DELAY_S, error=error)

    def delay(self, task: Task, *, delay_s: float = 0.2) -> None:
        """Postpone a task without treating it as a failed attempt."""
        self._retry(task, delay_s=delay_s, error=task.error)

    def to_dlq(self, task: Task, *, error: str | None = None) -> None:
        now = time.time()
        task.status = TaskStatus.FAILED
        task.error = error or "moved to DLQ"
        task.lease_until = 0.0
        task.updated_at = now
        self._publish("bodhan.dlq", self._pack(task, now))
        self._ack_delivery(task)

    def depth(self, profile: str | None = None) -> int:
        if profile is None:
            return sum(self._message_count(self._queue(name)) for name in PROFILES)
        return self._message_count(self._queue(profile))

    def _oldest(self, profiles: tuple[str, ...]) -> float:
        if self._clock is not None:
            return self._clock.oldest(profiles)
        now = time.time()
        ages = [
            now - enqueued_at
            for enqueued_at, profile in list(self._enqueued.values())
            if profile in profiles
        ]
        return max(0.0, min(ages)) if ages else 0.0

    def oldest_age(self, profile: str | None = None) -> float:
        profiles = PROFILES if profile is None else (self._profile(profile),)
        return self._oldest(profiles)

    def dlq_depth(self) -> int:
        return self._message_count("bodhan.dlq")

    def stats(self) -> QueueStats:
        with self._lock:
            in_flight = len(self._inflight)
        return QueueStats(
            depth=self.depth(),
            oldest_age_s=self._oldest(PROFILES),
            dlq_depth=self.dlq_depth(),
            in_flight=in_flight,
        )

    def close(self) -> None:
        with self._lock:
            if self._channel is not None and not self._channel.is_closed:
                self._channel.close()
            if self._conn is not None and not self._conn.is_closed:
                self._conn.close()
            self._channel = None
            self._conn = None
            self._inflight.clear()
            self._enqueued.clear()
