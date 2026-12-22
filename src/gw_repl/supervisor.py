from __future__ import annotations

import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from gw_repl.config import ReplConfig, load_config
from gw_repl.drive_bus import DriveBusManager
from gw_repl.kernel import ExecOutcome
from gw_repl.rpc_server import RpcBridgeServer
from gw_repl.tunnel import CloudflaredTunnelManager
from gw_repl.worker import _atomic_write_text, extract_ready_code, format_outcome

DIRECTIVE_RE = re.compile(r"^\s*#\s*gw-repl\s*:\s*([a-zA-Z0-9_]+)\s*=\s*(.+?)\s*$")


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def sanitize_session_name(raw: str | None) -> str:
    if not raw:
        return "default"
    cleaned = "".join(c if c.isalnum() or c in "-_" else "_" for c in raw.strip())[:32]
    return cleaned or "default"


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
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    else:
        try:
            os.kill(pid, 9)
        except OSError:
            pass


class KernelClient:
    """Manages an isolated kernel_proc subprocess over JSON-line stdio pipes."""

    def __init__(
        self,
        config: ReplConfig,
        python_exe: str | None = None,
        session_name: str = "default",
    ) -> None:
        self.config = config
        self.session_name = session_name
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
            "--session",
            self.session_name,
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
            raise RuntimeError(f"Kernel[{self.session_name}] failed to start within 15s using {self.python_exe}") from exc

        if not handshake or not handshake.get("ready"):
            err_tail = ""
            if self.proc and self.proc.stderr:
                try:
                    err_tail = self.proc.stderr.read()
                except Exception:
                    pass
            self.force_kill()
            raise RuntimeError(
                f"Kernel[{self.session_name}] exited during startup ({self.python_exe}): {err_tail.strip()}"
            )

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

    def query_status_if_idle(self) -> None:
        if not self.is_alive():
            return
        try:
            self.send_request({"op": "status"})
            got, resp = self.poll_response(timeout=0.3)
            if got and resp and resp.get("ok"):
                self.cwd = str(resp.get("cwd", self.cwd))
                self.vars = dict(resp.get("vars", self.vars))
                self.jobs = list(resp.get("jobs", self.jobs))
        except Exception:
            pass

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


@dataclass
class PendingTask:
    task_id: str
    session: str
    code: str
    running_py: Path
    meta_path: Path
    out_path: Path
    timeout_sec: float
    target_python: str | None
    done_event: threading.Event


class SessionSlot:
    """Dedicated worker thread + isolated KernelClient for one named session."""

    def __init__(self, supervisor: ReplSupervisor, name: str) -> None:
        self.supervisor = supervisor
        self.name = name
        self.kernel = KernelClient(supervisor.config, session_name=name)
        self.task_queue: queue.Queue[PendingTask | None] = queue.Queue()
        self.current_task: str | None = None
        self.last_active_epoch: float = time.time()
        self.closed = False
        self._abort_current = threading.Event()
        self._kernel_io_lock = threading.Lock()
        self.thread = threading.Thread(target=self._run_loop, name=f"gw-repl-{name}", daemon=True)
        self.thread.start()

    def enqueue(self, task: PendingTask) -> None:
        self.last_active_epoch = time.time()
        self.task_queue.put(task)

    def refresh_jobs_if_idle(self) -> None:
        if self.is_idle() and self.has_running_jobs():
            if self._kernel_io_lock.acquire(blocking=False):
                try:
                    if self.is_idle():
                        self.kernel.query_status_if_idle()
                finally:
                    self._kernel_io_lock.release()

    def has_running_jobs(self) -> bool:
        return any(j.get("status") == "running" for j in self.kernel.jobs)

    def is_idle(self) -> bool:
        return self.current_task is None and self.task_queue.empty()

    def restart(self) -> None:
        self._abort_current.set()
        if self.current_task is None and self.kernel.is_alive():
            with self._kernel_io_lock:
                self.kernel.start()
            self._abort_current.clear()

    def close(self, kill_jobs: bool = True) -> None:
        if self.closed:
            return
        self.closed = True
        self._abort_current.set()
        self.task_queue.put(None)
        self.thread.join(timeout=4.0)
        with self._kernel_io_lock:
            self.kernel.stop(kill_jobs=kill_jobs)

    def snapshot(self) -> dict[str, Any]:
        return {
            "session": self.name,
            "kernel_pid": self.kernel.kernel_pid,
            "python_exe": self.kernel.python_exe,
            "status": "busy" if self.current_task else "idle",
            "current_task": self.current_task,
            "cwd": self.kernel.cwd,
            "last_active_epoch": round(self.last_active_epoch, 3),
            "vars": dict(self.kernel.vars),
            "jobs": list(self.kernel.jobs),
        }

    def _run_loop(self) -> None:
        while not self.closed:
            try:
                task = self.task_queue.get(timeout=0.2)
            except queue.Empty:
                continue
            if task is None:
                break
            self._execute_task(task)

    def _execute_task(self, task: PendingTask) -> None:
        sup = self.supervisor
        self._abort_current.clear()
        self.current_task = task.task_id
        self.last_active_epoch = time.time()
        sup.write_state(force=True)
        sup._log(f"RUN  [{self.name}] {task.task_id}")

        t0 = time.perf_counter()
        status_override: str | None = None
        with self._kernel_io_lock:
            try:
                target_py = task.target_python or self.kernel.python_exe
                self.kernel.ensure_running(python_exe=target_py)
                self.kernel.send_request(
                    {
                        "op": "exec",
                        "task_id": task.task_id,
                        "code": task.code,
                        "filename": str(task.running_py),
                    }
                )
                deadline = time.time() + task.timeout_sec
                resp: dict[str, Any] | None = None
                timed_out = False
                while True:
                    if sup._stop_event.is_set() or self._abort_current.is_set():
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
                    if not sup._stop_event.is_set() and not self.closed:
                        self.kernel.start()
                    outcome = ExecOutcome(
                        ok=False,
                        elapsed_sec=elapsed,
                        stdout="",
                        stderr=(
                            f"Task exceeded hard timeout ({task.timeout_sec:.1f}s) or was aborted; "
                            f"kernel[{self.name}] killed and respawned."
                        ),
                        result_repr=None,
                        tb=None,
                    )
                elif resp is None:
                    self.kernel.force_kill()
                    if not sup._stop_event.is_set() and not self.closed:
                        self.kernel.start()
                    status_override = "KERNEL_CRASHED"
                    outcome = ExecOutcome(
                        ok=False,
                        elapsed_sec=elapsed,
                        stdout="",
                        stderr=f"Kernel[{self.name}] subprocess exited unexpectedly and was respawned.",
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
            task.out_path,
            format_outcome(
                task.task_id,
                outcome,
                status_override=status_override,
                cwd=self.kernel.cwd,
            ),
        )

        done_py = sup.config.done_dir / task.running_py.name
        if done_py.exists():
            done_py = sup.config.done_dir / f"{task.task_id}_{int(time.time())}.py"
        try:
            os.replace(task.running_py, done_py)
        except OSError:
            pass
        if task.meta_path.exists():
            try:
                task.meta_path.unlink()
            except OSError:
                pass

        tag = status_override or ("OK" if outcome.ok else "ERR")
        sup._log(f"{tag:<4} [{self.name}] {task.task_id} ({outcome.elapsed_sec:.2f}s)")
        sup.last_completed_task = task.task_id
        self.current_task = None
        self.last_active_epoch = time.time()
        sup.write_state(force=True)
        task.done_event.set()
        sup.notify_task_activity()


class ReplSupervisor:
    """Out-of-process supervisor managing file queue, parallel session kernels, /rpc bridge, and Cloudflare tunnel."""

    def __init__(
        self,
        config: ReplConfig | Path,
        on_state_change: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.config = config if isinstance(config, ReplConfig) else load_config(cli_root=config)
        self.config.ensure_dirs()
        self.on_state_change = on_state_change
        self.log_path = self.config.logs_dir / "supervisor.log"
        self.started_at = _now_iso()
        self.last_completed_task: str | None = None
        self.paused = False
        self._seq = 0
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._restart_requested = threading.Event()
        self._lock = threading.Lock()
        self._dispatch_lock = threading.Lock()
        self._sessions_lock = threading.Lock()
        self._activity_cond = threading.Condition()
        self._sessions: dict[str, SessionSlot] = {}
        self._last_heartbeat = 0.0
        self._last_state: dict[str, Any] = {}

        self.rpc_server = RpcBridgeServer(self)
        self.tunnel_manager = CloudflaredTunnelManager(
            self.config,
            get_rpc_port=lambda: self.rpc_server.port,
            on_change=lambda: self.write_state(force=True),
        )
        self.drive_bus = DriveBusManager(
            self,
            on_change=lambda: self.write_state(force=True),
        )
        self._get_or_create_session("default")

    @property
    def kernel(self) -> KernelClient:
        """Default session kernel (backwards-compatible accessor)."""
        return self._get_or_create_session("default").kernel

    @property
    def current_task(self) -> str | None:
        with self._sessions_lock:
            for slot in self._sessions.values():
                if slot.current_task:
                    return slot.current_task
        return None

    def _get_or_create_session(self, name: str) -> SessionSlot:
        clean = sanitize_session_name(name)
        with self._sessions_lock:
            slot = self._sessions.get(clean)
            if slot is None or slot.closed:
                slot = SessionSlot(self, clean)
                self._sessions[clean] = slot
            return slot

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

    def notify_task_activity(self) -> None:
        with self._activity_cond:
            self._activity_cond.notify_all()

    def wait_for_task_activity(self, timeout: float) -> None:
        with self._activity_cond:
            self._activity_cond.wait(timeout=max(0.005, timeout))

    def wake_and_dispatch(self) -> list[PendingTask]:
        dispatched = self.dispatch_ready()
        self._wake_event.set()
        return dispatched

    # -- Bridge & Tunnel lifecycle (independent of session kernels) --

    def start_bridge(self) -> int:
        port = self.rpc_server.start()
        self._log(f"RPC bridge listening on http://127.0.0.1:{port}/rpc")
        self.write_state(force=True)
        return port

    def stop_bridge(self) -> None:
        if self.rpc_server.is_running():
            self.rpc_server.stop()
            self._log("RPC bridge stopped.")
            self.write_state(force=True)

    def start_tunnel(self) -> None:
        if not self.rpc_server.is_running() and self.config.rpc_token:
            self.start_bridge()
        self._log("Starting Cloudflare tunnel daemon...")
        self.tunnel_manager.start()
        self.write_state(force=True)

    def stop_tunnel(self) -> None:
        self._log("Stopping Cloudflare tunnel daemon...")
        self.tunnel_manager.stop()
        self.write_state(force=True)

    def reconnect_tunnel(self) -> None:
        if not self.rpc_server.is_running() and self.config.rpc_token:
            self.start_bridge()
        self._log("Reconnecting Cloudflare tunnel daemon...")
        self.tunnel_manager.reconnect()
        self.write_state(force=True)

    def toggle_tunnel(self) -> bool:
        if self.tunnel_manager.is_wanted():
            self.stop_tunnel()
            return False
        self.start_tunnel()
        return True

    def start_drive_bus(self) -> None:
        self._log("Starting 1P Google Drive Bus daemon...")
        self.drive_bus.start()
        self.write_state(force=True)

    def stop_drive_bus(self) -> None:
        self._log("Stopping 1P Google Drive Bus daemon...")
        self.drive_bus.stop()
        self.write_state(force=True)

    def toggle_drive_bus(self) -> bool:
        if self.drive_bus.is_wanted():
            self.stop_drive_bus()
            return False
        self.start_drive_bus()
        return True

    def get_drive_bus_snapshot(self) -> dict[str, Any]:
        return self.drive_bus.snapshot()

    def get_tunnel_snapshot(self) -> dict[str, Any]:
        return self.tunnel_manager.snapshot()

    def get_rpc_snapshot(self) -> dict[str, Any]:
        return self.rpc_server.snapshot()

    def get_live_jobs_map(self) -> dict[str, dict[str, Any]]:
        with self._sessions_lock:
            slots = list(self._sessions.values())
        for slot in slots:
            slot.refresh_jobs_if_idle()
        jobs_map: dict[str, dict[str, Any]] = {}
        for slot in slots:
            for j in slot.kernel.jobs:
                jid = str(j.get("id") or "")
                if jid:
                    jobs_map[jid] = dict(j)
        return jobs_map

    def restart_session_kernel(self, session_name: str) -> None:
        clean = sanitize_session_name(session_name)
        with self._sessions_lock:
            slot = self._sessions.get(clean)
        if slot is not None:
            self._log(f"Restarting kernel for session '{clean}'...")
            slot.restart()
            self.write_state(force=True)

    def pause(self) -> None:
        self.paused = True
        self._log("Queue paused.")
        self.write_state(force=True)

    def resume(self) -> None:
        self.paused = False
        self._log("Queue resumed.")
        self.write_state(force=True)
        self._wake_event.set()

    def toggle_pause(self) -> bool:
        if self.paused:
            self.resume()
        else:
            self.pause()
        return self.paused

    def request_restart_kernel(self) -> None:
        self._restart_requested.set()
        self._wake_event.set()

    def request_stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()
        self.notify_task_activity()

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
        with self._lock:
            if not force and (now - self._last_heartbeat) < self.config.heartbeat_interval_sec:
                return
            self._last_heartbeat = now
            self._seq += 1
            seq = self._seq

            with self._sessions_lock:
                slots = list(self._sessions.items())
            if not force:
                for _, slot in slots:
                    slot.refresh_jobs_if_idle()
            sessions_map = {name: slot.snapshot() for name, slot in slots}

            default_sess = sessions_map.get("default", {})
            all_jobs: list[dict[str, Any]] = []
            for s in sessions_map.values():
                all_jobs.extend(s.get("jobs", []))

            payload: dict[str, Any] = {
                "seq": seq,
                "pid": os.getpid(),
                "kernel_pid": default_sess.get("kernel_pid"),
                "python_exe": default_sess.get("python_exe", self.config.python_exe),
                "mode": "supervisor",
                "status": self._compute_status(status_override),
                "paused": self.paused,
                "current_task": self.current_task,
                "last_completed_task": self.last_completed_task,
                "cwd": default_sess.get("cwd", str(self.config.root_dir)),
                "started_at": self.started_at,
                "heartbeat_at": _now_iso(),
                "heartbeat_epoch": round(now, 3),
                "sentinel": self.config.sentinel,
                "vars": default_sess.get("vars", {}),
                "jobs": all_jobs,
                "sessions": sessions_map,
                "rpc": self.rpc_server.snapshot(),
                "tunnel": self.tunnel_manager.snapshot(),
                "drive_bus": self.drive_bus.snapshot(),
            }
            _atomic_write_text(
                self.config.state_path,
                json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
            )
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
        elif cmd == "tunnel_start":
            self.start_tunnel()
        elif cmd == "tunnel_stop":
            self.stop_tunnel()
        elif cmd == "tunnel_reconnect":
            self.reconnect_tunnel()
        elif cmd == "tunnel_toggle":
            self.toggle_tunnel()
        elif cmd == "drive_bus_start":
            self.start_drive_bus()
        elif cmd == "drive_bus_stop":
            self.stop_drive_bus()
        elif cmd == "drive_bus_toggle":
            self.toggle_drive_bus()

    def reclaim_idle_sessions(self, max_idle_sec: float | None = None) -> list[str]:
        limit = self.config.idle_session_timeout_sec if max_idle_sec is None else max_idle_sec
        now = time.time()
        to_close: list[SessionSlot] = []
        with self._sessions_lock:
            for name, slot in list(self._sessions.items()):
                if name == "default":
                    continue
                if slot.is_idle() and not slot.has_running_jobs() and (now - slot.last_active_epoch) >= limit:
                    to_close.append(self._sessions.pop(name))
        reclaimed: list[str] = []
        for slot in to_close:
            slot.close(kill_jobs=False)
            reclaimed.append(slot.name)
            self._log(f"Reclaimed idle session '{slot.name}'.")
        if reclaimed:
            self.write_state(force=True)
        return reclaimed

    def _claim_and_dispatch(self, max_tasks: int | None = None) -> list[PendingTask]:
        with self._dispatch_lock:
            if self.paused:
                return []
            dispatched: list[PendingTask] = []
            candidates = sorted(self.config.inbox_dir.glob("*.py"))
            for src in candidates:
                if max_tasks is not None and len(dispatched) >= max_tasks:
                    break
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
                session_name = sanitize_session_name(directives.get("session"))
                timeout_sec = self.config.default_task_timeout_sec
                if "timeout" in directives:
                    try:
                        timeout_sec = max(0.2, float(directives["timeout"]))
                    except ValueError:
                        pass
                target_python = directives.get("python")

                _atomic_write_text(
                    meta_path,
                    json.dumps(
                        {
                            "task_id": task_id,
                            "session": session_name,
                            "status": "running",
                            "timeout_sec": timeout_sec,
                            "python_exe": target_python or self.config.python_exe,
                            "started_at": _now_iso(),
                            "started_epoch": round(time.time(), 3),
                        },
                        indent=2,
                    )
                    + "\n",
                )

                task = PendingTask(
                    task_id=task_id,
                    session=session_name,
                    code=code,
                    running_py=running_py,
                    meta_path=meta_path,
                    out_path=out_path,
                    timeout_sec=timeout_sec,
                    target_python=target_python,
                    done_event=threading.Event(),
                )
                slot = self._get_or_create_session(session_name)
                slot.enqueue(task)
                dispatched.append(task)
            return dispatched

    def dispatch_ready(self) -> list[PendingTask]:
        return self._claim_and_dispatch(max_tasks=None)

    def process_one(self, wait_complete: bool = True) -> bool:
        tasks = self._claim_and_dispatch(max_tasks=1)
        if not tasks:
            return False
        if wait_complete:
            tasks[0].done_event.wait()
        return True

    def stop_all_sessions(self, kill_jobs: bool = True) -> None:
        with self._sessions_lock:
            slots = list(self._sessions.values())
            self._sessions.clear()
        for slot in slots:
            slot.close(kill_jobs=kill_jobs)

    def run_forever(self, once: bool = False) -> None:
        self._log(
            f"gw-repl supervisor started (pid={os.getpid()}, root={self.config.root_dir}, python={self.config.python_exe})"
        )
        self.kernel.start()
        if not once and self.config.rpc_enabled:
            try:
                self.start_bridge()
            except Exception as exc:
                self._log(f"ERROR starting RPC bridge: {exc}")
        if not once and self.config.tunnel_enabled:
            try:
                self.start_tunnel()
            except Exception as exc:
                self._log(f"ERROR starting Cloudflare tunnel: {exc}")
        if not once and self.config.drive_bus_enabled:
            try:
                self.start_drive_bus()
            except Exception as exc:
                self._log(f"ERROR starting Drive Bus: {exc}")
        self.write_state(force=True)
        try:
            while not self._stop_event.is_set():
                self._check_control_file()
                if self._restart_requested.is_set():
                    self._restart_requested.clear()
                    self._log("Restarting all session kernel subprocesses...")
                    with self._sessions_lock:
                        slots = list(self._sessions.values())
                    for slot in slots:
                        slot.restart()
                    self.write_state(force=True)

                dispatched = self.dispatch_ready()
                if once:
                    for t in dispatched:
                        t.done_event.wait()
                    break

                self.reclaim_idle_sessions()
                if not dispatched:
                    self.write_state(force=False)
                    self._wake_event.wait(self.config.poll_interval_sec)
                    self._wake_event.clear()
        except KeyboardInterrupt:
            self._log("gw-repl supervisor interrupted.")
        finally:
            self.drive_bus.shutdown()
            self.tunnel_manager.shutdown()
            self.rpc_server.stop()
            self.stop_all_sessions(kill_jobs=True)
            self._log("gw-repl supervisor stopped.")
            self.write_state(force=True, status_override="stopped")
