"""Thin web UI over the same pipeline core.

Run with ``python -m bodhan_dub.webui`` or ``python -m bodhan_dub --web``.
The CLI remains the primary, stable interface used by the assignment.
"""

from __future__ import annotations

import argparse
import logging
import threading
import uuid
from pathlib import Path
from typing import Any

from fastapi import FastAPI, File, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse

from .config import Settings
from .logging_utils import LogBufferHandler
from .pipeline import run_pipeline

app = FastAPI(title="Bodhan Dub", version="0.1.0")
JOBS: dict[str, dict[str, Any]] = {}
WEB_ROOT = Path("web_outputs")


PAGE = """<!doctype html>
<html><head><meta charset="utf-8"><title>Bodhan Dub</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
body{font-family:system-ui,sans-serif;background:#f6f7f9;color:#222;margin:0;padding:2rem 1rem}
.card{max-width:520px;margin:0 auto;background:#fff;border:1px solid #e2e4e8;border-radius:12px;padding:2rem;box-shadow:0 2px 12px rgba(0,0,0,.05)}
h1{margin-top:0;font-size:1.6rem}p{line-height:1.5;color:#555}
input[type=file]{width:100%;padding:.6rem;box-sizing:border-box}
button{margin-top:1rem;padding:.7rem 1.4rem;width:100%;font-size:1rem;cursor:pointer;border:0;border-radius:6px;background:#0a58ca;color:#fff}
button:disabled{opacity:.6;cursor:default}
#status{margin-top:1rem;font-weight:600}
.download{display:inline-block;margin-top:1rem;padding:.7rem 1.2rem;background:#198754;color:#fff;text-decoration:none;border-radius:6px}
small{display:block;margin-top:1.5rem;color:#777}
</style></head><body>
<main class="card">
<h1>Bodhan Dub</h1>
<p>Upload an English video, click the button, and download the Hindi-dubbed MP4.</p>
<form id="job" enctype="multipart/form-data">
<input type="file" name="video" accept="video/*" required>
<button type="submit" id="submit">Dub video</button>
</form>
<p id="status" hidden></p>
<a id="download" class="download" hidden download>Download dubbed video</a>
<small>AI-dubbed with fixed Indic-Speak voices. Original speakers are not cloned.</small>
</main>
<script>
const statusEl=document.getElementById('status');
const button=document.getElementById('submit');
const download=document.getElementById('download');
document.getElementById('job').addEventListener('submit', async e=>{
  e.preventDefault();
  button.disabled=true;button.textContent='Dubbing…';
  download.hidden=true;statusEl.hidden=false;statusEl.textContent='Uploading and dubbing…';
  const res=await fetch('/api/jobs',{method:'POST',body:new FormData(e.target)});
  if(!res.ok){statusEl.textContent='Upload failed: '+await res.text();button.disabled=false;button.textContent='Dub video';return;}
  poll((await res.json()).id);
});
async function poll(id){
  const job=await (await fetch('/api/jobs/'+id)).json();
  if(job.status==='running'){setTimeout(()=>poll(id),1500);return;}
  button.disabled=false;button.textContent='Dub video';
  if(job.status!=='done'){statusEl.textContent='Dubbing failed: '+(job.error||'unknown error');return;}
  const video=(Object.values(job.result?.languages||{}).find(x=>x.video)||{}).video;
  if(!video){statusEl.textContent='Done, but no dubbed video was produced.';return;}
  statusEl.textContent='Ready.';download.href='/api/jobs/'+id+'/files/'+video;download.hidden=false;
}
</script></body></html>"""


@app.get("/", response_class=HTMLResponse)
def index() -> str:
    return PAGE


@app.post("/api/jobs")
async def create_job(video: UploadFile = File(...)) -> JSONResponse:
    """Accept one video and start a simple Hindi dubbing job."""
    job_id = uuid.uuid4().hex[:12]
    job_dir = WEB_ROOT / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    filename = Path(video.filename or "input.mp4").name or "input.mp4"
    video_path = job_dir / filename
    video_path.write_bytes(await video.read())

    settings = Settings(
        input=video_path,
        langs=["hi"],
        out=job_dir / "out",
        job_id=job_id,
    )
    logger = logging.getLogger(f"bodhan_dub.job.{job_id}")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()
    logger.propagate = False
    buffer = LogBufferHandler()
    logger.addHandler(buffer)
    logger.addHandler(logging.StreamHandler())

    job = {
        "id": job_id, "status": "running", "result": None, "error": None,
        "logs": buffer.records, "settings": settings,
    }
    JOBS[job_id] = job

    def worker() -> None:
        try:
            result = run_pipeline(settings, logger=logger)
            job["result"] = result
            job["status"] = "done" if result["run"]["status"] == "ok" else "failed"
            if job["status"] == "failed":
                job["error"] = result["run"].get("failed_languages") or result["errors"]
        except Exception as exc:  # pragma: no cover - defensive
            job["status"] = "failed"
            job["error"] = f"{type(exc).__name__}: {exc}"
            logger.exception("web job crashed")

    threading.Thread(target=worker, daemon=True).start()
    return JSONResponse({"id": job_id, "status": "running"})


@app.get("/api/jobs/{job_id}")
def get_job(job_id: str) -> JSONResponse:
    job = JOBS.get(job_id)
    if not job:
        return JSONResponse({"error": "not found"}, status_code=404)
    return JSONResponse({
        "id": job_id, "status": job["status"], "result": job["result"],
        "error": job["error"], "logs": list(job["logs"]),
    })


@app.get("/api/jobs/{job_id}/files/{relative_path:path}")
def get_file(job_id: str, relative_path: str) -> Any:
    job = JOBS.get(job_id)
    if not job:
        return JSONResponse({"error": "not found"}, status_code=404)
    root = (job["settings"].out).resolve()
    target = (root / relative_path).resolve()
    if root not in target.parents and target != root:
        return JSONResponse({"error": "invalid path"}, status_code=400)
    if not target.exists():
        return JSONResponse({"error": "missing file"}, status_code=404)
    return FileResponse(target)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m bodhan_dub.webui")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args(argv)
    import uvicorn

    uvicorn.run(app, host=args.host, port=args.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
