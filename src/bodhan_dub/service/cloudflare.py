"""Cloudflare adapter over a documented Worker HTTP shim.

All calls use ``requests`` with a bearer token supplied by the caller. There is
no provider SDK and no local SigV4 signing.

Shim contract (all paths are relative to ``CF_SHIM_URL``)::

    GET  /healthz
    POST /objects/presign/upload     {"key","expires_in","content_type"}
    POST /objects/presign/download   {"key","expires_in"}
    GET  /objects/{key}/head         -> {"exists","size","etag"}
    GET  /objects/{key}/peek?n=64    -> {"prefix_b64"}
    PUT  /objects/{key}              raw bytes (atomic replace in the shim)
    GET  /objects/{key}              raw bytes
    DELETE /objects/{key}
    GET  /jobs?cursor&limit&tenant_id&user_id
    POST /jobs                       job JSON
    GET  /jobs/{id}
    PATCH /jobs/{id}                 partial job JSON
    POST /jobs/{id}/transition       {"status","stage","progress","error"}
    GET  /jobs/{id}/events
    POST /jobs/{id}/events           event JSON
    POST /idempotency/claim          {"scope","key","job_id"} -> {"job_id"}
    POST /queue/enqueue              task JSON
    POST /queue/receive              {"profile","limit","lease_s"} -> {"tasks": [...]}
    POST /queue/{id}/ack             {"id","profile"}
    POST /queue/{id}/nack            {"id","profile","error"}
    POST /queue/{id}/to_dlq          {"id","profile","error"}
    GET  /queue/stats?profile=       QueueStats JSON
    GET  /secrets?                   {"names": [...]}
    GET  /secrets/{name}             {"name","value"}
    PUT  /secrets/{name}             {"value"}
    DELETE /secrets/{name}

Every request is authenticated with ``Authorization: Bearer <token>`` and has
an explicit timeout. Non-2xx responses raise :class:`CloudflareShimError`
without echoing headers or bodies (which could contain credentials).
"""

from __future__ import annotations

import base64
from typing import Any
from urllib.parse import quote

import requests

from .adapters import validate_identifier, validate_object_key
from .models import Job, JobEvent, QueueStats, Task

__all__ = [
    "CloudflareJobStore",
    "CloudflareObjectStore",
    "CloudflareQueue",
    "CloudflareSecrets",
    "CloudflareShimError",
]


class CloudflareShimError(RuntimeError):
    """A clear, credential-free error for shim transport/HTTP failures."""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        self.status = status
        super().__init__(message)


class _ShimClient:
    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        timeout: float = 10.0,
        session: Any = None,
    ) -> None:
        self.base_url = str(base_url).rstrip("/")
        self.timeout = float(timeout)
        if not self.base_url:
            raise ValueError("CF_SHIM_URL is required for the Cloudflare adapter")
        self._token = str(token or "")
        self._session = session if session is not None else requests

    def __repr__(self) -> str:
        return f"{type(self).__name__}(base_url={self.base_url!r}, token=***)"

    def _request(
        self,
        method: str,
        path: str,
        *,
        payload: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        data: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> requests.Response:
        url = f"{self.base_url}{path}"
        request_headers = {
            "Authorization": f"Bearer {self._token}",
            "Accept": "application/json",
        }
        if headers:
            request_headers.update(headers)
        try:
            response = self._session.request(
                method,
                url,
                json=payload,
                params=params,
                data=data,
                headers=request_headers,
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise CloudflareShimError(
                f"CF shim {method} {path} transport error: {type(exc).__name__}"
            ) from exc
        if not 200 <= response.status_code < 300:
            raise CloudflareShimError(
                f"CF shim {method} {path} failed with HTTP {response.status_code}",
                status=response.status_code,
            )
        return response

    def _json(
        self,
        method: str,
        path: str,
        *,
        payload: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        try:
            result = self._request(method, path, payload=payload, params=params).json()
        except ValueError as exc:
            raise CloudflareShimError(f"CF shim {method} {path} returned invalid JSON") from exc
        if not isinstance(result, dict):
            raise CloudflareShimError(f"CF shim {method} {path} returned a non-object JSON body")
        return result


def _object_path(key: str) -> str:
    return f"/objects/{quote(validate_object_key(key), safe='')}"


class CloudflareObjectStore(_ShimClient):
    """Object storage delegated entirely to the Worker shim."""

    def presigned_upload(
        self, key: str, *, expires_in: int = 900, content_type: str | None = None
    ) -> dict[str, Any]:
        validate_object_key(key)
        result = self._json("POST", "/objects/presign/upload", payload={
            "key": key, "expires_in": int(expires_in), "content_type": content_type,
        })
        result.setdefault("method", "PUT")
        result.setdefault("headers", {})
        result["key"] = key
        result["expires_in"] = int(expires_in)
        return result

    def presigned_download(self, key: str, *, expires_in: int = 300) -> dict[str, Any]:
        validate_object_key(key)
        result = self._json("POST", "/objects/presign/download", payload={
            "key": key, "expires_in": int(expires_in),
        })
        result.setdefault("method", "GET")
        result.setdefault("headers", {})
        result["key"] = key
        result["expires_in"] = int(expires_in)
        return result

    def put(self, key: str, data: bytes, *, content_type: str | None = None) -> None:
        headers = {"Content-Type": content_type} if content_type else None
        self._request("PUT", _object_path(key), data=bytes(data), headers=headers)

    def get(self, key: str) -> bytes:
        return self._request("GET", _object_path(key)).content

    def delete(self, key: str) -> None:
        self._request("DELETE", _object_path(key))

    def head(self, key: str) -> dict[str, Any]:
        path = f"{_object_path(key)}/head"
        try:
            result = self._json("GET", path)
        except CloudflareShimError as exc:
            if exc.status == 404:
                return {"exists": False, "size": 0, "etag": ""}
            raise
        return {
            "exists": bool(result.get("exists", True)),
            "size": int(result.get("size", 0) or 0),
            "etag": str(result.get("etag", "") or ""),
        }

    def peek(self, key: str, *, n: int = 64) -> bytes:
        path = f"{_object_path(key)}/peek?n={max(1, int(n))}"
        result = self._json("GET", path)
        try:
            return base64.b64decode(str(result["prefix_b64"]))
        except (KeyError, ValueError) as exc:
            raise CloudflareShimError("invalid peek response from shim") from exc


class CloudflareJobStore(_ShimClient):
    """Job records and events backed by the Worker/Durable Object shim."""

    def create(self, job: Job) -> Job:
        return Job.from_dict(self._json("POST", "/jobs", payload=job.to_dict()))

    def get(self, job_id: str) -> Job | None:
        job_id = validate_identifier(job_id, "job id")
        try:
            result = self._json("GET", f"/jobs/{quote(job_id, safe='')}")
        except CloudflareShimError as exc:
            if exc.status == 404:
                return None
            raise
        return Job.from_dict(result)

    def update(self, job: Job) -> Job:
        result = self._json("PATCH", f"/jobs/{quote(job.id, safe='')}", payload=job.to_dict())
        return Job.from_dict(result)

    def transition(
        self,
        job_id: str,
        status: Any,
        *,
        error: str | None = None,
        stage: str | None = None,
        progress: float | None = None,
    ) -> Job:
        value = status.value if hasattr(status, "value") else str(status)
        result = self._json("POST", f"/jobs/{quote(job_id, safe='')}/transition", payload={
            "status": value, "error": error, "stage": stage, "progress": progress,
        })
        return Job.from_dict(result)

    def list(
        self,
        cursor: str | None = None,
        limit: int = 50,
        *,
        tenant_id: str | None = None,
        user_id: str | None = None,
    ) -> tuple[list[Job], str | None]:
        params: dict[str, Any] = {"limit": limit}
        if cursor:
            params["cursor"] = cursor
        if tenant_id is not None:
            params["tenant_id"] = tenant_id
        if user_id is not None:
            params["user_id"] = user_id
        result = self._json("GET", "/jobs", params=params)
        jobs = [Job.from_dict(item) for item in result.get("jobs", [])]
        return jobs, result.get("next_cursor")

    def append_event(self, event: JobEvent) -> JobEvent:
        result = self._json(
            "POST", f"/jobs/{quote(event.job_id, safe='')}/events", payload=event.to_dict()
        )
        return JobEvent.from_dict(result)

    def events(self, job_id: str) -> list[JobEvent]:
        result = self._json("GET", f"/jobs/{quote(job_id, safe='')}/events")
        return [JobEvent.from_dict(item) for item in result.get("events", [])]

    def claim_idempotent(self, scope: str, key: str, job_id: str) -> str:
        result = self._json("POST", "/idempotency/claim", payload={
            "scope": scope, "key": key, "job_id": job_id,
        })
        return str(result.get("job_id", job_id))


class CloudflareQueue(_ShimClient):
    """Queue operations delegated to the Worker shim."""

    def enqueue(self, task: Task) -> Task:
        return Task.from_dict(self._json("POST", "/queue/enqueue", payload=task.to_dict()))

    def receive(
        self, profile: str, *, limit: int = 1, lease_s: float = 30.0
    ) -> list[Task]:
        result = self._json("POST", "/queue/receive", payload={
            "profile": profile, "limit": limit, "lease_s": lease_s,
        })
        return [Task.from_dict(item) for item in result.get("tasks", [])]

    def ack(self, task: Task) -> None:
        self._json("POST", f"/queue/{quote(task.id, safe='')}/ack", payload={
            "id": task.id, "profile": task.profile,
        })

    def nack(self, task: Task, *, error: str | None = None) -> None:
        self._json("POST", f"/queue/{quote(task.id, safe='')}/nack", payload={
            "id": task.id, "profile": task.profile, "error": error,
        })

    def to_dlq(self, task: Task, *, error: str | None = None) -> None:
        self._json("POST", f"/queue/{quote(task.id, safe='')}/to_dlq", payload={
            "id": task.id, "profile": task.profile, "error": error,
        })

    def _stats(self, profile: str | None = None) -> QueueStats:
        params = {"profile": profile} if profile else None
        return QueueStats.from_dict(self._json("GET", "/queue/stats", params=params))

    def depth(self, profile: str | None = None) -> int:
        return self._stats(profile).depth

    def oldest_age(self, profile: str | None = None) -> float:
        return self._stats(profile).oldest_age_s

    def dlq_depth(self) -> int:
        return self._stats().dlq_depth

    def stats(self) -> QueueStats:
        return self._stats()


class CloudflareSecrets(_ShimClient):
    """Secret CRUD through the shim's encrypted KV endpoints.

    Secret values are sent only in request bodies/responses and are never
    included in log messages or exception text.
    """

    def list_names(self) -> list[str]:
        return [str(name) for name in self._json("GET", "/secrets").get("names", [])]

    def get(self, name: str) -> str:
        name = validate_identifier(name, "secret name")
        return str(self._json("GET", f"/secrets/{quote(name, safe='')}").get("value", ""))

    def put(self, name: str, value: str) -> None:
        name = validate_identifier(name, "secret name")
        self._json("PUT", f"/secrets/{quote(name, safe='')}", payload={"value": value})

    def delete(self, name: str) -> None:
        name = validate_identifier(name, "secret name")
        self._json("DELETE", f"/secrets/{quote(name, safe='')}")
