# agent_tasks

Self-hosted kanban that orchestrates headless `claude -p` agents. Drop a task into the inbox, the worker spawns Claude in the background, watch it run.

> WARNING: This tool runs the Claude CLI with `--permission-mode bypassPermissions`. The agent has the same filesystem and network access as your shell. Read the Security section before deploying anywhere except your own localhost.

---

## Key Features

- **Atomic claims** — SQLite `BEGIN IMMEDIATE` prevents two workers from picking up the same task.
- **Async orchestration** — single-worker asyncio loop, polls the DB every 2 s, spawns one `claude -p` subprocess at a time.
- **Six-column kanban** — `inbox` → `working` → `review` → `done` / `failed` / `blocked`, drag-and-drop powered by SortableJS.
- **FastAPI control plane** — REST endpoints to enqueue, list, kill, delete, fetch logs.
- **Pre-spawn deny-list** — regex screen on the prompt rejects obvious destructive patterns (`rm -rf /`, `git push --force`, `DROP TABLE`, fork bombs, etc.) before the subprocess starts.
- **Per-task log archive** — every spawn writes stdout/stderr to `logs/task_<id>.log`, tail visible live in the UI.
- **30 min timeout** — runaway tasks get SIGTERM, then SIGKILL after 2 s, status flips to `failed`.
- **Orphan recovery** — restart sweeps stale `working` tasks to `failed`, no manual cleanup.
- **CWD allow-list** — task working directories are confined to `/home/beba/*` and `/tmp/*` (configurable in `main.py`).

---

## Architecture

```
   ┌───────────────┐     POST /api/tasks      ┌─────────────────────┐
   │  Browser UI   │ ───────────────────────▶ │      FastAPI        │
   │  (HTML + JS)  │ ◀─── GET /api/tasks ──── │   (main.py)         │
   └───────────────┘                          └──────────┬──────────┘
                                                         │
                                              SQLAlchemy │
                                                         ▼
                                              ┌─────────────────────┐
                                              │   SQLite (WAL)      │
                                              │   agent_tasks.db    │
                                              └──────────┬──────────┘
                                                         │
                            poll every 2 s,              │
                            BEGIN IMMEDIATE claim        │
                                                         ▼
                                              ┌─────────────────────┐
                                              │   Worker loop       │
                                              │   (worker.py)       │
                                              └──────────┬──────────┘
                                                         │
                                            subprocess.Popen
                                            start_new_session=True
                                                         ▼
                                              ┌─────────────────────┐
                                              │   claude -p         │
                                              │   (one at a time)   │
                                              └──────────┬──────────┘
                                                         │
                                                         ▼
                                              logs/task_<id>.log
```

---

## Quick Start

```bash
git clone https://github.com/Beba-ai-ml/agent_tasks.git
cd agent_tasks
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env  # optional, defaults are fine
./start.sh
# UI: http://127.0.0.1:8765
```

Requires the `claude` CLI binary on `PATH`. See [claude.com/code](https://claude.com/code).

---

## API

| Method | Endpoint | Body | Purpose |
|---|---|---|---|
| `GET` | `/api/tasks` | — | List all tasks |
| `POST` | `/api/tasks` | `{title, prompt, cwd?}` | Enqueue (lands in `inbox`) |
| `PATCH` | `/api/tasks/{id}/move` | `{to: status}` | Move via drag-drop (cannot land in `working`) |
| `POST` | `/api/tasks/{id}/kill` | — | SIGTERM the process group |
| `DELETE` | `/api/tasks/{id}` | — | Delete a finished task (not `working` / `inbox`) |
| `GET` | `/api/tasks/{id}/logs` | — | Full log, capped at last 200 KB |
| `GET` | `/api/health` | — | Liveness probe |

---

## Configuration

| Variable | Default | Purpose |
|---|---|---|
| `HOST` | `127.0.0.1` | Bind address |
| `PORT` | `8765` | HTTP port |

Source-level constants:

| Constant | File | Default |
|---|---|---|
| `POLL_INTERVAL_S` | `worker.py` | `2` |
| `TASK_TIMEOUT_S` | `worker.py` | `1800` (30 min) |
| `CLAUDE_BIN` | `worker.py` | `"claude"` |
| `ALLOWED_PREFIXES` | `main.py` | `("/home/beba", "/tmp")` |

---

## Security

This is a single-user localhost tool. The trust boundary is **"me, on my own machine"**.

What it does:

- Pre-spawn deny-list rejects obvious destructive prompts before `claude -p` starts.
- Pydantic validator confines task `cwd` to an explicit allow-list.
- Worker process group is killed on timeout, user-kill, or status change.
- Default bind is `127.0.0.1`.

What it does NOT do:

- The spawned `claude -p` runs with `--permission-mode bypassPermissions`. There is no runtime sandbox — Claude can read any file your user can read and run any command your shell can run. The shipped `hooks/deny_destructive.sh` is wired-up-ready but not yet attached to the spawned subprocess (see `.context/NIGHT_REPORT.md` in the source tree if you have it locally).
- No authentication. Anyone who can reach the HTTP port can enqueue tasks.
- No rate limiting.
- Setting `HOST=0.0.0.0` exposes RCE-as-a-service to your LAN. Don't.

If you want to harden this for multi-user / remote use you need (at minimum): auth, rate limiting, `--allowed-tools` allow-list passed to `claude -p`, a working PreToolUse hook, and probably a sandboxed UID per task.

---

## Project Layout

```
agent_tasks/
├── main.py             # FastAPI app, routes, lifespan
├── worker.py           # Background worker (asyncio loop + claude subprocess)
├── db.py               # SQLAlchemy models + SQLite engine (WAL mode)
├── start.sh            # uvicorn launcher
├── requirements.txt
├── .env.example
├── hooks/
│   └── deny_destructive.sh   # PreToolUse hook (smoke-tested, not yet wired)
├── static/
│   ├── index.html
│   ├── style.css
│   └── app.js
├── logs/               # task_<id>.log per task (gitignored)
├── DOCUMENTATION.md    # technical deep-dive
├── LICENSE
└── README.md
```

---

## Limitations (by design, MVP)

- One worker concurrently (singleton lock via `_has_running_worker`).
- 30 min hard cap per task.
- 200 KB log tail in `/api/tasks/{id}/logs`.
- No auth, no multi-user, no parallel workers.
- No cost tracking.
- Runtime PreToolUse hook script exists (`hooks/deny_destructive.sh`) but is not yet attached to spawned `claude -p` instances.

---

## License

MIT — see [LICENSE](LICENSE).
