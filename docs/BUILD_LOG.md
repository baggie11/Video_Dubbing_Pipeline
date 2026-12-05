# Build problems and solutions

This log summarizes the main problems encountered while building the pipeline,
and the solution approach taken for each. It is based on repository history,
`docs/audit.md`, the decision log/ADRs, tests, and deployment notes; it is not a
claim that every issue ever seen is listed.

## 1. Dubbing quality and correctness

| Problem | Impact | Solution approach | Evidence |
|---|---|---|---|
| Target-language text could drift if an LLM rewrote translations. | Wrong meaning/language in dubbed output. | Kept dubbing text on Indic-Translate (or explicit human overrides). LLM use is English-only (punctuation/glossary/style/condensation) with deterministic fallbacks and validation. | D01/D02/D05 in `docs/DECISION_LOG.md`; `src/bodhan_dub/translation.py`, `src/bodhan_dub/rewrite.py`, `src/bodhan_dub/text.py`. |
| Long or badly timed TTS could overlap or sound sped up. | Audible quality regression. | Single timing policy: trim silence, pad short clips, speed up only within cap, and condense English then retranslate when over budget; no silent over-speed. | D06/D07; `src/bodhan_dub/timing.py`; timing/segment tests. |
| Speaker labels/voice assignment could be wrong or over-confident. | Confusing or misleading speaker voices. | Conservative pitch-based grouping (capped, confidence fallback to one voice). Voice gender is treated as a property of the selected library voice, not speaker identity. | D09; `src/bodhan_dub/speaker.py`; speaker/voice tests. |
| Quality could look “ok” while outputs were degraded. | Silent bad releases. | Quality gates compute measured checks; missing measurements fail, warnings/failures affect run status/exit code, and degradations are explicit. | D13; `src/bodhan_dub/quality_gates.py`; `tests/test_quality_gates.py`. |
| API failures/cost made reruns expensive. | Slow/fragile iteration. | Content-hash cache for paid responses and per-segment resume/state machine; retries are bounded. | D10; `src/bodhan_dub/clients.py`, `src/bodhan_dub/state.py`; cache/state tests. |

## 2. Long-video scaling

| Problem | Impact | Solution approach | Evidence |
|---|---|---|---|
| The original path held whole audio/mix data in memory and repeated full-file work. | 3-hour inputs could exhaust RAM/disk/time. | Bounded/windowed VAD, pitch/onset reads, distributed context excerpts, and disk-backed bounded audio mixing; same quality gates apply. | D15; Phase 0 audit (`docs/audit.md`, “Whole-video assumptions”); `src/bodhan_dub/audio_mix.py`, `src/bodhan_dub/vad.py`, `src/bodhan_dub/source.py`. |
| Source work was repeated per language/job stage. | Unnecessary cost/latency. | Run source prep/ASR once per job, reuse transcript/segments across target languages. | D03; pipeline/source code. |
| CPU media work and API-bound work competed in one execution path. | Poor scaling under load. | Added optional stage DAG (`source_prep/source_asr/language/finalize`) with CPU/API worker profiles; kept one-shot pipeline as compatibility path. | D16; `src/bodhan_dub/service/stages.py`, `src/bodhan_dub/service/worker.py`; `tests/test_stages.py`. |

## 3. Reliability and service safety

| Problem | Impact | Solution approach | Evidence |
|---|---|---|---|
| Demo web path had no durable queue/state/auth/isolation and unsafe upload handling. | Not safe for real users or restarts. | Moved to FastAPI service with explicit adapters, durable job/task model, validation, signed URLs, auth hooks, rate limits, and worker leases/cancellation. | Phase 0 audit; `src/bodhan_dub/service/api.py`, `worker.py`, `validation.py`, `models.py`. |
| Local disk/JSON state was not safe for concurrent workers or crashes. | Lost/corrupt state, duplicate work. | Introduced Postgres-backed jobs/events/idempotency/rate limits/task clock; RabbitMQ durable queue with retries/DLQ; object storage for artifacts. | D18/ADR-0016; `postgres.py`, `rabbitmq.py`, `b2.py`. |
| Cache/state writes were not version-safe or atomic enough. | Stale resume/cache reuse and corruption risk. | Added versioned cache keys/metadata checks and atomic/state-safe writes (temp + replace, guarded fallback behavior). | D10; cache/state tests; audit findings. |
| Bursty submissions could overload workers/providers. | Failures and unfairness. | Queue admission limits, per-user rate limiting/concurrency, bounded retries, backpressure (`429`/Retry-After where appropriate). | ADR-0002/0003; `tests/test_load.py`, `tests/test_service.py`. |

## 4. Deployment and storage evolution

| Problem | Impact | Solution approach | Evidence |
|---|---|---|---|
| Needed a real small deployment without Kubernetes/AWS complexity. | Hard to operate. | Single-host Docker Compose stack: FastAPI + CPU/API workers + RabbitMQ + Postgres + B2. | ADR-0016, `deploy/small/`. |
| Object storage backend changed during deployment work (reference shim/R2 path to B2). | Config and code drift. | Kept the `ObjectStore` boundary stable and switched production wiring to `B2ObjectStore`; removed obsolete Cloudflare/R2 code/docs after B2-only direction was confirmed. | ADR-0018; commits `9340e9f`, `23dc563`, `79cb5d1`. |
| Auth was more complex than needed for a local/small deployment. | Unnecessary tenant/auth complexity. | Replaced tenant-scoped model with local Postgres Basic auth (PBKDF2 password hashes) and per-user job ownership (`user_id=username`); kept OIDC/API-key fallback paths where supported. | D19/ADR-0019; commit `6f48793`; `src/bodhan_dub/service/users.py`, `auth.py`. |
| B2 integration was only unit-tested with fake clients. | Risk of real-cloud mismatch. | Ran a real B2 adapter smoke check (presign/upload/head/get/delete) and a real end-to-end pipeline run against B2 using a small demo video; confirmed source/artifacts were written to the B2 bucket. Automated provider/B2/broker/long-video smoke remains an operator step. | Recent verification run (local operator check); `tests/test_b2_store.py` for offline contract. |
| Docs were missing a clear deployment/code architecture view. | Harder onboarding and review. | Updated README with architecture diagrams (components, B2 job/data flow, processing DAG) and service module map. | Commit `9df06a2`; `README.md`. |

## 5. How to use this log

- For the “why”, prefer ADRs/`DECISION_LOG.md`.
- For the “what was wrong before”, see `docs/audit.md`.
- For release/operator checks, see `README.md` (Testing/Limitations) and
  `deploy/small/README.md`.
- When a new production issue is found, add: problem, impact, fix, test/verification, and evidence.
