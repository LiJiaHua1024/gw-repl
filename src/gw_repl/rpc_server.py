from __future__ import annotations

import base64
import fnmatch
import hmac
import json
import os
import re
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING, Any

from gw_repl import __version__
from gw_repl.config import MAX_RPC_SYNC_WAIT_SEC, MIN_RPC_TOKEN_LEN, ReplConfig
from gw_repl.worker import _atomic_write_text

if TYPE_CHECKING:
    from gw_repl.supervisor import PendingTask, ReplSupervisor

WIN_RESERVED_NAMES = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)
TASK_ID_CLEAN_RE = re.compile(r"[^a-zA-Z0-9_-]+")
MAX_READ_CHUNK_BYTES = 8 * 1024 * 1024
DEFAULT_READ_CHUNK_BYTES = 512 * 1024
MAX_RPC_BODY_BYTES = 16 * 1024 * 1024


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


class PathFenceError(PermissionError):
    """Raised when a requested filesystem path falls outside allowed_roots."""


class RpcAuthError(PermissionError):
    """Raised when Bearer or Cloudflare Access token authentication fails."""


def clamp_sync_wait_timeout(requested: float | int | None, configured_max: float = MAX_RPC_SYNC_WAIT_SEC) -> float:
    """Hard-clamp single synchronous HTTP wait duration to <= 45.0s to prevent Cloudflare 524."""
    hard_cap = min(MAX_RPC_SYNC_WAIT_SEC, max(0.05, float(configured_max)))
    if requested is None:
        return hard_cap
    return min(hard_cap, max(0.05, float(requested)))


def verify_rpc_auth(headers: Any, cfg: ReplConfig) -> None:
    expected_token = cfg.rpc_token.strip()
    if len(expected_token) < MIN_RPC_TOKEN_LEN:
        raise RpcAuthError("Server rpc_token is not configured or does not meet minimum entropy length.")

    auth_hdr = str(headers.get("Authorization") or "").strip()
    provided_token = ""
    if auth_hdr.lower().startswith("bearer "):
        provided_token = auth_hdr[7:].strip()
    elif headers.get("X-GW-REPL-Token"):
        provided_token = str(headers.get("X-GW-REPL-Token")).strip()

    if not provided_token or not hmac.compare_digest(
        provided_token.encode("utf-8"),
        expected_token.encode("utf-8"),
    ):
        raise RpcAuthError("Invalid or missing Bearer token.")

    if cfg.cf_access_client_id:
        got_id = str(headers.get("CF-Access-Client-Id") or "").strip()
        has_edge_jwt = bool(str(headers.get("Cf-Access-Jwt-Assertion") or "").strip())
        if not has_edge_jwt:
            if not got_id or not hmac.compare_digest(
                got_id.encode("utf-8"),
                cfg.cf_access_client_id.encode("utf-8"),
            ):
                raise RpcAuthError("Invalid or missing CF-Access-Client-Id header.")
    if cfg.cf_access_client_secret:
        got_sec = str(headers.get("CF-Access-Client-Secret") or "").strip()
        has_edge_jwt = bool(str(headers.get("Cf-Access-Jwt-Assertion") or "").strip())
        if not has_edge_jwt:
            if not got_sec or not hmac.compare_digest(
                got_sec.encode("utf-8"),
                cfg.cf_access_client_secret.encode("utf-8"),
            ):
                raise RpcAuthError("Invalid or missing CF-Access-Client-Secret header.")


def _is_within_real_root(real_target: Path, real_root: Path) -> bool:
    t_norm = Path(os.path.normcase(os.path.realpath(real_target)))
    r_norm = Path(os.path.normcase(os.path.realpath(real_root)))
    try:
        t_norm.relative_to(r_norm)
        return True
    except ValueError:
        return False


def resolve_allowed_path(raw_path: str, cfg: ReplConfig, must_exist: bool = False) -> Path:
    """Canonicalize raw_path with os.path.realpath and enforce allowed_roots containment."""
    s = str(raw_path or "").strip()
    if not s:
        raise PathFenceError("Empty path is not allowed.")
    if "\x00" in s:
        raise PathFenceError("NUL byte in path is not allowed.")

    candidate = Path(s)
    if not candidate.is_absolute():
        candidate = cfg.root_dir / candidate

    for part in candidate.parts:
        stem = part.split(".", 1)[0].upper()
        if stem in WIN_RESERVED_NAMES:
            raise PathFenceError(f"Reserved device name '{part}' is not allowed.")

    real_target = Path(os.path.realpath(candidate))
    roots = cfg.effective_allowed_roots
    root_norms = {os.path.normcase(os.path.realpath(r)) for r in roots}

    if not any(_is_within_real_root(real_target, r) for r in roots):
        raise PathFenceError(f"Path '{raw_path}' resolves outside allowed_roots.")

    probe = candidate
    checked_existing = False
    while True:
        if probe.exists() or probe.is_symlink():
            checked_existing = True
            real_anc = Path(os.path.realpath(probe))
            if not any(_is_within_real_root(real_anc, r) for r in roots):
                raise PathFenceError(f"Ancestor of '{raw_path}' resolves outside allowed_roots.")
            if os.path.normcase(str(real_anc)) in root_norms:
                break
        parent = probe.parent
        if parent == probe:
            break
        probe = parent

    if not checked_existing:
        raise PathFenceError(f"Path '{raw_path}' has no existing root inside allowed_roots.")

    if must_exist and not real_target.exists():
        raise FileNotFoundError(f"Path does not exist: {raw_path}")

    return real_target


def parse_outbox_text(raw: str) -> dict[str, Any]:
    lines = raw.splitlines()
    header: dict[str, str] = {}
    idx = 0
    while idx < len(lines) and lines[idx].strip():
        line = lines[idx]
        if ": " in line:
            k, v = line.split(": ", 1)
            header[k.strip().lower()] = v.strip()
        idx += 1

    sections: dict[str, list[str]] = {}
    current_sec: str | None = None
    for line in lines[idx:]:
        stripped = line.strip()
        if stripped in ("=== STDOUT ===", "=== STDERR ===", "=== RESULT ===", "=== TRACEBACK ==="):
            current_sec = stripped[4:-4].strip().lower()
            sections[current_sec] = []
        elif current_sec is not None:
            sections[current_sec].append(line)

    def _sec(name: str) -> str | None:
        if name not in sections:
            return None
        return "\n".join(sections[name]).rstrip("\n")

    status = header.get("status", "UNKNOWN")
    return {
        "status": status,
        "ok": status == "OK",
        "task_id": header.get("task_id"),
        "elapsed_sec": float(header["elapsed_sec"]) if "elapsed_sec" in header else None,
        "finished_at": header.get("finished_at"),
        "cwd": header.get("cwd"),
        "full_log": header.get("full_log"),
        "stdout": _sec("stdout") or "",
        "stderr": _sec("stderr") or "",
        "result": _sec("result"),
        "traceback": _sec("traceback"),
        "raw_output": raw,
    }


class _ThreadedRpcHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class RpcBridgeServer:
    """Loopback-only high-concurrency HTTP /rpc server coupled to ReplSupervisor."""

    def __init__(self, supervisor: ReplSupervisor) -> None:
        self.supervisor = supervisor
        self.config = supervisor.config
        if self.config.rpc_host not in ("127.0.0.1", "localhost"):
            raise ValueError(f"RpcBridgeServer must bind strictly to loopback, got '{self.config.rpc_host}'")

        self._httpd: _ThreadedRpcHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._metrics_lock = threading.Lock()
        self._task_seq = 0
        self.total_requests = 0
        self.auth_failures = 0
        self.last_request_at: str | None = None
        self.last_request_epoch: float | None = None
        self.last_op: str | None = None
        self.last_status_code: int | None = None

    @property
    def port(self) -> int:
        if self._httpd is None:
            return self.config.rpc_port
        return int(self._httpd.server_address[1])

    @property
    def listen_addr(self) -> str:
        return f"127.0.0.1:{self.port}"

    def is_running(self) -> bool:
        return self._httpd is not None and self._thread is not None and self._thread.is_alive()

    def start(self) -> int:
        if self.is_running():
            return self.port
        bridge = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _drain_small_body(self) -> bool:
                try:
                    cl = int(self.headers.get("Content-Length") or "0")
                except ValueError:
                    return False
                if cl <= 0:
                    return True
                if cl <= 65536:
                    try:
                        self.rfile.read(cl)
                        return True
                    except Exception:
                        return False
                return False

            def _send_json(
                self,
                code: int,
                payload: dict[str, Any],
                op_name: str = "unknown",
                close_conn: bool = False,
            ) -> None:
                body = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
                bridge._record_metric(op_name, code, auth_failed=(code in (401, 403) and op_name == "auth"))
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                if close_conn:
                    self.send_header("Connection", "close")
                    self.close_connection = True
                self.end_headers()
                self.wfile.write(body)
                self.wfile.flush()

            def do_GET(self) -> None:  # noqa: N802
                try:
                    verify_rpc_auth(self.headers, bridge.config)
                except RpcAuthError as exc:
                    self._send_json(
                        401,
                        {"ok": False, "error": "unauthorized", "detail": str(exc)},
                        op_name="auth",
                        close_conn=True,
                    )
                    return
                if self.path.rstrip("/") in ("/rpc", "/healthz"):
                    self._send_json(200, bridge._op_status(), op_name="status")
                else:
                    self._send_json(404, {"ok": False, "error": "not_found"}, op_name="not_found")

            def do_POST(self) -> None:  # noqa: N802
                try:
                    verify_rpc_auth(self.headers, bridge.config)
                except RpcAuthError as exc:
                    drained = self._drain_small_body()
                    self._send_json(
                        401,
                        {"ok": False, "error": "unauthorized", "detail": str(exc)},
                        op_name="auth",
                        close_conn=not drained,
                    )
                    return

                if self.path.split("?", 1)[0].rstrip("/") != "/rpc":
                    drained = self._drain_small_body()
                    self._send_json(404, {"ok": False, "error": "not_found"}, op_name="not_found", close_conn=not drained)
                    return

                try:
                    length = int(self.headers.get("Content-Length") or "0")
                except ValueError:
                    self._send_json(400, {"ok": False, "error": "invalid_content_length"}, op_name="bad_request", close_conn=True)
                    return
                if length <= 0 or length > MAX_RPC_BODY_BYTES:
                    self._send_json(
                        413 if length > MAX_RPC_BODY_BYTES else 400,
                        {"ok": False, "error": "invalid_body_size"},
                        op_name="bad_request",
                        close_conn=True,
                    )
                    return

                raw = self.rfile.read(length)
                try:
                    req = json.loads(raw.decode("utf-8"))
                    if not isinstance(req, dict):
                        raise ValueError("JSON body must be an object")
                except Exception as exc:
                    self._send_json(400, {"ok": False, "error": f"invalid_json: {exc}"}, op_name="bad_request")
                    return

                op = str(req.get("op") or req.get("method") or "").strip().lower()
                try:
                    if op in ("exec", "submit") and req.get("stream"):
                        bridge._handle_streaming_exec_or_wait(self, req, is_exec=True)
                        return
                    if op == "wait" and req.get("stream"):
                        bridge._handle_streaming_exec_or_wait(self, req, is_exec=False)
                        return
                    if op == "fs_read" and req.get("stream_raw"):
                        bridge._handle_raw_stream_read(self, req)
                        return
                    code, payload = bridge.dispatch_payload(req)
                    self._send_json(code, payload, op_name=op or "unknown")
                except PathFenceError as exc:
                    self._send_json(
                        403,
                        {"ok": False, "error": "path_outside_allowed_roots", "detail": str(exc)},
                        op_name=op,
                    )
                except FileNotFoundError as exc:
                    self._send_json(404, {"ok": False, "error": "file_not_found", "detail": str(exc)}, op_name=op)
                except ValueError as exc:
                    self._send_json(400, {"ok": False, "error": "bad_request", "detail": str(exc)}, op_name=op)
                except Exception as exc:
                    self._send_json(500, {"ok": False, "error": "internal_error", "detail": str(exc)}, op_name=op)

        httpd = _ThreadedRpcHTTPServer(("127.0.0.1", self.config.rpc_port), Handler)
        self._httpd = httpd
        self._thread = threading.Thread(
            target=httpd.serve_forever,
            kwargs={"poll_interval": 0.1},
            name="gw-repl-rpc-http",
            daemon=True,
        )
        self._thread.start()
        return self.port

    def stop(self) -> None:
        httpd = self._httpd
        self._httpd = None
        if httpd is not None:
            try:
                httpd.shutdown()
            except Exception:
                pass
            try:
                httpd.server_close()
            except Exception:
                pass
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None

    def _record_metric(self, op_name: str, status_code: int, auth_failed: bool = False) -> None:
        now = time.time()
        with self._metrics_lock:
            self.total_requests += 1
            if auth_failed:
                self.auth_failures += 1
            self.last_request_at = _now_iso()
            self.last_request_epoch = round(now, 3)
            self.last_op = op_name
            self.last_status_code = status_code

    def snapshot(self) -> dict[str, Any]:
        with self._metrics_lock:
            return {
                "enabled": self.is_running(),
                "listen_addr": self.listen_addr if self.is_running() else None,
                "auth_configured": len(self.config.rpc_token.strip()) >= MIN_RPC_TOKEN_LEN,
                "cf_access_configured": bool(self.config.cf_access_client_id),
                "allowed_roots": [str(p) for p in self.config.effective_allowed_roots],
                "max_sync_wait_sec": clamp_sync_wait_timeout(None, self.config.max_sync_wait_sec),
                "total_requests": self.total_requests,
                "auth_failures": self.auth_failures,
                "last_request_at": self.last_request_at,
                "last_request_epoch": self.last_request_epoch,
                "last_op": self.last_op,
                "last_status_code": self.last_status_code,
            }

    def dispatch_payload(self, req: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """Transport-agnostic JSON request dispatcher shared by HTTP /rpc and 1P Google Drive Bus."""
        if not isinstance(req, dict):
            return 400, {"ok": False, "error": "bad_request", "detail": "Request payload must be a JSON object."}
        op = str(req.get("op") or req.get("method") or "").strip().lower()
        try:
            if op in ("status", "ping"):
                return 200, self._op_status()
            if op in ("exec", "submit"):
                return 200, self._op_exec(req)
            if op == "wait":
                return 200, self._op_wait(req)
            if op == "fs_list":
                return 200, self._op_fs_list(req)
            if op == "fs_read":
                return 200, self._op_fs_read(req)
            if op == "fs_write":
                return 200, self._op_fs_write(req)
            if op == "control":
                return 200, self._op_control(req)
            return 400, {"ok": False, "error": f"unknown_op: {op}"}
        except PathFenceError as exc:
            return 403, {"ok": False, "error": "path_outside_allowed_roots", "detail": str(exc)}
        except FileNotFoundError as exc:
            return 404, {"ok": False, "error": "file_not_found", "detail": str(exc)}
        except ValueError as exc:
            return 400, {"ok": False, "error": "bad_request", "detail": str(exc)}
        except Exception as exc:
            return 500, {"ok": False, "error": "internal_error", "detail": str(exc)}

    def _op_status(self) -> dict[str, Any]:
        sup_snap = self.supervisor.get_snapshot()
        if not sup_snap:
            self.supervisor.write_state(force=True)
            sup_snap = self.supervisor.get_snapshot()
        return {
            "ok": True,
            "version": __version__,
            "worker": sup_snap,
            "rpc": self.snapshot(),
            "tunnel": self.supervisor.get_tunnel_snapshot(),
            "drive_bus": self.supervisor.get_drive_bus_snapshot(),
        }

    def _allocate_task_id(self, requested_id: str | None, session: str | None = None) -> str:
        if requested_id:
            clean = TASK_ID_CLEAN_RE.sub("_", requested_id.strip()).strip("_")[:80]
            if clean:
                out_path = self.config.outbox_dir / f"{clean}.out.txt"
                in_path = self.config.inbox_dir / f"{clean}.py"
                run_path = self.config.running_dir / f"{clean}.py"
                if not out_path.exists() and not in_path.exists() and not run_path.exists():
                    return clean
        with self._metrics_lock:
            self._task_seq += 1
            seq = self._task_seq
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        slug = TASK_ID_CLEAN_RE.sub("_", (session or "rpc").strip())[:20] or "rpc"
        return f"{ts}_rpc{seq:04d}_{slug}"

    def _stage_tasks(self, req: dict[str, Any]) -> tuple[list[str], list[PendingTask]]:
        raw_tasks = req.get("tasks")
        items: list[dict[str, Any]]
        if isinstance(raw_tasks, list):
            if not raw_tasks:
                raise ValueError("'tasks' list cannot be empty.")
            items = []
            for entry in raw_tasks:
                if not isinstance(entry, dict):
                    raise ValueError("Each item in 'tasks' must be an object.")
                items.append(entry)
        else:
            if "code" not in req:
                raise ValueError("Provide 'code' (single task) or 'tasks' (batch submission).")
            items = [req]

        task_ids: list[str] = []
        for item in items:
            code = str(item.get("code") or "")
            session = item.get("session")
            timeout_sec = item.get("timeout_sec")
            python_exe = item.get("python_exe")
            tid = self._allocate_task_id(item.get("task_id"), session=str(session) if session else None)

            headers: list[str] = []
            if session and "# gw-repl: session=" not in code:
                headers.append(f"# gw-repl: session={session}")
            if timeout_sec is not None and "# gw-repl: timeout=" not in code:
                headers.append(f"# gw-repl: timeout={float(timeout_sec)}")
            if python_exe and "# gw-repl: python=" not in code:
                headers.append(f"# gw-repl: python={python_exe}")

            body_parts = [*headers, code.rstrip("\n"), self.config.sentinel, ""]
            payload_text = "\n".join(body_parts)
            _atomic_write_text(self.config.inbox_dir / f"{tid}.py", payload_text)
            task_ids.append(tid)

        dispatched = self.supervisor.wake_and_dispatch()
        return task_ids, dispatched

    def _op_exec(self, req: dict[str, Any]) -> dict[str, Any]:
        task_ids, _ = self._stage_tasks(req)
        should_wait = bool(req.get("wait", True))
        if not should_wait:
            return {
                "ok": True,
                "status": "SUBMITTED",
                "task_ids": task_ids,
            }
        wait_req = {
            "task_ids": task_ids,
            "mode": str(req.get("wait_mode") or req.get("mode") or "all"),
            "timeout_sec": req.get("wait_timeout_sec", req.get("timeout_sec_wait")),
        }
        res = self._op_wait(wait_req)
        res["submitted_task_ids"] = task_ids
        return res

    def _wait_tasks_core(
        self,
        task_ids: list[str],
        mode: str,
        timeout_sec: float,
    ) -> dict[str, Any]:
        clean_mode = "any" if mode.strip().lower() == "any" else "all"
        out_paths = {tid: self.config.outbox_dir / f"{tid}.out.txt" for tid in task_ids}
        deadline = time.monotonic() + timeout_sec

        while True:
            ready = [tid for tid in task_ids if out_paths[tid].exists()]
            pending = [tid for tid in task_ids if tid not in ready]

            if clean_mode == "any" and ready:
                first_tid = ready[0]
                parsed = parse_outbox_text(out_paths[first_tid].read_text(encoding="utf-8", errors="replace"))
                return {
                    "ok": parsed["ok"],
                    "status": parsed["status"],
                    "exit_code": 0 if parsed["ok"] else 1,
                    "mode": "any",
                    "clamped_timeout_sec": timeout_sec,
                    "completed_task": first_tid,
                    "completed_tasks": {first_tid: parsed},
                    "pending_tasks": pending,
                }

            if clean_mode == "all" and not pending:
                results: dict[str, dict[str, Any]] = {}
                all_ok = True
                for tid in task_ids:
                    parsed = parse_outbox_text(out_paths[tid].read_text(encoding="utf-8", errors="replace"))
                    results[tid] = parsed
                    if not parsed["ok"]:
                        all_ok = False
                single = results[task_ids[0]] if len(task_ids) == 1 else None
                return {
                    "ok": all_ok,
                    "status": single["status"] if single else ("OK" if all_ok else "ERROR"),
                    "exit_code": 0 if all_ok else 1,
                    "mode": "all",
                    "clamped_timeout_sec": timeout_sec,
                    "completed_tasks": results,
                    "pending_tasks": [],
                }

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                partial = {
                    tid: parse_outbox_text(out_paths[tid].read_text(encoding="utf-8", errors="replace"))
                    for tid in ready
                }
                return {
                    "ok": False,
                    "status": "TIMEOUT_STILL_RUNNING",
                    "exit_code": 2,
                    "mode": clean_mode,
                    "clamped_timeout_sec": timeout_sec,
                    "completed_tasks": partial,
                    "pending_tasks": pending,
                }

            self.supervisor.wait_for_task_activity(min(0.04, remaining))

    def _wait_job_core(
        self,
        job_id: str,
        match: str | None,
        until_output: bool,
        from_offset: int | None,
        tail_lines: int,
        timeout_sec: float,
    ) -> dict[str, Any]:
        log_path = self.config.logs_dir / f"{job_id}.log"
        regex = re.compile(match) if match else None
        if from_offset is not None:
            initial_size = max(0, int(from_offset))
        else:
            initial_size = log_path.stat().st_size if log_path.exists() else 0

        deadline = time.monotonic() + timeout_sec
        while True:
            snap = self.supervisor.get_live_jobs_map()
            job = snap.get(job_id)
            if job and job.get("log_path"):
                log_path = Path(str(job["log_path"]))

            cur_size = initial_size
            text = ""
            if log_path.exists():
                raw_bytes = log_path.read_bytes()
                cur_size = len(raw_bytes)
                text = raw_bytes.decode("utf-8", errors="replace")
                if regex is not None:
                    search_region = raw_bytes[initial_size:].decode("utf-8", errors="replace") if from_offset is not None else text
                    m = regex.search(search_region)
                    if m:
                        return {
                            "ok": True,
                            "status": "MATCHED",
                            "exit_code": 0,
                            "clamped_timeout_sec": timeout_sec,
                            "job_id": job_id,
                            "job": job,
                            "match": m.group(0),
                            "log_offset": cur_size,
                            "log_tail": "\n".join(text.splitlines()[-tail_lines:]),
                        }
                if until_output and cur_size > initial_size:
                    new_text = raw_bytes[initial_size:].decode("utf-8", errors="replace")
                    return {
                        "ok": True,
                        "status": "NEW_OUTPUT",
                        "exit_code": 0,
                        "clamped_timeout_sec": timeout_sec,
                        "job_id": job_id,
                        "job": job,
                        "new_output": new_text,
                        "log_offset": cur_size,
                        "log_tail": "\n".join(text.splitlines()[-tail_lines:]),
                    }

            if job is not None and job.get("status") in ("done", "failed"):
                st = "JOB_DONE" if job["status"] == "done" else "JOB_FAILED"
                return {
                    "ok": st == "JOB_DONE",
                    "status": st,
                    "exit_code": 0 if st == "JOB_DONE" else 1,
                    "clamped_timeout_sec": timeout_sec,
                    "job_id": job_id,
                    "job": job,
                    "log_offset": cur_size,
                    "log_tail": "\n".join(text.splitlines()[-tail_lines:]),
                }

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return {
                    "ok": False,
                    "status": "TIMEOUT_STILL_RUNNING",
                    "exit_code": 2,
                    "clamped_timeout_sec": timeout_sec,
                    "job_id": job_id,
                    "job": job,
                    "log_offset": cur_size,
                    "log_tail": "\n".join(text.splitlines()[-min(tail_lines, 40):]),
                }

            time.sleep(min(0.04, remaining))

    def _op_wait(self, req: dict[str, Any]) -> dict[str, Any]:
        clamped = clamp_sync_wait_timeout(req.get("timeout_sec"), self.config.max_sync_wait_sec)
        job_id = req.get("job_id") or req.get("job")
        if job_id:
            return self._wait_job_core(
                job_id=str(job_id),
                match=str(req["match"]) if req.get("match") else None,
                until_output=bool(req.get("until_output", False)),
                from_offset=int(req["from_offset"]) if req.get("from_offset") is not None else None,
                tail_lines=int(req.get("tail_lines", 80)),
                timeout_sec=clamped,
            )

        raw_ids = req.get("task_ids")
        if isinstance(raw_ids, list):
            task_ids = [str(x).strip() for x in raw_ids if str(x).strip()]
        elif req.get("task_id"):
            task_ids = [str(req["task_id"]).strip()]
        else:
            raise ValueError("wait requires 'task_ids' (or 'task_id') or 'job_id'.")
        if not task_ids:
            raise ValueError("task_ids cannot be empty.")

        return self._wait_tasks_core(
            task_ids=task_ids,
            mode=str(req.get("mode", "all")),
            timeout_sec=clamped,
        )

    def _handle_streaming_exec_or_wait(
        self,
        handler: BaseHTTPRequestHandler,
        req: dict[str, Any],
        is_exec: bool,
    ) -> None:
        op_name = "exec_stream" if is_exec else "wait_stream"
        try:
            if is_exec:
                task_ids, _ = self._stage_tasks(req)
                mode = str(req.get("wait_mode") or req.get("mode") or "all")
                total_budget = min(300.0, max(0.2, float(req.get("max_stream_wait_sec", 120.0))))
                slice_sec = min(15.0, max(0.1, float(req.get("heartbeat_sec", 15.0))))
            else:
                raw_ids = req.get("task_ids") or ([req["task_id"]] if req.get("task_id") else [])
                task_ids = [str(x).strip() for x in raw_ids if str(x).strip()]
                if not task_ids:
                    raise ValueError("stream wait requires task_ids")
                mode = str(req.get("mode", "all"))
                total_budget = min(300.0, max(0.2, float(req.get("max_stream_wait_sec", 120.0))))
                slice_sec = min(15.0, max(0.1, float(req.get("heartbeat_sec", 15.0))))
        except Exception as exc:
            body = (json.dumps({"ok": False, "error": str(exc)}) + "\n").encode("utf-8")
            self._record_metric(op_name, 400)
            handler.send_response(400)
            handler.send_header("Content-Type", "application/json; charset=utf-8")
            handler.send_header("Content-Length", str(len(body)))
            handler.end_headers()
            handler.wfile.write(body)
            handler.wfile.flush()
            return

        self._record_metric(op_name, 200)
        handler.send_response(200)
        handler.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
        handler.send_header("Cache-Control", "no-cache, no-store")
        handler.send_header("X-Accel-Buffering", "no")
        handler.send_header("Connection", "close")
        handler.end_headers()

        deadline = time.monotonic() + total_budget
        current_ids = list(task_ids)
        while True:
            rem = deadline - time.monotonic()
            step = min(slice_sec, max(0.05, rem))
            res = self._wait_tasks_core(task_ids=current_ids, mode=mode, timeout_sec=step)
            if is_exec:
                res["submitted_task_ids"] = task_ids
            if res["status"] != "TIMEOUT_STILL_RUNNING" or time.monotonic() >= deadline:
                frame = json.dumps({"type": "result", **res}, ensure_ascii=False) + "\n"
                handler.wfile.write(frame.encode("utf-8"))
                handler.wfile.flush()
                break
            hb = json.dumps(
                {
                    "type": "heartbeat",
                    "ts": _now_iso(),
                    "pending_tasks": res["pending_tasks"],
                },
                ensure_ascii=False,
            ) + "\n"
            handler.wfile.write(hb.encode("utf-8"))
            handler.wfile.flush()
        handler.close_connection = True

    def _op_fs_list(self, req: dict[str, Any]) -> dict[str, Any]:
        target = resolve_allowed_path(str(req.get("path", ".")), self.config, must_exist=True)
        if not target.is_dir():
            raise ValueError(f"Not a directory: {target}")

        pattern = str(req.get("pattern") or "*")
        recursive = bool(req.get("recursive", False))
        max_entries = min(2000, max(1, int(req.get("max_entries", 500))))
        roots = self.config.effective_allowed_roots

        entries: list[dict[str, Any]] = []
        truncated = False
        iterator = target.rglob("*") if recursive else target.iterdir()
        for child in iterator:
            if not fnmatch.fnmatch(child.name, pattern):
                continue
            real_child = Path(os.path.realpath(child))
            if not any(_is_within_real_root(real_child, r) for r in roots):
                continue
            try:
                st = real_child.stat()
                is_dir = real_child.is_dir()
                entries.append(
                    {
                        "name": child.name,
                        "rel_path": str(child.relative_to(target)),
                        "path": str(real_child),
                        "type": "dir" if is_dir else "file",
                        "size_bytes": 0 if is_dir else st.st_size,
                        "mtime": round(st.st_mtime, 3),
                    }
                )
            except OSError:
                continue
            if len(entries) >= max_entries:
                truncated = True
                break

        entries.sort(key=lambda e: (0 if e["type"] == "dir" else 1, e["rel_path"].lower()))
        return {
            "ok": True,
            "path": str(target),
            "entries": entries,
            "truncated": truncated,
        }

    def _op_fs_read(self, req: dict[str, Any]) -> dict[str, Any]:
        target = resolve_allowed_path(str(req.get("path", "")), self.config, must_exist=True)
        if not target.is_file():
            raise ValueError(f"Not a regular file: {target}")

        offset = max(0, int(req.get("offset", 0)))
        max_bytes = min(MAX_READ_CHUNK_BYTES, max(1, int(req.get("max_bytes", DEFAULT_READ_CHUNK_BYTES))))
        encoding = str(req.get("encoding", "utf-8")).strip().lower()

        total_size = target.stat().st_size
        with open(target, "rb") as fh:
            if offset > 0:
                fh.seek(offset)
            chunk = fh.read(max_bytes)

        next_offset = offset + len(chunk)
        eof = next_offset >= total_size
        if encoding == "base64":
            content = base64.b64encode(chunk).decode("ascii")
        else:
            content = chunk.decode(encoding, errors="replace")

        return {
            "ok": True,
            "path": str(target),
            "size_bytes": total_size,
            "offset": offset,
            "read_bytes": len(chunk),
            "next_offset": next_offset,
            "eof": eof,
            "encoding": encoding,
            "content": content,
        }

    def _handle_raw_stream_read(self, handler: BaseHTTPRequestHandler, req: dict[str, Any]) -> None:
        target = resolve_allowed_path(str(req.get("path", "")), self.config, must_exist=True)
        if not target.is_file():
            raise ValueError(f"Not a regular file: {target}")

        offset = max(0, int(req.get("offset", 0)))
        total_size = target.stat().st_size
        max_bytes = min(
            MAX_READ_CHUNK_BYTES,
            max(1, int(req.get("max_bytes", max(1, total_size - offset)))),
        )
        to_send = max(0, min(max_bytes, total_size - offset))
        eof = (offset + to_send) >= total_size

        self._record_metric("fs_read_stream", 200)
        handler.send_response(200)
        handler.send_header("Content-Type", "application/octet-stream")
        handler.send_header("Content-Length", str(to_send))
        handler.send_header("X-GW-File-Size", str(total_size))
        handler.send_header("X-GW-Next-Offset", str(offset + to_send))
        handler.send_header("X-GW-EOF", "true" if eof else "false")
        handler.end_headers()

        remaining = to_send
        with open(target, "rb") as fh:
            if offset:
                fh.seek(offset)
            while remaining > 0:
                buf = fh.read(min(65536, remaining))
                if not buf:
                    break
                handler.wfile.write(buf)
                remaining -= len(buf)
        handler.wfile.flush()

    def _op_fs_write(self, req: dict[str, Any]) -> dict[str, Any]:
        target = resolve_allowed_path(str(req.get("path", "")), self.config, must_exist=False)
        encoding = str(req.get("encoding", "utf-8")).strip().lower()
        raw_content = req.get("content", "")
        if not isinstance(raw_content, str):
            raise ValueError("'content' must be a string (utf-8 text or base64).")

        if encoding == "base64":
            data = base64.b64decode(raw_content.encode("ascii"))
        else:
            data = raw_content.encode(encoding)

        parent = target.parent
        parent.mkdir(parents=True, exist_ok=True)
        resolve_allowed_path(str(parent), self.config, must_exist=True)

        append = bool(req.get("append", False))
        if append:
            with open(target, "ab") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
        else:
            tmp = target.with_name(f"{target.name}.{os.getpid()}.{threading.get_ident()}.tmp")
            with open(tmp, "wb") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            for attempt in range(5):
                try:
                    os.replace(tmp, target)
                    break
                except PermissionError:
                    if attempt == 4:
                        tmp.unlink(missing_ok=True)
                        raise
                    time.sleep(0.02 * (attempt + 1))

        return {
            "ok": True,
            "path": str(target),
            "written_bytes": len(data),
            "size_bytes": target.stat().st_size,
            "mode": "append" if append else "atomic",
        }

    def _op_control(self, req: dict[str, Any]) -> dict[str, Any]:
        action = str(req.get("action") or req.get("command") or "").strip().lower()
        if action == "pause":
            self.supervisor.pause()
        elif action == "resume":
            self.supervisor.resume()
        elif action == "restart_kernel":
            session = req.get("session")
            if session:
                self.supervisor.restart_session_kernel(str(session))
            else:
                self.supervisor.request_restart_kernel()
        elif action == "tunnel_reconnect":
            self.supervisor.reconnect_tunnel()
        elif action == "tunnel_start":
            self.supervisor.start_tunnel()
        elif action == "tunnel_stop":
            self.supervisor.stop_tunnel()
        elif action == "drive_bus_start":
            self.supervisor.start_drive_bus()
        elif action == "drive_bus_stop":
            self.supervisor.stop_drive_bus()
        elif action == "drive_bus_toggle":
            self.supervisor.toggle_drive_bus()
        else:
            raise ValueError(f"Unsupported control action: {action}")
        return {"ok": True, "action": action}
