# Video dubbing pipeline (English → Indian languages)

A production-oriented recipe that dubs an English video into any supported
Indic-Speak target language using **Bodhan models** for speech recognition,
translation, and speech synthesis. An optional OpenAI-compatible LLM is used
only to edit or judge the **English** side: punctuation, shortening, glossary
terms, and voice style. It never writes target-language text.

The pipeline is input-agnostic. There are no per-video, per-subject, or
per-language phrase tables in the source; everything is derived from the input
video, the selected target languages, and the Bodhan APIs.

- [What it produces](#what-it-produces)
- [Quick start](#quick-start)
- [Quality gates and exit codes](#quality-gates-and-exit-codes)
- [Architecture](#architecture)
- [Web service](#web-service)
- [Small production deployment](#small-production-deployment)
- [How it works](#how-it-works)
- [Code map](#code-map)
- [Outputs](#outputs)
- [Resume and remix](#resume-and-remix)
- [Tests](#tests)
- [Documentation](#documentation)
- [Limitations](#limitations)

## What it produces

For every requested language:

- a dubbed MP4 using the original video stream,
- an SRT subtitle track,
- `segments.<lang>.json` with one record per source segment,
- `translations_review.<lang>.json` for human review,
- a machine-readable entry in `<out>/report.json`.

Each run also writes `<out>/transcript.en.json` and
`<out>/transcript.en.cleaned.json`. Report files use **output schema v2**; see
[`docs/OUTPUT_MIGRATION.md`](docs/OUTPUT_MIGRATION.md).

This output is **AI-dubbed**. Indic-Speak uses a fixed library of consented
voices and does not clone the original speaker.

## Quick start

Requirements:

- Python 3.10+
- `ffmpeg` and `ffprobe` on `PATH`
- Bodhan API keys for transcription, translation, and speech

```bash
cd examples/video_dubbing_pipeline
python -m venv .venv
source .venv/bin/activate          # Windows PowerShell: .\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"
cp .env.example .env               # fill in your own keys
```

Run a job:

```bash
python -m bodhan_dub \
  --input path/to/video.mp4 \
  --langs hi,ta,bn \
  --out ./out
```

Common optional flags:

```bash
--glossary glossary.yaml              # terms that must stay consistent
--voices voices.yaml                  # voice/style overrides
--translation-overrides reviewed.yaml # human-reviewed target text
--code-mixed                          # Indic-Translate codemix mode
--style "news"                        # explicit Indic-Speak style
--qa-mode selective                   # sample QA instead of full QA
--translation-window-segments 4       # context window size
--translation-window-chars 1000
--resume                              # continue from .state
```

Keys are read from the environment or `.env`:

```text
BODHAN_TRANSCRIBE_KEY=...
BODHAN_TRANSLATE_KEY=...
BODHAN_SPEAK_KEY=...

# Optional English-side LLM
LLM_BASE_URL=...
LLM_MODEL=...
LLM_API_KEY=...
```

If no LLM is configured, every LLM stage has a deterministic fallback. Paid
responses are content-addressed in `.cache/` and reused unless `--force` is
given.

## Quality gates and exit codes

Gate results are recorded in `report.json` under `quality_gates`. A gate with a
missing measurement is treated as a failure; there is no silent pass.

| Result | CLI exit code | Meaning |
| --- | ---: | --- |
| all gates pass | `0` | usable output |
| any `warn` gate | `2` | output produced with recorded issues |
| any `fail` gate | `1` | run failed; do not publish artifacts |

Degraded or fallback behavior is explicit and recorded under
`report.json → degradation`. There is no silent quality reduction.

Inputs up to three hours use bounded, windowed reads and disk-backed audio
mixing. A long video follows the same quality path as a short clip; throughput
is limited by resource bounds rather than by dropping stages.

## Architecture

The system has two execution modes: a **local CLI pipeline** (single process) and a **service mode** (API + queue + workers + cloud object storage). Both run the same dubbing pipeline code.

### Small deployment (production shape)

```mermaid
flowchart LR
    U[User / Browser] -->|HTTPS| API[FastAPI API]
    API -->|auth + job metadata| PG[(Postgres)]
    API -->|enqueue task| RMQ[(RabbitMQ)]
    API -->|presigned PUT/GET URLs| B2[(Backblaze B2)]

    U -->|direct upload/download via presigned URL| B2

    RMQ -->|cpu tasks| WCPU[worker-cpu<br/>ffmpeg / VAD / finalize]
    RMQ -->|api tasks| WAPI[worker-api<br/>ASR / translate / TTS / QA]

    WCPU -->|job state/events| PG
    WAPI -->|job state/events| PG
    WCPU -->|get/put artifacts| B2
    WAPI -->|get/put artifacts| B2

    WCPU -->|calls| FF[ffmpeg / ffprobe]
    WAPI -->|calls| BODHAN[Bodhan APIs<br/>Transcribe / Translate / Speak]
    WAPI -->|optional English edit/judge| LLM[OpenAI-compatible LLM]
```

**Components**

| Component | Responsibility |
| --- | --- |
| `api` | FastAPI routes, auth (Basic/OIDC/API key), upload/job validation, presigned URLs, job/events/download APIs |
| `worker-cpu` | CPU-bound work: ffmpeg/ffprobe, VAD/prep, finalize/mux tasks |
| `worker-api` | Network-bound model work: ASR, translation, TTS, QA (and optional LLM) |
| `rabbitmq` | Durable task queue, retries, DLQ |
| `postgres` | Jobs, events, idempotency keys, rate-limit state, Basic auth users |
| `b2` (Backblaze B2) | Object storage for source uploads and produced artifacts (S3-compatible API) |

### Job/data flow (B2-backed)

```mermaid
sequenceDiagram
    autonumber
    participant C as Client/UI
    participant A as API
    participant B as B2 (Object Store)
    participant Q as RabbitMQ
    participant W as Worker
    participant P as Postgres

    C->>A: POST /api/uploads (key/content_type)
    A-->>C: presigned PUT URL (B2)
    C->>B: PUT source video (direct to B2)
    C->>A: POST /api/jobs (object_key, langs, settings)
    A->>B: HEAD/peek (validate object exists/type)
    A->>P: create job + idempotency record
    A->>Q: enqueue task
    A-->>C: job queued

    W->>Q: receive task
    W->>P: transition running
    W->>B: GET source object
    W->>W: run pipeline (ffmpeg + Bodhan/LLM)
    W->>B: PUT artifacts/artifacts/<job_id>/...
    W->>P: transition succeeded + artifact pointers

    C->>A: GET /api/jobs/{id} / events
    A->>P: read job/events
    A-->>C: status + artifacts
    C->>A: GET /api/jobs/{id}/downloads
    A-->>C: presigned GET URLs (B2)
    C->>B: GET dubbed video/artifacts (direct from B2)
```

**What lands in B2**
- `uploads/<key>` — source video uploaded by client via presigned PUT.
- `artifacts/<job_id>/...` — pipeline outputs (dubbed video, subtitles, transcripts, segments, review/report files).

**What stays outside B2**
- Job/event/idempotency/auth state in Postgres.
- Queue messages in RabbitMQ.
- Temporary working files on worker disk (downloaded input, ffmpeg chunks, TTS wavs, caches) — cleaned up.

### Pipeline processing (inside a worker)

```mermaid
flowchart TD
    IN[Input video in B2] --> DL[Download to worker temp]
    DL --> PROBE[ffprobe + 16kHz audio extract]
    PROBE --> VAD[Energy VAD]
    VAD --> ASR[Indic-Transcribe ASR chunks]
    ASR --> SEG[Deterministic segmentation + English cleanup]
    SEG --> GLOSS[Glossary extraction]

    GLOSS --> L1[Target language lane]
    GLOSS --> L2[Target language lane]

    subgraph LANE[Per-language lane]
      TR[Windowed translation] --> TTS[Indic-Speak TTS per segment]
      TTS --> FIT[Timing fit: pad / stretch <=1.20x / condense]
      FIT --> QA[Back-transcription QA / CER]
      QA --> MIX[Speech bed mix + ducking]
      MIX --> MUX[ffmpeg mux + sync correction]
      MUX --> OUT[SRT + segments + review JSON]
    end

    L1 --> LANE
    L2 --> LANE
    LANE --> REP[report.json + artifact upload to B2]
```

Notes:
- Source work (probe/VAD/ASR/segmentation/glossary) is done once per job; language lanes run per target language.
- In staged execution mode (`settings.execution_mode = "stages"`), the work is split into queue tasks: `source_prep -> source_asr -> per-language language -> finalize`.
- The pipeline records degradation/QA/gate results explicitly in `report.json`; it does not silently downgrade quality.

## Web service

### Local development

The original CLI entry point also starts the local web backend:

```bash
python -m bodhan_dub --web --host 127.0.0.1 --port 8000
```

In another shell, build the separate React/Vite frontend:

```bash
cd frontend
npm ci
npm run build
```

The backend serves `frontend/dist` when present. The local `--web` fallback
signs in with username `local-dev-key` and password `local-dev-key`. For the
small deployment, enable `BASIC_AUTH_ENABLED` and create users from the CLI
below; OIDC and `API_KEYS` remain available to API clients.

The main API routes are:

```text
POST /api/uploads
POST /api/jobs
GET  /api/jobs/{id}
POST /api/jobs/{id}/cancel
GET  /api/jobs/{id}/downloads
GET  /api/jobs/{id}/events   (SSE)
GET  /api/queue              (small deployment only)
```

`jobs:write` is required for uploads, job creation, and cancel. `jobs:read` is
required for status, events, and downloads. Basic users receive both scopes.
OIDC uses RFC 7662 introspection; tokens are cached by SHA-256 digest and are
never logged. Basic credentials are hashed in Postgres and re-sent on every
request, so use TLS or bind the API to localhost.

Uploads are presigned direct-to-object-store transfers. Before a job is queued,
the API validates object size, magic bytes, and declared content type. The
worker then runs `ffprobe` and rejects files with missing, unexpected, or
unsupported streams or out-of-range duration.

By default a job runs through the compatibility one-shot `pipeline` task. Set
`settings.execution_mode = "stages"` in `POST /api/jobs` to use the
CPU/API DAG: `source_prep` → `source_asr` → per-language `language` →
`finalize`.

## Small production deployment

[`deploy/small`](deploy/small) is a single-host Compose stack:

```text
api          FastAPI, auth, validation, signed URLs
worker-cpu   ffmpeg/VAD/finalize tasks
worker-api   ASR/translation/TTS/QA tasks
rabbitmq     durable tasks, retries, DLQ
postgres     jobs, events, idempotency, rate limits
b2           inputs, intermediates, outputs (direct S3-compatible API)
```

No Kubernetes and no AWS/S3 billing account are required. The Cloudflare Worker
under [`deploy/cloudflare`](deploy/cloudflare) and the R2 adapter are
**reference code only** and are not used by this stack.

Setup:

```bash
cp .env.example .env
# fill in POSTGRES_*, RABBITMQ_*, B2_*, BASIC_AUTH_ENABLED, BODHAN_*, LLM_*
# optional: OIDC_* or API_KEYS instead of Basic auth
docker compose -f deploy/small/docker-compose.yml config
docker compose -f deploy/small/docker-compose.yml up --build -d
```

Required object-storage settings:

| Variable | Purpose |
| --- | --- |
| `B2_REGION` | Backblaze region used to build the S3 endpoint (e.g. `us-west-004`) |
| `B2_KEY_ID` | Backblaze application key ID (S3 access key ID) |
| `B2_APPLICATION_KEY` | Backblaze application key (S3 secret access key) |
| `B2_BUCKET_NAME` | Bucket holding inputs, intermediates, and outputs |

`B2_ENDPOINT_URL` can override the endpoint derived from `B2_REGION`
(`https://s3.<region>.backblazeb2.com`). `CF_SHIM_URL` and `CF_SHIM_TOKEN` are
not required by this stack.

Create the application key with Read & Write access scoped to the artifact
bucket only. Because browser uploads go directly to a presigned B2 URL,
configure bucket CORS for the UI origin with `GET`, `PUT`, `HEAD`, and the
`content-type` header. See [`deploy/small/README.md`](deploy/small/README.md)
for the full CORS example and operational notes.

### Authentication

For the small deployment, set `BASIC_AUTH_ENABLED=true` and create users in the
same Postgres database. Passwords are read with `getpass`, never from argv, and
stored as salted PBKDF2-HMAC-SHA256 hashes (600,000 iterations by default):

```bash
docker compose -f deploy/small/docker-compose.yml exec api \
  python -m bodhan_dub.service.users add alice

# Or when Postgres is reachable from the current shell:
python -m bodhan_dub.service.users add alice
python -m bodhan_dub.service.users list
python -m bodhan_dub.service.users set-password alice
python -m bodhan_dub.service.users remove alice
```

Every Basic user gets `jobs:read` and `jobs:write`. There are no tenants:
`user_id` is the username, and list/get/cancel/download return `404` when the
job belongs to another user. The UI sends Basic on API calls and deliberately
omits it on external B2 presigned URLs.

Precedence is Basic (`BASIC_AUTH_ENABLED`) → OIDC (`OIDC_INTROSPECTION_URL`) →
development `API_KEYS`. API keys use `key[:user[:scope1|scope2]]`:

```text
API_KEYS=local-dev-key:alice:jobs:read|jobs:write
```

Legacy entries of the form `key:user:tenant:scopes` are still accepted; the
tenant field is ignored. Bearer and `X-API-Key` keep working for CLIs and
tests. The UI can also sign in to the dev fallback with the configured username
and API key as the password. Leave `BASIC_AUTH_ENABLED` and OIDC unset only for
local/dev use.

Existing databases created before this change still have the old
`tenant_id` column. Apply the non-destructive migration once before starting
the API (fresh volumes do not need it):

```bash
docker compose -f deploy/small/docker-compose.yml up -d postgres
docker compose -f deploy/small/docker-compose.yml exec -T postgres \
  sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB"' \
  < deploy/small/migrations/0001_drop_tenant_id.sql
```

Old idempotency keys include a tenant prefix and will not match the new
`user_id|content_hash|config_hash|model_version` key, so resubmitting identical
content can create a new job once.

## How it works

```text
input video
  → probe + 16 kHz audio
  → energy VAD
  → 26 s ASR chunks (respecting the 30 s API cap)
  → Indic-Transcribe (English)
  → deterministic segmentation + English paragraph rewrite
  → glossary extraction
  → per target language:
       window translation
       → per-segment TTS
       → timing fit (pad / ≤1.20x speed-up / condense English)
       → full back-transcription QA
       → speech bed mix + ducking
       → MP4 mux + onset sync correction
       → SRT + segment JSON + review file
  → report.json
```

Source work is done once per job, even when several target languages are
requested. Languages then run in parallel.

### Window translation

Indic-Translate has no separate context field; extra context can only be passed
inside `text`. The pipeline groups **consecutive, non-overlapping** segments
into a window (default: up to 4 segments or 1,000 English characters) and
translates the window in one request. Each segment is wrapped in a stable
marker:

```text
[c001_s01] First English sentence. [/c001_s01]
[c001_s02] Second English sentence. [/c001_s02]
```

The response is parsed by marker id. A segment is accepted only when its marker
appears exactly once and the target text passes generic validation. If a marker
is missing, duplicated, or corrupted, only that segment falls back to its own
single-segment request. A one-segment window uses plain text with no markers.

Set `--translation-window-segments 1` to use isolated segment translation.

### Translation validation

Validation is generic and contains no target-language phrase list:

- the required script for the target language must be present,
- a clearly foreign Indic/Arabic script is rejected,
- `codemix` allows English words but still requires the target script,
- an untranslated English echo is rejected,
- missing numeric values produce an advisory,
- a suspicious length ratio produces an advisory.

The only sanctioned source of human-authored target text is
`--translation-overrides`, a YAML/JSON file keyed by segment id or full English
sentence. Overrides are applied per segment and recorded in the segment status.

### Timing

Every dubbed clip is kept inside its source timing window:

- short clips are padded with silence,
- long clips are time-stretched without pitch change, up to **1.20x**,
- clips that would need more than 1.20x trigger **English condensation** and a
  fresh translation instead of an over-speed segment,
- stretches above the gentle threshold (default 1.12x) also prefer English
  condensation when a shorter, content-preserving version is available.

Condensation is English-only. It must keep numbers and protected glossary terms,
must be shorter than the source, and is rejected if it changes content. If no
safe shortening exists, the segment is skipped with a logged
`speed_limit_exceeded` reason.

The acceptable speed range is 0.85x–1.20x. Settings clamp the configured
maximum to 1.20x so a CLI value cannot produce a report that claims compliance
while emitting a faster segment.

### QA

By default, every dubbed segment is back-transcribed with Indic-Transcribe in
the target language and scored with CER against the translation that was
synthesized. `--qa-mode selective` samples a fraction; `--qa-mode off` disables
the paid QA calls and is recorded as degradation. QA failures are recorded and
do not discard the translation. Opt in to regeneration with
`--retry-on-qa-failure`.

## Code map

Core pipeline modules live under `src/bodhan_dub/`:

| File | Responsibility |
| --- | --- |
| `pipeline.py` | Top-level orchestration, job report, cleanup. |
| `source.py` | Probe, VAD, ASR, segmentation, English rewrite, glossary. |
| `language.py` | One target language: voices, translation plan, segments, mux, sync. |
| `segment.py` | Per-segment state machine: translate → TTS → fit → QA. |
| `translation.py` | Window building/parsing, generic validation, overrides, fallback. |
| `text.py`, `rewrite.py` | English-only normalization, rewrite validation, shortening. |
| `timing.py` | Trim, pad, and bounded time-stretch. |
| `media.py` | FFmpeg probe/audio extraction/mux, loudness, SRT rendering. |
| `glossary.py` | English terminology extraction. |
| `voices.py` | Speaker → fixed Indic-Speak voice mapping. |
| `speaker.py`, `vad.py`, `segmentation.py` | Speaker grouping, voice activity detection, sentence boundaries. |
| `audio_mix.py`, `sync.py` | Speech bed, ducking, onset measurement/correction. |
| `qa.py` | Back-transcription policy and CER scoring. |
| `clients.py` | Bodhan clients, concurrency, retries, content-addressed cache. |
| `state.py` | Persistent resume state. |
| `report.py` | Cost, latency, quality gates, degradation, and accounting. |

Service modules live under `src/bodhan_dub/service/`:

| File | Responsibility |
| --- | --- |
| `api.py` | FastAPI routes, auth scopes, validation, signed URLs, SSE, downloads. |
| `adapters.py` | Cloud-agnostic boundaries: `ObjectStore`, `JobStore`, `JobQueue`, auth, rate limiter. |
| `auth.py` | Auth helpers (OIDC introspection / token handling). |
| `config.py` | Service config from env, redaction-safe logging helpers. |
| `models.py` | Job/task/event models and status transitions. |
| `local.py` | Local dev adapters (filesystem object store, local job store/queue, dev auth/rate limit). |
| `b2.py` | Backblaze B2 S3-compatible `ObjectStore` (production small-deploy storage). |
| `r2.py` | Cloudflare R2 `ObjectStore` (reference). |
| `cloudflare.py` | Cloudflare shim object-store adapter (reference). |
| `postgres.py` | Postgres-backed job/event/idempotency/rate-limit store. |
| `rabbitmq.py` | RabbitMQ-backed durable task queue. |
| `small.py` | Small-deploy wiring/entrypoints (`bodhan-dub-api`, `bodhan-dub-worker`). |
| `worker.py` | Worker loop, leases/cancellation, pipeline/stage task handlers. |
| `stages.py` | Staged execution task graph/handlers (`source_prep`/`source_asr`/`language`/`finalize`). |
| `validation.py` | Upload/media validation (magic bytes, ffprobe checks). |
| `users.py` | Basic-auth user management CLI (PBKDF2 password hashes in Postgres). |
| `worker.py` | Task handlers, leases, retries, checkpointing. |
| `stages.py` | Optional CPU/API stage DAG. |
| `b2.py` | Direct Backblaze B2 adapter using the S3-compatible API (prod). |
| `r2.py` | Reference Cloudflare R2 adapter; not used by `deploy/small`. |
| `cloudflare.py` | Reference Worker-shim adapters; not used by `deploy/small`. |
| `postgres.py`, `rabbitmq.py` | Durable jobs/events/idempotency/rate limits, Basic users, task delivery. |
| `auth.py`, `users.py`, `validation.py`, `config.py` | Basic/OIDC auth, user CLI, untrusted-upload checks, safe configuration. |
| `small.py` | `api` and `worker --profile cpu|api` entrypoints. |

## Outputs

```text
out/
  report.json
  transcript.en.json
  transcript.en.cleaned.json
  hi/
    video.hi.mp4
    subtitles.hi.srt
    segments.hi.json
    translations_review.hi.json
    .work/                 # only kept with --keep-intermediate or --resume
  .state/<job-id>.json     # resume state
  .cache/                  # paid API responses
```

`segments.<lang>.json` records translation provenance (`window`,
`window_fallback`, `segment`, `segment_condensed`, `resumed`), validation notes,
fit action/speed, QA result, retries, and errors.

## Resume and remix

```bash
python -m bodhan_dub --input video.mp4 --langs hi,ta --out ./out --resume
python -m bodhan_dub.remix --out ./out --langs hi,ta
```

`--resume` reuses completed translation, TTS, and QA stages from `.state`.
Remix rebuilds MP4s and subtitles from cached audio without any API calls.

## Tests

```bash
python -m pytest -q
python -m ruff check src tests
python tools/eval_gates.py --self-test
docker compose -f deploy/small/docker-compose.yml config --quiet
```

The offline suite uses fake Bodhan clients and a fake R2 client; no API keys,
live broker, or provider spend are required. It covers window translation and
fallback, generic script validation, timing fit, English rewrite safety,
segmentation, sync, audio mixing, resume, quality gates, backpressure, and
end-to-end orchestration.

## Documentation

- [`docs/CAVEATS.md`](docs/CAVEATS.md) — known trade-offs.
- [`docs/RUN_NOTES.md`](docs/RUN_NOTES.md) — operational notes.
- [`docs/OUTPUT_MIGRATION.md`](docs/OUTPUT_MIGRATION.md) — schema v1 → v2 migration.
- [`docs/DECISION_LOG.md`](docs/DECISION_LOG.md) — numbered decisions.
- [`docs/adr/`](docs/adr/) — architecture decision records.
- [`deploy/small/README.md`](deploy/small/README.md) — single-host deployment.
- [`deploy/cloudflare/README.md`](deploy/cloudflare/README.md) — reference Worker shim only.

The reference Cloudflare deployment remains described in
[`docs/adr/0009-cloudflare-reference-deployment.md`](docs/adr/0009-cloudflare-reference-deployment.md)
and [`docs/adr/0015-cloudflare-shim-implementation.md`](docs/adr/0015-cloudflare-shim-implementation.md).
The single-host path uses direct B2 instead; see
[`docs/adr/0016-small-deployment-rabbitmq-postgres-r2.md`](docs/adr/0016-small-deployment-rabbitmq-postgres-r2.md),
[`docs/adr/0017-direct-r2-object-store.md`](docs/adr/0017-direct-r2-object-store.md)
(historical), and
[`docs/adr/0018-backblaze-b2-object-store.md`](docs/adr/0018-backblaze-b2-object-store.md).
Per-user Basic auth and the removal of tenant IDs are in
[`docs/adr/0019-local-basic-auth-and-per-user-jobs.md`](docs/adr/0019-local-basic-auth-and-per-user-jobs.md).

## Limitations

- Indic-Transcribe provides no word timestamps or diarization, so timing comes
  from VAD and sentence-aware allocation.
- Speaker grouping is conservative pitch clustering capped at two by default;
  unclear evidence falls back to one voice.
- Indic-Speak voices are a fixed, consented library — no cloning.
- ASR/translation quality and voice/style availability depend on the Bodhan API
  tiers enabled for your account.
- There is no live provider, B2, RabbitMQ, or long-video smoke test in the
  repository. Those remain operator verification steps before public launch.
