# ADR-0017: Direct R2 object storage for the small deployment

## Status
Superseded for `deploy/small` by ADR-0018 (Backblaze B2) — 2026-12-01. Accepted 2026-11-30. Superseded the shim-based object-storage choice in ADR-0016. The RabbitMQ/Postgres decisions in ADR-0016 remain in force; the R2 adapter and the Worker shim remain reference code under `src/bodhan_dub/service/r2.py` and `deploy/cloudflare/`.

## Context
The user uses Cloudflare R2 purely as object storage and does not intend to deploy a Cloudflare Worker. ADR-0016 wired the small deployment to `CloudflareObjectStore`, which talks to the typed Worker shim from ADR-0015. That makes `CF_SHIM_URL` and `CF_SHIM_TOKEN` production requirements even though R2 has a native S3-compatible endpoint.

The storage abstraction already exists in `service/adapters.py` (`ObjectStore`). API and worker code depend only on that protocol, so the object-store implementation can be replaced without changing job orchestration, validation, quality gates, or output schema.

Constraints carried forward:

- Quality must never be silently downgraded for long inputs.
- Uploads remain untrusted; MIME sniffing, `ffprobe`, and duration checks stay in Python.
- Existing CLI and `--web` entry points keep local adapters.
- New Python dependencies require ADR justification (ADR-0010).
- Unit tests must not require live R2, provider spend, or a broker.

## Decision
Add `R2ObjectStore` in `src/bodhan_dub/service/r2.py`. It implements the existing `ObjectStore` protocol using R2's S3-compatible API:

- `presigned_upload` -> `generate_presigned_url("put_object", ...)`
- `presigned_download` -> `generate_presigned_url("get_object", ...)`
- `put` -> `put_object`
- `get` -> `get_object`
- `delete` -> `delete_object`
- `head` -> `head_object`
- `peek` -> ranged `get_object`

Configuration comes from:

```text
R2_ACCOUNT_ID
R2_ACCESS_KEY_ID
R2_SECRET_ACCESS_KEY
R2_BUCKET_NAME
```

Optional overrides:

```text
R2_REGION        # defaults to auto
R2_ENDPOINT_URL  # defaults to https://<R2_ACCOUNT_ID>.r2.cloudflarestorage.com
```

`build_service_deps()` in `service/small.py` now constructs `R2ObjectStore` and no longer requires `CF_SHIM_URL`/`CF_SHIM_TOKEN`. Those variables remain in `ServiceConfig` only for the reference Cloudflare adapters.

New pinned direct dependency: `boto3==1.37.0`. It is imported lazily inside `r2.py`, so the default CLI/test path does not need the SDK installed. Its transitive runtime packages (`botocore`, `jmespath`, `s3transfer`, `urllib3`) are installed by pip from the pinned `boto3` release.

The browser must not send the API bearer token to an external presigned R2 URL. `frontend/src/api.ts` now sends that header only for `local://upload/` URLs. R2 bucket CORS must allow the UI origin for `GET`, `PUT`, and `HEAD` with the `content-type` header.

## Alternatives rejected

- **Keep the Worker shim**: it makes a Worker a production dependency for something R2 already provides. It also requires the browser to satisfy shim bearer/signed-URL rules.
- **Hand-written SigV4 signer**: avoids a dependency but adds custom crypto-adjacent signing code and more maintenance risk than the official SDK.
- **AWS S3**: would require an AWS billing setup the user explicitly wants to avoid.
- **Proxy uploads/downloads through FastAPI**: would put large media bytes through the API process and defeat the existing presigned-URL design.
- **MinIO**: adds another stateful service when R2 already exists.
- **Delete `deploy/cloudflare/`**: it remains a useful reference implementation for the Cloudflare adapters and is not part of the small deployment path.

## Consequences

- A Worker is no longer required to run `deploy/small`.
- Operators create one R2 bucket and one scoped API token; no Worker secrets or shim URL are needed for this stack.
- The `ObjectStore` contract and signed-URL descriptor shape are unchanged, so API and worker code are untouched.
- A new pinned dependency is added to `requirements.txt` and `pyproject.toml`, with no change to local CLI behavior.
- R2 presigned URLs are bearer credentials until expiry. Short TTLs from `ServiceConfig` still apply; early revocation requires key rotation.
- Bucket CORS must be configured for browser uploads. Object validation still happens in Python before a job is queued.
- Tests inject a fake S3 client; no live R2 account is contacted by `pytest`.

## Verification
- `python -m pytest -q`
- `python -m ruff check src tests`
- `docker compose -f deploy/small/docker-compose.yml config --quiet`
- `python -m bodhan_dub --help`
- Manual operator smoke test: set the four `R2_*` variables, configure bucket CORS, start the stack, upload a short input, and confirm artifacts appear in the bucket before any three-hour pilot.
