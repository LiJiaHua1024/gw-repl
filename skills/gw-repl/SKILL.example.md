---
name: gw-repl
description: Execute local Python REPL code, run test suites, or orchestrate background CLI jobs and coding agents on the user's PC through the persistent <GW_REPL_ROOT> file-queue runtime. Use whenever the user asks to use gw-repl, run local tests or commands via the REPL runtime, inspect or manage gw-repl background jobs, or execute stateful local Python tasks.
allowed-tools: client
---

# gw-repl (Template)

> **Note:** Do not use this template directly with `<GW_REPL_ROOT>`. Run `setup.bat` or `gw-repl init --root <YOUR_FIXED_DIR>` to generate `skills/gw-repl/SKILL.md` stamped with your actual local workspace path and Python command, then save that generated file into your AI assistant's Skills library.

## Core Workflow

1. Check `<GW_REPL_ROOT>\state.json` to confirm `heartbeat_epoch` is recent and `status` is not `stopped`.
2. Write `<GW_REPL_ROOT>\inbox\<task_id>.py` ending with `# __GW_REPL_EOF__` as the last non-empty line.
3. Run `gw-repl wait <task_id> --root "<GW_REPL_ROOT>" --timeout 30` (or read `<GW_REPL_ROOT>\outbox\<task_id>.out.txt`).
4. Use pre-injected helpers: `sh()`, `spawn(..., pty=False)`, `send()`, `jobs()`, `tail()`, `kill()`, `cd()`, `cwd()`, `reset()`.
