# Caveats and known limitations

## Requirement level

| Caveat | Impact | Mitigation |
| --- | --- | --- |
| Indic-Transcribe returns text only, with no word timestamps or diarization. | Segment timing is derived from VAD boundaries and character allocation, so it is approximate inside a chunk. | Chunks split on silence; starts snap to detected speech onsets. |
| Speaker grouping is conservative pitch clustering, capped at two by default. | More than two speakers, overlapping speech, very short turns, tonal music or noisy audio can fall back to one voice. | Configurable F0/RMS/gap thresholds, confidence fallback and explicit `voices.yaml` overrides. |
| Indic-Speak has a fixed, consented voice library and no cloning. | The dubbed voice cannot sound like the original speaker. | Output is labelled AI-dubbed. |
| Indic-Speak style control is expressive rather than exact. | Delivery may not perfectly match source emotion. | Neutral delivery by default; an explicit `--style` or an English-only LLM choice from the documented style list. |
| Back-transcription CER uses the same ASR family as the source stage. | CER can overstate errors, especially for Indic scripts. | Per-segment CER is reported; QA failures are flagged rather than deleting the translation. |
| Original non-speech audio is retained, not source-separated. | Music under speech is silenced inside speech windows, but sung vocals in the music bed are not isolated. | Speech windows are ducked/silenced; music and effects remain elsewhere. Full source separation is out of scope. |

## API and environment

| Caveat | Impact | Mitigation |
| --- | --- | --- |
| `POST /translate` may not be deployed on every gateway. | The first translation can pay one 404 round trip. | One-time switch to the documented chat-completions transport, guarded by a lock. |
| Bodhan accounts can have a hard spend budget. | Long runs can hit `429` and skip segments. | Content-addressed cache makes reruns cheap; skipped segments carry an explicit error. |
| LLM providers may rate-limit or return malformed JSON. | Some English-side improvements may be skipped. | Every LLM stage has a deterministic fallback; reduce `--max-workers` if needed. |
| Voice names and language codes must match the provider exactly. | An unknown code or voice cannot be synthesized. | Language and voice tables live in `config.py`; target codes are passed verbatim. |

## Pipeline behaviour

| Caveat | Impact | Mitigation |
| --- | --- | --- |
| Energy VAD is lighter than a neural VAD. | Speech-like music or very quiet speech near the noise floor may be merged or skipped. | Hysteresis plus rejection of stationary beds, broadband bursts and short clicks; ambiguous candidates are skipped rather than sent to ASR. |
| Overlong speech is shortened on the English side. | Technical detail can be lost. | The LLM must preserve numbers and protected terms; the deterministic fallback refuses unsafe shortening. If no safe shortening exists, the segment is skipped with a reason. |
| `run.status` can be `ok` with skipped segments. | Exit code alone does not signal partial coverage. | `report.json` records coverage, and every skipped segment carries an `error`. |
| Window translation can lose markers. | Some segments may not map back cleanly. | Only the affected segment falls back to an isolated request; missing markers are never guessed. |
| Translation validation is script/content based, not semantic. | A fluent mistranslation can pass validation. | `translations_review.<lang>.json` plus ASR back-transcription QA expose both source and target for review. |
| Speech-onset sync is measured at 10 ms frame resolution. | Values carry ±10 ms quantisation and nearby transients can confuse onset choice. | Sync uses the speech-only bus, snaps starts to onsets, and rebuilds the MP4 after correction. |
| Resume needs persisted `.work` artifacts. | A run that already cleaned `.work` must regenerate WAVs offline. | Use `--keep-intermediate` or `--resume` on the first run; cached API responses avoid new paid calls. |
| Phase-vocoder stretching can sound hollow above ~1.12x. | Large stretches may sound unnatural. | FFmpeg `atempo` is the default; stretches above the gentle threshold prefer English condensation before being accepted. |
| Stage retries multiply transport retries. | A failing provider can take longer than expected. | Transport and stage budgets are independent; rate-limit responses honour `Retry-After`. |

Corrected target text can be supplied through `--translation-overrides`. The core
package intentionally contains no demo-specific or language-specific target text.
