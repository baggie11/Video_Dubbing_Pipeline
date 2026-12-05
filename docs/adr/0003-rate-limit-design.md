# ADR-0003: Rate-limit and admission design

## Status
Accepted — 2026-11-30.

## Context
`docs/audit.md` §3.1/§5 records a single per-process semaphore, retry budgets that multiply across layers, `Retry-After` truncated at 30 s, and no token bucket, per-key budget, circuit breaker, bulkhead, or backpressure. Public deployment needs shared limits and predictable failure.

## Decision
- Token buckets are scoped per `(api, credential/key id)` and shared across workers through Postgres-backed job-state coordination (ADR-0016) for the service; single-process CLI runs may use a local bucket. A token is consumed on each cache-miss paid call; cache hits consume none.
- Budgets are configurable per API/key: refill rate, burst, daily quota, and concurrent in-flight calls. Key ids are opaque identifiers; secrets stay in the deployment secret store.
- Honor `Retry-After` numerically or as HTTP-date in full. Do not cap it at 30 s. If the wait exceeds the job deadline, requeue with a visible state or fail explicitly; never shorten the wait to meet a latency target.
- Circuit breaker per `(api, key id)`: closed → open on a configured failure/429/5xx threshold, open → half-open after a cooldown, half-open → closed after successful probes. Open state short-circuits new calls into queue wait or explicit failure with a reason.
- Bulkheads separate CPU work (FFmpeg, audio mix) from API work and from per-tenant concurrency. Pools and their queues are bounded; nested unbounded thread creation is prohibited.
- Backpressure is applied at enqueue and before dispatch: tenant concurrency, queue depth, and token availability. Overload returns 429 with `Retry-After`; job status shows `queued`, position, and reason.
- Rate limits, breaker open state, and quotas never trigger lower model tiers, reduced QA, skipped segments, relaxed timing gates, or any other quality downgrade (ADR-0005).
- 401 is terminal, not retryable. Retry attempts use one coordinated budget per call; transport and stage layers do not multiply budgets.

## Consequences
- Spend is predictable and tenants are isolated; failures surface as wait or explicit error.
- Shared bucket state adds a coordination dependency and needs fake-clock tests.
- Under sustained overload, queue depth and 429s rise while quality metrics remain unchanged.
- Operators must tune per-key budgets against Bodhan account limits.

## Alternatives
- Fixed-delay `time.sleep` retries: rejected; wastes budget and ignores server guidance.
- One global semaphore: rejected; no tenant/key isolation or fair admission.
- Per-process buckets: rejected; incorrect with multiple workers.
- Quality downgrade under load: rejected; violates the quality-first requirement.

## Compliance notes
- Existing `requests` transport and `pytest` test suite are used; no new runtime dependency in Phase 2 (ADR-0010).
- Provider-specific limit headers and error shapes are normalized behind the client interface.
- Load tests must assert both throughput and unchanged quality gates (ADR-0006).
