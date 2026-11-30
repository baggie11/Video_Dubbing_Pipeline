# ADR-0007: Output schema versioning

## Status
Accepted — 2026-11-30.

## Context
`docs/audit.md` P2-5 records that only `state.py` carries `schema_version=2` while report and language outputs have no service-level version. Phase 2–5 will add service metadata; silent format changes would break downstream readers.

## Decision
- Introduce `output_version: 2` as the service-level output contract. `report.json` is the authoritative envelope and carries `output_version`, `job_id`, `content_hash`, `config_hash`, `model_versions`, `quality_gates`, and `degradation` in addition to all v1 fields.
- `segments.<lang>.json` and `translations_review.<lang>.json` carry `output_version` and `job_id`; their existing record fields are unchanged. MP4, SRT, transcript, and state file names are unchanged.
- v2 is additive: no v1 field is removed, renamed, or reinterpreted. Unknown fields must be ignored by readers.
- v2 readers accept v1 files by treating a missing `output_version` as `1`. v1 readers are not required to understand v2 files.
- All new writes use v2. Migration notes live in `docs/OUTPUT_MIGRATION.md`.
- CLI command shape is unchanged: `python -m bodhan_dub --input ... --langs ... --out ...` plus existing flags. `--web` remains a compatibility shim (ADR-0008). Only exit semantics change per ADR-0006.

## Consequences
- Older artifacts remain readable without conversion.
- Consumers can branch on `output_version` instead of guessing from field presence.
- Tests need both v1 fixtures and v2 fixtures.
- `model_versions`, `content_hash`, and `config_hash` make cache and resume decisions auditable.

## Alternatives
- Rename outputs into a `v2/` directory: rejected; unnecessary filename churn.
- Silent in-place field changes: rejected; breaks compatibility.
- Version only `.state`: rejected; incomplete contract.
- Remove or repurpose v1 fields: rejected; backward compatibility rule.

## Compliance notes
- Output file names documented in `README.md` remain stable.
- `docs/audit.md` remains unchanged in Phase 0; this ADR and the migration note are documentation only.
- No source, tests, or dependencies changed by this decision.
