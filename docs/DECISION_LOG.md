# Decision log

Chronological record of design and implementation decisions made while building this recipe.
Kept in the repo so the reasoning survives beyond the PR description. Dates are 2026-11-19
unless noted. "Status" is `active` unless superseded.

---

## D01 — Recipe location and packaging

- **Decision:** Build under `examples/video_dubbing_pipeline/` so the folder drops directly into a Cookbook fork.
- **Alternatives:** standalone repo; recipe root without `examples/`.
- **Why:** Cookbook submission requires `examples/<recipe-name>`.
- **Consequence:** README setup uses `cd Bodhan-AI-Cookbook/examples/video_dubbing_pipeline`.

## D02 — Both `pyproject.toml` and `requirements.txt`

- **Decision:** Ship a pinned `requirements.txt` (validator requirement) and a `pyproject.toml` with the same pins plus console scripts and dev extras.
- **Why:** Cookbook validator checks `requirements.txt` and every line must use `==`; installable package is still useful.
- **Note:** `python-dotenv` pin corrected from 1.0.1 to the locally installed 1.0.0.

## D03 — Source layout plus import shim

- **Decision:** Real code in `src/bodhan_dub/`; thin root `bodhan_dub/__init__.py` extends `__path__` to `src/`.
- **Why:** Assignment suggests `src/bodhan_dub/`, but hidden runs may invoke `python -m bodhan_dub` from the recipe folder without installing. The shim makes both work.

## D04 — Only Bodhan models for ASR/MT/TTS

- **Decision:** `indic-transcribe`, `indic-translate`, `indic-speak` are the only speech models. No whisper/other STT, no Google/Azure MT, no other TTS.
- **Why:** Automatic failure condition in the assignment.
- **Consequence:** `clients.py` centralises all three; nothing else can accidentally call a competitor model.

## D05 — Separate keys per Bodhan model

- **Decision:** `BODHAN_TRANSCRIBE_KEY`, `BODHAN_TRANSLATE_KEY`, `BODHAN_SPEAK_KEY`; `BODHAN_API_KEY` only as optional fallback/validator placeholder.
- **Why:** API reference gives each operation its own key; validator requires the generic name in `.env.example`.
- **Security:** Code never prints keys; `.env` is git-ignored and never read directly (only `load_dotenv()`).

## D06 — Translation transport fallback (corrected during run)

- **Decision:** Try `POST /translate` first; on `404`/`405` switch permanently to `POST /v1/chat/completions` with `model=indic-translate`, passing `target_language`, `script`, `max_output_tokens` as extra fields and reading `choices[0].message.content`.
- **Observation:** Hosted gateway returns `404 {"detail":"Not Found"}` for `/translate`, `/v1/translate`, `/api/translate`; chat transport works and honours all fields, including `script=codemix`.
- **Why:** API guide documents both transports as equivalent. A guard with a `threading.Lock` prevents three parallel language workers from each probing the 404.
- **Truncation:** REST `truncated` flag; chat `finish_reason == "length"`; retried with a larger `max_output_tokens`.

## D07 — Timing from VAD, not from ASR timestamps

- **Decision:** Indic-Transcribe returns only `text`; derive timing from adaptive energy-VAD intervals, chunk boundaries and proportional character-count allocation.
- **Alternatives:** forbidden to use another ASR for alignment; whisper timestamps would be an automatic failure.
- **Consequence:** Sync is approximate within a chunk; start times are exact to VAD boundaries. Documented in README.

## D08 — Dependency-light VAD

- **Decision:** NumPy energy detector with 20 ms frames, 20th/95th percentile noise/peak estimates, hysteresis, min speech/silence durations and 100 ms padding; optional 2-means pitch proxy from spectral centroid + ZCR.
- **Alternatives:** Silero-VAD (torch/ONNX download), webrtcvad (wheel availability risk on Windows).
- **Why:** Deterministic, no model download, works on hidden runs offline.
- **Trade-off:** Noisier than neural VAD; documented caveat.

## D09 — Chunks capped at 26 s target / 30 s hard limit

- **Decision:** Pack speech intervals into ≤26 s chunks, split at gaps >0.9 s, split long intervals evenly.
- **Why:** Indic-Transcribe accepts ≤30 s; margin avoids rejected requests. Boundaries on silence avoid breaking sentences.

## D10 — LLM only as "brain"

- **Decision:** LLM used for sentence splitting, English glossary terms, English condensation, voice style selection and QA retry judgement. It never writes target-language text, transcribes, or synthesises.
- **Safety:** English-only guard on condensation output (`ord(char) > 127` rejects non-ASCII), token-coverage check on segmentation, JSON parse fallback on every call.
- **Config:** `LLM_BASE_URL`, `LLM_MODEL`, `LLM_API_KEY`, plain OpenAI-compatible `chat.completions`, `temperature=0`; no provider-only features.
- **Local validation:** Groq `llama-3.1-8b-instant` at `https://api.groq.com/openai/v1` (keys supplied by user after initial build).

## D11 — Deterministic fallbacks for every LLM call

- **Decision:** Punctuation split, regex glossary, 70% word truncation, default `educational lecture` style, fixed CER/repetition thresholds.
- **Why:** Hidden provider may be slow, rate-limited or return different JSON shape; pipeline must remain unattended. `--no-llm` exercises this path.

## D12 — Duration fit policy

- **Decision:** ≤1.20× too long → pitch-preserving stretch (librosa); >1.20× → LLM shortens **English**, re-translate + re-synthesise; shorter → pad with silence, never speed up.
- **Why:** Assignment asks to avoid unnatural speed-ups; stretch bounded to 0.85×–1.20×.
- **Implementation:** `timing.py` `plan_fit`/`apply_fit`; every decision logged and stored in segment JSON.

## D13 — Speaker consistency

- **Decision:** Two-way pitch clustering; label 1 (higher pitch) gets female voice, label 0 male; one voice per speaker per language; YAML overrides supported.
- **Why:** Indic-Transcribe has no diarization; assignment asks for consistent voices where possible. No voice cloning (explicitly forbidden).

## D14 — QA via back-transcription

- **Decision:** Re-synthesised clip is back-transcribed with Indic-Transcribe in the target language; compare to Indic-Translate output with CER, repetition ratio and length ratio.
- **Thresholds:** CER ≤0.55, repetition ≤0.25, length ratio 0.45–1.8; one retry by condensing English, then accept with `ok_qa_flagged` rather than dropping.
- **Why:** Indic-Transcribe has ~18% CER natively, so strict thresholds would generate false failures.

## D15 — Parallel languages with shared semaphore

- **Decision:** `ThreadPoolExecutor` for languages and chunk transcription, shared `BoundedSemaphore(max_workers)` inside API clients.
- **Why:** Stretch goal; avoids hammering hosted APIs. Observed: Groq still returned 429 at `--max-workers 6`, so lower values recommended.

## D16 — Content-hash caching

- **Decision:** Cache translate JSON, transcribe JSON and Speak WAV under `out/.cache/<kind>/<sha256-prefix>`, keyed by full request payload/bytes.
- **Why:** Stretch goal; makes reruns cheap after API failures. `--force` disables cache use.
- **Consequence:** Enables fully offline `remix` after a partial run.

## D17 — Failure isolation and partial outputs

- **Decision:** Per-language try/except, per-segment retries with backoff+jitter, skipped segments logged with reason; language still produces files and report.
- **Why:** Unattended run on unseen videos; one bad language must not kill the others.
- **Caveat (observed):** `run.status` remains `ok` when segments are skipped, because the assignment's coverage target explicitly allows "dubbed or skipped with reason". Coverage numbers are in `report.json`.

## D18 — Web UI as thin wrapper

- **Decision:** FastAPI app in `webui.py` calls the same `run_pipeline`; per-job logger with `LogBufferHandler`, polling UI, file download with path traversal guard.
- **Why:** Stretch goal; no duplicate pipeline logic.

## D19 — Docker

- **Decision:** `python:3.11-slim` + system `ffmpeg`, `PYTHONPATH=/app/src`, CLI entrypoint; `.env` supplied at runtime.
- **Why:** Reproducible hidden-run alternative.

## D20 — Validator hygiene

- **Decision:** `.env.example` contains `BODHAN_API_KEY`, `.gitignore` contains `.env`, README has `## Setup` and `## Run`, all requirements pinned, no secret-looking literals, only allow-listed model names.
- **Why:** Cookbook `bodhan_checks.py` / `validate_recipe.py` rules.

## D21 — Offline tests plus optional live smoke

- **Decision:** Unit tests for segmentation/timing/QA/cache; 3 s synthetic video e2e with fake clients; `RUN_LIVE_SMOKE=1` gate for real hosted test.
- **Result:** 22 passed, 1 skipped locally (after adding audio-mix and sync tests).

## D22 — Sample run on user-provided `sample_data/English.mp4`

- **Decision:** Ran `python -m bodhan_dub --input sample_data/English.mp4 --langs hi,ta,bn --out ./out --max-workers 6`.
- **Result:** 329 s video, 13 source segments, 39 target segments; 26 dubbed, 13 skipped; elapsed 596 s; cost ≈₹9.76 of the account's ₹10 budget.
- **Causes:** Bodhan `429 ExceededBudget` and Groq `429 Maximum rate limit reached`.
- **Decision:** No top-up requested by user; ship partial output with reasons in `report.json`. Cached calls mean a future rerun is cheap.

## D23 — Original audio leak: diagnosis (corrected)

- **Observation:** User reported hearing original English in the output MP4s.
- **Root cause:** `audio_mix.py` built the ducking envelope from **successful placements only**. The 13 skipped segments therefore played the original speech at full volume; covered windows were ducked only to `0.12 × 0.7 ≈ −21 dB`, still audible.
- **Rejected option:** Drop the entire original track. Re-reading the assignment showed this would violate requirement 5 ("keep non-speech audio (music, effects) where you can") and the "silence and music" hard part.

## D24 — Original audio leak: fix (active)

- **Decision:** Build the ducking envelope from **all VAD source speech intervals** (`Context.intervals`), not just successful dubs; deepen duck gain to `0.035` (with bed scale `0.7`, ≈−33 dB) and widen padding to 150 ms with a 961-sample cross-fade.
- **Why:** Original speech is suppressed even in skipped windows, while music/effects outside speech remain at 0.7 gain, satisfying the assignment.
- **Consequence:** Future runs mix correctly; existing MP4s are rebuilt via offline remix (D25).

## D25 — Offline remix command (active)

- **Decision:** Add `python -m bodhan_dub.remix --out ./out [--langs hi,ta,bn]`.
- **Method:** Read `report.json` (input path), `transcript.en.json` (VAD intervals), and `segments.<lang>.json` (translation, voice, style, fit); recover raw TTS WAVs from `out/.cache/speak`; re-apply fit; re-mix with deep ducking; re-mux with ffmpeg. Stages new MP4 via `os.replace`.
- **Why:** No API calls needed, so no further budget/rate-limit risk.
- **Note:** Complex fit decisions (LLM-condensed English) are preserved because the final translation is what was cached. As of D28 the remix may also rewrite segment JSON/SRT when starts are re-timed.

## D26 — Docs folder

- **Decision:** Maintain `docs/DECISION_LOG.md` (this file), `docs/CAVEATS.md` and `docs/RUN_NOTES.md`.
- **Why:** User requested a running record of decisions, caveats and solutions during the build.

## D27 — Independent A/V sync verification

- **Decision:** Add `sync.py` with (a) ffprobe stream start/duration alignment and (b) waveform speech-onset comparison at 10 ms resolution between source audio and the **speech-only bus**.
- **Why:** The earlier `segment_sync_ms: 0` was derived from placement arithmetic and was tautological. The user asked whether sync was actually tested.
- **Correction during test:** An initial measurement on the final mix detected the ducked original bed at the pre-roll edge as an early "onset" (a false −490 ms reading). `build_audio_track` now writes `speech_only.wav`; sync measurement reads that bus instead.

## D28 — Onset-based re-timing (active)

- **Decision:** Before synthesis, snap each segment start to the first speech frame in its allocated window (`retime_segments_to_onsets`), clamping against the previous segment's end to avoid overlap. Applied both in the normal pipeline and in `remix`; remix rewrites segment JSON and SRT when timings change.
- **Why:** A long VAD interval split at 26 s landed in a 300 ms pause (`c002` at 29.2 s while source speech starts at 29.54 s), producing a genuine −340 ms lead. Proportional sentence allocation can create the same issue.
- **Consequence:** `transcript.en.json` / `segments.<lang>.json` / SRT now carry re-timed starts; fit durations are recomputed from the adjusted windows.

## D29 — Measured result on sample run

- **Decision:** Re-ran the offline remix after D27–D28 and refreshed `report.json`.
- **Result:** max onset offset 90 ms (hi), 70 ms (ta), 90 ms (bn); 26 segments measured; audio/video start delta 0 ms; duration delta 0.7 ms; all three MP4s 329.267 s. Skipped-window original speech remains ~32 dB down.
- **Why:** Demonstrates the ±300 ms sync target is measured and met, not assumed.

---

## Open items

- Full coverage rerun needs additional Bodhan credit; lower `--max-workers` to 2–3 to avoid Groq 429s.
- Native-speaker review of back-transcription CER still valuable (Indic-Transcribe's own CER is ~18%).
- Optional stretch goals not implemented: Indic-OCR on-screen text, demucs-style vocal separation.
