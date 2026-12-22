# gw-repl

Persistent local Python **Programmatic Tool Calling (PTC)** runtime and background CLI/agent orchestrator driven by a **3-tier zero-popup transport** (local atomic file queue -> **1P Google Drive API Message Bus** -> proxy-relayed Cloudflare Tunnel HTTPS `/rpc`), with multi-session parallel isolated kernel subprocesses, MiniMax-style codebase/store/script primitives, line-aware head+tail output digestion, hard-timeout auto-recovery, per-project `.venv` switching, and a pre-warmed Windows system tray flyout UI (v0.5.0).

## AI-Guided Setup (For Gemini Work / AI Assistants)

> **If a user shared this repository URL with you and asked to set up `gw-repl`, follow this exact onboarding flow so the user does not have to memorize any commands:**
>
> 1. **Choose a permanent, non-cloud-synced local folder**: Ask the user to pick a **fixed local folder** outside OneDrive/Dropbox/iCloud (for example `D:\gw-repl` or `C:\gw-repl`) and explicitly remind them **not to move this folder later**, because folder permissions and the generated Skill bind to this exact path.
> 2. **Download & authorize**: Guide the user to clone or unzip this repository into that folder, then connect (grant access to) that folder in Gemini Work (desktop client).
> 3. **One-click install**: Ask the user to double-click **`setup.bat`** inside that folder (Windows). It automatically skips the Microsoft Store `WindowsApps` Python stub, installs `gw-repl[tray]`, runs `gw-repl init` to generate `config.toml`, untracked `bridge.local.json`, and a path-bound `skills/gw-repl/SKILL.md`, runs `gw-repl doctor`, and offers to launch the system tray.
> 4. **Auto-install the Skill**: Read the newly generated `<chosen_root>\skills\gw-repl\SKILL.md` and save it directly into the user's Skills library so future conversations automatically support both direct `client:*` file queues and remote HTTPS `/rpc` fallback.
> 5. **Optional Remote HTTPS Bridge (Mobile / Subagents / Compacted Sessions)**: Have the user fill their Cloudflare Tunnel token / hostname and local proxy port in `<chosen_root>\bridge.local.json` (never committed to git), run `gw-repl export-bridge`, and upload the generated `gw_repl_bridge.json` to their private Google Drive.

## Manual Installation

```powershell
# Recommended (with Windows system tray + interactive PTY support)
py -3 -m pip install -e ".[all]"

# Or minimal zero-dependency console mode
py -3 -m pip install -e .
```

## Quick Start

```powershell
# 1. Initialize workspace (creates config.toml, untracked bridge.local.json, queue dirs, and SKILL.md)
gw-repl init --root D:\gw-repl

# 2. Check environment, OneDrive warnings, 7844 proxy relay & optional dependencies
gw-repl doctor --root D:\gw-repl

# 3. Launch in Windows system tray (no console window; left-click icon for instant Flyout)
gw-repl tray --root D:\gw-repl
# or double-click start_tray.bat

# Or launch in console mode:
gw-repl start --root D:\gw-repl
```

## MiniMax-Style PTC Runtime & Zero-Popup 1P Google Drive Bus (v0.5.0)

- **Native Python PTC Harness (`tools.*` + top-level helpers)**: Every isolated kernel pre-injects structured codebase & filesystem primitives (`tree`, `find`, `grep` with `rg` + pure-Python fallback, AST/regex `outline`, bounded numbered `read`, atomic unique-match `edit` with unified diff, atomic `write`, and `digest`), a session-persistent key-value store (`store`/`load` with optional JSON disk persistence in `.ptc_store/`), and a reusable saved script library (`save_script`/`run_script` under `scripts/`). Large outputs use line-aware head+tail digestion with exact omitted line/char stats and actionable `read(...)` hints.
- **Zero-Popup 1P Google Drive API Message Bus (Tier 2 Fallback)**: When desktop `client:*` is unavailable (mobile, compacted sessions, or disconnected), AI assistants stay strictly inside 1P Google Drive tools (`.gw-repl-bus/req_<id>.json` -> `res_<id>.json`, zero confirmation popups) while `gw-repl` runs a pure-stdlib Drive REST v3 adaptive poller (`0.4s` burst / `1.5s` idle) sharing the exact same `allowed_roots` fencing and multi-session dispatcher as `/rpc`.

```powershell
# One-click Desktop OAuth2 setup for the 1P Google Drive API Message Bus
gw-repl setup-drive-bus --root D:\gw-repl --client-secret-file path\to\oauth_desktop.json

# Control Drive Bus live without restarting Python kernels
gw-repl drive-bus status --root D:\gw-repl
gw-repl drive-bus start --root D:\gw-repl
gw-repl drive-bus stop --root D:\gw-repl
```

## Remote HTTPS `/rpc` Bridge & Anti-Drop 7844 Proxy Relay (v0.4.0 / Tier 3)

- **Anti-Drop Cloudflare Tunnel Transport**: On Windows without a global TUN adapter, `cloudflared` defaults to UDP `7844` QUIC and ignores `HTTP_PROXY` on edge control channels. `gw-repl` auto-detects active TUN interfaces vs. local HTTP/SOCKS5 proxies (`WinInet`, env vars, or `proxy_url` in `bridge.local.json`), spins up a loopback TCP relay tunneling `region1.v2.argotunnel.com:7844` and `region2.v2.argotunnel.com:7844` via `HTTP CONNECT` / `SOCKS5`, and launches `cloudflared` windowlessly (`--protocol http2 --edge 127.0.0.1:<port> --no-autoupdate`) with exponential-backoff reconnect.
- **High-Concurrency Loopback `/rpc` Server**: Listens strictly on `127.0.0.1:<rpc_port>`, enforces constant-time Bearer token comparison (plus optional Cloudflare Access Service Token headers) and canonical `realpath` `allowed_roots` directory fencing, supports multi-session batch execution and synchronous waits clamped to `<= 45s` (`TIMEOUT_STILL_RUNNING` continuation or NDJSON heartbeat streaming) to prevent Cloudflare HTTP `524` timeouts.
- **Zero Secrets in Git**: All tokens, OAuth credentials, and private domains live strictly in untracked `bridge.local.json`, `drive_bus.local.json`, and client-only `gw_repl_bridge.json`.

```powershell
# Download official cloudflared binary into <root>\bin\cloudflared.exe
gw-repl install-cloudflared --root D:\gw-repl --proxy 127.0.0.1:7890

# Control Cloudflare Tunnel live without restarting Python session kernels
gw-repl tunnel status --root D:\gw-repl
gw-repl tunnel start --root D:\gw-repl
gw-repl tunnel reconnect --root D:\gw-repl
gw-repl tunnel stop --root D:\gw-repl

# Export client-only gw_repl_bridge.json (excludes tunnel_token) for private Google Drive
gw-repl export-bridge --root D:\gw-repl
```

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
   gw-repl wait <task_id> --root <root> --timeout 60
   gw-repl wait --any <id1> <id2> --root <root> --timeout 60
   gw-repl wait --all <id1> <id2> --root <root> --timeout 120
   gw-repl wait --job <job_id> --match "READY|PASSED|FAILED" --root <root> --timeout 30
   gw-repl wait --job <job_id> --until-output --root <root> --timeout 30
   ```

## Pre-injected PTC & REPL Helpers (Top-level & `tools.*`)

- **Codebase & File Primitives**: `tree(path, max_depth=3)`, `find(pattern, path)`, `grep(pattern, path, glob, context)`, `outline(path)`, `read(path, start=1, end=None)`, `edit(path, old, new, replace_all=False, dry_run=False)`, `write(path, content)`, `digest(text, max_chars=4000)`.
- **Session Store (`ptcStore`)**: `store(key, value, persist=False)`, `load(key, default=None)`, `store_keys()`, `store_del(key)`, `store_clear()`.
- **Reusable Scripts (`ptcScripts`)**: `save_script(name, code, desc='')`, `run_script(name, **kwargs)`, `list_scripts()`, `read_script(name)`, `del_script(name)`.
- **Shell & Background Jobs**: `sh(cmd, cwd=None, timeout=60)`, `spawn(name, cmd, cwd=None, pty=False)`, `send(job_id, text)`, `jobs()`, `tail(job_id, lines=50, since_last=False)`, `kill(job_id)`, `cd(path)`, `cwd()`, `reset()`.

## Control Commands

```powershell
gw-repl logs --root <root>
gw-repl status --root <root>
gw-repl doctor --root <root>
gw-repl pause --root <root>
gw-repl resume --root <root>
gw-repl restart-kernel --root <root>
gw-repl stop --root <root>
```
