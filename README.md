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

Speaker grouping is pitch-only and uses no model download or optional dependency. Short windows of VAD speech are analysed with a YIN-style fundamental-frequency estimator; weak, noisy or too-short evidence safely falls back to one default speaker and dubbing continues.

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
├── pyproject.toml                        # src layout + dev extra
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
│   ├── speaker.py                        # pitch-only speaker grouping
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
    SPK["Speaker ID<br/>YIN pitch per VAD window<br/>log-pitch clusters + confidence"]
    CH["Chunk Builder<br/>≤ 30 s, silence-aware"]
    STT["Indic-Transcribe<br/>BODHAN_TRANSCRIBE_KEY"]
    RAW["transcript.en.json<br/>raw ASR"]
    SEG["Segmenter<br/>sentence + comma split<br/>VAD-snapped timings"]
    REWRITE["Batched LLM Rewrite<br/>English only, token-guard"]
    CLEAN["transcript.en.cleaned.json<br/>fixed IDs + timings"]
    GLOSS["Glossary + Voice Policy"]
    LANG{"Per-language Workers<br/>bounded segment concurrency"}

    CTX["Translation Context<br/>paragraph markers + per-segment fallback"]
    GUARD["Translation Guard<br/>degree normalization + validation"]
    TR["Indic-Translate<br/>BODHAN_TRANSLATE_KEY"]
    TTS["Indic-Speak<br/>BODHAN_SPEAK_KEY"]
    FIT["Timing Fit<br/>speedfit-no-overlap | stretch | raw-overlap"]
    QA["Level-1 Audio Check<br/>+ full ASR QA / CER"]
    MIX["Audio Mix<br/>silence source speech<br/>keep non-speech bed"]
    MUX["FFmpeg Mux<br/>MP4 + SRT + JSON"]
    R["report.json + api_accounting"]

    LLM[("OpenAI-compatible LLM<br/>English-only decisions")]

    V --> F --> VAD --> CH --> STT --> RAW --> SEG --> REWRITE --> CLEAN --> GLOSS --> LANG
    VAD --> SPK --> GLOSS
    LANG --> CTX --> GUARD --> TR --> TTS --> FIT --> QA --> MIX --> MUX --> R
    LLM -. "format / glossary / voice" .-> REWRITE
    LLM -. .-> GLOSS
```

| Stage | What it does |
| --- | --- |
| Ingest | `ffprobe` reads duration/streams; ffmpeg extracts 16 kHz mono WAV. |
| VAD | Adaptive 20 ms RMS energy detector with hysteresis, padding and a background-rejection pass. Stationary music/hiss beds, broadband bursts and short level clicks are discarded before ASR; its intervals drive chunking, timing and speaker windows. The old spectral-centroid/ZCR proxy is no longer used by the pipeline. |
| Speaker ID | Independent short overlapping windows are cut from VAD speech intervals (not ASR chunks). A YIN-style estimator computes median fundamental frequency per window; windows are grouped by conservative log-pitch clustering with a confidence check and a one-speaker fallback. No embedding model or voice printing is used. |
| Chunking | Intervals are packed into ≤ 26 s chunks (hard cap 30 s), split at silence gaps, never mid-word. |
| Transcribe | Each chunk goes to Indic-Transcribe with `language=en`; results are content-addressed in `<out>/.cache/transcribe`. |
| Segmentation | Deterministic sentence split, comma split for long sentences, VAD-snapped starts. Raw ASR is never overwritten. |
| English rewrite | After segmentation, segments are packed into ordered batches (≤10 segments / 900 chars) and rewritten into punctuated English. A rewrite is accepted only when canonical tokens (number words normalised) match the source apart from allowed fillers/stutters; otherwise that segment alone falls back. |
| Translation guard | Spoken degree values are normalised to digits before translation; translations are checked for wrong script, stray script, known bad phrases and missing numbers before TTS is allowed. Optional reviewed overrides come from `--translation-overrides`; blank overrides are ignored. Target text is stored on the segment as soon as it arrives, so a later failure cannot blank it. |
| Translation context | `--translation-context paragraph` sends adjacent segments in one marker-wrapped Indic-Translate request for more surrounding context. `--translation-context compare` also keeps the original per-segment result and writes a side-by-side review artifact. |
| Pre-translation condensation | `--pre-translation-condense` shortens overlong English segments **before** Indic-Translate using the segment's available speaking window. Numbers and glossary terms must survive; otherwise the original text is kept. This avoids aggressive TTS speed-up. |
| Timing fit | `speedfit-no-overlap` (default) trims silence and speeds up just enough to fit the available window, hard-capped at the assignment's 1.20× and clamped to the 0.85×–1.20× range. A measured feedback loop condenses the **English** and retranslates before accepting any stretch above `--gentle-max-speed` (1.12), avoiding the hollow phase-vocoder sound. FFmpeg `atempo` is the default stretcher; `librosa` remains available via `--stretch-backend`. `stretch` and `raw-overlap` are available for comparison. |
| QA recovery | Level-1 audio validation runs on every clip. Back-transcription QA flags repetition/omission; with `--retry-on-qa-failure`, the segment is re-synthesized and re-checked up to `--max-qa-attempts` using the same preserved translation. |
| Mix/mux | Dubbed clips are normalised to −16 LUFS as a group. Non-speech audio is kept at 0.7 gain, but every VAD speech window is replaced with silence. The mix is peak-limited and muxed with SRT. |
| Report | Per-segment stage, retries, fit decision, audio validation, QA, sync offsets, API events, cost and `speaker_detection` diagnostics are written to `report.json`. |

## Workflow

```mermaid
flowchart TD
  A[Start] --> B[Probe + extract audio]
  B --> C[VAD → speech intervals]
  C --> C1[ASR chunks ≤ 30 s]
  C --> C2[Speaker windows → YIN pitch<br/>log-pitch clustering + confidence]
  C1 --> D[Indic-Transcribe per chunk<br/>shared across languages]
  D --> E[Segment + optional batched English rewrite<br/>token-coverage guard]
  C2 --> S[Stable speaker IDs<br/>timestamp overlap mapping]
  E --> F[Language worker<br/>bounded segment concurrency]
  S --> F
  F --> G0[Optional paragraph context<br/>marker batching + fallback]
  G0 --> G[Degree normalization + translation guard]
  G --> H[Indic-Translate]
  H --> I[Pre-TTS validation<br/>script / numbers / known bad phrases]
  I -- fail --> J[Segment skipped, reason logged<br/>no TTS spend]
  I -- pass --> K[Indic-Speak]
  K --> L[Level-1 audio validation]
  L -- fail --> K
  L -- pass --> M[Timing fit]
  M --> N{Full ASR QA?}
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

The LLM never writes or rewrites Indian-language text, never transcribes audio and never generates speech. All target text comes from Indic-Translate. With the default `speedfit-no-overlap`, the pipeline measures the synthesized clip against its slot. If the required stretch would exceed `--gentle-max-speed` (1.12), it shortens the English, retranslates and re-synthesizes (bounded by `max_seg_attempts`) before accepting that speed; only if it still exceeds `--max-speed` is it skipped with a logged reason. FFmpeg `atempo` is used instead of the librosa phase vocoder to further reduce hollow artifacts. Set `--no-llm` to disable LLM calls and use the deterministic condensation fallback.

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

### Paragraph-level translation context

Indic-Translate has no separate context field, so extra context is passed only inside its `text` field. With `--translation-context paragraph`, consecutive cleaned English segments are wrapped in stable markers (for example `[c001_s01] ... [/c001_s01]`) and translated together, bounded by `--paragraph-max-segments` (default 4) and `--paragraph-max-chars` (default 900). The pipeline extracts each segment's text by marker ID and validates it with the same guard as before. If a marker is missing, malformed or the result fails validation, only that segment falls back to the original single-segment call; no translation is silently blanked.

To measure whether the extra context helps, run:

```bash
python -m bodhan_dub --input video.mp4 --langs hi --out ./out_compare \
  --translation-context compare --qa-mode full
```

`compare` runs both paths, uses the paragraph result for the dub, and writes `<out>/hi/translation_context_comparison.hi.json` with both texts, validation notes, change flags, blocking-note counts and QA status per segment. `<out>/hi/translation_context.hi.json` records batch/fallback diagnostics. The artifact is evidence for review, not an automatic quality claim. `--translation-context segment` remains the default and preserves the original cost/call pattern.

### Pre-translation condensation

When a sentence is much longer than its speaking window, speeding up the synthesized audio can sound rushed. With:

```bash
python -m bodhan_dub --input video.mp4 --langs hi --out ./out_short \
  --pre-translation-condense
```

the pipeline estimates a word budget from each segment's available duration and `--condense-words-per-second` (default 2.6). Segments shorter than `--condense-min-words` (default 10) are left alone. Longer segments are shortened in **English only**, before Indic-Translate sees them.

The LLM is constrained to preserve numbers, names and terminology. A candidate is accepted only if it is shorter, ASCII-only and keeps every numeric value and glossary term from the source. If the LLM is unavailable or unsafe, a conservative clause-wise fallback is used; if even that would drop a protected value, the source is left unchanged. Raw and cleaned transcripts are not modified — `segments.<lang>.json` records `pre_translation_condensed`, `source_condensed` and the original `source_text`.

This stage is opt-in because it can remove non-critical detail. It complements the measured timing retry described below: condensation now happens before translation as well as after TTS if the clip still cannot fit.

### Gentle fit and measured retry

The default `speedfit-no-overlap` stage measures the synthesized clip, not just the English word count. If fitting it would need more than `--gentle-max-speed` (default `1.12`), the pipeline shortens the English again, retranslates, re-synthesizes and re-measures, up to `max_seg_attempts`. This loop starts at translation — never at ASR, VAD or speaker detection — so boundaries and voice identities stay stable.

Stretching uses FFmpeg `atempo` by default, which is much less phasey/hollow than the old librosa phase vocoder; use `--stretch-backend librosa` to compare. `report.json` records `fit_actions`, `hollow_risk_segments`, `gentle_max_speed` and `stretch_backend`, and each segment records `tts_duration_s`, `fit_target_s`, `hollow_risk` and `english_versions_tried`.

### Missing translations and skipped segments

Target text is written to `segments.<lang>.json` and `translations_review.<lang>.json` as soon as Indic-Translate returns it, even if TTS, timing or QA later skips the segment. `translation_status: "ok"` means usable target text exists (and the subtitle is emitted even when the audio was skipped); `translation_status: "missing"` means Indic-Translate never produced usable text. `report.json` rolls both cases up as `missing_translations` and `skipped_with_translation`, and each skipped segment keeps its `error` and `retries_by_stage`.

### Timing and silence

Indic-Transcribe returns text only, so timing comes from VAD intervals plus character-proportional allocation inside a chunk. Segments start at the nearest measured speech onset. `speedfit-no-overlap` gives every segment the window up to the next segment start, trims leading/trailing silence, and measures the actual synth duration. If the needed speed-up would exceed `--gentle-max-speed`, English is condensed and the segment is retried from translation onward; ASR/VAD/speaker assignment are never repeated. Stretch uses FFmpeg `atempo` by default. If the speed still exceeds the 1.20× assignment cap, the segment is skipped with a logged reason; content is never cut. After mixing, the pipeline measures speech onsets again and shifts/trims any outlier outside ±300 ms, then rebuilds the MP4 and re-measures.

Energy hysteresis alone can mistake a steady music bed or a leading transient for speech. A second VAD pass therefore checks each candidate's level relative to the measured noise floor, its stationarity and spectral flatness. Steady beds, broadband hiss bursts and short level clicks are dropped before any paid ASR call. An ambiguous candidate is skipped rather than guessed. All thresholds are CLI-configurable via `--vad-*`.

Back-transcription QA records `cer`, `similarity`, `repetition`, `length_ratio` and `status` per segment. Full back-transcription (`--qa-mode full`) is the default so CER is measured for every dubbed segment and mirrored into `quality_targets.content_fidelity.per_segment_cer`. A failed QA is flagged (`ok_qa_flagged`) without spending more credits by default. With `--retry-on-qa-failure`, the same translation is sent to Indic-Speak again, the audio is re-fitted and QA runs again, bounded by `--max-qa-attempts`; the translation is never repeated. `qa_attempts` and `retries_by_stage.qa` are written to the report.

Non-speech stretches remain at 0.7 gain. All VAD speech windows, including skipped segments, are silenced in the final bed before the normalised dubbed speech is added.

### Speakers

Speaker grouping is an **enhancement**, not a diarization research system and not a gender classifier. It answers only "how many stable voices should this dub use?" By default it recognizes up to two. The output is `speaker_0`, `speaker_1`, … with a confidence value — never a claim that a speaker is male or female.

#### Architecture

1. The unchanged energy VAD produces speech intervals. ASR chunks are still built from those intervals, but **speaker windows are separate**: short (default 2.5 s) overlapping windows cut from speech, capped at 64 windows per video, so a chunk containing several turns does not smear one label over unrelated segments.
2. Audio is resampled to 16 kHz and each window is split into 40 ms frames. Frames below the RMS floor or without a clear autocorrelation peak are discarded; the remaining frames produce a median fundamental frequency. A window is considered reliable only when enough frames are voiced.
3. Reliable windows are converted to log2 pitch and grouped with conservative 1-D clustering. A cluster is split only at a gap that passes the minimum semitone separation, local-spread ratio, observation count and total-speech checks below.
4. Confidence is assessed. A weak split, too little voiced speech, a pitch-estimation error or `--speaker-backend off` degrades to **one** speaker with a warning. Dubbing never fails because speaker detection failed.
5. Stable IDs are assigned once for the entire video. Each segment is mapped to the speaker window with the greatest timestamp overlap; short or invalid windows inherit the nearest reliable speaker. The same speaker therefore keeps the same ID across transcription chunks, and labels cannot leak into unrelated segments.
6. Voice selection is separate from identity: one speaker uses `--voice-gender` (Tamil defaults to Anitha); multiple speakers use a deterministic library order (male slot first, then female slot). Explicit per-speaker/per-language `voices.yaml` overrides take priority. Only fixed Indic-Speak library voices are used; no cloning or imitation.

#### Configurable thresholds

| Flag | Default | Purpose |
| --- | --- | --- |
| `--speaker-backend {pitch,off}` | `pitch` | Selects pitch grouping; `off` forces one speaker without pitch analysis. |
| `--speaker-sample-rate` | `16000` | Pitch-analysis sample rate; audio is resampled to it. |
| `--speaker-window-s` | `2.5` | Length of each pitch-analysis window. |
| `--speaker-window-overlap-s` | `0.5` | Overlap between successive windows. |
| `--speaker-min-window-s` | `0.8` | Minimum speech duration before a window is analysed; shorter windows are uncertain. |
| `--speaker-max-windows` | `64` | Upper bound on windows processed per video. |
| `--speaker-max-speakers` | `2` | Maximum clusters allowed (1–4); the assignment task targets 1–2. |
| `--speaker-min-windows` | `4` | Minimum reliable windows before any split is considered. |
| `--speaker-min-windows-per-cluster` | `2` | Minimum supporting observations per cluster; prevents one odd utterance from becoming a speaker. |
| `--speaker-min-speech-s-per-cluster` | `2.0` | Minimum total speech duration per cluster. |
| `--speaker-pitch-fmin-hz` / `--speaker-pitch-fmax-hz` | `70` / `400` | Plausible F0 search range. |
| `--speaker-min-rms` | `0.005` | Absolute RMS floor for a voiced frame. |
| `--speaker-min-autocorrelation` | `0.35` | Minimum normalized autocorrelation for an F0 estimate. |
| `--speaker-min-voiced-fraction` | `0.30` | Fraction of frames that must be voiced before a window is reliable. |
| `--speaker-min-pitch-gap-semitones` | `2.5` | Minimum gap between pitch clusters. |
| `--speaker-max-pitch-spread-ratio` | `1.5` | Required gap relative to the tighter cluster's local spread. |
| `--speaker-min-confidence` | `0.60` | Minimum confidence to keep a detected split. |

Confidence for a kept split is `clip(gap_semitones / (2 × min_pitch_gap_semitones), 0, 1)`: a split exactly at the minimum gap scores 0.5, twice the gap scores 1.0. `report.json → speaker_detection` records the backend, window counts, pitch values, cluster sizes, pitch gaps, local spreads, confidence and the exact fallback reason. `report.json → options.speaker_detection` records the thresholds used.

The older `pitch_score`/`cluster_speakers` helpers remain in `vad.py` only for backwards compatibility with older imports and tests; the pipeline now uses the explicit F0 estimator in `speaker.py`.

#### Test evidence and limitations

All offline tests pass (131 passed, 1 skipped). Speaker tests synthesize tones at different F0 values and cover one speaker, alternating speakers, close pitches, one odd utterance, background noise, too-short intervals, empty audio, three pitches with a configured maximum, low-confidence fallback, `backend=off` and repeat-run determinism. VAD tests cover steady background beds, broadband noise bursts, speech above music and leading clicks. Pipeline tests confirm segments are mapped by timestamp from the pitch detection result, translations survive timing/QA retries, opt-in QA regeneration does not retranslate, paragraph-context calls parse markers or fall back per segment, and pre-translation condensation preserves protected values before the translate call.

These are synthetic offline tests, **not** real-video accuracy claims. Pitch grouping is heuristic: overlapping speech, music with a strong tonal component, falsetto or atypical vocal ranges can reduce reliability, in which case the pipeline falls back to one voice.

Remaining limitations: more than two real speakers are grouped only up to `--speaker-max-speakers`; overlapping speech, very short utterances, tonal music and heavy background noise can still reduce confidence and trigger the one-speaker fallback. Pitch is a heuristic grouping cue, not identity verification, and `male`/`female` keys in `voices.yaml` are voice-slot labels, not inferred speaker traits.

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
- Speaker ID: `--speaker-backend {pitch,off}`, `--speaker-sample-rate`, `--speaker-window-s`, `--speaker-window-overlap-s`, `--speaker-min-window-s`, `--speaker-max-windows`, `--speaker-max-speakers`, `--speaker-min-windows`, `--speaker-min-windows-per-cluster`, `--speaker-min-speech-s-per-cluster`, `--speaker-pitch-fmin-hz`, `--speaker-pitch-fmax-hz`, `--speaker-min-rms`, `--speaker-min-autocorrelation`, `--speaker-min-voiced-fraction`, `--speaker-min-pitch-gap-semitones`, `--speaker-max-pitch-spread-ratio`, `--speaker-min-confidence`
- VAD/background rejection: `--vad-noise-percentile`, `--vad-peak-percentile`, `--vad-min-contrast-db`, `--vad-stationary-std-db`, `--vad-click-max-s`, `--vad-click-crest-db`, `--vad-max-flatness`
- Segmentation: `--min-segment-s`, `--max-segment-s`, `--max-text-chars`, `--comma-split-chars`, `--silence-threshold-s`, `--boundary-padding-s`, `--cleanup-max-tokens`
- Timing/translation: `--fit-policy {stretch,speedfit-no-overlap,raw-overlap}`, `--max-speed`, `--gentle-max-speed`, `--stretch-backend {ffmpeg,librosa}`, `--translation-overrides`, `--translation-context {segment,paragraph,compare}`, `--paragraph-max-segments`, `--paragraph-max-chars`, `--pre-translation-condense`, `--condense-words-per-second`, `--condense-min-words`
- QA: `--qa-mode {full,selective,off}` (default `full`), `--qa-sample-rate`, `--qa-sampling`, `--qa-seed`, `--retry-on-qa-failure`, `--max-qa-attempts`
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
| Segment sync ±300 ms | Starts snapped to speech onsets; offset measured on the speech-only bus, outliers shifted/trimmed and the MP4 rebuilt, then cross-checked with ffprobe. |
| Speed 0.85×–1.20× | Enforced in config and fit; violations counted against the assignment range. Default `speedfit-no-overlap` retries with condensed English before skipping. |
| Coverage | Every segment is dubbed or skipped with a logged reason. |
| Content fidelity | Level-1 validation on every clip plus default full Indic-Transcribe back-transcription; per-segment CER is reported in `report.json` and `segments.<lang>.json`. |
| Length ±100 ms | ffmpeg mux bounded to probed input duration. |
| Loudness −16 LUFS ±1 | Speech bus normalised before mixing; final MP4 integrated loudness measured with FFmpeg `ebur128`. |
| Runtime | 5 min × 3 languages targeted under 30 min; measured per run. |

Misses are reported, not hidden.

## Tests

```bash
pytest -q
```

All tests are mocked/offline and never spend API credit. They cover chunking, segmentation, timing, rewrite guards, translation guards, fit policies, audio validation/mixing, QA sampling and metrics, cache/metric reporting, sync correction and loudness parsing, caches, retries, accounting, state recovery, pitch-based speaker grouping on synthetic tones, voice policy, multi-language ASR reuse, web UI and full pipeline smoke runs on synthetic videos.

## Cost and runtime

Billed work is recorded in `report.json`: Indic-Transcribe ₹0.10/input minute, Indic-Translate ₹0.20/10k output tokens, Indic-Speak ₹6/10k input characters. `api_accounting` records one event per logical operation with cache hit/miss, provider request, billable flag, latency, sizes and cost; `job_summary` rolls it up. Languages and segments run under bounded concurrency with a shared API semaphore.

## Known limitations

- Energy VAD is lighter than a neural VAD. The background-rejection pass removes steady beds, broadband bursts and short level clicks, which fixes the sample 3 `No` hallucination; speech-like music or very quiet speech close to the noise floor can still be misclassified. `--vad-*` thresholds are configurable, and ambiguous evidence is skipped. Details are in `docs/CAVEATS.md`.
- Speaker grouping is conservative, pitch-only and capped at two by default; more than two speakers may share a voice, and weak/noisy evidence falls back to one voice. No model download or optional dependency is required.
- Back-transcription CER is approximate for Indic scripts; native-speaker review is still valuable.
- Style control in Indic-Speak is preview-quality.
- Resume depends on artifacts under `<out>/<lang>/.work`; use `--keep-intermediate` on the first run.
- Audio validation detects file/duration/silence/clipping problems. Back-transcription QA approximates semantic checks, but its CER is noisy for Indic scripts. Full QA is the default; use `--qa-mode selective`/`off` to trade fidelity for cost, and `--retry-on-qa-failure` if extra TTS spend is acceptable.
- Pre-translation condensation is opt-in and intentionally removes non-critical English detail; numbers and glossary terms are protected, but native-speaker review is still advisable.
- Paragraph context is bounded by `--paragraph-max-chars`; very long transcripts are split into multiple marker-wrapped calls. A model that rewrites or drops markers triggers per-segment fallback, and `compare` doubles translation spend.
- Indic-OCR on-screen text and vocal separation are out of scope.

## Engineering log

- `docs/DECISION_LOG.md` — chronological decisions, alternatives and rationale.
- `docs/CAVEATS.md` — known limitations and operational caveats.
- `docs/RUN_NOTES.md` — metrics, failures and remediation for local runs.

## AI assistance

This recipe was written with an AI coding assistant for scaffolding, API-client code, tests and documentation. All design decisions, model choices and trade-offs are documented above and every line is explainable by the author.
