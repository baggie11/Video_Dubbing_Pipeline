"""The ``--web`` entry point now serves the durable service and React build."""

from __future__ import annotations

import time
from typing import Any

import pytest
from fastapi.testclient import TestClient

from bodhan_dub.__main__ import build_parser, main as cli_main
from bodhan_dub.service.adapters import AuthContext
from bodhan_dub.service.config import ServiceConfig
from bodhan_dub.service.local import DevAuthProvider
from bodhan_dub.webui import DEV_TOKEN, create_local_app

_MP4_MAGIC = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom"


def _client(tmp_path: Any, seen: dict[str, Any], *, start_worker: bool = True) -> TestClient:
    def handler(ctx: Any) -> dict[str, Any]:
        seen["langs"] = list(ctx.job.langs)
        key = f"artifacts/{ctx.job.id}/report.json"
        ctx.objects.put(key, b'{"output_version": 2}')
        return {
            "status": "succeeded",
            "stage": "finalize",
            "progress": 1.0,
            "artifacts": {"report.json": key},
        }

    auth = DevAuthProvider({DEV_TOKEN: AuthContext(principal=DEV_TOKEN)})
    config = ServiceConfig(temp_root=tmp_path / "tmp", max_queue_depth=10)
    app = create_local_app(
        tmp_path, config=config, handler=handler, auth=auth, start_worker=start_worker
    )
    return TestClient(app)


def _headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {DEV_TOKEN}"}


def _submit(client: TestClient, langs: list[str]) -> dict[str, Any]:
    upload = client.post(
        "/api/uploads",
        headers=_headers(),
        json={"key": "uploads/clip.mp4", "content_type": "video/mp4"},
    )
    assert upload.status_code == 200, upload.text
    signed = upload.json()
    assert signed["url"].startswith("local://upload/")
    put = client.put(
        signed["url"].replace("local://upload/", "/local-upload/").split("?")[0],
        headers=_headers(),
        content=_MP4_MAGIC,
    )
    assert put.status_code == 200, put.text
    response = client.post(
        "/api/jobs",
        headers=_headers(),
        json={"object_key": signed["object_key"], "langs": langs},
    )
    assert response.status_code == 201, response.text
    return response.json()


def _wait(client: TestClient, job_id: str) -> dict[str, Any]:
    for _ in range(100):
        job = client.get(f"/api/jobs/{job_id}", headers=_headers()).json()
        if job["status"] not in {"queued", "running", "partial"}:
            return job
        time.sleep(0.02)
    raise AssertionError("job did not finish")


def test_web_job_flow_defaults_to_one_language(tmp_path: Any) -> None:
    seen: dict[str, Any] = {}
    with _client(tmp_path, seen) as client:
        page = client.get("/")
        assert page.status_code == 200
        assert "Bodhan Dub" in page.text
        assert "Bodhan Dub API is running" in page.text or 'id="root"' in page.text

        job = _submit(client, ["hi"])
        finished = _wait(client, job["id"])
        assert seen["langs"] == ["hi"]
        assert finished["status"] == "succeeded", finished

        downloads = client.get(
            f"/api/jobs/{job['id']}/downloads", headers=_headers()
        ).json()["downloads"]
        assert [item["name"] for item in downloads] == ["report.json"]
        local_path = downloads[0]["url"].replace("local://download/", "/local-object/").split("?")[0]
        assert client.get(local_path, headers=_headers()).json()["output_version"] == 2


def test_web_job_accepts_any_supported_languages(tmp_path: Any) -> None:
    seen: dict[str, Any] = {}
    with _client(tmp_path, seen) as client:
        job = _submit(client, ["te", "mr", "TE"])
        assert _wait(client, job["id"])["status"] == "succeeded"
        assert seen["langs"] == ["te", "mr"]

        bad = client.post(
            "/api/jobs",
            headers=_headers(),
            json={"object_key": "uploads/clip.mp4", "langs": ["xx"]},
        )
        assert bad.status_code == 400


def test_web_upload_rejects_traversal_and_bad_magic(tmp_path: Any) -> None:
    seen: dict[str, Any] = {}
    with _client(tmp_path, seen) as client:
        bad_key = client.post(
            "/api/uploads", headers=_headers(), json={"key": "uploads/../secret"}
        )
        assert bad_key.status_code == 400

        bad_local = client.put(
            "/local-upload/uploads%5Csecret", headers=_headers(), content=b"x"
        )
        assert bad_local.status_code == 400

        upload = client.post(
            "/api/uploads", headers=_headers(), json={"key": "uploads/bad.mp4"}
        ).json()
        client.put(
            upload["url"].replace("local://upload/", "/local-upload/").split("?")[0],
            headers=_headers(),
            content=b"not-a-video",
        )
        response = client.post(
            "/api/jobs",
            headers=_headers(),
            json={"object_key": "uploads/bad.mp4", "langs": ["hi"]},
        )
        assert response.status_code == 400
        assert "does not look like" in response.json()["detail"]


def test_web_flag_does_not_require_job_arguments() -> None:
    parser = build_parser()
    args = parser.parse_args(["--web", "--port", "9001"])
    assert args.web is True
    assert args.port == 9001

    with pytest.raises(SystemExit):
        cli_main([])
