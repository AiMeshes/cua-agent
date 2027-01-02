"""CUA Agent Web Console.

Serves a single-page UI and runs scripts/run_local.sh for each submitted task.
One run at a time (single Chrome/CDP endpoint); further runs queue up.
"""
import asyncio
import json
import os
import queue
import subprocess
import threading
import time
import urllib.error
import urllib.request
import uuid

from fastapi import FastAPI, Request
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    Response,
    StreamingResponse,
)

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WEBUI = os.path.dirname(os.path.abspath(__file__))
RUNS = os.path.join(BASE, "webui_runs")
INDEX = os.path.join(WEBUI, "index.html")
DOWNLOADS = os.path.join(WEBUI, "downloads")
EXE_PATH = os.path.join(DOWNLOADS, "agent-client.exe")
MAC_DMG_PATH = os.path.join(DOWNLOADS, "agent-client-mac-arm64.dmg")
os.makedirs(RUNS, exist_ok=True)
os.makedirs(DOWNLOADS, exist_ok=True)


class Job:
    def __init__(self, task: str, website: str):
        self.id = uuid.uuid4().hex[:12]
        self.task = task
        self.website = website
        self.status = "queued"
        self.logs = []
        self.lock = threading.Lock()
        self.outdir = os.path.join(RUNS, self.id)
        os.makedirs(self.outdir, exist_ok=True)
        self.answer = ""
        self.error = ""
        self.started = None
        self.finished = None
        self.proc = None

    def log(self, line: str):
        with self.lock:
            self.logs.append(line)
            if len(self.logs) > 5000:
                del self.logs[:1000]

    def elapsed(self) -> float:
        if not self.started:
            return 0.0
        return (self.finished or time.time()) - self.started


JOBS = {}
JOBS_LOCK = threading.Lock()
QUEUE = queue.Queue()


def run_job(job: Job):
    job.status = "running"
    job.started = time.time()
    task_file = os.path.join(job.outdir, "tasks.json")
    with open(task_file, "w", encoding="utf-8") as f:
        json.dump(
            [{
                "task_idx": 0,
                "task_id": job.id,
                "website": job.website or "https://example.com",
                "task": job.task,
            }],
            f,
            ensure_ascii=False,
        )
    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"
    env.setdefault("OPENCODE_SESSION", "ses_web_" + job.id)
    rc = -1
    mode = os.environ.get("WEBUI_AGENT", "local").strip().lower()
    if mode != "legacy":
        # 在 SCNet Notebook 容器内本地执行：CodeAct + bash/文件/本地 Chromium 工具
        job.log("[webui] 执行后端：本地 CodeAct（SCNet Notebook 容器内）")
        try:
            try:
                from . import local_agent
            except Exception:
                import local_agent
            local_agent.run_local_job(job)
        except Exception as e:  # noqa: BLE001
            import traceback

            job.log(f"[webui] 本地执行异常: {e}")
            job.log(traceback.format_exc()[-2000:])
    else:
        cmd = ["bash", os.path.join(BASE, "scripts", "run_local.sh"), task_file, job.outdir]
        job.log("$ " + " ".join(cmd))
        try:
            job.proc = subprocess.Popen(
                cmd,
                cwd=BASE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
                env=env,
            )
            for line in job.proc.stdout:
                job.log(line.rstrip("\n"))
            rc = job.proc.wait()
        except Exception as e:  # noqa: BLE001
            job.log(f"[webui] 启动失败: {e}")

    result_path = os.path.join(job.outdir, f"0_{job.id}", "result.json")
    if os.path.exists(result_path):
        try:
            with open(result_path, encoding="utf-8") as f:
                rj = json.load(f)
            job.answer = rj.get("agent_answer") or ""
            ok = rj.get("status") == "SUCCESS"
            job.status = "success" if ok else "failed"
            job.error = "" if ok else f"agent status: {rj.get('status')}"
        except Exception as e:  # noqa: BLE001
            job.status = "failed"
            job.error = f"读取 result.json 失败: {e}"
    else:
        job.status = "failed"
        job.error = f"未生成 result.json (exit={rc})"
    job.finished = time.time()
    job.log(f"[webui] 结束: {job.status} ({job.elapsed():.0f}s)")


def worker():
    while True:
        job = QUEUE.get()
        try:
            run_job(job)
        except Exception as e:  # noqa: BLE001
            job.status = "failed"
            job.error = str(e)
            job.finished = time.time()
        finally:
            QUEUE.task_done()


threading.Thread(target=worker, daemon=True).start()

app = FastAPI(title="CUA Agent Console")


def get_job(job_id: str):
    with JOBS_LOCK:
        return JOBS.get(job_id)


@app.get("/", response_class=HTMLResponse)
async def index():
    return FileResponse(INDEX, media_type="text/html; charset=utf-8")


@app.get("/api/health")
async def health():
    return {"ok": True, "queued": QUEUE.qsize(), "jobs": len(JOBS)}


@app.get("/download/agent-client.exe")
async def download_client():
    """下载 Windows 客户端（exe 放在 webui/downloads/agent-client.exe）。"""
    if not os.path.isfile(EXE_PATH):
        return JSONResponse({"error": "exe not uploaded"}, status_code=404)
    return FileResponse(
        EXE_PATH,
        media_type="application/octet-stream",
        filename="agent-client.exe",
        headers={"Cache-Control": "no-store"},
    )


@app.get("/download/agent-client-mac-arm64.dmg")
async def download_client_mac():
    """下载 macOS 客户端（dmg 放在 webui/downloads/agent-client-mac-arm64.dmg）。"""
    if not os.path.isfile(MAC_DMG_PATH):
        return JSONResponse({"error": "dmg not uploaded"}, status_code=404)
    return FileResponse(
        MAC_DMG_PATH,
        media_type="application/x-apple-diskimage",
        filename="agent客户端-mac-arm64.dmg",
        headers={"Cache-Control": "no-store"},
    )


JEV_UPSTREAM = os.environ.get("JEV_UPSTREAM", "http://127.0.0.1:8101").rstrip("/")
JEV_PROXY_KEY = os.environ.get("JEV_PROXY_KEY", "")
# bypass http_proxy/http_proxy env so 127.0.0.1 upstream calls do not detour through the egress proxy
_JEV_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


@app.api_route("/jev/{path:path}", methods=["GET", "POST"])
async def jev_proxy(path: str, request: Request):
    """Reverse proxy to the local Jev/Kev System One server (for the Windows client)."""
    if JEV_PROXY_KEY:
        auth = request.headers.get("authorization", "")
        if auth != "Bearer " + JEV_PROXY_KEY and request.headers.get("x-jev-key") != JEV_PROXY_KEY:
            return JSONResponse({"error": "invalid jev key"}, status_code=401)
    body = await request.body() if request.method == "POST" else None
    headers = {"Content-Type": request.headers.get("content-type", "application/json")}
    qs = ("?" + request.url.query) if request.url.query else ""
    req = urllib.request.Request(
        f"{JEV_UPSTREAM}/{path.lstrip('/')}{qs}",
        data=body,
        headers=headers,
        method=request.method,
    )
    try:
        with _JEV_OPENER.open(req, timeout=90) as r:
            content = r.read()
            ctype = r.headers.get("Content-Type", "application/json")
            return Response(content=content, status_code=r.status, media_type=ctype)
    except urllib.error.HTTPError as e:
        content = e.read()
        return Response(content=content, status_code=e.code, media_type="application/json")
    except Exception as e:  # noqa: BLE001
        return JSONResponse({"error": f"jev upstream unavailable: {e}"}, status_code=502)


@app.post("/api/run")
async def run(request: Request):
    data = await request.json()
    task = (data.get("task") or data.get("query") or "").strip()
    website = (data.get("website") or data.get("start_url") or "").strip()
    if website and not website.startswith("http"):
        website = "https://" + website
    if not task:
        return JSONResponse({"error": "任务不能为空"}, status_code=400)
    job = Job(task, website)
    with JOBS_LOCK:
        JOBS[job.id] = job
    QUEUE.put(job)
    return {"run_id": job.id, "status": job.status, "queued": QUEUE.qsize()}


@app.get("/api/jobs/{job_id}")
async def job_info(job_id: str):
    job = get_job(job_id)
    if not job:
        return JSONResponse({"error": "not found"}, status_code=404)
    with job.lock:
        tail = job.logs[-150:]
    return {
        "id": job.id,
        "status": job.status,
        "task": job.task,
        "website": job.website,
        "answer": job.answer,
        "error": job.error,
        "elapsed": round(job.elapsed(), 1),
        "logs": tail,
    }


@app.get("/api/stream/{job_id}")
async def stream(job_id: str):
    job = get_job(job_id)
    if not job:
        return JSONResponse({"error": "not found"}, status_code=404)

    async def gen():
        idx = 0
        sent_running = False
        while True:
            with job.lock:
                lines = job.logs[idx:]
                idx += len(lines)
                status = job.status
            if status == "running" and not sent_running:
                sent_running = True
                yield "data: " + json.dumps(
                    {"type": "status", "status": "running"}, ensure_ascii=False
                ) + "\n\n"
            for line in lines:
                yield "data: " + json.dumps(
                    {"type": "log", "line": line}, ensure_ascii=False
                ) + "\n\n"
            if status in ("success", "failed"):
                yield "data: " + json.dumps(
                    {
                        "type": "done",
                        "status": status,
                        "answer": job.answer,
                        "error": job.error,
                        "elapsed": round(job.elapsed(), 1),
                    },
                    ensure_ascii=False,
                ) + "\n\n"
                return
            yield ": keepalive\n\n"
            await asyncio.sleep(0.6)

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/api/shot/{job_id}")
async def shot(job_id: str):
    job = get_job(job_id)
    if not job:
        return JSONResponse({"error": "not found"}, status_code=404)
    traj = os.path.join(job.outdir, f"0_{job.id}", "trajectory")
    if not os.path.isdir(traj):
        return JSONResponse({"error": "no screenshot yet"}, status_code=404)
    pngs = [f for f in os.listdir(traj) if f.endswith(".png") and f[:-4].isdigit()]
    if not pngs:
        return JSONResponse({"error": "no screenshot yet"}, status_code=404)
    latest = max(pngs, key=lambda f: int(f[:-4]))
    return FileResponse(
        os.path.join(traj, latest),
        media_type="image/png",
        headers={"Cache-Control": "no-store"},
    )


@app.get("/api/result/{job_id}")
async def result(job_id: str):
    job = get_job(job_id)
    if not job:
        return JSONResponse({"error": "not found"}, status_code=404)
    path = os.path.join(job.outdir, f"0_{job.id}", "result.json")
    if not os.path.exists(path):
        return JSONResponse({"error": "not ready"}, status_code=404)
    return FileResponse(path, media_type="application/json")


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8000)
