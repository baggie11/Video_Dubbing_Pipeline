# ADR-0009: Cloudflare reference deployment

## Status
Accepted — 2026-11-30. Cloudflare is the concrete reference; other clouds are adapter swap targets.

## Context
`docs/audit.md` §8 records local-disk storage, a thread-based queue, a hardcoded Bodhan base URL, and no provider-neutral boundary. The user selected Cloudflare as the reference deployment platform.

## Decision
- Cloudflare Workers own the public edge API: authentication, request validation, quota admission, enqueue, status read-through, static frontend delivery, and R2 presigned URL issuance.
- The Python FastAPI service and FFmpeg/audio workers run in Cloudflare Containers. Containers perform CPU work, call Bodhan/LLM APIs through client interfaces, and publish artifacts.
- Cloudflare Queues is the reference job queue with at-least-once delivery and DLQ (ADR-0002). Messages carry ids, not payload bytes.
- R2 stores uploads, intermediates, and final artifacts. Uploads use presigned PUT URLs; downloads use presigned GET URLs. No large file is proxied through the web worker. Artifacts are staged under temporary keys and published only after validation.
- Durable Objects serialize per-job state: status transitions, idempotency ledger, token buckets, circuit-breaker state, and resume checkpoints (ADR-0002/0003). One coordinator serves each `job_id`.
- Bodhan/LLM keys live in Cloudflare secrets. Key ids, never secret values, appear in cache keys and logs. The Bodhan base URL is configurable behind the provider client interface.
- Interfaces are `JobQueue`, `ArtifactStore`, `JobStateStore`, `RateLimiter`, `SecretProvider`, and provider clients. `Cloudflare*Adapter` implements the reference; another cloud is substituted by implementing the same interfaces without changing pipeline core.

## Consequences
- The project has one deployable reference instead of a local-disk demo.
- Uploads and downloads are client-to-R2 transfers; Workers see only metadata.
- Durable Objects add per-job locality and require idempotent retries after failover.
- Presigned URL expiry/revocation and R2 lifecycle rules need operator configuration.
- Adapter conformance tests are required to prove swapability.

## Alternatives
- AWS/GCP/Azure: acceptable through adapters, not the reference.
- Local disk plus in-process threads: rejected; not production-safe.
- Serverless-only Python/JS for FFmpeg work: rejected; CPU and binary constraints.
- Proxy uploads/downloads through the API: rejected; memory and timeout hazards.

## Compliance notes
- Uploads remain untrusted: validate with ffprobe and size/duration caps inside containers before processing.
- No silent quality downgrade under provider or platform pressure (ADR-0005).
- Phase 2 adapter code uses existing `requests`/stdlib where possible; no new Python runtime dependency (ADR-0010).
