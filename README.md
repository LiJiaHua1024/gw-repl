# gw-repl

Persistent local Python REPL runtime and background CLI/agent orchestrator driven by an atomic file queue (`inbox/` -> `running/` -> `outbox/` + `done/`), with multi-session parallel isolated kernel subprocesses, hard-timeout auto-recovery, per-project virtual environment switching, rich synchronous wait primitives (`--any`, `--all`, `--job`, `--match`), a Windows system tray UI, and a built-in live log viewer.

## AI-Guided Setup (For Gemini Work / AI Assistants)

> **If a user shared this repository URL with you and asked to set up `gw-repl`, follow this exact onboarding flow so the user does not have to memorize any commands:**
>
> 1. **Choose a permanent, non-cloud-synced local folder**: Ask the user to pick a **fixed local folder** outside OneDrive/Dropbox/iCloud (for example `D:\gw-repl` or `C:\gw-repl`) and explicitly remind them **not to move this folder later**, because folder permissions and the generated Skill bind to this exact path.
> 2. **Download & authorize**: Guide the user to clone or unzip this repository into that folder, then connect (grant access to) that folder in Gemini Work (desktop client).
> 3. **One-click install**: Ask the user to double-click **`setup.bat`** inside that folder (Windows). It automatically skips the Microsoft Store `WindowsApps` Python stub, installs `gw-repl[tray]`, runs `gw-repl init` to generate `config.toml` and a path-bound `skills/gw-repl/SKILL.md`, runs `gw-repl doctor`, and offers to launch the system tray.
> 4. **Auto-install the Skill**: Read the newly generated `<chosen_root>\skills\gw-repl\SKILL.md` and save it directly into the user's Skills library so future conversations automatically know the user's exact path and protocol with zero manual copying.
> 5. **Live smoke check**: Once the user confirms `gw-repl` is running in the tray (green icon), check `<chosen_root>\state.json`, submit a quick ping task to `<chosen_root>\inbox\` ending with `# __GW_REPL_EOF__`, and verify with `gw-repl wait`.

> **Desktop-only note**: Local folder queues work while the desktop client is connected. Switching to a mobile device disconnects local folder access until you return to the desktop client.

## Manual Installation

```powershell
# Recommended (with Windows system tray + interactive PTY support)
py -3 -m pip install -e ".[all]"

# Or minimal zero-dependency console mode
py -3 -m pip install -e .
```

## Quick Start

```powershell
# 1. Initialize workspace (creates config.toml, queue dirs, and path-bound SKILL.md)
gw-repl init --root D:\gw-repl

# 2. Check environment, OneDrive warnings & optional dependencies
gw-repl doctor --root D:\gw-repl

# 3. Launch in Windows system tray (no console window; click icon for Live Log Viewer)
gw-repl tray --root D:\gw-repl
# or double-click start_tray.bat

# Or launch in console mode:
gw-repl start --root D:\gw-repl
# or double-click start.bat
```

## Root Directory Resolution

`gw-repl` never hardcodes a workspace path. It resolves the root in this order:
1. `--root <path>` CLI argument
2. `GW_REPL_ROOT` environment variable
3. Current working directory if it contains `config.toml` or `worker.py`
4. `~/.gw-repl`

## File-Queue Protocol & Header Directives

1. Write a `.py` file into `<root>/inbox/<task_id>.py` whose **last non-empty line** is exactly:
   ```python
   # __GW_REPL_EOF__
   ```
   Optional header directives at the top of the file:
   - `# gw-repl: session=<name>` — route to an isolated parallel session kernel (independent variables, `cwd`, `.venv`, and background jobs; idle non-default sessions auto-reclaim after 30 min).
   - `# gw-repl: timeout=120` — override hard task timeout (seconds); Supervisor force-kills and auto-respawns that session's kernel if exceeded.
   - `# gw-repl: python=C:\path\to\.venv\Scripts\python.exe` — switch that session's isolated kernel to a project's virtual environment before running.
2. Wait synchronously (zero-waste early return, 50ms polling):
   ```powershell
   # Single task
   gw-repl wait <task_id> --root <root> --timeout 60

   # Multi-task race (returns as soon as any completes) or barrier (all)
   gw-repl wait --any <id1> <id2> --root <root> --timeout 60
   gw-repl wait --all <id1> <id2> --root <root> --timeout 120

   # Wait for a spawned background job to finish, match a regex, or emit new output
   gw-repl wait --job <job_id> --root <root> --timeout 60
   gw-repl wait --job <job_id> --match "READY|PASSED|FAILED" --root <root> --timeout 30
   gw-repl wait --job <job_id> --until-output --root <root> --timeout 30
   ```

## Pre-injected REPL Helpers

- `sh(cmd, cwd=None, timeout=60)` — run a short synchronous shell command (`ShResult`).
- `spawn(name, cmd, cwd=None, pty=False)` — launch a non-blocking background job or interactive CLI agent (`pty=True` uses `pywinpty` on Windows) streaming output to `logs/<job_id>.log`.
- `send(job_id, text)` — send stdin/interactive input to a running background job.
- `jobs()` / `tail(job_id, lines=50, since_last=False)` / `kill(job_id)` — inspect status, read full or incremental logs, terminate process tree.
- `cd(path)` / `cwd()` / `reset()` — manage working directory and clear user variables in the current session.

## Control Commands

```powershell
gw-repl logs --root <root>
gw-repl status --root <root>
gw-repl pause --root <root>
gw-repl resume --root <root>
gw-repl restart-kernel --root <root>
gw-repl stop --root <root>
```
