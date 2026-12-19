# gw-repl

Persistent local Python REPL runtime and background CLI/agent orchestrator driven by an atomic file queue (`inbox/` -> `running/` -> `outbox/` + `done/`), with an isolated kernel subprocess, hard-timeout auto-recovery, per-project virtual environment switching, and a Windows system tray UI.

## Installation

```powershell
# Minimal (zero dependencies, console mode)
py -3 -m pip install -e .

# Recommended (with Windows system tray + interactive PTY support)
py -3 -m pip install -e ".[all]"
```

## Quick Start

```powershell
# 1. Initialize workspace (creates config.toml, queue dirs, and portable SKILL.md)
gw-repl init --root E:\gw-repl

# 2. Check environment & optional dependencies
gw-repl doctor --root E:\gw-repl

# 3. Run in the Windows system tray (no console window)
gw-repl tray --root E:\gw-repl
# or double-click start_tray.bat

# Or run in console mode:
gw-repl start --root E:\gw-repl
# or double-click start.bat
```

## Root Directory Resolution

`gw-repl` never hardcodes a workspace path. It resolves the root in this order:
1. `--root <path>` CLI argument
2. `GW_REPL_ROOT` environment variable
3. Current working directory if it contains `config.toml` or `worker.py`
4. `~/.gw-repl`

## File-Queue Protocol

1. Write a `.py` file into `<root>/inbox/<task_id>.py` whose **last non-empty line** is exactly:
   ```python
   # __GW_REPL_EOF__
   ```
   Optional header directives at the top of the file:
   - `# gw-repl: timeout=60` — override hard task timeout (seconds); Supervisor force-kills and auto-respawns the kernel if exceeded.
   - `# gw-repl: python=C:\path\to\.venv\Scripts\python.exe` — switch the isolated kernel to a project's virtual environment before running.
2. Wait synchronously for the result:
   ```powershell
   gw-repl wait <task_id> --root <root> --timeout 30
   ```
3. Supervisor atomically moves the script `inbox/ -> running/ -> done/`, executes it in the isolated kernel subprocess, and atomically writes `outbox/<task_id>.out.txt`.

## Pre-injected REPL Helpers

- `sh(cmd, cwd=None, timeout=60)` — run a short synchronous shell command (`ShResult`).
- `spawn(name, cmd, cwd=None, pty=False)` — launch a non-blocking background job or interactive CLI agent (`pty=True` uses `pywinpty` on Windows) streaming output to `logs/<job_id>.log`.
- `send(job_id, text)` — send stdin/interactive input to a running background job.
- `jobs()` / `tail(job_id, lines=50)` / `kill(job_id)` — inspect status, read logs, terminate process tree.
- `cd(path)` / `cwd()` / `reset()` — manage working directory and clear user variables.

## Control Commands

```powershell
gw-repl status --root <root>
gw-repl pause --root <root>
gw-repl resume --root <root>
gw-repl restart-kernel --root <root>
gw-repl stop --root <root>
```
