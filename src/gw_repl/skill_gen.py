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
    wait_cmd = f'gw-repl wait <task_id> --root "{root_str}" --timeout 30'
    fallback_wait = f'{py_cmd} "{root_dir.resolve() / "wait.py"}" <task_id> --root "{root_str}" --timeout 30'

    return f"""---
name: gw-repl
description: Execute local Python REPL code, run test suites, or orchestrate background CLI jobs and coding agents on the user's PC through the persistent {root_str} file-queue runtime. Use whenever the user asks to use gw-repl, run local tests or commands via the REPL runtime, inspect or manage gw-repl background jobs, or execute stateful local Python tasks.
allowed-tools: client
---

# gw-repl

Use the persistent local Python REPL runtime at `{root_str}` to execute stateful Python code, run shell commands, and manage long-running background jobs or CLI agents via an atomic file queue and synchronous waiter.

## When to Use

- The user asks to run code, tests, builds, or local workflows through `gw-repl`.
- A task benefits from persistent Python memory state across turns or non-blocking background job orchestration.
- The user asks to check status, read logs, or terminate background jobs managed by `gw-repl`.

## Core Workflow

1. Check worker liveness before submitting a task by reading `{root_str}\\state.json` (or `state.json` inside the root folder). Confirm `heartbeat_epoch` is recent (within ~12 seconds) and `status` is not `stopped`. If missing or stale, ask the user to start `gw-repl tray` (or `start_tray.bat` / `start.bat`).

2. Pick a unique `task_id` using the format `YYYYMMDD_HHMMSS_<short_slug>` (letters, digits, underscores only). Never reuse an existing `task_id`.

3. Write the Python payload to `{root_str}\\inbox\\<task_id>.py`. The **last non-empty line** of the file MUST be exactly:

```python
{sentinel}
```

Optional header directives at the top of the file:

- `# gw-repl: timeout=60` - Override per-task hard timeout in seconds (supervisor kills and respawns the kernel if exceeded).
- `# gw-repl: python=C:\\path\\to\\project\\.venv\\Scripts\\python.exe` - Switch the isolated kernel subprocess to a project-specific virtual environment before running.

4. Wait synchronously for the result:

```powershell
{wait_cmd}
```

(Or directly via script: `{fallback_wait}`)

5. Interpret the output and exit code:

- Exit code `0` (`STATUS: OK`): Task succeeded; inspect `STDOUT`, `STDERR`, and `RESULT` (the last expression evaluates automatically).
- Exit code `1` (`STATUS: ERROR` or `STATUS: TIMEOUT_KILLED`): Inspect `TRACEBACK` or timeout note and retry with a new `task_id`.
- Exit code `2` (`STATUS: TIMEOUT_STILL_RUNNING`): Task is still executing; run `wait` again or inspect active jobs.
- Exit code `3` (`STATUS: WORKER_OFFLINE`): Ask the user to launch `gw-repl tray` or `start.bat`.

## Pre-injected REPL Helpers

These helpers are always available in the REPL global namespace without importing:

- `sh(cmd, cwd=None, timeout=60)` - Run a short synchronous shell command and return `ShResult(code, stdout, stderr, elapsed)`. Keep `sh()` for fast commands (under 25 seconds).
- `spawn(name, cmd, cwd=None, pty=False)` - Launch a long-running command, test suite, or interactive CLI agent (`pty=True`) in the background. Streams output to `{root_str}\\logs\\<job_id>.log` and returns `job_id`.
- `send(job_id, text)` - Send stdin or interactive input (include `\\n` to submit) to a running background job.
- `jobs()` - Return a list of all spawned background jobs with `id`, `status`, `pid`, `exit_code`, `elapsed_sec`, and `log_path`.
- `tail(job_id, lines=50)` - Return the last `N` lines of a background job's log.
- `kill(job_id)` - Force-terminate a background job's process tree.
- `cd(path)` / `cwd()` - Change or inspect the kernel's current working directory.
- `reset()` - Clear user-defined variables in the REPL namespace while keeping running background jobs alive.

## Gotchas

- Never run long-running commands (over 30 seconds) synchronously inside `sh()`. Always use `spawn()` for long builds, full test suites, or sub-agents, then poll with `jobs()` and `tail()`.
- If `outbox/<task_id>.out.txt` reports `FULL_LOG: ...`, the output exceeded the inline limit and was truncated. Read the full log path directly if you need the middle lines.
- Always append `{sentinel}` as the very last non-empty line, or the file will sit unprocessed in `inbox/`.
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
