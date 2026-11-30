# Phase 0 Audit — `bodhan_dub`

Date: 2026-11-30  
Scope: current worktree under `examples/video_dubbing_pipeline/`  
Baseline supplied by the user: `109 passed, 1 skipped`; `ruff check src tests` clean.

This is a **read-only audit**. No pipeline code, tests, configuration, dependencies, or output formats were changed. The only file created in this phase is this document.

Line references below point to the current worktree. Many code files are already modified but uncommitted, so the audit describes the worktree, not `HEAD`.

---

## 0. Verdict and stop condition

Phase 0 found several contradictions with the non-negotiable requirements. Per the working rule, **stopping after Phase 0** and summarizing before any Phase 2 work.

The core dubbing logic is coherent and has meaningful unit guards, but the deployment/runtime layer is demo-grade:

1. **Long videos are not processed properly.** Source audio and the final mix are held as whole-file arrays; every ASR chunk re-reads the full 16 kHz WAV; FFmpeg makes repeated full-file passes. Context decisions sample only the beginning of the video. See §4.
2. **Quality can degrade silently.** Skipped segments, QA flags, failed sync measurement, loudness fallback, and FFmpeg stretch fallback can still end with `run.status = ok` and CLI exit `0`. See §5 and §7.
3. **No production service layer exists.** The web layer is FastAPI with an inline HTML page, a process-local `JOBS` dict, one daemon thread per upload, no auth, no rate limit, no durable queue, no cancellation, no signed URLs, and no persistence after restart. See §5, §7, and §8.
4. **No cloud-agnostic adapter boundary.** Storage is local disk, the queue is a Python thread, and the Bodhan base URL is a hardcoded constant. See §8.
5. **Cache and resume are not version-safe or idempotent.** `CACHE_VERSION` is written to metadata but never checked on read; cache keys omit model/config versions; state writes are process-local and can fall back to non-atomic writes. See §5 and §7.
6. **"Remove Streamlit and use proper backend/frontend frameworks":** there is **no Streamlit code** in this snapshot; the existing web layer is `FastAPI` plus an inline HTML string (`src/bodhan_dub/webui.py:16-25`, `:28-84`). The literal "remove Streamlit" is therefore already satisfied/N/A, but the intent is **not**: there is no separated frontend project, no API client layer, no auth, and no durable backend job model. This needs an explicit framework decision before Phase 4.

---

## 1. Actual data flow

### 1.1 Entry points

| Entry point | Flow | Refs |
|---|---|---|
| CLI normal run | `argv` → `build_parser()` → `Settings` → `run_pipeline()` → JSON summary / exit code | `src/bodhan_dub/__main__.py:14-102`, `:113-168` |
| CLI `--web` | `parse_args()` → `webui.main()` → `uvicorn.run(app)` | `src/bodhan_dub/__main__.py:105-111`; `src/bodhan_dub/webui.py:173-180` |
| Web upload | multipart POST → validate language codes only → write whole upload to `web_outputs/<job_id>/` → create in-memory `JOBS[job_id]` → daemon thread calls `run_pipeline()` | `src/bodhan_dub/webui.py:92-145` |
| Remix | read report/cache → rebuild MP4/SRT offline; no Bodhan calls | `src/bodhan_dub/remix.py:1-5`, `:51-62`, `:75-134` |

> Compatibility note: the documented `python -m bodhan_dub --web ...` command is currently broken because `--input`, `--langs`, and `--out` are `required=True` at `src/bodhan_dub/__main__.py:20-22`, while the `--web` branch runs only after `parse_args()` at `:105-111`.

### 1.2 Processing pipeline

```text
input video
  → ffprobe + 16 kHz WAV extraction
  → whole-file NumPy array + VAD
  → <=26 s chunk WAVs
  → Indic-Transcribe per chunk (English)
  → deterministic segmentation + optional English LLM rewrite
  → glossary extraction (optional LLM, English only by prompt)
  → per target language:
       voice/style plan
       window translation (4 segments / 1000 chars default)
       per-segment TTS
       timing fit (pad / <=1.20x / English condensation)
       optional QA back-transcription + CER
       write segment WAVs
       whole-timeline audio mix + source-speech suppression
       full-file mux + up to 2 sync correction remuxes
       loudness measurement
       SRT + segment JSON + review JSON
  → report.json
```

| Stage | Owner | Refs |
|---|---|---|
| Top-level orchestration, language fan-out, cleanup | `pipeline.py` | `src/bodhan_dub/pipeline.py:57-126` |
| Probe, audio extraction, VAD, ASR chunks, transcript, glossary | `source.py` | `src/bodhan_dub/source.py:68-221` |
| Window translation plan and validation | `translation.py` | `src/bodhan_dub/translation.py:266-304`, `:383-570` |
| Per-language orchestration | `language.py` | `src/bodhan_dub/language.py:124-422` |
| Per-segment translate → TTS → fit → QA state machine | `segment.py` | `src/bodhan_dub/segment.py:442-567` |
| English-only normalization/condensation | `text.py` | `src/bodhan_dub/text.py:54-183` |
| Bodhan clients, cache, retries, accounting | `clients.py` | `src/bodhan_dub/clients.py:81-679` |
| Timing fit | `timing.py` | `src/bodhan_dub/timing.py:42-101` |
| Full-timeline mix and ducking | `audio_mix.py` | `src/bodhan_dub/audio_mix.py:38-136` |
| Onset sync measurement/correction | `sync.py` | `src/bodhan_dub/sync.py:39-239` |
| FFmpeg extraction/stretch/loudness/mux, SRT | `media.py` | `src/bodhan_dub/media.py:15-209` |
| Resume state | `state.py` | `src/bodhan_dub/state.py:18-127` |
| Cost/latency/quality report | `report.py` | `src/bodhan_dub/report.py:149-302` |

Source preparation is done once per job and shared across languages (`src/bodhan_dub/pipeline.py:76-84`); languages then run in a `ThreadPoolExecutor` (`:85-92`).

---

## 2. State inventory

### 2.1 In-memory state

| State | Owner | Lifecycle | Risk | Refs |
|---|---|---|---|---|
| `JOBS[job_id]` | Web process | Until server restart; never cleaned | Lost on restart, shared across all users, inconsistent reads from worker/request threads, unbounded growth | `src/bodhan_dub/webui.py:24`, `:126-156` |
| `LogBufferHandler.records` | Web job logger | Capped at 1000 records | Earlier logs lost on long jobs; no lock around append/rotate | `src/bodhan_dub/logging_utils.py:43-58`; `webui.py:122-124` |
| `SourceData` | One pipeline invocation | Held in memory until all languages finish | Contains full 16 kHz array, full 48 kHz original audio, all chunks/transcripts | `src/bodhan_dub/source.py:204-221`; `pipeline.py:76-92` |
| `CostLedger._events` | One pipeline invocation | Persisted once via `report.json` | Unbounded list; lost on crash | `src/bodhan_dub/accounting.py:80-99`; `report.py:171-175`, `:299` |
| `Cache._key_locks` | Client objects | Process lifetime | Grows per unique payload; process-local only | `src/bodhan_dub/clients.py:92-110` |
| `CallStats` per API | Client objects | Process lifetime | `+=` updates from many threads without a lock; undercount risk | `src/bodhan_dub/clients.py:188`, `:227-232`, `:298`, `:326`, `:391`, `:524`, `:593` |
| `TranslateClient._chat_only` | Translate client | Process lifetime | Per-process switch; not coordinated across workers | `src/bodhan_dub/clients.py:416-417`, `:452-477` |
| Thread pools | Pipeline/source/language | Per job | Nested `ThreadPoolExecutor`s; no separation of CPU vs API pools; no global cap across jobs | `pipeline.py:85`, `source.py:104`, `language.py:175` |

### 2.2 Local disk state

| Path/key | Writer | Reader | Cleanup | Risk | Refs |
|---|---|---|---|---|---|
| `<out>/.state/<job_id>.json` | `JobState.save()` | Resume reads in `segment.py`/`translation.py` | None | Whole JSON rewritten on every segment transition; process-local lock; fallback in-place write; no file lock/CAS; stale state not invalidated when source/config changes | `state.py:30-48`, `:63-88`, `:108-127`; `segment.py:363-375`, `:483-523`; `translation.py:405-414` |
| `<work>/<work_key>_16k.wav`, `_original48k.wav`, `_<chunk>.wav` | `source.py` / `media.py` | Source ASR, speaker, segmentation, mix | Deleted by cleanup before `keep_intermediate/resume` early return | `work_key` is path + size, not content; shared temp dir; cross-job collision | `source.py:79-82`, `:107-108`, `:201-203`; `pipeline.py:43-49` |
| `<out>/<lang>/.work/*_synth.wav`, `*_fit.wav`, `*_qa.wav`, `*_sync.wav`, `mixed.wav`, `speech_*.wav` | Segment/mix/sync | Fit reuse, sync, mux | Only when not `keep_intermediate` and not `resume` | Large disk footprint; stale fit/sync WAV reuse after config changes | `segment.py:208-212`, `:380-382`, `516-523`, `569-576`; `audio_mix.py:59-67`, `:86`, `:124`; `sync.py:175-185`; `pipeline.py:49-54` |
| `<out>/transcript.en.json`, `transcript.en.cleaned.json` | `source.py` | Remix, report, reviewers | None | Full transcript in memory and rewritten wholesale | `source.py:180-187` |
| `<out>/<lang>/segments.<lang>.json`, `translations_review.<lang>.json`, `subtitles.<lang>.srt`, `video.<lang>.mp4` | `language.py`, `media.py` | Web download, remix, reviewers | None | Non-atomic in-place writes; final MP4 overwritten directly | `language.py:73-121`, `:201-203`, `:273-276`; `media.py:176-183`, `:198-209` |
| `<out>/report.json` | `report.py` | CLI summary, web status, remix | None | Single non-atomic write at end; full ledger/segment records embedded | `report.py:272-302` |
| `<out>/.cache/{transcribe,translate,speak}/*` | `clients.py` | `clients.py` | None; no TTL/eviction | Version metadata written but never enforced; unbounded | `clients.py:87-174`, `:189` |
| `web_outputs/<job_id>/<upload>` and `web_outputs/<job_id>/out/*` | `webui.py` | Download endpoint | None | Unbounded; no retention/tenant ownership; upload buffered fully in memory | `webui.py:25`, `:105-117`, `:159-170` |

---

## 3. Bodhan and external API call inventory

### 3.1 Shared transport

All three Bodhan clients share `BaseClient._request`:

- HTTP: `requests.request(..., timeout=120, ...)` inside a `BoundedSemaphore(settings.max_workers)` (`src/bodhan_dub/clients.py:220-221`; semaphore created at `:675-679`).
- Attempts: `max_transcribe_retries=4`, `max_translate_retries=4`, `max_synth_retries=3` (`config.py:176-178`; read at `clients.py:375`, `:458`, `:491`, `:570`).
- Backoff: `min(8.0, 0.6 * 2**(attempt-1)) + U(0, 0.25)`; numeric `Retry-After` capped at 30 s (`clients.py:192-199`, `:263-278`); `time.sleep` blocks the worker thread (`:283`).
- Retryable statuses: `{408, 409, 425, 429, 500, 502, 503, 504}` plus special-case 401 before final attempt (`clients.py:31`, `:272`; `retries.py:14-32`).
- No idempotency key/request token is sent (`clients.py:386-388`, `:466-467`, `:499-500`, `:581-582`).
- No token bucket, per-key budgets, circuit breakers, bulkheads, or global deadline exist.
- Stage-level retry in `retries.py:41-102` is a second, independent retry budget on top of transport retries.

### 3.2 API cards

| API | Endpoint / call | Input | Output | Batched? | Retry | Timeout | Cache | Model pinning |
|---|---|---|---|---|---|---|---|---|
| Indic-Transcribe (source) | `POST {BASE}/v1/audio/transcriptions` (`clients.py:372-389`) | 16 kHz chunk WAV, `model=indic-transcribe`, `language=en` (`:386-388`) | `text` string (`:390`) | No; one <=26 s chunk per call (`source.py:103-123`) | transport 4 × stage 2 (`clients.py:375`; `source.py:110-122`) | 120 s/attempt | key includes op/language/model/raw bytes (`:361`); no version enforcement | class string only (`:351`) |
| Indic-Transcribe (QA) | same endpoint | fitted target-language WAV, target language, `qa=True` | back-transcript string | No; per sampled/full segment | transport 4 × stage 2 (`segment.py:307-329`) | 120 s/attempt | same key namespace; `qa` omitted from key (`clients.py:361`) | class string only |
| Indic-Translate (native) | `POST {BASE}/translate` (`clients.py:455-468`) | `text`, `target_language`, `script`, optional `max_output_tokens` (`:439-441`, `:467`) | dict with `translation`, `truncated`, `usage` (`:469`, `:517-525`) | **Yes**: windows of up to 4 segments / 1000 chars (`translation.py:266-304`, `:501-505`) | transport 4 × window stage 2 × segment stage 2 × truncation/fallback/condense loops (`clients.py:458`; `translation.py:241-263`, `:346-364`; `segment.py:101-111`, `:215-303`) | 120 s/attempt | key includes text/params but not version/key (`clients.py:442-448`) | class string only (`:406`) |
| Indic-Translate (chat fallback) | `POST {BASE}/v1/chat/completions` (`clients.py:488-501`) | `model=indic-translate`, target/script, user message (`:480-487`) | mapped into same translation dict (`:502-513`) | Same as above | transport 4; one-time switch on 404/405 (`:452-477`) | 120 s/attempt | same key as native | class string only |
| Indic-Speak | `POST {BASE}/v1/audio/speech` (`clients.py:567-583`) | target text, `voice`, `instructions={lang, style}`, model (`:550-558`) | WAV bytes, validated with `soundfile.info` (`:584-592`) | No; one segment per call (`segment.py:143-148`) | transport 3 × stage 2 × render attempts up to 3 × optional QA regeneration (`clients.py:570`; `segment.py:156-166`, `:215-303`, `:401-425`) | 120 s/attempt | key includes text/voice/language/style but not version/key (`:559-565`) | class string only (`:539`) |
| Optional LLM | `OpenAI.chat.completions.create` (`clients.py:622-632`) | English-only prompts at current call sites (see §3.3) | JSON parsed with fallback (`clients.py:641-655`) | Rewrite is batched; others are per job/language/segment | SDK `max_retries=2` (`clients.py:617`) | 60 s (`clients.py:617`) | None | env `LLM_MODEL` (`config.py:357-358`) |

Bodhan base URL is hardcoded: `BODHAN_BASE_URL = "https://api.bodhan.ai"` (`src/bodhan_dub/config.py:24`).

### 3.3 LLM boundary and target-language constraint

Current LLM call sites:

- English rewrite: `src/bodhan_dub/rewrite.py:139-142`, `:164-197` — ASCII-only and canonical-token checks.
- Glossary extraction: `src/bodhan_dub/glossary.py:58-75` — prompt says English only, but validation only checks `isinstance(list)`.
- Style selection: `src/bodhan_dub/voices.py:66-80` — constrained to `STYLE_CHOICES`.
- English condensation: `src/bodhan_dub/text.py:162-177` — `_valid` enforces shorter, ASCII-only, numeric and protected-term preservation.
- Dormant LLM segmentation: `src/bodhan_dub/segmentation.py:324-336` — no ASCII check; currently disabled by `source.py:141-143`.

Dubbing target text is sourced from Indic-Translate or explicit `--translation-overrides` (`translation.py:117-153`, `:174-238`; `segment.py:119-126`). The live risk is unvalidated non-English glossary terms from the LLM entering the English condensation prompt (`glossary.py:63-75`; `text.py:170-171`). A hard test that fails if any LLM path emits target-language text does not exist.

---

## 4. Whole-video assumptions and 3-hour impact

| Assumption | Evidence | 3-hour impact |
|---|---|---|
| CLI scope is explicitly 1–15 minutes | `src/bodhan_dub/__main__.py:20`; `docs/CAVEATS.md`; assignment text | No first-class path for 3 h jobs. |
| Entire 16 kHz audio loaded into one NumPy array | `source.py:80-82`; `media.py:59-66` | ~0.69 GB float32 for audio alone; VAD temporaries add more. |
| Every ASR chunk re-reads the whole 16 kHz WAV | `source.py:103-108`; `media.py:83-86` | ~416+ chunks × ~0.69 GB = hundreds of GB of avoidable reads. |
| Entire 48 kHz original audio extracted and read | `source.py:201-203`; `media.py:47-56`; `audio_mix.py:90-92` | ~2.07 GB float32 in RAM plus ~1 GB WAV on disk. |
| Final mix allocates several whole-timeline arrays | `audio_mix.py:49`, `:57-73`, `:88-124` | Multiple ~2 GB arrays per language; default 4 languages can be concurrent (`config.py:173`). |
| Repeated full-file FFmpeg passes | `media.py:38-56`, `:133-173`, `:176-183`; `language.py:227-276` | Extraction, two-pass loudness, measurement, and up to 3 muxes per language scale linearly with duration. |
| Resume reruns all source work | `pipeline.py:76-79`; `source.py:68-221` | Cache helps paid ASR, but extraction/VAD/chunking/speaker/rewrite/glossary still rerun. |
| Whole state/report JSON rewritten repeatedly | `state.py:63-88`; `report.py:299` | O(N²) disk writes with thousands of segments. |
| Context samples only the beginning | style from first 20 segments (`language.py:37-40`); glossary from first 12,000 chars capped at 80 terms (`glossary.py:63-75`); speaker analysis capped/sampled (`speaker.py:188-193`) | Late-video terminology, tone, and speakers are invisible; quality diverges from short-video behavior. |
| Full QA is per-segment paid back-transcription | `config.py:186-193`; `qa.py:103-118`; `segment.py:341-438` | At 3 h, rate/budget pressure can create flagged or skipped segments; `run.status` can still be `ok`. |
| Translation is bounded, not global | `translation.py:266-304` | No single unbounded translation request, but cost/records grow linearly with segment count. |

---

## 5. Concurrency, resilience, and quality hazards

### P0 hazards

1. **Web job model is unsafe for public use**  
   `JOBS` is a process-global dict (`webui.py:24`); each upload spawns an unmanaged daemon thread (`:132-144`); no auth, ownership, rate limit, concurrency cap, cancellation, or durable persistence. Multi-worker/restart loses jobs.

2. **Uploads are proxied through the web worker**  
   `await video.read()` buffers the entire upload in memory and writes it directly (`webui.py:108-110`). No MIME sniffing, ffprobe validation, duration/size cap, or unexpected-stream rejection.

3. **Final artifacts are not atomically published**  
   Direct `write_text`/`sf.write`/`ffmpeg -y ... out` paths: `language.py:82-120`, `media.py:69-72`, `:176-183`, `source.py:182-187`, `report.py:299`. Remix already demonstrates the safer staged-then-`os.replace` pattern (`remix.py:75`, `:132-134`). A killed worker can leave truncated files that look complete.

4. **State writes are not cross-process safe**  
   `threading.Lock` is process-local (`state.py:34`); two processes with the same job id/out can last-writer-wins. After six `os.replace` failures, `save()` falls back to in-place `write_text` (`state.py:74-88`).

5. **Work temp keys collide**  
   `work_key = digest({"input": str(path), "size": size})` (`source.py:79`). Same path + same size different content reuses/overwrites WAVs; shared temp dir is not job isolated (`config.py:231`). Cleanup globs and deletes those files before the `keep_intermediate/resume` early return (`pipeline.py:43-49`).

6. **No queue, backpressure, fairness, or admission control**  
   No queue implementation; one thread per web request; per-job semaphore only (`clients.py:675-679`). No per-user/tenant concurrency, daily quotas, queue position, ETA, or 429-only-at-queue-limit behavior.

### Quality-specific degradation paths

- Source ASR failure becomes empty text and the chunk is skipped (`source.py:124-132`); language still returns `status="ok"` (`language.py:308-310`) and `run.status` stays `ok` (`report.py:183-186`).
- `DUCK_GAIN = 0.0` silences all source-speech windows, including music under speech (`audio_mix.py:22-24`, `:94-118`).
- Loudness normalization failure uses raw speech with only a warning (`audio_mix.py:62-67`).
- FFmpeg stretch failure silently falls back to librosa phase vocoder (`media.py:111-130`).
- Sync measurement failure resets metrics to defaults (`language.py:242-250`), which can make `segment_sync_ms.passed=True` because `max_start_offset_ms` defaults to 0 (`report.py:195`, `:212-217`).
- QA failure is recorded as `ok_qa_flagged` (`segment.py:551`) and does not affect run status.
- `quality_targets` are computed but do not affect `run.status` (`report.py:183-186`, `:211-270`); CLI exit code only checks `run.status` (`__main__.py:168`).

### Cache hazards

- `CACHE_VERSION = "v3"` is written to `.meta.json` but never read (`clients.py:32`, `:150-166` vs `:112-148`).
- Cache keys omit provider/key/model version, endpoint version, and QA semantics (`clients.py:361`, `:442`, `:559`).
- `digest()` uses `json.dumps(..., default=str)`; raw WAV bytes become Python `repr` strings, not a stable cross-version wire key (`clients.py:81-84`).
- Truncated translations are cached under the base key, then retried under a different key with `max_output_tokens` (`clients.py:442`, `:525`; `translation.py:241-263`). Repeat runs re-hit the truncated entry.
- Cache hits skip `translated_tokens`/`tts_chars` accumulation (`clients.py:367-369`, `:445-448`, `:562-565`), understating report cost.
- `--force` disables both reads and writes (`clients.py:189`), so forced runs do not populate cache for new content.

### Other resilience gaps

- No circuit breakers, bulkheads, token buckets, per-key budgets, or global deadlines.
- Retry-After longer than 30 s is truncated (`clients.py:278`).
- 401 is treated as retryable (`clients.py:272`; `retries.py:30-31`), burning backoff on terminal auth failures.
- `subprocess.run` has no timeout (`media.py:15-16`).
- No cancellation token or endpoint; `time.sleep` backoff is not interruptible (`clients.py:283`; `retries.py:101`).
- No orphaned-temp sweeper; `web_outputs`, `.cache`, shared work dir, and remix temp dirs grow without bound (`webui.py:25`, `config.py:230-231`, `remix.py:75-76`, `:211-212`).

---

## 6. Test coverage gaps

Current suite: 110 `test_*` functions across 21 files; 109 active and one live smoke skipped by default (`tests/test_smoke.py:104-109`). Dev deps contain only `pytest==9.1.1` (`pyproject.toml:25-28`); no CI config, coverage plugin, or markers found.

Well-covered areas: text/segmentation invariants (`tests/test_rewrite.py:56-63`, `:96-126`; `tests/test_segmentation.py:26-105`), translation validation (`tests/test_translation.py:11-74`), window fallback (`tests/test_translation_window.py:60-145`), timing bounds (`tests/test_timing.py:11-39`), signal-level mix/sync (`tests/test_audio_mix.py:16-64`; `tests/test_sync.py:27-101`), and basic stage-isolated retries (`tests/test_pipeline_prod.py:40-55`).

Major gaps:

1. **Resume/failure** — only one happy-path resume test (`tests/test_pipeline_prod.py:280-310`); no mid-stage resume, changed-source invalidation, corrupt state, all-six state-save failures, concurrent `set()`, cache-version rejection, torn cache files, or worker-kill tests.
2. **Timing fit** — empty audio, truncation, exact speed boundaries, `hollow_risk`, `max_seg_attempts` exhaustion, and condensation guards (`numbers`/protected terms) are untested; `test_timing.py:11-39` and `test_pipeline_prod.py:189-252` are narrow.
3. **API fault taxonomy** — only one 429 with numeric Retry-After (`tests/test_recovery_accounting.py:64-93`) and one 400 envelope (`tests/test_clients_offline.py:23-49`). Missing: 401, 5xx exhaustion, network exceptions, HTTP-date Retry-After, malformed chat response, invalid WAV, LLM exceptions, 404/405 transport fallback.
4. **Circuit breaker** — no implementation to test; no `circuit`/`breaker` logic exists.
5. **Concurrency** — `test_pipeline_prod.py:120-135` proves ordering but introduces no contention; no barrier-synchronized state/cache tests or multi-process tests.
6. **Web** — `tests/test_webui.py:49-94` stubs `run_pipeline`; no auth/401/403, oversized/empty/non-video upload, filename traversal, symlink escape, concurrent jobs, failed job propagation, or retention tests.
7. **Long video/eval** — no golden set, no WER/CER eval harness, no reference translations, no timing-overrun/seam-drift regression suite, no load test, no quality-under-load measurement.
8. **Deleted coverage** — working tree deletes `tests/test_cleanup.py`, `test_pretranslation_condense.py`, `test_translation_context.py`, `test_translation_guard.py`; equivalent number/degree/protected-term/noise-rejection guarantees are no longer directly asserted.

---

## 7. Prioritized findings

### P0 — must be resolved before public exposure

| # | Finding | Refs | Impact |
|---|---|---|---|
| P0-1 | Web jobs are in-memory, unauthenticated, unbounded, non-cancellable, and not restart-safe | `webui.py:24`, `:92-156`, `:173-180` | Any user can enqueue unlimited paid work; jobs disappear on restart/multi-worker; no ownership or cancellation. |
| P0-2 | Uploads are fully buffered and unvalidated; downloads are unauthenticated and expose internal artifacts | `webui.py:98-110`, `:159-170` | Untrusted input can exhaust memory/disk; anyone with a job id can fetch internal state/cache/report. |
| P0-3 | Final outputs and state are not crash-atomic | `state.py:74-88`; `report.py:299`; `language.py:82-120`; `media.py:69-72`, `:176-183` | Killed workers leave corrupt final files and unusable resume state. |
| P0-4 | Shared work key and output dirs are not job-isolated | `source.py:79-82`; `pipeline.py:43-49`; `config.py:230-231` | Concurrent jobs can overwrite each other's WAVs/outputs. |
| P0-5 | No durable queue, worker pools, admission control, fairness, backpressure, DLQ, or re-drive | `webui.py:132-144`; `clients.py:675-679`; `language.py:175-188` | Peak traffic degrades by resource exhaustion rather than longer queues and clear status. |
| P0-6 | Silent/degraded paths still report `ok` | `report.py:183-186`, `:211-270`; `__main__.py:168`; `language.py:242-250`; `audio_mix.py:62-67`; `media.py:111-130` | Violates "never silently downgrade" and makes quality regressions invisible. |
| P0-7 | 3-hour quality is unsupported by whole-file arrays, repeated full-file FFmpeg, and early-only context | `source.py:80-82`, `:103-108`, `:201-203`; `audio_mix.py:49-124`; `language.py:37-40`; `glossary.py:63-75` | Memory blowups, huge I/O, late-video context loss, divergent quality. |

### P1 — required for production operation

| # | Finding | Refs | Impact |
|---|---|---|---|
| P1-1 | Cache version/model/key not enforced in keys or reads | `clients.py:32`, `:81-84`, `:112-166`, `:361`, `:442`, `:559` | Stale output after model upgrades; wrong cache reuse across tenants/keys. |
| P1-2 | No idempotency on retried POSTs; retry budgets multiply | `clients.py:217-284`, `:386-388`, `:466-467`, `:499-500`, `:581-582`; `translation.py:241-263`; `segment.py:215-303` | Duplicate billable calls after timeouts/5xx. |
| P1-3 | No timeouts around subprocesses or overall deadline | `media.py:15-16`; `retries.py:41-102`; `clients.py:283` | Hung jobs with no cancel path. |
| P1-4 | Resume is not idempotent or drift-aware | `source.py:146-152`, `:197-200`; `voices.py:71-73`; `segment.py:483-523`; `language.py:267-271`; `sync.py:181-189` | LLM rewrites can change while old translations are reused; sync corrections lost on resume. |
| P1-5 | No auth/rate limit/signed URLs/retention/CSRF/security headers | `webui.py:87-170`; no OIDC deps in `pyproject.toml:12-23` | Public deployment is unsafe. |
| P1-6 | No structured `job_id`/`chunk_id`/`language`/`stage`/`trace_id` correlation, metrics, or tracing | `logging_utils.py:11-25`, `:43-58`; `accounting.py:80-99` | No operability during incidents. |
| P1-7 | Optional LLM can emit non-English glossary text unvalidated | `glossary.py:58-75`; `text.py:170-171` | Potential violation of target-text provenance rule. |
| P1-8 | `--web` CLI entry is broken with documented invocation | `__main__.py:20-22`, `:105-111` | Backward-compatibility regression for documented web entry. |

### P2 — quality/eval and maintainability

| # | Finding | Refs | Impact |
|---|---|---|---|
| P2-1 | No golden set or eval harness | `tests/` inventory; no snapshot/reference corpus | Quality gates cannot be enforced per release. |
| P2-2 | Model/API versions not pinned in outputs/report | `clients.py:351`, `:406`, `:539`; `config.py:352-362`; `report.py:211-270` | Non-reproducible results; cache staleness undetectable. |
| P2-3 | No CI, dependency scanning, or coverage enforcement | no `.github/`; `pyproject.toml:25-28` | Supply-chain and regression risk. |
| P2-4 | Nondeterministic report ordering/timestamps/job ids | `config.py:334`; `pipeline.py:93-96`; `report.py:180`; `state.py:55-66`; `clients.py:276` | Noisy diffs and weak hidden-run comparisons. |
| P2-5 | Output schema version not bumped/migrated for service changes | `state.py:53` only has `schema_version=2`; `language.py:73-121` and `report.py` have no output version | Compatibility risk when Phase 2-5 changes formats. |

---

## 8. Requirement-by-requirement gap summary

| Requirement | Current status | Key evidence |
|---|---|---|
| Quality preserved; no silent downgrade | **Fails.** Multiple degraded paths still produce `ok`. | `report.py:183-186`, `:211-270`; `audio_mix.py:62-67`; `language.py:242-250`; `segment.py:551`; `__main__.py:168` |
| 3-hour video same quality as 5-minute | **Fails.** Whole-file memory/I/O and early-only context. | `source.py:80-82`, `:103-108`, `:201-203`; `audio_mix.py:49-124`; `language.py:37-40`; `glossary.py:63-75` |
| Queueing, backpressure, horizontal scaling | **Absent.** One daemon thread per upload; no durable queue. | `webui.py:132-144`; `clients.py:675-679` |
| Public web UI with auth/rate limits/validation | **Fails.** No auth, no rate limit, minimal validation. | `webui.py:92-110`, `:148-170` |
| Cloud-agnostic + adapter boundary + one reference deployment | **Absent.** Local disk, hardcoded Bodhan URL, no storage/queue interfaces. | `config.py:24`, `:230-231`; `webui.py:25`, `:105-117` |
| Treat uploads as untrusted | **Fails.** Full in-memory read; no MIME/sniff/ffprobe/size/duration caps. | `webui.py:98-110`; `config.py:232-248` |
| CLI and `--web` compatibility | Normal CLI works; documented `--web` command fails. | `__main__.py:20-22`, `:105-111` |
| Output formats compatible or versioned | Current formats exist, but no service-level version/migration story. | `language.py:73-121`; `report.py:272-302`; `state.py:53` |
| Remove Streamlit; use proper backend/frontend | No Streamlit exists; current frontend is inline HTML in FastAPI module, not a proper separated frontend. | `webui.py:16-25`, `:28-84`; `pyproject.toml:20-22` |

---

## 9. What Phase 0 did and did not do

**Done:**

- Mapped CLI/web data flow and module ownership.
- Inventoried in-memory, local-disk, cache, and resume state.
- Inventoried every Bodhan/LLM call with payload, output, batching, retries, timeout, cache, and model pinning.
- Identified whole-video assumptions and 3-hour impact.
- Identified concurrency, atomicity, cache, idempotency, and quality-degradation hazards.
- Mapped test coverage and gaps.
- Produced prioritized findings with file/line references.

**Not done, by design:**

- No source code, tests, configs, dependencies, or output formats changed.
- No ADRs written yet.
- No README architecture/operating guide update yet.
- No Phase 2/3/4/5 implementation started.
- No live API/network run performed.

---

## 10. Decisions needed before Phase 2

Because contradictions were found, the following decisions are needed before proceeding:

1. **Confirm go-ahead to Phase 2** with the prioritized order above.
2. **Choose the reference cloud** for containers + managed queue + object storage, and accept that provider-specific code will sit behind interfaces.
3. **Choose backend and frontend frameworks** to replace the inline HTML. Current code is FastAPI; no Streamlit exists. Confirm whether to keep FastAPI as the backend and add a separate frontend (for example React/Vite), or replace both.
4. **Decide output compatibility policy**: keep current file names/schema and add an explicit `output_version`, or introduce a version bump with migration notes now.
5. **Decide whether to commit this Phase 0 audit as a docs-only commit** before code changes. All prior refactor work remains uncommitted.
6. **Confirm quality-gate semantics**:失败的/warned segments must block `run.status = ok` and CLI exit `0`; this changes CLI behavior intentionally but preserves command shape.

Open risks carried into Phase 2: no real Bodhan idempotency contract is known; no golden set exists yet; no production queue/storage credentials or tenant model are defined; and the 3-hour streaming/chunking strategy needs an ADR before implementation.

## 11. Decisions recorded after Phase 0

The following decisions were provided by the user after this audit was written:

- **Backend/frontend:** keep FastAPI as the backend and add a separate frontend. No Streamlit migration is needed because no Streamlit code exists in this snapshot.
- **Output schema:** introduce a versioned output schema with migration notes rather than silently changing existing formats.
- **Phase 0 commit:** do **not** commit the Phase 0 audit. It remains an untracked documentation change.

Additional decisions:

- **Proceed into Phase 2:** approved.
- **Frontend stack:** React + Vite, with FastAPI retained as the backend.

Resolved decision:

- The user selected **Cloudflare** as the concrete reference platform. The reference deployment will use Cloudflare Containers for FFmpeg/API workers, Cloudflare Queues for at-least-once managed delivery plus DLQ, R2 for uploads/intermediates/outputs with presigned URLs, and Durable Objects for serialized job-state coordination. Provider-specific code remains behind interfaces so another cloud can be substituted.
