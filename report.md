# Quality and Metric Report — Video Dubbing Pipeline

## 1. Scope and evidence

This report interprets the seven assignment quality targets using **existing run artifacts only**. No pipeline, remix, FFmpeg, or test command was re-run to produce this document.

### Primary evidence

| Field | Value |
| --- | --- |
| Run directory | `out_quality_hind/` |
| Report | `out_quality_hind/report.json` |
| Job ID | `40857885f935` |
| Input | `sample_data/English.mp4` |
| Input duration | `329.266667 s` |
| Requested languages | `hi` |
| Run status | `ok` |
| Elapsed | `787.742 s` |
| QA mode | `full` |
| Fit policy | `speedfit-no-overlap` |
| Max speed | `1.20x` |
| Gentle max speed | `1.12x` |
| Stretch backend | `ffmpeg` |
| Speaker backend | `pitch` |

### Supporting evidence

| Report | Use |
| --- | --- |
| `local_artifacts/out/report.json` | Older `hi,ta,bn` run on the same 5-minute input; used only for the **3-language runtime** target. |
| `out_summary_hind/report.json` | Earlier Hindi run; used only to show the gap that was later closed. |
| `README.md`, `docs/DECISION_LOG.md`, `docs/CAVEATS.md` | Architecture, workflow, design rationale and limitations. |

The primary run is the current source of truth for sync, speed, coverage, CER, length and loudness. The older three-language run is clearly marked as supporting evidence because it predates the current schema and enforcement changes.

---

## 2. Assignment quality-target summary

| Assignment target | Measured result | Status | Evidence |
| --- | --- | --- | --- |
| Segment sync: each dubbed segment starts within ±300 ms | Max `120.0 ms`; mean `17.71 ms` over `35` measured segments | **Met** | `quality_targets.segment_sync_ms`, `languages.hi.max_start_offset_ms` |
| Speed change: every stretch stays between 0.85x and 1.20x | Max observed `1.1788x`; `0` violations | **Met** | `quality_targets.speed_change`, `languages.hi.observed_max_speed` |
| Coverage: every source speech segment dubbed or skipped with reason | `37` total; `35` dubbed; `2` skipped with logged reasons; `0` missing translations | **Met** | `quality_targets.coverage`, `languages.hi.segments` |
| Content fidelity: back-transcribe dubbed audio and report per-segment CER | Full QA on `35/35` dubbed segments; mean CER `0.0966`; per-segment CER recorded | **Met** | `quality_targets.content_fidelity.per_segment_cer`, `languages.hi.per_segment_cer` |
| Total length: output within ±100 ms of input | `0.7 ms` duration delta; `0.0 ms` stream-start delta | **Met** | `quality_targets.total_length`, `languages.hi.stream_alignment` |
| Loudness: speech normalized to −16 LUFS ±1 | `−16.0 LUFS` measured on final MP4 | **Met** | `quality_targets.loudness.observed_integrated_lufs` |
| Runtime: 5 min × 3 languages under 30 min | Supporting 3-language run: `595.955 s` = `9.93 min` | **Met**, with caveat | `local_artifacts/out/report.json: run.elapsed_s` |

---

## 3. How each metric was measured

### 3.1 Segment sync

Sync is measured from waveforms, not inferred from placement arithmetic.

- Source audio and the final speech-only bus are reduced to 10 ms RMS frames.
- For each segment, the first speech-like frame in the source window and dubbed window is detected.
- Offset = `dubbed_onset − source_onset`.
- After the first mix, outliers beyond a 250 ms internal margin are shifted and trimmed, then the MP4 is rebuilt and re-measured.

**Result:** first pass max offset was `680 ms`; after one correction pass the final max was `120 ms`.

### 3.2 Speed change

The configured fit cap is `1.20x`, matching the assignment. `Settings` clamps any larger CLI value, and violations are counted against the assignment range `0.85x–1.20x`, not against a looser internal setting.

**Result:** observed max speed `1.1788x`, zero violations.

### 3.3 Coverage

A segment is either dubbed or skipped with a persisted `error` string. Translated text is written to `segments.<lang>.json` and `translations_review.<lang>.json` even when audio is skipped, so no missing translation is silently blanked.

### 3.4 Content fidelity

Every dubbed clip is back-transcribed with Indic-Transcribe in the target language. CER is computed against the Indic-Translate output:

1. NFKC normalization.
2. Punctuation removed.
3. Whitespace collapsed.
4. Levenshtein distance divided by normalized reference length, capped at `1.0`.

No lowercasing is applied, which is appropriate for Indic scripts.

### 3.5 Total length

`ffprobe` compares audio/video stream duration and start time after muxing.

### 3.6 Loudness

The speech bus is normalized to −16 LUFS before mixing. The final MP4 is then measured with FFmpeg `ebur128`; the measured value is stored in the report.

### 3.7 Runtime

The primary run is single-language and therefore cannot by itself prove the 3-language target. The older `hi,ta,bn` run on the same input completed in `595.955 s`, which is the evidence used for the runtime target.

---

## 4. Detailed results

### 4.1 Sync

| Metric | Value |
| --- | ---: |
| Segments measured | `35` |
| Max absolute offset | `120.0 ms` |
| Mean absolute offset | `17.71 ms` |
| Correction passes | `1` |
| Overlaps | `0` |
| Stream start delta | `0.0 ms` |
| Duration delta | `−0.67 ms` |

The run log shows:

- pass 0 max offset: `680 ms`
- pass 1 max offset: `120 ms`

The generated JSON note still contains legacy wording (“after onset-based re-timing”), but the persisted field `sync_correction_passes: 1` and the run log confirm the final shift/trim correction was applied.

### 4.2 Speed and fitting

| Metric | Value |
| --- | ---: |
| Observed max speed | `1.1788x` |
| Speed violations | `0` |
| Gentle max speed | `1.12x` |
| Stretch backend | `ffmpeg` |
| `gentle_speed_up` actions | `33` |
| `bounded_speed_up` actions | `2` |
| No-audio/skipped fit actions | `2` |
| Hollow-risk segments | `4` |
| Pre-translation condensed segments | `10` |

The two skipped segments were not silent failures; they were preserved with translations and explicit reasons.

### 4.3 Coverage and skips

| Metric | Value |
| --- | ---: |
| Total segments | `37` |
| Dubbed | `35` |
| Skipped | `2` |
| Missing translations | `0` |
| Skipped with translation preserved | `2` |
| Audio validation failures | `0` |

| Segment | Reason |
| --- | --- |
| `c009_s01` | `speed_limit_exceeded: segment needs 1.813x to fit 0.55s (max 1.200x)` |
| `c012_s01` | `speed_limit_exceeded: segment needs 1.319x to fit 8.57s (max 1.200x)` |

These skips are the intended safety behavior: content is preserved, but a stretch above the assignment limit is not accepted.

### 4.4 Content fidelity

| Metric | Value |
| --- | ---: |
| QA mode | `full` |
| Dubbed segments | `35` |
| Back-transcription QA calls | `35` |
| Segments with measured CER | `35` |
| Mean CER | `0.0966` |
| Median CER | `0.0` |
| Max CER | `0.9010` |
| Segments with CER = 0 | `19` |
| Segments with CER > 0.5 | `1` |
| QA passed | `31` |
| QA failed / flagged | `4` |
| QA failure rate | `0.1143` |
| QA skipped | `0` |

The assignment does not set a CER pass threshold; it asks that CER be reported. This run reports it for every dubbed segment.

#### QA-flagged segments

| Segment | CER | Flag reason |
| --- | ---: | --- |
| `c001_s03` | `0.1471` | repetition `0.41` |
| `c004_s03` | `0.9010` | CER above `0.55`; repetition `0.35` |
| `c008_s03` | `0.2899` | repetition `0.42` |
| `c009_s03` | `0.0` | repetition `0.29` |

`--retry-on-qa-failure` was off, so flagged clips were retained and labeled rather than regenerated. This avoids spending extra TTS credit while keeping the defect visible.

#### Per-segment CER

| Segment | CER |
| --- | ---: |
| c001_s01 | 0.0000 |
| c001_s02 | 0.0000 |
| c001_s03 | 0.1471 |
| c001_s04 | 0.0000 |
| c002_s01 | 0.0000 |
| c002_s02 | 0.0000 |
| c003_s01 | 0.0000 |
| c003_s02 | 0.0185 |
| c003_s03 | 0.1176 |
| c003_s04 | 0.0000 |
| c004_s01 | 0.0000 |
| c004_s02 | 0.4250 |
| c004_s03 | 0.9010 |
| c005_s01 | 0.0000 |
| c005_s02 | 0.0000 |
| c005_s03 | 0.3241 |
| c006_s01 | 0.0000 |
| c006_s02 | 0.0000 |
| c006_s03 | 0.2000 |
| c006_s04 | 0.0000 |
| c007_s01 | 0.0526 |
| c007_s02 | 0.0000 |
| c007_s03 | 0.0581 |
| c007_s04 | 0.0000 |
| c008_s01 | 0.0000 |
| c008_s02 | 0.0141 |
| c008_s03 | 0.2899 |
| c008_s04 | 0.0000 |
| c009_s02 | 0.0769 |
| c009_s03 | 0.0000 |
| c009_s04 | 0.2969 |
| c010_s01 | 0.2270 |
| c011_s01 | 0.0138 |
| c012_s02 | 0.2188 |
| c013_s01 | 0.0000 |

The same values are persisted under:

- `report.json → quality_targets.content_fidelity.per_segment_cer`
- `report.json → languages.hi.per_segment_cer`
- `out_quality_hind/hi/segments.hi.json`

### 4.5 Total length

| Metric | Value |
| --- | ---: |
| Input duration | `329.266667 s` |
| Output duration | `329.266667 s` |
| Quality-target delta | `0.7 ms` |
| Stream duration delta | `−0.67 ms` |
| Stream start delta | `0.0 ms` |
| ffprobe aligned | `true` |

### 4.6 Loudness

| Metric | Value |
| --- | ---: |
| Target | −16 LUFS ±1 |
| Measured integrated loudness | `−16.0 LUFS` |
| Passed | `true` |

This is a post-mux measurement on `out_quality_hind/hi/video.hi.mp4`, not just a statement of intent.

### 4.7 Runtime

| Run | Languages | Elapsed | Target | Status |
| --- | --- | ---: | --- | --- |
| Primary `out_quality_hind` | `hi` | `787.742 s` (`13.13 min`) | single-language | Informational |
| Supporting `local_artifacts/out` | `hi,ta,bn` | `595.955 s` (`9.93 min`) | `< 1800 s` | **Met** |

The supporting run used schema v1 and an earlier pipeline version, so it is evidence for feasibility and runtime only. No new multi-language run was performed for this report.

---

## 5. Cost and API discipline

Primary run:

| Metric | Value |
| --- | ---: |
| Total cost | ₹`2.7983` |
| Cost per video minute | ₹`0.5099` |
| Cost per target language | ₹`2.7983` |
| Source ASR calls | `13` |
| QA ASR calls | `35` |
| Translation provider requests | `45` |
| TTS provider requests | `49` |
| Retry attempts | `5` |
| Cache hits | `2` |
| Retry rate | `0.0352` |
| Segment failure rate | `0.0541` |

Cost breakdown:

| Stage | Cost |
| --- | ---: |
| Transcribe | ₹`0.9322` |
| Translate | ₹`0.0193` |
| Speak | ₹`1.8468` |
| **Total** | **₹`2.7983`** |

Supporting three-language run total cost: ₹`9.7621`.

---

## 6. Speaker, voice and labeling evidence

| Item | Primary-run value |
| --- | --- |
| Speaker backend | `pitch` |
| Speaker model | `none` |
| Speaker count | `1` |
| Speaker confidence | `1.0` |
| Pitch windows | `64` |
| Voice policy | `single` |
| Voice used | `Kavya` |
| Voice gender choice | `female` |
| Voice cloning | None |
| Model download | None |

Speaker IDs are deterministic and gender-neutral. Voice selection is deterministic and separate from identity. If speaker evidence is weak or detection fails, the pipeline falls back to one default voice instead of failing dubbing.

The output is labeled AI-dubbed in the README and web UI, and uses fixed Indic-Speak voices; the original speaker is never cloned.

---

## 7. Submission artifact map

| Requirement | Location |
| --- | --- |
| Architecture diagram | `README.md` → Architecture Mermaid diagram |
| Workflow flowchart | `README.md` → Workflow Mermaid diagram |
| Design notes | `README.md` → Design notes; `docs/DECISION_LOG.md` |
| Final quality decisions | `docs/DECISION_LOG.md` → D59, D60, D61 |
| Limitations | `docs/CAVEATS.md` |
| Historical run notes | `docs/RUN_NOTES.md` |
| Primary machine-readable report | `out_quality_hind/report.json` |
| Primary dubbed video | `out_quality_hind/hi/video.hi.mp4` |
| Primary subtitles | `out_quality_hind/hi/subtitles.hi.srt` |
| Primary per-segment data | `out_quality_hind/hi/segments.hi.json` |
| Translation review | `out_quality_hind/hi/translations_review.hi.json` |
| English transcripts | `out_quality_hind/transcript.en.json`, `transcript.en.cleaned.json` |
| Runtime evidence | `local_artifacts/out/report.json` |

Generated media and caches are git-ignored; no video, WAV, cache or `.env` file is committed.

---

## 8. Gap closure from the earlier run

| Metric | Earlier `out_summary_hind` | Current `out_quality_hind` |
| --- | ---: | ---: |
| Max sync offset | `680 ms` | `120 ms` |
| QA mode | `off` | `full` |
| Back-transcription calls | `0` | `35` |
| Mean CER | `0.0` placeholder | `0.0966` measured |
| Loudness evidence | target note only | `−16.0 LUFS` measured |
| Speed cap | effectively `1.35x` | `1.20x` |
| Speed violations | computed against `1.35x` | computed against `1.20x` |

---

## 9. Interpretation and caveats

- CER is an automatic approximation for Indic scripts; native-speaker review remains valuable.
- Four clips were QA-flagged, mainly for repetition; one also exceeded the internal CER threshold. They were preserved and reported, not hidden.
- Two segments were skipped because no fit within `1.20x` was possible. Their translations are preserved.
- Pre-translation condensation was enabled to reduce unnatural stretching. Numbers, glossary terms, acronyms and protected semantic terms are preserved, but non-critical detail may be shortened.
- Speaker detection on this input found one speaker with high confidence. Pitch-only grouping is a heuristic and can fall back to one voice on weak evidence.
- The README’s older Tamil row showing `1.3353x` predates the current `1.20x` enforcement and is not used as current evidence.
- The 3-language runtime result comes from an older run; no new multi-language run was performed for this report.
