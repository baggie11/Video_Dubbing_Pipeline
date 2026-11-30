# ADR-0005: Quality-first degradation policy

## Status
Accepted — 2026-11-30.

## Context
`docs/audit.md` §5/P0-6 records skipped ASR chunks, `DUCK_GAIN = 0.0`, loudness fallback, FFmpeg stretch fallback, reset sync metrics, and QA flags all ending with `run.status = ok` and CLI exit `0`. This violates the no-silent-downgrade requirement.

## Decision
- Default execution is non-degraded: every ASR chunk is transcribed or the job fails; full back-transcription QA is the default; loudness normalization and onset sync are measured; FFmpeg stretch is not silently replaced; speed stays within 0.85x–1.20x.
- Degraded modes require an explicit flag or configuration (for example `--qa-mode selective|off`, opt-in regeneration). Each active mode is written to `degradation` with `mode`, `reason`, `scope`, `authorized_by`, and timestamp, and is reflected in segment status and `quality_gates`.
- Under Bodhan degradation (429, 5xx, breaker open, exhausted key budget), the job waits, backs off per `Retry-After`, or requeues with a visible `queued`/`waiting` state. It does not switch models, skip QA, relax gates, shorten context, or lower thresholds.
- If a deadline or retry budget is exhausted, the run hard-fails with the recorded cause. Partial output is never reported as `ok`.
- `run.status = ok` and CLI exit `0` require all quality gates to pass and no unapproved degradation. Warned and failed runs use distinct nonzero CLI outcomes (ADR-0006).
- Upload validation, authentication, and quota rejection happen before work is enqueued; they are admission outcomes, not quality downgrades.

## Consequences
- Long or rate-limited jobs take longer instead of losing quality.
- Automated clients must handle warned/failed statuses and inspect `degradation`.
- Explicit modes make cost/quality trade-offs auditable.
- Operators need dashboards for waiting jobs and DLQ depth.

## Alternatives
- Automatic fallback to cheaper models or no QA under load: rejected; silent downgrade.
- Mark degraded runs `ok` with notes: rejected; hides failure from callers.
- Drop slow segments: rejected; coverage gate violation.
- Infinite retry: rejected; hung jobs and unbounded spend.

## Compliance notes
- Speed cap, full QA default, and English-only condensation remain unchanged (DECISION_LOG D06–D08).
- Degradation evidence is included in `output_version=2` reports (ADR-0007).
- Load tests must verify that pressure changes latency/status, not quality metrics (ADR-0006).
