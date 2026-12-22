from __future__ import annotations

from pathlib import Path

from gw_repl import EOF_SENTINEL
from gw_repl.config import detect_cli_python_cmd


def render_skill_markdown(
    root_dir: Path,
    python_cmd: str | None = None,
    sentinel: str = EOF_SENTINEL,
) -> str:
    root_str = str(root_dir.resolve())
    py_cmd = python_cmd or detect_cli_python_cmd()
    wait_cmd = f'gw-repl wait <task_id> --root "{root_str}" --timeout 60'
    fallback_wait = f'{py_cmd} "{root_dir.resolve() / "wait.py"}" <task_id> --root "{root_str}" --timeout 60'

    return f"""---
name: gw-repl
description: Execute local Python PTC scripts, run test suites, or orchestrate background CLI jobs and coding agents on the user's PC through the persistent {root_str} multi-session runtime (zero-popup local client:* queue, zero-popup 1P Google Drive API bus, or HTTPS /rpc bridge). Use whenever the user asks to use gw-repl, run local tests or commands via the REPL runtime, inspect or manage gw-repl background jobs, or execute stateful local Python tasks.
---

# gw-repl

Use the persistent local Python REPL & Programmatic Tool Calling (PTC) runtime at `{root_str}` to explore codebases, run stateful Python scripts across isolated parallel sessions, and orchestrate long-running background jobs or CLI agents while keeping raw logs out of chat context.

## 3-Tier Zero-Popup Channel Selection

1. **Tier 1 — Direct Local File Queue (`client:*` available, 0 popups, fastest)**:
   - Use whenever desktop `client:*` file tools are active in the current session.
2. **Tier 2 — 1P Google Drive API Message Bus (`client:*` unavailable, 0 popups)**:
   - Preferred zero-popup fallback when `client:*` is unavailable (mobile, compacted sessions, or disconnected desktop). Uses only 1P Google Drive tools (`system:drive-find` + `system:drive-organize`) — never invokes cloud bash.
   - Locate the private `.gw-repl-bus` folder in Google Drive (`title = '.gw-repl-bus' and mimeType = 'application/vnd.google-apps.folder'`). Optionally read `heartbeat.json` inside it to confirm the local PC is online.
   - Submit a request by creating `req_<task_id>.json` inside `.gw-repl-bus` with `mime_type="application/json"` containing any `/rpc` payload (`status`, `exec`, `wait`, `fs_read`, `fs_write`, `fs_list`, `control`).
   - Read the response by searching for `title = 'res_<task_id>.json' and parentId = '<bus_folder_id>'` and reading its content.
3. **Tier 3 — Remote HTTPS `/rpc` Bridge (External agents / Linux servers / unattended automation)**:
   - Load `system:drive-find`, read `gw_repl_bridge.json` from Google Drive for `rpc_url` and `rpc_token`, and `POST /rpc` with `Authorization: Bearer <rpc_token>` (plus optional Cloudflare Access headers) and the `Google-Agent` `User-Agent`.
   - Supported JSON payloads (shared by Tier 2 Drive Bus and Tier 3 `/rpc`):
     - Status: `{{"op": "status"}}`
     - Single or multi-session execution: `{{"op": "exec", "session": "default", "code": "...", "wait": true, "wait_timeout_sec": 45}}` or batch `{{"op": "exec", "tasks": [{{"session": "s1", "code": "..."}}, {{"session": "s2", "code": "..."}}], "wait": true, "wait_mode": "all", "wait_timeout_sec": 45}}`
     - Continuation / job wait (clamped `<= 45s`; re-issue `op: "wait"` with `pending_tasks` if `TIMEOUT_STILL_RUNNING`): `{{"op": "wait", "task_ids": ["..."], "mode": "all", "timeout_sec": 45}}` or `{{"op": "wait", "job_id": "<id>", "match": "READY|PASSED", "until_output": true, "timeout_sec": 45}}`
     - Scoped file ops (restricted to `allowed_roots`): `{{"op": "fs_read", "path": "...", "offset": 0, "max_bytes": 524288}}`, `{{"op": "fs_write", "path": "...", "content": "..."}}`, `{{"op": "fs_list", "path": "."}}`

## Local File-Queue Workflow (Tier 1)

1. Check worker liveness by reading `{root_str}\\state.json`. Confirm `heartbeat_epoch` is recent (within ~12 seconds) and `status` is not `stopped`. If missing or stale, ask the user to start `gw-repl tray` (or `start_tray.bat`).
2. Pick a unique `task_id` using `YYYYMMDD_HHMMSS_<short_slug>` (never reuse).
3. Write the Python payload to `{root_str}\\inbox\\<task_id>.py`. The **last non-empty line** MUST be:

```python
{sentinel}
```

Optional header directives at the top of the file:
- `# gw-repl: session=<name>` - Route to an isolated parallel session kernel (independent variables, `cwd`, `.venv`, and background jobs).
- `# gw-repl: timeout=120` - Override per-task hard timeout in seconds.
- `# gw-repl: python=C:\\path\\to\\project\\.venv\\Scripts\\python.exe` - Switch that session's kernel subprocess to a project virtual environment.

4. Wait synchronously using local `gw-repl wait` via `client:run_command` (`WaitMsBeforeAsync=10000`):

```powershell
{wait_cmd}
```

(Or directly via script: `{fallback_wait}`)

Additional local wait modes:
- Multi-task race or barrier: `gw-repl wait --any <id1> <id2> --root "{root_str}" --timeout 60` or `--all`
- Background job wait: `gw-repl wait --job <job_id> --match "READY|PASSED|FAILED" --root "{root_str}" --timeout 30` (or `--until-output`)

5. Exit codes:
- `0` (`STATUS: OK`, `JOB_DONE`, `MATCHED`, `NEW_OUTPUT`): Succeeded.
- `1` (`STATUS: ERROR`, `TIMEOUT_KILLED`, `JOB_FAILED`): Inspect `TRACEBACK` or log tail.
- `2` (`STATUS: TIMEOUT_STILL_RUNNING`): Still executing; call `gw-repl wait` again.
- `3` (`STATUS: WORKER_OFFLINE`): Ask the user to launch `gw-repl tray`.

## MiniMax-Style PTC Helpers (Pre-injected in Every Kernel & under `tools.*`)

**When to use PTC vs. native `client:*` tools**:
- When `client:*` is active and you only need to read or edit 1–5 known files verbatim, use native `client:view_file` / `client:replace_file_content` directly (1 round-trip).
- Use a single PTC Python script for multi-hop search/filtering across many files, AST analysis, bulk edits + immediate test runs, log digestion, or any remote Tier 2 Drive Bus / Tier 3 `/rpc` execution.

- **Codebase & File Primitives**:
  - `tree(path=".", max_depth=3, max_entries=200)` - Compact directory tree skipping `.git`, `node_modules`, `__pycache__`, `.venv`.
  - `find(pattern="*", path=".", max_results=200)` - Glob file finder relative to `path`.
  - `grep(pattern, path=".", glob=None, max_matches=100, context=0)` - Fast regex search (uses `rg` when available, pure-Python fallback) returning `GrepMatch(path, line, text)`.
  - `outline(path)` - Structural skeleton (Python AST classes/defs with `Lstart-Lend`, JS/TS/Rust/Go/C-like symbols, or Markdown headings).
  - `read(path, start=1, end=None, max_lines=200)` - Numbered bounded line-span reader with pagination hints.
  - `batch_read(paths, max_lines=120, max_workers=8, max_total_chars=20000, base_dir=None)` - Concurrent multi-file reader with per-file error capture and total output budgeting.
  - `parallel(fn, items, max_workers=8, return_exceptions=False)` - Order-preserving thread-pool mapper for concurrent local I/O or analysis.
  - `edit(path, old, new, replace_all=False, dry_run=False)` - Atomic unique-match surgical edit returning a unified diff preview.
  - `write(path, content)` / `digest(text, max_chars=4000)` - Atomic UTF-8 write and line-aware head+tail output compression.
- **Session Store (`ptcStore`)**:
  - `store(key, value, persist=False)` / `load(key, default=None)` / `store_keys()` / `store_del(key)` / `store_clear()` - Keep heavy intermediate datasets out of chat context (optional JSON disk persistence across restarts).
- **Reusable Scripts (`ptcScripts`)**:
  - `save_script(name, code, desc="")` / `run_script(name, **kwargs)` / `list_scripts()` / `read_script(name)` / `del_script(name)` - Persist syntax-checked workflows under `{root_str}\\scripts\\`.
- **Shell & Background Jobs**:
  - `sh(cmd, cwd=None, timeout=60)` / `spawn(name, cmd, cwd=None, pty=False)` / `send(job_id, text)` / `jobs()` / `tail(job_id, lines=50, since_last=False)` / `kill(job_id)` / `cd(path)` / `cwd()` / `reset()`.
"""


def write_skill_file(
    root_dir: Path,
    python_cmd: str | None = None,
    sentinel: str = EOF_SENTINEL,
) -> Path:
    skill_path = root_dir / "skills" / "gw-repl" / "SKILL.md"
    skill_path.parent.mkdir(parents=True, exist_ok=True)
    skill_path.write_text(
        render_skill_markdown(root_dir=root_dir, python_cmd=python_cmd, sentinel=sentinel),
        encoding="utf-8",
    )
    return skill_path
