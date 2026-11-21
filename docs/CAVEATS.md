# Caveats and known limitations

## Requirement-level

| Caveat | Impact | Mitigation |
| --- | --- | --- |
| Indic-Transcribe returns text only, no word timestamps or diarization. | Segment timings are derived from VAD/chunk boundaries and character counts, so they are approximate inside a chunk. | Chunks are split on silence; start times follow VAD. Documented in README. |
| Speaker clustering is a 2-way pitch heuristic. | More than two speakers, or overlapping speech, may share a voice. | `voices.yaml` overrides; speaker consistency is a "where you can" requirement. |
| Indic-Speak has a fixed voice library; no voice cloning. | Output is labelled AI-dubbed and cannot sound like the original speaker. | Explicitly required by the assignment. |
| Indic-Speak style control is preview-quality. | Delivery may not perfectly match the source emotion. | Neutral `educational lecture` default; LLM may choose among a small allowed set. |
| Back-transcription CER is computed with the same ASR model that has ~18% native CER. | CER overstates errors, especially for Indic scripts; thresholds are deliberately lenient. | Per-segment CER reported; QA-flagged segments accepted with a flag rather than dropped. |
| Original non-speech audio is retained, not separated. | Music under speech is ducked to ≈−33 dB but not removed; vocals in music beds are not isolated. | Assignment requires keeping music/effects "where you can"; demucs/vocal separation is an optional stretch goal not implemented. |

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
| Energy VAD is lighter than a neural VAD. | Music-heavy or low-SNR inputs may merge speech into long chunks. | Padding + adaptive thresholds; documented; optional neural VAD would need a model download. |
| Overlong speech is condensed on the English side. | Technical detail can be lost when no LLM is available (70% word truncation). | With an LLM configured, condensation preserves names/numbers; all retries are logged. |
| `run.status` can be `ok` with skipped segments. | Exit code alone does not signal partial coverage. | `report.json` → `quality_targets.coverage` and per-language `skipped_segments` / segment `error` fields carry the detail. |
| `report.json` loudness is a target statement, not a re-measured value. | We normalize the speech bus to −16 LUFS before mixing, but do not run a post-mix `ebur128` verification. | Can be added as a QA step if required. |
| Speech-onset sync is measured at 10 ms frame resolution from energy envelopes. | Onset values have ±10 ms quantisation and can be confused by nearby non-speech transients. | Measurement uses the speech-only bus; re-timing snaps starts to onsets; ffprobe checks stream start/duration independently. |
| Onset-based re-timing changes segment/SRT timings. | Previously generated SRT files are refreshed on remix; downstream consumers should re-read them. | `remix` writes both `segments.<lang>.json` and `subtitles.<lang>.srt` when re-timing occurs. |
| `remix` reconstructs clips from cached Speak WAVs. | If cache was cleared or `--force` was used, clips cannot be recovered offline. | Keep `out/.cache`; normal runs cache by default. |
| The signed demo URL in README expires. | Link may stop working later. | Users can substitute any local video; sample run used `sample_data/English.mp4`. |
| `selective` QA does not semantically verify every segment. | A translation/speech mismatch can escape ASR QA if the segment is not flagged or sampled. | Use `--qa-mode full` for evaluation; level-1 validation still runs for every clip. |
| Resume needs persisted `.work` artifacts. | A default run that already cleaned `.work` must regenerate WAVs offline before resuming. | Use `--keep-intermediate` or `--resume` on the first run; cached API responses still prevent new paid calls. |
| Stage retry budgets multiply transport retries. | A persistently failing provider can take longer than expected. | Tune transport and stage attempts separately; rate-limit responses honour `Retry-After`. |

## Current state of this workspace

- Full run on `sample_data/English.mp4` produced all expected artifacts but **13 of 39 target segments were skipped** due to budget/rate limits (see `docs/RUN_NOTES.md`).
- Audio mix was corrected to suppress original speech across **all** source speech windows; the three MP4s were rebuilt offline via `python -m bodhan_dub.remix`. No further API calls were made for the remix.
- Post-remix measurement: skipped windows are ~32 dB quieter than the source, dubbed windows are at full level; durations unchanged at 329.267 s.
- A/V sync is now independently measured: max onset offset 90/70/90 ms (hi/ta/bn), 26 segments, stream start delta 0 ms, duration delta 0.7 ms. All within target.
- This particular clip has silent gaps rather than background music, so the "keep non-speech audio" behaviour is exercised mainly by the unit test; it remains active for music-heavy hidden videos.
- Full coverage requires additional Bodhan credit and a rerun with lower concurrency; user elected to ship the partial output.
