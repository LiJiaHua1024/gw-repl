---
name: gw-repl
description: Execute local Python PTC scripts, run test suites, or orchestrate background CLI jobs and coding agents on the user's PC through the persistent <GW_REPL_ROOT> multi-session runtime (zero-popup local client:* queue, zero-popup 1P Google Drive API bus, or HTTPS /rpc bridge). Use whenever the user asks to use gw-repl, run local tests or commands via the REPL runtime, inspect or manage gw-repl background jobs, or execute stateful local Python tasks.
---

# gw-repl (Template)

> **Note:** Do not use this template directly with `<GW_REPL_ROOT>`. Run `setup.bat` or `gw-repl init --root <YOUR_FIXED_DIR>` to generate `skills/gw-repl/SKILL.md` stamped with your actual local workspace path and Python command, then save that generated file into your AI assistant's Skills library. Never store real tokens, OAuth secrets, or tunnel domains inside `SKILL.md`.

## 3-Tier Zero-Popup Routing

1. **Tier 1 — Local File Queue (`client:*` available, 0 popups)**: Check `<GW_REPL_ROOT>\state.json`, write `<GW_REPL_ROOT>\inbox\<task_id>.py` ending with `# __GW_REPL_EOF__` (optional headers: `# gw-repl: session=<name>`, `# gw-repl: timeout=<sec>`, `# gw-repl: python=<venv_python>`), and wait synchronously via `gw-repl wait <task_id> --root "<GW_REPL_ROOT>" --timeout 60` (`--any`, `--all`, `--job <id>`, `--match <regex>`, `--until-output`).
2. **Tier 2 — 1P Google Drive API Bus (`client:*` unavailable, 0 popups)**: Locate `.gw-repl-bus` in Google Drive via 1P Drive tools (`system:drive-find` + `system:drive-organize`), create `req_<task_id>.json` with any `/rpc` payload (`status`, `exec`, `wait`, `fs_read`, `fs_write`, `fs_list`, `control`), and read `res_<task_id>.json`. Never invokes cloud bash.
3. **Tier 3 — Remote HTTPS `/rpc` Bridge (External agents / Linux servers)**: Read private `gw_repl_bridge.json` from Google Drive and `POST /rpc` with `Authorization: Bearer <rpc_token>` and `Google-Agent` `User-Agent`, clamping single waits to `<= 45s` (`TIMEOUT_STILL_RUNNING` continuation).
4. **Pre-injected PTC & REPL Helpers (`tools.*` + top-level)**: `tree()`, `find()`, `grep()`, `outline()`, `read()`, `batch_read()`, `parallel()`, `edit()`, `write()`, `digest()`, `store()`, `load()`, `store_keys()`, `save_script()`, `run_script()`, `list_scripts()`, `sh()`, `spawn(..., pty=False)`, `send()`, `jobs()`, `tail(..., since_last=False)`, `kill()`, `cd()`, `cwd()`, `reset()`. Prefer native `client:view_file` for reading 1–5 known files verbatim; use a single PTC script for multi-hop search/filtering, AST analysis, bulk edits + tests, or remote Tier 2/3 execution.
