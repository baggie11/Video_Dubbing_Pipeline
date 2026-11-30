# ADR-0001: Bounded ASR chunks and translation windows

## Status
Accepted — 2026-11-30. Applies to Phase 2 and the 3-hour target.

## Context
The Phase 0 audit (`docs/audit.md` §4) records whole-file audio arrays, repeated whole-WAV reads per ASR chunk, repeated full-file FFmpeg passes, and context sampled only from the start of the video. These assumptions make a 3-hour job fail on memory/I/O and diverge in quality from a 5-minute job. Translation is already windowed, but the service design must make bounded work an explicit contract.

## Decision
- Stream source audio. Materialize only bounded, VAD-aligned ASR chunks (maximum 26 s, below the 30 s API cap) with stable `chunk_id`s; never issue one whole-video ASR call.
- Keep translation non-overlapping and bounded by segment count and character count (defaults: 4 segments / 1,000 characters). Use stable markers and single-segment fallback for invalid windows.
- Build source context (style, glossary, speaker evidence) from bounded samples distributed across the full timeline, not only the first segments.
- Read and write intermediate audio sequentially in job-isolated work directories; mix and sync in bounded windows rather than whole-timeline arrays.
- Keep default quality settings identical for 5-minute and 3-hour jobs. Duration affects queue wait and wall-clock time, not model choice, QA coverage, or timing thresholds.

## Consequences
- Memory is O(chunk/window), not O(duration); sequential I/O replaces O(chunks × file) re-reads.
- Late-video terminology and speakers affect context.
- Chunk, window, and segment ids become part of cache, resume, and reporting contracts.
- More orchestration and deterministic id-boundary tests are required.
- Capacity pressure appears as queue latency (ADR-0002/0003), never as silent quality loss.

## Alternatives
- One whole-video ASR or translation call: rejected; exceeds API caps, unstable markers, unbounded cost, and no bounded retry unit.
- Overlapping or unbounded windows: rejected; duplicate spend and ambiguous segment ownership.
- Early-only context sampling: rejected; 3-hour quality divergence.
- Downsample or summarize long videos: rejected; quality downgrade without explicit opt-in.

## Compliance notes
- Paid stages remain Bodhan-only; the optional LLM remains English-only (DECISION_LOG D02–D04).
- The 0.85x–1.20x speed cap and full QA default are unchanged (ADR-0005/0006).
- No code, tests, or dependencies changed in Phase 0; this ADR is the implementation contract.
