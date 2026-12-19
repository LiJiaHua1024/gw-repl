from __future__ import annotations

import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from gw_repl.config import ReplConfig, load_config
from gw_repl.kernel import ExecOutcome
from gw_repl.worker import _atomic_write_text, extract_ready_code, format_outcome

DIRECTIVE_RE = re.compile(r"^\s*#\s*gw-repl\s*:\s*([a-zA-Z0-9_]+)\s*=\s*(.+?)\s*$")


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def parse_directives(code: str) -> dict[str, str]:
    directives: dict[str, str] = {}
    for line in code.splitlines()[:20]:
        m = DIRECTIVE_RE.match(line)
        if m:
            directives[m.group(1).lower()] = m.group(2).strip()
    return directives


def _kill_process_tree(pid: int) -> None:
    if sys.platform == "win32":
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(pid)],
            capture_output=True,
            check=False,
        )
    else:
        try:
            os.kill(pid, 9)
        except OSError:
            pass


class KernelClient:
    """Manages an isolated kernel_proc subprocess over JSON-line stdio pipes."""

    def __init__(self, config: ReplConfig, python_exe: str | None = None) -> None:
        self.config = config
        self.python_exe = python_exe or config.python_exe
        self.proc: subprocess.Popen[str] | None = None
        self._resp_queue: queue.Queue[dict[str, Any] | None] = queue.Queue()
        self._reader_thread: threading.Thread | None = None
        self.kernel_pid: int | None = None
        self.cwd: str = str(config.root_dir)
        self.vars: dict[str, str] = {}
        self.jobs: list[dict[str, Any]] = []

    def _package_parent_dir(self) -> str:
        return str(Path(__file__).resolve().parent.parent)

    def start(self) -> None:
        self.stop(kill_jobs=False)
        env = os.environ.copy()
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUNBUFFERED"] = "1"
        src_dir = self._package_parent_dir()
        existing_pp = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = f"{src_dir}{os.pathsep}{existing_pp}" if existing_pp else src_dir

        cmd = [
            self.python_exe,
            "-m",
            "gw_repl.kernel_proc",
            "--root",
            str(self.config.root_dir),
            "--max-inline-chars",
            str(self.config.max_inline_output_chars),
        ]
        creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        self._resp_queue = queue.Queue()
        self.proc = subprocess.Popen(
            cmd,
            cwd=str(self.config.root_dir),
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            creationflags=creationflags,
        )
        self._reader_thread = threading.Thread(target=self._read_stdout_loop, daemon=True)
        self._reader_thread.start()

        try:
            handshake = self._resp_queue.get(timeout=15.0)
        except queue.Empty as exc:
            self.force_kill()
            raise RuntimeError(f"Kernel failed to start within 15s using {self.python_exe}") from exc

        if not handshake or not handshake.get("ready"):
            err_tail = ""
            if self.proc and self.proc.stderr:
                try:
                    err_tail = self.proc.stderr.read()
                except Exception:
                    pass
            self.force_kill()
            raise RuntimeError(f"Kernel exited during startup ({self.python_exe}): {err_tail.strip()}")

        self.kernel_pid = int(handshake.get("pid", self.proc.pid))
        self.cwd = str(handshake.get("cwd", self.config.root_dir))
        self.vars = {}
        self.jobs = []

    def _read_stdout_loop(self) -> None:
        assert self.proc is not None and self.proc.stdout is not None
        try:
            for line in self.proc.stdout:
                s = line.strip()
                if not s:
                    continue
                try:
                    self._resp_queue.put(json.loads(s))
                except json.JSONDecodeError:
                    continue
        finally:
            self._resp_queue.put(None)

    def is_alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def ensure_running(self, python_exe: str | None = None) -> None:
        target = python_exe or self.python_exe
        if not self.is_alive() or os.path.normcase(target) != os.path.normcase(self.python_exe):
            self.python_exe = target
            self.start()

    def send_request(self, payload: dict[str, Any]) -> None:
        assert self.proc is not None and self.proc.stdin is not None
        self.proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
        self.proc.stdin.flush()

    def poll_response(self, timeout: float = 0.1) -> tuple[bool, dict[str, Any] | None]:
        try:
            item = self._resp_queue.get(timeout=timeout)
            return True, item
        except queue.Empty:
            return False, None

    def force_kill(self) -> None:
        if self.proc is not None:
            if self.proc.poll() is None:
                _kill_process_tree(self.proc.pid)
                try:
                    self.proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
            self.proc = None
            self.kernel_pid = None

    def stop(self, kill_jobs: bool = True) -> None:
        if self.proc is None:
            return
        if self.proc.poll() is None:
            try:
                self.send_request({"op": "shutdown", "kill_jobs": kill_jobs})
                self.proc.wait(timeout=3)
            except Exception:
                self.force_kill()
        self.proc = None
        self.kernel_pid = None


class ReplSupervisor:
    """Out-of-process supervisor managing file queue, heartbeats, timeouts, and kernel recovery."""

    def __init__(
        self,
        config: ReplConfig | Path,
        on_state_change: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.config = config if isinstance(config, ReplConfig) else load_config(cli_root=config)
        self.config.ensure_dirs()
        self.on_state_change = on_state_change
        self.kernel = KernelClient(self.config)
        self.log_path = self.config.logs_dir / "supervisor.log"
        self.started_at = _now_iso()
        self.current_task: str | None = None
        self.paused = False
        self._stop_event = threading.Event()
        self._restart_requested = threading.Event()
        self._lock = threading.Lock()
        self._last_heartbeat = 0.0
        self._last_state: dict[str, Any] = {}

    def _log(self, msg: str) -> None:
        line = f"[{_now_iso()}] {msg}"
        try:
            print(line, flush=True)
        except Exception:
            pass
        try:
            with open(self.log_path, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except OSError:
            pass

    def pause(self) -> None:
        self.paused = True
        self._log("Queue paused.")
        self.write_state(force=True)

    def resume(self) -> None:
        self.paused = False
        self._log("Queue resumed.")
        self.write_state(force=True)

    def toggle_pause(self) -> bool:
        if self.paused:
            self.resume()
        else:
            self.pause()
        return self.paused

    def request_restart_kernel(self) -> None:
        self._restart_requested.set()

    def request_stop(self) -> None:
        self._stop_event.set()

    def get_snapshot(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._last_state)

    def _compute_status(self, override: str | None = None) -> str:
        if override:
            return override
        if self.current_task:
            return "busy"
        if self.paused:
            return "paused"
        return "idle"

    def write_state(self, force: bool = False, status_override: str | None = None) -> None:
        now = time.time()
        if not force and (now - self._last_heartbeat) < self.config.heartbeat_interval_sec:
            return
        self._last_heartbeat = now
        payload: dict[str, Any] = {
            "pid": os.getpid(),
            "kernel_pid": self.kernel.kernel_pid,
            "python_exe": self.kernel.python_exe,
            "mode": "supervisor",
            "status": self._compute_status(status_override),
            "paused": self.paused,
            "current_task": self.current_task,
            "cwd": self.kernel.cwd,
            "started_at": self.started_at,
            "heartbeat_at": _now_iso(),
            "heartbeat_epoch": round(now, 3),
            "sentinel": self.config.sentinel,
            "vars": self.kernel.vars,
            "jobs": self.kernel.jobs,
        }
        _atomic_write_text(
            self.config.state_path,
            json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
        )
        with self._lock:
            self._last_state = payload
        if self.on_state_change:
            try:
                self.on_state_change(payload)
            except Exception:
                pass

    def _check_control_file(self) -> None:
        ctrl = self.config.control_path
        if not ctrl.exists():
            return
        try:
            data = json.loads(ctrl.read_text(encoding="utf-8"))
        except Exception:
            data = {}
        try:
            ctrl.unlink()
        except OSError:
            pass

        cmd = str(data.get("command", "")).lower()
        if cmd == "stop":
            self.request_stop()
        elif cmd == "pause":
            self.pause()
        elif cmd == "resume":
            self.resume()
        elif cmd == "restart_kernel":
            self.request_restart_kernel()

    def process_one(self) -> bool:
        if self.paused:
            return False
        candidates = sorted(self.config.inbox_dir.glob("*.py"))
        for src in candidates:
            code = extract_ready_code(src, sentinel=self.config.sentinel)
            if code is None:
                continue

            task_id = src.stem
            running_py = self.config.running_dir / src.name
            meta_path = self.config.running_dir / f"{task_id}.meta.json"
            out_path = self.config.outbox_dir / f"{task_id}.out.txt"

            try:
                os.replace(src, running_py)
            except OSError:
                continue

            directives = parse_directives(code)
            timeout_sec = self.config.default_task_timeout_sec
            if "timeout" in directives:
                try:
                    timeout_sec = max(0.2, float(directives["timeout"]))
                except ValueError:
                    pass
            target_python = directives.get("python") or self.kernel.python_exe

            self.current_task = task_id
            _atomic_write_text(
                meta_path,
                json.dumps(
                    {
                        "task_id": task_id,
                        "status": "running",
                        "timeout_sec": timeout_sec,
                        "python_exe": target_python,
                        "started_at": _now_iso(),
                        "started_epoch": round(time.time(), 3),
                    },
                    indent=2,
                )
                + "\n",
            )
            self.write_state(force=True)
            self._log(f"RUN  {task_id}")

            t0 = time.perf_counter()
            status_override: str | None = None
            try:
                self.kernel.ensure_running(python_exe=target_python)
                self.kernel.send_request(
                    {
                        "op": "exec",
                        "task_id": task_id,
                        "code": code,
                        "filename": str(running_py),
                    }
                )
                deadline = time.time() + timeout_sec
                resp: dict[str, Any] | None = None
                timed_out = False
                while True:
                    self._check_control_file()
                    self.write_state(force=False)
                    if self._stop_event.is_set() or self._restart_requested.is_set():
                        timed_out = True
                        status_override = "ABORTED"
                        break
                    got, item = self.kernel.poll_response(timeout=0.1)
                    if got:
                        resp = item
                        break
                    if time.time() >= deadline:
                        timed_out = True
                        status_override = "TIMEOUT_KILLED"
                        break

                elapsed = time.perf_counter() - t0
                if timed_out:
                    self.kernel.force_kill()
                    self.kernel.start()
                    outcome = ExecOutcome(
                        ok=False,
                        elapsed_sec=elapsed,
                        stdout="",
                        stderr=f"Task exceeded hard timeout ({timeout_sec:.1f}s) or was aborted; kernel killed and respawned.",
                        result_repr=None,
                        tb=None,
                    )
                elif resp is None:
                    self.kernel.force_kill()
                    self.kernel.start()
                    status_override = "KERNEL_CRASHED"
                    outcome = ExecOutcome(
                        ok=False,
                        elapsed_sec=elapsed,
                        stdout="",
                        stderr="Kernel subprocess exited unexpectedly and was respawned.",
                        result_repr=None,
                        tb=None,
                    )
                else:
                    od = resp["outcome"]
                    outcome = ExecOutcome(**od)
                    self.kernel.cwd = str(resp.get("cwd", self.kernel.cwd))
                    self.kernel.vars = dict(resp.get("vars", {}))
                    self.kernel.jobs = list(resp.get("jobs", []))
            except Exception as exc:
                outcome = ExecOutcome(
                    ok=False,
                    elapsed_sec=time.perf_counter() - t0,
                    stdout="",
                    stderr=f"Supervisor error: {exc}",
                    result_repr=None,
                    tb=None,
                )

            _atomic_write_text(
                out_path,
                format_outcome(
                    task_id,
                    outcome,
                    status_override=status_override,
                    cwd=self.kernel.cwd,
                ),
            )

            done_py = self.config.done_dir / src.name
            if done_py.exists():
                done_py = self.config.done_dir / f"{task_id}_{int(time.time())}.py"
            try:
                os.replace(running_py, done_py)
            except OSError:
                pass
            if meta_path.exists():
                try:
                    meta_path.unlink()
                except OSError:
                    pass

            tag = status_override or ("OK" if outcome.ok else "ERR")
            self._log(f"{tag:<4} {task_id} ({outcome.elapsed_sec:.2f}s)")
            self.current_task = None
            self.write_state(force=True)
            return True
        return False

    def run_forever(self, once: bool = False) -> None:
        self._log(
            f"gw-repl supervisor started (pid={os.getpid()}, root={self.config.root_dir}, python={self.kernel.python_exe})"
        )
        self.kernel.start()
        self.write_state(force=True)
        try:
            while not self._stop_event.is_set():
                self._check_control_file()
                if self._restart_requested.is_set():
                    self._restart_requested.clear()
                    self._log("Restarting isolated kernel subprocess...")
                    self.kernel.start()
                    self.write_state(force=True)

                did_work = self.process_one()
                if once:
                    break
                if not did_work:
                    self.write_state(force=False)
                    time.sleep(self.config.poll_interval_sec)
        except KeyboardInterrupt:
            self._log("gw-repl supervisor interrupted.")
        finally:
            self.kernel.stop(kill_jobs=True)
            self._log("gw-repl supervisor stopped.")
            self.write_state(force=True, status_override="stopped")
