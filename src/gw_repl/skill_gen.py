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
description: Execute local Python REPL code, run test suites, or orchestrate background CLI jobs and coding agents on the user's PC through the persistent {root_str} file-queue runtime. Use whenever the user asks to use gw-repl, run local tests or commands via the REPL runtime, inspect or manage gw-repl background jobs, or execute stateful local Python tasks.
allowed-tools: client
---

# gw-repl

Use the persistent local Python REPL runtime at `{root_str}` to execute stateful Python code, run shell commands, and manage long-running background jobs or CLI agents via an atomic file queue and synchronous waiter.

## When to Use

- The user asks to run code, tests, builds, or local workflows through `gw-repl`.
- A task benefits from persistent Python memory state across turns or non-blocking background job orchestration.
- The user asks to check status, read logs, or terminate background jobs managed by `gw-repl`.
- Only works while the user's desktop client is connected (mobile sessions cannot directly access local folders).

## Core Workflow

1. Check worker liveness before submitting a task by reading `{root_str}\\state.json`. Confirm `heartbeat_epoch` is recent (within ~12 seconds) and `status` is not `stopped`. If missing or stale, ask the user to start `gw-repl tray` (or `start_tray.bat` / `start.bat`).

2. Pick a unique `task_id` using the format `YYYYMMDD_HHMMSS_<short_slug>` (letters, digits, underscores only). Never reuse an existing `task_id`.

3. Write the Python payload to `{root_str}\\inbox\\<task_id>.py`. The **last non-empty line** of the file MUST be exactly:

```python
{sentinel}
```

Optional header directives at the top of the file:

- `# gw-repl: session=<name>` - Route this task to an isolated parallel session kernel (independent variables, `cwd`, `.venv`, and background jobs). Use a session name per chat or project when running multiple concurrent Gemini sessions.
- `# gw-repl: timeout=120` - Override per-task hard timeout in seconds (supervisor kills and respawns that session's kernel if exceeded).
- `# gw-repl: python=C:\\path\\to\\project\\.venv\\Scripts\\python.exe` - Switch that session's isolated kernel subprocess to a project-specific virtual environment before running.

4. Wait synchronously using local `gw-repl wait` via `client:run_command` (set `WaitMsBeforeAsync=10000`). **Never use cloud sandbox `sleep` loops to poll `outbox/` or `logs/`**, because blind `sleep` wastes time and may trigger cloud approval prompts, while `gw-repl wait` exits within 50ms of completion:

```powershell
{wait_cmd}
```

(Or directly via script: `{fallback_wait}`)

Additional local wait modes (all zero-waste early-return):

- Multi-task race (returns as soon as any task finishes): `gw-repl wait --any <id1> <id2> --root "{root_str}" --timeout 60`
- Multi-task barrier (waits for all tasks): `gw-repl wait --all <id1> <id2> --root "{root_str}" --timeout 120`
- Wait for a background `spawn()` job to finish: `gw-repl wait --job <job_id> --root "{root_str}" --timeout 60`
- Wait for a background job log to match regex or emit new output: `gw-repl wait --job <job_id> --match "READY|PASSED|FAILED" --root "{root_str}" --timeout 30` (or `--until-output`)

If `client:run_command` backgrounds `gw-repl wait` after 10 seconds, immediately call `client:command_status` with `WaitDurationSeconds=45`. It returns early the instant `gw-repl wait` exits.

5. Interpret the output and exit code:

- Exit code `0` (`STATUS: OK`, `STATUS: JOB_DONE`, `STATUS: MATCHED`, or `STATUS: NEW_OUTPUT`): Succeeded.
- Exit code `1` (`STATUS: ERROR`, `STATUS: TIMEOUT_KILLED`, or `STATUS: JOB_FAILED`): Inspect `TRACEBACK` or log tail and fix or retry with a new `task_id`.
- Exit code `2` (`STATUS: TIMEOUT_STILL_RUNNING`): Still executing; call `gw-repl wait` again or inspect active jobs.
- Exit code `3` (`STATUS: WORKER_OFFLINE`): Ask the user to launch `gw-repl tray` or `start_tray.bat`.

## Pre-injected REPL Helpers

These helpers are always available in each session's REPL global namespace without importing:

- `sh(cmd, cwd=None, timeout=60)` - Run a short synchronous shell command and return `ShResult(code, stdout, stderr, elapsed)`. Keep `sh()` for fast commands (under 25 seconds).
- `spawn(name, cmd, cwd=None, pty=False)` - Launch a long-running command, test suite, or interactive CLI agent (`pty=True`) in the background. Streams output to `{root_str}\\logs\\<job_id>.log` and returns `job_id`.
- `send(job_id, text)` - Send stdin or interactive input (include `\\n` to submit) to a running background job.
- `jobs()` - Return a list of all spawned background jobs in this session with `id`, `status`, `pid`, `exit_code`, `elapsed_sec`, and `log_path`.
- `tail(job_id, lines=50, since_last=False)` - Return the last `N` lines of a job log, or only newly appended bytes when `since_last=True`.
- `kill(job_id)` - Force-terminate a background job's process tree.
- `cd(path)` / `cwd()` - Change or inspect this session's working directory.
- `reset()` - Clear user-defined variables in this session's namespace while keeping running background jobs alive.

## Gotchas

- Never run long-running commands (over 30 seconds) synchronously inside `sh()`. Use `spawn()` and then `gw-repl wait --job <job_id>` (or `--match`) so the session kernel stays responsive.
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
