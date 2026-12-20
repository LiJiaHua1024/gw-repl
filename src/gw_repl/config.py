from __future__ import annotations

import os
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from gw_repl import EOF_SENTINEL

try:
    import tomllib  # type: ignore[import-not-found]
except ModuleNotFoundError:  # pragma: no cover - Python 3.10 fallback
    tomllib = None  # type: ignore[assignment]


@dataclass
class ReplConfig:
    root_dir: Path
    python_exe: str
    poll_interval_sec: float = 0.08
    heartbeat_interval_sec: float = 1.0
    default_task_timeout_sec: float = 120.0
    idle_session_timeout_sec: float = 1800.0
    max_inline_output_chars: int = 24_000
    sentinel: str = EOF_SENTINEL

    @property
    def inbox_dir(self) -> Path:
        return self.root_dir / "inbox"

    @property
    def running_dir(self) -> Path:
        return self.root_dir / "running"

    @property
    def outbox_dir(self) -> Path:
        return self.root_dir / "outbox"

    @property
    def done_dir(self) -> Path:
        return self.root_dir / "done"

    @property
    def logs_dir(self) -> Path:
        return self.root_dir / "logs"

    @property
    def state_path(self) -> Path:
        return self.root_dir / "state.json"

    @property
    def control_path(self) -> Path:
        return self.root_dir / "control.json"

    @property
    def config_path(self) -> Path:
        return self.root_dir / "config.toml"

    def ensure_dirs(self) -> None:
        for d in (self.inbox_dir, self.running_dir, self.outbox_dir, self.done_dir, self.logs_dir):
            d.mkdir(parents=True, exist_ok=True)


def detect_real_python() -> str:
    """Return a real Python executable path, avoiding the WindowsApps Store alias."""
    exe = sys.executable
    if exe and "WindowsApps" not in exe and Path(exe).exists():
        return exe
    for candidate in ("python", "python3"):
        found = shutil.which(candidate)
        if found and "WindowsApps" not in found:
            return found
    return sys.executable or "python"


def detect_cli_python_cmd() -> str:
    """Return a short command suitable for CLI docs/skills on the current platform."""
    if sys.platform == "win32":
        if shutil.which("py"):
            return "py -3"
        found = shutil.which("python")
        if found and "WindowsApps" not in found:
            return "python"
        return f'"{detect_real_python()}"'
    return "python3"


def detect_cloud_sync_provider(path: Path) -> str | None:
    """Return the cloud-sync provider name if path sits inside a synced folder."""
    resolved = path.expanduser().resolve()
    norm = os.path.normcase(str(resolved))

    for env_key in ("OneDrive", "OneDriveConsumer", "OneDriveCommercial"):
        env_val = os.environ.get(env_key)
        if env_val:
            env_norm = os.path.normcase(str(Path(env_val).resolve()))
            if norm == env_norm or norm.startswith(env_norm + os.sep):
                return "OneDrive"

    parts_lower = [p.lower() for p in resolved.parts]
    for part in parts_lower:
        if part == "onedrive" or part.startswith("onedrive -"):
            return "OneDrive"
        if part == "dropbox":
            return "Dropbox"
        if part in ("google drive", "my drive"):
            return "Google Drive"
        if part == "icloud drive" or part == "com~apple~clouddocs":
            return "iCloud Drive"
    return None


def resolve_root(cli_root: str | Path | None = None) -> Path:
    """Resolve workspace root: --root > GW_REPL_ROOT > local config.toml > ~/.gw-repl."""
    if cli_root:
        return Path(cli_root).expanduser().resolve()
    env_root = os.environ.get("GW_REPL_ROOT")
    if env_root:
        return Path(env_root).expanduser().resolve()
    cwd = Path.cwd().resolve()
    if (cwd / "config.toml").exists() or (cwd / "worker.py").exists():
        return cwd
    return (Path.home() / ".gw-repl").resolve()


def _parse_toml_simple(text: str) -> dict[str, Any]:
    if tomllib is not None:
        return tomllib.loads(text)
    data: dict[str, Any] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or line.startswith("[") or "=" not in line:
            continue
        key, val = [p.strip() for p in line.split("=", 1)]
        if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
            data[key] = val[1:-1]
        else:
            try:
                data[key] = float(val) if "." in val else int(val)
            except ValueError:
                data[key] = val
    return data


def load_config(
    cli_root: str | Path | None = None,
    cli_python: str | None = None,
) -> ReplConfig:
    root = resolve_root(cli_root)
    cfg = ReplConfig(root_dir=root, python_exe=detect_real_python())

    config_path = root / "config.toml"
    if config_path.exists():
        try:
            raw = _parse_toml_simple(config_path.read_text(encoding="utf-8"))
        except Exception:
            raw = {}
        section = raw.get("gw_repl", raw)
        if isinstance(section, dict):
            if section.get("python_exe"):
                cfg.python_exe = str(section["python_exe"])
            if section.get("poll_interval_sec") is not None:
                cfg.poll_interval_sec = float(section["poll_interval_sec"])
            if section.get("heartbeat_interval_sec") is not None:
                cfg.heartbeat_interval_sec = float(section["heartbeat_interval_sec"])
            if section.get("default_task_timeout_sec") is not None:
                cfg.default_task_timeout_sec = float(section["default_task_timeout_sec"])
            if section.get("idle_session_timeout_sec") is not None:
                cfg.idle_session_timeout_sec = float(section["idle_session_timeout_sec"])
            if section.get("max_inline_output_chars") is not None:
                cfg.max_inline_output_chars = int(section["max_inline_output_chars"])
            if section.get("sentinel"):
                cfg.sentinel = str(section["sentinel"])

    if cli_python:
        cfg.python_exe = str(cli_python)
    return cfg


def write_default_config(root_dir: Path, python_exe: str | None = None) -> Path:
    root_dir.mkdir(parents=True, exist_ok=True)
    py = (python_exe or detect_real_python()).replace("\\", "\\\\")
    content = (
        "# gw-repl workspace configuration\n"
        "[gw_repl]\n"
        f'python_exe = "{py}"\n'
        "poll_interval_sec = 0.08\n"
        "heartbeat_interval_sec = 1.0\n"
        "default_task_timeout_sec = 120.0\n"
        "idle_session_timeout_sec = 1800.0\n"
        "max_inline_output_chars = 24000\n"
        f'sentinel = "{EOF_SENTINEL}"\n'
    )
    config_path = root_dir / "config.toml"
    config_path.write_text(content, encoding="utf-8")
    return config_path
