"""FastAPI app: kanban UI + REST API for managing claude -p tasks."""
import asyncio
import os
import signal
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator

from db import SessionLocal, Task, init_db, STATUSES
from worker import worker_loop, cleanup_orphans

BASE_DIR = Path(__file__).parent


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    print("[main] DB initialized")
    cleanup_orphans()
    task = asyncio.create_task(worker_loop())
    print("[main] worker loop started")
    try:
        yield
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


app = FastAPI(title="Agent Tasks", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")


# ---- Schemas ----

class TaskCreate(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    prompt: str = Field(min_length=1)
    cwd: str = Field(default="/home/beba", max_length=500)

    @field_validator("cwd")
    @classmethod
    def _validate_cwd(cls, v: str) -> str:
        v = (v or "").strip() or "/home/beba"
        if not v.startswith("/"):
            raise ValueError("cwd must be an absolute path")
        # Resolve and confine to allowed roots
        try:
            resolved = str(Path(v).expanduser().resolve(strict=False))
        except Exception:
            raise ValueError("invalid cwd path")
        ALLOWED_PREFIXES = ("/home/beba", "/tmp")
        if not any(
            resolved == p or resolved.startswith(p + "/") for p in ALLOWED_PREFIXES
        ):
            raise ValueError(
                f"cwd must be inside one of: {ALLOWED_PREFIXES}"
            )
        return resolved


class TaskMove(BaseModel):
    to: str

    @field_validator("to")
    @classmethod
    def _validate_to(cls, v: str) -> str:
        if v not in STATUSES:
            raise ValueError(f"status must be one of {sorted(STATUSES)}")
        return v


def _serialize(t: Task) -> dict:
    elapsed = None
    if t.started_at:
        end = t.finished_at or datetime.utcnow()
        elapsed = int((end - t.started_at).total_seconds())
    return {
        "id": t.id,
        "title": t.title,
        "prompt": t.prompt,
        "cwd": t.cwd,
        "status": t.status,
        "pid": t.pid,
        "exit_code": t.exit_code,
        "last_log_line": (t.last_log_line or "")[:300],
        "created_at": t.created_at.isoformat() if t.created_at else None,
        "started_at": t.started_at.isoformat() if t.started_at else None,
        "finished_at": t.finished_at.isoformat() if t.finished_at else None,
        "elapsed_s": elapsed,
    }


# ---- Routes ----

@app.get("/", response_class=HTMLResponse)
def index():
    return FileResponse(BASE_DIR / "static" / "index.html")


@app.get("/api/tasks")
def list_tasks():
    db = SessionLocal()
    try:
        rows = db.query(Task).order_by(Task.created_at.desc()).all()
        return [_serialize(t) for t in rows]
    finally:
        db.close()


@app.post("/api/tasks", status_code=201)
def create_task(body: TaskCreate):
    db = SessionLocal()
    try:
        t = Task(
            title=body.title.strip(),
            prompt=body.prompt,
            cwd=body.cwd,
            status="inbox",
        )
        db.add(t)
        db.commit()
        db.refresh(t)
        return _serialize(t)
    finally:
        db.close()


@app.patch("/api/tasks/{task_id}/move")
def move_task(task_id: int, body: TaskMove):
    """User-driven status change (drag & drop). Cannot move 'working' externally — kill first."""
    db = SessionLocal()
    try:
        t = db.query(Task).filter(Task.id == task_id).first()
        if not t:
            raise HTTPException(404, "task not found")
        # Don't let user drag *into* 'working' (worker controls that).
        if body.to == "working":
            raise HTTPException(400, "cannot manually move task to 'working' — worker controls that column")
        # Don't let user drag a 'working' task without kill — racy.
        if t.status == "working" and body.to != "failed":
            raise HTTPException(400, "task is running — kill it first")
        t.status = body.to
        if body.to in ("done", "failed") and not t.finished_at:
            t.finished_at = datetime.utcnow()
        db.commit()
        db.refresh(t)
        return _serialize(t)
    finally:
        db.close()


@app.post("/api/tasks/{task_id}/kill")
def kill_task(task_id: int):
    db = SessionLocal()
    try:
        t = db.query(Task).filter(Task.id == task_id).first()
        if not t:
            raise HTTPException(404, "task not found")
        if t.status != "working" or not t.pid:
            raise HTTPException(400, "task not running")
        try:
            os.killpg(os.getpgid(t.pid), signal.SIGTERM)
        except ProcessLookupError:
            pass
        # Worker loop will pick up the exit and update status; mark intent
        t.last_log_line = (t.last_log_line or "") + " | KILL signal sent by user"
        db.commit()
        return {"ok": True}
    finally:
        db.close()


@app.get("/api/tasks/{task_id}/logs")
def get_logs(task_id: int):
    db = SessionLocal()
    try:
        t = db.query(Task).filter(Task.id == task_id).first()
        if not t:
            raise HTTPException(404, "task not found")
        if not t.log_path or not Path(t.log_path).exists():
            return {"id": t.id, "log": "<no logs yet>"}
        try:
            with open(t.log_path, "r", errors="replace") as f:
                content = f.read()
        except Exception as e:
            content = f"<read error: {e}>"
        # Cap to last 200KB to avoid blowing up the UI
        MAX = 200_000
        if len(content) > MAX:
            content = "...[truncated]...\n" + content[-MAX:]
        return {"id": t.id, "log": content}
    finally:
        db.close()


@app.delete("/api/tasks/{task_id}")
def delete_task(task_id: int):
    """Allow deletion of finished tasks (done/failed/review). Never kill via delete."""
    db = SessionLocal()
    try:
        t = db.query(Task).filter(Task.id == task_id).first()
        if not t:
            raise HTTPException(404, "task not found")
        if t.status in ("working", "inbox"):
            raise HTTPException(400, "cannot delete running or queued task — kill first")
        db.delete(t)
        db.commit()
        return {"ok": True}
    finally:
        db.close()


@app.get("/api/health")
def health():
    return {"ok": True, "ts": datetime.utcnow().isoformat()}
