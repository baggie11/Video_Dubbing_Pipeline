# ADR-0016: Small deployment with RabbitMQ and Postgres

## Status
Accepted — 2026-11-30. This is the first concrete single-host deployment target.
Kubernetes remains deferred. Object storage is provided by the Backblaze B2
adapter (ADR-0018); the RabbitMQ/Postgres decisions below remain in force.

## Context
The service needs durable task dispatch and shared job state for long media
jobs. A small deployment on one VM should be operable before introducing
Kubernetes. The service must keep object storage behind the
`ObjectStore` boundary so the storage backend can be changed without touching
the API, worker, validation, quality gates, or output schema.

Constraints carried forward:

- Quality must never be silently downgraded for long inputs.
- Uploads are untrusted; validation stays in Python.
- The engine must remain storage- and broker-agnostic behind
  `service/adapters.py`.
- New Python dependencies require an ADR (ADR-0010).
- Unit tests must not require live brokers or provider spend.

## Decision
Adopt this topology for `deploy/small/`:

```text
api          -> FastAPI, auth, validation, job creation, downloads
worker-cpu   -> ffmpeg/VAD/finalize tasks
worker-api   -> ASR/translation/TTS/QA tasks
rabbitmq     -> runnable tasks, retries, DLQ
postgres     -> jobs, events, idempotency, rate limits
B2           -> inputs, intermediates, outputs, signed URLs (ADR-0018)
```

- Add `RabbitMQJobQueue` using pika. Queues are durable, consumers use manual
  ack and `prefetch=1`. Retries use per-profile TTL queues and a dead-letter
  queue.
- Add `PostgresJobStore`, `PostgresRateLimiter` and `PostgresTaskClock`. SQL is
  written with `?` placeholders and translated to psycopg `%s`; tests inject
  SQLite connections. The task clock records enqueue timestamps in Postgres so
  published queue age survives worker restarts.
- Use `B2ObjectStore` for artifact bytes as decided in ADR-0018.
- Add `bodhan_dub.service.small` entrypoints: `api` and
  `worker --profile cpu|api`. Existing CLI and `--web` paths keep local
  adapters.
- Add one Docker image with a built React frontend and two worker profiles,
  plus a Compose stack with healthchecks and graceful shutdown.
- New pinned dependencies: `pika==1.3.2`, `psycopg[binary]==3.2.3` and
  `boto3==1.37.0`. All are imported lazily; the default CLI/test path does not
  require them to be installed.
- No Redis component: the fixed-window/token-bucket limiter lives in Postgres so
  a single-VM deployment has one shared admission state.
- No Kubernetes yet. Scale is changed with
  `docker compose up --scale worker-api=N`.

## Alternatives rejected

- **S3**: requires an AWS billing setup the user explicitly wants to avoid.
- **MinIO**: adds another stateful service to operate.
- **Kafka**: no need for log replay or stream analytics in the task path; it
  would add broker complexity without improving job control.
- **Local JSON queue/store in production**: unsafe with multiple worker
  containers and no shared transactional state.
- **Kubernetes now**: correct for multi-host scaling, but unnecessary
  operational cost for the current single-host workload.
- **Raw HTTP RabbitMQ management API**: no reliable per-delivery ack model.
- **Local JWT verification**: adds crypto dependency and algorithm-confusion
  surface (ADR-0011).

## Consequences

- Broker restarts do not lose queued tasks; Postgres restarts do not lose job
  records; the object store holds all bytes.
- At-least-once delivery is explicit. Handlers must remain idempotent and
  checkpointed; the worker already records completed task ids.
- Ops must back up Postgres. RabbitMQ queues can be rebuilt from durable task
  records.
- Object-store credentials are configuration, not dubbing-model credentials,
  and must be scoped to the artifact bucket.
- Compose defaults are for local use; real passwords must come from `.env`.
- Unit tests stay offline with SQLite and an injected fake channel. Live
  broker/provider validation remains a separate operator step.

## Verification
- `python -m pytest -q`
- `python -m ruff check src tests`
- `docker compose -f deploy/small/docker-compose.yml config`
- Manual operator smoke test with B2 credentials, RabbitMQ, Postgres and a
  short input before any long-video pilot (ADR-0018).
