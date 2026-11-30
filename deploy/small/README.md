# Small deployment (single host)

This stack runs the service on one VM or workstation. It uses:

```text
FastAPI API
worker-cpu  -> ffmpeg/VAD/finalize
worker-api  -> ASR/translation/TTS/QA
RabbitMQ    -> runnable tasks, retries, DLQ
Postgres    -> jobs, events, idempotency, rate limits
Cloudflare R2 (S3 API) -> input/intermediate/output artifacts
```

Kubernetes is intentionally not used here. Scale is changed with Compose
replica counts, not a cluster scheduler.

## What is not included

- No Cloudflare resource is created by this repository. Create an R2 bucket and
  an R2 API token yourself; this stack talks to R2 through its S3-compatible
  API. `deploy/cloudflare/` remains a reference Worker implementation and is
  not required here.
- No real credentials are stored here. Fill `.env` locally from the root
  `.env.example`.
- No provider spend is incurred by starting the stack. Jobs still require real
  Bodhan/LLM keys when they execute.

## Prerequisites

- Docker with Compose v2
- A Cloudflare R2 bucket and an R2 API token scoped to that bucket
- Either OIDC introspection settings or a local `API_KEYS` value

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

## R2 bucket CORS

The browser uploads directly to a presigned R2 URL, so the bucket must allow
the frontend origin. Configure R2 CORS with at least:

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

Use the real UI origin in place of `https://your-ui.example`. The API bearer
token is deliberately not sent to external presigned URLs.

## Required environment

| Variable | Purpose |
| --- | --- |
| `POSTGRES_DSN` | Set by Compose from `POSTGRES_*`; do not override with a host DSN |
| `RABBITMQ_URL` | Set by Compose from `RABBITMQ_*` |
| `R2_ACCOUNT_ID` | Cloudflare account id used to build the S3 endpoint |
| `R2_ACCESS_KEY_ID` | R2 API token access key id |
| `R2_SECRET_ACCESS_KEY` | R2 API token secret access key |
| `R2_BUCKET_NAME` | R2 bucket holding inputs, intermediates and outputs |
| `API_KEYS` or `OIDC_*` | Request authentication |
| `BODHAN_*`, `LLM_*` | Model credentials used by workers |

`R2_REGION` defaults to `auto`. `R2_ENDPOINT_URL` can override the endpoint
derived from `R2_ACCOUNT_ID`. `CF_SHIM_URL` and `CF_SHIM_TOKEN` are not used by
this deployment.

`API_KEYS` entries have the form
`key[:user[:tenant[:scope1|scope2]]]`. Example:

```text
API_KEYS=local-dev-key:alice:tenant-a:jobs:read|jobs:write
```

If `OIDC_INTROSPECTION_URL` is set, OIDC is used and `API_KEYS` is ignored by
the API. Leave OIDC unset only for local/dev access.

## Queue behavior

- The API signs a direct R2 `PUT` URL, validates the uploaded object with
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
- Add an R2 lifecycle rule to expire old `inputs/` and intermediate prefixes.
  Outputs are kept until you choose to delete them.
- Back up Postgres; RabbitMQ queues can be rebuilt from job/task records.
- Do not expose RabbitMQ or Postgres ports publicly. Only API port 8000 is
  published by default.
- For public HTTPS, put a reverse proxy or Cloudflare Tunnel in front of the
  API rather than exposing plain HTTP directly.
