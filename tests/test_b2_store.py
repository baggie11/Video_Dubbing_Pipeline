"""Offline tests for direct Backblaze B2 object storage (no boto3, no network)."""

from __future__ import annotations

import time

import pytest

from bodhan_dub.service import (
    B2ObjectStore,
    B2StorageError,
    InvalidObjectKeyError,
    ObjectStore,
    ServiceConfig,
)
from bodhan_dub.service.small import build_service_deps


class _FakeClientError(Exception):
    def __init__(self, code: str, status: int = 404) -> None:
        super().__init__(code)
        self.response = {
            "Error": {"Code": code},
            "ResponseMetadata": {"HTTPStatusCode": status},
        }


class _FakeBody:
    def __init__(self, data: bytes) -> None:
        self._data = data
        self.closed = False

    def read(self) -> bytes:
        return self._data

    def close(self) -> None:
        self.closed = True


class _FakeS3Client:
    def __init__(
        self,
        *,
        objects: dict[str, bytes] | None = None,
        missing: set[str] | None = None,
        fail_code: str = "",
        fail_status: int = 500,
    ) -> None:
        self.objects = dict(objects or {})
        self.missing = set(missing or set())
        self.fail_code = fail_code
        self.fail_status = fail_status
        self.calls: list[tuple[object, ...]] = []

    def _maybe_fail(self) -> None:
        if self.fail_code:
            raise _FakeClientError(self.fail_code, self.fail_status)

    def generate_presigned_url(
        self, operation: str, *, Params: dict, ExpiresIn: int, HttpMethod: str
    ) -> str:
        self.calls.append(("presign", operation, Params, ExpiresIn, HttpMethod))
        return f"https://b2.example/{Params['Key']}?method={HttpMethod}&expires={ExpiresIn}"

    def put_object(self, **params: object) -> dict[str, object]:
        self.calls.append(("put_object", params))
        self._maybe_fail()
        self.objects[str(params["Key"])] = bytes(params["Body"])  # type: ignore[arg-type]
        return {"ETag": '"etag-1"'}

    def get_object(self, **params: object) -> dict[str, object]:
        self.calls.append(("get_object", params))
        self._maybe_fail()
        key = str(params["Key"])
        if key in self.missing or key not in self.objects:
            raise _FakeClientError("NoSuchKey", 404)
        data = self.objects[key]
        if "Range" in params:
            length = int(str(params["Range"]).split("-", 1)[1]) + 1
            data = data[:length]
        return {"Body": _FakeBody(data), "ContentLength": len(data)}

    def head_object(self, **params: object) -> dict[str, object]:
        self.calls.append(("head_object", params))
        self._maybe_fail()
        key = str(params["Key"])
        if key in self.missing or key not in self.objects:
            raise _FakeClientError("404", 404)
        data = self.objects[key]
        return {
            "ContentLength": len(data),
            "ETag": '"etag-1"',
            "ContentType": "video/mp4",
        }

    def delete_object(self, **params: object) -> dict[str, object]:
        self.calls.append(("delete_object", params))
        self._maybe_fail()
        self.objects.pop(str(params["Key"]), None)
        return {}


def _store(client: _FakeS3Client) -> B2ObjectStore:
    return B2ObjectStore(
        client=client,
        b2_bucket_name="bodhan-artifacts",
        b2_region="us-west-004",
    )


def test_b2_object_store_satisfies_shared_protocol() -> None:
    assert isinstance(_store(_FakeS3Client()), ObjectStore)


def test_presigned_upload_signs_content_type_and_returns_descriptor() -> None:
    client = _FakeS3Client()
    store = _store(client)

    signed = store.presigned_upload(
        "inputs/example.mp4", expires_in=120, content_type="video/mp4"
    )

    assert signed["key"] == "inputs/example.mp4"
    assert signed["method"] == "PUT"
    assert signed["headers"] == {"Content-Type": "video/mp4"}
    assert signed["expires_in"] == 120
    assert signed["expires_at"] > time.time()
    assert signed["url"].startswith("https://b2.example/inputs/example.mp4")
    assert client.calls[0] == (
        "presign",
        "put_object",
        {
            "Bucket": "bodhan-artifacts",
            "Key": "inputs/example.mp4",
            "ContentType": "video/mp4",
        },
        120,
        "PUT",
    )


def test_presigned_download_returns_get_descriptor() -> None:
    client = _FakeS3Client()
    store = _store(client)

    signed = store.presigned_download("artifacts/job/video.hi.mp4", expires_in=90)

    assert signed["method"] == "GET"
    assert signed["headers"] == {}
    assert signed["expires_in"] == 90
    assert client.calls[0][1:4] == ("get_object", {
        "Bucket": "bodhan-artifacts", "Key": "artifacts/job/video.hi.mp4"
    }, 90)


def test_direct_crud_head_and_peek() -> None:
    client = _FakeS3Client()
    store = _store(client)

    store.put("artifacts/a.bin", b"abcdef", content_type="application/octet-stream")
    assert store.get("artifacts/a.bin") == b"abcdef"
    assert store.peek("artifacts/a.bin", n=3) == b"abc"
    assert store.head("artifacts/a.bin") == {
        "exists": True,
        "size": 6,
        "etag": "etag-1",
        "content_type": "video/mp4",
    }

    store.delete("artifacts/a.bin")
    with pytest.raises(KeyError):
        store.get("artifacts/a.bin")


def test_missing_head_is_reported_without_download() -> None:
    store = _store(_FakeS3Client(missing={"inputs/missing.mp4"}))
    assert store.head("inputs/missing.mp4") == {
        "exists": False, "size": 0, "etag": ""
    }
    with pytest.raises(KeyError):
        store.peek("inputs/missing.mp4")


def test_unexpected_b2_errors_are_wrapped_without_credentials() -> None:
    store = _store(_FakeS3Client(fail_code="AccessDenied", fail_status=403))
    with pytest.raises(B2StorageError, match="status=403.*code=AccessDenied"):
        store.get("inputs/example.mp4")


def test_invalid_object_key_is_rejected_before_s3_calls() -> None:
    client = _FakeS3Client()
    store = _store(client)
    with pytest.raises(InvalidObjectKeyError):
        store.presigned_upload("../escape.mp4")
    assert client.calls == []


def test_direct_b2_requires_region_key_and_bucket() -> None:
    with pytest.raises(ValueError, match="B2_BUCKET_NAME is required"):
        B2ObjectStore()
    with pytest.raises(ValueError, match="B2_REGION is required"):
        B2ObjectStore(b2_bucket_name="bodhan-artifacts")
    with pytest.raises(ValueError, match="B2_KEY_ID and B2_APPLICATION_KEY are required"):
        B2ObjectStore(b2_bucket_name="bodhan-artifacts", b2_region="us-west-004")


def test_config_reads_and_redacts_direct_b2_credentials(
    monkeypatch: pytest.MonkeyPatch, tmp_path: object
) -> None:
    monkeypatch.setenv("TEMP_ROOT", str(tmp_path))
    monkeypatch.setenv("B2_REGION", "us-west-004")
    monkeypatch.setenv("B2_KEY_ID", "b2-key-visible")
    monkeypatch.setenv("B2_APPLICATION_KEY", "b2-app-visible")
    monkeypatch.setenv("B2_BUCKET_NAME", "bodhan-artifacts")

    config = ServiceConfig.from_env()
    redacted = config.redacted()

    assert config.b2_region == "us-west-004"
    assert config.b2_bucket_name == "bodhan-artifacts"
    assert redacted["b2_key_id"] == "***"
    assert redacted["b2_application_key"] == "***"
    assert "b2-key-visible" not in repr(config)
    assert "b2-app-visible" not in repr(config)


def test_build_service_deps_requires_direct_b2(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("POSTGRES_DSN", "postgresql://user:pass@localhost/bodhan")
    monkeypatch.setenv("RABBITMQ_URL", "amqp://localhost/")

    with pytest.raises(RuntimeError, match="B2_REGION is required"):
        build_service_deps(ServiceConfig())
