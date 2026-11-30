# ADR 0012 — Stage DAG and CPU/API worker profiles

- **Status:** Accepted
- **Date:** 2026-11-30
- **Dependencies:** no new Python dependencies

## Context

The one-shot `pipeline` task couples cheap local media work with expensive
provider calls on a single CPU worker. Under peak load this blocks ingestion
and finalization behind Translation/TTS latency, and it prevents independent
scaling or rate limiting of API-bound work.

## Decision

1. Jobs created with `settings.execution_mode = "stages"` use a durable DAG:
   `source_prep` (cpu) → `source_asr` (api) → `language:<lang>` (api, one per
   target) → `finalize` (cpu). The compatibility `pipeline` task remains the
   default for CLI-style and existing API clients.
2. `Task` records `depends_on` IDs. The worker defers a task until every
   prerequisite is recorded in `job.metadata["completed_tasks"]`; failed
   prerequisites block downstream work and fail the job rather than being
   retried blindly.
3. Workers select `cpu` or `api` profiles. `LocalQueue.delay()` postpones
   dependency-blocked tasks without consuming retry attempts; adapters without
   native delay support fall back to `nack`.
4. Each stage stores bounded intermediates in the object store and merges its
   metadata into the job. Language stages keep per-language outputs separate;
   `finalize` aggregates them into the v2 report.
5. Stage handlers never silently degrade. The same quality gates and CLI exit
   code mapping apply to staged and one-shot executions.

## Consequences

- Operators can run more `api` workers than `cpu` workers without duplicating
  source ASR.
- Stage outputs are durable and inspectable, which makes retry and audit
  cheaper than re-running a whole job.
- The implementation is opt-in: existing clients keep the one-shot path until
  they set `execution_mode`.
