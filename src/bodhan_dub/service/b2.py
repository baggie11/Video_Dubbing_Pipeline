"""Direct Backblaze B2 object storage via the S3-compatible API.

This adapter implements the shared ``ObjectStore`` boundary without a Worker
shim. Backblaze documents the S3 endpoint as
``https://s3.<region>.backblazeb2.com`` and maps B2 application key IDs to S3
access key IDs and application keys to S3 secret access keys. ``boto3`` is
imported lazily so the default CLI and test paths do not need the SDK installed.
"""

from __future__ import annotations

import time
from typing import Any

from .adapters import validate_object_key

__all__ = ["B2ObjectStore", "B2StorageError"]


_MAX_PRESIGN_S = 7 * 24 * 3600
_MISSING = object()


class B2StorageError(RuntimeError):
    """Raised when a direct Backblaze B2 operation cannot be completed."""


def _response_map(exc: Exception) -> dict[str, Any]:
    response = getattr(exc, "response", None)
    return response if isinstance(response, dict) else {}


def _error_code(exc: Exception) -> str:
    error = _response_map(exc).get("Error")
    if isinstance(error, dict):
        return str(error.get("Code", "") or "")
    return str(error or "")


def _status_code(exc: Exception) -> int | None:
    metadata = _response_map(exc).get("ResponseMetadata")
    if not isinstance(metadata, dict):
        return None
    try:
        return int(metadata.get("HTTPStatusCode"))
    except (TypeError, ValueError):
        return None


def _is_not_found(exc: Exception) -> bool:
    code = _error_code(exc).lower()
    return _status_code(exc) == 404 or code in {"404", "nosuchkey", "notfound"}


def _error_detail(exc: Exception) -> str:
    status = _status_code(exc)
    code = _error_code(exc)
    parts = [part for part in (f"status={status}" if status else "", f"code={code}" if code else "") if part]
    return f" ({', '.join(parts)})" if parts else ""


def _make_client(
    *,
    region: str,
    key_id: str,
    application_key: str,
    endpoint_url: str,
) -> Any:
    try:
        import boto3
        from botocore.config import Config
    except ImportError as exc:  # pragma: no cover - exercised via real SDK installs
        raise B2StorageError(
            "boto3 is required for Backblaze B2 storage; install requirements.txt"
        ) from exc

    endpoint = endpoint_url.strip().rstrip("/") or f"https://s3.{region}.backblazeb2.com"
    return boto3.client(
        "s3",
        endpoint_url=endpoint,
        region_name=region,
        aws_access_key_id=key_id,
        aws_secret_access_key=application_key,
        config=Config(
            signature_version="s3v4",
            s3={"addressing_style": "path"},
        ),
    )


def _read_body(body: Any) -> bytes:
    if body is None:
        return b""
    try:
        data = body.read()
    finally:
        close = getattr(body, "close", None)
        if callable(close):
            close()
    return data if isinstance(data, bytes) else bytes(data)


class B2ObjectStore:
    """Backblaze B2-backed object storage using the S3-compatible API.

    The constructor accepts an injected ``client`` for offline tests. When no
    client is supplied, credentials are read from the explicit keyword
    arguments and ``boto3`` is imported on first use.
    """

    def __init__(
        self,
        *,
        b2_region: str = "",
        b2_key_id: str = "",
        b2_application_key: str = "",
        b2_bucket_name: str = "",
        b2_endpoint_url: str = "",
        client: Any | None = None,
    ) -> None:
        bucket = str(b2_bucket_name).strip()
        if not bucket:
            raise ValueError("B2_BUCKET_NAME is required for Backblaze B2 storage")
        self._bucket = bucket

        if client is not None:
            self._client = client
            return

        region = str(b2_region).strip()
        endpoint_url = str(b2_endpoint_url).strip()
        key_id = str(b2_key_id).strip()
        application_key = str(b2_application_key).strip()
        if not region:
            raise ValueError("B2_REGION is required for Backblaze B2 storage")
        if not key_id or not application_key:
            raise ValueError(
                "B2_KEY_ID and B2_APPLICATION_KEY are required for Backblaze B2 storage"
            )
        self._client = _make_client(
            region=region,
            key_id=key_id,
            application_key=application_key,
            endpoint_url=endpoint_url,
        )

    def _operation(
        self, name: str, params: dict[str, Any], *, missing: Any = _MISSING
    ) -> Any:
        try:
            return getattr(self._client, name)(**params)
        except Exception as exc:
            if missing is not _MISSING and _is_not_found(exc):
                return missing
            raise B2StorageError(f"B2 {name} failed{_error_detail(exc)}") from exc

    def _presign(
        self, name: str, params: dict[str, Any], *, expires_in: int, method: str
    ) -> str:
        try:
            return str(
                self._client.generate_presigned_url(
                    name, Params=params, ExpiresIn=expires_in, HttpMethod=method
                )
            )
        except Exception as exc:
            raise B2StorageError(f"B2 presigned {method} failed{_error_detail(exc)}") from exc

    def presigned_upload(
        self, key: str, *, expires_in: int = 900, content_type: str | None = None
    ) -> dict[str, Any]:
        validate_object_key(key)
        ttl = max(30, min(int(expires_in), _MAX_PRESIGN_S))
        params: dict[str, Any] = {"Bucket": self._bucket, "Key": key}
        headers: dict[str, str] = {}
        if content_type:
            params["ContentType"] = str(content_type)
            headers["Content-Type"] = str(content_type)
        url = self._presign("put_object", params, expires_in=ttl, method="PUT")
        return {
            "key": key,
            "url": url,
            "method": "PUT",
            "headers": headers,
            "expires_in": ttl,
            "expires_at": round(time.time() + ttl, 3),
        }

    def presigned_download(self, key: str, *, expires_in: int = 300) -> dict[str, Any]:
        validate_object_key(key)
        ttl = max(30, min(int(expires_in), _MAX_PRESIGN_S))
        url = self._presign(
            "get_object",
            {"Bucket": self._bucket, "Key": key},
            expires_in=ttl,
            method="GET",
        )
        return {
            "key": key,
            "url": url,
            "method": "GET",
            "headers": {},
            "expires_in": ttl,
            "expires_at": round(time.time() + ttl, 3),
        }

    def put(self, key: str, data: bytes, *, content_type: str | None = None) -> None:
        validate_object_key(key)
        params: dict[str, Any] = {"Bucket": self._bucket, "Key": key, "Body": bytes(data)}
        if content_type:
            params["ContentType"] = str(content_type)
        self._operation("put_object", params)

    def get(self, key: str) -> bytes:
        validate_object_key(key)
        result = self._operation(
            "get_object", {"Bucket": self._bucket, "Key": key}, missing=None
        )
        if result is None:
            raise KeyError(key)
        return _read_body(result.get("Body"))

    def delete(self, key: str) -> None:
        validate_object_key(key)
        self._operation("delete_object", {"Bucket": self._bucket, "Key": key})

    def head(self, key: str) -> dict[str, Any]:
        validate_object_key(key)
        result = self._operation(
            "head_object", {"Bucket": self._bucket, "Key": key}, missing=None
        )
        if result is None:
            return {"exists": False, "size": 0, "etag": ""}
        return {
            "exists": True,
            "size": int(result.get("ContentLength", 0) or 0),
            "etag": str(result.get("ETag", "") or "").strip('"'),
            "content_type": str(result.get("ContentType", "") or ""),
        }

    def peek(self, key: str, *, n: int = 64) -> bytes:
        validate_object_key(key)
        length = max(1, int(n))
        result = self._operation(
            "get_object",
            {"Bucket": self._bucket, "Key": key, "Range": f"bytes=0-{length - 1}"},
            missing=None,
        )
        if result is None:
            raise KeyError(key)
        return _read_body(result.get("Body"))
