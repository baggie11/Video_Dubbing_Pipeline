# ADR-0019: Local Basic auth and per-user jobs

## Status
Accepted — 2026-12-04. Supersedes the tenant-isolation part of ADR-0011 for
`deploy/small`. OIDC introspection remains an optional fallback. The B2,
RabbitMQ and Postgres decisions in ADR-0016 and ADR-0018 remain in force.

## Context
The small deployment needs a simple login without Clerk, Supabase or another
hosted identity provider. The existing stack already runs Postgres, RabbitMQ and
B2 locally, so credentials can live in the same Postgres database as jobs.

The user also does not want multi-tenancy. The core requirement is simpler: a
person should only be able to see their own jobs. Carrying `tenant_id` through
models, stores, API checks and idempotency keys adds a second ownership axis
that is not used.

Constraints:

- Auth is HTTP Basic username/password, not bearer tokens in the browser.
- Passwords must be hashed, never stored or logged in plaintext.
- Users and jobs share the existing local Postgres instance.
- `API_KEYS` remains for local CLIs and tests, but Basic takes priority when
  enabled.
- The UI must never send its auth header to external B2 presigned URLs.
- No new Python dependency is needed: `hashlib.pbkdf2_hmac`, `hmac`, `secrets`
  and `base64` are standard library.
- Offline tests must not require live Postgres, B2 or a broker.

## Decision

### Authentication

Add `BasicAuthProvider` in `service/auth.py` and `PostgresUserStore` in
`service/postgres.py`.

- `auth_users(username TEXT PRIMARY KEY, password_hash TEXT NOT NULL,
  created_at REAL NOT NULL)` stores one row per user.
- Hashes use `pbkdf2_sha256$<iterations>$<salt>$<digest>` with a random 16-byte
  salt and 600,000 iterations by default. `BODHAN_PBKDF2_ITERATIONS` overrides
  the work factor.
- Verification uses `hmac.compare_digest`; malformed hashes and invalid
  usernames fail closed.
- `BasicAuthProvider` returns `AuthContext(principal=username,
  user_id=username, scopes={"jobs:read", "jobs:write"})`. It caches successful
  credentials by SHA-256 digest for 60 seconds so polling does not repeat
  PBKDF2 on every request. Raw credentials and passwords are never logged.
- `WWW-Authenticate` uses `Basic realm="bodhan-dub"`.

Auth selection in `build_service_deps()` is:

1. `BASIC_AUTH_ENABLED=true` -> `BasicAuthProvider(PostgresUserStore(dsn))`
2. `OIDC_INTROSPECTION_URL` -> existing `OidcIntrospectionProvider`
3. `API_KEYS` -> existing `DevAuthProvider`

`DevAuthProvider` still accepts Bearer and `X-API-Key` for CLIs/tests. It also
accepts Basic where the password is the configured key and the username matches
that key's user, which keeps the local `--web` path usable with the new UI.

### User management

Add `python -m bodhan_dub.service.users {add,list,remove,set-password}`. It reads
`POSTGRES_DSN`, prompts for passwords with `getpass`, and never accepts a
password as an argument. `add` refuses an existing user; `set-password` creates
or replaces the hash.

### Per-user jobs

Remove `tenant_id` from `Job`, `AuthContext`, `JobStore.list`, all stores, API
ownership checks and the idempotency key. The new key is
`user_id|content_hash|config_hash|model_version`.

- List/get/cancel/download compare only `job.user_id` with the authenticated
  `user_id`.
- Cross-user access returns `404`, not `403`, so job existence is not leaked.
- `GET /api/jobs` filters by the authenticated user.
- OIDC keeps its `sub` claim; the tenant claim and `OIDC_TENANT_CLAIM` are
  removed.

### Frontend

Replace the token field with username/password inputs. The UI builds a UTF-8
Basic header, sends it to `/api/*` and local upload URLs, and stores only the
username in `localStorage`. The header is not attached to external B2
presigned URLs. Sign-out clears the password, job state and stored username.

## Alternatives rejected

- **Clerk/Supabase**: hosted identity adds an external dependency and secrets
  the user explicitly did not want for this local stack.
- **Keep tenant plus user**: unused second ownership axis; the user asked to
  remove multi-tenancy.
- **Reuse `API_KEYS` as the production login**: keys are static shared secrets,
  not per-person passwords, and cannot be rotated per user.
- **Store passwords in `.env`**: no per-user management, no hashes, and rotation
  would require a restart.
- **JWT sessions/cookies**: more moving parts than needed for a single-host
  local deployment; Basic is sufficient behind TLS or localhost.
- **Passwords on the command line**: leaks into shell history and process
  listings; `getpass` is used instead.

## Consequences

- Operators must enable `BASIC_AUTH_ENABLED=true` and create at least one user
  before the UI can sign in.
- Basic credentials are re-sent on every request. Terminate TLS at a reverse
  proxy or bind the API to localhost, and add proxy-level rate limiting.
- `BASIC_AUTH_ENABLED`, OIDC and `API_KEYS` are mutually exclusive by priority;
  setting Basic disables OIDC and API keys for request auth.
- Successful Basic credentials are cached for 60 seconds, so a password change
  or user removal can take up to a minute to affect existing sessions.
- Existing databases created before this change have `jobs.tenant_id NOT NULL`.
  `deploy/small/migrations/0001_drop_tenant_id.sql` drops the column and old
  index while preserving rows. Fresh volumes skip the migration.
- Existing job payload JSON still contains `tenant_id`; `Job.from_dict` ignores
  unknown fields on read.
- Old idempotency keys include a tenant prefix and will not match the new key
  shape, so identical content may create a new job once after migration.
- Usernames use the existing identifier rules: letters, digits, `_` and `-`,
  up to 128 characters.
- No new dependency is added.

## Verification

- `python -m pytest -q`
- `python -m ruff check src tests`
- `docker compose -f deploy/small/docker-compose.yml config --quiet`
- `npm run build` in `frontend/`
- Manual: enable Basic, create a user, sign in, submit a job, confirm another
  user cannot list/get/cancel/download it, and confirm the Basic header is not
  present on the external B2 `PUT`.
