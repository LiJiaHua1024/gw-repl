from __future__ import annotations

import argparse
import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from gw_repl import EOF_SENTINEL
from gw_repl.config import ReplConfig, load_config
from gw_repl.kernel import ExecOutcome, ReplKernel


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


import threading


def _atomic_write_text(path: Path, text: str) -> None:
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())
    for attempt in range(5):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if attempt == 4:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
                raise
            time.sleep(0.02 * (attempt + 1))


def extract_ready_code(path: Path, sentinel: str = EOF_SENTINEL) -> str | None:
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
    if lines[last_idx].strip() != sentinel:
        return None
    return "\n".join(lines[:last_idx]) + "\n"


def format_outcome(task_id: str, outcome: ExecOutcome, status_override: str | None = None, cwd: str | None = None) -> str:
    status = status_override or ("OK" if outcome.ok else "ERROR")
    lines = [
        f"STATUS: {status}",
        f"TASK_ID: {task_id}",
        f"ELAPSED_SEC: {outcome.elapsed_sec:.3f}",
        f"FINISHED_AT: {_now_iso()}",
        f"CWD: {cwd or os.getcwd()}",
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
    def __init__(self, root_dir: Path | ReplConfig) -> None:
        if isinstance(root_dir, ReplConfig):
            self.config = root_dir
        else:
            self.config = load_config(cli_root=root_dir)
        self.root_dir = self.config.root_dir.resolve()
        self.inbox_dir = self.config.inbox_dir
        self.running_dir = self.config.running_dir
        self.outbox_dir = self.config.outbox_dir
        self.done_dir = self.config.done_dir
        self.logs_dir = self.config.logs_dir
        self.state_path = self.config.state_path
        self.config.ensure_dirs()

        self.kernel = ReplKernel(
            self.root_dir,
            max_inline_output_chars=self.config.max_inline_output_chars,
        )
        self.started_at = _now_iso()
        self.current_task: str | None = None
        self.last_completed_task: str | None = None
        self._seq = 0
        self._last_heartbeat = 0.0

    def write_state(self, force: bool = False, status_override: str | None = None) -> None:
        now = time.time()
        if not force and (now - self._last_heartbeat) < self.config.heartbeat_interval_sec:
            return
        self._last_heartbeat = now
        self._seq += 1
        payload: dict[str, Any] = {
            "seq": self._seq,
            "pid": os.getpid(),
            "status": status_override or ("busy" if self.current_task else "idle"),
            "current_task": self.current_task,
            "last_completed_task": self.last_completed_task,
            "cwd": os.getcwd(),
            "started_at": self.started_at,
            "heartbeat_at": _now_iso(),
            "heartbeat_epoch": round(now, 3),
            "sentinel": self.config.sentinel,
            "vars": self.kernel.namespace_summary(),
            "jobs": self.kernel.job_manager.jobs(),
        }
        _atomic_write_text(self.state_path, json.dumps(payload, indent=2, ensure_ascii=False) + "\n")

    def process_one(self) -> bool:
        candidates = sorted(self.inbox_dir.glob("*.py"))
        for src in candidates:
            code = extract_ready_code(src, sentinel=self.config.sentinel)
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
            _atomic_write_text(out_path, format_outcome(task_id, outcome))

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
            self.last_completed_task = task_id
            self.current_task = None
            self.write_state(force=True)
            return True
        return False

    def run_forever(self, once: bool = False) -> None:
        print(f"[{_now_iso()}] gw-repl worker started (pid={os.getpid()})", flush=True)
        print(f"  root     : {self.root_dir}", flush=True)
        print(f"  sentinel : {self.config.sentinel}", flush=True)
        self.write_state(force=True)
        try:
            while True:
                did_work = self.process_one()
                if once:
                    break
                if not did_work:
                    self.write_state(force=False)
                    time.sleep(self.config.poll_interval_sec)
        except KeyboardInterrupt:
            print(f"\n[{_now_iso()}] gw-repl worker stopped.", flush=True)
        finally:
            self.write_state(force=True, status_override="stopped")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="gw-repl persistent Python REPL worker")
    parser.add_argument("--root", default=None, help="Workspace root directory")
    parser.add_argument("--once", action="store_true", help="Process at most one ready task and exit")
    args = parser.parse_args(argv)
    worker = ReplWorker(load_config(cli_root=args.root))
    worker.run_forever(once=args.once)


if __name__ == "__main__":
    main()
