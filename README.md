# gw-repl

Persistent local Python REPL runtime driven by an atomic file queue (`inbox/` -> `running/` -> `outbox/` + `done/`), built for AI-assisted local automation, test execution, and background process/agent orchestration.

## Quick Start

Run the worker in a normal Windows PowerShell / terminal window (or double-click `start.bat`):

```powershell
cd E:\gw-repl
python worker.py
```

## Protocol

1. Write a `.py` file into `E:\gw-repl\inbox\<task_id>.py` whose **last non-empty line** is exactly:
   ```python
   # __GW_REPL_EOF__
   ```
2. Wait synchronously for the result:
   ```powershell
   python E:\gw-repl\wait.py <task_id> --timeout 30
   ```
3. `worker.py` atomically moves the file to `running/`, executes it in the persistent Python REPL namespace, atomically writes `outbox/<task_id>.out.txt`, and archives the script to `done/`.

## Pre-injected REPL Helpers

- `sh(cmd, cwd=None, timeout=60)` - Run a synchronous PowerShell command and return `ShResult(code, stdout, stderr, elapsed)`.
- `spawn(name, cmd, cwd=None)` - Start a non-blocking background process or CLI agent; streams output to `logs/<job_id>.log` and returns `job_id`.
- `jobs()` - List all spawned background jobs and their status/PID/log path.
- `tail(job_id, lines=50)` - Read the last `N` lines of a background job's log.
- `kill(job_id)` - Terminate a background job's process tree.
- `cd(path)` / `cwd()` - Change or inspect the kernel's working directory.
- `reset()` - Clear user variables in the REPL namespace (keeps background jobs alive).
