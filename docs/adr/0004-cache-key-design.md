# ADR-0004: Cache key design and v3 migration

## Status
Accepted — 2026-11-30.

## Context
`docs/audit.md` §5 records that `CACHE_VERSION = "v3"` is written but never checked, keys omit API/key/model/endpoint versions and QA semantics, and byte payloads become unstable `repr` strings. Stale or cross-key reuse can produce wrong output after model rotation.

## Decision
- Cache entries use a new `v4` namespace. The key is a canonical JSON object containing: cache schema version, API id, endpoint/operation version, credential key id, model version, operation semantics (including QA flag and native/chat mode), all output-affecting parameters, `content_hash` (SHA-256 of raw bytes for audio, UTF-8 text for translation), and `config_hash` for derived transformations.
- Key ids are opaque and non-secret; secrets are never embedded in keys or paths. Canonical serialization has fixed field order and sorted maps; no `default=str` byte representation.
- Reads validate stored metadata against the current key fields. Any mismatch is a miss. Old `v3` entries are ignored, not reused and not migrated in place; new writes replace them under `v4` as needed.
- Truncated or validation-failed responses are not cached under the base key. Only complete, validated responses are cached, with the full parameter set that produced them.
- QA back-transcription has a separate namespace from source ASR. Cache hits record stored usage/cost metadata so reports do not understate spend.
- `output_version=2` records `model_versions`, `content_hash`, and `config_hash` (ADR-0007), making cache decisions auditable from the report.

## Consequences
- The first v2 run is a cold cache; cost and latency rise once, then normalize.
- Keys are larger and must remain byte-stable across workers and Python versions.
- Model or key rotation invalidates affected entries automatically.
- Tests must cover canonical stability, mismatch rejection, QA isolation, and truncated-response handling.

## Alternatives
- Keep v3 and check metadata only: rejected; v3 keys lack model/key/QA dimensions and use an unstable byte hash.
- Migrate v3 entries into v4: rejected; trust cannot be established from old metadata.
- Include raw audio bytes in the key: rejected; unbounded size and unstable representation.
- Ignore cache version: rejected; silent stale reuse.

## Compliance notes
- No silent reuse: ignored entries are counted as misses in logs/report evidence.
- Provider-specific response shapes are normalized behind client interfaces.
- No new runtime dependency: SHA-256 from `hashlib` and JSON from the standard library (ADR-0010).
