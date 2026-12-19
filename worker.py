from __future__ import annotations

import argparse
import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from kernel import ExecOutcome, ReplKernel

EOF_SENTINEL = "# __GW_REPL_EOF__"
POLL_INTERVAL_SEC = 0.08
HEARTBEAT_INTERVAL_SEC = 2.0


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _atomic_write_text(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _extract_ready_code(path: Path) -> str | None:
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return None
    lines = raw.splitlines()
    last_idx = None
    for idx in range(len(lines) - 1, -1, -1):
        if lines[idx].strip():
            last_idx = idx
            break
    if last_idx is None:
        return None
    if lines[last_idx].strip() != EOF_SENTINEL:
        return None
    return "\n".join(lines[:last_idx]) + "\n"


def _format_outcome(task_id: str, outcome: ExecOutcome) -> str:
    lines = [
        f"STATUS: {'OK' if outcome.ok else 'ERROR'}",
        f"TASK_ID: {task_id}",
        f"ELAPSED_SEC: {outcome.elapsed_sec:.3f}",
        f"FINISHED_AT: {_now_iso()}",
        f"CWD: {os.getcwd()}",
    ]
    if outcome.truncated and outcome.full_log_path:
        lines.append(f"FULL_LOG: {outcome.full_log_path}")
    if outcome.stdout:
        lines.extend(["", "=== STDOUT ===", outcome.stdout.rstrip("\n")])
    if outcome.stderr:
        lines.extend(["", "=== STDERR ===", outcome.stderr.rstrip("\n")])
    if outcome.result_repr is not None:
        lines.extend(["", "=== RESULT ===", outcome.result_repr])
    if outcome.tb:
        lines.extend(["", "=== TRACEBACK ===", outcome.tb.rstrip("\n")])
    return "\n".join(lines) + "\n"


class ReplWorker:
    def __init__(self, root_dir: Path) -> None:
        self.root_dir = root_dir.resolve()
        self.inbox_dir = self.root_dir / "inbox"
        self.running_dir = self.root_dir / "running"
        self.outbox_dir = self.root_dir / "outbox"
        self.done_dir = self.root_dir / "done"
        self.logs_dir = self.root_dir / "logs"
        self.state_path = self.root_dir / "state.json"

        for d in (self.inbox_dir, self.running_dir, self.outbox_dir, self.done_dir, self.logs_dir):
            d.mkdir(parents=True, exist_ok=True)

        self.kernel = ReplKernel(self.root_dir)
        self.started_at = _now_iso()
        self.current_task: str | None = None
        self._last_heartbeat = 0.0

    def write_state(self, force: bool = False) -> None:
        now = time.time()
        if not force and (now - self._last_heartbeat) < HEARTBEAT_INTERVAL_SEC:
            return
        self._last_heartbeat = now
        payload: dict[str, Any] = {
            "pid": os.getpid(),
            "status": "busy" if self.current_task else "idle",
            "current_task": self.current_task,
            "cwd": os.getcwd(),
            "started_at": self.started_at,
            "heartbeat_at": _now_iso(),
            "heartbeat_epoch": round(now, 3),
            "sentinel": EOF_SENTINEL,
            "vars": self.kernel.namespace_summary(),
            "jobs": self.kernel.job_manager.jobs(),
        }
        _atomic_write_text(self.state_path, json.dumps(payload, indent=2, ensure_ascii=False) + "\n")

    def process_one(self) -> bool:
        candidates = sorted(self.inbox_dir.glob("*.py"))
        for src in candidates:
            code = _extract_ready_code(src)
            if code is None:
                continue

            task_id = src.stem
            running_py = self.running_dir / src.name
            meta_path = self.running_dir / f"{task_id}.meta.json"
            out_path = self.outbox_dir / f"{task_id}.out.txt"

            try:
                os.replace(src, running_py)
            except OSError:
                continue

            self.current_task = task_id
            _atomic_write_text(
                meta_path,
                json.dumps(
                    {
                        "task_id": task_id,
                        "status": "running",
                        "started_at": _now_iso(),
                        "started_epoch": round(time.time(), 3),
                    },
                    indent=2,
                )
                + "\n",
            )
            self.write_state(force=True)
            print(f"[{_now_iso()}] RUN  {task_id}", flush=True)

            outcome = self.kernel.execute(code, task_id=task_id, filename=str(running_py))
            _atomic_write_text(out_path, _format_outcome(task_id, outcome))

            done_py = self.done_dir / src.name
            if done_py.exists():
                done_py = self.done_dir / f"{task_id}_{int(time.time())}.py"
            try:
                os.replace(running_py, done_py)
            except OSError:
                pass
            if meta_path.exists():
                try:
                    meta_path.unlink()
                except OSError:
                    pass

            status_tag = "OK" if outcome.ok else "ERR"
            print(
                f"[{_now_iso()}] {status_tag:<4} {task_id} ({outcome.elapsed_sec:.2f}s)",
                flush=True,
            )
            self.current_task = None
            self.write_state(force=True)
            return True
        return False

    def run_forever(self, once: bool = False) -> None:
        print(f"[{_now_iso()}] gw-repl worker started (pid={os.getpid()})", flush=True)
        print(f"  root     : {self.root_dir}", flush=True)
        print(f"  sentinel : {EOF_SENTINEL}", flush=True)
        self.write_state(force=True)
        try:
            while True:
                did_work = self.process_one()
                if once:
                    break
                if not did_work:
                    self.write_state(force=False)
                    time.sleep(POLL_INTERVAL_SEC)
        except KeyboardInterrupt:
            print(f"\n[{_now_iso()}] gw-repl worker stopped.", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description="gw-repl persistent Python REPL worker")
    parser.add_argument("--root", default=str(Path(__file__).resolve().parent), help="Workspace root directory")
    parser.add_argument("--once", action="store_true", help="Process at most one ready task and exit")
    args = parser.parse_args()
    worker = ReplWorker(Path(args.root))
    worker.run_forever(once=args.once)


if __name__ == "__main__":
    main()
