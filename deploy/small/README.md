# Small deployment (single host)

This stack runs the service on one VM or workstation. It uses:

```text
FastAPI API
worker-cpu  -> ffmpeg/VAD/finalize
worker-api  -> ASR/translation/TTS/QA
RabbitMQ    -> runnable tasks, retries, DLQ
Postgres    -> jobs, events, idempotency, rate limits
Backblaze B2 (S3 API) -> input/intermediate/output artifacts
```

Kubernetes is intentionally not used here. Scale is changed with Compose
replica counts, not a cluster scheduler.

## What is not included

- No Cloudflare or Backblaze resource is created by this repository. Create a B2
  bucket and an application key yourself; this stack talks to B2 through its
  S3-compatible API. `deploy/cloudflare/` and `service/r2.py` remain reference
  implementations and are not required here.
- No real credentials are stored here. Fill `.env` locally from the root
  `.env.example`.
- No provider spend is incurred by starting the stack. Jobs still require real
  Bodhan/LLM keys when they execute.

## Prerequisites

- Docker with Compose v2
- A Backblaze B2 bucket and an application key scoped to that bucket
- A Basic-auth user in Postgres (recommended), or optional OIDC / `API_KEYS`

## Setup

From the repository root:

```sh
cp .env.example .env
# edit .env with real values; never commit it
docker compose -f deploy/small/docker-compose.yml config
docker compose -f deploy/small/docker-compose.yml up --build -d
```

The UI/API is at `http://localhost:8000` by default. API docs are at `/docs`.
RabbitMQ management UI is bound to `127.0.0.1:15672`.

## B2 bucket CORS

The browser uploads directly to a presigned B2 URL, so the bucket must allow
the frontend origin. Configure B2 bucket CORS with at least:

```json
[
  {
    "AllowedOrigins": ["https://your-ui.example"],
    "AllowedMethods": ["GET", "PUT", "HEAD"],
    "AllowedHeaders": ["content-type"],
    "ExposeHeaders": ["ETag"],
    "MaxAgeSeconds": 3600
  }
]
```

Use the real UI origin in place of `https://your-ui.example`. The API auth
header is deliberately not sent to external presigned URLs.

## Required environment

| Variable | Purpose |
| --- | --- |
| `POSTGRES_DSN` | Set by Compose from `POSTGRES_*`; do not override with a host DSN |
| `RABBITMQ_URL` | Set by Compose from `RABBITMQ_*` |
| `B2_REGION` | Backblaze region used to build the S3 endpoint (e.g. `us-west-004`) |
| `B2_KEY_ID` | Backblaze application key ID (S3 access key ID) |
| `B2_APPLICATION_KEY` | Backblaze application key (S3 secret access key) |
| `B2_BUCKET_NAME` | B2 bucket holding inputs, intermediates and outputs |
| `BASIC_AUTH_ENABLED` | Enable Postgres-backed HTTP Basic auth (recommended) |
| `BODHAN_PBKDF2_ITERATIONS` | Optional password-hash work factor (default `600000`) |
| `API_KEYS` or `OIDC_*` | Optional fallback when Basic auth is disabled |
| `BODHAN_*`, `LLM_*` | Model credentials used by workers |

`B2_ENDPOINT_URL` can override the endpoint derived from `B2_REGION`
(`https://s3.<region>.backblazeb2.com`). `CF_SHIM_URL` and `CF_SHIM_TOKEN` are
not used by this deployment.

## Authentication

Set `BASIC_AUTH_ENABLED=true` and create users in the same Postgres database.
Passwords are read with `getpass`, never from argv, and stored as salted
PBKDF2-HMAC-SHA256 hashes (`BODHAN_PBKDF2_ITERATIONS`, default `600000`):

```sh
docker compose -f deploy/small/docker-compose.yml exec api \
  python -m bodhan_dub.service.users add alice
docker compose -f deploy/small/docker-compose.yml exec api \
  python -m bodhan_dub.service.users list
docker compose -f deploy/small/docker-compose.yml exec api \
  python -m bodhan_dub.service.users set-password alice
docker compose -f deploy/small/docker-compose.yml exec api \
  python -m bodhan_dub.service.users remove alice
```

Every Basic user gets `jobs:read` and `jobs:write`. There is no tenant layer:
`user_id` is the username, and job list/get/cancel/download are scoped to that
user. Another user's job returns `404`, not `403`, to avoid leaking existence.

Basic auth re-sends credentials on every request. Terminate TLS at a reverse
proxy (or bind the API to localhost) and apply proxy-level rate limiting.

Precedence is Basic → OIDC → `API_KEYS`. `API_KEYS` entries have the form
`key[:user[:scope1|scope2]]`. Example:

```text
API_KEYS=local-dev-key:alice:jobs:read|jobs:write
```

Legacy `key:user:tenant:scopes` entries still parse; the tenant field is
ignored. Bearer and `X-API-Key` remain for CLIs/tests; the UI can use the
configured username and key as Basic credentials against the dev fallback. If
`OIDC_INTROSPECTION_URL` is set and Basic is disabled, OIDC is used and
`API_KEYS` is ignored. Leave both unset only for local/dev access.

### Existing databases

A volume created before the per-user change still has `jobs.tenant_id` and the
old index. Runtime `CREATE TABLE IF NOT EXISTS` does not alter it. Apply the
non-destructive migration once before starting the new API:

```sh
docker compose -f deploy/small/docker-compose.yml up -d postgres
docker compose -f deploy/small/docker-compose.yml exec -T postgres \
  sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB"' \
  < deploy/small/migrations/0001_drop_tenant_id.sql
```

Fresh deployments do not need this step. Existing payload JSON remains readable
because `Job.from_dict` ignores unknown fields. Old idempotency keys contain a
tenant prefix, so one resubmission of identical content may create a new job.

## Queue behavior

- The API signs a direct B2 `PUT` URL, validates the uploaded object with
  `head`/`peek`, then creates a job in Postgres and publishes a task to
  `bodhan.cpu` or `bodhan.api`.
- Workers use `prefetch=1` and manual ack. A task is acked only after job state
  and artifacts are committed.
- Failures go to a per-profile retry queue (1s/5s/30s/300s TTL) and then to
  `bodhan.dlq` after `WORKER_MAX_ATTEMPTS` (default 3).
- `POSTGRES_DSN` is the source of truth. A redelivered task is safe because
  handlers checkpoint and use stable artifact keys. Enqueue timestamps are also
  stored there, so `/api/queue` reports a durable oldest-task age.
- The optional stage DAG (`execution_mode = "stages"`) works unchanged;
  dependency-not-ready tasks are delayed through a retry queue.

## Useful commands

```sh
docker compose -f deploy/small/docker-compose.yml ps
docker compose -f deploy/small/docker-compose.yml logs -f worker-api
docker compose -f deploy/small/docker-compose.yml up -d --scale worker-api=2
docker compose -f deploy/small/docker-compose.yml down
```

Set a generous `SHUTDOWN_DEADLINE_S` (Compose defaults to 300) so a worker can
finish a long task at its last checkpoint before `down`.

## Operations notes

- Keep `TEMP_ROOT` on a disk with enough room for the largest input. Large
  jobs are bounded by `TEMP_MAX_BYTES`.
- Add a B2 lifecycle rule to expire old `inputs/` and intermediate prefixes.
  Outputs are kept until you choose to delete them.
- Back up Postgres; RabbitMQ queues can be rebuilt from job/task records.
- Do not expose RabbitMQ or Postgres ports publicly. Only API port 8000 is
  published by default.
- For public HTTPS, put a reverse proxy or Cloudflare Tunnel in front of the
  API rather than exposing plain HTTP directly.
