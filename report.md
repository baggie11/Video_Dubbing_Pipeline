# Quality targets and how to read the report

The pipeline writes one machine-readable `report.json` per job. This document
explains how each assignment quality target is measured. Actual values are
run-specific and live only in that file; this repository does not claim any
particular input or target language will hit a fixed number.

## Segment sync

- **Target:** each dubbed segment starts within ±300 ms of its source speech.
- **Measurement:** source audio and the final speech-only bus are reduced to
  10 ms RMS frames. For each segment the first speech-like frame in the source
  window and in the dubbed window is detected; offset is
  `dubbed_onset − source_onset`.
- **Correction:** offsets beyond the internal margin are shifted and trimmed,
  then the MP4 is rebuilt and re-measured (bounded number of passes).
- **Report fields:** `languages.<lang>.max_start_offset_ms`,
  `mean_start_offset_ms`, `sync_per_segment`, `sync_correction_passes`,
  `quality_targets.segment_sync_ms`.

## Speed change

- **Target:** every time-stretch stays between 0.85x and 1.20x.
- **Measurement:** `fit_clip` records the speed applied to every segment. The
  report counts values outside the assignment range.
- **Policy:** clips that would need more than the cap trigger English
  condensation and a fresh translation instead of over-speed speech.
- **Report fields:** `languages.<lang>.observed_max_speed`,
  `speed_violations`, `quality_targets.speed_change`.

## Coverage

- **Target:** every source speech segment is either dubbed or skipped with a
  reason.
- **Measurement:** each segment has a `status` (`ok`, `ok_qa_flagged` or
  `skipped`) and an `error` string when skipped. Translation text is retained
  even if a later TTS/timing stage fails.
- **Report fields:** `languages.<lang>.total_segments`, `dubbed_segments`,
  `skipped_segments`, `skipped_with_translation`, `missing_translations`,
  `quality_targets.coverage`.

## Content fidelity

- **Target:** back-transcribe every dubbed segment and report per-segment CER.
- **Measurement:** each fitted clip is sent to Indic-Transcribe in the target
  language. CER is computed against the translation that was synthesized after
  NFKC normalization and punctuation removal.
- **Policy:** QA failures are recorded; they do not delete the translation or
  the already-generated audio. Optional regeneration is opt-in.
- **Report fields:** `languages.<lang>.mean_cer`, `cer_measured_segments`,
  `per_segment_cer`, `qa_calls`, `qa_passed`, `qa_failed`,
  `quality_targets.content_fidelity`.

## Total length and stream alignment

- **Target:** output video duration and stream start remain aligned with the
  input.
- **Measurement:** `ffprobe` is used on the final MP4; duration delta and stream
  start delta are recorded independently of segment placement arithmetic.
- **Report fields:** `languages.<lang>.stream_alignment`,
  `quality_targets.total_length`.

## Loudness

- **Target:** speech normalized to −16 LUFS ± 1.
- **Measurement:** the final MP4 is measured with FFmpeg `ebur128`; the speech
  bus is normalized before mixing.
- **Report fields:** `languages.<lang>.measured_lufs`,
  `quality_targets.loudness`.

## Runtime

- **Target:** a five-minute video across three languages completes in under
  30 minutes.
- **Measurement:** wall-clock time for the whole job and per language.
- **Report fields:** `run.elapsed_s`, `languages.<lang>.latency_s`,
  `quality_targets.runtime`.

## Translation quality observations

- **Window translation:** the report counts windows, window calls, fallback
  calls, translations accepted per path and reused results.
- **Validation:** blocking and advisory notes are recorded per segment.
- **Human review:** `translations_review.<lang>.json` lists source text,
  optional condensed English, target text, provenance and notes.
- **Report fields:** `languages.<lang>.translation_windows`,
  `translation_sources`, `source_condensed_segments`, and per-segment
  `translation_notes`.

## Cost

- **Measurement:** provider usage from the three Bodhan clients plus the
  content-addressed cache, priced with the assignment's cost model.
- **Report fields:** `cost`, `api_usage`, `api_accounting`, `job_summary`.

A run can have `run.status = ok` while some segments were skipped. Check
`quality_targets.coverage` and the segment-level errors before treating the
output as complete.
