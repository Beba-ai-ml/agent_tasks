"""Worker daemon: spawns claude -p for inbox tasks, max 1 parallel, 30min timeout.

Runs as a background asyncio task started by FastAPI on startup.
"""
import asyncio
import os
import re
import shlex
import signal
import subprocess
import time
from datetime import datetime, timedelta
from pathlib import Path

from db import SessionLocal, Task, LOGS_DIR

POLL_INTERVAL_S = 2
TASK_TIMEOUT_S = 30 * 60  # 30 minutes
CLAUDE_BIN = "claude"

# Pre-spawn prompt screen: reject prompts that EXPLICITLY ask for destructive ops.
# Runtime hook (faza 2) would catch tool-level escapes; this catches obvious bad prompts.
DENY_PATTERNS = [
    re.compile(r"\brm\s+-rf?\s+/(?!home/beba/agent_tasks|tmp/)", re.IGNORECASE),
    re.compile(r"\bgit\s+push\s+(?:--force|-f)\b", re.IGNORECASE),
    re.compile(r"\b(?:DROP\s+(?:TABLE|DATABASE|SCHEMA))\b", re.IGNORECASE),
    re.compile(r"\bsudo\s+(?:shutdown|reboot|halt|poweroff)\b", re.IGNORECASE),
    re.compile(r"\b(?:shutdown|reboot|halt|poweroff)\s+-h?\b", re.IGNORECASE),
    re.compile(r"\b:\(\)\s*\{\s*:\|:&\s*\};:\b"),  # fork bomb
]


def screen_prompt(prompt: str) -> str | None:
    """Return error string if prompt is dangerous, None if OK."""
    for pat in DENY_PATTERNS:
        m = pat.search(prompt)
        if m:
            return f"Blocked by deny-list: matched pattern {pat.pattern!r} on text {m.group(0)!r}"
    return None


def _claim_next_inbox_task(db) -> Task | None:
    """Atomically claim the oldest inbox task by setting status='working'.
    Uses BEGIN IMMEDIATE so concurrent workers can't double-claim.
    Returns the Task or None.
    """
    from sqlalchemy import text as _text
    now = datetime.utcnow()
    # SQLite: BEGIN IMMEDIATE acquires write lock; subsequent SELECT-then-UPDATE
    # in the same tx is atomic relative to other writers.
    db.execute(_text("BEGIN IMMEDIATE"))
    try:
        task = (
            db.query(Task)
            .filter(Task.status == "inbox")
            .order_by(Task.created_at.asc())
            .first()
        )
        if not task:
            db.commit()
            return None
        task.status = "working"
        task.started_at = now
        db.commit()
        db.refresh(task)
        return task
    except Exception:
        db.rollback()
        raise


def cleanup_orphans():
    """At startup: any task in 'working' from a previous process is orphan.
    Mark all such tasks as 'failed'. Cannot reliably check pid because PIDs
    may be recycled by unrelated processes.
    """
    db = SessionLocal()
    try:
        rows = db.query(Task).filter(Task.status == "working").all()
        n = 0
        for t in rows:
            t.status = "failed"
            t.last_log_line = (
                "Orphaned by worker restart — original process may have crashed or been killed. "
                + (t.last_log_line or "")
            )[:500]
            t.finished_at = datetime.utcnow()
            n += 1
        db.commit()
        if n:
            print(f"[worker] cleanup_orphans: marked {n} stale 'working' task(s) as failed")
    finally:
        db.close()


def _has_running_worker(db) -> bool:
    """Single-worker lock: any task in 'working' counts as running.
    Orphans are handled by cleanup_orphans() at startup; during normal
    operation, 'working' state always reflects a real spawned process.
    """
    return db.query(Task).filter(Task.status == "working").count() > 0


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except (ProcessLookupError, PermissionError):
        return False


def _tail_last_line(path: Path) -> str:
    """Read last non-empty line of a log file, safely."""
    try:
        if not path.exists():
            return ""
        # Cheap tail: read last 4KB
        with open(path, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - 4096))
            chunk = f.read().decode("utf-8", errors="replace")
        lines = [ln for ln in chunk.splitlines() if ln.strip()]
        return lines[-1][:500] if lines else ""
    except Exception as e:
        return f"<tail error: {e}>"


async def _run_task(task_id: int):
    """Spawn claude -p for a task, monitor it, update DB."""
    db = SessionLocal()
    try:
        task = db.query(Task).filter(Task.id == task_id).first()
        if not task:
            return

        # Pre-spawn screen
        deny = screen_prompt(task.prompt)
        if deny:
            task.status = "failed"
            task.last_log_line = f"DENIED: {deny}"
            task.finished_at = datetime.utcnow()
            task.exit_code = -1
            db.commit()
            return

        # Validate cwd
        cwd = task.cwd or "/home/beba"
        if not Path(cwd).is_dir():
            task.status = "failed"
            task.last_log_line = f"cwd does not exist: {cwd}"
            task.finished_at = datetime.utcnow()
            task.exit_code = -1
            db.commit()
            return

        log_path = LOGS_DIR / f"task_{task_id}.log"
        task.log_path = str(log_path)

        cmd = [
            CLAUDE_BIN,
            "-p", task.prompt,
            "--permission-mode", "bypassPermissions",
            "--output-format", "text",
        ]

        log_f = open(log_path, "w", buffering=1)
        log_f.write(f"=== Task #{task_id}: {task.title}\n")
        log_f.write(f"=== cwd: {cwd}\n")
        log_f.write(f"=== started: {datetime.utcnow().isoformat()}\n")
        log_f.write(f"=== cmd: {shlex.join(cmd)}\n\n")
        log_f.flush()

        try:
            proc = subprocess.Popen(
                cmd,
                cwd=cwd,
                stdout=log_f,
                stderr=subprocess.STDOUT,
                env={**os.environ, "AGENT_TASKS_WORKER": "1"},
                start_new_session=True,  # so we can kill the whole tree
            )
        except FileNotFoundError:
            task.status = "failed"
            task.last_log_line = f"claude binary not found in PATH"
            task.finished_at = datetime.utcnow()
            task.exit_code = -127
            db.commit()
            log_f.write("ERROR: claude binary not found\n")
            log_f.close()
            return

        task.pid = proc.pid
        db.commit()

        # Monitor with timeout + log tail updates
        start = time.time()
        while True:
            ret = proc.poll()
            if ret is not None:
                break
            if time.time() - start > TASK_TIMEOUT_S:
                # Timeout — kill the process group
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                except ProcessLookupError:
                    pass
                await asyncio.sleep(2)
                if proc.poll() is None:
                    try:
                        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                proc.wait()
                ret = -9
                log_f.write("\n=== TIMEOUT: task killed after 30 minutes\n")
                break

            # Refresh DB snapshot of last log line
            db.refresh(task)
            # If user kill'd via API, status would be 'failed' or 'done' — bail
            if task.status not in ("working",):
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                except ProcessLookupError:
                    pass
                proc.wait(timeout=3)
                log_f.write("\n=== Task externally moved out of 'working' — process terminated\n")
                ret = proc.returncode
                break

            task.last_log_line = _tail_last_line(log_path)
            db.commit()
            await asyncio.sleep(2)

        log_f.write(f"\n=== finished: {datetime.utcnow().isoformat()} (exit={ret})\n")
        log_f.close()

        # Final status
        db.refresh(task)
        if task.status == "working":
            task.exit_code = ret
            task.finished_at = datetime.utcnow()
            task.last_log_line = _tail_last_line(log_path)
            task.status = "review" if ret == 0 else "failed"
        db.commit()
    except Exception as e:
        try:
            task = db.query(Task).filter(Task.id == task_id).first()
            if task:
                task.status = "failed"
                task.last_log_line = f"Worker exception: {type(e).__name__}: {e}"[:500]
                task.finished_at = datetime.utcnow()
                db.commit()
        except Exception:
            pass
    finally:
        db.close()


async def worker_loop():
    """Main loop: poll for inbox tasks, run one at a time."""
    print(f"[worker] starting, poll={POLL_INTERVAL_S}s, timeout={TASK_TIMEOUT_S}s")
    while True:
        try:
            db = SessionLocal()
            try:
                if _has_running_worker(db):
                    pass  # one already running, wait
                else:
                    task = _claim_next_inbox_task(db)
                    if task:
                        # Run task in background; don't await — but we won't claim
                        # another until _has_running_worker returns False (process exits).
                        asyncio.create_task(_run_task(task.id))
            finally:
                db.close()
        except Exception as e:
            print(f"[worker] loop error: {e}")
        await asyncio.sleep(POLL_INTERVAL_S)


if __name__ == "__main__":
    # Allow running standalone for debug
    asyncio.run(worker_loop())
