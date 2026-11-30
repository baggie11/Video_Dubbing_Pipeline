# Small deployment (single host)

This stack runs the service on one VM or workstation. It uses:

```text
FastAPI API
worker-cpu  -> ffmpeg/VAD/finalize
worker-api  -> ASR/translation/TTS/QA
RabbitMQ    -> runnable tasks, retries, DLQ
Postgres    -> jobs, events, idempotency, rate limits
Cloudflare R2 via Worker shim -> input/intermediate/output artifacts
```

Kubernetes is intentionally not used here. Scale is changed with Compose
replica counts, not a cluster scheduler.

## What is not included

- No Cloudflare resource is created by this repository. Deploy the shim from
  `deploy/cloudflare/` yourself and bind an R2 bucket. Only the `/objects/*`
  routes are needed by this stack; the queue/Durable Object routes may remain
  unused.
- No real credentials are stored here. Fill `.env` locally from the root
  `.env.example`.
- No provider spend is incurred by starting the stack. Jobs still require real
  Bodhan/LLM keys when they execute.

## Prerequisites

- Docker with Compose v2
- A Cloudflare Worker shim with an R2 bucket binding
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

## Required environment

| Variable | Purpose |
| --- | --- |
| `POSTGRES_DSN` | Set by Compose from `POSTGRES_*`; do not override with a host DSN |
| `RABBITMQ_URL` | Set by Compose from `RABBITMQ_*` |
| `CF_SHIM_URL` | Base URL of the deployed Cloudflare Worker shim |
| `CF_SHIM_TOKEN` | Bearer token accepted by the shim |
| `API_KEYS` or `OIDC_*` | Request authentication |
| `BODHAN_*`, `LLM_*` | Model credentials used by workers |

`API_KEYS` entries have the form
`key[:user[:tenant[:scope1|scope2]]]`. Example:

```text
API_KEYS=local-dev-key:alice:tenant-a:jobs:read|jobs:write
```

If `OIDC_INTROSPECTION_URL` is set, OIDC is used and `API_KEYS` is ignored by
the API. Leave OIDC unset only for local/dev access.

## Queue behavior

- The API validates uploads and writes the object through the R2 shim, then
  creates a job in Postgres and publishes a task to `bodhan.cpu` or
  `bodhan.api`.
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
