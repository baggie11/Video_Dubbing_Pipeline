# ADR-0008: Backend and frontend split

## Status
Accepted — 2026-11-30.

## Context
`docs/audit.md` §0/§8 records that no Streamlit code exists; the current web layer is FastAPI with an inline HTML string, process-local jobs, and no separated frontend or API client. The user decided to keep FastAPI and add a React + Vite frontend.

## Decision
- Keep FastAPI as the backend framework. It owns job submission, status, artifacts, authentication, validation, signed URL issuance, and the documented JSON contract; uvicorn remains the local server.
- Add a separate React + Vite frontend as a build-time project. It consumes the backend HTTP API through a single API client; it does not contain pipeline logic or provider credentials.
- Remove the inline HTML page from the production path. No Streamlit migration is performed because no Streamlit code exists in this snapshot.
- Keep `python -m bodhan_dub --web --host ... --port ...` as a compatibility shim. It starts the local backend and serves the built frontend when present; it must parse without the otherwise-required `--input`, `--langs`, and `--out` flags (audit P1-8).
- Backend code uses storage, queue, job-state, and provider client interfaces (ADR-0002/0016/0018). The frontend depends only on the HTTP contract.

## Consequences
- Two build pipelines: Python package and static frontend bundle.
- Frontend dependencies are build-time only and do not enter the Python runtime (ADR-0010).
- The `--web` shim needs an explicit regression test; the documented invocation becomes valid again.
- CORS, authentication, and static asset hosting are explicit deployment concerns.

## Alternatives
- Streamlit: N/A; no Streamlit code exists and no migration is required.
- Replace FastAPI with a Node framework: rejected; unnecessary rewrite and new runtime dependencies.
- Keep inline HTML: rejected; no separated frontend or API client.
- Server-side rendering in Python: rejected for Phase 2; React + Vite is the chosen stack.

## Compliance notes
- Normal CLI and `remix` entry points keep their command shape (ADR-0007).
- Provider-specific code stays behind adapters; the frontend handles no credentials.
- No new Python runtime dependency in Phase 2 (ADR-0010).
