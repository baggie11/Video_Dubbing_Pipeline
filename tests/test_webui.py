"""Web UI route test with a stubbed pipeline (no API keys required)."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from bodhan_dub import webui


def test_web_job_flow(tmp_path, monkeypatch):
    monkeypatch.setattr(webui, "WEB_ROOT", tmp_path / "web")
    seen: dict[str, Any] = {}

    def fake_run(settings, logger=None):
        seen["langs"] = list(settings.langs)
        (settings.out / "hi").mkdir(parents=True, exist_ok=True)
        (settings.out / "report.json").write_text('{"run": {"status": "ok"}}', encoding="utf-8")
        (settings.out / "hi" / "subtitles.hi.srt").write_text("1\n00:00:00,000 --> 00:00:01,000\nनमस्ते\n", encoding="utf-8")
        return {
            "run": {"status": "ok"},
            "languages": {"hi": {"status": "ok", "video": "hi/video.hi.mp4",
                                 "subtitles": "hi/subtitles.hi.srt", "segments_file": "hi/segments.hi.json"}},
        }

    monkeypatch.setattr(webui, "run_pipeline", fake_run)
    client = TestClient(webui.app)
    page = client.get("/")
    assert page.status_code == 200
    assert 'name="video"' in page.text
    assert ">Dub video<" in page.text
    assert 'name="voice_gender"' not in page.text
    assert 'name="langs"' not in page.text
    response = client.post(
        "/api/jobs",
        files={"video": ("clip.mp4", b"fake-video-bytes", "video/mp4")},
    )
    assert response.status_code == 200, response.text
    assert seen["langs"] == ["hi"]
    job_id = response.json()["id"]

    for _ in range(50):
        job = client.get(f"/api/jobs/{job_id}").json()
        if job["status"] != "running":
            break
        time.sleep(0.05)
    assert job["status"] == "done", job
    assert client.get(f"/api/jobs/{job_id}/files/report.json").status_code == 200
    assert client.get(f"/api/jobs/{job_id}/files/../secret").status_code in (400, 404)
