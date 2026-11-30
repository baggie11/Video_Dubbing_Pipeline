# Run notes

Operational notes for running and inspecting the pipeline. No run-specific
metrics are stored here; every real number belongs in the generated
`report.json` for that job.

## Standard run

```bash
python -m bodhan_dub \
  --input /path/to/video.mp4 \
  --langs hi,ta,bn \
  --out ./out
```

The default path is full quality: window translation, full back-transcription
QA, time-stretch capped at 1.20x.

## Cost- and latency-conscious run

```bash
python -m bodhan_dub \
  --input video.mp4 \
  --langs hi \
  --out ./out \
  --qa-mode selective \
  --max-workers 2
```

`--qa-mode off` removes the paid QA ASR calls but also removes the per-segment
CER evidence used by the report.

## Resume

```bash
python -m bodhan_dub --input video.mp4 --langs hi,ta --out ./out --resume
```

Resume needs the state file and, for TTS reuse, the fitted WAVs. Use
`--keep-intermediate` on the first run if the work directory would otherwise be
cleaned.

## Remix from cached audio

```bash
python -m bodhan_dub.remix --out ./out --langs hi,ta
```

Remix performs no API calls. It rebuilds the MP4 and subtitle files from cached
Speak audio and recorded fit metadata.

## What to inspect first

| Symptom | Where to look |
| --- | --- |
| A segment is missing from the dub | `languages.<lang>.segments[*].status/error`, then `translations_review.<lang>.json` |
| Translation looks wrong or untranslated | segment `translation_source`, `translation_notes`, and the review file |
| Speech is too fast | segment `speed`, `fit_action`, `source_condensed`, and `report.json → quality_targets.speed_change` |
| Sync is visibly late/early | `languages.<lang>.sync_per_segment`, `sync_correction_passes`, and `observed_max_speed` |
| Too many QA failures | `qa_status`, `similarity`, `back_transcript`, and `qa_mode` |
| Spend higher than expected | `report.json → cost`, `api_usage`, `job_summary` |
| Language failed entirely | `report.json → run.failed_languages` and the language payload `error` |

## Environment

- Keys: `BODHAN_TRANSCRIBE_KEY`, `BODHAN_TRANSLATE_KEY`, `BODHAN_SPEAK_KEY`.
  A shared `BODHAN_API_KEY` is accepted as a fallback.
- Optional English-side LLM: `LLM_BASE_URL`, `LLM_MODEL`, `LLM_API_KEY`.
- `ffmpeg` and `ffprobe` must be on `PATH` for probe, audio extraction, stretch,
  mux and loudness measurement.

## Housekeeping

- Cache: `<out>/.cache` by default. Keep it to enable cheap reruns and remix.
- State: `<out>/.state/<job-id>.json`.
- Intermediates: `<out>/<lang>/.work`, removed at the end unless
  `--keep-intermediate` or `--resume` is set.
- Force a fresh paid run with `--force`.
