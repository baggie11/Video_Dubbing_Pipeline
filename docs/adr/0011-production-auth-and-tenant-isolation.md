# ADR 0011 — Production authentication, scopes and tenant isolation

- **Status:** Superseded in part by ADR-0019
- **Date:** 2026-11-30
- **Dependencies:** no new Python dependencies

> Historical note: the OIDC/scopes guidance remains valid as an optional
> fallback, but tenant isolation was removed in ADR-0019. Jobs are now owned by
> `user_id = username` only.

## Context

The public web surface accepts uploads, creates jobs, exposes events and issues
signed download URLs. A static development key is not sufficient for a public
deployment, and a bearer token must not become a cross-tenant job identifier.

## Decision

1. Production authentication uses RFC 7662 token introspection through an
   `OIDC_INTROSPECTION_URL`, verified with the existing `requests` dependency.
   Local JWT verification is deliberately not implemented, avoiding a new
   cryptography dependency and avoiding algorithm-confusion risk.
2. Introspection responses are accepted only when `active`, `exp`, `aud`, `iss`
   and configured required scopes are valid. Clock skew is configurable.
   Tokens are cached by SHA-256 digest; raw bearer tokens are never logged or
   stored as cache keys.
3. API scopes are `jobs:write` for uploads, job creation and cancellation, and
   `jobs:read` for list, get, events and downloads. Missing scopes produce a
   `403`; missing or invalid credentials produce `401` with
   `WWW-Authenticate: Bearer`.
4. Tenant and user identifiers come from configured claims, are validated as
   identifiers, and are hashed when invalid. An empty scope set remains a
   development-key compatibility mode; any non-empty scope set is enforced.
5. Idempotency keys are scoped by `(tenant_id, user_id)` so one tenant cannot
   reuse another tenant's key. Job reads, events, cancellation and downloads
   are tenant-scoped and return `404` for cross-tenant identifiers.

## Consequences

- Deployments must configure the introspection endpoint, audience, issuer and
  required scopes before exposing the service publicly.
- Dev keys continue to work for local tests and the existing UI without a
  live identity provider.
- Fail-closed validation means a misconfigured introspection provider stops new
  authenticated work rather than silently downgrading to dev auth.
