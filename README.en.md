# gw-repl

<p align="center">
  <a href="README.md">简体中文</a> | <strong>English</strong>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/version-0.5.0-blue" alt="Version 0.5.0" />
  <img src="https://img.shields.io/badge/python-3.10%2B-3776AB?logo=python&logoColor=white" alt="Python 3.10+" />
  <img src="https://img.shields.io/badge/platform-Windows-0078D6?logo=windows&logoColor=white" alt="Windows" />
  <img src="https://img.shields.io/badge/core%20deps-zero%20(stdlib)-2ea44f" alt="Zero Core Dependencies" />
  <img src="https://img.shields.io/badge/tests-34%20passed-brightgreen" alt="Tests" />
</p>

> **A zero-popup, persistent, multi-session local Python Programmatic Tool Calling (PTC) runtime and background CLI/agent orchestrator for cloud AI assistants (such as Gemini Work).**

`gw-repl` keeps an isolated cluster of persistent Python kernels running on your Windows PC and connects them to AI assistants over a **3-tier zero-popup transport** (local atomic file queue → **First-Party (1P) Google Drive API Message Bus** → anti-drop Cloudflare Tunnel HTTPS `/rpc`). Originally built for **Gemini Work** (and compatible with any AI assistant or external agent that can access local folders, Google Drive, or HTTP), it ships with native **Programmatic Tool Calling (PTC)** codebase and concurrency primitives, line-aware head+tail output digestion, per-session `.venv` switching, hard-timeout auto-recovery, and a pre-warmed windowless Windows system tray flyout UI.

---

## Why gw-repl?

Giving a cloud AI assistant real local execution power usually hits five recurring friction points:

| Pain Point | Typical Setup | `gw-repl` Approach |
| :--- | :--- | :--- |
| **Constant confirmation popups** | Every shell command interrupts the user for approval | **3-tier zero-popup transport**: atomic file queue on desktop, seamless 1P Google Drive Bus when detached |
| **Context bloat & chatty loops** | Reading 10 files and running 5 searches burns a dozen round-trips and floods context | **Native Python PTC runtime**: combine `grep`, `batch_read`, and `parallel` in one script with head+tail output digestion |
| **Stateless & single-threaded** | Every command starts cold and blocks the whole session | **Multi-session isolated kernels**: independent variables, `cwd`, `.venv`, and background jobs per `session=` |
| **Offline once away from PC** | Mobile, web, or compacted sessions lose local access | **1P Drive Message Bus + Cloudflare Named Tunnel**: keep running tests, reading logs, and editing repos remotely |
| **Tunnel drops behind proxies** | On Windows without a global TUN, `cloudflared` defaults to UDP 7844 and ignores `HTTP_PROXY` | **Built-in 7844 proxy relay**: auto-detects TUN vs. local HTTP/SOCKS5 proxies and reconnects silently |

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

| Tier | Transport | Best For | Popups | Typical Latency | Setup Time |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **Tier 1** | Local atomic file queue (`inbox/` → `outbox/`) | Desktop client with folder connected (primary) | **0 popups** | ~0.1–0.5s | ~30 sec |
| **Tier 2** | **1P Google Drive API Message Bus** (`.gw-repl-bus/`) | Mobile, web, compacted, or detached sessions | **0 popups** | ~3–5s | ~1 min |
| **Tier 3** | **Cloudflare Named Tunnel HTTPS `/rpc`** | External agents, Linux servers, unattended scripts | None | ~0.2–0.8s | ~2 min |

---

## Design Rationale: Why File Queues & a 1P Drive Bus Instead of Direct Shell / RPC?

Two common questions come up when people first inspect `gw-repl`: **What does "1P" mean, and why route tasks through files or Google Drive instead of calling local shell commands, MCP servers, or HTTP/RPC directly?**

This design comes directly from real-world testing against cloud AI assistant security sandboxes:

- **What is "1P" (First-Party)?**
  In cloud AI assistants like Gemini Work, tools fall into two trust tiers: **First-Party (1P) native integrations** (such as the built-in Google Drive connector) and **external / third-party execution tools** (local shell execution, third-party MCP servers, or outbound HTTP/RPC calls).
- **Why direct shell, MCP, and RPC trigger constant popups:**
  Cloud AI assistants enforce data-exfiltration safeguards (taint tracking). **Once a session has read a local file or private data, subsequent calls to shell commands, third-party MCP servers, or outbound HTTP/RPC endpoints repeatedly trigger confirmation popups** to guard against unintended data egress.
- **Why it is still slow even with Auto-Allow enabled:**
  Every approval-gated tool call—even when paired with auto-approval—still pays the full round-trip of generating a confirmation card, rendering the UI prompt, waiting for approval dispatch, and resuming execution. Across a multi-step coding or debugging loop, that approval overhead dominates wall-clock time and breaks flow.
- **Why File Queues + 1P Drive Bus win in practice:**
  - **An honest performance trade-off (why it wins in real use)**: Purely at the transport layer, a file queue or Drive bus obviously adds a file-write/poll hop compared to an unrestricted raw process call. Yet **compared against the alternatives actually available inside cloud AI assistants (direct shell, third-party MCP, or outbound RPC), it is dramatically faster and smoother in practice**:
    - **Tier 1 (Local Atomic File Queue)**: The assistant only performs plain file reads/writes inside the authorized workspace (`inbox/*.py` → `outbox/*.out.txt`), bypassing shell-approval gates completely with **0 popups** and **~0.1–0.5s** round-trip latency.
    - **Tier 2 (1P Google Drive Bus)**: When the desktop client is detached (mobile, web, or when long-chat context compaction temporarily drops desktop tools), the assistant stays strictly inside **first-party Google Drive tools** (`.gw-repl-bus/req_*.json` → `res_*.json`) with **0 popups**.
    - Combined with **PTC** collapsing 10+ tool calls into 1 concurrent local Python execution, real-world end-to-end throughput beats approval-gated direct RPC/MCP (even with auto-allow) and enables genuinely unattended runs.
  - **Tier 3 (Cloudflare Tunnel HTTPS `/rpc`)**: Provided for external agents, Linux servers, and custom scripts that are not gated by interactive confirmation prompts and want raw low-latency HTTP.

---

## Key Features

### 1. Native Python PTC (Programmatic Tool Calling) Runtime
With **Programmatic Tool Calling (PTC)**, instead of burning 10+ separate tool round-trips that flood the model context with raw output, the assistant runs one short Python script locally to search, read concurrently, filter, and return only the distilled result. Every isolated session kernel pre-injects structured primitives (both top-level and under `tools.*`) with zero core third-party dependencies:
- **Concurrency & Codebase Exploration**: `batch_read()` (multi-threaded order-preserving multi-file reader with total character budget truncation and per-file error isolation), `parallel()` (general concurrent mapper), `tree()`, `find()`, `grep()` (`ripgrep` with automatic pure-Python fallback), and `outline()` (AST/regex symbol outline).
- **Safe Editing & Output Digestion**: `read()` (bounded numbered slices), `edit()` (atomic unique-match replacement returning unified diff, with `dry_run`), `write()` (atomic write), and `digest()` (line-aware head+tail truncation with exact omitted line/char counts and actionable `read(...)` hints).
- **Persistent Session Store & Script Library**: `store()` / `load()` with optional JSON persistence in `.ptc_store/`; `save_script()` / `run_script()` under `scripts/` for reusable workflows.

### 2. Multi-Session Parallelism & Hard-Timeout Recovery
- Route tasks via `# gw-repl: session=<name>` to independent kernel subprocesses (isolated variables, `cwd`, `.venv`, and background jobs; idle non-default sessions auto-reclaim after 30 minutes).
- Enforce `# gw-repl: timeout=<sec>` so hung tasks are force-killed and their kernel is automatically respawned by the Supervisor.
- Dynamically switch any session to a project's virtual environment via `# gw-repl: python=<venv_python>`.

### 3. Windowless Background Jobs & Interactive PTY
- `spawn()` runs background processes silently (`CREATE_NO_WINDOW`, optional `pty=True` via `pywinpty`), paired with `send()`, `tail(..., since_last=True)`, `jobs()`, `kill()`, and `gw-repl wait --job <id> --match "..."` to orchestrate dev servers, test suites, and coding agents.

### 4. Pre-Warmed Windows System Tray Flyout
- Dark-themed tray flyout that opens instantly on left-click, displaying live Supervisor logs, `RPC` / `TUNNEL` / `DriveBus` status, and one-click **Restart Kernel**, **Pause / Resume**, and **Pin** controls with zero console windows.

### 5. Anti-Drop 7844 Proxy Relay & Zero Secrets in Git
- `cloudflared` connects to Cloudflare edge nodes over UDP port `7844` by default and often ignores `HTTP_PROXY` on control channels. `gw-repl` automatically detects active TUN adapters vs. local HTTP/SOCKS5 proxies (`WinInet`, env vars, or `bridge.local.json`), spins up a loopback TCP relay tunneling `region1/region2.v2.argotunnel.com:7844` over `HTTP CONNECT` / `SOCKS5`, and runs `cloudflared` windowlessly with `--protocol http2` and exponential-backoff reconnect.
- All tokens, OAuth credentials, and private domains live strictly in `.gitignore`-excluded local files (`bridge.local.json`, `drive_bus.local.json`, `cloudflared.local.yml`, `gw_repl_bridge.json`).

---

## AI-Guided Setup (For Gemini Work / AI Assistants)

> **If a user shared this GitHub repository URL with you and asked to set up `gw-repl` (whether Basic Tier 1 or Full Tier 1 + Tier 2 + Tier 3), follow this exact progressive onboarding flow so the user never has to memorize commands:**
>
> ### Stage 1 — Local Desktop Runtime + PTC (Tier 1, 0 popups, ~30 seconds)
> 1. **Choose a permanent, non-cloud-synced local folder**: Ask the user to pick a **fixed local folder** outside OneDrive/Dropbox/iCloud (for example `D:\gw-repl` or `E:\gw-repl`) and remind them **not to move this folder later**, because folder permissions and the generated Skill bind to this exact path.
> 2. **Download & authorize**: Guide the user to clone or unzip this repository into that folder, then connect (grant access to) that folder in Gemini Work (desktop client).
> 3. **One-click install**: Ask the user to double-click **`setup.bat`** inside that folder (Windows). It skips the Microsoft Store `WindowsApps` Python stub, installs `gw-repl[tray]`, runs `gw-repl init` (creating `config.toml`, untracked `bridge.local.json`, and path-bound `skills/gw-repl/SKILL.md`), runs `gw-repl doctor`, and offers to launch `start_tray.bat`.
> 4. **Auto-install the Skill**: Read `<chosen_root>\skills\gw-repl\SKILL.md` and save it into the user's Skills library so future sessions know all 3 channels and all pre-injected PTC helpers.
>
> ### Stage 2 — Zero-Popup 1P Google Drive API Message Bus (Tier 2, 0 popups on mobile / compacted / disconnected sessions)
> If the user wants zero-popup remote execution when desktop tools are unavailable:
> 1. **Pre-create bus folder**: Use your 1P Google Drive tool to create a private folder named **`.gw-repl-bus`** in the user's Google Drive root (or let `setup_drive_bus.bat` create it automatically).
> 2. **Create a personal Desktop OAuth client** (free, ~1 min):
>    - Enable **Google Drive API** at `https://console.cloud.google.com/apis/library/drive.googleapis.com` (create a project e.g. `gw-repl` if needed).
>    - Configure **OAuth consent screen** at `https://console.cloud.google.com/auth/overview` (`External`) and **IMPORTANT**: under **Audience → Test users** (`https://console.cloud.google.com/auth/audience`), add the user's own Gmail address (otherwise Google returns `403 access_denied`).
>    - Create an OAuth Client ID at `https://console.cloud.google.com/auth/clients/create` with Application type = **Desktop app** (leave any "AI-enabled agents" checkbox **unchecked**), then click **Download JSON**.
> 3. **One-click authorize & live test**: Have the user drag-and-drop the downloaded `client_secret_*.json` directly onto **`<chosen_root>\setup_drive_bus.bat`**, click **Advanced → Go to gw-repl (unsafe) → Allow** in the browser, and confirm `DriveBus: online` appears in the tray flyout. Verify end-to-end by writing a `req_<id>.json` via 1P Drive and reading `res_<id>.json` with zero popups.
>
> ### Stage 3 — Fixed-Domain Cloudflare Named Tunnel + HTTPS `/rpc` (Tier 3, for external agents / Linux servers / unattended automation)
> If the user wants a fixed HTTPS `/rpc` endpoint for external tools (Devin, Linux servers, scripts):
> 1. Run `gw-repl install-cloudflared --root <chosen_root>` if `cloudflared.exe` is not already present (supports `--proxy 127.0.0.1:<port>`).
> 2. Have the user double-click **`<chosen_root>\setup_named_tunnel.bat`** (one-click Cloudflare browser login → select their domain → click **Authorize**). It automatically creates the Named Tunnel, routes DNS, writes untracked `cloudflared.local.yml` + `bridge.local.json`, exports client-only `gw_repl_bridge.json`, and hot-reconnects the tunnel.
> 3. Upload `gw_repl_bridge.json` (never committed to git) to the user's private Google Drive root so remote agents can discover `rpc_url` and `rpc_token`.

---

## Manual Installation & Quick Start

```powershell
# Recommended (with Windows system tray + interactive PTY support)
py -3 -m pip install -e ".[all]"

# Or minimal zero-dependency console mode
py -3 -m pip install -e .
```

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

---

## PTC Example

Search, read multiple files concurrently, extract symbol outlines, and persist findings in a single script:

```python
# gw-repl: session=review
# gw-repl: timeout=60

# 1. Search matching files (uses ripgrep when available)
hits = grep(r"allowed_roots", path="src/gw_repl")
paths = sorted({h["file"] for h in hits})

# 2. Concurrent multi-file read in one line (order-preserving, budgeted truncation)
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

Write a `.py` file into `<root>/inbox/<task_id>.py` whose **last non-empty line** is the EOF sentinel below (ensuring atomic submission so the poller never executes a half-written file):

```python
# __GW_REPL_EOF__
```

Optional header directives at the top of the file:
- `# gw-repl: session=<name>` — route to an isolated parallel session kernel (independent variables, `cwd`, `.venv`, and background jobs; idle non-default sessions auto-reclaim after 30 min).
- `# gw-repl: timeout=120` — override hard task timeout (seconds); Supervisor force-kills and auto-respawns that session's kernel if exceeded.
- `# gw-repl: python=C:\path\to\.venv\Scripts\python.exe` — switch that session's isolated kernel to a project's virtual environment before running.

Wait synchronously (zero-waste early return, 50ms polling):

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
| **Codebase Exploration** | `tree(path, max_depth=3)` / `find(pattern, path)` / `grep(pattern, path, glob, context)` / `outline(path)` | Directory tree, glob file search, fast text search (`rg` + pure-Python fallback), AST/regex outline |
| **Concurrency** | `batch_read(paths, start=1, end=None, max_lines=120, numbered=True, max_workers=8, max_total_chars=20000)` / `parallel(fn, items, max_workers=8, return_exceptions=False)` | One-line concurrent multi-file reader (order-preserving, budgeted truncation, per-file errors) and general concurrent mapper |
| **Safe Editing & Digestion** | `read(path, start=1, end=None)` / `edit(path, old, new, replace_all=False, dry_run=False)` / `write(path, content)` / `digest(text, max_chars=4000)` | Numbered line slices, atomic unique-match edit with unified diff, atomic write, line-aware head+tail digestion |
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
gw-repl setup-drive-bus --root <root> --client-secret-file path\to\client_secret.json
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
├── setup.bat                  # Windows one-click install & workspace init
├── setup_drive_bus.bat        # Drag-and-drop OAuth JSON setup for 1P Drive Bus
├── setup_named_tunnel.bat     # One-click Cloudflare Named Tunnel setup
├── start_tray.bat             # Launch windowless Windows system tray flyout
├── start.bat                  # Launch console mode
├── skills/gw-repl/
│   └── SKILL.example.md       # Agent Skill template (init renders path-bound SKILL.md)
├── src/gw_repl/
│   ├── ptc.py                 # Native PTC primitives, batch_read/parallel, store/scripts, digest
│   ├── kernel.py              # Session kernel and primitive injection
│   ├── kernel_proc.py         # Isolated kernel subprocess loop
│   ├── supervisor.py          # Multi-session router, hard-timeout recovery, transport orchestration
│   ├── drive_bus.py           # Zero-popup 1P Google Drive REST v3 adaptive poller
│   ├── rpc_server.py          # Loopback 127.0.0.1 /rpc server (Bearer auth + allowed_roots fencing)
│   ├── proxy_relay.py         # Anti-drop 7844 HTTP CONNECT / SOCKS5 proxy relay
│   ├── tunnel.py              # Cloudflare Tunnel lifecycle & reconnect manager
│   ├── jobs.py                # Windowless background jobs & pywinpty interactive PTY
│   ├── tray.py / log_viewer.py# Windows system tray & dark flyout UI
│   ├── wait.py                # Zero-waste synchronous waiter (single / --any / --all / --job)
│   ├── skill_gen.py           # Path-bound SKILL.md generator
│   ├── config.py / cli.py     # Configuration & CLI entrypoint
└── tests/                     # 34 unit & integration tests (PTC, Drive Bus, Tunnel, sessions, PTY)
```

---

## Security & Privacy

- **Zero Secrets in Git**: `bridge.local.json`, `drive_bus.local.json`, `cloudflared.local.yml`, `gw_repl_bridge.json`, `.ptc_store/`, and generated `skills/gw-repl/SKILL.md` are strictly gitignored.
- **Directory Fencing (`allowed_roots`)**: Both `/rpc` and the 1P Google Drive Bus enforce canonical `realpath` checks so remote tasks stay strictly inside authorized roots.
- **Loopback Binding & Anti-524 Design**: `/rpc` listens strictly on `127.0.0.1`, uses constant-time Bearer token comparison (plus optional Cloudflare Access Service Token headers), and clamps synchronous waits to `<= 45s` (`TIMEOUT_STILL_RUNNING` continuation or NDJSON heartbeat streaming) to prevent Cloudflare HTTP `524` timeouts.
