---
name: gw-repl
description: Execute local Python REPL code, run test suites, or orchestrate background CLI jobs and coding agents on the user's Windows PC through the persistent E:\gw-repl file-queue runtime. Use whenever the user asks to use gw-repl, run local tests or commands via the REPL runtime, inspect or manage gw-repl background jobs, or execute stateful local Python tasks.
allowed-tools: client
---

# gw-repl

Use the persistent local Python REPL runtime at `E:\gw-repl` to execute stateful Python code, run shell commands, and manage long-running background jobs or CLI agents via an atomic file queue and synchronous waiter.

## When to Use

- The user asks to run code, tests, builds, or local workflows through `gw-repl`.
- A task benefits from persistent Python memory state across turns or non-blocking background job orchestration.
- The user asks to check status, read logs, or terminate background jobs managed by `gw-repl`.

## Core Workflow

1. Check worker liveness before submitting a task by reading `E:\gw-repl\state.json`. Confirm `heartbeat_epoch` is recent (within ~12 seconds). If `state.json` is missing or stale, tell the user to start `E:\gw-repl\start.bat` (or `python E:\gw-repl\worker.py`) and wait until they confirm.

2. Pick a unique `task_id` using the format `YYYYMMDD_HHMMSS_<short_slug>` (letters, digits, underscores only). Never reuse an existing `task_id`.

3. Write the Python payload to `E:\gw-repl\inbox\<task_id>.py` using `client:write_to_file`. The **last non-empty line** of the file MUST be exactly:

```python
# __GW_REPL_EOF__
```

`worker.py` ignores files until the final non-empty line matches `# __GW_REPL_EOF__` verbatim, so mid-file comments or strings containing that text will not trigger premature execution.

4. Wait synchronously for the result by running `wait.py` with `client:run_command`:

```powershell
python E:\gw-repl\wait.py <task_id> --timeout 30
```

5. Interpret the output and exit code:

- Exit code `0` (`STATUS: OK`): Task succeeded; inspect `STDOUT`, `STDERR`, and `RESULT` (the last expression evaluates automatically like Jupyter).
- Exit code `1` (`STATUS: ERROR`): Inspect `TRACEBACK` and fix or retry with a new `task_id`.
- Exit code `2` (`STATUS: TIMEOUT_STILL_RUNNING`): The task is still executing. Run `wait.py <task_id> --timeout 30` again, or inspect active background jobs listed in the output.
- Exit code `3` (`STATUS: WORKER_OFFLINE`): Ask the user to start `E:\gw-repl\start.bat`.

## Pre-injected REPL Helpers

These helpers are always available in the REPL global namespace without importing:

- `sh(cmd, cwd=None, timeout=60)` - Run a short synchronous PowerShell command and return `ShResult(code, stdout, stderr, elapsed)`. Keep `sh()` for fast commands (under 25 seconds).
- `spawn(name, cmd, cwd=None)` - Launch a long-running command, test suite, or CLI agent in the background without blocking the REPL. Streams combined output to `E:\gw-repl\logs\<job_id>.log` and returns `job_id`.
- `jobs()` - Return a list of all spawned background jobs with `id`, `status`, `pid`, `exit_code`, `elapsed_sec`, and `log_path`.
- `tail(job_id, lines=50)` - Return the last `N` lines of a background job's log.
- `kill(job_id)` - Force-terminate a background job's process tree.
- `cd(path)` / `cwd()` - Change or inspect the kernel's current working directory.
- `reset()` - Clear user-defined variables in the REPL namespace while keeping running background jobs alive.

## Gotchas

- Never run long-running commands (over 30 seconds) synchronously inside `sh()`, because `worker.py` executes REPL tasks sequentially and a long `sh()` call blocks the queue. Always use `spawn()` for long builds, full test suites, or sub-agents, then poll with `jobs()` and `tail()`.
- If `outbox/<task_id>.out.txt` reports `FULL_LOG: ...`, the output exceeded 24,000 characters and was truncated inline. Read the full log path directly if you need the middle lines.
- Always append `# __GW_REPL_EOF__` as the very last non-empty line, or the file will sit unprocessed in `inbox/`.
