# Run notes — sample video

## Current deliverable (nov 2026)

- **Input:** `sample_data/English.mp4` (Class 9 mathematics lesson, 329.267 s).
- **Command shape:** `python -m bodhan_dub --input ... --langs ta --out out_ta_new_004_synthmix --qa-mode off --fit-policy speedfit-no-overlap --max-speed 1.35 --translation-overrides <reviewed-file>`.
- **Result:** 43/43 segments, 43 SRT cues, 0 overlaps, 0 s truncated, speed range 1.0–1.3353×, 0 over-cap, 0 `needs_attention` in `translations_review.json`.
- **Recorded outputs:** `out_ta_new_004_synthmix/ta/video.ta.mp4`, `transcript.en.json`, `transcript.en.cleaned.json`, `speedfit_report.json` (git-ignored, not part of the submitted tree).
- **Tests:** offline suite passes (93 passed, 1 skipped) with no API spend.

### Short versatility clips

| Clip | Observation |
| --- | --- |
| `sample_data/sample.mp4` (`out_sample`) | Silent 0–3.5 s lead-in correctly ignored by VAD; first transcript line is `Let me go to the market`. |
| `sample_data/sample3.mp4` (`out_sample3`) | Leading 0–0.94 s transient accepted by VAD; Indic-Transcribe hallucinated `No`, which became the first segment. See `CAVEATS.md`. |

The older hi/ta/bn run and its remediation history are retained below for traceability.

## Input

- File: `sample_data/English.mp4` (user-provided; git-ignored)
- Probed: 329.267 s, 1920×1080, H.264, AAC audio present, 11.28 MB

## Command

```bash
python -m bodhan_dub \
  --input sample_data/English.mp4 \
  --langs hi,ta,bn \
  --out ./out \
  --max-workers 6
```

LLM environment supplied after the initial build: Groq OpenAI-compatible endpoint,
`llama-3.1-8b-instant`.

## Results

| Metric | Value |
| --- | --- |
| Status | `ok` (with skipped segments; see below) |
| Elapsed | 595.96 s (~9.9 min) — within the 30 min target |
| Source segments | 13 |
| Target segments | 39 (13 × 3) |
| Dubbed | 26 (hi 9, ta 8, bn 9) |
| Skipped | 13 (hi 4, ta 5, bn 4) |
| Mean CER | 0.0919 |
| QA-flagged but accepted | 5 |
| Speed violations | 0 |
| Total length delta | 0 ms |
| Billed cost | ≈₹9.76 (transcribe ₹1.12, translate ₹0.09, speak ₹8.55) |

## Failure causes

- Bodhan `429 ExceededBudget`: account spend reached the ₹10 limit late in the run; later segments in all three languages were skipped.
- Groq `429 Maximum rate limit reached for the model`: some LLM calls failed and fell back to deterministic rules; a few early segments were skipped after retries.
- Retries used exponential backoff with jitter (see `report.json` per-segment `retries`).

## Artifacts

```
out/
  report.json
  transcript.en.json
  hi/{video.hi.mp4, subtitles.hi.srt, segments.hi.json}
  ta/{video.ta.mp4, subtitles.ta.srt, segments.ta.json}
  bn/{video.bn.mp4, subtitles.bn.srt, segments.bn.json}
  .cache/{speak,translate,transcribe}/   # content-addressed, enables offline remix
```

## Issue found and fixed

User reported hearing the original English in the dubbed videos. Diagnosis and fix are
recorded in `DECISION_LOG.md` D23–D29:

1. The ducking envelope had been built from successful placements only, so skipped
   segments left original speech at full volume. Covered windows were only −21 dB down.
2. `audio_mix.py` then ducked **all VAD source speech intervals** to `0.035 × 0.7 ≈ −33 dB` (later superseded by D47, which silences them completely)
   and keeps the non-speech bed at 0.7, which satisfies assignment requirement 5.
3. `python -m bodhan_dub.remix --out ./out` rebuilt the three MP4s entirely from cached
   Speak WAVs and recorded fit plans — no API calls, no new spend. `report.json` records
   the remix under `run.remix`.

### Verification after remix

All three MP4s still probe at 329.267 s. RMS measured on a skipped speech window vs the
same window in the source, and on a dubbed window:

| Language | Skipped segment | Source RMS | Remixed RMS | Dubbed-window RMS |
| --- | --- | --- | --- | --- |
| hi | `c003_s01` | 0.163 | 0.004 | 0.155 |
| ta | `c004_s01` | 0.175 | 0.004 | 0.161 |
| bn | `c010_s01` | 0.190 | 0.005 | 0.153 |

The original speech is suppressed by roughly 32 dB in skipped windows while the dubbed
speech remains at full level. This sample clip has silent gaps rather than a music bed,
so there is little non-speech audio to preserve here; the mix code retains it at 0.7 gain
when present (unit-tested in `tests/test_audio_mix.py`).

### A/V sync verification (D27–D29)

The first measured run exposed one real problem: chunk `c002` was split at 29.2 s while
source speech actually starts at ~29.54 s, so its dub led the source by ~340 ms. A second
issue was a false −490 ms reading caused by detecting the ducked original bed at the
ducking pre-roll edge. Both were fixed: sync now measures the **speech-only bus**, and
`retime_segments_to_onsets` snaps segment starts to measured speech onsets (also applied
on remix, which refreshes segment JSON and SRT).

After the final offline remix:

| Language | Measured segments | Max onset offset | Mean onset offset | Stream start delta | Duration delta |
| --- | --- | --- | --- | --- | --- |
| hi | 9 | 90 ms | 44.4 ms | 0 ms | −0.67 ms |
| ta | 8 | 70 ms | 55.0 ms | 0 ms | −0.67 ms |
| bn | 9 | 90 ms | 28.9 ms | 0 ms | −0.67 ms |

All are within the ±300 ms / ±100 ms targets. `report.json` records per-segment offsets
under `languages.<lang>.sync_per_segment`.

## Tamil-only refresh after API top-up

Command (output kept separate from the first run):

```bash
python -m bodhan_dub \
  --input sample_data/English.mp4 \
  --langs ta \
  --out out_ta_refresh \
  --max-workers 2
```

| Metric | Value |
| --- | --- |
| Status | `ok` |
| Elapsed | 683.97 s (~11.4 min) |
| Dubbed / skipped | 13 / 0 |
| Cost | ₹5.0802 (transcribe ₹0.79, translate ₹0.04, speak ₹4.25) |
| QA passed / flagged | 10 / 3 (repetition, accepted) |
| Mean CER | 0.0916 |
| Retries | 14 |
| Max onset offset | 90 ms |
| Stream start / duration delta | 0 ms / 0.7 ms |

`out_ta_refresh/` contains `report.json`, `transcript.en.json`, and
`ta/{video.ta.mp4, subtitles.ta.srt, segments.ta.json}`.

### Single-voice correction

The first refresh alternated Arun (male) and Anitha (female) because the pitch-based
2-way speaker split treated one presenter's natural pitch variation as two speakers.
Evidence: proxy scores 7.69–8.41, centre gap ≈0.33, within-cluster spread ≈0.39;
true F0 estimates 172–232 Hz with heavy overlap. D31 adds a separation guard, and the
output was regenerated with one consistent voice:

```bash
python -m bodhan_dub \
  --input sample_data/English.mp4 \
  --langs ta \
  --out out_ta_single_voice \
  --cache-dir out_ta_refresh/.cache \
  --voices voices.single_ta.yaml \
  --max-workers 2
```

| Metric | Value |
| --- | --- |
| Status | `ok` |
| Voices used | `Anitha` only (all 13 segments) |
| Dubbed / skipped | 13 / 0 |
| Elapsed / cost | 515.83 s / ₹3.2551 (cache reused) |
| QA passed / flagged | 10 / 3 |
| Mean CER | 0.0711 |
| Max onset offset | 90 ms |
| Stream start / duration delta | 0 ms / 0.7 ms |

A `str`-vs-`Path` bug in `--voices` handling was found and fixed during this rerun (D32).
Voice metadata now reports the gender of the chosen voice, not the cluster label (D33).
`pytest -q`: 28 passed, 1 skipped.

## LLM-enabled rerun (budget capped)

With `LLM_MODEL=qwen/qwen3.8-27b`, the LLM worked with no `model_not_found` or other
`LLM call failed` warnings. LLM segmentation split the transcript into 49 segments
instead of 13, so many more translation and speech calls were attempted.

```bash
python -m bodhan_dub \
  --input sample_data/English.mp4 \
  --langs ta \
  --out out_ta_llm \
  --cache-dir out_ta_single_voice/.cache \
  --voices voices.single_ta.yaml \
  --max-workers 2
```

| Metric | Value |
| --- | --- |
| Status | `ok` (with skips) |
| Dubbed / skipped | 8 / 41 |
| LLM failures | 0 |
| Budget errors | Account spend reached ₹10.001955 against ₹10.0 |
| Retries | 134 segment retries, 367 translate retries |
| Cost recorded for this run | ₹1.6667 |
| Maximum onset offset | 80 ms over 8 measured segments |

Skipped segments are listed with reasons in `out_ta_llm/report.json` and
`out_ta_llm/ta/segments.ta.json`. This run is not a replacement for the complete
13/13 `out_ta_single_voice/` output.

## Why splitting still happens after ASR

Bodhan Indic-Transcribe is the only ASR. It converts each ≤30 s audio chunk into English
text. It does not provide reliable sentence-level dubbing boundaries, so the pipeline
splits the English transcript into dubbing units after transcription.

| Stage | Engine | Purpose |
| --- | --- | --- |
| VAD | local | Find speech vs non-speech regions |
| Chunking | local | Split long speech runs into ≤30 s ASR API windows |
| ASR | Indic-Transcribe | Convert audio chunks to English text |
| Segmentation | local punctuation splitter or optional LLM | Convert flat English text into dubbing units |
| Timing | local | Allocate each unit to a speech-aligned sub-window |
| MT | Indic-Translate | Translate each English unit into the target language |
| TTS | Indic-Speak | Synthesize each translated unit |
| Mix | local | Duck/gate original speech, place dubbed clips, mux MP4 |

The LLM splitter only re-segmented English text that ASR had already produced. It did
not transcribe, translate or synthesize anything. It accepted a split only if the
normalized words were unchanged. In the LLM-enabled run it produced 49 units instead
of the deterministic 13, which caused the Bodhan budget cap. The final run used
`--no-llm` and therefore used the deterministic punctuation split.

## Final deterministic rerun

The working LLM model (`qwen/qwen3.8-27b`) over-segmented the transcript, so the final
run disables LLM planning and uses the deterministic 13-segment punctuation split:

```bash
python -m bodhan_dub \
  --input sample_data/English.mp4 \
  --langs ta \
  --out out_ta_deterministic_final \
  --cache-dir out_ta_refresh/.cache \
  --voices voices.single_ta.yaml \
  --no-llm \
  --max-workers 2
```

| Metric | Value |
| --- | --- |
| Status | `ok` |
| Dubbed / skipped | 13 / 0 |
| Voices used | `Anitha` only |
| Live API calls / new spend | 0 / ₹0.00 |
| QA passed / flagged | 10 / 3 (repetition, accepted) |
| Mean CER | 0.0891 |
| Max onset offset | 70 ms over 13 measured segments |
| Stream alignment | `true` |

A cache-key instability caused by ASR completion order was fixed (D35), and existing
cache entries were aliased to the stable keys, so no further API spend was needed.
`pytest -q`: 30 passed, 1 skipped. `out_ta_deterministic_final/` is the current
Tamil deliverable; `out_ta_single_voice/` remains the equivalent earlier deliverable.

## Voice policy

The final deterministic output used `voices.single_ta.yaml` because the source video has
one presenter. That file is now an explicit opt-in preset, not the default behavior.

Default behavior after D38:

| Detected presenters | Voice behavior |
| --- | --- |
| One | One voice throughout; Anitha for Tamil by default, Arun with `--voice-gender male` |
| Two | Automatic switching: lower-pitch speaker → Arun, higher-pitch speaker → Anitha |
| Ambiguous single presenter | Separation guard collapses to one speaker and uses the preferred single voice |

`report.json` records `speaker_count`, `voice_policy`, `voice_gender_choice` and
`voices_used` per language. The web UI exposes a single-presenter voice dropdown.

No MP4 was regenerated for the male or two-speaker policy because those voice clips are
not present in the current cache and the Bodhan account remains over budget.

## Productionization refresh (no live API calls)

The pipeline was hardened without calling Bodhan or LLM endpoints. All verification was done with mocked clients and synthetic videos.

| Change | Result |
| --- | --- |
| Stage-specific retries | Translation, TTS, source ASR and QA ASR retry independently. A TTS failure reuses the translation; a QA failure no longer repeats TTS. |
| Selective QA | Level-1 validation runs on every clip; default ASR QA checks flagged segments plus a 25% deterministic sample. |
| Sentence-aware segmentation | Short fragments merge, overlong sentences split, and boundaries prefer VAD silence gaps. Deterministic `--no-llm` remains default. |
| Versioned cache | Full SHA-256 keys, metadata sidecars, per-key locks, atomic writes and legacy-key reads. Failed/incomplete outputs are not cached. |
| Bounded concurrency | Per-language segment workers with preserved output order and a shared provider semaphore. |
| Resume | `out/.state/<job-id>.json` tracks segment stages; `--resume` reuses completed stages and artifacts. |
| Accounting | `api_accounting` and `job_summary` distinguish logical operations, provider requests, billable calls, retries and cache hits. |

Automated suite after the change: `51 passed, 1 skipped`. No MP4 was regenerated and no credit was spent. The final deliverable remains `out_ta_deterministic_final/`.

## Not done

- hi/bn remain partially dubbed from the original run; a full-coverage rerun still needs additional credit.
- No demo recording or Cookbook PR yet.
- LLM planning is available via `LLM_MODEL=qwen/qwen3.8-27b` but is not used in the final output.
