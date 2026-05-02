# DOCUMENTATION — agent_tasks

Technical deep-dive. For a high-level overview see [README.md](README.md).

---

## 1. Architecture

agent_tasks is a single-process FastAPI app with three layers:

1. **HTTP layer** (`main.py`) — REST endpoints, request validation via Pydantic, static file serving for the kanban UI.
2. **Persistence layer** (`db.py`) — SQLAlchemy ORM over SQLite with WAL journaling. Single `tasks` table.
3. **Worker layer** (`worker.py`) — an asyncio coroutine launched by FastAPI's `lifespan` context manager. Polls the DB, atomically claims an inbox task, spawns `claude -p` as a subprocess, monitors it.

The worker runs **inside the same Python process** as the HTTP server — there is no separate daemon or message broker. The lifespan handler starts it on app startup and cancels it on shutdown.

```
asyncio event loop (uvicorn)
├── HTTP request handlers (FastAPI)
└── worker_loop()  ← single background task
    └── _run_task(task_id)  ← spawned per claimed inbox task
        └── subprocess.Popen("claude", "-p", ..., start_new_session=True)
```

---

## 2. Module Reference

### 2.1 `db.py`

SQLAlchemy setup. ~70 lines.

**Module constants**

- `BASE_DIR` — project root (resolved from `__file__`).
- `DB_PATH` — `<BASE_DIR>/agent_tasks.db`.
- `LOGS_DIR` — `<BASE_DIR>/logs`, created at import time.
- `STATUSES` — `{"inbox", "working", "review", "done", "failed", "blocked"}`.

**Engine**

```python
engine = create_engine(
    f"sqlite:///{DB_PATH}",
    connect_args={"check_same_thread": False, "timeout": 30},
    pool_pre_ping=True,
)
```

A `connect` event listener enables WAL mode and `synchronous=NORMAL` on every new connection.

**Class `Task(Base)`**

| Column | Type | Notes |
|---|---|---|
| `id` | `Integer PK autoincrement` | |
| `title` | `String(200)` | non-null |
| `prompt` | `Text` | non-null, full prompt sent to Claude |
| `cwd` | `String(500)` | working dir for the subprocess, default `/home/beba` |
| `status` | `String(20)` | indexed, default `inbox` |
| `pid` | `Integer` | nullable, set after spawn |
| `exit_code` | `Integer` | nullable |
| `last_log_line` | `Text` | nullable, capped at 500 chars |
| `log_path` | `String(500)` | absolute path to `task_<id>.log` |
| `created_at` | `DateTime` | UTC, set at insert |
| `started_at` | `DateTime` | UTC, set on claim |
| `finished_at` | `DateTime` | UTC, set on completion |

**Functions**

- `init_db()` — `Base.metadata.create_all(engine)`. Idempotent.
- `get_db()` — generator yielding a `SessionLocal()`. Not used; routes open sessions explicitly.

### 2.2 `main.py`

FastAPI application. ~225 lines.

**Lifespan (`lifespan`)**

On startup: `init_db()`, `cleanup_orphans()`, then schedule `worker_loop()` as a background task. On shutdown: cancel the worker task and await its `CancelledError`.

**Pydantic schemas**

- `TaskCreate` — `title` (1–200), `prompt` (≥1), `cwd` (default `/home/beba`).
  - `cwd` validator resolves the path with `Path.resolve(strict=False)` then asserts it sits under one of `("/home/beba", "/tmp")`. Returns the resolved path.
- `TaskMove` — `to: str`, must be in `STATUSES`.

**Routes**

| Method | Path | Handler | Notes |
|---|---|---|---|
| `GET` | `/` | `index()` | Returns `static/index.html`. |
| `GET` | `/api/tasks` | `list_tasks()` | All tasks ordered by `created_at DESC`. |
| `POST` | `/api/tasks` | `create_task(body: TaskCreate)` | Inserts a new task in `inbox`. Returns serialized task with `201`. |
| `PATCH` | `/api/tasks/{id}/move` | `move_task(id, body: TaskMove)` | Rejects manual moves into `working`. Rejects moves out of `working` unless target is `failed`. Sets `finished_at` if moving to `done`/`failed`. |
| `POST` | `/api/tasks/{id}/kill` | `kill_task(id)` | `os.killpg(os.getpgid(pid), SIGTERM)`. Worker loop observes the exit and updates status. |
| `DELETE` | `/api/tasks/{id}` | `delete_task(id)` | Refuses to delete `working` or `inbox` tasks. |
| `GET` | `/api/tasks/{id}/logs` | `get_logs(id)` | Reads `log_path`, caps response at last 200 000 bytes. |
| `GET` | `/api/health` | `health()` | `{"ok": true, "ts": <iso>}`. Note: does not verify worker liveness. |

**Helper**

`_serialize(task)` — dict for JSON response. Computes `elapsed_s` from `started_at`/`finished_at` (or `now()` if still running).

### 2.3 `worker.py`

Worker daemon. ~285 lines.

**Module constants**

- `POLL_INTERVAL_S = 2` — seconds between loop iterations.
- `TASK_TIMEOUT_S = 1800` — 30 minutes.
- `CLAUDE_BIN = "claude"` — resolved via `PATH`.
- `DENY_PATTERNS` — list of compiled regexes:
  - `rm -rf` outside `/home/beba/agent_tasks` and `/tmp/`
  - `git push --force` / `-f`
  - `DROP TABLE/DATABASE/SCHEMA`
  - `sudo shutdown/reboot/halt/poweroff`
  - bare `shutdown/reboot/halt/poweroff`
  - classic fork bomb `:(){ :|:& };:`

**Functions**

`screen_prompt(prompt: str) -> str | None`
Pre-spawn deny check. Returns the violation reason, or `None` if the prompt passes.

`_claim_next_inbox_task(db) -> Task | None`
Atomic claim. Issues `BEGIN IMMEDIATE` to take a write lock, selects the oldest `inbox` task, flips it to `working`, sets `started_at = now`, commits. Two concurrent workers cannot double-claim because `BEGIN IMMEDIATE` serializes writers.

`cleanup_orphans()`
Called once on startup. Marks every `working` row as `failed` with an explanatory `last_log_line`. Used because PIDs can be recycled by unrelated processes after a crash, so checking `pid` liveness is unreliable.

`_has_running_worker(db) -> bool`
Single-worker lock — `True` if any task is in `working`. Combined with `cleanup_orphans` at startup, this guarantees the lock reflects a real spawned process during normal operation.

`_pid_alive(pid: int) -> bool`
`os.kill(pid, 0)` probe. Currently unused; the loop tracks the subprocess via `proc.poll()`.

`_tail_last_line(path: Path) -> str`
Cheap tail: seeks to the last 4 KB, reads, returns the last non-empty line capped at 500 chars. Used to update `last_log_line` for live UI display.

`_run_task(task_id: int)` *(async)*
The full lifecycle of one task:

1. Re-screen the prompt (`DENY_PATTERNS`); flip to `failed` if violated.
2. Verify `cwd` exists.
3. Open `logs/task_<id>.log`, write a header (cmd, cwd, timestamps).
4. `subprocess.Popen("claude", "-p", prompt, "--permission-mode", "bypassPermissions", "--output-format", "text", cwd=cwd, stdout=log_f, stderr=STDOUT, start_new_session=True)`.
5. Loop with `await asyncio.sleep(2)`:
   - `proc.poll()` — exit if returned.
   - Timeout check — at `TASK_TIMEOUT_S`, SIGTERM the pgroup, sleep 2 s, SIGKILL if still alive.
   - Refresh DB row — if the user moved it out of `working` (e.g. via the kill endpoint or a drag), SIGTERM the pgroup and exit the monitor loop.
   - Update `last_log_line` from the log tail.
6. Final status: `review` if exit 0, otherwise `failed`. Sets `finished_at` and `exit_code`.

`worker_loop()` *(async)*
Forever:
1. If a task is already `working`, idle for 2 s.
2. Otherwise `_claim_next_inbox_task`, then `asyncio.create_task(_run_task(task.id))`.
3. Sleep `POLL_INTERVAL_S` regardless.

Exceptions are logged but do not break the loop.

### 2.4 `static/app.js`

Vanilla-JS frontend. ~305 lines.

- 6 columns rendered once into `#board`. Each column hosts a SortableJS instance grouped under `'kanban'`.
- `pollLoop()` — recursive `setTimeout` (not `setInterval`, to avoid overlap on slow networks). Calls `loadAndRender()` every 2 s.
- `loadAndRender()` skips work while a drag is in progress, and only re-renders if the JSON payload changed.
- Drag-drop fires `PATCH /api/tasks/{id}/move`. On 4xx the UI alerts and reloads.
- Click on a card opens the modal with full logs and auto-refreshes every 2 s. A 250 ms grace window after `dragend` suppresses click-through.
- Kill / Delete buttons in the modal toggle visibility based on task status.

### 2.5 `static/index.html` + `static/style.css`

Static markup and a dark-themed stylesheet (Linear/Notion palette). No build step. SortableJS is pulled from a public CDN.

### 2.6 `start.sh`

Bash launcher. Reads `HOST` (default `127.0.0.1`) and `PORT` (default `8765`) from environment, execs `uvicorn main:app` from the project venv. Errors out with a hint if `.venv` is missing.

### 2.7 `hooks/deny_destructive.sh`

Bash PreToolUse hook conforming to the Claude Code hook contract:

- Reads JSON from stdin, extracts `.tool_input.command` (via `jq` if present, else regex fallback).
- Exits `2` to block (Claude Code reads stderr and surfaces it), `0` to allow.
- Blocks: `rm -rf` outside allowed paths, `git push --force/-f`, `DROP TABLE/DATABASE/SCHEMA`, `shutdown/reboot/halt/poweroff`, `sudo`, fork bomb, `dd of=/dev/...`, `mkfs`, `chmod 777` on system paths, redirects to `/dev/sd*`.

Note: this script is shipped and smoke-tested but not yet wired into the spawned `claude -p` instances. Wiring it requires either a project-local `.claude/settings.json` in the task's cwd, the `--settings` flag, or `CLAUDE_CONFIG_DIR` — see the README's Security section.

---

## 3. Database Schema

Single table, single index.

```sql
CREATE TABLE tasks (
    id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
    title VARCHAR(200) NOT NULL,
    prompt TEXT NOT NULL,
    cwd VARCHAR(500) NOT NULL DEFAULT '/home/beba',
    status VARCHAR(20) NOT NULL DEFAULT 'inbox',
    pid INTEGER,
    exit_code INTEGER,
    last_log_line TEXT,
    log_path VARCHAR(500),
    created_at DATETIME NOT NULL,
    started_at DATETIME,
    finished_at DATETIME
);

CREATE INDEX ix_tasks_status ON tasks (status);
```

PRAGMAs set on every connection: `journal_mode=WAL`, `synchronous=NORMAL`, `foreign_keys=ON`.

Allowed `status` values are enforced at the application layer (in `STATUSES` and via Pydantic). The column is not a `CHECK CONSTRAINT` because SQLAlchemy + SQLite has historically silent-dropped invalid values rather than raising — easier to enforce in Python.

---

## 4. Worker Loop in Detail

### 4.1 Atomic claim

```python
db.execute(text("BEGIN IMMEDIATE"))   # acquires write lock
task = db.query(Task).filter(Task.status == "inbox") \
                     .order_by(Task.created_at.asc()).first()
task.status = "working"
task.started_at = datetime.utcnow()
db.commit()                            # releases lock
```

`BEGIN IMMEDIATE` is the SQLite analogue of `SELECT ... FOR UPDATE`. Other writers block until the commit. The pattern guarantees a task is claimed by exactly one worker, even if multiple worker processes were running (currently not supported, but future-proof).

### 4.2 Subprocess management

```python
proc = subprocess.Popen(
    ["claude", "-p", prompt,
     "--permission-mode", "bypassPermissions",
     "--output-format", "text"],
    cwd=cwd,
    stdout=log_f,
    stderr=subprocess.STDOUT,
    env={**os.environ, "AGENT_TASKS_WORKER": "1"},
    start_new_session=True,
)
```

- `start_new_session=True` puts the child in a new process group, so `os.killpg(os.getpgid(pid), SIGTERM)` reaches the entire subtree (modulo children that re-`setsid` themselves).
- `stderr=STDOUT` merges streams into the per-task log.
- The `AGENT_TASKS_WORKER=1` env var is a marker for nested Claude instances to detect they're running inside the orchestrator.

### 4.3 Termination paths

- **Normal exit** — `proc.poll()` returns. Status flips to `review` (exit 0) or `failed` (anything else).
- **Timeout** — at `TASK_TIMEOUT_S`, SIGTERM the process group, sleep 2 s, SIGKILL if still alive. Status `failed`, `exit_code = -9`.
- **User kill** — `POST /api/tasks/{id}/kill` issues SIGTERM. The monitor loop notices the exit, runs the normal-exit path.
- **External status change** — if a `PATCH /move` flips status away from `working`, the monitor loop sees it on the next refresh and SIGTERMs the process group.

### 4.4 Orphan cleanup

If the FastAPI process dies mid-run, the subprocess may keep running (it's in its own session). On restart, `cleanup_orphans()` flips every `working` row to `failed` because the original supervising loop is gone. The orphan subprocess continues until it exits naturally — no automatic adoption.

---

## 5. API Contract

All endpoints return JSON. Errors use FastAPI's standard `{"detail": "..."}` envelope.

### 5.1 `GET /api/tasks`

Returns a list of task objects ordered by `created_at DESC`. Each object:

```json
{
  "id": 1,
  "title": "Hello world test",
  "prompt": "...",
  "cwd": "/tmp",
  "status": "review",
  "pid": 85999,
  "exit_code": 0,
  "last_log_line": "Done.",
  "created_at": "2026-05-02T02:50:00",
  "started_at": "2026-05-02T02:50:02",
  "finished_at": "2026-05-02T02:50:10",
  "elapsed_s": 8
}
```

### 5.2 `POST /api/tasks`

Body:

```json
{
  "title": "string, 1..200",
  "prompt": "string, ≥1",
  "cwd": "string, optional, default /home/beba"
}
```

Returns `201` and the serialized task. `cwd` is resolved and confined to `/home/beba/*` or `/tmp/*`; otherwise `422`.

### 5.3 `PATCH /api/tasks/{id}/move`

Body: `{"to": "inbox|review|done|failed|blocked"}`. Refuses `"working"` (worker controls that column) and refuses moves out of `working` to anything except `failed`.

### 5.4 `POST /api/tasks/{id}/kill`

`400` if the task is not running. Otherwise SIGTERMs the process group and returns `{"ok": true}`. Status flip happens asynchronously when the worker observes the exit.

### 5.5 `DELETE /api/tasks/{id}`

`400` if the task is `working` or `inbox`. Otherwise removes the row (log file on disk is preserved).

### 5.6 `GET /api/tasks/{id}/logs`

Returns `{"id": <id>, "log": "<contents>"}`. Capped at the last 200 000 bytes; truncated content is prefixed with `...[truncated]...\n`.

### 5.7 `GET /api/health`

`{"ok": true, "ts": "<iso8601>"}`. Liveness only — does not verify the worker loop is making progress.

---

## 6. Frontend Polling Strategy

- One global poll loop at 2 s using recursive `setTimeout`. `setInterval` was rejected because slow `fetch` calls overlap when the network stalls.
- Skip render when a SortableJS drag is in progress (`isDragging` flag set in `onStart`/`onEnd`).
- Skip render when the JSON payload is unchanged (`lastTasksJson` cache).
- The modal opens its own 2 s log refresh interval, cleared on close.
- Click suppression: 250 ms after `dragend`, card clicks are ignored to prevent "drop opens modal" misfires.

---

## 7. Known Limitations

- Single worker only. Adding parallel workers would require splitting the singleton lock per slot or using a more granular row-level claim.
- No structured per-event log — only flat per-task text files.
- The PreToolUse hook script is not yet attached to spawned `claude -p` instances; the only runtime defense is the pre-spawn prompt regex.
- `os.killpg` does not reach grandchildren that re-`setsid`. A `psutil`-based recursive child sweep would close that gap.
- `PID` reuse race in `kill_task`: between reading `t.pid` and `os.killpg`, the subprocess could exit and the PID could be reassigned to an unrelated process. Single-user localhost mitigates but does not eliminate this.
- `/api/health` reports OK even if the worker loop has crashed silently. A "last loop tick" timestamp would close that gap.
