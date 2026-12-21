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
description: Execute local Python REPL code, run test suites, or orchestrate background CLI jobs and coding agents on the user's PC through the persistent {root_str} multi-session runtime (via local client:* file queue or remote HTTPS /rpc bridge). Use whenever the user asks to use gw-repl, run local tests or commands via the REPL runtime, inspect or manage gw-repl background jobs, or execute stateful local Python tasks.
---

# gw-repl

Use the persistent local Python REPL runtime at `{root_str}` to execute stateful Python code across isolated parallel sessions, run shell commands, and manage long-running background jobs or CLI agents.

## Channel Selection

1. **Direct Local File Queue (`client:*` available)**:
   - Use when desktop `client:*` file and command tools are active in the current session.
2. **Remote `/rpc` Bridge (`client:*` unavailable — mobile, subagents, or compacted sessions)**:
   - Load `system:drive-find` via `lookup_skills`, locate the user's `gw_repl_bridge.json` in Google Drive, read the configured `rpc_url` and `rpc_token`, and send JSON `POST` requests to `/rpc` with `Authorization: Bearer <rpc_token>` (plus optional `CF-Access-Client-Id` / `CF-Access-Client-Secret` headers if configured) and the standard `Google-Agent` `User-Agent` header.
   - Supported JSON `POST /rpc` payloads:
     - Status snapshot: `{{"op": "status"}}`
     - Single or multi-session execution: `{{"op": "exec", "session": "default", "code": "...", "wait": true, "wait_timeout_sec": 45}}` or batch `{{"op": "exec", "tasks": [{{"session": "s1", "code": "..."}}, {{"session": "s2", "code": "..."}}], "wait": true, "wait_mode": "all", "wait_timeout_sec": 45}}`
     - Continuation / job wait (single call clamped to `<= 45s`; re-issue `op: "wait"` with `pending_tasks` whenever `status` is `"TIMEOUT_STILL_RUNNING"`): `{{"op": "wait", "task_ids": ["..."], "mode": "all", "timeout_sec": 45}}` or `{{"op": "wait", "job_id": "<id>", "match": "READY|PASSED", "until_output": true, "timeout_sec": 45}}`
     - Scoped file operations (restricted to `allowed_roots`): `{{"op": "fs_read", "path": "...", "offset": 0, "max_bytes": 524288}}`, `{{"op": "fs_write", "path": "...", "content": "..."}}`, and `{{"op": "fs_list", "path": "."}}`

## Local File-Queue Workflow (`client:*`)

1. Check worker liveness by reading `{root_str}\\state.json`. Confirm `heartbeat_epoch` is recent (within ~12 seconds) and `status` is not `stopped`. If missing or stale, ask the user to start `gw-repl tray` (or `start_tray.bat`).
2. Pick a unique `task_id` using `YYYYMMDD_HHMMSS_<short_slug>` (never reuse).
3. Write the Python payload to `{root_str}\\inbox\\<task_id>.py`. The **last non-empty line** MUST be:

```python
{sentinel}
```

Optional header directives at the top of the file:
- `# gw-repl: session=<name>` - Route to an isolated parallel session kernel (independent variables, `cwd`, `.venv`, and background jobs).
- `# gw-repl: timeout=120` - Override per-task hard timeout in seconds.
- `# gw-repl: python=C:\\path\\to\\project\\.venv\\Scripts\\python.exe` - Switch that session's isolated kernel subprocess to a project virtual environment.

4. Wait synchronously using local `gw-repl wait` via `client:run_command` (`WaitMsBeforeAsync=10000`). Avoid `sleep` polling loops:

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

## Pre-injected REPL Helpers

- `sh(cmd, cwd=None, timeout=60)` - Run a short synchronous shell command (`< 25s`) and return `ShResult(code, stdout, stderr, elapsed)`.
- `spawn(name, cmd, cwd=None, pty=False)` - Launch a long-running command, test suite, or interactive CLI agent (`pty=True`) in the background, streaming to `{root_str}\\logs\\<job_id>.log`.
- `send(job_id, text)` - Send stdin / interactive input (include `\\n` to submit) to a running job.
- `jobs()` / `tail(job_id, lines=50, since_last=False)` / `kill(job_id)` - Inspect jobs, read incremental logs, or terminate process tree.
- `cd(path)` / `cwd()` / `reset()` - Manage session working directory or clear user variables while keeping jobs alive.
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
