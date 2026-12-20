from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


@dataclass
class ShResult:
    code: int
    stdout: str
    stderr: str
    elapsed: float
    cmd: str

    @property
    def ok(self) -> bool:
        return self.code == 0

    def __repr__(self) -> str:
        parts = [f"ShResult(code={self.code}, elapsed={self.elapsed:.2f}s)"]
        if self.stdout.strip():
            parts.append("--- stdout ---\n" + self.stdout.rstrip())
        if self.stderr.strip():
            parts.append("--- stderr ---\n" + self.stderr.rstrip())
        return "\n".join(parts)


@dataclass
class JobRecord:
    job_id: str
    name: str
    cmd: str
    cwd: str
    log_path: Path
    started_at: str
    started_epoch: float
    is_pty: bool = False
    process: subprocess.Popen[bytes] | None = None
    pty_proc: Any = None
    _log_handle: Any = field(default=None, repr=False)
    _tail_cursor: int = field(default=0, repr=False)

    @property
    def pid(self) -> int | None:
        if self.is_pty and self.pty_proc is not None:
            return getattr(self.pty_proc, "pid", None)
        if self.process is not None:
            return self.process.pid
        return None

    def poll_status(self) -> tuple[str, int | None]:
        if self.is_pty and self.pty_proc is not None:
            if self.pty_proc.isalive():
                return "running", None
            rc = getattr(self.pty_proc, "exitstatus", 0)
            return ("done" if rc == 0 else "failed"), rc

        assert self.process is not None
        rc = self.process.poll()
        if rc is None:
            return "running", None
        if self._log_handle and not self._log_handle.closed:
            try:
                self._log_handle.flush()
                self._log_handle.close()
            except OSError:
                pass
        return ("done" if rc == 0 else "failed"), rc

    def to_dict(self) -> dict[str, Any]:
        status, rc = self.poll_status()
        return {
            "id": self.job_id,
            "name": self.name,
            "pid": self.pid,
            "pty": self.is_pty,
            "status": status,
            "exit_code": rc,
            "cwd": self.cwd,
            "cmd": self.cmd,
            "started_at": self.started_at,
            "elapsed_sec": round(time.time() - self.started_epoch, 2),
            "log_path": str(self.log_path),
        }


class JobManager:
    def __init__(self, root_dir: Path, session_prefix: str = "") -> None:
        self.root_dir = root_dir
        self.logs_dir = root_dir / "logs"
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        self.session_prefix = session_prefix
        self._jobs: dict[str, JobRecord] = {}
        self._counter = 0

    def sh(
        self,
        cmd: str,
        cwd: str | Path | None = None,
        timeout: int | float = 60,
        env: dict[str, str] | None = None,
        shell: str = "powershell",
    ) -> ShResult:
        work_dir = str(cwd) if cwd is not None else os.getcwd()
        merged_env = os.environ.copy()
        merged_env.setdefault("PYTHONIOENCODING", "utf-8")
        if env:
            merged_env.update(env)

        if sys.platform == "win32" and shell == "powershell":
            popen_cmd: str | list[str] = [
                "powershell",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                cmd,
            ]
            use_shell = False
        else:
            popen_cmd = cmd
            use_shell = True

        t0 = time.perf_counter()
        proc = subprocess.run(
            popen_cmd,
            cwd=work_dir,
            env=merged_env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            shell=use_shell,
        )
        elapsed = time.perf_counter() - t0
        return ShResult(
            code=proc.returncode,
            stdout=proc.stdout,
            stderr=proc.stderr,
            elapsed=elapsed,
            cmd=cmd,
        )

    def spawn(
        self,
        name: str,
        cmd: str,
        cwd: str | Path | None = None,
        env: dict[str, str] | None = None,
        shell: str = "powershell",
        pty: bool = False,
    ) -> str:
        self._counter += 1
        safe_name = "".join(c if c.isalnum() or c in "-_" else "_" for c in name)[:32] or "job"
        prefix = f"{self.session_prefix}_" if self.session_prefix else ""
        job_id = f"{prefix}j{self._counter:03d}_{safe_name}"
        work_dir = str(cwd) if cwd is not None else os.getcwd()
        log_path = self.logs_dir / f"{job_id}.log"

        merged_env = os.environ.copy()
        merged_env.setdefault("PYTHONIOENCODING", "utf-8")
        if env:
            merged_env.update(env)

        if pty:
            if sys.platform != "win32":
                raise RuntimeError("pty=True currently uses pywinpty on Windows.")
            try:
                from winpty import PtyProcess  # type: ignore[import-not-found]
            except ModuleNotFoundError as exc:
                raise RuntimeError(
                    "pywinpty is required for pty=True on Windows. Install with: py -3 -m pip install pywinpty"
                ) from exc

            pty_proc = PtyProcess.spawn(cmd, cwd=work_dir, env=merged_env)
            rec = JobRecord(
                job_id=job_id,
                name=name,
                cmd=cmd,
                cwd=work_dir,
                log_path=log_path,
                started_at=_now_iso(),
                started_epoch=time.time(),
                is_pty=True,
                pty_proc=pty_proc,
            )
            self._jobs[job_id] = rec

            def _pump_pty() -> None:
                with open(log_path, "a", encoding="utf-8", errors="replace") as fh:
                    while True:
                        try:
                            chunk = pty_proc.read(4096)
                        except EOFError:
                            break
                        except Exception:
                            if not pty_proc.isalive():
                                break
                            time.sleep(0.05)
                            continue
                        if chunk:
                            fh.write(chunk)
                            fh.flush()

            threading.Thread(target=_pump_pty, daemon=True).start()
            return job_id

        if sys.platform == "win32" and shell == "powershell":
            popen_cmd: str | list[str] = [
                "powershell",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                cmd,
            ]
            use_shell = False
            creationflags = subprocess.CREATE_NEW_PROCESS_GROUP
        elif shell == "none":
            popen_cmd = cmd
            use_shell = False
            creationflags = subprocess.CREATE_NEW_PROCESS_GROUP if sys.platform == "win32" else 0
        else:
            popen_cmd = cmd
            use_shell = True
            creationflags = subprocess.CREATE_NEW_PROCESS_GROUP if sys.platform == "win32" else 0

        log_handle = open(log_path, "wb")
        proc = subprocess.Popen(
            popen_cmd,
            cwd=work_dir,
            env=merged_env,
            stdin=subprocess.PIPE,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            shell=use_shell,
            creationflags=creationflags,
        )
        self._jobs[job_id] = JobRecord(
            job_id=job_id,
            name=name,
            cmd=cmd,
            cwd=work_dir,
            log_path=log_path,
            process=proc,
            started_at=_now_iso(),
            started_epoch=time.time(),
            is_pty=False,
            _log_handle=log_handle,
        )
        return job_id

    def send(self, job_id: str, text: str) -> dict[str, Any]:
        rec = self._jobs.get(job_id)
        if rec is None:
            raise KeyError(f"Unknown job_id: {job_id}")
        status, rc = rec.poll_status()
        if status != "running":
            raise RuntimeError(f"Job {job_id} is not running (status={status}, exit_code={rc})")

        if rec.is_pty and rec.pty_proc is not None:
            rec.pty_proc.write(text)
            return {"id": job_id, "sent_bytes": len(text.encode("utf-8")), "pty": True}

        assert rec.process is not None
        if rec.process.stdin is None:
            raise RuntimeError(f"Job {job_id} has no stdin pipe")
        data = text.encode("utf-8")
        rec.process.stdin.write(data)
        rec.process.stdin.flush()
        return {"id": job_id, "sent_bytes": len(data), "pty": False}

    def jobs(self) -> list[dict[str, Any]]:
        return [rec.to_dict() for rec in self._jobs.values()]

    def tail(self, job_id: str, lines: int = 50, since_last: bool = False) -> str:
        rec = self._jobs.get(job_id)
        if rec is None:
            raise KeyError(f"Unknown job_id: {job_id}")
        rec.poll_status()
        if not rec.log_path.exists():
            return ""
        if since_last:
            with open(rec.log_path, "rb") as fh:
                fh.seek(rec._tail_cursor)
                chunk = fh.read()
                rec._tail_cursor = fh.tell()
            return chunk.decode("utf-8", errors="replace")

        data = rec.log_path.read_bytes()
        rec._tail_cursor = len(data)
        text = data.decode("utf-8", errors="replace")
        all_lines = text.splitlines()
        return "\n".join(all_lines[-lines:])

    def kill(self, job_id: str) -> dict[str, Any]:
        rec = self._jobs.get(job_id)
        if rec is None:
            raise KeyError(f"Unknown job_id: {job_id}")
        status, rc = rec.poll_status()
        if status != "running":
            return {"id": job_id, "status": status, "exit_code": rc, "killed": False}

        if rec.is_pty and rec.pty_proc is not None:
            try:
                rec.pty_proc.terminate(force=True)
            except Exception:
                pass
            status, rc = rec.poll_status()
            return {"id": job_id, "status": status, "exit_code": rc, "killed": True}

        assert rec.process is not None
        if sys.platform == "win32":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(rec.process.pid)],
                capture_output=True,
                check=False,
            )
        else:
            rec.process.terminate()
            try:
                rec.process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                rec.process.kill()

        status, rc = rec.poll_status()
        return {"id": job_id, "status": status, "exit_code": rc, "killed": True}

    def kill_all(self) -> None:
        for job_id in list(self._jobs.keys()):
            try:
                self.kill(job_id)
            except Exception:
                pass
