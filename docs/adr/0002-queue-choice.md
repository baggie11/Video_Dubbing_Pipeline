# ADR-0002: Durable queue choice

## Status
Accepted — 2026-11-30. RabbitMQ is the production queue for `deploy/small`.

## Context
`docs/audit.md` §5/P0-5 records one daemon thread per upload, no durable queue, no DLQ, no admission control, and no restart-safe work. A public service needs durable delivery, bounded concurrency, and a provider-neutral contract.

## Decision
- Use a durable broker behind the `JobQueue` interface. `deploy/small` uses RabbitMQ (ADR-0016). Messages carry `job_id`, `stage`, and target ids; artifacts stay in object storage (ADR-0018).
- Delivery is at-least-once. Consumers are idempotent on `job_id + stage + segment/window id`; state transitions are compare-and-set in Postgres-backed job state (ADR-0016). Paid calls carry an idempotency key where the provider contract supports it, and cache entries are keyed deterministically (ADR-0004).
- Retries are bounded and exponential. Exhausted messages move to a dead-letter queue with the failure reason; re-drive is an explicit operator action. No message is silently dropped.
- Admission happens at enqueue: authenticate, apply tenant quota and concurrency, then queue. Queue depth and worker capacity provide backpressure; overload returns 429 with `Retry-After` (ADR-0003).
- All provider-specific queue calls sit behind a `JobQueue` interface (`enqueue`, `claim`, `ack`, `retry`, `dead_letter`, `redrive`). `RabbitMQJobQueue` is used by `deploy/small`; local/in-memory and other cloud adapters implement the same contract.

## Consequences
- Jobs survive restarts and multi-worker deployment; workers scale horizontally.
- Duplicate delivery is normal, so every side effect needs an idempotency key.
- DLQ depth and re-drive require an operator runbook and alerts.
- Per-job serialization comes from state coordination, not from global queue ordering.
- Latency grows under load before rejection; quality does not.

## Alternatives
- In-process daemon threads: rejected; not durable, not observable, unbounded.
- Redis/RQ/Celery, SQS, or Pub/Sub: acceptable only as adapters; not the reference.
- Synchronous request execution: rejected; ties client timeout to job duration.

## Compliance notes
- At-least-once is explicit; exactly-once is not claimed.
- No quality downgrade on queue pressure (ADR-0005).
- Phase 2 uses existing `requests`/stdlib for adapter HTTP calls; no new Python runtime dependency (ADR-0010).
