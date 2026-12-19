from __future__ import annotations

import os
import subprocess
import sys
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
    process: subprocess.Popen[bytes]
    started_at: str
    started_epoch: float
    _log_handle: Any = field(repr=False)

    def poll_status(self) -> tuple[str, int | None]:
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
            "pid": self.process.pid,
            "status": status,
            "exit_code": rc,
            "cwd": self.cwd,
            "cmd": self.cmd,
            "started_at": self.started_at,
            "elapsed_sec": round(time.time() - self.started_epoch, 2),
            "log_path": str(self.log_path),
        }


class JobManager:
    def __init__(self, root_dir: Path) -> None:
        self.root_dir = root_dir
        self.logs_dir = root_dir / "logs"
        self.logs_dir.mkdir(parents=True, exist_ok=True)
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
    ) -> str:
        self._counter += 1
        safe_name = "".join(c if c.isalnum() or c in "-_" else "_" for c in name)[:32] or "job"
        job_id = f"j{self._counter:03d}_{safe_name}"
        work_dir = str(cwd) if cwd is not None else os.getcwd()
        log_path = self.logs_dir / f"{job_id}.log"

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
            creationflags = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            popen_cmd = cmd
            use_shell = True
            creationflags = 0

        log_handle = open(log_path, "wb")
        proc = subprocess.Popen(
            popen_cmd,
            cwd=work_dir,
            env=merged_env,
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
            _log_handle=log_handle,
        )
        return job_id

    def jobs(self) -> list[dict[str, Any]]:
        return [rec.to_dict() for rec in self._jobs.values()]

    def tail(self, job_id: str, lines: int = 50) -> str:
        rec = self._jobs.get(job_id)
        if rec is None:
            raise KeyError(f"Unknown job_id: {job_id}")
        rec.poll_status()
        if not rec.log_path.exists():
            return ""
        text = rec.log_path.read_text(encoding="utf-8", errors="replace")
        all_lines = text.splitlines()
        return "\n".join(all_lines[-lines:])

    def kill(self, job_id: str) -> dict[str, Any]:
        rec = self._jobs.get(job_id)
        if rec is None:
            raise KeyError(f"Unknown job_id: {job_id}")
        status, rc = rec.poll_status()
        if status != "running":
            return {"id": job_id, "status": status, "exit_code": rc, "killed": False}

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
