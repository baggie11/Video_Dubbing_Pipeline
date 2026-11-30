# ADR-0014: Offline golden-set CER and load harnesses

## Status
Accepted — 2026-11-30.

## Context
`docs/audit.md` §7 and the P2-1/P2-5 risk entries record that the repository has no golden references, no CER calibration harness, and no quality-under-load test. ADR-0006 requires a fidelity gate and strict `ok`/`warned`/`failed` exit semantics, but the runtime report can only prove that back-transcription was *measured*; it cannot say whether a measured CER is good. The gap must be closed without live provider calls, API keys, or new Python dependencies.

## Decision
- A tiny text-only golden fixture lives at `tests/fixtures/golden/arithmetic_fake_clients.json`. It pins the source transcript `four plus five equals nine`, the Hindi and Tamil outputs produced by `tests/conftest.py::RecordingClients`, their normalized references, and an expected CER of `0.0` for every case. Any generated media stays in `pytest` temporary directories; no binary blob is committed.
- `tools/eval_gates.py` is a runnable, stdlib-only harness. Its local `normalize()` deliberately mirrors `bodhan_dub.qa.normalize` (NFKC, non-word characters to spaces, whitespace collapse, optional case folding). It computes edit distance over normalized strings and divides by the normalized reference length, clipping to `[0, 1]`. Printed CER values are rounded to four decimals, the same precision used by `QAResult`. Normalized reference strings are literal outputs of this function, so Indic combining signs are folded away exactly as in runtime QA; raw translations are retained next to them for review.
- Gate semantics are calibrated per case: `cer <= warn_above` is `ok`/`pass` (exit `0`), `warn_above < cer <= fail_above` is `warned`/`warn` (exit `2`), and `cer > fail_above` is `failed`/`fail` (exit `1`). A missing reference or candidate is also `failed`; it is never a silent pass. Defaults are `warn_above=0.10` and `fail_above=0.25`, overridable by fixture values or CLI flags. The fixture threshold is inclusive at its upper bound, and the overall result is the worst case status.
- `python tools/eval_gates.py --self-test` exercises perfect, punctuation/case-insensitive, warned, failed, and threshold-boundary cases plus the committed fixture. It performs no network calls and uses no API keys. Running the script without `--self-test` evaluates the fixture (or `--fixture PATH`) in the same offline way and prints one JSON summary containing `status`, `gate_status`, per-case CERs, and `exit_code`.
- `tests/test_golden_set.py` checks fixture/fake-client parity, CER parity with the runtime implementation, perfect and imperfect matches, threshold boundaries, and report alignment. A deterministic `Report.finish()` run built from the fixture confirms that harness and report share the `pass`/`warn`/`fail` gate vocabulary and the `0`/`2`/`1` exit contract for `ok`/`warned`/`failed`.
- `tests/test_load.py` defines its own local-adapter fixtures (no import from `test_service.py`). It submits many jobs through `ThreadPoolExecutor` against a low queue depth and a low per-user token bucket, asserts `429` with `Retry-After`, checks tenant-scoped reads/lists/downloads, drains jobs through fake handlers to verify retries and DLQ placement, and verifies artifact bytes and quality metadata for successful jobs. It uses no sleeps and no provider SDKs.
- No new Python dependency is introduced. The harness uses only the standard library; tests reuse existing `pytest`, FastAPI `TestClient`, and the existing fake clients. `src/**` is unchanged.

## Consequences
- Release checks can distinguish a measured-but-poor result (`warned`) from a missing or unacceptable one (`failed`) before any provider is contacted.
- The runtime report keeps its existing meaning: `content_fidelity` proves QA coverage, while degradation causes `warn`. The offline harness adds numeric CER calibration. Both use the same status vocabulary and exit-code contract; a harness failure is a release failure even though the report cannot express a numeric CER threshold by itself.
- Golden references must be updated deliberately when the deterministic fake client contract changes; the fixture's `expected_cer` values make accidental drift fail the harness.
- Load assertions are about invariants under pressure, not throughput numbers, so they stay fast and deterministic on developer machines.

## Alternatives
- Call live Bodhan providers from tests: rejected; non-deterministic, costly, and requires credentials.
- Add a CER/difflib library: rejected; stdlib edit distance and existing `qa.normalize` already provide the semantics.
- Store generated audio/video binaries in the fixture: rejected; the fake client generates media at test time and text fixtures are reviewable.
- Compare only throughput in load tests: rejected; ADR-0006 requires quality evidence and tenant isolation under pressure.
- Change the runtime report gate in this change: rejected; out of scope and would alter production behavior.

## Compliance notes
- Related: ADR-0006 (gate and exit semantics), ADR-0010 (no new Python dependencies), ADR-0007 (report schema version).
- Verification for this change: `python -m pytest -q`, `python -m ruff check src tests`, and `python tools/eval_gates.py --self-test`.
