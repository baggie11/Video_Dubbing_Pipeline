"""Thin web UI over the same pipeline core.

Run with ``python -m bodhan_dub.webui`` or ``python -m bodhan_dub --web``.
The CLI remains the primary, stable interface used by the assignment.
"""

from __future__ import annotations

import argparse
import logging
import shutil
import threading
import uuid
from pathlib import Path
from typing import Any

from fastapi import FastAPI, File, Form, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse

from .config import Settings
from .logging_utils import JsonFormatter, LogBufferHandler
from .pipeline import run_pipeline

app = FastAPI(title="Bodhan Dub", version="0.1.0")
JOBS: dict[str, dict[str, Any]] = {}
WEB_ROOT = Path("web_outputs")


PAGE = """<!doctype html>
<html><head><meta charset="utf-8"><title>Bodhan Dub</title>
<style>
body{font-family:system-ui,sans-serif;max-width:960px;margin:2rem auto;padding:0 1rem;color:#222}
label{display:block;margin:.7rem 0 .2rem} input,select{padding:.45rem;width:100%;box-sizing:border-box}
button{margin-top:1rem;padding:.6rem 1.2rem;cursor:pointer}
pre{background:#111;color:#ddd;padding:1rem;overflow:auto;max-height:420px;border-radius:6px}
.card{border:1px solid #ddd;border-radius:8px;padding:1rem;margin-top:1.5rem}
a{color:#0a58ca}
</style></head><body>
<h1>Bodhan Dub — English video to Indian languages</h1>
<p>AI-dubbed output; voices come from a fixed Indic-Speak library, not the original speaker.</p>
<form id="job" enctype="multipart/form-data">
<label>Video (MP4/MOV/MKV/WebM)</label><input type="file" name="video" accept="video/*" required>
<label>Target languages (comma-separated, e.g. hi,ta,bn)</label><input name="langs" value="hi,ta,bn" required>
<label>Glossary YAML (optional)</label><input type="file" name="glossary" accept=".yaml,.yml">
<label>Voice overrides YAML (optional)</label><input type="file" name="voices" accept=".yaml,.yml">
<label>Single-presenter voice</label><select name="voice_gender"><option value="female">Female (Anitha for Tamil)</option><option value="male">Male (Arun for Tamil)</option></select>
<label><input type="checkbox" name="code_mixed" style="width:auto"> Code-mixed output</label>
<label><input type="checkbox" name="no_llm" style="width:auto"> Deterministic mode (no LLM)</label>
<label>ASR QA mode</label><select name="qa_mode"><option value="selective">Selective (default)</option><option value="full">Full</option><option value="off">Off</option></select>
<label>Selective QA sample rate</label><input name="qa_sample_rate" type="number" min="0" max="1" step="0.05" value="0.25">
<label>QA sampling</label><select name="qa_sampling"><option value="stratified">Stratified</option><option value="random">Random</option></select>
<label>Max segment workers</label><input name="max_segment_workers" type="number" min="1" value="4">
<label><input type="checkbox" name="resume" style="width:auto"> Resume interrupted job with this output directory</label>
<button type="submit">Start dubbing</button>
</form>
<div class="card" id="status" hidden><h2>Job <span id="jobid"></span> — <span id="state"></span></h2>
<pre id="logs"></pre><div id="downloads"></div></div>
<script>
let timer=null;
document.getElementById('job').addEventListener('submit', async e=>{
  e.preventDefault();
  const form=new FormData(e.target);
  const res=await fetch('/api/jobs',{method:'POST',body:form});
  if(!res.ok){alert(await res.text());return;}
  const job=await res.json();
  document.getElementById('status').hidden=false;
  document.getElementById('jobid').textContent=job.id;
  clearInterval(timer);
  timer=setInterval(()=>refresh(job.id),1500);
  refresh(job.id);
});
async function refresh(id){
  const job=await (await fetch('/api/jobs/'+id)).json();
  document.getElementById('state').textContent=job.status;
  document.getElementById('logs').textContent=(job.logs||[]).map(l=>JSON.stringify(l)).join('\\n');
  const box=document.getElementById('downloads');box.innerHTML='';
  if(job.status==='done'&&job.result){
    for(const [lang,info] of Object.entries(job.result.languages||{})){
      if(!info.video) continue;
      for(const key of ['video','subtitles','segments_file']){
        const a=document.createElement('a');
        a.href='/api/jobs/'+id+'/files/'+info[key];a.textContent=lang+' '+key;a.target='_blank';
        box.appendChild(a);box.appendChild(document.createElement('br'));
      }
    }
    const a=document.createElement('a');a.href='/api/jobs/'+id+'/files/report.json';a.textContent='report.json';box.appendChild(a);
    clearInterval(timer);
  }
}
</script></body></html>"""


@app.get("/", response_class=HTMLResponse)
def index() -> str:
    return PAGE


@app.post("/api/jobs")
async def create_job(
    video: UploadFile = File(...),
    langs: str = Form("hi,ta,bn"),
    glossary: UploadFile | None = File(None),
    voices: UploadFile | None = File(None),
    code_mixed: bool = Form(False),
    no_llm: bool = Form(False),
    voice_gender: str = Form("female"),
    qa_mode: str = Form("selective"),
    qa_sample_rate: float = Form(0.25),
    qa_sampling: str = Form("stratified"),
    max_segment_workers: int = Form(4),
    resume: bool = Form(False),
) -> JSONResponse:
    job_id = uuid.uuid4().hex[:12]
    job_dir = WEB_ROOT / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    video_path = job_dir / (video.filename or "input.mp4")
    video_path.write_bytes(await video.read())
    glossary_path = job_dir / "glossary.yaml"
    voices_path = job_dir / "voices.yaml"
    if glossary:
        glossary_path.write_bytes(await glossary.read())
    if voices:
        voices_path.write_bytes(await voices.read())

    settings = Settings(
        input=video_path,
        langs=langs.split(","),
        out=job_dir / "out",
        glossary=glossary_path if glossary else None,
        voices=voices_path if voices else None,
        code_mixed=code_mixed,
        voice_gender=voice_gender,
        qa_mode=qa_mode,
        qa_sample_rate=qa_sample_rate,
        qa_sampling=qa_sampling,
        max_segment_workers=max_segment_workers,
        resume=resume,
        job_id=job_id,
        use_llm=not no_llm,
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
