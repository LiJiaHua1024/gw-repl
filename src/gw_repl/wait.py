from __future__ import annotations

import argparse
import json
import re
import sys
import time
from pathlib import Path
from typing import Any

from gw_repl.config import resolve_root

STALE_HEARTBEAT_SEC = 12.0


def _read_state(root_dir: Path) -> dict[str, Any] | None:
    state_path = root_dir / "state.json"
    if not state_path.exists():
        return None
    try:
        return json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _check_worker_online(root_dir: Path, active_task_ids: list[str] | None = None) -> tuple[bool, str | None]:
    state = _read_state(root_dir)
    if state is None:
        return False, f"STATUS: WORKER_OFFLINE\nREASON: state.json not found in {root_dir}. Start gw-repl first."
    if state.get("status") == "stopped":
        return False, f"STATUS: WORKER_OFFLINE\nREASON: Worker in {root_dir} is stopped. Start gw-repl first."
    age = time.time() - float(state.get("heartbeat_epoch", 0))
    has_running_meta = any(
        (root_dir / "running" / f"{tid}.meta.json").exists() for tid in (active_task_ids or [])
    )
    if age > STALE_HEARTBEAT_SEC and not has_running_meta:
        return (
            False,
            f"STATUS: WORKER_OFFLINE\n"
            f"REASON: Last heartbeat was {age:.1f}s ago (pid={state.get('pid')}). Start gw-repl first.",
        )
    return True, None


def _print_timeout_diagnostics(root_dir: Path, label: str, timeout: float) -> None:
    state = _read_state(root_dir) or {}
    print("STATUS: TIMEOUT_STILL_RUNNING")
    print(f"TARGET: {label}")
    print(f"WAITED_SEC: {timeout:.1f}")
    print(f"WORKER_STATUS: {state.get('status', 'unknown')} (current_task={state.get('current_task')})")
    jobs = state.get("jobs") or []
    if jobs:
        print("ACTIVE_JOBS:")
        for j in jobs:
            print(f"  - {j['id']} [{j['status']}] pid={j['pid']} elapsed={j['elapsed_sec']}s log={j['log_path']}")


def wait_for_task(
    task_id: str,
    root_dir: Path,
    timeout: float = 60.0,
    poll: float = 0.05,
) -> int:
    root_dir = root_dir.resolve()
    out_path = root_dir / "outbox" / f"{task_id}.out.txt"

    if not out_path.exists():
        ok, err = _check_worker_online(root_dir, [task_id])
        if not ok:
            print(err)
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
            _print_timeout_diagnostics(root_dir, task_id, timeout)
            return 2

        time.sleep(poll)


def wait_for_many(
    task_ids: list[str],
    root_dir: Path,
    mode: str = "all",
    timeout: float = 60.0,
    poll: float = 0.05,
) -> int:
    if not task_ids:
        print("STATUS: ERROR\nREASON: No task_ids provided.")
        return 1
    if len(task_ids) == 1 and mode == "all":
        return wait_for_task(task_ids[0], root_dir=root_dir, timeout=timeout, poll=poll)

    root_dir = root_dir.resolve()
    out_paths = {tid: root_dir / "outbox" / f"{tid}.out.txt" for tid in task_ids}
    if not any(p.exists() for p in out_paths.values()):
        ok, err = _check_worker_online(root_dir, task_ids)
        if not ok:
            print(err)
            return 3

    deadline = time.time() + timeout
    while True:
        ready = [tid for tid in task_ids if out_paths[tid].exists()]
        pending = [tid for tid in task_ids if tid not in ready]

        if mode == "any" and ready:
            first_tid = ready[0]
            content = out_paths[first_tid].read_text(encoding="utf-8", errors="replace")
            print(f"COMPLETED_TASK: {first_tid}")
            if pending:
                print(f"PENDING_TASKS: {', '.join(pending)}")
            print()
            sys.stdout.write(content)
            sys.stdout.flush()
            first_line = content.splitlines()[0].strip() if content else ""
            return 0 if first_line == "STATUS: OK" else 1

        if mode == "all" and not pending:
            all_ok = True
            for tid in task_ids:
                content = out_paths[tid].read_text(encoding="utf-8", errors="replace")
                print(f"===== TASK {tid} =====")
                sys.stdout.write(content)
                if not content.endswith("\n"):
                    sys.stdout.write("\n")
                first_line = content.splitlines()[0].strip() if content else ""
                if first_line != "STATUS: OK":
                    all_ok = False
            sys.stdout.flush()
            return 0 if all_ok else 1

        if time.time() >= deadline:
            _print_timeout_diagnostics(
                root_dir,
                f"mode={mode} ready={ready} pending={pending}",
                timeout,
            )
            return 2

        time.sleep(poll)


def _find_job_record(state: dict[str, Any] | None, job_id: str) -> dict[str, Any] | None:
    if not state:
        return None
    for j in state.get("jobs") or []:
        if j.get("id") == job_id:
            return j
    for sess in (state.get("sessions") or {}).values():
        for j in sess.get("jobs") or []:
            if j.get("id") == job_id:
                return j
    return None


def wait_for_job(
    job_id: str,
    root_dir: Path,
    match: str | None = None,
    until_output: bool = False,
    tail_lines: int = 80,
    timeout: float = 60.0,
    poll: float = 0.05,
) -> int:
    root_dir = root_dir.resolve()
    log_path = root_dir / "logs" / f"{job_id}.log"
    regex = re.compile(match) if match else None
    initial_size = log_path.stat().st_size if log_path.exists() else 0

    deadline = time.time() + timeout
    while True:
        state = _read_state(root_dir)
        job = _find_job_record(state, job_id)
        if job and job.get("log_path"):
            log_path = Path(str(job["log_path"]))

        if log_path.exists():
            raw_bytes = log_path.read_bytes()
            text = raw_bytes.decode("utf-8", errors="replace")
            if regex is not None:
                m = regex.search(text)
                if m:
                    print("STATUS: MATCHED")
                    print(f"JOB_ID: {job_id}")
                    print(f"MATCH: {m.group(0)}")
                    print("\n=== LOG TAIL ===")
                    print("\n".join(text.splitlines()[-tail_lines:]))
                    return 0
            if until_output and len(raw_bytes) > initial_size:
                new_text = raw_bytes[initial_size:].decode("utf-8", errors="replace")
                print("STATUS: NEW_OUTPUT")
                print(f"JOB_ID: {job_id}")
                print("\n=== NEW LOG OUTPUT ===")
                sys.stdout.write(new_text)
                if not new_text.endswith("\n"):
                    sys.stdout.write("\n")
                sys.stdout.flush()
                return 0

        if job is not None and job.get("status") in ("done", "failed"):
            status = "JOB_DONE" if job["status"] == "done" else "JOB_FAILED"
            print(f"STATUS: {status}")
            print(f"JOB_ID: {job_id}")
            print(f"EXIT_CODE: {job.get('exit_code')}")
            print(f"ELAPSED_SEC: {job.get('elapsed_sec')}")
            if log_path.exists():
                lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
                print("\n=== LOG TAIL ===")
                print("\n".join(lines[-tail_lines:]))
            return 0 if status == "JOB_DONE" else 1

        if time.time() >= deadline:
            _print_timeout_diagnostics(root_dir, f"job:{job_id}", timeout)
            if log_path.exists():
                lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
                print("\n=== LOG TAIL ===")
                print("\n".join(lines[-min(tail_lines, 40):]))
            return 2

        time.sleep(poll)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Wait synchronously for gw-repl tasks or background jobs")
    parser.add_argument("task_ids", nargs="*", help="One or more Task IDs (filenames without .py)")
    parser.add_argument("--root", default=None, help="gw-repl root directory")
    parser.add_argument("--any", dest="wait_any", action="store_true", help="Return as soon as any task_id completes")
    parser.add_argument("--all", dest="wait_all", action="store_true", help="Wait until all task_ids complete (default)")
    parser.add_argument("--job", default=None, help="Wait for a background job_id instead of task_ids")
    parser.add_argument("--match", default=None, help="With --job, return early when log matches regex")
    parser.add_argument("--until-output", action="store_true", help="With --job, return early when new log bytes arrive")
    parser.add_argument("--tail-lines", type=int, default=80, help="Trailing log lines to print for --job")
    parser.add_argument("--timeout", type=float, default=60.0, help="Max seconds to wait")
    parser.add_argument("--poll", type=float, default=0.05, help="Poll interval in seconds")
    args = parser.parse_args(argv)

    root = resolve_root(args.root)
    if args.job:
        return wait_for_job(
            job_id=args.job,
            root_dir=root,
            match=args.match,
            until_output=args.until_output,
            tail_lines=args.tail_lines,
            timeout=args.timeout,
            poll=args.poll,
        )
    if not args.task_ids:
        parser.error("Provide at least one task_id or --job <job_id>")
    mode = "any" if args.wait_any else "all"
    return wait_for_many(
        task_ids=args.task_ids,
        root_dir=root,
        mode=mode,
        timeout=args.timeout,
        poll=args.poll,
    )


if __name__ == "__main__":
    raise SystemExit(main())
