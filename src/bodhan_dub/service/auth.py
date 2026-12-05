"""Authentication providers behind the AuthProvider boundary.

OIDC uses RFC 7662 introspection instead of local JWT verification so no new
runtime crypto dependency is needed (ADR-0010). Basic auth verifies usernames
and PBKDF2 password hashes stored in Postgres. Credentials are never logged or
cached in raw form; only their SHA-256 digest is used as a cache key.
"""

from __future__ import annotations

import base64
import hashlib
import threading
import time
from dataclasses import dataclass
from typing import Any, Mapping

from .adapters import AuthContext, validate_identifier
from .config import ServiceConfig

__all__ = ["BasicAuthProvider", "OidcIntrospectionProvider"]


def _safe_claim(value: Any, fallback: str) -> str:
    text = str(value or "").strip()
    if not text:
        return fallback
    try:
        validate_identifier(text)
    except ValueError:
        return hashlib.sha256(text.encode("utf-8")).hexdigest()[:32]
    return text


@dataclass(frozen=True)
class _Cached:
    context: AuthContext | None
    expires_at: float


class BasicAuthProvider:
    """Validate HTTP Basic credentials against a Postgres-backed user store."""

    challenge = 'Basic realm="bodhan-dub"'

    def __init__(self, user_store: Any) -> None:
        self._users = user_store
        self._cache: dict[str, _Cached] = {}
        self._lock = threading.Lock()

    def authenticate(self, headers: Mapping[str, str]) -> AuthContext | None:
        raw = headers.get("authorization") or headers.get("Authorization") or ""
        parts = raw.split(" ", 1)
        if len(parts) != 2 or parts[0].lower() != "basic":
            return None
        encoded = parts[1].strip()
        if not encoded:
            return None

        key = hashlib.sha256(raw.encode("utf-8")).hexdigest()
        now = time.time()
        with self._lock:
            cached = self._cache.get(key)
            if cached is not None and cached.expires_at > now:
                return cached.context
            self._cache.pop(key, None)

        try:
            decoded = base64.b64decode(encoded, validate=True).decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            return None
        username, separator, password = decoded.partition(":")
        if not separator or not username:
            return None
        verify = getattr(self._users, "verify", None)
        if not callable(verify) or not verify(username, password):
            return None

        context = AuthContext(
            principal=username,
            user_id=username,
            scopes=frozenset({"jobs:read", "jobs:write"}),
        )
        with self._lock:
            self._cache[key] = _Cached(context, now + 60.0)
        return context


class OidcIntrospectionProvider:
    """Validate bearer tokens against an RFC 7662 introspection endpoint."""

    def __init__(self, config: ServiceConfig, *, session: Any = None) -> None:
        if not config.oidc_introspection_url:
            raise ValueError("oidc_introspection_url is required")
        self.config = config
        self.session = session
        self._cache: dict[str, _Cached] = {}
        self._lock = threading.Lock()

    def authenticate(self, headers: Mapping[str, str]) -> AuthContext | None:
        token = self._token(headers)
        if not token:
            return None
        key = hashlib.sha256(token.encode("utf-8")).hexdigest()
        now = time.time()
        with self._lock:
            cached = self._cache.get(key)
            if cached is not None:
                if cached.expires_at > now:
                    return cached.context
                self._cache.pop(key, None)
        context, ttl = self._introspect(token)
        with self._lock:
            self._cache[key] = _Cached(context, now + max(0.0, ttl))
        return context

    @staticmethod
    def _token(headers: Mapping[str, str]) -> str | None:
        raw = headers.get("authorization") or headers.get("Authorization") or ""
        parts = raw.split(" ", 1)
        if len(parts) != 2 or parts[0].lower() != "bearer":
            return None
        token = parts[1].strip()
        return token or None

    def _introspect(self, token: str) -> tuple[AuthContext | None, float]:
        client = self.session
        if client is None:
            import requests

            client = requests
        auth = None
        if self.config.oidc_client_id and self.config.oidc_client_secret:
            auth = (self.config.oidc_client_id, self.config.oidc_client_secret)
        try:
            response = client.post(
                self.config.oidc_introspection_url,
                data={"token": token, "token_type_hint": "access_token"},
                auth=auth,
                timeout=self.config.request_timeout_s,
                allow_redirects=False,
            )
            if not 200 <= getattr(response, "status_code", 0) < 300:
                return None, 5.0
            payload = response.json()
        except Exception:
            return None, 5.0
        if not isinstance(payload, dict) or payload.get("active") is not True:
            return None, 5.0

        now = time.time()
        exp = payload.get("exp")
        if exp is not None:
            try:
                if float(exp) <= now - self.config.oidc_clock_skew_s:
                    return None, 5.0
            except (TypeError, ValueError):
                return None, 5.0
        if self.config.oidc_audience and not _audience_matches(
            payload.get("aud"), self.config.oidc_audience
        ):
            return None, 5.0
        if self.config.oidc_issuer and str(payload.get("iss") or "") != self.config.oidc_issuer:
            return None, 5.0

        raw_scopes = payload.get("scope")
        scopes = frozenset(
            str(raw_scopes).split() if isinstance(raw_scopes, str)
            else [str(scope) for scope in raw_scopes or []]
        )
        if self.config.oidc_scopes_required and not set(
            self.config.oidc_scopes_required
        ).issubset(scopes):
            return None, 5.0

        subject = _safe_claim(payload.get(self.config.oidc_user_claim), "")
        if not subject:
            return None, 5.0
        ttl = self.config.oidc_cache_ttl_s
        if exp is not None:
            try:
                ttl = min(ttl, max(0.0, float(exp) - now - self.config.oidc_clock_skew_s))
            except (TypeError, ValueError):
                return None, 5.0
        context = AuthContext(principal=subject, user_id=subject, scopes=scopes)
        return context, ttl


def _audience_matches(claim: Any, expected: str) -> bool:
    if isinstance(claim, str):
        return claim == expected
    if isinstance(claim, (list, tuple, set)):
        return expected in {str(item) for item in claim}
    return False
