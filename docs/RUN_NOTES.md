# Run notes — sample video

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
recorded in `DECISION_LOG.md` D23–D25:

1. The ducking envelope had been built from successful placements only, so skipped
   segments left original speech at full volume. Covered windows were only −21 dB down.
2. `audio_mix.py` now ducks **all VAD source speech intervals** to `0.035 × 0.7 ≈ −33 dB`
   and keeps the non-speech bed at 0.7, which satisfies assignment requirement 5.
3. `python -m bodhan_dub.remix --out ./out` rebuilt the three MP4s entirely from cached
   Speak WAVs and recorded fit plans — no API calls, no new spend. `report.json` records
   the remix under `run.remix`.

## Not done (per user decision)

- No credit top-up; skipped segments remain silent in the dub-only speech windows and
  are listed with reasons in `report.json` / `segments.<lang>.json`.
- No demo recording or Cookbook PR yet.
