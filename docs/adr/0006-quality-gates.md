# ADR-0006: Quality gates and status semantics

## Status
Accepted and implemented — 2026-11-30.

## Context
`docs/audit.md` §5/§6 records computed `quality_targets` that never affect `run.status`, failed sync measurement defaulting to a pass, and no golden set or quality-under-load harness. A gate contract must be fixed before implementation so CLI behavior changes intentionally, without changing command shape.

## Decision
- `report.json` carries `quality_gates` at the run scope and on each language payload. Each gate has a stable id, `target`, `observed`, `evidence`, and `status` of `pass`, `warn`, or `fail`.
- Gates cover: source/segment coverage (every segment dubbed or skipped with a reason), sync onset (<= 300 ms), speed range (0.85x–1.20x), content fidelity (QA coverage and per-segment CER), total length (+/- 100 ms), loudness (-16 LUFS +/- 1), and scaled runtime budget.
- Aggregation is strict: any `fail` → `run.status = failed`, CLI exit `1`; no `fail` but any `warn` → `run.status = warned`, CLI exit `2`; all `pass` → `run.status = ok`, CLI exit `0`. Gate outcomes are never collapsed into `ok`.
- Missing measurement is `fail`, not `pass`. Default values must not be substituted for failed sync or loudness measurement.
- The scaled runtime gate has a 300-second floor so very short fixture clips are not held to an impossibly small absolute budget; overrun is `warn`, not `fail`, because throughput is secondary to output quality.
- Language payloads use the same gate outcomes. A language `warn` or `fail` blocks `run.status = ok` for the job.
- Load tests run under queue/rate-limit pressure and assert gate values, `degradation` records, and artifact integrity. Throughput without quality evidence is not a passing result.
- CLI argument shape is unchanged; only exit semantics become stricter (ADR-0007/0008).

## Consequences
- Automation that treats any nonzero exit as a generic error must be updated to distinguish `2` (warned) from `1` (failed).
- Some jobs that previously exited `0` will now exit nonzero; this is intentional.
- Golden references and a CER harness are required to support the fidelity gate.
- Reports become the authoritative release-quality signal.

## Alternatives
- Advisory-only gates: rejected; reproduces the current silent-pass hazard.
- Warnings counted as passes: rejected; violates the agreed status semantics.
- CLI exit `0` for warned runs: rejected; `ok` and exit `0` must both be blocked.
- Measuring only throughput in load tests: rejected; quality under load is a requirement.

## Compliance notes
- Gate implementation landed in Phase 2; `output_version=2` carries the field from the first v2 write (ADR-0007).
- No quality downgrade is allowed to satisfy a gate (ADR-0005).
- Existing `pytest` is used for gate and load-test assertions; no new runtime dependency (ADR-0010).
