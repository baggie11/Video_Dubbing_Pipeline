# Video dubbing pipeline (English → Indian languages)

A self-contained recipe that dubs an English video into any supported Indic-Speak
target language using **Bodhan models only** for speech recognition, translation
and speech synthesis. An optional OpenAI-compatible LLM is used strictly to edit
or judge the **English** side (punctuation, shortening, glossary terms, voice
style). It never writes target-language text.

The pipeline is input-agnostic: there are no per-video, per-subject or
per-language phrase tables in the source. Everything is derived from the input
video, the selected target languages and the Bodhan APIs.

## What it produces

For every requested language:

- a dubbed MP4 with the original video stream,
- an SRT subtitle track,
- `segments.<lang>.json` with one record per source segment,
- `translations_review.<lang>.json` for human review,
- a machine-readable entry in `<out>/report.json`.

Plus `<out>/transcript.en.json`, `<out>/transcript.en.cleaned.json` and the run
report.

This output is **AI-dubbed**. Indic-Speak uses a fixed library of consented
voices and does not clone the original speaker.

## Quick start

Requirements: Python 3.10+, `ffmpeg` and `ffprobe` on `PATH`.

```bash
cd examples/video_dubbing_pipeline
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
cp .env.example .env                                # fill in your own keys
```

```bash
python -m bodhan_dub \
  --input path/to/video.mp4 \
  --langs hi,ta,bn \
  --out ./out
```

Optional inputs:

```bash
--glossary glossary.yaml             # terms that must stay consistent
--voices voices.yaml                 # voice/style overrides
--translation-overrides reviewed.yaml
--code-mixed                         # Indic-Translate codemix mode
--style "news"                       # explicit Indic-Speak style
```

Keys are read from the environment (or `.env`):

```
BODHAN_TRANSCRIBE_KEY=...
BODHAN_TRANSLATE_KEY=...
BODHAN_SPEAK_KEY=...
# optional English-side LLM
LLM_BASE_URL=...
LLM_MODEL=...
LLM_API_KEY=...
```

If no LLM is configured, every LLM stage has a deterministic fallback.

## Pipeline

```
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

## Window translation

Indic-Translate has no separate context field; extra context can only be passed
inside `text`. The pipeline therefore groups **consecutive, non-overlapping**
segments into a window (default: up to 4 segments or 1,000 English characters)
and translates the window in one request. Each segment is wrapped in a stable
marker:

```
[c001_s01] First English sentence. [/c001_s01]
[c001_s02] Second English sentence. [/c001_s02]
```

The response is parsed by marker id. A segment is accepted only when its marker
is present exactly once and the target text passes generic validation. If a
marker is missing, duplicated or corrupted, only that segment falls back to its
own single-segment request. A one-segment window uses plain text with no
markers.

This gives each sentence surrounding English context while keeping a strict
mapping back to the original timing window. Window settings:

```bash
--translation-window-segments 4
--translation-window-chars 1000
```

Set `--translation-window-segments 1` to use isolated segment translation.

## Translation validation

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

## Timing and the speed limit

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

The assignment's acceptable speed range is 0.85x–1.20x. Settings clamp the
configured maximum to 1.20x so a CLI value cannot produce a report that claims
compliance while emitting a faster segment.

## QA

By default every dubbed segment is back-transcribed with Indic-Transcribe in the
target language and scored with CER against the translation that was synthesized.
`--qa-mode selective` samples a fraction; `--qa-mode off` disables the paid QA
calls. QA failures are recorded and do not discard the translation. Opt in to
regeneration with `--retry-on-qa-failure`.

## Code map

| File | Responsibility |
| --- | --- |
| `pipeline.py` | Top-level orchestration, job report, cleanup. |
| `source.py` | Probe, VAD, ASR, segmentation, English rewrite, glossary. |
| `language.py` | One target language: voices, translation plan, segments, mux, sync. |
| `segment.py` | Per-segment state machine: translate → TTS → fit → QA. |
| `translation.py` | Window building/parsing, generic validation, overrides, fallback. |
| `text.py` | English-only normalization, rewrite validation and shortening. |
| `timing.py` | Trim, pad and bounded time-stretch. |
| `media.py` | FFmpeg probe/audio extraction/mux, loudness and SRT rendering. |
| `rewrite.py` | Batched English punctuation/formatting. |
| `glossary.py` | English terminology extraction. |
| `voices.py` | Speaker → fixed Indic-Speak voice mapping. |
| `speaker.py`, `vad.py` | Deterministic speaker grouping and voice activity detection. |
| `audio_mix.py`, `sync.py` | Speech bed, ducking, onset measurement/correction. |
| `qa.py` | Back-transcription policy and CER scoring. |
| `clients.py` | Bodhan clients, concurrency, retries, content-addressed cache. |
| `state.py` | Persistent resume state. |
| `report.py` | Cost, latency and quality-target observations. |

## Outputs

```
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

`segments.<lang>.json` records translation provenance
(`window`, `window_fallback`, `segment`, `segment_condensed`, `resumed`),
validation notes, fit action/speed, QA result, retries and errors.

## Resume and remix

```bash
python -m bodhan_dub --input video.mp4 --langs hi,ta --out ./out --resume
python -m bodhan_dub.remix --out ./out --langs hi,ta
```

`--resume` reuses completed translation, TTS and QA stages from `.state`. Remix
rebuilds MP4s and subtitles from cached audio without any API calls.

## Web service and frontend (optional)

```bash
# Backend + local dev adapters + worker
python -m bodhan_dub --web --host 127.0.0.1 --port 8000

# In another shell: build the separate React/Vite frontend
cd frontend
npm install
npm run build
```

The FastAPI backend no longer contains an inline HTML page. It exposes a
durable job API (`POST /api/uploads`, `POST /api/jobs`, `GET /api/jobs/{id}`,
`POST /api/jobs/{id}/cancel`, `GET /api/jobs/{id}/downloads`, SSE events), runs a
local worker by default, and serves `frontend/dist` when present. The local
development token is `local-dev-key`; set `API_KEYS` or an OIDC introspection
endpoint for real deployments.

Uploads are presigned direct-to-object-store transfers. Before a job is queued,
the API validates object size, magic bytes and declared content type; the worker
runs `ffprobe` and rejects files with missing/unexpected streams or out-of-range
duration. Jobs, tasks and artifacts are durable and idempotent; a killed worker
is retried from the queue without publishing partial outputs.

By default a job runs through the compatibility one-shot `pipeline` task.
Set `settings.execution_mode = "stages"` in `POST /api/jobs` to use the
dependency-aware CPU/API DAG (`source_prep` → `source_asr` → per-language
`language` → `finalize`). Long inputs use windowed VAD/pitch/onset reads and
disk-backed bounded mixing, so a three-hour video follows the same quality path
as a short clip.

Production adapters live behind interfaces in `bodhan_dub.service.adapters`.
The reference deployment is Cloudflare (Containers, Queues, R2 and Durable
Objects) through `bodhan_dub.service.cloudflare`; a typed Worker shim and local
`wrangler dev` contract checks are under [`deploy/cloudflare`](deploy/cloudflare).
See [`docs/adr/0009-cloudflare-reference-deployment.md`](docs/adr/0009-cloudflare-reference-deployment.md)
and [`docs/adr/0015-cloudflare-shim-implementation.md`](docs/adr/0015-cloudflare-shim-implementation.md).

For a single host, [`deploy/small`](deploy/small) runs FastAPI, `worker-cpu` and
`worker-api` with RabbitMQ, Postgres and Cloudflare R2 through its
S3-compatible API (no Worker). It needs no AWS/S3 account and no Kubernetes;
see [`docs/adr/0016-small-deployment-rabbitmq-postgres-r2.md`](docs/adr/0016-small-deployment-rabbitmq-postgres-r2.md)
and [`docs/adr/0017-direct-r2-object-store.md`](docs/adr/0017-direct-r2-object-store.md).
Report files now carry `output_version: 2`; see [`docs/OUTPUT_MIGRATION.md`](docs/OUTPUT_MIGRATION.md).

Offline calibration and load checks are available through
`python tools/eval_gates.py --self-test` and `tests/test_load.py`.

## Tests

```bash
python -m pytest -q
```

The offline suite uses fake Bodhan clients; no API keys or spend are required.
It covers window translation and fallback, generic script validation, timing fit,
English rewrite safety, segmentation, sync, audio mixing, resume and end-to-end
orchestration.

## Limitations

See [`docs/CAVEATS.md`](docs/CAVEATS.md). The main trade-offs are:

- Indic-Transcribe provides no word timestamps or diarization, so timing comes
  from VAD and sentence-aware allocation.
- Speaker grouping is conservative pitch clustering capped at two by default;
  unclear evidence falls back to one voice.
- Indic-Speak voices are a fixed, consented library — no cloning.
- ASR/translation quality and voice/style availability depend on the Bodhan API
  tiers enabled for your account.
