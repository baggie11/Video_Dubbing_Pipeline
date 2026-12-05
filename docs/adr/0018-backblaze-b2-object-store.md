# ADR-0018: Backblaze B2 object storage for the small deployment

## Status
Accepted — 2026-12-01. Supersedes ADR-0017 for `deploy/small`. The RabbitMQ and Postgres decisions in ADR-0016 remain in force. The R2 adapter and the Cloudflare Worker shim remain reference code and are not used by the small deployment.

## Context
The user wants Backblaze B2 as the production object store instead of Cloudflare R2. B2 exposes an S3-compatible API, so the existing `ObjectStore` protocol in `service/adapters.py` can be implemented without changing the API, worker, validation, quality gates, or output schema.

Constraints carried forward:

- Uploads remain untrusted; MIME sniffing in the API and `ffprobe` in the worker stay in Python.
- Quality must never be silently downgraded for long inputs.
- The CLI and local `--web` paths keep local adapters.
- New Python dependencies require an ADR (ADR-0010). This change adds none: `boto3==1.37.0` is already pinned by ADR-0017 and imported lazily.
- Unit tests must not require live object storage, a broker, or provider spend.

## Decision
Use `B2ObjectStore` in `src/bodhan_dub/service/b2.py` as the production `ObjectStore` implementation. It uses the S3-compatible API with `s3v4` signatures and path-style addressing:

- `presigned_upload` -> `generate_presigned_url("put_object", ...)`
- `presigned_download` -> `generate_presigned_url("get_object", ...)`
- `put`, `get`, `delete`, `head`, `peek` -> the matching boto3 S3 calls

Configuration:

```text
B2_REGION          # e.g. us-west-004; required
B2_KEY_ID          # Backblaze application key ID; required
B2_APPLICATION_KEY # Backblaze application key; required
B2_BUCKET_NAME     # pre-created artifact bucket; required
B2_ENDPOINT_URL    # optional; defaults to https://s3.<region>.backblazeb2.com
```

`ServiceConfig` exposes these as `b2_*` fields; `b2_key_id` and
`b2_application_key` are excluded from `repr` and redacted in `redacted()` and
JSON log events. `build_service_deps()` in `service/small.py` constructs
`B2ObjectStore` and requires the four mandatory `B2_*` variables.

`R2ObjectStore`, `CloudflareObjectStore`, and `deploy/cloudflare/` are kept as
reference implementations of the same boundary. They are not part of the
small-deployment runtime.

## Alternatives rejected

- **Keep R2**: the user explicitly wants B2 as the production store.
- **Native B2 SDK (`b2sdk`)**: would add a new dependency and a second storage
  contract while the S3-compatible API already covers every required operation.
- **Proxy uploads/downloads through FastAPI**: large media bytes would flow
  through the API process and defeat the presigned-URL design.
- **Hand-written SigV4 signer**: custom crypto-adjacent code with more
  maintenance risk than the pinned official SDK.
- **Delete `r2.py` / `deploy/cloudflare/`**: they remain useful reference
  implementations and cost nothing at runtime.

## Consequences

- No Cloudflare account ID or R2 token is needed for the small deployment.
- Operators create one B2 bucket and one bucket-scoped Read & Write application
  key. The key ID maps to the S3 access key ID and the application key to the
  S3 secret access key.
- Browser uploads go directly to B2, so the bucket needs CORS rules for the UI
  origin allowing `GET`, `PUT`, and `HEAD` with the `content-type` header. The
  API auth header (Bearer or Basic) is not sent to external presigned URLs.
- Presigned URLs are bearer credentials until expiry. The existing short TTLs
  apply; early revocation requires rotating the application key.
- The `ObjectStore` contract and signed-URL descriptor shape are unchanged, so
  API and worker code other than `build_service_deps()` is untouched.
- Offline tests inject a fake S3 client; no live B2 account is contacted by
  `pytest`. The R2 test module now only covers the reference adapter.

## Verification

- `python -m pytest -q`
- `python -m ruff check src tests`
- `docker compose -f deploy/small/docker-compose.yml config --quiet`
- `python -m bodhan_dub --help`
- Manual operator smoke test: set the four `B2_*` variables, configure bucket
  CORS, start the stack, upload a short input, and confirm artifacts appear in
  the bucket before any long-video pilot.
