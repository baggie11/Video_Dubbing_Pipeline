"""Postgres-backed job store and admission limiter for the small deployment.

The SQL uses ``?`` placeholders internally and rewrites them to psycopg's
``%s`` style. This lets the conformance tests run against SQLite without
requiring a live Postgres instance. psycopg is imported lazily so the default
CLI/test path keeps working when service dependencies are not installed.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import threading
import time
import uuid
from contextlib import closing, contextmanager
from typing import Any, Callable

from .adapters import validate_identifier
from .models import Job, JobEvent, JobStatus, InvalidTransitionError, can_transition

__all__ = [
    "PostgresJobStore",
    "PostgresRateLimiter",
    "PostgresTaskClock",
    "PostgresUserStore",
]


def _require_psycopg() -> Any:
    try:
        import psycopg
    except ImportError as exc:  # pragma: no cover - environment dependent
        raise RuntimeError(
            "psycopg[binary] is required for the Postgres service adapters; "
            "install the service dependencies from requirements.txt"
        ) from exc
    return psycopg


def _encode(value: dict[str, Any]) -> str:
    return json.dumps(value, sort_keys=True, default=str)


def _decode(value: str | bytes | None) -> dict[str, Any]:
    if not value:
        return {}
    result = json.loads(value)
    return result if isinstance(result, dict) else {}


@contextmanager
def _cursor(conn: Any) -> Any:
    cur = conn.cursor()
    try:
        yield cur
    finally:
        cur.close()


class _SqlAdapter:
    SCHEMA: tuple[str, ...] = ()

    def __init__(
        self,
        dsn: str | None = None,
        *,
        connection_factory: Callable[[], Any] | None = None,
        paramstyle: str = "format",
    ) -> None:
        self.dsn = str(dsn or os.environ.get("POSTGRES_DSN") or "")
        self.paramstyle = "qmark" if paramstyle == "qmark" else "format"
        self._connect = connection_factory or self._open
        self._lock = threading.Lock()
        self._schema_ready = False

    def _open(self) -> Any:
        if not self.dsn:
            raise RuntimeError("POSTGRES_DSN is required for Postgres adapters")
        return _require_psycopg().connect(self.dsn)

    def _sql(self, statement: str) -> str:
        return statement.replace("?", "%s") if self.paramstyle == "format" else statement

    def _ensure_schema(self) -> None:
        if self._schema_ready:
            return
        with self._lock:
            if self._schema_ready:
                return
            with closing(self._connect()) as conn:
                with conn:
                    with _cursor(conn) as cur:
                        for statement in self.SCHEMA:
                            cur.execute(self._sql(statement))
            self._schema_ready = True

    def _transaction(self, work: Callable[[Any], Any]) -> Any:
        self._ensure_schema()
        with closing(self._connect()) as conn:
            with conn:
                with _cursor(conn) as cur:
                    return work(cur)


class PostgresJobStore(_SqlAdapter):
    """Durable job records, events, and idempotency claims in Postgres."""

    SCHEMA = (
        """
        CREATE TABLE IF NOT EXISTS jobs (
            id TEXT PRIMARY KEY,
            user_id TEXT NOT NULL,
            status TEXT NOT NULL,
            stage TEXT NOT NULL,
            progress REAL NOT NULL,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            payload TEXT NOT NULL
        )
        """,
        """
        CREATE INDEX IF NOT EXISTS jobs_user_created_idx
            ON jobs (user_id, created_at, id)
        """,
        """
        CREATE TABLE IF NOT EXISTS job_events (
            id TEXT PRIMARY KEY,
            job_id TEXT NOT NULL,
            type TEXT NOT NULL,
            stage TEXT NOT NULL,
            timestamp REAL NOT NULL,
            payload TEXT NOT NULL
        )
        """,
        """
        CREATE INDEX IF NOT EXISTS job_events_job_idx
            ON job_events (job_id, timestamp, id)
        """,
        """
        CREATE TABLE IF NOT EXISTS idempotency (
            digest TEXT PRIMARY KEY,
            scope TEXT NOT NULL,
            key TEXT NOT NULL,
            job_id TEXT NOT NULL
        )
        """,
    )

    def _insert_event(self, cur: Any, event: JobEvent) -> None:
        cur.execute(
            self._sql(
                "INSERT INTO job_events "
                "(id, job_id, type, stage, timestamp, payload) "
                "VALUES (?, ?, ?, ?, ?, ?)"
            ),
            (
                event.id,
                event.job_id,
                event.type,
                event.stage,
                event.timestamp,
                _encode(event.to_dict()),
            ),
        )

    @staticmethod
    def _idempotency_digest(scope: str, key: str) -> str:
        return hashlib.sha256(f"{scope}\x00{key}".encode("utf-8")).hexdigest()

    def create(self, job: Job) -> Job:
        def work(cur: Any) -> Job:
            now = time.time()
            if not job.created_at:
                job.created_at = now
            job.updated_at = now
            cur.execute(
                self._sql(
                    "INSERT INTO jobs "
                    "(id, user_id, status, stage, progress, "
                    "created_at, updated_at, payload) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT (id) DO UPDATE SET "
                    "user_id=excluded.user_id, status=excluded.status, "
                    "stage=excluded.stage, progress=excluded.progress, "
                    "updated_at=excluded.updated_at, payload=excluded.payload"
                ),
                (
                    job.id,
                    job.user_id,
                    job.status.value,
                    job.stage,
                    job.progress,
                    job.created_at,
                    job.updated_at,
                    _encode(job.to_dict()),
                ),
            )
            self._insert_event(cur, JobEvent(
                job_id=job.id, type="created", message="job created", stage=job.stage,
            ))
            return job

        return self._transaction(work)

    def get(self, job_id: str) -> Job | None:
        try:
            validate_identifier(job_id, "job id")
        except ValueError:
            return None

        def work(cur: Any) -> Job | None:
            row = cur.execute(
                self._sql("SELECT payload FROM jobs WHERE id = ?"), (job_id,)
            ).fetchone()
            return Job.from_dict(_decode(row[0])) if row else None

        return self._transaction(work)

    def update(self, job: Job) -> Job:
        def work(cur: Any) -> Job:
            job.updated_at = time.time()
            cur.execute(
                self._sql(
                    "UPDATE jobs SET user_id=?, status=?, stage=?, "
                    "progress=?, updated_at=?, payload=? WHERE id=?"
                ),
                (
                    job.user_id,
                    job.status.value,
                    job.stage,
                    job.progress,
                    job.updated_at,
                    _encode(job.to_dict()),
                    job.id,
                ),
            )
            if not cur.rowcount:
                raise KeyError(job.id)
            return job

        return self._transaction(work)

    def transition(
        self,
        job_id: str,
        status: Any,
        *,
        error: str | None = None,
        stage: str | None = None,
        progress: float | None = None,
    ) -> Job:
        validate_identifier(job_id, "job id")
        target = status if isinstance(status, JobStatus) else JobStatus(str(status))
        # SQLite does not understand FOR UPDATE; Postgres serializes concurrent
        # transitions on the row so two workers cannot apply the same change.
        lock = "" if self.paramstyle == "qmark" else " FOR UPDATE"

        def work(cur: Any) -> Job:
            row = cur.execute(
                self._sql(f"SELECT payload FROM jobs WHERE id = ?{lock}"), (job_id,)
            ).fetchone()
            if not row:
                raise KeyError(job_id)
            job = Job.from_dict(_decode(row[0]))
            if job.status != target and not can_transition(job.status, target):
                raise InvalidTransitionError(job.status, target)
            job.status = target
            if error is not None:
                job.error = error
            if stage is not None:
                job.stage = stage
            if progress is not None:
                job.progress = float(progress)
            job.updated_at = time.time()
            cur.execute(
                self._sql(
                    "UPDATE jobs SET status=?, stage=?, progress=?, updated_at=?, "
                    "payload=? WHERE id=?"
                ),
                (
                    job.status.value,
                    job.stage,
                    job.progress,
                    job.updated_at,
                    _encode(job.to_dict()),
                    job.id,
                ),
            )
            self._insert_event(cur, JobEvent(
                job_id=job.id,
                type="transitioned",
                message=job.status.value,
                stage=job.stage,
                data={"status": job.status.value, "progress": job.progress},
            ))
            return job

        return self._transaction(work)

    def list(
        self,
        cursor: str | None = None,
        limit: int = 50,
        *,
        user_id: str | None = None,
    ) -> tuple[list[Job], str | None]:
        statement = "SELECT payload FROM jobs WHERE 1=1"
        params: list[Any] = []
        if user_id is not None:
            statement += " AND user_id = ?"
            params.append(user_id)
        statement += " ORDER BY created_at ASC, id ASC"

        def work(cur: Any) -> tuple[list[Job], str | None]:
            jobs = [
                Job.from_dict(_decode(row[0]))
                for row in cur.execute(self._sql(statement), tuple(params)).fetchall()
            ]
            if cursor:
                start = next(
                    (index + 1 for index, job in enumerate(jobs) if job.id == cursor), None
                )
                if start is None:
                    return [], None
                jobs = jobs[start:]
            page_size = max(1, min(100, int(limit)))
            page = jobs[:page_size]
            next_cursor = page[-1].id if len(jobs) > page_size else None
            return page, next_cursor

        return self._transaction(work)

    def append_event(self, event: JobEvent) -> JobEvent:
        validate_identifier(event.job_id, "job id")
        if not event.id:
            event.id = uuid.uuid4().hex
        if not event.timestamp:
            event.timestamp = time.time()

        def work(cur: Any) -> JobEvent:
            self._insert_event(cur, event)
            return event

        return self._transaction(work)

    def events(self, job_id: str) -> list[JobEvent]:
        try:
            validate_identifier(job_id, "job id")
        except ValueError:
            return []

        def work(cur: Any) -> list[JobEvent]:
            rows = cur.execute(
                self._sql(
                    "SELECT payload FROM job_events WHERE job_id = ? "
                    "ORDER BY timestamp ASC, id ASC"
                ),
                (job_id,),
            ).fetchall()
            return [JobEvent.from_dict(_decode(row[0])) for row in rows]

        return self._transaction(work)

    def claim_idempotent(self, scope: str, key: str, job_id: str) -> str:
        digest = self._idempotency_digest(scope, key)
        validate_identifier(job_id, "job id")

        def work(cur: Any) -> str:
            cur.execute(
                self._sql(
                    "INSERT INTO idempotency (digest, scope, key, job_id) "
                    "VALUES (?, ?, ?, ?) ON CONFLICT (digest) DO NOTHING"
                ),
                (digest, scope, key, job_id),
            )
            row = cur.execute(
                self._sql("SELECT job_id FROM idempotency WHERE digest = ?"), (digest,)
            ).fetchone()
            return str(row[0]) if row else job_id

        return self._transaction(work)


class PostgresUserStore(_SqlAdapter):
    """Username/password users stored in Postgres for Basic auth."""

    SCHEMA = (
        """
        CREATE TABLE IF NOT EXISTS auth_users (
            username TEXT PRIMARY KEY,
            password_hash TEXT NOT NULL,
            created_at REAL NOT NULL
        )
        """,
    )

    def _iterations(self) -> int:
        try:
            return max(1, int(os.environ.get("BODHAN_PBKDF2_ITERATIONS", "600000")))
        except ValueError:
            return 600000

    @staticmethod
    def _hash_password(password: str, iterations: int) -> str:
        salt = secrets.token_hex(16)
        digest = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), salt.encode("utf-8"), iterations
        )
        return f"pbkdf2_sha256${iterations}${salt}${digest.hex()}"

    @staticmethod
    def _verify_password(password: str, encoded: str) -> bool:
        parts = encoded.split("$", 3)
        if len(parts) != 4 or parts[0] != "pbkdf2_sha256":
            return False
        try:
            iterations = int(parts[1])
            expected = bytes.fromhex(parts[3])
        except (TypeError, ValueError):
            return False
        if iterations < 1 or iterations > 10_000_000:
            return False
        salt = parts[2]
        actual = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), salt.encode("utf-8"), iterations
        )
        return hmac.compare_digest(actual, expected)

    def set_password(self, username: str, password: str) -> None:
        """Create the user or replace the stored password hash."""
        validate_identifier(username, "username")
        if not password:
            raise ValueError("password is required")

        def work(cur: Any) -> None:
            cur.execute(
                self._sql(
                    "INSERT INTO auth_users (username, password_hash, created_at) VALUES (?, ?, ?) "
                    "ON CONFLICT (username) DO UPDATE SET "
                    "password_hash=excluded.password_hash, created_at=excluded.created_at"
                ),
                (username, self._hash_password(password, self._iterations()), time.time()),
            )

        self._transaction(work)

    def add_user(self, username: str, password: str) -> None:
        validate_identifier(username, "username")
        if not password:
            raise ValueError("password is required")

        def work(cur: Any) -> None:
            cur.execute(
                self._sql(
                    "INSERT INTO auth_users (username, password_hash, created_at) VALUES (?, ?, ?)"
                ),
                (username, self._hash_password(password, self._iterations()), time.time()),
            )

        self._transaction(work)

    def verify(self, username: str, password: str) -> bool:
        try:
            validate_identifier(username, "username")
        except ValueError:
            return False

        def work(cur: Any) -> bool:
            row = cur.execute(
                self._sql("SELECT password_hash FROM auth_users WHERE username = ?"), (username,)
            ).fetchone()
            if not row:
                return False
            return self._verify_password(password, str(row[0]))

        return bool(self._transaction(work))

    def remove_user(self, username: str) -> bool:
        try:
            validate_identifier(username, "username")
        except ValueError:
            return False

        def work(cur: Any) -> bool:
            cur.execute(self._sql("DELETE FROM auth_users WHERE username = ?"), (username,))
            return cur.rowcount > 0

        return bool(self._transaction(work))

    def list_users(self) -> list[str]:
        def work(cur: Any) -> list[str]:
            rows = cur.execute(
                self._sql("SELECT username FROM auth_users ORDER BY username")
            ).fetchall()
            return [str(row[0]) for row in rows]

        return self._transaction(work)


class PostgresRateLimiter(_SqlAdapter):
    """Shared fixed-capacity/token-bucket limiter backed by Postgres."""

    SCHEMA = (
        """
        CREATE TABLE IF NOT EXISTS rate_limits (
            principal TEXT PRIMARY KEY,
            window_start REAL NOT NULL,
            tokens REAL NOT NULL
        )
        """,
    )

    def __init__(
        self,
        dsn: str | None = None,
        *,
        capacity: int = 30,
        refill_per_s: float = 2.0,
        daily_quota: int | None = None,
        connection_factory: Callable[[], Any] | None = None,
        paramstyle: str = "format",
    ) -> None:
        super().__init__(
            dsn, connection_factory=connection_factory, paramstyle=paramstyle
        )
        self.capacity = max(1.0, float(capacity))
        self.refill_per_s = max(0.0, float(refill_per_s))
        self.daily_quota = daily_quota

    def _read(self, cur: Any, principal: str, now: float) -> tuple[float, float]:
        row = cur.execute(
            self._sql(
                "SELECT window_start, tokens FROM rate_limits WHERE principal = ?"
            ),
            (principal,),
        ).fetchone()
        if not row:
            return now, self.capacity
        start = float(row[0])
        tokens = float(row[1])
        elapsed = max(0.0, now - start)
        return start, min(self.capacity, tokens + elapsed * self.refill_per_s)

    def _write(self, cur: Any, principal: str, now: float, tokens: float) -> None:
        cur.execute(
            self._sql(
                "INSERT INTO rate_limits (principal, window_start, tokens) "
                "VALUES (?, ?, ?) ON CONFLICT (principal) DO UPDATE SET "
                "window_start=excluded.window_start, tokens=excluded.tokens"
            ),
            (principal, now, tokens),
        )

    def allow(self, principal: str, *, cost: int = 1) -> bool:
        amount = max(1, int(cost))

        def work(cur: Any) -> bool:
            now = time.time()
            _, tokens = self._read(cur, principal, now)
            allowed = tokens + 1e-9 >= amount
            self._write(cur, principal, now, tokens - amount if allowed else tokens)
            return allowed

        return bool(self._transaction(work))

    def retry_after(self, principal: str) -> float:
        if self.refill_per_s <= 0:
            return 3600.0

        def work(cur: Any) -> float:
            _, tokens = self._read(cur, principal, time.time())
            return round(max(0.0, 1.0 - tokens) / self.refill_per_s, 3)

        return float(self._transaction(work))


class PostgresTaskClock(_SqlAdapter):
    """Durable enqueue timestamps used for published queue-age statistics."""

    SCHEMA = (
        """
        CREATE TABLE IF NOT EXISTS task_clock (
            task_id TEXT PRIMARY KEY,
            profile TEXT NOT NULL,
            enqueued_at REAL NOT NULL
        )
        """,
        """
        CREATE INDEX IF NOT EXISTS task_clock_profile_idx
            ON task_clock (profile, enqueued_at)
        """,
    )

    def put(self, task_id: str, profile: str, enqueued_at: float) -> None:
        def work(cur: Any) -> None:
            cur.execute(
                self._sql(
                    "INSERT INTO task_clock (task_id, profile, enqueued_at) "
                    "VALUES (?, ?, ?) ON CONFLICT (task_id) DO UPDATE SET "
                    "profile=excluded.profile, enqueued_at=excluded.enqueued_at"
                ),
                (task_id, profile, float(enqueued_at)),
            )
            return None

        self._transaction(work)

    def remove(self, task_id: str) -> None:
        def work(cur: Any) -> None:
            cur.execute(
                self._sql("DELETE FROM task_clock WHERE task_id = ?"), (task_id,)
            )
            return None

        self._transaction(work)

    def oldest(self, profiles: tuple[str, ...]) -> float:
        if not profiles:
            return 0.0
        marks = ",".join("?" for _ in profiles)
        statement = (
            f"SELECT MIN(enqueued_at) FROM task_clock WHERE profile IN ({marks})"
        )

        def work(cur: Any) -> float:
            row = cur.execute(self._sql(statement), tuple(profiles)).fetchone()
            if not row or row[0] is None:
                return 0.0
            return max(0.0, time.time() - float(row[0]))

        return float(self._transaction(work))
