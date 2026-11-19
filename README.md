# Agentic video dubbing (English → Indian languages)

A self-contained Cookbook recipe that dubs an English video into any Indic-Speak language using **only Bodhan models** for speech recognition, translation and speech synthesis, with a general-purpose LLM used strictly as the workflow's brain. It produces a dubbed MP4, SRT subtitles, a per-segment JSON and a machine-readable run report for every requested language.

This output is **AI-dubbed**. Indic-Speak uses a fixed library of consented voices and does not clone the original speaker.

## Architecture

```mermaid
flowchart LR
    V["Input Video<br/>MP4 / MOV / MKV / WebM"]
    F["FFmpeg<br/>Probe + 16 kHz Mono WAV"]
    VAD["Energy VAD<br/>Speech Intervals + Pitch Proxy"]
    CH["Chunk Builder<br/>≤ 30s, Silence-aware"]
    STT["Indic-Transcribe<br/>BODHAN_TRANSCRIBE_KEY"]
    SEG["Segmenter<br/>LLM Sentence Split + Proportional Timings"]
    GLOSS["Glossary Builder<br/>LLM English Terms + User YAML"]
    LANG{"Per-language Workers<br/>Parallel, Isolated"}

    TR["Indic-Translate<br/>BODHAN_TRANSLATE_KEY"]
    TTS["Indic-Speak<br/>BODHAN_SPEAK_KEY"]
    FIT["Duration Fit<br/>Bounded Stretch / Condense / Pad"]
    QA["Back-transcribe + CER<br/>Indic-Transcribe"]
    MIX["Audio Mix<br/>Duck Original Bed, Normalize -16 LUFS"]
    MUX["FFmpeg Mux<br/>SRT + JSON"]
    R["report.json"]

    LLM[("OpenAI-compatible LLM<br/>LLM_BASE_URL / MODEL / KEY")]

    V --> F --> VAD --> CH --> STT --> SEG --> GLOSS --> LANG
    LANG --> TR --> TTS --> FIT --> QA --> MIX --> MUX --> R

    LLM -. "Judgment only" .-> SEG
    LLM -. "Judgment only" .-> GLOSS
    LLM -. "Judgment only" .-> FIT
    LLM -. "Judgment only" .-> QA
```

| Stage | What it does |
| --- | --- |
| Ingest | `ffprobe` reads duration/streams; ffmpeg extracts 16 kHz mono WAV. |
| VAD | Adaptive energy detector with hysteresis returns speech intervals; a spectral-centroid/ZCR proxy feeds 2-way speaker clustering. |
| Chunking | Intervals are packed into ≤ 26 s chunks (hard cap 30 s), split at silence gaps, never mid-word. |
| Transcribe | Each chunk goes to Indic-Transcribe with `language=en`; results are cached by audio byte hash. |
| Segmentation | The LLM splits English chunk text into sentences; a strict token-coverage check falls back to punctuation splitting. Timestamps are allocated by character count inside the chunk window. |
| Glossary | The LLM names English terms/numbers/acronyms; user YAML can add terms. Only English source text is annotated. |
| Per language | Translation → synthesis → timing fit → QA, with per-segment retries and per-language failure isolation. |
| Mix/mux | Dubbed clips are normalized to −16 LUFS as a group, placed at source timestamps, mixed over the original non-speech bed, then muxed. **Every source speech window** (including skipped segments) is ducked to ≈−33 dB so the original speech is inaudible, while music/effects remain at 0.7 gain. |

## Workflow

```mermaid
flowchart TD
  A[Start] --> B[Probe + extract audio]
  B --> C[VAD → chunks]
  C --> D[Indic-Transcribe per chunk]
  D --> E{Transcript OK?}
  E -- no --> D
  E -- yes --> F[LLM sentence split<br/>fallback: punctuation]
  F --> G[Glossary: LLM + YAML]
  G --> H[Language worker]
  H --> I[Indic-Translate segment]
  I --> J{truncated?}
  J -- yes --> K[Retry with larger max_output_tokens]
  K --> I
  J -- no --> L[Indic-Speak segment]
  L --> M{Duration fit}
  M -- "speech > 1.20x slot" --> N[LLM condenses ENGLISH only → retranslate → re-synth]
  N --> L
  M -- "0.85x–1.20x" --> O[Time-stretch to slot]
  M -- "short" --> P[Pad with silence]
  O --> Q[Back-transcribe with Indic-Transcribe]
  P --> Q
  Q --> R{QA: CER / repeat / omission}
  R -- fail --> S{attempts left?}
  S -- yes --> N
  S -- no --> T[Accept with QA flag]
  R -- pass --> U[Place on timeline]
  T --> U
  U --> V[Mix + loudness + mux + SRT]
  V --> W{All languages done?}
  W -- no --> H
  W -- yes --> X[report.json + exit code]
```

Retries use exponential backoff with jitter for `429`/`5xx` (and one retry for `401`), with a shared concurrency semaphore. Every segment records its attempts, fit decision and QA result in `segments.<lang>.json`.

## Where the LLM is used, and why

| Decision point | What it decides | Fallback |
| --- | --- | --- |
| Sentence segmentation | Where English chunk text should be split for dubbing | Punctuation/regex split |
| Glossary extraction | Which English names, acronyms, numbers and terms must stay consistent | Regex extraction of acronyms, numbers+units, proper nouns |
| Duration overflow | How to shorten the **English source** when speech cannot fit within 1.20× | Deterministic 70% word truncation |
| Voice style | Neutral / lecture / news style from the allowed list | `educational lecture` |
| QA interpretation | Whether to retry a flagged segment | Deterministic CER/repetition thresholds |

The LLM never writes or rewrites Indian-language text, never transcribes audio and never generates speech. All target text comes from Indic-Translate. Every LLM call is defensive: malformed JSON, timeouts and provider differences fall back to the deterministic path. Set `--no-llm` to disable the LLM entirely.

## Bodhan models used

| Model | Endpoint | Key | Settings |
| --- | --- | --- | --- |
| Indic-Transcribe | `POST /v1/audio/transcriptions` | `BODHAN_TRANSCRIBE_KEY` | `model=indic-transcribe`, `language=en` for source, target code for QA back-transcription; WAV, ≤ 30 s |
| Indic-Translate | `POST /translate` (falls back to `POST /v1/chat/completions` with `model=indic-translate` if that route is not deployed) | `BODHAN_TRANSLATE_KEY` | `target_language`, `script=native` or `codemix` with `--code-mixed`; checks `truncated` / `finish_reason=length`; adjusts `max_output_tokens` |
| Indic-Speak | `POST /v1/audio/speech` | `BODHAN_SPEAK_KEY` | `model=indic-speak`, documented voice name, `instructions` JSON with `lang` and optional `style` |

There is no source-language field on `/translate` and no generation controls; the recipe follows the documented contract. The chat transport is the equivalent documented route and is selected automatically once a `404`/`405` is seen from `/translate`. `BODHAN_API_KEY` is declared in `.env.example` only as an optional fallback and for Cookbook validator compatibility.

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

Optional flags: `--style`, `--voice-gender`, `--max-workers`, `--no-llm`, `--cache-dir`, `--work-dir`, `--log-level`, `--keep-intermediate`, `--force`. `--voice-gender` selects the voice when only one presenter is detected; it defaults to `female` (Anitha for Tamil).

If a run was partial (budget/rate limits) or you changed the audio mix, rebuild the MP4s **without any API calls** from the cached audio and segment metadata:

```bash
python -m bodhan_dub.remix --out ./out [--langs hi,ta,bn]
```

This reuses `out/.cache/speak`, `segments.<lang>.json` and `transcript.en.json`; subtitles and reports are left intact and `report.json` gains a `run.remix` record.

Demo input (link only; do not commit media): [Class 9 mathematics lesson](https://media.classroom.bodhan.ai/course_videos/board/ap_9_mathematics__ch06__period-01/English.mp4?Expires=1799836079&KeyName=classroom-media-signed-key&Signature=5kOByxlA7ocgBg7QmpegTU6loZk=).

Web UI (same pipeline core):

```bash
python -m bodhan_dub.webui --host 127.0.0.1 --port 8000
# or: python -m bodhan_dub --web --port 8000
```

Open `http://127.0.0.1:8000`, upload a video, pick languages and watch structured logs live; download the MP4/SRT/JSON/report when the job finishes. The web UI stores uploads and outputs under `web_outputs/<job-id>/` (git-ignored).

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

`report.json` contains per-language status, per-segment timing/retries/QA, API usage, cost in INR and observed quality targets. The process exits non-zero if any language failed, but writes partial outputs and the report for every language attempted.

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

If translated speech is more than 1.20× its slot, the LLM shortens the English source and the segment is re-translated and re-synthesized. Within 0.85×–1.20× the audio is time-stretched (pitch-preserving). Shorter audio is padded with silence rather than sped up. Every decision is logged.

## Quality targets and report

| Check | How it is measured |
| --- | --- |
| Segment start within ±300 ms | Segment starts are snapped to measured speech onsets; offset is measured from waveforms on the speech-only bus (10 ms frames) and cross-checked with ffprobe stream start times. |
| Speed change 0.85×–1.20× | Stretch is clamped; violations counted in `report.json`. |
| Coverage | Every segment is dubbed or skipped with a logged reason. |
| Content fidelity | Each dubbed clip is back-transcribed with Indic-Transcribe; character error rate vs the translation is stored per segment. |
| Total length ±100 ms | ffmpeg mux is bounded to the probed input duration. |
| Loudness −16 LUFS ±1 | Speech bus is normalized before mixing; original speech is suppressed across all VAD speech windows. |
| Runtime | 5 min × 3 languages targeted under 30 min on hosted APIs; measured per run. |

Missed targets are reported with the reason rather than hidden.

## Tests

```bash
pytest -q
```

Unit tests cover chunking, sentence splitting, timing allocation, stretch bounds, CER/repetition checks, client caching, speech-onset sync measurement and A/V stream alignment. `test_smoke.py` generates a 3-second synthetic video and runs the whole pipeline offline with fake Bodhan clients. With real keys and a 30-second clip, set `RUN_LIVE_SMOKE=1 SMOKE_VIDEO=path/to/clip.mp4` to run the hosted end-to-end smoke test.

## Cost and runtime

Billed work is recorded in `report.json`: Indic-Transcribe at ₹0.10 per input audio minute (source chunks plus QA back-transcription), Indic-Translate at ₹0.20 per 10k output tokens, Indic-Speak at ₹6 per 10k input characters. A typical 5-minute lesson in one language is on the order of a few rupees; exact figures depend on segment count and retries. Languages run in parallel under a shared API concurrency limit, and content-hash caching makes reruns cheap.

## Known limitations

- Energy VAD is lighter than a neural VAD; very noisy or music-heavy inputs may produce fewer, longer segments. loudness/music-heavy scenes are ducked rather than separated.
- Two-speaker clustering is a heuristic; more than two speakers may share a voice.
- Back-transcription CER is an approximate fidelity signal for Indic scripts; native-speaker review remains valuable.
- Style control in Indic-Speak is preview-quality, so the neutral/lecture style is the default.
- Indic-OCR on-screen text translation, demucs-style vocal separation and code-mixed mode are out of scope except for the simple `--code-mixed` translation flag.

## Engineering log

- `docs/DECISION_LOG.md` — chronological decisions, alternatives and rationale (including the audio-mix correction).
- `docs/CAVEATS.md` — known limitations and operational caveats.
- `docs/RUN_NOTES.md` — metrics, failures and remediation for the sample video run.

## AI assistance

This recipe was written with an AI coding assistant for scaffolding, API-client code, tests and documentation. All design decisions, model choices and trade-offs are documented above and every line is explainable by the author.
