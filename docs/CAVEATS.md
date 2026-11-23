# Caveats and known limitations

## Requirement-level

| Caveat | Impact | Mitigation |
| --- | --- | --- |
| Indic-Transcribe returns text only, no word timestamps or diarization. | Segment timings are derived from VAD/chunk boundaries and character counts, so they are approximate inside a chunk. | Chunks are split on silence; start times follow VAD. Documented in README. |
| Speaker grouping is conservative pitch clustering, capped at two by default. | More than two speakers, overlapping speech, very short turns, tonal music or noisy audio can fall back to one voice. | Configurable F0/RMS/gap thresholds, confidence fallback, `voices.yaml` overrides; speaker consistency remains a "where you can" requirement. |
| Indic-Speak has a fixed voice library; no voice cloning. | Output is labelled AI-dubbed and cannot sound like the original speaker. | Explicitly required by the assignment. |
| Indic-Speak style control is preview-quality. | Delivery may not perfectly match the source emotion. | Neutral `educational lecture` default; LLM may choose among a small allowed set. |
| Back-transcription CER is computed with the same ASR model that has ~18% native CER. | CER overstates errors, especially for Indic scripts; thresholds are deliberately lenient. | Per-segment CER reported; QA-flagged segments accepted with a flag rather than dropped. |
| Original non-speech audio is retained, not separated. | Music under speech is silenced inside speech windows but not isolated from sung vocals in the music bed. | Assignment requires keeping music/effects "where you can"; demucs/vocal separation is an optional stretch goal not implemented. |

## API / environment

| Caveat | Impact | Mitigation |
| --- | --- | --- |
| `POST /translate` is not deployed on the current gateway (404). | First translation per process pays one 404 round trip. | Automatic one-time switch to documented chat-completions transport, guarded by a lock. |
| Bodhan accounts have a hard spend budget (₹10 observed). | Long runs can hit `429 ExceededBudget` and skip segments. | Content-hash cache makes a rerun cheap after top-up; skipped segments are logged with reason. |
| Groq LLM returned `429 Maximum rate limit reached` at `--max-workers 6`. | LLM decisions fell back to deterministic rules for some segments. | Use `--max-workers 2`–`3`; every LLM call has a deterministic fallback. |
| Hidden run may use a different OpenAI-compatible LLM provider. | JSON shape or latency may differ. | Plain `chat.completions`, `temperature=0`, fence/bracket-tolerant `parse_json`, fallback on any exception. No provider-only features. |
| Hidden languages may be outside the demo set. | Voice names and transcribe language codes must be exact. | Full production-tier map plus preview-tier map in `config.py`; target codes passed verbatim to Bodhan. |

## Pipeline behaviour

| Caveat | Impact | Mitigation |
| --- | --- | --- |
| Energy VAD is lighter than a neural VAD. | Speech-like music or very quiet speech close to the noise floor may still be merged or skipped. | Hysteresis plus a rejection pass for stationary beds, broadband bursts and short level clicks; all `--vad-*` thresholds are configurable; ambiguous candidates are skipped rather than sent to ASR. |
| Overlong speech is condensed on the English side. | Technical detail can be lost when no LLM is available (70% word truncation). | With an LLM configured, condensation preserves names/numbers; all retries are logged. |
| `run.status` can be `ok` with skipped segments. | Exit code alone does not signal partial coverage. | `report.json` → `quality_targets.coverage` and per-language `skipped_segments` / segment `error` fields carry the detail. |
| `report.json` loudness is measured after muxing, not just targeted. | FFmpeg `ebur128` runs once per final MP4; the value is stored as `quality_targets.loudness.observed_integrated_lufs`. | Speech bus normalization still supplies the target; AAC encoding can shift the final value by a few tenths of a LUFS. |
| Speech-onset sync is measured at 10 ms frame resolution from energy envelopes. | Onset values have ±10 ms quantisation and can be confused by nearby non-speech transients. | Measurement uses the speech-only bus; re-timing snaps starts to onsets; outliers are shifted/trimmed and the MP4 rebuilt; ffprobe checks stream start/duration independently. |
| Onset-based re-timing changes segment/SRT timings. | Previously generated SRT files are refreshed on remix; downstream consumers should re-read them. | `remix` writes both `segments.<lang>.json` and `subtitles.<lang>.srt` when re-timing occurs. |
| `remix` reconstructs clips from cached Speak WAVs. | If cache was cleared or `--force` was used, clips cannot be recovered offline. | Keep `out/.cache`; normal runs cache by default. |
| The signed demo URL in README expires. | Link may stop working later. | Users can substitute any local video; sample run used `sample_data/English.mp4`. |
| `selective`/`off` QA do not semantically verify every segment. | A translation/speech mismatch can escape ASR QA if the segment is not flagged or sampled. | Full back-transcription is the default and records per-segment CER; level-1 validation still runs for every clip. `--retry-on-qa-failure` re-synthesizes flagged clips without retranslating, bounded by `--max-qa-attempts`. |
| Resume needs persisted `.work` artifacts. | A default run that already cleaned `.work` must regenerate WAVs offline before resuming. | Use `--keep-intermediate` or `--resume` on the first run; cached API responses still prevent new paid calls. |
| Indic-Translate has no dedicated context parameter. | Paragraph context must share the normal `text` field with the sentences being translated. | Stable `[segment-id]` markers map the response back; malformed/missing markers fall back to a per-segment call. `--translation-context compare` writes both texts for review and intentionally doubles translation spend. |
| Long English sentences may not fit their speaking window. | Aggressive TTS speed-up degrades speech quality. | Opt in to `--pre-translation-condense`; the English source is shortened before translation with numeric/term validation. Without an LLM, only conservative clause trimming is used; the original is kept when a protected value would be lost. |
| Phase-vocoder stretching sounds hollow at 1.1×+. | The old librosa stretcher introduced a "deep"/phasy timbre. | Default stretcher is FFmpeg `atempo`; `--gentle-max-speed 1.12` triggers a measured English-condensation retry before accepting a large stretch. `--stretch-backend librosa` remains for comparison. |
| Stage retry budgets multiply transport retries. | A persistently failing provider can take longer than expected. | Tune transport and stage attempts separately; rate-limit responses honour `Retry-After`. |

## Current state of this workspace

- Final Tamil deliverable: `out_ta_new_004_synthmix/ta/video.ta.mp4` — 43/43 segments, 43 SRT cues, 0 overlaps, 0 s of cut content, max speed 1.3353×, 0 translations needing attention.
- Audio mix silences original speech across **all** VAD source speech windows; the non-speech bed stays at 0.7 gain. This was verified after the earlier offline remix and remains the default.
- `out_sample/` (sample 1) has a silent lead-in: VAD correctly starts at 3.5 s, so no narration is generated over the silence.
- `out_sample3/` (sample 3) exposed a real edge case: VAD accepted a 0–0.94 s decaying transient as speech and Indic-Transcribe returned `No`. Probing showed the same `No` on a near-silence slice (1.0–2.2 s) and `No No No …` on 0–2.2 s, so this was an ASR hallucination rather than dialogue. The new VAD rejection pass covers short level transients and broadband bursts in synthetic tests; a fresh full sample-3 run is still needed before claiming the old output file has changed.
- Corrected translations are supplied through `--translation-overrides`; the core package intentionally contains no demo-specific target text.
- Full hi/bn coverage for the long demo still requires additional Bodhan credit. Lower `--max-workers` to 2–3 when using a rate-limited LLM provider.
