# ADR 0013 — Bounded long-video processing

- **Status:** Accepted
- **Date:** 2026-11-30
- **Dependencies:** no new Python dependencies

## Context

A three-hour input must receive the same quality as a short input. The original
implementation read entire 16 kHz and 48 kHz waveforms into memory, re-read the
full WAV for every chunk, and built full-timeline `speech`, `bed` and `mix`
arrays. That is an O(duration) memory failure risk, not a throughput tuning
issue.

## Decision

1. `media.read_wav_window()` and `wav_info()` are the canonical bounded reads.
   `slice_wav()` now uses them instead of loading the full source.
2. VAD (`detect_speech_file`) samples global noise/peak statistics across
   bounded overlapping windows, then applies the same hysteresis, stationary-bed
   rejection and click rejection as the in-memory detector. Speaker pitch
   windows and onset retiming likewise read only their timeline windows.
3. Glossary and voice context use timeline-distributed excerpts rather than the
   first N segments, so late content is not dropped from style decisions.
4. `audio_mix.build_audio_track()` uses disk-backed `numpy.memmap` buffers and
   bounded read/write blocks. Speech is normalized once through the existing
   ffmpeg two-pass path; the final bed and mix stream through SoundFile. Peak
   memory is O(block), not O(duration).
5. Quality gates, target thresholds, validation rules and fallback semantics are
   unchanged. Bounded processing is a quality-preserving implementation detail,
   not an opt-in degraded mode.

## Consequences

- Long inputs use the same detector thresholds, translator/TTS settings and QA
  gates as short inputs.
- Temporary disk must be provisioned for the disk-backed buffers; the service
  already enforces a temp-byte budget and isolates work in per-job directories.
- Tests assert that the default pipeline never calls the full-source `read_wav`
  helper and that file-based VAD matches in-memory VAD on short fixtures.
