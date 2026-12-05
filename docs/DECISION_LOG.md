# Decision log

Architecture decisions for the current pipeline. The code is input-agnostic:
nothing here depends on a particular video, subject or demo language.

## D01 — Bodhan-only speech, translation and synthesis

- **Decision:** use Indic-Transcribe, Indic-Translate and Indic-Speak for the
  three paid stages.
- **Why:** the assignment requires Bodhan models for ASR, MT and TTS.

## D02 — LLM edits English only

- **Decision:** the optional OpenAI-compatible LLM may punctuate English, extract
  English glossary terms, shorten English and choose a voice style label.
- **Why:** target text must originate from Indic-Translate (or an explicit human
  override), never from a general LLM.
- **Consequence:** every LLM stage has a deterministic fallback.

## D03 — Source work is shared across languages

- **Decision:** probe, VAD, ASR, segmentation, English rewrite and glossary run
  once per job; each target language reuses that source context.
- **Why:** source ASR is expensive and identical for every target.

## D04 — Non-overlapping translation windows

- **Decision:** group consecutive segments into bounded, non-overlapping windows
  (default 4 segments / 1,000 characters) and translate each window in one
  request using stable `[id] ... [/id]` markers.
- **Why:** Indic-Translate has no context parameter; surrounding English is the
  only available context. Windows keep cost bounded and preserve segment timing.
- **Fallback:** if a marker is missing, duplicated or the target fails
  validation, only that segment retries alone.
- **One-segment windows** use plain text with no markers.
- **Rejected alternatives:** arbitrary overlapping windows (duplicate spend and
  ambiguous ownership) and a single request for the whole transcript (unstable
  markers, unbounded cost).

## D05 — Generic translation validation

- **Decision:** validate the required target script, foreign scripts,
  untranslated English echoes, numeric preservation and length ratio.
- **Why:** catch systematic model failures without embedding language-specific
  phrase lists or video-specific corrections.
- **Codemix/roman:** codemix permits English words inside native-script output;
  roman mode does not require native script.
- **Human overrides:** `--translation-overrides` is the only sanctioned source of
  reviewed target text.

## D06 — English-only condensation

- **Decision:** when a clip would exceed the speed cap, shorten the English
  source and retranslate rather than over-speed the speech.
- **Protection:** numbers and explicit/derived glossary terms must survive; the
  candidate must be shorter and ASCII English. Otherwise the original is kept.
- **Why:** the assignment caps speed at 1.20x and penalizes audible stretching.

## D07 — Single timing policy

- **Decision:** one fit path: trim silence, pad short clips, stretch long clips up
  to `max_speed`, and request condensation above that.
- **Why:** earlier experimental fit policies produced overlapping or over-speed
  output and made the report harder to interpret.

## D08 — QA is measured, not assumed

- **Decision:** back-transcribe every dubbed segment by default and record CER.
- **Why:** the assignment asks for content fidelity evidence.
- **Cost control:** `--qa-mode selective|off` and opt-in regeneration are explicit
  overrides; failures never discard already-paid translations.

## D09 — Deterministic speaker grouping

- **Decision:** pitch-based grouping capped at two by default, with confidence
  fallback to one voice.
- **Why:** Indic-Transcribe provides no diarization, and speaker labels must not
  be presented as gender identification. Voice gender is a property of the fixed
  library voice actually selected.

## D10 — Cache and resume

- **Decision:** cache paid responses by prompt/audio content hash and persist a
  per-segment state machine for resume.
- **Why:** API failures and budget limits should not force repeated spend.

## D11 — Stable CLI

- **Decision:** keep `python -m bodhan_dub --input ... --langs ... --out ...` plus
  optional glossary, voices, code-mixed and tuning flags.
- **Why:** the assignment uses this interface; experimental modes were removed
  once the window design replaced them.

## D12 — Reports describe evidence, not claims

- **Decision:** write run-specific metrics to `report.json`; keep documentation
  generic.
- **Why:** per-run numbers belong to a run, not to the pipeline's design, and
  must not be presented as properties of arbitrary future inputs.

## D13 — Quality gates decide status

- **Decision:** any `fail` gate sets `run.status = failed` and CLI exit `1`; any
  `warn` sets `warned` and exit `2`; only all-pass is `ok` and exit `0`. Missing
  measurements fail rather than pass.
- **Why:** computed targets that never affect status allow silent quality loss.
- **Consequence:** opt-in degraded modes are explicit in `degradation` and are
  reflected in gates; they are not counted as a pass.

## D14 — Production authentication, scopes and tenant isolation (historical)

- **Decision:** use RFC 7662 introspection over the existing `requests`
  dependency, enforce `jobs:read` / `jobs:write` scopes, hash cached tokens by
  SHA-256, and scope ids/idempotency keys by tenant and user.
- **Why:** a public UI cannot rely on a static development key, and one tenant
  must never be able to read or reuse another tenant's job.
- **Rejected alternative:** local JWT verification, which would add a
  cryptography dependency and algorithm-confusion surface.
- **Superseded by D22:** the small deployment now uses local Postgres-backed
  Basic auth and has no tenant layer. OIDC remains an optional fallback.

## D15 — Long videos use bounded, quality-equivalent processing

- **Decision:** windowed VAD/pitch/onset reads, distributed context excerpts and
  disk-backed bounded audio mixing replace whole-file arrays.
- **Why:** three-hour inputs must not change code path or quality, and an
  O(duration) RAM blow-up is a production failure.
- **Consequence:** quality gates and degradation reporting are unchanged.

## D16 — Optional stage DAG with CPU/API profiles

- **Decision:** `execution_mode = "stages"` creates a dependency-aware task DAG
  with `source_prep`/`finalize` on the CPU profile and `source_asr`/`language`
  on the API profile. The one-shot `pipeline` task remains the default.
- **Why:** peak load should scale provider-bound work independently of local
  media work without breaking existing clients.
- **Consequence:** stages persist bounded intermediates; downstream work waits
  for recorded completion rather than guessing.

## D17 — Offline golden-set and load harnesses

- **Decision:** CER calibration and quality-under-load assertions are
  deterministic, offline and stdlib-only.
- **Why:** gate thresholds need evidence without live provider spend, and
  backpressure/fairness need regression tests under bursty submission.
- **Consequence:** numeric CER lives in the harness; the runtime report keeps
  its QA-coverage gate.

## D18 — Cloudflare shim is reference code, not a deployment

- **Decision:** ship a typed Worker implementing the existing Python adapter
  contract, with placeholder bindings and a deploy guard.
- **Why:** the adapter boundary stays cloud-agnostic while giving operators a
  concrete reference they can review and deploy.
- **Consequence:** no live Cloudflare resource, account ID or secret is created
  by this repository; production deployment remains user-driven.

## D19 — Small deployment uses RabbitMQ, Postgres and R2

- **Decision:** ship a single-host Compose stack (`deploy/small`) with FastAPI,
  CPU/API workers, RabbitMQ for tasks, Postgres for job/rate-limit state, and
  Cloudflare R2 for artifacts. Kubernetes is deferred. The original shim-based
  object path is superseded by D20.
- **Why:** the user wants durable scaling without AWS billing setup or the
  operational cost of a cluster. R2 is already available as object storage.
- **Consequence:** two new pinned dependencies (`pika`, `psycopg[binary]`) are
  justified in ADR-0016 and imported lazily; unit tests use SQLite and a fake
  broker, never live infrastructure.

## D20 — Small deployment uses direct R2, not a Worker

- **Decision:** replace `CloudflareObjectStore` with `R2ObjectStore` in
  `deploy/small`, configured by `R2_ACCOUNT_ID`, `R2_ACCESS_KEY_ID`,
  `R2_SECRET_ACCESS_KEY` and `R2_BUCKET_NAME`. Keep the typed Worker shim as
  reference code only.
- **Why:** the user uses R2 purely as object storage and does not intend to run
  a Worker. R2's S3-compatible API already provides presigned uploads and
  downloads behind the unchanged `ObjectStore` interface.
- **Consequence:** `boto3==1.37.0` is added as a pinned, lazily imported
  dependency with justification in ADR-0017. `CF_SHIM_URL`/`CF_SHIM_TOKEN` are
  no longer required by the small deployment. Browser uploads omit the API
  bearer token on external presigned URLs, and bucket CORS is an operator
  requirement.

## D21 — Small deployment replaces R2 with Backblaze B2

- **Decision:** switch `deploy/small` from `R2ObjectStore` to
  `B2ObjectStore`, configured by `B2_REGION`, `B2_KEY_ID`,
  `B2_APPLICATION_KEY` and `B2_BUCKET_NAME`. Keep `r2.py` and
  `deploy/cloudflare/` as reference implementations only. D20 is superseded
  for the small deployment.
- **Why:** the user wants Backblaze B2 as the production object store. B2 has
  an S3-compatible API, so the `ObjectStore` boundary, validation, workers and
  output schema stay unchanged and `boto3==1.37.0` remains the only SDK.
- **Consequence:** no Cloudflare account ID or R2 token is needed in
  production. `ServiceConfig` exposes `b2_*` fields (secrets excluded from
  `repr` and redacted in logs), and `build_service_deps()` requires the four
  `B2_*` variables. Operators must create a bucket-scoped application key and
  configure B2 bucket CORS for the UI origin. See ADR-0018.

## D22 — Local Basic auth and per-user jobs

- **Decision:** the small deployment uses HTTP Basic auth backed by an
  `auth_users` table in the existing local Postgres. Passwords are stored as
  salted PBKDF2-HMAC-SHA256 hashes (600,000 iterations by default) and are
  managed with `python -m bodhan_dub.service.users`. Every Basic user receives
  `jobs:read` and `jobs:write`. Remove `tenant_id` from jobs, stores, API
  ownership checks and idempotency keys; `user_id = username` is the only
  ownership boundary.
- **Why:** the user wants simple local username/password auth without Clerk,
  Supabase or multi-tenancy, while keeping local Postgres, RabbitMQ and B2.
- **Consequence:** Basic takes priority, then OIDC, then the `API_KEYS`
  fallback for CLIs/tests. The UI sends Basic on API calls and omits it on
  external B2 URLs. Existing databases need the non-destructive migration in
  `deploy/small/migrations/0001_drop_tenant_id.sql`. Basic re-sends secrets, so
  production must use TLS or localhost binding plus proxy rate limiting. See
  ADR-0019.
