from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Any

from gw_repl.kernel import DEFAULT_MAX_INLINE_OUTPUT_CHARS, ReplKernel


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Isolated gw-repl kernel subprocess")
    parser.add_argument("--root", required=True, help="Workspace root directory")
    parser.add_argument("--session", default="default", help="Session name for job/log isolation")
    parser.add_argument(
        "--max-inline-chars",
        type=int,
        default=DEFAULT_MAX_INLINE_OUTPUT_CHARS,
        help="Max inline output characters before truncation",
    )
    args = parser.parse_args(argv)

    ipc_out = os.fdopen(os.dup(sys.stdout.fileno()), "w", encoding="utf-8", buffering=1)
    sys.stdout = sys.stderr

    kernel = ReplKernel(
        root_dir=Path(args.root).resolve(),
        max_inline_output_chars=args.max_inline_chars,
        session_name=args.session,
    )

    def send(obj: dict[str, Any]) -> None:
        ipc_out.write(json.dumps(obj, ensure_ascii=False) + "\n")
        ipc_out.flush()

    send(
        {
            "ready": True,
            "pid": os.getpid(),
            "session": args.session,
            "python": sys.executable,
            "cwd": os.getcwd(),
        }
    )

    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError as exc:
            send({"ok": False, "error": f"invalid json: {exc}"})
            continue

        op = req.get("op")
        if op == "exec":
            outcome = kernel.execute(
                code=str(req.get("code", "")),
                task_id=str(req.get("task_id", "unknown")),
                filename=str(req.get("filename", "<gw-repl>")),
            )
            send(
                {
                    "ok": True,
                    "outcome": asdict(outcome),
                    "cwd": os.getcwd(),
                    "vars": kernel.namespace_summary(),
                    "jobs": kernel.job_manager.jobs(),
                }
            )
        elif op == "status":
            send(
                {
                    "ok": True,
                    "cwd": os.getcwd(),
                    "vars": kernel.namespace_summary(),
                    "jobs": kernel.job_manager.jobs(),
                }
            )
        elif op == "reset":
            msg = kernel.reset()
            send(
                {
                    "ok": True,
                    "message": msg,
                    "cwd": os.getcwd(),
                    "vars": kernel.namespace_summary(),
                    "jobs": kernel.job_manager.jobs(),
                }
            )
        elif op == "shutdown":
            if req.get("kill_jobs", True):
                kernel.job_manager.kill_all()
            send({"ok": True, "shutdown": True})
            break
        else:
            send({"ok": False, "error": f"unknown op: {op}"})

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
