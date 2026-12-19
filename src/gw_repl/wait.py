from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from gw_repl.config import resolve_root

STALE_HEARTBEAT_SEC = 12.0


def _read_state(root_dir: Path) -> dict | None:
    state_path = root_dir / "state.json"
    if not state_path.exists():
        return None
    try:
        return json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def wait_for_task(
    task_id: str,
    root_dir: Path,
    timeout: float = 30.0,
    poll: float = 0.05,
) -> int:
    root_dir = root_dir.resolve()
    out_path = root_dir / "outbox" / f"{task_id}.out.txt"
    meta_path = root_dir / "running" / f"{task_id}.meta.json"

    if not out_path.exists():
        state = _read_state(root_dir)
        if state is None:
            print(f"STATUS: WORKER_OFFLINE\nREASON: state.json not found in {root_dir}. Start gw-repl first.")
            return 3
        if state.get("status") == "stopped":
            print(f"STATUS: WORKER_OFFLINE\nREASON: Worker in {root_dir} is stopped. Start gw-repl first.")
            return 3
        age = time.time() - float(state.get("heartbeat_epoch", 0))
        if age > STALE_HEARTBEAT_SEC and not meta_path.exists():
            print(
                f"STATUS: WORKER_OFFLINE\n"
                f"REASON: Last heartbeat was {age:.1f}s ago (pid={state.get('pid')}). Start gw-repl first."
            )
            return 3

    deadline = time.time() + timeout
    while True:
        if out_path.exists():
            content = out_path.read_text(encoding="utf-8", errors="replace")
            sys.stdout.write(content)
            sys.stdout.flush()
            first_line = content.splitlines()[0].strip() if content else ""
            return 0 if first_line == "STATUS: OK" else 1

        if time.time() >= deadline:
            state = _read_state(root_dir) or {}
            print("STATUS: TIMEOUT_STILL_RUNNING")
            print(f"TASK_ID: {task_id}")
            print(f"WAITED_SEC: {timeout:.1f}")
            print(f"WORKER_STATUS: {state.get('status', 'unknown')} (current_task={state.get('current_task')})")
            jobs = state.get("jobs") or []
            if jobs:
                print("ACTIVE_JOBS:")
                for j in jobs:
                    print(f"  - {j['id']} [{j['status']}] pid={j['pid']} elapsed={j['elapsed_sec']}s log={j['log_path']}")
            return 2

        time.sleep(poll)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Wait for a gw-repl task result")
    parser.add_argument("task_id", help="Task ID (filename without .py)")
    parser.add_argument("--root", default=None, help="gw-repl root directory")
    parser.add_argument("--timeout", type=float, default=30.0, help="Max seconds to wait")
    parser.add_argument("--poll", type=float, default=0.05, help="Poll interval in seconds")
    args = parser.parse_args(argv)
    return wait_for_task(
        task_id=args.task_id,
        root_dir=resolve_root(args.root),
        timeout=args.timeout,
        poll=args.poll,
    )


if __name__ == "__main__":
    raise SystemExit(main())
