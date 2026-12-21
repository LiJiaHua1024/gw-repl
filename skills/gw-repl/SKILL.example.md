---
name: gw-repl
description: Execute local Python REPL code, run test suites, or orchestrate background CLI jobs and coding agents on the user's PC through the persistent <GW_REPL_ROOT> multi-session runtime (via local client:* file queue or cloud-sandbox HTTPS /rpc bridge). Use whenever the user asks to use gw-repl, run local tests or commands via the REPL runtime, inspect or manage gw-repl background jobs, or execute stateful local Python tasks.
---

# gw-repl (Template)

> **Note:** Do not use this template directly with `<GW_REPL_ROOT>`. Run `setup.bat` or `gw-repl init --root <YOUR_FIXED_DIR>` to generate `skills/gw-repl/SKILL.md` stamped with your actual local workspace path and Python command, then save that generated file into your AI assistant's Skills library. Never store real tokens or tunnel domains inside `SKILL.md`.

## Dual-Channel Routing

1. **Channel A (`client:*` available)**: Check `<GW_REPL_ROOT>\state.json`, write `<GW_REPL_ROOT>\inbox\<task_id>.py` ending with `# __GW_REPL_EOF__` (optional headers: `# gw-repl: session=<name>`, `# gw-repl: timeout=<sec>`, `# gw-repl: python=<venv_python>`), and wait synchronously via `gw-repl wait <task_id> --root "<GW_REPL_ROOT>" --timeout 60` (`--any`, `--all`, `--job <id>`, `--match <regex>`, `--until-output`).
2. **Channel B (`client:*` unavailable — mobile, subagents, or compacted sessions)**: Load `system:drive-find`, read private `gw_repl_bridge.json` from the user's Google Drive, and send authenticated `POST` requests to `rpc_url` from the cloud sandbox (`execute_bash`) using `Authorization: Bearer <rpc_token>` and the required `Google-Agent` `User-Agent`, clamping single waits to `<= 45s` (`TIMEOUT_STILL_RUNNING` continuation).
3. Pre-injected REPL helpers: `sh()`, `spawn(..., pty=False)`, `send()`, `jobs()`, `tail(..., since_last=False)`, `kill()`, `cd()`, `cwd()`, `reset()`.
