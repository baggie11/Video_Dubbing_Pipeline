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

<<<<<<< HEAD
=======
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

## Web service

### Local development

The original CLI entry point also starts the local web backend:

```bash
python -m bodhan_dub --web --host 127.0.0.1 --port 8000
```
>>>>>>> origin/transfer-ready

In another shell, build the separate React/Vite frontend:

```bash
cd frontend
npm ci
npm run build
```

The backend serves `frontend/dist` when present. The local development token is
`local-dev-key`; set `API_KEYS` or `OIDC_INTROSPECTION_URL` for real
deployments.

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
required for status, events, and downloads. OIDC uses RFC 7662 introspection;
tokens are cached by SHA-256 digest and are never logged.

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
r2           inputs, intermediates, outputs (direct S3-compatible API)
```

No Kubernetes and no AWS/S3 billing account are required. The Cloudflare Worker
under [`deploy/cloudflare`](deploy/cloudflare) is **reference code only** and
is not used by this stack.

Setup:

```bash
cp .env.example .env
# fill in POSTGRES_*, RABBITMQ_*, R2_*, API_KEYS or OIDC_*, BODHAN_*, LLM_*
docker compose -f deploy/small/docker-compose.yml config
docker compose -f deploy/small/docker-compose.yml up --build -d
```

Required object-storage settings:

| Variable | Purpose |
| --- | --- |
| `R2_ACCOUNT_ID` | Cloudflare account id used to build the S3 endpoint |
| `R2_ACCESS_KEY_ID` | R2 API token access key id |
| `R2_SECRET_ACCESS_KEY` | R2 API token secret access key |
| `R2_BUCKET_NAME` | Bucket holding inputs, intermediates, and outputs |

`R2_REGION` defaults to `auto`; `R2_ENDPOINT_URL` can override the derived
endpoint. `CF_SHIM_URL` and `CF_SHIM_TOKEN` are not required by this stack.

Create the R2 token with Object Read & Write scoped to the artifact bucket only.
Because browser uploads go directly to a presigned R2 URL, configure bucket CORS
for the UI origin with `GET`, `PUT`, `HEAD`, and the `content-type` header. See
[`deploy/small/README.md`](deploy/small/README.md) for the full CORS example and
operational notes.

For API access, either set an OIDC introspection endpoint or use API keys of
the form `key[:user[:tenant[:scope1|scope2]]]`, for example:

```text
API_KEYS=local-dev-key:alice:tenant-a:jobs:read|jobs:write
```

Leave OIDC unset only for local/dev use.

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
| `adapters.py` | Cloud-agnostic boundaries: `ObjectStore`, `JobStore`, `JobQueue`, auth. |
| `api.py` | FastAPI routes, auth scopes, validation, signed URLs, SSE. |
| `worker.py` | Task handlers, leases, retries, checkpointing. |
| `stages.py` | Optional CPU/API stage DAG. |
| `r2.py` | Direct Cloudflare R2 adapter using the S3-compatible API. |
| `cloudflare.py` | Reference Worker-shim adapters; not used by `deploy/small`. |
| `postgres.py`, `rabbitmq.py` | Durable job/rate-limit state and task delivery. |
| `auth.py`, `validation.py`, `config.py` | OIDC, untrusted-upload checks, safe configuration. |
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
The single-host path uses direct R2 instead; see
[`docs/adr/0016-small-deployment-rabbitmq-postgres-r2.md`](docs/adr/0016-small-deployment-rabbitmq-postgres-r2.md)
and [`docs/adr/0017-direct-r2-object-store.md`](docs/adr/0017-direct-r2-object-store.md).

## Limitations

- Indic-Transcribe provides no word timestamps or diarization, so timing comes
  from VAD and sentence-aware allocation.
- Speaker grouping is conservative pitch clustering capped at two by default;
  unclear evidence falls back to one voice.
- Indic-Speak voices are a fixed, consented library — no cloning.
- ASR/translation quality and voice/style availability depend on the Bodhan API
  tiers enabled for your account.
- There is no live provider, R2, RabbitMQ, or long-video smoke test in the
  repository. Those remain operator verification steps before public launch.
