# Output migration: v1 → v2

This note describes the service-level output migration for `bodhan_dub`. It is documentation only; Phase 0 did not change code, tests, dependencies, or outputs.

## v1

v1 is the current shape and current filenames:

- `out/report.json`
- `out/transcript.en.json`, `out/transcript.en.cleaned.json`
- `out/<lang>/video.<lang>.mp4`, `subtitles.<lang>.srt`, `segments.<lang>.json`, `translations_review.<lang>.json`
- `out/.state/<job_id>.json`, `out/.cache/...`

v1 has no `output_version`. Its report contains run, input, language, cost, accounting, and `quality_targets` data; computed targets do not affect `run.status`.

## v2

v2 adds fields only. `report.json` is the authoritative envelope:

```json
{
  "output_version": 2,
  "job_id": "...",
  "content_hash": "sha256:...",
  "config_hash": "sha256:...",
  "model_versions": {
    "transcribe": "...",
    "translate": "...",
    "speak": "...",
    "cache_schema": "v4"
  },
  "quality_gates": {
    "segment_sync_ms": {"status": "pass", "target": "<= 300", "observed": 10.0},
    "speed_change": {"status": "pass", "target": "0.85x - 1.20x", "observed": 1.0}
  },
  "degradation": {
    "explicit": false,
    "policy": "opt-in",
    "reasons": []
  }
}
```

All v1 fields remain with the same names and meaning. `segments.<lang>.json` and `translations_review.<lang>.json` carry `output_version` and `job_id`; their record shape is unchanged. MP4 and SRT content and names are unchanged.

`quality_gates` uses `pass|warn|fail` (ADR-0006). `degradation` records explicit opt-in modes and causes (ADR-0005).

## Compatibility rules

- Existing filenames remain. No directory or file rename is required.
- v2 readers treat a missing `output_version` as `1`; v1 files remain readable without conversion.
- Unknown fields are ignored. No v1 field is removed, renamed, or reinterpreted.
- All new writes use v2. v2 fields are required in new reports; they are not required in accepted v1 files.
- CLI command shape is unchanged: `python -m bodhan_dub --input ... --langs ... --out ...` plus existing flags. `--web` remains a compatibility shim (ADR-0008). Exit semantics change per ADR-0006: `0` only when all gates pass, `2` for warned, `1` for failed.

## Cache migration

- Existing `v3` cache entries are ignored. They are not reused and not migrated in place.
- New entries are written under the `v4` namespace with versioned keys that include API, endpoint version, credential key id, model version, operation semantics, parameters, `content_hash`, and `config_hash` (ADR-0004).
- The first v2 run against an old cache is cold: expect higher spend and latency. Archive or delete the old `.cache` directory after the new writer is deployed; do not restore v3 entries into the active cache.
- Ignored entries are recorded as cache misses; no silent reuse occurs.

## Operator migration steps

1. Keep existing `out/` directories and artifacts in place; filenames do not change.
2. Deploy the v2 reader/writer. New runs write `output_version: 2` into `report.json`.
3. Archive or delete `.cache` v3 entries before the first production v2 run; plan for a cold cache.
4. Store Bodhan/LLM credentials in the deployment secret store and confirm key ids, not secret values, appear in cache metadata (ADR-0004).
5. Update job automation to inspect `quality_gates`, `degradation`, and the three CLI exit outcomes (`0`, `2`, `1`).
6. Retain v1 artifacts for rollback; v2 readers can still read them.

## Test migration steps

1. Keep v1 fixtures and assert that missing `output_version` is read as `1`.
2. Add v2 fixtures with all required new fields; assert additive fields do not change v1 field meaning.
3. Assert file names and CLI argument shape are unchanged, including the documented `--web` invocation.
4. Assert cache v3 entries are ignored and that v4 keys contain API, model version, key id, parameters, content hash, and config hash.
5. Assert gate aggregation: all pass → `ok`/`0`, any warn → `warned`/`2`, any fail → `failed`/`1`; missing measurement is fail.
6. Assert load tests measure quality gates and degradation records under queue/rate-limit pressure, not throughput alone.
