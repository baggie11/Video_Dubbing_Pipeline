# Cloudflare shim — reference implementation

This directory contains a **reference Cloudflare Worker** that implements the HTTP
contract documented in `src/bodhan_dub/service/cloudflare.py`. It is code only:

- no deployment is performed by this repository;
- no credentials or account ids are included;
- no Python dependency, Python source, or Python test is changed.

The small deployment in `deploy/small` uses direct R2 through the S3-compatible
API and does **not** require this Worker (ADR-0017). This directory remains the
reference implementation for the Cloudflare adapter contract.

See `docs/adr/0015-cloudflare-shim-implementation.md` for architecture and the
deployment boundary. Production deployment is a separate user-driven step.

## Layout

| File | Purpose |
| --- | --- |
| `src/index.ts` | Worker router, Durable Object state stores, HMAC signed URLs, R2/Queue bindings |
| `wrangler.toml` | Placeholder bindings for R2, Queues, Durable Object and config vars |
| `package.json` | Pinned dev-only tooling: `wrangler`, `typescript`, `@cloudflare/workers-types` |
| `tsconfig.json` | Strict typecheck configuration |
| `scripts/preflight.mjs` | Presence-only guard for explicit deployment confirmation |
| `contract.json` | Machine-readable route/method/status summary |

## Setup

Requires Node.js 20+ and npm. All installs are local to this directory.

```sh
cd deploy/cloudflare
npm install
npm run typecheck
npm run build        # offline bundle check: wrangler deploy --dry-run
```

Dev dependency justification (ADR-0010): `wrangler` (MIT OR Apache-2.0) runs the
local Worker and bundler; `typescript` (Apache-2.0) and `@cloudflare/workers-types`
(MIT OR Apache-2.0) provide strict compile-time checking. They are pinned,
build-time only, and never imported by the Python runtime.

## Required secrets

Three values are required. Never commit them and never paste real values into
this README or into source files.

| Name | Meaning | Local | Production |
| --- | --- | --- | --- |
| `SHIM_TOKEN` | Bearer token expected on every shim request | entry in `.dev.vars` | `npx wrangler secret put SHIM_TOKEN` |
| `URL_SIGNING_SECRET` | HMAC secret for presigned GET/PUT URLs | entry in `.dev.vars` | `npx wrangler secret put URL_SIGNING_SECRET` |
| `SECRETS_MASTER_KEY` | base64 of 32 random bytes; AES-GCM key for `/secrets` values | entry in `.dev.vars` | `npx wrangler secret put SECRETS_MASTER_KEY` |

Create `.dev.vars` locally (it is not tracked) with those three keys. Generate a
fresh master key locally, e.g.
`node -e "console.log(require('node:crypto').randomBytes(32).toString('base64'))"`.
Set `CF_SHIM_URL` to the local Worker origin and `CF_SHIM_TOKEN` to the same
local token in the Python environment.

The Python config keys are unchanged: `CF_SHIM_URL`, `CF_SHIM_TOKEN`,
`MAX_UPLOAD_BYTES`, `MAX_DURATION_S`. The Worker enforces the upload byte cap on
direct PUT; duration validation stays in the Python service.

## Local `wrangler dev`

`wrangler.toml` uses placeholder resource names (`replaceme`). For local work,
wrangler simulates the bindings; if you prefer real local names, create them in
your own account and replace the placeholders locally only.

```sh
cd deploy/cloudflare
npm run dev
```

Then, from the Python example root, point the adapter at the printed origin, for
example `CF_SHIM_URL=http://127.0.0.1:8787` and the matching local token. Smoke
check with a bearer header:

```sh
curl -H "Authorization: Bearer <local-token>" http://127.0.0.1:8787/healthz
```

If the queue consumer binding interferes with local runs, comment out the
`[[queues.consumers]]` block locally; the adapter contract does not use push
delivery.

## Deployment (explicit, user-driven)

`npm run deploy` will refuse to run unless all of these are present in the
invoking environment: `CF_DEPLOY_APPROVED`, `CF_SHIM_URL` (https),
`SHIM_TOKEN_SET`, `URL_SIGNING_SECRET_SET`, `SECRETS_MASTER_KEY_SET`. Presence
flags are used instead of secret values so nothing is printed or persisted.
Every `replaceme` placeholder must also be replaced with resources you own.
Secrets must be configured with `wrangler secret put` before deployment. The
reference code never calls a live Cloudflare API on its own.

## Conformance checklist

Each `cloudflare.py` adapter call and its shim route:

| Python adapter call | Shim route | Success status |
| --- | --- | --- |
| `_ShimClient._request` (auth) | every route except valid signed object GET/PUT | 401 on missing/invalid bearer |
| documented probe | `GET /healthz` | 200 |
| `CloudflareObjectStore.presigned_upload` | `POST /objects/presign/upload` | 200 |
| `CloudflareObjectStore.presigned_download` | `POST /objects/presign/download` | 200 |
| `CloudflareObjectStore.put` | `PUT /objects/{key}` | 200 (bearer or signed URL) |
| `CloudflareObjectStore.get` | `GET /objects/{key}` | 200 (bearer or signed URL) |
| `CloudflareObjectStore.delete` | `DELETE /objects/{key}` | 200 |
| `CloudflareObjectStore.head` | `GET /objects/{key}/head` | 200 (`exists:false` for missing) |
| `CloudflareObjectStore.peek` | `GET /objects/{key}/peek?n=` | 200 with `prefix_b64` |
| `CloudflareJobStore.create` | `POST /jobs` | 201 |
| `CloudflareJobStore.get` | `GET /jobs/{id}` | 200 / 404 |
| `CloudflareJobStore.update` | `PATCH /jobs/{id}` | 200 |
| `CloudflareJobStore.transition` | `POST /jobs/{id}/transition` | 200 / 409 |
| `CloudflareJobStore.list` | `GET /jobs?cursor&limit&tenant_id&user_id` | 200 with `jobs`, `next_cursor` |
| `CloudflareJobStore.append_event` | `POST /jobs/{id}/events` | 201 |
| `CloudflareJobStore.events` | `GET /jobs/{id}/events` | 200 |
| `CloudflareJobStore.claim_idempotent` | `POST /idempotency/claim` | 200 |
| `CloudflareQueue.enqueue` | `POST /queue/enqueue` | 201 |
| `CloudflareQueue.receive` | `POST /queue/receive` | 200 with `tasks` |
| `CloudflareQueue.ack` | `POST /queue/{id}/ack` | 200 |
| `CloudflareQueue.nack` | `POST /queue/{id}/nack` | 200 |
| `CloudflareQueue.to_dlq` | `POST /queue/{id}/to_dlq` | 200 |
| `depth` / `oldest_age` / `dlq_depth` / `stats` | `GET /queue/stats?profile=` | 200 |
| `CloudflareSecrets.list_names` | `GET /secrets` | 200 |
| `CloudflareSecrets.get` | `GET /secrets/{name}` | 200 / 404 |
| `CloudflareSecrets.put` | `PUT /secrets/{name}` | 200 |
| `CloudflareSecrets.delete` | `DELETE /secrets/{name}` | 200 |

Non-2xx responses use `{"error":{"code","message","status"}}`; the Python
adapter treats any non-2xx as `CloudflareShimError` and never echoes the body.
Note that Cloudflare Queues is push-based, so lease/ack/nack/DLQ semantics are
implemented authoritatively in the registry Durable Object; the Queue binding
is a best-effort id mirror. Signed URLs are absolute and use the incoming
request origin, so `CF_SHIM_URL`'s public host must match that origin; early
revocation requires signing-key rotation. This is documented in ADR-0015.
