# Agentic video dubbing (English → Indian languages)

A self-contained Cookbook recipe that dubs an English video into any Indic-Speak production language using **only Bodhan models** for speech recognition, translation and speech synthesis. An optional OpenAI-compatible LLM is used strictly for English-side judgment (punctuation, sentence formatting, glossary terms, voice style); deterministic fallbacks cover every LLM stage. It produces a dubbed MP4, SRT subtitles, a per-segment JSON and a machine-readable run report for every requested language.

This output is **AI-dubbed**. Indic-Speak uses a fixed library of consented voices and does not clone the original speaker.

## Quick start

System requirements: Python 3.10+, `ffmpeg` and `ffprobe` on `PATH`.

```bash
git clone <your-fork-of-cookbook>
cd Bodhan-AI-Cookbook/examples/video_dubbing_pipeline
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
cp .env.example .env                                # fill in your own keys
```

Speaker grouping is an optional enhancement. To enable ECAPA-TDNN embeddings:

```bash
pip install -e ".[dev,speaker]"
```

The first run with a sufficiently long video downloads `speechbrain/spkrec-ecapa-voxceleb` into `<out>/.cache/speaker/ecapa` (about 100 MB). Without this extra, or if the download/inference fails, detection safely falls back to one default speaker and dubbing continues.

Keys are read only from the environment (`python-dotenv` loads the local `.env` for convenience). Never commit `.env`.

```bash
python -m bodhan_dub \
  --input path/to/video.mp4 \
  --langs hi,ta,bn \
  --out ./out
```

The required interface from the assignment is unchanged; optional flags are listed below.

Docker alternative:

```bash
docker build -t bodhan-dub .
docker run --rm --env-file .env -v "%cd%:/work" bodhan-dub \
  --input /work/demo.mp4 --langs hi,ta,bn --out /work/out
```

## Folder layout

```text
video_dubbing_pipeline/
├── README.md
├── pyproject.toml                        # src layout + optional [speaker] extra
├── .env.example
├── .gitignore                            # outputs, caches, coverage, local artifacts
├── Dockerfile
├── requirements.txt / requirements-dev.txt
├── glossary.example.yaml
├── voices.example.yaml
├── translation_overrides.example.yaml    # optional reviewed target text
├── docs/                                 # design notes, caveats, run log
├── src/bodhan_dub/
│   ├── pipeline.py                       # orchestration and stage integration
│   ├── speaker.py                        # optional ECAPA speaker grouping
│   ├── translation_guard.py              # normalization, overrides, validation
│   ├── cleanup.py / rewrite.py           # batched English-only rewrite
│   └── ...                               # VAD, API clients, timing, QA, mix
└── tests/                                # offline, mocked tests
```

Generated media, caches, logs, coverage files, editor/OS scratch files and local diagnostics are git-ignored via `.gitignore`. No video, WAV or `.env` file is committed.

## Architecture

```mermaid
flowchart LR
    V["Input Video<br/>MP4 / MOV / MKV / WebM"]
    F["FFmpeg<br/>Probe + 16 kHz Mono WAV"]
    VAD["Energy VAD<br/>20 ms RMS + hysteresis<br/>Speech Intervals"]
    SPK["Speaker ID<br/>ECAPA-TDNN embeddings<br/>cosine clusters + confidence"]
    CH["Chunk Builder<br/>≤ 30 s, silence-aware"]
    STT["Indic-Transcribe<br/>BODHAN_TRANSCRIBE_KEY"]
    RAW["transcript.en.json<br/>raw ASR"]
    SEG["Segmenter<br/>sentence + comma split<br/>VAD-snapped timings"]
    REWRITE["Batched LLM Rewrite<br/>English only, token-guard"]
    CLEAN["transcript.en.cleaned.json<br/>fixed IDs + timings"]
    GLOSS["Glossary + Voice Policy"]
    LANG{"Per-language Workers<br/>bounded segment concurrency"}

    GUARD["Translation Guard<br/>degree normalization + validation"]
    TR["Indic-Translate<br/>BODHAN_TRANSLATE_KEY"]
    TTS["Indic-Speak<br/>BODHAN_SPEAK_KEY"]
    FIT["Timing Fit<br/>speedfit-no-overlap | stretch | raw-overlap"]
    QA["Level-1 Audio Check<br/>+ selective ASR QA"]
    MIX["Audio Mix<br/>silence source speech<br/>keep non-speech bed"]
    MUX["FFmpeg Mux<br/>MP4 + SRT + JSON"]
    R["report.json + api_accounting"]

    LLM[("OpenAI-compatible LLM<br/>English-only decisions")]

    V --> F --> VAD --> CH --> STT --> RAW --> SEG --> REWRITE --> CLEAN --> GLOSS --> LANG
    VAD --> SPK --> GLOSS
    LANG --> GUARD --> TR --> TTS --> FIT --> QA --> MIX --> MUX --> R
    LLM -. "format / glossary / voice" .-> REWRITE
    LLM -. .-> GLOSS
```

| Stage | What it does |
| --- | --- |
| Ingest | `ffprobe` reads duration/streams; ffmpeg extracts 16 kHz mono WAV. |
| VAD | Adaptive 20 ms RMS energy detector with hysteresis and padding. Its intervals drive ASR chunking, timing and speaker windows; the old spectral-centroid/ZCR proxy is no longer used by the pipeline. |
| Speaker ID | Independent short overlapping windows are cut from VAD speech intervals (not ASR chunks), embedded once per process with SpeechBrain ECAPA-TDNN at 16 kHz, L2-normalized and grouped by conservative cosine clustering. Every decision has a confidence check and a one-speaker fallback. |
| Chunking | Intervals are packed into ≤ 26 s chunks (hard cap 30 s), split at silence gaps, never mid-word. |
| Transcribe | Each chunk goes to Indic-Transcribe with `language=en`; results are content-addressed in `<out>/.cache/transcribe`. |
| Segmentation | Deterministic sentence split, comma split for long sentences, VAD-snapped starts. Raw ASR is never overwritten. |
| English rewrite | After segmentation, segments are packed into ordered batches (≤10 segments / 900 chars) and rewritten into punctuated English. A rewrite is accepted only when canonical tokens (number words normalised) match the source apart from allowed fillers/stutters; otherwise that segment alone falls back. |
| Translation guard | Spoken degree values are normalised to digits before translation; translations are checked for wrong script, stray script, known bad phrases and missing numbers before TTS is allowed. Optional reviewed overrides come from `--translation-overrides`; blank overrides are ignored. Target text is stored on the segment as soon as it arrives, so a later failure cannot blank it. |
| Timing fit | `speedfit-no-overlap` (default) trims silence and speeds up just enough to fit the available window, capped by `--max-speed` (1.35). Over-budget clips are retried with a shorter **English** source and a fresh Indic-Translate call before being skipped. `stretch` and `raw-overlap` are available for comparison. |
| Mix/mux | Dubbed clips are normalised to −16 LUFS as a group. Non-speech audio is kept at 0.7 gain, but every VAD speech window is replaced with silence. The mix is peak-limited and muxed with SRT. |
| Report | Per-segment stage, retries, fit decision, audio validation, QA, sync offsets, API events, cost and `speaker_detection` diagnostics are written to `report.json`. |

## Workflow

```mermaid
flowchart TD
  A[Start] --> B[Probe + extract audio]
  B --> C[VAD → speech intervals]
  C --> C1[ASR chunks ≤ 30 s]
  C --> C2[Speaker windows → ECAPA embeddings<br/>cosine clustering + confidence]
  C1 --> D[Indic-Transcribe per chunk<br/>shared across languages]
  D --> E[Segment + optional batched English rewrite<br/>token-coverage guard]
  C2 --> S[Stable speaker IDs<br/>timestamp overlap mapping]
  E --> F[Language worker<br/>bounded segment concurrency]
  S --> F
  F --> G[Degree normalization + translation guard]
  G --> H[Indic-Translate]
  H --> I[Pre-TTS validation<br/>script / numbers / known bad phrases]
  I -- fail --> J[Segment skipped, reason logged<br/>no TTS spend]
  I -- pass --> K[Indic-Speak]
  K --> L[Level-1 audio validation]
  L -- fail --> K
  L -- pass --> M[Timing fit]
  M --> N{Selective ASR QA?}
  N -- no --> O[Place on timeline]
  N -- yes --> P[Indic-Transcribe back-transcription]
  P --> Q[CER / repetition / length]
  Q --> O
  O --> R[Ordered mix → mux → SRT]
  R --> S{All languages done?}
  S -- no --> F
  S -- yes --> T[report.json + exit code]
```

Transport retries use exponential backoff with jitter for `429`/`5xx` and honour `Retry-After`. Stage retries are independent for translation, TTS and ASR QA. A failed segment never repeats an already successful stage. A failure in one language does not stop the others.

## Where the LLM is used, and why

| Decision point | What it decides | Fallback |
| --- | --- | --- |
| English rewrite | Punctuation, capitalisation, splitting run-ons, filler/stutter removal inside fixed VAD segments | Raw segmented ASR text |
| Glossary extraction | Which English names, acronyms, numbers and terms must stay consistent | Regex extraction |
| Voice style | Neutral / lecture / news from an allowed list | `educational lecture` |
| Duration overflow | Shorter **English source** when speech cannot fit the available window (both `stretch` and the default `speedfit-no-overlap`) | Deterministic filler removal / word drop, then re-translation with Indic-Translate |

The LLM never writes or rewrites Indian-language text, never transcribes audio and never generates speech. All target text comes from Indic-Translate. With the default `speedfit-no-overlap`, an over-budget clip first triggers an English-only condensation retry (bounded by `max_seg_attempts`) and a fresh Indic-Translate call; only if it still cannot fit is it skipped with a logged reason. Set `--no-llm` to disable all LLM calls and use the deterministic condensation fallback.

## Bodhan models used

| Model | Endpoint | Key | Settings |
| --- | --- | --- | --- |
| Indic-Transcribe | `POST /v1/audio/transcriptions` | `BODHAN_TRANSCRIBE_KEY` | `model=indic-transcribe`, `language=en` for source, target code for QA; WAV ≤ 30 s |
| Indic-Translate | `POST /translate`, falls back to chat completions with `model=indic-translate` | `BODHAN_TRANSLATE_KEY` | `target_language`, `script=native` or `codemix` with `--code-mixed`; truncation checks and token adjustment |
| Indic-Speak | `POST /v1/audio/speech` | `BODHAN_SPEAK_KEY` | `model=indic-speak`, documented voice name, `instructions` JSON with `lang` and optional style |

No other ASR, MT or TTS system is used anywhere. The signed demo input is linked from the original assignment; media files are not committed.

## Design notes

### Raw ASR vs cleaned English

`transcript.en.json` is the faithful Indic-Transcribe output. Segmentation runs first so IDs and timings are fixed; the optional LLM then reformats only `Segment.text` inside each segment and writes `transcript.en.cleaned.json`. Translation, TTS, subtitles and glossary all read the cleaned file, while `segments.<lang>.json` records both `source_text` and `raw_source_text` for traceability.

### Translation guard and overrides

Spoken values such as `one twenty` or `three sixty minus one twenty` are normalised to digits before Indic-Translate. After translation, the pipeline checks target script, stray foreign script, known bad Tamil phrases and degree-value coverage. Failures skip that segment before any TTS call.

The core package contains **no built-in target-language phrase map**. If a reviewer finds a systematic error, put the corrected text in a YAML/JSON file and pass `--translation-overrides path/to/file`. Keys may be segment IDs or full English sentences. See `translation_overrides.example.yaml`. Blank values in that file are treated as absent, so a placeholder cannot erase a valid model translation.

### Missing translations and skipped segments

Target text is written to `segments.<lang>.json` and `translations_review.<lang>.json` as soon as Indic-Translate returns it, even if TTS, timing or QA later skips the segment. `translation_status: "ok"` means usable target text exists (and the subtitle is emitted even when the audio was skipped); `translation_status: "missing"` means Indic-Translate never produced usable text. `report.json` rolls both cases up as `missing_translations` and `skipped_with_translation`, and each skipped segment keeps its `error` and `retries_by_stage`.

### Timing and silence

Indic-Transcribe returns text only, so timing comes from VAD intervals plus character-proportional allocation inside a chunk. Segments start at the nearest measured speech onset. `speedfit-no-overlap` gives every segment the window up to the next segment start, trims leading/trailing silence, and uses the minimum pitch-preserving speed-up required. If that exceeds `--max-speed`, the segment is skipped with a logged reason; content is never cut.

Non-speech stretches remain at 0.7 gain. All VAD speech windows, including skipped segments, are silenced in the final bed before the normalised dubbed speech is added.

### Speakers

Speaker grouping is an **enhancement**, not a diarization research system and not a gender classifier. It answers only "how many stable voices should this dub use?" By default it recognizes up to two. The output is `speaker_0`, `speaker_1`, … with a confidence value — never a claim that a speaker is male or female.

#### Architecture

1. The unchanged energy VAD produces speech intervals. ASR chunks are still built from those intervals, but **speaker windows are separate**: short (default 2.5 s) overlapping windows cut from speech, capped at 64 windows per video, so a chunk containing several turns does not smear one label over unrelated segments.
2. Audio is resampled to 16 kHz, converted to mono float waveform batches and encoded by `speechbrain/spkrec-ecapa-voxceleb` (ECAPA-TDNN). The model is loaded lazily and cached once per process; inference is CPU by default and can be moved with `--speaker-device`. Embeddings are L2-normalized.
3. Embeddings are grouped with conservative agglomerative clustering using cosine similarity. A cluster is split only when the evidence passes the minimum observation/duration/separation checks below.
4. Confidence is assessed. A weak split, too little speech, no usable embedding or any model/download/inference failure degrades to **one** speaker with a warning. Dubbing never fails because speaker detection failed.
5. Stable IDs are assigned once for the entire video. Each segment is mapped to the speaker window with the greatest timestamp overlap; short or invalid windows inherit the nearest reliable speaker. The same speaker therefore keeps the same ID across transcription chunks, and labels cannot leak into unrelated segments.
6. Voice selection is separate from identity: one speaker uses `--voice-gender` (Tamil defaults to Anitha); multiple speakers use a deterministic library order (male slot first, then female slot). Explicit per-speaker/per-language `voices.yaml` overrides take priority. Only fixed Indic-Speak library voices are used; no cloning or imitation.

#### Configurable thresholds

| Flag | Default | Purpose |
| --- | --- | --- |
| `--speaker-backend {ecapa,off}` | `ecapa` | `off` disables embeddings and forces one speaker. |
| `--speaker-model` | `speechbrain/spkrec-ecapa-voxceleb` | Pretrained embedder; never trained here. |
| `--speaker-sample-rate` | `16000` | Sample rate expected by the embedder; audio is resampled to it. |
| `--speaker-device` | `cpu` | Torch device for inference (e.g. `cuda` when available). |
| `--speaker-window-s` | `2.5` | Length of each speaker-identification window. |
| `--speaker-window-overlap-s` | `0.5` | Overlap between successive windows. |
| `--speaker-min-window-s` | `0.8` | Minimum speech duration before a window is embedded; shorter windows are uncertain. |
| `--speaker-max-windows` | `64` | Upper bound on windows processed per video. |
| `--speaker-max-speakers` | `2` | Maximum clusters allowed (1–4); the assignment task targets 1–2. |
| `--speaker-min-windows` | `4` | Minimum reliable windows before any split is considered. |
| `--speaker-min-windows-per-cluster` | `2` | Minimum supporting observations per cluster; prevents one odd utterance from becoming a speaker. |
| `--speaker-min-speech-s-per-cluster` | `2.0` | Minimum total speech duration per cluster. |
| `--speaker-split-margin` | `0.12` | Required amount by which within-cluster similarity must exceed between-cluster similarity. |
| `--speaker-split-threshold` | `0.82` | Maximum allowed mean between-cluster cosine similarity. |
| `--speaker-min-confidence` | `0.60` | Minimum confidence to keep a detected split. |

Confidence for a kept split is `clip(separation / max(0.05, 2 × split_margin), 0, 1)`: a split exactly at the margin scores 0.5, twice the margin scores 1.0. `report.json → speaker_detection` records the backend, model, window counts, cluster sizes, within/between similarity, separation, confidence and the exact fallback reason.

`report.json → options.speaker_detection` records the thresholds used. The legacy `pitch_score`/`cluster_speakers` helpers remain in `vad.py` only for backwards compatibility with older imports and tests; the pipeline no longer calls them.

#### Test evidence and limitations

All 115 offline tests pass (1 skipped). New speaker tests use injected fake embeddings and cover one speaker, alternating speakers, separated utterances by the same speaker, similar voices, background noise plus one odd utterance, very short intervals, empty audio, more than two speakers, model failure, `backend=off`, voice overrides, Tamil defaults and repeat-run determinism. Pipeline tests confirm segments are mapped by timestamp and the legacy pitch path is not called.

A synthetic old-vs-new comparison (documented in `tests/test_speaker.py`, **not** real-video accuracy): in two constructed cases the pitch proxy chose the wrong count (bimodal acoustic scores for one speaker; flat scores for two speakers), while the embedding path chose the correct count. No real-video accuracy or timing claim is made here: the optional SpeechBrain package/model is not installed in the offline test environment, so the tests never download or run ECAPA.

Remaining limitations: more than two real speakers are grouped only up to `--speaker-max-speakers`; overlapping speech, very short utterances and heavy background noise can still reduce confidence and trigger the one-speaker fallback. ECAPA embeddings are speaker-discriminative but not calibrated identity verification, and `male`/`female` keys in `voices.yaml` are voice-slot labels, not inferred speaker traits.

## Run options

Required:

```bash
python -m bodhan_dub --input video.mp4 --langs hi,ta,bn --out ./out
```

Useful extras:

```bash
python -m bodhan_dub --input video.mp4 --langs ta --out ./out_ta \
  --qa-mode off --no-llm --max-workers 2 --max-segment-workers 4 \
  --keep-intermediate --job-id demo-ta
```

- Language/voice: `--glossary`, `--voices`, `--code-mixed`, `--voice-gender`, `--style`
- Speaker ID: `--speaker-backend {ecapa,off}`, `--speaker-model`, `--speaker-sample-rate`, `--speaker-device`, `--speaker-window-s`, `--speaker-window-overlap-s`, `--speaker-min-window-s`, `--speaker-max-windows`, `--speaker-max-speakers`, `--speaker-min-windows`, `--speaker-min-windows-per-cluster`, `--speaker-min-speech-s-per-cluster`, `--speaker-split-margin`, `--speaker-split-threshold`, `--speaker-min-confidence`
- Segmentation: `--min-segment-s`, `--max-segment-s`, `--max-text-chars`, `--comma-split-chars`, `--silence-threshold-s`, `--boundary-padding-s`, `--cleanup-max-tokens`
- Timing/translation: `--fit-policy {stretch,speedfit-no-overlap,raw-overlap}`, `--max-speed`, `--translation-overrides`
- QA: `--qa-mode {full,selective,off}`, `--qa-sample-rate`, `--qa-sampling`, `--qa-seed`, `--retry-on-qa-failure`
- Retries/runtime: `--max-transcribe-attempts`, `--max-translate-attempts`, `--max-synth-attempts`, `--retry-base-delay`, `--retry-max-delay`, `--max-workers`, `--max-segment-workers`
- Resume/ops: `--resume`, `--force`, `--job-id`, `--cache-dir`, `--work-dir`, `--log-level`, `--keep-intermediate`

Resume with `--resume --job-id demo-ta`. Rebuild MP4s without API calls from cached clips and segment metadata:

```bash
python -m bodhan_dub.remix --out ./out_ta
```

Web UI (same pipeline core). Open the page, upload a video, click **Dub video**, then download the Hindi-dubbed MP4 when it is ready:

```bash
python -m bodhan_dub.webui --host 127.0.0.1 --port 8000
```

The web flow intentionally exposes only the video upload. Use the CLI for other target languages and advanced options.

## Outputs

```text
out/
├── report.json
├── transcript.en.json
├── transcript.en.cleaned.json
├── .state/<job-id>.json
└── ta/
    ├── video.ta.mp4
    ├── subtitles.ta.srt
    ├── translations_review.ta.json
    └── segments.ta.json
```

`report.json` includes per-language status, `speaker_detection` diagnostics, speaker/voice policy, segment timings, retries, fit decisions, audio validation, QA, sync offsets, detailed `api_accounting` events and a `job_summary` with cost. The process exits non-zero if any language failed but still writes partial outputs.

### Recorded results

| Run | Result |
| --- | --- |
| Demo lesson, Tamil (`out_ta_new_004_synthmix`) | Final corrected deliverable: 43/43 segments, 43 SRT cues, 0 overlaps, 0 s cut, max speed 1.3353×. |
| `sample3.mp4` | Short laughter clip; revealed a leading ASR hallucination described in `docs/CAVEATS.md`. |
| `sample.mp4` (sample 1) | Short two-speaker clip; clean lead-in, VAD starts at 3.5 s. |

These outputs are git-ignored and are not part of the submitted tree; regenerate them with the commands above. Demo media is not committed.

## Quality targets

| Check | How it is measured |
| --- | --- |
| Segment sync ±300 ms | Starts snapped to speech onsets; offset measured on the speech-only bus and cross-checked with ffprobe. |
| Speed 0.85×–1.20× | Legacy `stretch` clamps; default `speedfit-no-overlap` reports against `--max-speed` 1.35 instead and retries with condensed English before skipping, documented as a deliberate trade-off for full content with no overlap. |
| Coverage | Every segment is dubbed or skipped with a logged reason. |
| Content fidelity | Level-1 validation on every clip; Indic-Transcribe back-transcription for `full`/`selective` QA with CER, similarity, repetition and length checks. |
| Length ±100 ms | ffmpeg mux bounded to probed input duration. |
| Loudness −16 LUFS ±1 | Speech bus normalised before mixing. |
| Runtime | 5 min × 3 languages targeted under 30 min; measured per run. |

Misses are reported, not hidden.

## Tests

```bash
pytest -q
```

All tests are mocked/offline and never spend API credit. They cover chunking, segmentation, timing, rewrite guards, translation guards, fit policies, audio validation/mixing, QA sampling and metrics, caches, retries, accounting, state recovery, speaker grouping (with injected embeddings), voice policy, multi-language ASR reuse, web UI and full pipeline smoke runs on synthetic videos.

## Cost and runtime

Billed work is recorded in `report.json`: Indic-Transcribe ₹0.10/input minute, Indic-Translate ₹0.20/10k output tokens, Indic-Speak ₹6/10k input characters. `api_accounting` records one event per logical operation with cache hit/miss, provider request, billable flag, latency, sizes and cost; `job_summary` rolls it up. Languages and segments run under bounded concurrency with a shared API semaphore.

## Known limitations

- Energy VAD is lighter than a neural VAD. A short loud non-speech transient at the start of a clip can be accepted as speech; Indic-Transcribe may then hallucinate a word such as `No`. Sample 3 demonstrates this; sample 1's silent lead-in is correctly rejected. Mitigation is documented in `docs/CAVEATS.md`.
- Speaker grouping is conservative and capped at two by default; more than two speakers may share a voice, and weak/noisy evidence falls back to one voice. The optional ECAPA model must be installed/downloaded to use embeddings at all.
- Back-transcription CER is approximate for Indic scripts; native-speaker review is still valuable.
- Style control in Indic-Speak is preview-quality.
- Resume depends on artifacts under `<out>/<lang>/.work`; use `--keep-intermediate` on the first run.
- Audio validation detects file/duration/silence/clipping problems, not semantic mismatches. Use `--qa-mode full` for evaluation.
- Indic-OCR on-screen text and vocal separation are out of scope.

## Engineering log

- `docs/DECISION_LOG.md` — chronological decisions, alternatives and rationale.
- `docs/CAVEATS.md` — known limitations and operational caveats.
- `docs/RUN_NOTES.md` — metrics, failures and remediation for local runs.

## AI assistance

This recipe was written with an AI coding assistant for scaffolding, API-client code, tests and documentation. All design decisions, model choices and trade-offs are documented above and every line is explainable by the author.
