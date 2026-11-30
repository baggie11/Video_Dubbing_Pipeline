# ADR-0010: New dependency policy

## Status
Accepted — 2026-11-30.

## Context
`pyproject.toml` already pins the Python runtime dependencies (including `fastapi`, `uvicorn`, `requests`, `python-multipart`, `numpy`, `soundfile`, `librosa`, `openai`, `PyYAML`, and `python-dotenv`) and dev dependency `pytest`. Splitting the frontend and adding cloud adapters creates pressure to add packages.

## Decision
- No new Python runtime dependency is added for Phase 2. Existing FastAPI/uvicorn serve the backend, `requests`/stdlib implement adapter HTTP calls and hashing, and `pytest` covers tests.
- React and Vite are frontend build dependencies only. They are installed in the frontend project, never imported by Python runtime, and must be pinned.
- Any new dependency, frontend or Python, requires a written justification: purpose, why an existing dependency is insufficient, license, approximate bundle/runtime cost, maintenance status, and test/security check. Frontend build deps follow the same rule.
- Deployment tooling outside the Python runtime is dev/build-only; it does not relax this rule.
- Provider SDKs are not added when an existing HTTP client can implement the adapter contract.

## Consequences
- Python install and offline test setup remain small and reproducible.
- Frontend and deployment tools have separate lockfiles and CI checks.
- Justification overhead slows ad-hoc additions but prevents hidden supply-chain growth.
- Cloudflare adapters use documented HTTP APIs rather than a provider SDK in Phase 2.

## Alternatives
- Add a cloud SDK and queue client library: rejected for Phase 2; unnecessary runtime weight.
- Add Python dependencies for hashing, retry, or token bucket logic: rejected; stdlib/`requests` suffice.
- Allow unpinned frontend packages: rejected; reproducibility and supply-chain risk.
- Treat React/Vite as Python runtime deps: rejected; they are build-time only.

## Compliance notes
- The baseline is `109 passed, 1 skipped` with `ruff check src tests` clean (`docs/audit.md` header); Phase 0 did not change code or dependencies.
- `pytest` is a dev dependency, not a runtime dependency.
- React/Vite justification belongs in the frontend project README or the PR that adds them.
