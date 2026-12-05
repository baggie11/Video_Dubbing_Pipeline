"""Offline tests for Postgres-backed HTTP Basic authentication."""

from __future__ import annotations

import base64
import sqlite3
from typing import Any

import pytest

from bodhan_dub.service.adapters import AuthContext
from bodhan_dub.service.auth import BasicAuthProvider
from bodhan_dub.service.config import ServiceConfig
from bodhan_dub.service.local import DevAuthProvider
from bodhan_dub.service.postgres import PostgresUserStore


class _FakeUsers:
    def __init__(self, passwords: dict[str, str]) -> None:
        self.passwords = passwords
        self.calls: list[tuple[str, str]] = []

    def verify(self, username: str, password: str) -> bool:
        self.calls.append((username, password))
        return self.passwords.get(username) == password


def _header(username: str, password: str) -> str:
    encoded = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
    return f"Basic {encoded}"


@pytest.fixture
def sqlite_factory(tmp_path: Any) -> Any:
    path = tmp_path / "auth.sqlite3"

    def factory() -> sqlite3.Connection:
        return sqlite3.connect(path, check_same_thread=False, timeout=5)

    return factory


def test_basic_provider_accepts_valid_credentials_and_sets_scopes() -> None:
    users = _FakeUsers({"alice": "correct horse"})
    auth = BasicAuthProvider(users)

    context = auth.authenticate({"authorization": _header("alice", "correct horse")})

    assert context is not None
    assert context.principal == "alice"
    assert context.user_id == "alice"
    assert context.scopes == frozenset({"jobs:read", "jobs:write"})
    assert users.calls == [("alice", "correct horse")]

    # A successful credential is cached briefly, so polling does not re-run
    # PBKDF2 on every request.
    cached = auth.authenticate({"authorization": _header("alice", "correct horse")})
    assert cached is not None
    assert users.calls == [("alice", "correct horse")]


def test_basic_provider_rejects_bad_or_missing_credentials() -> None:
    users = _FakeUsers({"alice": "correct horse"})
    auth = BasicAuthProvider(users)

    assert auth.authenticate({}) is None
    assert auth.authenticate({"authorization": "Bearer token"}) is None
    assert auth.authenticate({"authorization": "Basic not-base64!"}) is None
    assert auth.authenticate({"authorization": "Basic " + base64.b64encode(b"no-colon").decode()}) is None
    assert auth.authenticate({"authorization": _header("alice", "wrong")}) is None
    assert auth.authenticate({"authorization": _header("bob", "correct horse")}) is None
    assert auth.challenge == 'Basic realm="bodhan-dub"'


def test_config_parses_basic_auth_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BASIC_AUTH_ENABLED", "yes")
    assert ServiceConfig.from_env().basic_auth_enabled is True
    monkeypatch.setenv("BASIC_AUTH_ENABLED", "off")
    assert ServiceConfig.from_env().basic_auth_enabled is False


def test_dev_auth_accepts_basic_for_local_web_without_losing_bearer() -> None:
    auth = DevAuthProvider({"dev-key": AuthContext("alice")})

    context = auth.authenticate({"authorization": _header("alice", "dev-key")})
    assert context is not None
    assert context.user_id == "alice"
    assert auth.authenticate({"authorization": _header("bob", "dev-key")}) is None
    assert auth.authenticate({"authorization": _header("alice", "wrong")}) is None
    assert auth.authenticate({"authorization": "Bearer dev-key"}) == context
    assert auth.authenticate({"x-api-key": "dev-key"}) == context


def test_postgres_user_store_hashes_verifies_and_manages_users(
    sqlite_factory: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BODHAN_PBKDF2_ITERATIONS", "1000")
    store = PostgresUserStore(connection_factory=sqlite_factory, paramstyle="qmark")

    store.add_user("alice", "s3cret")
    assert store.verify("alice", "s3cret") is True
    assert store.verify("alice", "wrong") is False
    assert store.verify("bob", "s3cret") is False
    assert store.verify("bad name", "s3cret") is False

    with sqlite_factory() as conn:
        row = conn.execute(
            "SELECT password_hash FROM auth_users WHERE username = 'alice'"
        ).fetchone()
    assert row is not None
    encoded = str(row[0])
    assert encoded.startswith("pbkdf2_sha256$")
    assert "s3cret" not in encoded

    assert store.list_users() == ["alice"]
    with pytest.raises(sqlite3.IntegrityError):
        store.add_user("alice", "duplicate")

    store.set_password("alice", "new-password")
    assert store.verify("alice", "s3cret") is False
    assert store.verify("alice", "new-password") is True
    store.set_password("bob", "bob-password")
    assert store.list_users() == ["alice", "bob"]

    assert store.remove_user("alice") is True
    assert store.remove_user("alice") is False
    assert store.list_users() == ["bob"]
