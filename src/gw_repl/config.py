from __future__ import annotations

import json
import os
import secrets
import shutil
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from gw_repl import EOF_SENTINEL, __version__

try:
    import tomllib  # type: ignore[import-not-found]
except ModuleNotFoundError:  # pragma: no cover - Python 3.10 fallback
    tomllib = None  # type: ignore[assignment]

DEFAULT_RPC_HOST = "127.0.0.1"
DEFAULT_RPC_PORT = 18790
MAX_RPC_SYNC_WAIT_SEC = 45.0
MIN_RPC_TOKEN_LEN = 24
DEFAULT_EDGE_TARGETS = (
    "region1.v2.argotunnel.com:7844",
    "region2.v2.argotunnel.com:7844",
)


def generate_high_entropy_token() -> str:
    """Generate a 256-bit URL-safe bearer token."""
    return secrets.token_urlsafe(32)


def mask_secret(val: str | None, keep: int = 4) -> str:
    if not val:
        return ""
    if len(val) <= keep * 2 + 4:
        return "***"
    return f"{val[:keep]}...{val[-keep:]}"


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

    # v0.4.0 Local HTTP /rpc bridge settings
    rpc_enabled: bool = False
    rpc_host: str = DEFAULT_RPC_HOST
    rpc_port: int = DEFAULT_RPC_PORT
    rpc_token: str = ""
    cf_access_client_id: str = ""
    cf_access_client_secret: str = ""
    allowed_roots: list[str] = field(default_factory=list)
    max_sync_wait_sec: float = MAX_RPC_SYNC_WAIT_SEC

    # v0.4.0 Cloudflare Tunnel + local 7844 proxy relay settings
    tunnel_enabled: bool = False
    tunnel_mode: str = "named"  # "named" | "quick"
    tunnel_token: str = ""
    tunnel_config_path: str = ""
    public_hostname: str = ""
    proxy_mode: str = "auto"  # "auto" | "force" | "direct"
    proxy_url: str = ""
    cloudflared_path: str = ""
    edge_targets: list[str] = field(default_factory=lambda: list(DEFAULT_EDGE_TARGETS))
    tunnel_backoff_base_sec: float = 1.0
    tunnel_backoff_max_sec: float = 30.0

    # v0.5.0 Zero-popup 1P Google Drive API Message Bus settings
    drive_bus_enabled: bool = False
    drive_bus_folder_name: str = ".gw-repl-bus"
    drive_bus_poll_active_sec: float = 0.4
    drive_bus_poll_idle_sec: float = 1.5
    drive_bus_heartbeat_sec: float = 30.0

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
    def bin_dir(self) -> Path:
        return self.root_dir / "bin"

    @property
    def state_path(self) -> Path:
        return self.root_dir / "state.json"

    @property
    def control_path(self) -> Path:
        return self.root_dir / "control.json"

    @property
    def config_path(self) -> Path:
        return self.root_dir / "config.toml"

    @property
    def bridge_local_path(self) -> Path:
        return self.root_dir / "bridge.local.json"

    @property
    def bridge_export_path(self) -> Path:
        return self.root_dir / "gw_repl_bridge.json"

    @property
    def drive_bus_local_path(self) -> Path:
        return self.root_dir / "drive_bus.local.json"

    @property
    def tunnel_log_path(self) -> Path:
        return self.logs_dir / "tunnel.log"

    @property
    def effective_allowed_roots(self) -> list[Path]:
        raw_list = self.allowed_roots if self.allowed_roots else [str(self.root_dir)]
        resolved: list[Path] = []
        seen: set[str] = set()
        for item in raw_list:
            s = str(item).strip()
            if not s:
                continue
            p = Path(os.path.realpath(Path(s).expanduser()))
            key = os.path.normcase(str(p))
            if key not in seen:
                seen.add(key)
                resolved.append(p)
        if not resolved:
            resolved.append(Path(os.path.realpath(self.root_dir)))
        return resolved

    @property
    def configured_public_base_url(self) -> str:
        host = self.public_hostname.strip()
        if not host:
            return ""
        if host.startswith("https://") or host.startswith("http://"):
            return host.rstrip("/")
        return f"https://{host.rstrip('/')}"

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
        elif val.lower() in ("true", "false"):
            data[key] = val.lower() == "true"
        else:
            try:
                data[key] = float(val) if "." in val else int(val)
            except ValueError:
                data[key] = val
    return data


def _apply_bridge_dict(cfg: ReplConfig, data: dict[str, Any]) -> None:
    if "rpc_enabled" in data and data["rpc_enabled"] is not None:
        cfg.rpc_enabled = bool(data["rpc_enabled"])
    if data.get("rpc_host"):
        cfg.rpc_host = str(data["rpc_host"]).strip()
    if data.get("rpc_port") is not None:
        cfg.rpc_port = int(data["rpc_port"])
    if data.get("rpc_token"):
        cfg.rpc_token = str(data["rpc_token"]).strip()
    if data.get("cf_access_client_id") is not None:
        cfg.cf_access_client_id = str(data["cf_access_client_id"]).strip()
    if data.get("cf_access_client_secret") is not None:
        cfg.cf_access_client_secret = str(data["cf_access_client_secret"]).strip()
    if isinstance(data.get("allowed_roots"), list):
        cfg.allowed_roots = [str(x) for x in data["allowed_roots"] if str(x).strip()]
    if data.get("max_sync_wait_sec") is not None:
        cfg.max_sync_wait_sec = min(MAX_RPC_SYNC_WAIT_SEC, max(0.1, float(data["max_sync_wait_sec"])))

    if "tunnel_enabled" in data and data["tunnel_enabled"] is not None:
        cfg.tunnel_enabled = bool(data["tunnel_enabled"])
    if data.get("tunnel_mode"):
        cfg.tunnel_mode = str(data["tunnel_mode"]).strip().lower()
    if data.get("tunnel_token") is not None:
        cfg.tunnel_token = str(data["tunnel_token"]).strip()
    if data.get("tunnel_config_path") is not None:
        cfg.tunnel_config_path = str(data["tunnel_config_path"]).strip()
    if data.get("public_hostname") is not None:
        cfg.public_hostname = str(data["public_hostname"]).strip()
    if data.get("proxy_mode"):
        cfg.proxy_mode = str(data["proxy_mode"]).strip().lower()
    if data.get("proxy_url") is not None:
        cfg.proxy_url = str(data["proxy_url"]).strip()
    if data.get("cloudflared_path") is not None:
        cfg.cloudflared_path = str(data["cloudflared_path"]).strip()
    if isinstance(data.get("edge_targets"), list) and data["edge_targets"]:
        cfg.edge_targets = [str(x).strip() for x in data["edge_targets"] if str(x).strip()]
    if data.get("tunnel_backoff_base_sec") is not None:
        cfg.tunnel_backoff_base_sec = max(0.05, float(data["tunnel_backoff_base_sec"]))
    if data.get("tunnel_backoff_max_sec") is not None:
        cfg.tunnel_backoff_max_sec = max(cfg.tunnel_backoff_base_sec, float(data["tunnel_backoff_max_sec"]))


def load_config(
    cli_root: str | Path | None = None,
    cli_python: str | None = None,
) -> ReplConfig:
    root = resolve_root(cli_root)
    cfg = ReplConfig(root_dir=root, python_exe=detect_real_python(), allowed_roots=[str(root)])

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

        for sec_name in ("rpc", "tunnel", "bridge"):
            sub_sec = raw.get(sec_name)
            if isinstance(sub_sec, dict):
                _apply_bridge_dict(cfg, sub_sec)

    bridge_local = root / "bridge.local.json"
    if bridge_local.exists():
        try:
            local_data = json.loads(bridge_local.read_text(encoding="utf-8"))
            if isinstance(local_data, dict):
                _apply_bridge_dict(cfg, local_data)
        except Exception:
            pass

    drive_bus_local = root / "drive_bus.local.json"
    if drive_bus_local.exists():
        try:
            db_data = json.loads(drive_bus_local.read_text(encoding="utf-8"))
            if isinstance(db_data, dict):
                if "enabled" in db_data:
                    cfg.drive_bus_enabled = bool(db_data["enabled"])
                if db_data.get("bus_folder_name"):
                    cfg.drive_bus_folder_name = str(db_data["bus_folder_name"]).strip()
                if db_data.get("poll_active_sec") is not None:
                    cfg.drive_bus_poll_active_sec = max(0.1, float(db_data["poll_active_sec"]))
                if db_data.get("poll_idle_sec") is not None:
                    cfg.drive_bus_poll_idle_sec = max(cfg.drive_bus_poll_active_sec, float(db_data["poll_idle_sec"]))
                if db_data.get("heartbeat_interval_sec") is not None:
                    cfg.drive_bus_heartbeat_sec = max(5.0, float(db_data["heartbeat_interval_sec"]))
        except Exception:
            pass

    # Environment variable overrides (never persisted to disk)
    if os.environ.get("GW_REPL_RPC_TOKEN"):
        cfg.rpc_token = os.environ["GW_REPL_RPC_TOKEN"].strip()
    if os.environ.get("GW_REPL_TUNNEL_TOKEN"):
        cfg.tunnel_token = os.environ["GW_REPL_TUNNEL_TOKEN"].strip()
    if os.environ.get("GW_REPL_PUBLIC_HOSTNAME"):
        cfg.public_hostname = os.environ["GW_REPL_PUBLIC_HOSTNAME"].strip()
    if os.environ.get("GW_REPL_PROXY_URL"):
        cfg.proxy_url = os.environ["GW_REPL_PROXY_URL"].strip()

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


def ensure_bridge_local_config(root_dir: Path, enable_rpc: bool = True) -> Path:
    """Create or backfill untracked bridge.local.json with a 256-bit rpc_token and zero hardcoded secrets."""
    root = root_dir.resolve()
    root.mkdir(parents=True, exist_ok=True)
    path = root / "bridge.local.json"
    existing: dict[str, Any] = {}
    if path.exists():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing = loaded
        except Exception:
            existing = {}

    token = str(existing.get("rpc_token", "")).strip()
    if len(token) < MIN_RPC_TOKEN_LEN:
        token = generate_high_entropy_token()

    allowed = existing.get("allowed_roots")
    if not isinstance(allowed, list) or not allowed:
        allowed = [str(root)]

    payload: dict[str, Any] = {
        "rpc_enabled": bool(existing.get("rpc_enabled", enable_rpc)),
        "rpc_host": str(existing.get("rpc_host", DEFAULT_RPC_HOST)),
        "rpc_port": int(existing.get("rpc_port", DEFAULT_RPC_PORT)),
        "rpc_token": token,
        "cf_access_client_id": str(existing.get("cf_access_client_id", "")),
        "cf_access_client_secret": str(existing.get("cf_access_client_secret", "")),
        "allowed_roots": allowed,
        "max_sync_wait_sec": min(MAX_RPC_SYNC_WAIT_SEC, float(existing.get("max_sync_wait_sec", MAX_RPC_SYNC_WAIT_SEC))),
        "tunnel_enabled": bool(existing.get("tunnel_enabled", False)),
        "tunnel_mode": str(existing.get("tunnel_mode", "named")),
        "tunnel_token": str(existing.get("tunnel_token", "")),
        "public_hostname": str(existing.get("public_hostname", "")),
        "proxy_mode": str(existing.get("proxy_mode", "auto")),
        "proxy_url": str(existing.get("proxy_url", "")),
        "cloudflared_path": str(existing.get("cloudflared_path", "")),
        "edge_targets": existing.get("edge_targets") or list(DEFAULT_EDGE_TARGETS),
    }
    tmp = path.with_name(f"bridge.local.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return path


def export_client_bridge_config(
    cfg: ReplConfig,
    public_url: str | None = None,
    out_path: Path | None = None,
) -> Path:
    """Export client-only HTTPS /rpc credentials (never tunnel_token) for private Google Drive sync."""
    base_url = (public_url or cfg.configured_public_base_url).strip().rstrip("/")
    rpc_url = ""
    if base_url:
        rpc_url = base_url if base_url.endswith("/rpc") else f"{base_url}/rpc"

    target = (out_path or cfg.bridge_export_path).resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    payload: dict[str, Any] = {
        "version": __version__,
        "updated_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        "rpc_url": rpc_url,
        "rpc_token": cfg.rpc_token,
        "cf_access_client_id": cfg.cf_access_client_id,
        "cf_access_client_secret": cfg.cf_access_client_secret,
        "workspace_root": str(cfg.root_dir.resolve()),
        "allowed_roots": [str(p) for p in cfg.effective_allowed_roots],
        "max_sync_wait_sec": min(MAX_RPC_SYNC_WAIT_SEC, cfg.max_sync_wait_sec),
    }
    tmp = target.with_name(f"{target.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, target)
    return target
