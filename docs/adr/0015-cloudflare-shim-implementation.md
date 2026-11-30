# ADR-0015: Cloudflare shim implementation

## Status
Accepted — 2026-11-30. Closes the open risk "Cloudflare adapter is a documented Worker-shim contract only; no deployed shim implementation exists" as far as *reference code* is concerned: a concrete Worker implementation now exists in `deploy/cloudflare/`. The small deployment uses direct R2 instead (ADR-0017); this shim remains reference code.

## Context
`src/bodhan_dub/service/cloudflare.py` documents an HTTP shim consumed by `CloudflareObjectStore`, `CloudflareJobStore`, `CloudflareQueue`, and `CloudflareSecrets`. ADR-0009 selected Cloudflare as the reference deployment platform, but only the Python side of the boundary existed. Without a Worker reference, the contract could drift silently and could not be exercised with `wrangler dev`. No Python code or dependencies may change for this work (ADR-0010).

## Decision
- Add a self-contained TypeScript project at `deploy/cloudflare/`. It is reference code only: it is not deployed, holds no credentials, and contains no real account ids. `src/index.ts` implements the documented shim contract verbatim; the Python adapter remains untouched and authoritative.
- Shipping the reference does **not** deploy anything. Production deployment remains a separate, explicitly user-driven step (see "Deployment boundary" below).
- All shim routes require `Authorization: Bearer <SHIM_TOKEN>`; the only exception is a signed `GET`/`PUT /objects/{key}` URL whose HMAC query signature is verified with Web Crypto. Errors use `{"error":{"code","message","status"}}`; message text never includes headers, bodies, tokens, or secret values.
- No new Python dependency is introduced. Node/TypeScript dev dependencies (`wrangler`, `typescript`, `@cloudflare/workers-types`) are confined to `deploy/cloudflare/package.json` and are not imported by Python.

### Endpoint map

Public FastAPI routes remain in the Python container and are unchanged:

| FastAPI route | Purpose |
| --- | --- |
| `GET /healthz`, `GET /readyz` | liveness/readiness |
| `POST /api/uploads` | issue presigned upload descriptor |
| `GET/POST /api/jobs`, `GET/DELETE /api/jobs/{id}`, `POST /api/jobs/{id}/cancel` | job API |
| `GET /api/jobs/{id}/events` | event stream |
| `GET /api/jobs/{id}/downloads` | issue presigned download descriptors |

Worker shim routes implemented by `deploy/cloudflare/src/index.ts` (relative to `CF_SHIM_URL`):

| Route | Python adapter call | Backing resource |
| --- | --- | --- |
| `GET /healthz` | documented probe (authenticated) | Worker |
| `POST /objects/presign/upload` | `CloudflareObjectStore.presigned_upload` | HMAC URL |
| `POST /objects/presign/download` | `CloudflareObjectStore.presigned_download` | HMAC URL |
| `GET /objects/{key}/head` | `head` | R2 `head()` |
| `GET /objects/{key}/peek?n=` | `peek` | R2 ranged `get()` |
| `PUT /objects/{key}` | `put` / signed browser upload | R2 `put()` (atomic replace) |
| `GET /objects/{key}` | `get` / signed browser download | R2 `get()` |
| `DELETE /objects/{key}` | `delete` | R2 `delete()` |
| `POST /jobs`, `GET/PATCH /jobs/{id}` | `create`, `get`, `update` | per-job Durable Object + registry index |
| `POST /jobs/{id}/transition` | `transition` | per-job Durable Object (serialized state machine) |
| `GET/POST /jobs/{id}/events` | `events`, `append_event` | per-job Durable Object |
| `GET /jobs?cursor&limit&tenant_id&user_id` | `list` | registry Durable Object (cursor pagination) |
| `POST /idempotency/claim` | `claim_idempotent` | registry Durable Object (atomic claim) |
| `POST /queue/enqueue`, `POST /queue/receive` | `enqueue`, `receive` | registry Durable Object (+ best-effort Queue mirror) |
| `POST /queue/{id}/ack`, `/nack`, `/to_dlq` | `ack`, `nack`, `to_dlq` | registry Durable Object |
| `GET /queue/stats?profile=` | `depth`, `oldest_age`, `dlq_depth`, `stats` | registry Durable Object |
| `GET /secrets`, `GET/PUT/DELETE /secrets/{name}` | `CloudflareSecrets` CRUD | registry Durable Object, AES-GCM sealed values |

### R2 / Queues / Durable Objects layout
- **R2** (`ASSET_BUCKET`): object keys are the validated relative keys from `validate_object_key`; uploads use presigned PUT URLs, downloads use presigned GET URLs, and payloads are never proxied through Python metadata calls except explicit adapter `put`/`get`. `MAX_UPLOAD_BYTES` is enforced on direct PUT by the Worker; `MAX_DURATION_S` remains a Python-side media validation concern (a Worker cannot ffprobe without extra binaries).
- **Queues** (`JOB_QUEUE`): a producer binding mirrors task ids to Cloudflare Queues on enqueue. Cloudflare Queues is push-based and has no pull/`ack`/`nack`/DLQ verbs matching the adapter, so the registry Durable Object is authoritative for lease, retry, and dead-letter semantics. A no-op `queue()` export documents the optional push hook. This is the one intentional platform-semantics caveat; the HTTP contract itself is fully implemented.
- **Durable Objects** (`SHIM_STATE`, class `ShimState`): one coordinator per `job:` name stores job JSON and events and serializes transitions; a single `registry:global` coordinator stores the job index, idempotency ledger, task leases/DLQ, and encrypted application secrets. Storage names are namespaced by prefix so one class serves both roles.

### Secret strategy
- Platform secrets (`SHIM_TOKEN`, `URL_SIGNING_SECRET`, `SECRETS_MASTER_KEY`) are injected by Wrangler (`wrangler secret put` in production, `.dev.vars` locally) and are never read from source or logged. `SECRETS_MASTER_KEY` is a base64-encoded 32-byte AES-GCM key.
- Application secrets (Bodhan/LLM keys managed through `/secrets`) are AES-GCM sealed before Durable Object storage; `GET /secrets` returns names only, and values are returned only in the GET response body. Cache keys and logs use key ids, never values (ADR-0009).
- Signed URLs are HMAC-SHA256 over method, decoded object key, expiry, and (for uploads) content type. Comparison is constant-time over bytes. Expiry is clamped to 24 hours.

### Local `wrangler dev`
```sh
cd deploy/cloudflare
npm install
npm run typecheck
# create .dev.vars locally with SHIM_TOKEN, URL_SIGNING_SECRET,
# SECRETS_MASTER_KEY (base64 32 bytes); do not commit it
npm run dev
```
Point `CF_SHIM_URL` at the printed local origin and set `CF_SHIM_TOKEN` to the same local token. Use `npm run build` for an offline bundle (`wrangler deploy --dry-run`) check. See `deploy/cloudflare/README.md` for the full conformance checklist and commands for creating local R2/Queue placeholders.

### Deployment boundary
Nothing in this ADR is deployed. `npm run deploy` requires explicit presence flags (`CF_DEPLOY_APPROVED`, `CF_SHIM_URL`, `SHIM_TOKEN_SET`, `URL_SIGNING_SECRET_SET`, `SECRETS_MASTER_KEY_SET`), replacement of every `replaceme` placeholder in `wrangler.toml`, and separately configured Wrangler secrets; it never prints secret values. Running that command is a deliberate user action with the user's own account; this work stops at reference code.

## Consequences
- The shim's HTTP surface can be exercised locally and compared against the Python adapter without cloud credentials.
- The TypeScript side is build-time only; Python installs and tests are unchanged (no new Python dependency, no Python tests added).
- `wrangler.toml` contains placeholders, so a real deployment requires operator choices for bucket/queue names, lifecycle rules, and secrets.
- Queue push consumers and R2 presigned URL revocation/lifecycle remain operator concerns; the shim models the documented contract, not a complete production topology. Signed URLs are absolute against the incoming request origin, so `CF_SHIM_URL` must resolve to that host; early revocation requires signing-key rotation.

## Alternatives
- Keep only the documented contract: rejected; left the risk open and gave adapters nothing concrete to run against.
- Add a Python SDK/provider client: rejected by ADR-0010; the adapter is HTTP-only by design.
- Proxy uploads/downloads through the Worker: rejected by ADR-0009; memory/timeout hazard.

## Compliance notes
- `src/bodhan_dub/service/cloudflare.py`, Python config keys, FastAPI routes, tests, and `pyproject.toml` are unchanged.
- Dev dependency justification (ADR-0010): `wrangler` (MIT OR Apache-2.0) for local Worker dev/bundling, `typescript` (Apache-2.0) for typechecking, `@cloudflare/workers-types` (MIT OR Apache-2.0) for platform typings. All are pinned, dev-only, and installed solely under `deploy/cloudflare/`; they are never imported by Python.
- Baseline expectation: `pytest` and `ruff check src tests` remain green because no Python files were edited.
