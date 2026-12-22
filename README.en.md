# gw-repl

<p align="center">
  <a href="README.md">简体中文</a> | <strong>English</strong>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/version-0.5.0-blue" alt="Version 0.5.0" />
  <img src="https://img.shields.io/badge/python-3.10%2B-3776AB?logo=python&logoColor=white" alt="Python 3.10+" />
  <img src="https://img.shields.io/badge/platform-Windows-0078D6?logo=windows&logoColor=white" alt="Windows" />
  <img src="https://img.shields.io/badge/core%20deps-zero%20(stdlib)-2ea44f" alt="Zero Core Dependencies" />
  <img src="https://img.shields.io/badge/tests-36%20passed-brightgreen" alt="Tests" />
</p>

A persistent, multi-session local Python PTC (Programmatic Tool Calling) runtime and background task orchestrator, built for **Gemini Work** and compatible with other AI assistants or external agents that can access local folders, Google Drive, or HTTP.

`gw-repl` maintains isolated local Python kernel processes on Windows and exposes a 3-tier transport layer (local atomic file queue → First-Party (1P) Google Drive API Message Bus → Cloudflare Tunnel HTTPS `/rpc`). Its built-in codebase and concurrency primitives are modeled after MiniMax's PTC runtime design, paired with line-aware head+tail output digestion, per-session `.venv` switching, hard-timeout kernel recovery, and a windowless Windows system tray flyout.

---

## Background & Comparison

| Aspect | Direct Shell / Remote Tool Calls | `gw-repl` |
| :--- | :--- | :--- |
| **Approval popups** | Calling shell or external RPC/MCP after reading local files repeatedly triggers confirmation popups | Tier 1 uses a local file queue and Tier 2 uses the 1P Google Drive Bus, with 0 popups |
| **Multi-step chatter & large output** | Reading multiple files and running searches requires many round-trips and bloats context | Built-in PTC primitives (`grep`, `batch_read`, `parallel`) run in one script with head+tail output digestion |
| **State & concurrency** | Each command starts a cold process and drops intermediate variables | Per-`session=` isolated persistent kernels with independent variables, `cwd`, `.venv`, and background jobs |
| **Detached / remote access** | Disconnecting desktop, switching to mobile, or context compaction cuts off local access | Continues operating via 1P Google Drive Bus or Cloudflare Named Tunnel |
| **Tunnel stability behind proxies** | On Windows without a global TUN, `cloudflared` defaults to UDP 7844 and ignores `HTTP_PROXY` | Built-in 7844 proxy relay auto-detects TUN vs. HTTP/SOCKS5 proxies and reconnects silently |

---

## Architecture & 3-Tier Transport

```mermaid
flowchart LR
    AI["Cloud AI Assistant / External Agent"]
    T1["Tier 1: Local Atomic File Queue<br/>inbox/*.py -> outbox/*.out.txt"]
    T2["Tier 2: 1P Google Drive Message Bus<br/>.gw-repl-bus/req_*.json -> res_*.json"]
    T3["Tier 3: Cloudflare Tunnel HTTPS /rpc<br/>Built-in 7844 Proxy Relay + Bearer Auth"]
    SUP["gw-repl Supervisor + Windows Tray Flyout<br/>allowed_roots Fencing / Multi-Session Router"]
    K1["Session: default<br/>Isolated Process + PTC Primitives"]
    K2["Session: build / test<br/>Per-Project .venv + Background Jobs"]
    K3["Session: agent_a / b<br/>Concurrent Isolated Execution"]

    AI --> T1
    AI --> T2
    AI --> T3
    T1 --> SUP
    T2 --> SUP
    T3 --> SUP
    SUP --> K1
    SUP --> K2
    SUP --> K3
```

| Tier | Transport | Use Case | Popups | Typical Latency | Setup Time |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **Tier 1** | Local atomic file queue (`inbox/` → `outbox/`) | Desktop client with folder connected (primary) | 0 | ~0.1–0.5s | ~30 sec |
| **Tier 2** | **1P Google Drive API Message Bus** (`.gw-repl-bus/`) | Mobile, web, compacted, or detached sessions | 0 | ~3–5s | ~1 min |
| **Tier 3** | **Cloudflare Named Tunnel HTTPS `/rpc`** | External agents, Linux servers, unattended scripts | None | ~0.2–0.8s | ~2 min |

---

## Design Trade-offs: Why File Queues & a 1P Drive Bus

In cloud AI assistants such as Gemini Work, tools fall into two categories: **First-Party (1P) native integrations** (such as the official Google Drive connector) and **external execution tools** (local shell commands, third-party MCP servers, and outbound HTTP/RPC calls).

In practice, once a session reads a local file or private data, taint-tracking policies repeatedly trigger confirmation popups on subsequent shell, third-party MCP, or outbound HTTP/RPC calls. Even with Auto-Allow enabled, each gated call still pays the round-trip of generating a confirmation card, rendering the UI prompt, waiting for approval dispatch, and resuming execution—adding substantial latency across multi-step workflows.

- **Transport overhead vs. end-to-end latency**: At the raw transport layer, file writes and polling are slower than an unrestricted direct process call. Compared against the alternatives actually available inside cloud AI assistants (direct shell, third-party MCP, or outbound RPC), however, avoiding per-call approval round-trips—and collapsing multi-step operations into a single PTC script—results in lower end-to-end latency and supports unattended execution.
- **Role of each tier**:
  - **Tier 1 (Local Atomic File Queue)**: Performs only file reads/writes inside the authorized workspace (`inbox/*.py` → `outbox/*.out.txt`), bypassing shell-approval prompts with 0 popups and ~0.1–0.5s round-trips.
  - **Tier 2 (1P Google Drive Bus)**: When desktop tools are unavailable (mobile, web, or after context compaction), stays strictly within first-party Google Drive tools (`.gw-repl-bus/req_*.json` → `res_*.json`) with 0 popups.
  - **Tier 3 (Cloudflare Tunnel HTTPS `/rpc`)**: Intended for external agents, Linux servers, and custom scripts that are not gated by interactive confirmation prompts.
- **Google Drive duplicate-name deduplication**: Because Google Drive keys items by `file_id` and allows multiple identically named files or folders in the same parent, `gw-repl` prevents split-brain reads via four safeguards: (1) detecting duplicate `.gw-repl-bus` folders on startup, migrating any pending requests to the canonical folder, and trashing duplicate folders; (2) upserting `heartbeat.json` and `res_<id>.json` in place (`PATCH` by `file_id`) while trashing any duplicate copies; (3) embedding `request_file_id` in every response envelope alongside unique per-request IDs; and (4) periodically trashing stale `res_*.json` files older than 24 hours.

---

## Key Features

### 1. Native Python PTC Runtime (Modeled After MiniMax PTC)
Modeled after MiniMax's published PTC runtime design, every isolated session kernel pre-injects structured primitives (both top-level and under `tools.*`) with zero core third-party dependencies:
- **Concurrency & Codebase Search**: `batch_read()` (multi-threaded, order-preserving multi-file reader with total character budget truncation and per-file error isolation), `parallel()` (general concurrent mapper), `tree()`, `find()`, `grep()` (`ripgrep` with pure-Python fallback), and `outline()` (AST/regex symbol outline).
- **Editing & Output Digestion**: `read()` (numbered line slices), `edit()` (atomic unique-match replacement returning unified diff, with `dry_run`), `write()` (atomic write), and `digest()` (line-aware head+tail truncation with exact omitted line/char counts and `read(...)` hints).
- **Session Store & Script Library**: `store()` / `load()` with optional JSON persistence in `.ptc_store/`; `save_script()` / `run_script()` under `scripts/` for reusable helpers.

### 2. Multi-Session Parallelism & Hard-Timeout Recovery
- Route tasks via `# gw-repl: session=<name>` to independent kernel subprocesses (isolated variables, `cwd`, `.venv`, and background jobs; idle non-default sessions auto-reclaim after 30 minutes).
- Enforce `# gw-repl: timeout=<sec>` so hung tasks are force-killed and their kernel is automatically respawned by the Supervisor.
- Switch any session dynamically to a project's virtual environment via `# gw-repl: python=<venv_python>`.

### 3. Windowless Background Jobs & Interactive PTY
- `spawn()` runs background processes with `CREATE_NO_WINDOW` (optional `pty=True` via `pywinpty`), paired with `send()`, `tail(..., since_last=True)`, `jobs()`, `kill()`, and `gw-repl wait --job <id> --match "..."` for dev servers, test suites, and CLI tools.

### 4. Windows System Tray Flyout
- Pre-warmed dark tray flyout opened on left-click, showing live Supervisor logs, `RPC` / `TUNNEL` / `DriveBus` status, and **Restart Kernel**, **Pause / Resume**, and **Pin** controls without console windows.

### 5. 7844 Proxy Relay & Local Secret Isolation
- `cloudflared` connects to Cloudflare edge nodes over UDP port `7844` by default and often ignores `HTTP_PROXY` on control channels. `gw-repl` auto-detects active TUN adapters vs. local HTTP/SOCKS5 proxies (`WinInet`, env vars, or `bridge.local.json`), runs a loopback TCP relay tunneling `region1/region2.v2.argotunnel.com:7844` over `HTTP CONNECT` / `SOCKS5`, and launches `cloudflared` windowlessly with `--protocol http2` and exponential-backoff reconnect.
- Tokens, OAuth credentials, and private domains stay in `.gitignore`-excluded local files (`bridge.local.json`, `drive_bus.local.json`, `cloudflared.local.yml`, `gw_repl_bridge.json`).

---

## AI-Guided Setup (For Gemini Work / AI Assistants)

> **Onboarding flow for AI assistants**: When a user shares this repository URL to set up `gw-repl` (Tier 1 only, or Tier 1 + Tier 2 + Tier 3), follow these three stages:
>
> ### Stage 1 — Local Desktop Runtime + PTC (Tier 1, 0 popups, ~30 seconds)
> 1. **Choose a permanent, non-cloud-synced local folder**: Ask the user to pick a **fixed local folder** outside OneDrive/Dropbox/iCloud (e.g. `D:\gw-repl` or `E:\gw-repl`) and remind them not to move it later (folder permissions and the generated Skill bind to this path).
> 2. **Download & authorize**: Guide the user to clone or unzip this repository into that folder, then connect that folder in Gemini Work (desktop client).
> 3. **Run installer**: Ask the user to double-click **`setup.bat`** inside that folder (Windows). It skips the Microsoft Store `WindowsApps` Python stub, installs `gw-repl[tray]`, runs `gw-repl init` (creating `config.toml`, untracked `bridge.local.json`, and path-bound `skills/gw-repl/SKILL.md`), runs `gw-repl doctor`, and offers to launch `start_tray.bat`.
> 4. **Install the Skill**: Read `<chosen_root>\skills\gw-repl\SKILL.md` and save it into the user's Skills library.
>
> ### Stage 2 — 1P Google Drive API Message Bus (Tier 2, 0 popups, ~1 minute)
> For remote execution when desktop tools are unavailable (mobile, web, or compacted sessions):
> 1. **Pre-create bus folder**: Use your 1P Google Drive tool to create a private folder named **`.gw-repl-bus`** in the user's Google Drive root (or let `setup_drive_bus.bat` create it automatically).
> 2. **Create a personal Desktop OAuth client** (free, ~1 min):
>    - Enable **Google Drive API** at `https://console.cloud.google.com/apis/library/drive.googleapis.com` (create a project e.g. `gw-repl` if needed).
>    - Configure **OAuth consent screen** at `https://console.cloud.google.com/auth/overview` (`External`) and under **Audience → Test users** (`https://console.cloud.google.com/auth/audience`), add the user's own Gmail address (otherwise Google returns `403 access_denied`).
>    - Create an OAuth Client ID at `https://console.cloud.google.com/auth/clients/create` with Application type = **Desktop app** (leave any "AI-enabled agents" checkbox **unchecked**), then click **Download JSON**.
> 3. **Authorize & verify**: Have the user drag-and-drop the downloaded `client_secret_*.json` onto **`<chosen_root>\setup_drive_bus.bat`**, click **Advanced → Go to gw-repl (unsafe) → Allow** in the browser, and confirm `DriveBus: online` appears in the tray flyout. Verify end-to-end by writing a `req_<id>.json` via 1P Drive and reading `res_<id>.json`.
>
> ### Stage 3 — Fixed-Domain Cloudflare Named Tunnel + HTTPS `/rpc` (Tier 3, external agents / servers)
> For a fixed HTTPS `/rpc` endpoint used by external tools:
> 1. Run `gw-repl install-cloudflared --root <chosen_root>` if `cloudflared.exe` is not already present (supports `--proxy 127.0.0.1:<port>`).
> 2. Have the user double-click **`<chosen_root>\setup_named_tunnel.bat`** (Cloudflare browser login → select domain → click **Authorize**). It creates the Named Tunnel, routes DNS, writes untracked `cloudflared.local.yml` + `bridge.local.json`, exports client-only `gw_repl_bridge.json`, and hot-reconnects the tunnel.
> 3. Upload `gw_repl_bridge.json` (never committed to git) to the user's private Google Drive root so remote agents can discover `rpc_url` and `rpc_token`.

---

## Manual Installation & Quick Start

```powershell
# Full install (Windows system tray + interactive PTY support)
py -3 -m pip install -e ".[all]"

# Or minimal zero-dependency console mode
py -3 -m pip install -e .
```

```powershell
# 1. Initialize workspace (creates config.toml, untracked bridge.local.json, queue dirs, and SKILL.md)
gw-repl init --root D:\gw-repl

# 2. Check environment, OneDrive warnings, 7844 proxy relay & optional dependencies
gw-repl doctor --root D:\gw-repl

# 3. Launch in Windows system tray (no console window; left-click icon for flyout)
gw-repl tray --root D:\gw-repl
# or double-click start_tray.bat

# Or launch in console mode:
gw-repl start --root D:\gw-repl
```

---

## PTC Example

```python
# gw-repl: session=review
# gw-repl: timeout=60

# 1. Search matching files (uses ripgrep when available)
hits = grep(r"allowed_roots", path="src/gw_repl")
paths = sorted({h["file"] for h in hits})

# 2. Concurrent multi-file read (order-preserving, budgeted truncation)
batch = batch_read(paths, max_lines=80, max_workers=8, max_total_chars=16000)

# 3. Concurrent symbol outline extraction
outlines = parallel(outline, paths, max_workers=8)

# 4. Save results to session store for follow-up turns
store("audit_paths", paths)
print(f"Scanned {len(paths)} files, ok={len(batch.ok)}, errors={len(batch.errors)}")
print(batch.to_text())
# __GW_REPL_EOF__
```

---

## File-Queue Protocol & Header Directives

Write a `.py` file into `<root>/inbox/<task_id>.py` whose **last non-empty line** is the EOF sentinel below (prevents the poller from reading a partially written file):

```python
# __GW_REPL_EOF__
```

Optional header directives:
- `# gw-repl: session=<name>` — route to an isolated parallel session kernel (independent variables, `cwd`, `.venv`, and background jobs; idle non-default sessions auto-reclaim after 30 min).
- `# gw-repl: timeout=120` — override hard task timeout (seconds); Supervisor force-kills and respawns that session's kernel if exceeded.
- `# gw-repl: python=C:\path	o\.venv\Scripts\python.exe` — switch that session's kernel to a project's virtual environment before running.

Wait synchronously (50ms polling, returns on completion):

```powershell
gw-repl wait <task_id> --root <root> --timeout 60
gw-repl wait --any <id1> <id2> --root <root> --timeout 60
gw-repl wait --all <id1> <id2> --root <root> --timeout 120
gw-repl wait --job <job_id> --match "READY|PASSED|FAILED" --root <root> --timeout 30
gw-repl wait --job <job_id> --until-output --root <root> --timeout 30
```

---

## Pre-Injected PTC & REPL Helpers (Top-Level & `tools.*`)

| Category | Primitives | Description |
| :--- | :--- | :--- |
| **Codebase Exploration** | `tree(path, max_depth=3)` / `find(pattern, path)` / `grep(pattern, path, glob, context)` / `outline(path)` | Directory tree, glob file search, text search (`rg` + pure-Python fallback), AST/regex outline |
| **Concurrency** | `batch_read(paths, start=1, end=None, max_lines=120, numbered=True, max_workers=8, max_total_chars=20000)` / `parallel(fn, items, max_workers=8, return_exceptions=False)` | Multi-threaded multi-file reader (order-preserving, budgeted truncation, per-file errors) and general concurrent mapper |
| **Editing & Digestion** | `read(path, start=1, end=None)` / `edit(path, old, new, replace_all=False, dry_run=False)` / `write(path, content)` / `digest(text, max_chars=4000)` | Numbered line slices, atomic unique-match edit with unified diff, atomic write, line-aware head+tail digestion |
| **Session Store** | `store(key, value, persist=False)` / `load(key, default=None)` / `store_keys()` / `store_del(key)` / `store_clear()` | Session-persistent key-value store with optional JSON persistence in `.ptc_store/` |
| **Reusable Scripts** | `save_script(name, code, desc='')` / `run_script(name, **kwargs)` / `list_scripts()` / `read_script(name)` / `del_script(name)` | Save and execute reusable Python helpers under `scripts/` |
| **Shell & Jobs** | `sh(cmd, cwd=None, timeout=60)` / `spawn(name, cmd, cwd=None, pty=False)` / `send(job_id, text)` / `jobs()` / `tail(job_id, lines=50, since_last=False)` / `kill(job_id)` / `cd(path)` / `cwd()` / `reset()` | Windowless command execution, background jobs and interactive PTY control, working directory & kernel reset |

---

## Control Commands

```powershell
# Status & diagnostics
gw-repl status --root <root>
gw-repl logs --root <root>
gw-repl doctor --root <root>

# Lifecycle control
gw-repl pause --root <root>
gw-repl resume --root <root>
gw-repl restart-kernel --root <root>
gw-repl stop --root <root>

# 1P Google Drive Message Bus (hot start/stop without restarting kernels)
gw-repl setup-drive-bus --root <root> --client-secret-file path	o\client_secret.json
gw-repl drive-bus status --root <root>
gw-repl drive-bus start --root <root>
gw-repl drive-bus stop --root <root>

# Cloudflare Tunnel & /rpc bridge (hot control without restarting kernels)
gw-repl install-cloudflared --root <root> --proxy 127.0.0.1:7890
gw-repl tunnel status --root <root>
gw-repl tunnel start --root <root>
gw-repl tunnel reconnect --root <root>
gw-repl tunnel stop --root <root>
gw-repl export-bridge --root <root>
```

---

## Project Structure

```text
gw-repl/
├── setup.bat                  # Windows install & workspace init
├── setup_drive_bus.bat        # Drag-and-drop OAuth JSON setup for 1P Drive Bus
├── setup_named_tunnel.bat     # Cloudflare Named Tunnel setup
├── start_tray.bat             # Launch windowless Windows system tray flyout
├── start.bat                  # Launch console mode
├── skills/gw-repl/
│   └── SKILL.example.md       # Agent Skill template (init renders path-bound SKILL.md)
├── src/gw_repl/
│   ├── ptc.py                 # PTC primitives (modeled after MiniMax PTC), batch_read/parallel, store/scripts, digest
│   ├── kernel.py              # Session kernel and primitive injection
│   ├── kernel_proc.py         # Isolated kernel subprocess loop
│   ├── supervisor.py          # Multi-session router, hard-timeout recovery, transport orchestration
│   ├── drive_bus.py           # 1P Google Drive REST v3 adaptive poller
│   ├── rpc_server.py          # Loopback 127.0.0.1 /rpc server (Bearer auth + allowed_roots fencing)
│   ├── proxy_relay.py         # 7844 HTTP CONNECT / SOCKS5 proxy relay
│   ├── tunnel.py              # Cloudflare Tunnel lifecycle & reconnect manager
│   ├── jobs.py                # Windowless background jobs & pywinpty interactive PTY
│   ├── tray.py / log_viewer.py# Windows system tray & flyout UI
│   ├── wait.py                # Synchronous waiter (single / --any / --all / --job)
│   ├── skill_gen.py           # Path-bound SKILL.md generator
│   ├── config.py / cli.py     # Configuration & CLI entrypoint
└── tests/                     # 36 unit & integration tests (PTC, Drive Bus, Tunnel, sessions, PTY)
```

---

## Security Boundaries

- **Secret Isolation**: `bridge.local.json`, `drive_bus.local.json`, `cloudflared.local.yml`, `gw_repl_bridge.json`, `.ptc_store/`, and generated `skills/gw-repl/SKILL.md` are gitignored.
- **Directory Fencing (`allowed_roots`)**: Both `/rpc` and the 1P Google Drive Bus enforce canonical `realpath` checks so remote tasks stay inside authorized roots.
- **Loopback Binding & Timeout Guard**: `/rpc` listens only on `127.0.0.1`, uses constant-time Bearer token comparison (plus optional Cloudflare Access Service Token headers), and clamps synchronous waits to `<= 45s` (`TIMEOUT_STILL_RUNNING` continuation or NDJSON heartbeat streaming) to avoid Cloudflare HTTP `524` timeouts.
