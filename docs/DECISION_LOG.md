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
- **Trade-off:** Noisier than neural VAD; D55 adds background rejection without changing this dependency-light core.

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

## D30 — Tamil refresh run (active)

- **Decision:** After API limits were refreshed, re-ran Tamil only into `out_ta_refresh/` with `--max-workers 2`; existing `out/` was left untouched.
- **Result:** 13/13 dubbed, 0 skipped, 683.97 s, ₹5.0802, mean CER 0.0916, max onset offset 90 ms, stream start delta 0 ms, duration delta 0.7 ms.
- **Caveat:** LLM calls returned 404 `model_not_found` for `llama-3.1-8b-instant`; deterministic fallbacks handled segmentation, glossary, condensation, voice style and QA.

## D31 — Speaker-voice consistency guard (active)

- **Decision:** `cluster_speakers()` now accepts a 2-way split only when the gap between cluster centres is at least `max(0.35, 1.5 × max(within-cluster spread))`; otherwise it returns one label and therefore one voice.
- **Why:** The sample is a single presenter. Forced 2-means split natural pitch variation (scores 7.69–8.41, centre gap ≈0.33, within-spread ≈0.39) into male Arun / female Anitha chunks, which sounded like two speakers. The assignment asks for consistency “if you can”, not forced switching.
- **Consequence:** `voices.single_ta.yaml` maps both labels to Anitha; regenerated `out_ta_single_voice/` uses one voice for all 13 segments. Unit tests cover clear-two-speaker and single-speaker-continuum cases.

## D32 — CLI path coercion fix (active)

- **Decision:** `Settings.__post_init__` converts `glossary` and `voices` CLI strings to `Path`, matching `input`/`out`/`cache_dir`/`work_dir`.
- **Why:** The first single-voice rerun crashed with `AttributeError: 'str' object has no attribute 'exists'` in `load_voice_overrides()`. A regression test now covers string paths.

## D33 — Voice metadata follows the chosen voice (active)

- **Decision:** `VoicePlan.gender` is derived from the selected voice name after overrides, rather than from the cluster label alone.
- **Why:** `voices.single_ta.yaml` maps speaker label `0` to Anitha; reporting `gender: male` in `segments.ta.json` was misleading even though the audio was correct.
- **Consequence:** `out_ta_single_voice/ta/segments.ta.json` now records `gender: female`; no audio or cache change.

## D34 — LLM-enabled rerun and budget cap

- **Decision:** After `LLM_MODEL` was corrected to `qwen/qwen3.8-27b`, re-ran Tamil with LLM assistance enabled into `out_ta_llm/`, reusing the single-voice cache.
- **Observation:** LLM calls succeeded (0 `LLM call failed` warnings). LLM segmentation produced 49 segments instead of 13, which greatly increased Bodhan translate/speak attempts.
- **Result:** Budget hit `₹10.001955 / ₹10.0`; 8 segments dubbed, 41 skipped with reasons, 0 LLM failures. Run status remains `ok` because every skipped segment is explicitly recorded.
- **Caveat:** This output is not full coverage; `out_ta_single_voice/` remains the complete Tamil deliverable.

## D35 — Deterministic punctuation split restored (active)

- **Decision:** For the final Tamil rerun, `--no-llm` disables LLM planning so the 13-segment punctuation split and deterministic fallbacks are used.
- **Bug found:** `texts.values()` joined ASR results in concurrent completion order, so glossary hint order changed between runs and broke content-addressed translation cache keys.
- **Fix:** Join transcripts in chunk order via `ordered_transcript_text()`, and sort glossary hints case-insensitively in `english_side()`. Existing cache entries were aliased to the new stable keys without new API calls.
- **Result:** `out_ta_deterministic_final/` completed 13/13 with 0 skipped, 0 live API calls, 0 new spend, max sync offset 70 ms, and Anitha as the only voice. `pytest -q` → 30 passed, 1 skipped.

## D36 — ASR and segmentation are separate stages

- **Decision:** Indic-Transcribe remains the only ASR engine. Audio is first chunked into ≤30 s API windows, transcribed, and only then split into dubbing units.
- **Why:** Indic-Transcribe returns English text but does not provide dependable sentence-level dubbing boundaries. VAD provides acoustic speech/silence boundaries, not semantic sentence ends. Per-segment translation, TTS, timing fit, QA and retries require smaller units.
- **Consequence:** Deterministic punctuation splitting produces 13 dubbing units for the sample. The optional LLM splitter is English-side planning only and never performs ASR, MT or TTS.

## D37 — LLM split is validated English-only planning

- **Decision:** `llm_split()` accepts LLM proposals only when the rejoined normalized English words exactly match the ASR transcript; otherwise it falls back to `split_sentences()`.
- **Why:** Prevent omission, addition or paraphrasing in the planning stage while still allowing the LLM to propose better phrase boundaries.
- **Consequence:** With the working model, the LLM produced 49 clause-level units and exhausted the budget through extra translation/speech calls. The final output uses `--no-llm` and the deterministic 13-unit split.

## D38 — Voice policy by detected presenter count (active)

- **Decision:** Two detected presenters switch automatically between the male and female library voices. One detected presenter uses a single voice, defaulting to Anitha for Tamil; `--voice-gender male` selects Arun instead.
- **Why:** `voices.single_ta.yaml` forced Anitha even for genuine two-speaker videos. The desired behavior is automatic voice switching when the input actually contains male and female presenters, and one consistent voice when it does not.
- **Implementation:** `speaker_count` flows from `cluster_speakers()` into `choose_voice()`. For one presenter, the pitch label is ignored and the user preference selects the voice. For two presenters, label 0 maps to male and label 1 to female. `report.json` records `speaker_count`, `voice_policy`, `voice_gender_choice` and `voices_used`.
- **Consequence:** The default library already maps Tamil to Arun/Anitha, so no config file is needed for automatic switching. `voices.single_ta.yaml` remains an explicit force-single-voice preset. Switching to a male voice or two voices requires cached audio for that voice; otherwise new Indic-Speak calls and budget are needed.

## D39 — Stage-specific retries and accounting

- **Decision:** Translation, speech synthesis, source ASR and QA ASR each have their own retry budget. A failed TTS call retries only TTS with the already cached translation; a failed QA call never repeats translation or TTS by default.
- **Why:** The old segment loop repeated all successful stages when any later stage failed, inflating cost and obscuring which provider operation actually failed.
- **Implementation:** `retries.stage_retry()` classifies retryable vs terminal errors, honours `Retry-After`, and emits `ApiEvent` records through `accounting.CostLedger`. Transport retries remain inside the Bodhan clients; logical stage retries are separate and configurable.
- **Consequence:** `--max-translate-attempts`, `--max-synth-attempts`, `--max-transcribe-attempts`, `--retry-base-delay` and `--retry-max-delay` are independent knobs. `--retry-on-qa-failure` remains opt-in and is now actually wired in D56.

## D40 — Level-1 audio validation plus selective QA

- **Decision:** Every generated clip passes cheap file/duration/silence/clipping/truncation checks. Paid ASR back-transcription is applied to `full`, `selective` or `off` policy.
- **Why:** Audio integrity checks cannot verify semantic fidelity, but they catch most bad synthesis outputs without an extra Indic-Transcribe call.
- **Implementation:** `audio_validation.validate_audio_file()` and `qa.qa_plan()`. Selective mode checks validation failures, synthesis metadata flags and a deterministic stratified or random sample.
- **Consequence:** Default production mode is `selective` with 25% sampling. `full` remains available for evaluation; `off` retains level-1 checks. QA records expected text, back-transcript, CER, similarity, repetition, length ratio, status and reason.

## D41 — Deterministic sentence-aware segmentation

- **Decision:** Deterministic segmentation now merges short fragments, splits overlong sentences and snaps piece boundaries to the nearest VAD silence gap.
- **Why:** The old character-proportional split could cut sentences unnecessarily and produced avoidable dubbing units. LLM splitting caused 49 units for the sample and is not a default.
- **Implementation:** `segmentation.SegmentationConfig`, `merge_short_pieces()`, `split_long_pieces()` and VAD-aware `allocate_timings()`. All limits are CLI-configurable.
- **Consequence:** `--no-llm` keeps the deterministic path; the optional LLM splitter remains validated by token coverage.

## D42 — Versioned content-addressed caching

- **Decision:** Cache keys are full SHA-256 values including operation, model/version and relevant parameters; metadata sidecars record version, timestamp and payload hash. Legacy 24-character entries remain readable.
- **Why:** Duplicate concurrent requests and partial/failed outputs could otherwise become cache entries, and model/config changes must invalidate old results.
- **Implementation:** `clients.Cache` uses per-key locks and atomic temp-file replacement. Empty translations/transcripts and invalid WAV bytes are never cached.
- **Consequence:** Cache hits, misses and billable calls are counted separately from logical operations in `report.json`.

## D43 — Bounded segment concurrency with preserved order

- **Decision:** After the shared source transcript exists, each language processes segments with bounded workers, then assembles placements in original segment order.
- **Why:** The previous design parallelized only languages; a single-language run was serial even though segments are independent.
- **Implementation:** `run_language()` uses a `ThreadPoolExecutor` per language while keeping the existing provider semaphore. Failed segments are isolated and recorded individually.
- **Consequence:** `--max-segment-workers` controls segment concurrency without overwhelming the API.

## D44 — Persistent job state and resume

- **Decision:** Job and segment states are persisted under `out/.state/<job-id>.json` with transitions `PENDING → TRANSCRIBED → SYNTHESIZED → VALIDATED → COMPLETED` plus `FAILED`/`QA_FAILED`.
- **Why:** Interrupted jobs previously had to restart from scratch even when paid stages had already succeeded.
- **Implementation:** `state.JobState` is thread-safe and atomically written. `--resume` loads prior state; completed translations, fitted audio and QA results are reused when their artifacts still exist.
- **Consequence:** Default cleanup removes `.work`, so resume is best used with `--keep-intermediate` or `--resume` on the first run. Even without artifacts, the content cache avoids new paid calls.

## D45 — Rich API accounting and job summary

- **Decision:** Every operation records job ID, segment ID, target language, provider, model, attempt, input/output size, latency, cost, cache hit/miss, provider-request flag, billable flag and success/failure.
- **Why:** Aggregate counters could not distinguish logical operations, actual provider requests, retries and billable calls.
- **Implementation:** `accounting.CostLedger` and `report.Report.job_summary` provide per-operation totals, cache hit ratio, retry rate, segment/QA failure rates, cost per video minute and cost per target language.
- **Consequence:** Existing `api_usage` counters remain for backward compatibility; `api_accounting` is the detailed source of truth.

## D46 — Guarded English cleanup and comma-aware dubbing units

- **Decision:** After Indic-Transcribe, an optional LLM adds punctuation and removes **only** fillers and immediate stutters from the whole transcript in one call. Raw ASR stays in `transcript.en.json`; the accepted rewrite goes to `transcript.en.cleaned.json` and drives segmentation, translation and TTS. Sentences longer than `--comma-split-chars` (default 120) also split at commas.
- **Why:** ASR text often lacks punctuation, making sentence boundaries unreliable, and long single sentences still produced dubbing units that overran their slots. One rewrite over the whole transcript gives the LLM cross-chunk context; batching is used only when the input exceeds the token budget. The assignment allows the LLM to edit English but forbids writing target-language text.
- **Implementation:** `cleanup.cleanup_transcript()` sends marked chunks (`[c001] ... [/c001]`) in ordered batches sized by `--cleanup-max-tokens` (~4 chars/token), then maps the rewrite back per chunk. Each chunk is accepted only when canonical tokens (number words normalised to digits) match the deterministic expectation from deleting allowed fillers/stutters. `segmentation.split_on_commas()` keeps short clauses attached to their neighbour.
- **Consequence:** One extra LLM call for most videos, more only when the transcript exceeds the budget; `--no-llm` skips it. `report.json` records batch count and per-chunk accept/fallback reasons and character counts; `segments.<lang>.json` carries both cleaned and raw source text so every dubbed line traces back to ASR output.

## D47 — Replace source speech with silence instead of deep ducking

- **Decision:** Source speech windows in the original bed are now silenced completely (`DUCK_GAIN = 0`) instead of attenuated to ≈−33 dB. Non-speech stretches keep the 0.7 bed gain. VAD windows separated by ≤0.35 s are merged, and padding is widened to 250 ms.
- **Why:** Reviewers could still hear the original English underneath the dub at −33 dB, especially with quiet dubbed speech or headphones. The assignment only asks to preserve non-speech audio, not the original voice.
- **Implementation:** `audio_mix.build_audio_track()` merges adjacent VAD ranges before applying the envelope, so short pauses cannot expose speech fragments. The speech-only bus used for sync measurement is unchanged.
- **Consequence:** The dub is clean wherever VAD detected speech. As before, VAD is energy-based, so a very quiet utterance missed by VAD remains in the bed; this is the main residual-risk case. Supersedes the −33 dB choice in D39.

## D48 — Capital-start fallback for unpunctuated ASR

- **Decision:** When a transcript chunk contains **no** sentence-ending punctuation, deterministic segmentation splits before a word starting with a capital followed by a lowercase letter. All-caps acronyms, one-letter words and number phrases (`ninety one eighty degrees`) are never split. `split_long_pieces()` also prefers such a boundary before its last-resort character cut.
- **Why:** `out_ta_new_001` was run with `--no-llm`, so no cleanup punctuation existed. The 331-character chunk was cut at the 180-character limit between `ninety` and `one eighty degrees`; Indic-Translate received two fragments, lost continuity and repeated elements in Tamil. Punctuation is still the primary boundary when available.
- **Implementation:** `segmentation.split_on_capitals()` is used by `split_sentences()` only when `SENTENCE_BOUNDARY` finds nothing; `_capital_cut()` guides forced long-piece splits. `build_segments()` passes `min_chars` so tiny fragments are not created.
- **Consequence:** Offline/no-LLM runs now produce sentence-like dubbing units and keep numeric expressions together. Proper nouns can still look like sentence starts when there is no punctuation at all; the guarded LLM cleanup remains the preferred path.

## D49 — Batched segment-level LLM rewrite with timing preserved

- **Decision:** Sentence formatting now happens **after** segmentation. Each timed segment is wrapped in `[c001_s01] ... [/c001_s01]` markers, and many segments are sent in one LLM call; the returned text is applied back to the same segment id and start/end. `--cleanup-max-tokens` still controls the batch size. A segment rewrite is accepted only if its canonical token sequence matches a deterministic expectation; otherwise that segment alone falls back to its source text.
- **Why:** The user wanted properly formatted English sentences and fewer LLM calls than one per segment, without disturbing the already-correct VAD timings. Rewriting whole chunks before segmentation could still cut a rewritten sentence at a chunk boundary, so timing was kept as the fixed backbone and only the text was rewritten.
- **Implementation:** `rewrite.rewrite_segments()` batches segments, parses ordered markers, validates non-English output, length ratio and token coverage, and records per-segment outcomes. `pipeline.build_context()` deep-copies the raw transcript, rewrites only `Segment.text`, and writes it to `transcript.en.cleaned.json`; raw `transcript.en.json` stays unchanged. `report.json` records batch count, per-segment accept/fallback reasons and character counts under `transcript_cleanup.strategy = batched_segment_rewrite`.
- **Consequence:** Roughly one LLM call per token-budget batch instead of one per segment. Segment ids, speakers and timestamps are identical in both transcripts, so sync and caching remain stable. The LLM may split a segment into two or three sentences inside its marker, but cannot move words between segments; a sentence genuinely spanning two VAD chunks is still split at that chunk boundary.

## D50 — Reliable batch sizes and atomic state writes

- **Decision:** Cap rewrite batches at 10 segments / 900 characters regardless of `--cleanup-max-tokens`, recursively split a batch that returns empty, and retry Windows `os.replace()` failures in `JobState.save()` before falling back to an in-place write.
- **Why:** A live run passed all 43 segments in one batch; the local `openai/gpt-oss-20b` model returned an empty response, which the JSON parser silently treated as a fallback, so no sentence was rewritten. A later run hit a transient WinError 5 on the state file and skipped one segment even though the overall job reported `ok`.
- **Implementation:** `rewrite.py` defines `MAX_SEGMENTS_PER_BATCH` / `MAX_CHARS_PER_BATCH`, recurses on empty output, and reports actual `llm_calls` separately from planned batches. `state.py` retries the atomic rename with exponential backoff. New tests cover batching caps, empty-batch retry and the transient replace lock.
- **Consequence:** The 43-segment sample now rewrites in 5 LLM calls with all 43 segments accepted and zero fallbacks; the resumed run finishes with 43/43 `ok` segments, 43 SRT cues and all 43 clips in the final mix. The state fix prevents transient file locks from silently dropping segments.

---

## D51 — Translation guards, reviewed overrides and speed-fit rebuild

- **Decision:** Normalize ambiguous spoken degree values before translation (`one twenty` -> `120`, `three sixty` -> `360`, `one hundred and ten` -> `110`, etc.), and apply a deterministic per-segment Tamil override map for defects the translation model repeatedly produced. Rebuild the final audio with zero overlap, zero content truncation and a 1.35x speed cap.
- **Why:** The raw translation review contained material errors — `WHOLE` became `உலக சுகாதார அமைப்பு` (World Health Organization), `one twenty` became `ஒரு இருபது` (20), `non common arms` became `பொதுவான ஆயுதங்கள்` ("weapons"), one segment contained stray Bengali text, and 18 translations were long enough to force >1.35x speed-up when fitted without overlap.
- **Implementation:** `translation_guard.py` owns `normalize_english_for_translation()` and `TRANSLATION_OVERRIDES`; `pipeline.translate_segment()` and `generate_translations_review.py` call both. `apply_overrides_and_resynth.py` applies the reviewed text, re-synthesizes only changed clips, then invokes `rebuild_speedfit.py` to place full clips at their original onsets with exact speed-up and no overlap. Tests cover number normalization, override selection and Tamil-script validation.
- **Consequence:** 18 segments were corrected and re-synthesized; the final 43-segment mix has 0 overlaps, 0 s of cut content, max speed 1.3353x and all 43 SRT cues. The final video is `out_ta_new_004_synthmix/ta/video.ta.mp4`; the pre-override variants remain as `video.ta.overlap.mp4`, `video.ta.cut.mp4` and `video.ta.speedfit.mp4`.

---

## D52 — Integrated translation guards, review artifacts and fit policy

- **Decision:** Make the translation guard, pre-TTS validation and no-overlap speed-fit part of the main pipeline instead of one-off scripts. Add `--fit-policy` (`stretch`, `speedfit-no-overlap`, `raw-overlap`), `--max-speed` (default 1.35) and `--translation-overrides`.
- **Why:** The manual fix produced a correct final video but required four separate scripts. The user asked whether the pipeline itself could handle the issues discussed.
- **Implementation:** `translation_guard.py` exposes `load_job_overrides()`, `resolve_translation_override()` and `validate_translation()`. `pipeline.py` loads caller-supplied overrides in `build_context()`, validates every translation before TTS, writes `translations_review.<lang>.json`, and implements all three fit policies inside `process_segment()`. `--fit-policy speedfit-no-overlap` is the default.
- **Consequence:** One CLI invocation now produces a no-overlap, full-content dub with speed capped at 1.35, or fails the affected segment before spending TTS credit. Existing saved jobs are unaffected unless `resume` reuses an old fit file.

---

## D53 — Submission hygiene: no built-in demo text, clean recipe layout

- **Decision:** Remove all target-language phrase maps from the core package. Reviewed translations are supplied only through `--translation-overrides`; an example file documents the format. Move one-off diagnostics, rebuild scripts and logs out of the recipe root into git-ignored `local_artifacts/`, remove the redundant top-level `bodhan_dub/` path shim, and document `pip install -e ".[dev]"` as the supported setup.
- **Why:** The assignment makes "logic special-cased to your demo videos" an automatic fail and requires a clean `<recipe>/{README.md, pyproject.toml, .env.example, src/bodhan_dub, tests}` layout. Built-in Tamil strings and a 30-file root of ad-hoc scripts were therefore incompatible with submission even though they had been useful during development.
- **Implementation:** `translation_guard.py` now ships only generic number normalization, script/number/bad-phrase validation and caller-supplied override loading. `translation_overrides.example.yaml` shows the YAML/JSON key forms (segment id or full English sentence). `README.md` was rewritten around the assignment's required sections; `.gitignore` now excludes all generated media, caches and `local_artifacts/`. `Dockerfile`, `README.md` and tests were updated for the `src` layout.
- **Consequence:** The committed recipe contains no video-specific target text and no media. Hidden videos run on generic behavior unless the caller explicitly supplies a review file. The earlier corrected outputs remain locally under git-ignored `out_*` directories.

---

## D54 — Embedding-based speaker IDs replace the pitch proxy

- **Decision:** Replace the spectral-centroid/ZCR speaker heuristic with optional SpeechBrain ECAPA-TDNN embeddings, conservative cosine clustering, confidence-based one-speaker fallback and timestamp-based segment mapping. Speaker IDs remain gender-neutral; voice selection uses deterministic library slots and keeps `voices.yaml` overrides authoritative.
- **Why:** Acoustic brightness is not speaker identity, so the old path could split one presenter or merge two. The assignment asks for stable voices, not research-grade diarization or voice cloning.
- **Implementation:** New `speaker.py` lazily loads and caches the model, resamples to 16 kHz, batches/L2-normalizes embeddings, clusters with documented thresholds, and degrades to one speaker on every failure. `build_segments` accepts a `speaker_map`; `build_context` clusters once per video and writes `speaker_detection` diagnostics to the report. `voices.choose_voice` maps speaker IDs to fixed library voices and treats `male`/`female` override keys as slot labels, not detected traits. The old helpers stay only for import compatibility and are no longer called by the pipeline.
- **Consequence:** Speaker detection is optional (`pip install -e ".[speaker]"`), never a hard pipeline dependency. Offline tests with injected embeddings cover 1/2/3 speakers, weak evidence, short/empty audio, model failure, overrides, Tamil defaults and determinism. No real-video accuracy claim is made; synthetic comparison only shows the new path avoids two known failure modes of the old proxy.

---

## D55 — Background-noise-aware VAD

- **Decision:** Keep energy hysteresis for candidate detection, but add a second evidence pass using unsmoothed level, stationarity and spectral flatness. Reject stationary music/hiss beds, broadband bursts and short level transients before any ASR call, and remove the old fallback that promoted an entire clip to speech.
- **Why:** A steady background bed or the leading decaying transient in `sample3.mp4` could cross the old energy thresholds, causing Indic-Transcribe to hallucinate `No`. The assignment explicitly requires non-speech stretches to remain non-speech.
- **Implementation:** `vad.py` adds `_spectral_flatness()` and `looks_like_speech()`; thresholds (`--vad-*`) live in `config.py`, are validated in `Settings`, are passed from `build_context()`, and are reported under `options.vad`. Test fixtures now use gated tone bursts rather than a continuous sine, and new tests cover steady beds, noise bursts, leading clicks and speech over music.
- **Consequence:** Ambiguous clips are skipped rather than guessed. Very quiet speech within ~15 dB of the measured floor may be skipped; speech-like music remains a residual limitation. A fresh `sample3.mp4` run is needed before claiming the historical output has changed.

---

## D56 — Opt-in QA regeneration without retranslation

- **Decision:** Wire the previously unused `--retry-on-qa-failure` flag into `process_segment()`. A failed QA can re-render TTS and re-run back-transcription, bounded by `--max-qa-attempts` (default 2). The translation already stored on the segment is reused verbatim.
- **Why:** Indic-Speak sometimes repeats or omits content. Flagging the failure is safe but leaves a defective clip; regeneration should spend another TTS/QA call without repeating the paid Indic-Translate call.
- **Implementation:** `render_fresh_audio()` centralizes synthesis/fit so timing retries and QA retries share one path. The QA loop records `qa_attempts`, `retries_by_stage.qa` and `retries_by_stage.tts`, revalidates regenerated audio, and only then overwrites the QA result. Default behavior remains flag-and-continue. New tests prove the default does not retry and the opt-in path calls TTS/QA twice but translation once.
- **Consequence:** Operators can choose between minimum spend (`qa_mode=full`, flag only) and recovery (`--retry-on-qa-failure`) per job. Every regeneration is bounded and visible in the report.

---

## D57 — Optional paragraph-level translation with a comparison artifact

- **Decision:** Add `--translation-context {segment,paragraph,compare}`. `segment` preserves the original one-call-per-segment behavior. `paragraph` groups adjacent cleaned English segments into one Indic-Translate request using stable `[c001_s01] ... [/c001_s01]` markers and maps the returned text back by ID. `compare` runs both paths, uses paragraph text for the dub, and writes `translation_context_comparison.<lang>.json` for A/B review.
- **Why:** Indic-Translate exposes no dedicated context field. Sending neighbouring sentences in the same `text` field is the only way to test whether extra paragraph context improves pronouns, degree values and terminology without changing the model or adding an LLM to target-language generation.
- **Implementation:** `translation_context.py` builds marker-wrapped batches bounded by `--paragraph-max-segments` and `--paragraph-max-chars`, then parses markers tolerantly. Missing, malformed or validation-blocking markers fall back to the existing single-segment Indic-Translate call. Prepared translations are passed into segment workers so no call is repeated, and token counts for a batch are distributed deterministically. Translation overrides and guards still run after the context stage.
- **Consequence:** `paragraph` costs roughly one call per paragraph instead of one per segment, with per-segment fallback only when needed. `compare` intentionally pays for both paths and reports changed segments, blocking validation notes and QA status side by side; it does not claim a quality improvement without human or downstream QA evidence.

---

## D58 — Optional pre-translation English condensation

- **Decision:** Add `--pre-translation-condense`, `--condense-words-per-second` and `--condense-min-words`. When a segment has more English words than its available duration can comfortably hold, shorten the English **before** Indic-Translate instead of relying only on TTS speed-up or post-TTS condensation.
- **Why:** A long sentence in a short VAD window otherwise needs a high speed factor. Condensing first keeps synthesized speech natural and gives the translator a shorter, cleaner input.
- **Implementation:** `precondense_segments()` computes a word budget from the segment window and a conservative 2.6 words/second default. `condense_english()` now validates candidates: for this path every numeric value and glossary term must survive; the LLM may only shorten English. An unsafe LLM reply falls back to clause-wise trimming, and the original text is kept if trimming would lose a protected value. Raw/cleaned transcripts stay unchanged; `segments.<lang>.json` records `pre_translation_condensed` and `source_condensed`.
- **Consequence:** This stage is opt-in because it can remove non-critical detail. The existing timing retry remains as a second safety net. Paragraph and compare modes use the condensed text in their markers and comparison artifact.

---

## D59 — Gentle fit with measured feedback loop

- **Decision:** Keep `speedfit-no-overlap` as the default fit policy. Add `--gentle-max-speed` (default 1.12) and `--stretch-backend {ffmpeg,librosa}` (default `ffmpeg` atempo). After TTS, compare the measured trimmed clip duration with its slot; if the required stretch exceeds the gentle cap, shorten the English again, retranslate, re-synthesize and re-measure, bounded by `max_seg_attempts`.
- **Why:** English word-count estimates cannot predict Hindi TTS duration, and the librosa phase vocoder sounds hollow above roughly 1.1×. Measuring the actual synth clip and retrying from translation avoids both a poor-sounding stretch and a wasteful full-pipeline restart. ASR, VAD, segmentation and speaker assignment are source-video properties and must not be repeated.
- **Implementation:** `render_fresh_audio()` now records `tts_duration_s`, `fit_target_s`, `hollow_risk` and `english_versions_tried`. The retry updates `source_for_translation` so successive attempts condense the current text, not the original. Protected terms exclude common sentence starters, filler words and stopwords while preserving numbers, acronyms, technical terms, explicit user glossary entries, and semantic words such as `YES`/`NO`/`NOT`. Language reports include `fit_actions`, `hollow_risk_segments`, `gentle_max_speed` and `stretch_backend`.
- **Consequence:** Most clips use `gentle_speed_up` and stay near 1.0×; only genuinely over-budget clips consume an extra translation/TTS attempt, and the hard 1.35× cap still causes a skipped segment with a preserved translation.

---

## D60 — Pitch-only speaker grouping

- **Decision:** Remove embedding-based speaker diarization. Replace the optional SpeechBrain ECAPA path in `speaker.py` with a YIN-style fundamental-frequency estimator over short VAD speech windows, conservative log-pitch clustering and the existing one-speaker fallback. `--speaker-backend` now accepts `pitch` (default) or `off`; model/device/cache flags and the optional `speaker` extra are removed.
- **Why:** The requested design is pitch-only. It also removes a ~100 MB model download, a torch/SpeechBrain optional dependency and a source of non-determinism from the dubbing run. Pitch is a heuristic grouping cue, not identity verification, and never infers gender.
- **Implementation:** Each 2.5 s window is analysed in 40 ms frames. Frames below `--speaker-min-rms` or without a normalized autocorrelation peak of at least `--speaker-min-autocorrelation` are discarded; at least `--speaker-min-voiced-fraction` of frames must be voiced. The median F0 is clustered in log2 space, splitting only when a gap passes `--speaker-min-pitch-gap-semitones`, `--speaker-max-pitch-spread-ratio`, observation-count and speech-duration checks. Confidence uses the gap relative to the minimum; a weak split falls back to `speaker_0`. Diagnostics now record `pitch_hz`, `pitch_windows`, `pitch_gap_semitones` and `within_spread_semitones` instead of embedding similarities.
- **Consequence:** Speaker detection needs no model download and cannot fail because of a missing optional dependency. Tests synthesize tones at different F0 values instead of injecting embeddings. Overlapping speech, tonal music, falsetto and atypical ranges remain limitations and can still trigger the one-voice fallback.

---

## D61 — Quality-target enforcement and measured evidence

- **Decision:** Enforce the assignment's 0.85×–1.20× speed range in `Settings` and in `quality_targets.speed_change`, make full Indic-Transcribe back-transcription the default so per-segment CER is measured, add a post-mix sync-correction loop, and measure final loudness from the muxed MP4 with FFmpeg `ebur128`.
- **Why:** The earlier report used a 1.35× fit cap, a 0.0 CER placeholder when QA was off, sync outliers up to 680 ms, and a loudness note rather than a measurement. Each of those is an explicit evaluation target and must be evidence-backed.
- **Implementation:** `max_speed` defaults to 1.20 and is clamped to `STRETCH_MAX`; `speed_violations` compares against `STRETCH_MIN`/`STRETCH_MAX`. `qa_mode` defaults to `full`, and language payloads plus `quality_targets.content_fidelity` now carry `cer_measured_segments` and `per_segment_cer`. After the first mix, `correct_placement_sync()` shifts and trims clips outside a 250 ms internal margin, rebuilds the MP4, and re-measures (at most two passes). `measure_loudness()` stores `observed_integrated_lufs` and `passed` in `quality_targets.loudness`. The offline remixer applies the same correction and loudness measurement.
- **Consequence:** Sync, speed, coverage, CER, length, loudness and runtime are recorded from the final artifacts. `--qa-mode selective`/`off` remain explicit cost overrides, and the measured feedback loops never repeat ASR, VAD or speaker detection.

---

## Open items

- Full coverage rerun for hi/bn still needs additional Bodhan credit; lower `--max-workers` to 2–3 to avoid Groq 429s.
- Native-speaker review of back-transcription CER still valuable (Indic-Transcribe's own CER is ~18%).
- Optional stretch goals not implemented: Indic-OCR on-screen text, demucs-style vocal separation.
