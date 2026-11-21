# Agentic video dubbing (English → Indian languages)

A self-contained Cookbook recipe that dubs an English video into any Indic-Speak language using **only Bodhan models** for speech recognition, translation and speech synthesis. An optional general-purpose LLM is used strictly for English-side planning/judgment; deterministic fallbacks cover every LLM stage. It produces a dubbed MP4, SRT subtitles, a per-segment JSON and a machine-readable run report for every requested language.

This output is **AI-dubbed**. Indic-Speak uses a fixed library of consented voices and does not clone the original speaker.

## Architecture

```mermaid
flowchart LR
    V["Input Video<br/>MP4 / MOV / MKV / WebM"]
    F["FFmpeg<br/>Probe + 16 kHz Mono WAV"]
    VAD["Energy VAD<br/>Speech Intervals + Pitch Proxy"]
    CH["Chunk Builder<br/>≤ 30s, Silence-aware"]
    STT["Indic-Transcribe<br/>BODHAN_TRANSCRIBE_KEY"]
    SEG["Segmenter<br/>Sentence-aware Deterministic<br/>Optional LLM, VAD-snapped Timings"]
    IR["Shared Intermediate<br/>transcript.en.json + Segment IDs"]
    GLOSS["Glossary Builder<br/>Regex/LLM English Terms + User YAML"]
    VOICE["Voice Policy<br/>Presenter Count + User Choice"]
    STATE["Job State<br/>Per-segment Resume"]
    LANG{"Per-language Workers<br/>Bounded Segment Concurrency"}

    TR["Indic-Translate<br/>Stage Retry + Cache<br/>BODHAN_TRANSLATE_KEY"]
    TTS["Indic-Speak<br/>Stage Retry + Audio Validation<br/>BODHAN_SPEAK_KEY"]
    FIT["Duration Fit<br/>Bounded Stretch / Condense / Pad"]
    QA["Level-1 Audio Check<br/>+ Selective ASR QA + Rule-based CER"]
    MIX["Audio Mix<br/>Duck Original Speech, Normalize Dubs"]
    MUX["FFmpeg Mux<br/>SRT + JSON"]
    ACC["ApiEvent Ledger<br/>Cache / Retry / Cost"]
    R["report.json + job_summary"]

    LLM[("OpenAI-compatible LLM<br/>LLM_BASE_URL / MODEL / KEY")]

    V --> F --> VAD --> CH --> STT --> SEG --> IR --> GLOSS --> VOICE --> STATE --> LANG
    LANG --> TR --> TTS --> FIT --> QA --> MIX --> MUX --> R
    STATE -. "Resume" .-> LANG
    TR -. "events" .-> ACC
    TTS -. "events" .-> ACC
    STT -. "events" .-> ACC
    QA -. "events" .-> ACC
    ACC --> R

    LLM -. "Optional split" .-> SEG
    LLM -. "Term extraction" .-> GLOSS
    LLM -. "English condensation" .-> FIT
    LLM -. "Style choice" .-> VOICE
```

| Stage | What it does |
| --- | --- |
| Ingest | `ffprobe` reads duration/streams; ffmpeg extracts 16 kHz mono WAV. |
| VAD | Adaptive energy detector with hysteresis returns speech intervals; a spectral-centroid/ZCR proxy feeds 2-way speaker clustering with a separation guard. |
| Chunking | Intervals are packed into ≤ 26 s chunks (hard cap 30 s), split at silence gaps, never mid-word. |
| Transcribe | Each chunk goes to Indic-Transcribe with `language=en`; results are content-addressed in `.cache/transcribe` by language and WAV bytes. |
| Segmentation | Deterministic sentence-aware splitting is the default. It merges short fragments, splits overlong sentences, prefers VAD silence boundaries and snaps starts to speech onsets. The optional LLM splitter is validated by token coverage and falls back to the deterministic path. |
| Glossary | Deterministic regex extraction finds names/acronyms/numbers/units; the optional LLM can propose terms; user YAML can add more. Hints are sorted before use so cache keys are stable. Only English source text is annotated. |
| Voice policy | Two detected presenters switch automatically between male and female library voices; one presenter uses one voice, defaulting to Anitha for Tamil. |
| Per language | Bounded segment workers run translation → synthesis → level-1 audio validation → selective ASR QA → timing fit. Each stage has its own retry budget. A failed stage never repeats a successful earlier stage; languages and segments are isolated. |
| Mix/mux | Dubbed clips are normalized to −16 LUFS as a group and placed at source timestamps. The original bed is kept at 0.7 gain for music/effects, but **every source speech window** (including skipped segments) is ducked to ≈−33 dB with 150 ms padded cross-fades. The mix is peak-limited before muxing. |

## Workflow

```mermaid
flowchart TD
  A[Start] --> B[Probe + extract audio]
  B --> C[VAD → chunks]
  C --> D[Indic-Transcribe per chunk<br/>shared across target languages]
  D --> E[Shared transcript.en.json<br/>sentence-aware segments + IDs]
  E --> F[Language worker<br/>bounded segment concurrency]
  F --> G[Indic-Translate<br/>stage retry + cache]
  G --> H[Indic-Speak<br/>stage retry + cache]
  H --> I[Level-1 audio validation<br/>file / duration / silence / clipping]
  I -- fail --> H
  I -- pass --> J[Duration fit]
  J -- "speech > 1.20x slot" --> K[English condense<br/>then translate + synthesize again]
  K --> G
  J -- "0.85x–1.20x / short" --> L{Selective ASR QA?}
  L -- no --> P[Place on timeline]
  L -- yes --> M[Indic-Transcribe back-transcription<br/>own stage retry]
  M --> N[CER / similarity / repetition / length]
  N -- fail --> O[QA_FAILED flag<br/>no TTS repeat by default]
  N -- pass --> P
  O --> P
  P --> Q[Ordered assembly → mix → mux → SRT]
  Q --> R{All languages done?}
  R -- no --> F
  R -- yes --> S[report.json + api_accounting + exit code]
```

Transport retries use exponential backoff with jitter for `429`/`5xx` and honour `Retry-After`; stage retries are independent for translation, TTS and ASR QA. `full` QA back-transcribes every segment, `selective` (default) checks flagged segments plus a deterministic sample, and `off` skips paid ASR QA while retaining level-1 audio validation. Every segment records its stage, retries, fit decision, validation and QA result in `segments.<lang>.json`.

## Where the LLM is used, and why

| Decision point | What it decides | Fallback |
| --- | --- | --- |
| Sentence segmentation | Optional re-split of English chunk text for dubbing | Punctuation split |
| Glossary extraction | Which English names, acronyms, numbers and terms must stay consistent | Regex extraction of acronyms, numbers+units, proper nouns |
| Duration overflow | Optional shorter **English source** when speech cannot fit within 1.20× | Deterministic 70% word truncation |
| Voice style | Neutral / lecture / news style from the allowed list | `educational lecture` |

The LLM never writes or rewrites Indian-language text, never transcribes audio and never generates speech. All target text comes from Indic-Translate. QA is **not** LLM-driven: it uses rule-based CER, repetition and length checks on Indic-Transcribe back-transcription. Every LLM call is defensive: malformed JSON, timeouts and provider differences fall back to the deterministic path. Set `--no-llm` to disable the LLM entirely.

## Bodhan models used

| Model | Endpoint | Key | Settings |
| --- | --- | --- | --- |
| Indic-Transcribe | `POST /v1/audio/transcriptions` | `BODHAN_TRANSCRIBE_KEY` | `model=indic-transcribe`, `language=en` for source, target code for QA back-transcription; WAV, ≤ 30 s |
| Indic-Translate | `POST /translate` (falls back to `POST /v1/chat/completions` with `model=indic-translate` if that route is not deployed) | `BODHAN_TRANSLATE_KEY` | `target_language`, `script=native` or `codemix` with `--code-mixed`; checks `truncated` / `finish_reason=length`; adjusts `max_output_tokens` |
| Indic-Speak | `POST /v1/audio/speech` | `BODHAN_SPEAK_KEY` | `model=indic-speak`, documented voice name, `instructions` JSON with `lang` and optional `style` |

There is no source-language field on `/translate` and no generation controls; the recipe follows the documented contract. The chat transport is the equivalent documented route and is selected automatically once a `404`/`405` is seen from `/translate`. `BODHAN_API_KEY` is declared in `.env.example` only as an optional fallback and for Cookbook validator compatibility.

## Code map

| Module | Responsibility |
| --- | --- |
| `src/bodhan_dub/config.py` | `Settings`, key lookup, language/voice libraries, cost constants and path coercion. |
| `src/bodhan_dub/clients.py` | Bodhan API clients, transport retry/backoff, versioned SHA-256 cache and the optional LLM client. |
| `src/bodhan_dub/accounting.py` | Per-event API ledger: logical operations, provider requests, billable calls, cache hits, retries and cost. |
| `src/bodhan_dub/retries.py` | Independent stage retry helper, retryable/non-retryable classification and rate-limit-aware backoff. |
| `src/bodhan_dub/audio_validation.py` | Level-1 file/duration/silence/clipping/truncation checks for every generated clip. |
| `src/bodhan_dub/state.py` | Persistent job/segment state machine for `--resume`. |
| `src/bodhan_dub/vad.py` | Speech detection, pitch proxy and the speaker-separation guard. |
| `src/bodhan_dub/segmentation.py` | ASR chunking, punctuation split, validated optional LLM split and timing allocation. |
| `src/bodhan_dub/glossary.py` | Deterministic/LLM term extraction and stable English-side hints. |
| `src/bodhan_dub/voices.py` | Presenter-count-aware voice selection and override resolution. |
| `src/bodhan_dub/pipeline.py` | Stage orchestration, per-language workers, retries, mix calls and report assembly. |
| `src/bodhan_dub/audio_mix.py` | Speech-bus normalization, original-speech ducking and final mix. |
| `src/bodhan_dub/media.py` | ffmpeg/ffprobe helpers, WAV I/O, loudness normalization and muxing. |
| `src/bodhan_dub/sync.py` | Speech-onset retiming and independent A/V alignment measurement. |
| `src/bodhan_dub/qa.py` | Selective QA policy plus rule-based CER, similarity, repetition and length checks. |
| `src/bodhan_dub/report.py` | Machine-readable `report.json` schema, job summary and cost accounting. |
| `src/bodhan_dub/remix.py` | Offline MP4 rebuild from cache and segment metadata. |
| `src/bodhan_dub/__main__.py` | Stable CLI interface. |
| `src/bodhan_dub/webui.py` | Thin FastAPI UI over the same pipeline core. |

## Setup

System requirements: Python 3.10+, `ffmpeg` and `ffprobe` on `PATH`.

```bash
git clone <your-fork-of-cookbook>
cd Bodhan-AI-Cookbook/examples/video_dubbing_pipeline
python -m venv .venv && source .venv/bin/activate     # Windows: .venv\Scripts\activate
pip install -r requirements.txt -r requirements-dev.txt
cp .env.example .env                                  # fill in your own keys
```

Keys are read only from the environment (`python-dotenv` loads the local `.env` for convenience). Never commit `.env`.

Docker alternative:

```bash
docker build -t bodhan-dub .
docker run --rm --env-file .env -v "%cd%:/work" bodhan-dub \
  --input /work/demo.mp4 --langs hi,ta,bn --out /work/out
```

## Run

The required command interface is stable:

```bash
python -m bodhan_dub \
  --input path/to/video.mp4 \
  --langs hi,ta,bn \
  --out ./out \
  [--glossary glossary.yaml] [--voices voices.yaml] [--code-mixed] [--voice-gender female|male]
```

Recommended production invocation (deterministic, selective QA, resumable):

```bash
python -m bodhan_dub \
  --input path/to/video.mp4 --langs hi,ta,bn --out ./out_prod \
  --no-llm --qa-mode selective --qa-sample-rate 0.25 \
  --max-workers 4 --max-segment-workers 4 \
  --keep-intermediate --job-id my-job-001
```

To resume that exact job after an interruption, add `--resume --job-id my-job-001`.

Optional flags: `--style`, `--voice-gender`, `--max-workers`, `--max-segment-workers`, `--no-llm`, `--cache-dir`, `--work-dir`, `--log-level`, `--keep-intermediate`, `--force`, `--resume`, `--job-id`.

QA controls: `--qa-mode {full,selective,off}` (default `selective`), `--qa-sample-rate` (default `0.25`), `--qa-sampling {stratified,random}`, `--qa-seed`, and `--retry-on-qa-failure` (off by default so QA failure never repeats TTS).

Retry controls: `--max-transcribe-attempts`, `--max-translate-attempts`, `--max-synth-attempts`, `--retry-base-delay`, `--retry-max-delay`. Segmentation controls: `--min-segment-s`, `--max-segment-s`, `--max-text-chars`, `--silence-threshold-s`, `--boundary-padding-s`.

`--voice-gender` selects the voice when only one presenter is detected; it defaults to `female` (Anitha for Tamil).

LLM planning is optional. Set `LLM_MODEL` to a model available on your `LLM_BASE_URL` endpoint; the tested text model is `qwen/qwen3.8-27b`. An invalid model, timeout or malformed response is logged and the pipeline continues on deterministic fallbacks. Use `--no-llm` when you want no LLM calls at all; the final Tamil deliverable was produced this way.

If a run was partial (budget/rate limits) or you changed the audio mix, rebuild the MP4s **without any API calls** from the cached audio and segment metadata:

```bash
python -m bodhan_dub.remix --out ./out [--langs hi,ta,bn]
```

This reuses `out/.cache/speak`, `segments.<lang>.json` and `transcript.en.json`; subtitles and reports are left intact and `report.json` gains a `run.remix` record.

### Current sample outputs

| Directory | Meaning |
| --- | --- |
| `out_ta_deterministic_final/` | Latest complete Tamil deliverable: 13/13 segments, Anitha only, `--no-llm`, 0 live API calls and ₹0 new spend on its final rebuild. |
| `out_ta_refresh/` | Earlier complete 13/13 Tamil run and source of the cache reused by the final rebuild. |
| `out_ta_single_voice/` | Earlier complete 13/13 Tamil output using the explicit single-voice preset. |
| `out_ta_llm/` | Partial experiment: LLM re-split the sample into 49 segments, hit the Bodhan budget cap and dubbed only 8/41. Kept for the decision log, not a deliverable. |
| `out/` | Original hi/ta/bn run; partial because of earlier budget/rate limits. Do not overwrite. |

All generated media directories are git-ignored. Cache entries are content-addressed under `<out>/.cache/{transcribe,translate,speak}`; transcript ordering and glossary hints are normalized so cache keys stay stable across reruns.

Demo input (link only; do not commit media): [Class 9 mathematics lesson](https://media.classroom.bodhan.ai/course_videos/board/ap_9_mathematics__ch06__period-01/English.mp4?Expires=1799836079&KeyName=classroom-media-signed-key&Signature=5kOByxlA7ocgBg7QmpegTU6loZk=).

Web UI (same pipeline core):

```bash
python -m bodhan_dub.webui --host 127.0.0.1 --port 8000
# or: python -m bodhan_dub --web --port 8000
```

Open `http://127.0.0.1:8000`, upload a video, pick languages and the single-presenter voice, then watch structured logs live; download the MP4/SRT/JSON/report when the job finishes. The web UI stores uploads and outputs under `web_outputs/<job-id>/` (git-ignored).

### Output layout

```
out/
  report.json
  transcript.en.json
  hi/
    video.hi.mp4
    subtitles.hi.srt
    segments.hi.json
  ta/ ...
```

`report.json` contains per-language status, `speaker_count`, `voice_policy`, `voice_gender_choice`, `voices_used`, per-segment stage/retries/audio-validation/QA, legacy API counters, a detailed `api_accounting` event ledger and a `job_summary` table (calls by stage, cache hit ratio, retry rate, failure rates, cost per minute/language and processing time). Intermediate state is written to `out/.state/<job-id>.json` and reused by `--resume`. The process exits non-zero if any language failed, but writes partial outputs and the report for every language attempted.

### Optional YAML files

```yaml
# glossary.yaml
terms: [Pythagoras, theorem, 3.14, GPS]
preserve:
  GPS: "Global Positioning System"
```

```yaml
# voices.yaml — optional override; speaker 0 = lower-pitch/male, 1 = higher-pitch/female
hi:
  male: Amit
  female: Kavya
speaker_1:
  ta:
    female: Anitha
```

## Timing, speakers and silence

Indic-Transcribe returns text only, with no word timestamps, and other ASR models are forbidden. Timing therefore comes from **VAD intervals and chunk boundaries**: speech windows are detected from the audio, chunks are transcribed, and each English sentence receives a sub-window proportional to its character count. Because chunk boundaries are placed on silence, non-speech stretches stay non-speech and are never narrated.

Indic-Transcribe has no diarization. A coarse pitch proxy clusters segments into up to two groups. If two presenters are detected, the lower-pitch group uses the male voice and the higher-pitch group uses the female voice automatically (for Tamil: Arun and Anitha). If only one presenter is detected, one voice is used throughout: Anitha for Tamil by default, or the voice selected with `--voice-gender`. A separation guard collapses ambiguous single-presenter pitch variation into one voice. Explicit per-speaker choices in `voices.yaml` still take precedence; `voices.single_ta.yaml` is an opt-in preset that forces Anitha regardless of detection. Voices are never cloned or imitated.

If translated speech is more than 1.20× its slot, the English source is shortened by deterministic 70% word truncation, or by the optional LLM, then re-translated and re-synthesized. Within 0.85×–1.20× the audio is time-stretched (pitch-preserving). Shorter audio is padded with silence rather than sped up. Every decision is logged.

## Quality targets and report

| Check | How it is measured |
| --- | --- |
| Segment start within ±300 ms | Segment starts are snapped to measured speech onsets; offset is measured from waveforms on the speech-only bus (10 ms frames) and cross-checked with ffprobe stream start times. |
| Speed change 0.85×–1.20× | Stretch is clamped; violations counted in `report.json`. |
| Coverage | Every segment is dubbed or skipped with a logged reason. |
| Content fidelity | Level-1 audio validation runs on every clip. Indic-Transcribe back-transcription is used by `full` QA, flagged segments and a deterministic sample in `selective` QA; CER, similarity, repetition and length are stored per checked segment. |
| Total length ±100 ms | ffmpeg mux is bounded to the probed input duration. |
| Loudness −16 LUFS ±1 | Speech bus is normalized before mixing. Original speech is ducked to ≈−33 dB across all VAD speech windows, including skipped segments. |
| Runtime | 5 min × 3 languages targeted under 30 min on hosted APIs; measured per run. |

Missed targets are reported with the reason rather than hidden.

## Tests

```bash
pytest -q
```

Unit tests cover chunking, sentence-aware segmentation, timing allocation, stretch bounds, audio validation, selective QA sampling, CER/similarity/repetition checks, cache hits/misses and invalidation, stage retry isolation, rate-limit handling, job-state recovery, cost accounting, stable glossary ordering, speaker separation, voice policy, multi-language ASR reuse, segment ordering, speech-onset sync measurement and A/V stream alignment. `test_smoke.py` and `test_pipeline_prod.py` generate synthetic videos and run the whole pipeline offline with fake Bodhan clients. All automated tests are mocked and never spend API credit. With real keys and a 30-second clip, set `RUN_LIVE_SMOKE=1 SMOKE_VIDEO=path/to/clip.mp4` to run the hosted end-to-end smoke test.

## Cost and runtime

Billed work is recorded in `report.json`: Indic-Transcribe at ₹0.10 per input audio minute (source chunks plus QA back-transcription), Indic-Translate at ₹0.20 per 10k output tokens, Indic-Speak at ₹6 per 10k input characters. `api_accounting` records one event per operation with job/segment/language, model, attempt, cache hit/miss, provider-request flag, billable flag, latency, input/output size and estimated cost; `job_summary` rolls these up. Logical operations, actual provider requests and billable calls are counted separately, so cache hits and transport retries are not confused with successful unique work. Languages and segments run under bounded concurrency with a shared API semaphore, and versioned content-hash caching makes reruns cheap.

## Known limitations

- Energy VAD is lighter than a neural VAD; very noisy or music-heavy inputs may produce fewer, longer segments. Loudness/music-heavy scenes are ducked rather than separated.
- Two-speaker clustering is a heuristic; more than two speakers may share a voice. Switching to a male voice or two voices needs cached audio for that voice; otherwise new Indic-Speak calls and budget are required.
- Back-transcription CER is an approximate fidelity signal for Indic scripts; native-speaker review remains valuable.
- Style control in Indic-Speak is preview-quality, so the neutral/lecture style is the default.
- Resume depends on artifacts under `<out>/<lang>/.work`; use `--keep-intermediate` or `--resume` on the first run. If those artifacts were removed, a resumed run still avoids paid calls through the content cache but must regenerate WAVs offline.
- Audio-level validation detects file/duration/silence/clipping problems, not semantic mismatches; `selective` and `off` QA therefore trade some semantic assurance for lower ASR cost. Use `full` for evaluation.
- Indic-OCR on-screen text translation, demucs-style vocal separation and code-mixed mode are out of scope except for the simple `--code-mixed` translation flag.

## Engineering log

- `docs/DECISION_LOG.md` — chronological decisions, alternatives and rationale (including the audio-mix correction).
- `docs/CAVEATS.md` — known limitations and operational caveats.
- `docs/RUN_NOTES.md` — metrics, failures and remediation for the sample video run.

## AI assistance

This recipe was written with an AI coding assistant for scaffolding, API-client code, tests and documentation. All design decisions, model choices and trade-offs are documented above and every line is explainable by the author.
