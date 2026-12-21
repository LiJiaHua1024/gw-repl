from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import threading
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from gw_repl.config import ReplConfig, export_client_bridge_config
from gw_repl.proxy_relay import (
    Local7844Relay,
    ProxyDecision,
    detect_active_tun_adapter,
    detect_system_proxy,
    parse_proxy_spec,
    resolve_proxy_decision,
)

QUICK_TUNNEL_URL_RE = re.compile(r"https://[a-zA-Z0-9-]+\.trycloudflare\.com")
REGISTERED_RE = re.compile(r"Registered tunnel connection|Connection [0-9a-f-]+ registered", re.IGNORECASE)
UNREGISTERED_RE = re.compile(
    r"Unregistered tunnel connection|Connection terminated|failed to serve tunnel connection",
    re.IGNORECASE,
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def resolve_cloudflared_binary(cfg: ReplConfig) -> str | None:
    candidates: list[Path] = []
    if cfg.cloudflared_path.strip():
        candidates.append(Path(cfg.cloudflared_path.strip()).expanduser())

    bin_name = "cloudflared.exe" if sys.platform == "win32" else "cloudflared"
    candidates.append(cfg.bin_dir / bin_name)

    which_cf = shutil.which("cloudflared")
    if which_cf:
        candidates.append(Path(which_cf))

    if sys.platform == "win32":
        candidates.extend(
            [
                Path(r"C:\Program Files (x86)\cloudflared\cloudflared.exe"),
                Path(r"C:\Program Files\cloudflared\cloudflared.exe"),
                Path.home() / "scoop" / "shims" / "cloudflared.exe",
                Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "WinGet" / "Links" / "cloudflared.exe",
            ]
        )

    for c in candidates:
        try:
            if c.is_file():
                return str(c.resolve())
        except OSError:
            continue
    return None


def download_cloudflared_binary(cfg: ReplConfig, proxy_url: str | None = None) -> Path:
    """Download official cloudflared release binary into <root>/bin/cloudflared[.exe]."""
    if sys.platform == "win32":
        asset = "cloudflared-windows-amd64.exe"
        target = cfg.bin_dir / "cloudflared.exe"
    elif sys.platform == "darwin":
        raise RuntimeError("On macOS please install cloudflared via 'brew install cloudflared'.")
    else:
        asset = "cloudflared-linux-amd64"
        target = cfg.bin_dir / "cloudflared"

    url = f"https://github.com/cloudflare/cloudflared/releases/latest/download/{asset}"
    cfg.bin_dir.mkdir(parents=True, exist_ok=True)

    handlers: list[Any] = []
    eff_proxy = (proxy_url or cfg.proxy_url).strip()
    if eff_proxy:
        spec = parse_proxy_spec(eff_proxy)
        if spec.scheme == "http":
            handlers.append(urllib.request.ProxyHandler({"http": spec.env_url, "https": spec.env_url}))

    opener = urllib.request.build_opener(*handlers)
    req = urllib.request.Request(url, headers={"User-Agent": "gw-repl/0.4.0"})
    tmp = target.with_name(f"{target.name}.{os.getpid()}.tmp")
    with opener.open(req, timeout=90.0) as resp, open(tmp, "wb") as out_fh:
        shutil.copyfileobj(resp, out_fh)
        out_fh.flush()
        os.fsync(out_fh.fileno())
    if sys.platform != "win32":
        tmp.chmod(0o755)
    os.replace(tmp, target)
    return target


def resolve_direct_edge_addrs(edge_targets: list[str] | tuple[str, ...]) -> list[str]:
    """Resolve edge hostnames via A records so Fake-IP/TUN environments skip broken SRV lookups."""
    import socket

    from gw_repl.proxy_relay import parse_edge_target

    addrs: list[str] = []
    for raw in edge_targets:
        host, port = parse_edge_target(raw)
        try:
            infos = socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM)
            for info in infos:
                cand = f"{info[4][0]}:{port}"
                if cand not in addrs:
                    addrs.append(cand)
                    break
        except OSError:
            continue
    return addrs


def build_cloudflared_command(
    cloudflared_exe: str,
    mode: str,
    rpc_port: int,
    tunnel_token: str = "",
    relay_port: int | None = None,
    direct_edges: list[str] | None = None,
    tunnel_config_path: str = "",
) -> list[str]:
    prefix: list[str]
    if cloudflared_exe.lower().endswith(".py"):
        prefix = [sys.executable, "-u", cloudflared_exe]
    else:
        prefix = [cloudflared_exe]

    cmd = [*prefix, "tunnel"]
    if tunnel_config_path.strip() and Path(tunnel_config_path.strip()).exists():
        cmd.extend(["--config", str(Path(tunnel_config_path.strip()).resolve())])
    cmd.extend(["--protocol", "http2"])
    if relay_port is not None:
        cmd.extend(["--edge", f"127.0.0.1:{relay_port}"])
    elif direct_edges:
        for edge_addr in direct_edges:
            cmd.extend(["--edge", edge_addr])
    cmd.append("--no-autoupdate")

    clean_mode = (mode or "named").strip().lower()
    if clean_mode == "named":
        if not tunnel_token.strip():
            raise ValueError("Named tunnel mode requires a non-empty tunnel_token.")
        cmd.extend(["run", "--token", tunnel_token.strip()])
    elif clean_mode == "quick":
        cmd.extend(["--url", f"http://127.0.0.1:{rpc_port}"])
    else:
        raise ValueError(f"Unsupported tunnel_mode: {mode}")
    return cmd


def redact_text(text: str, secrets_to_hide: list[str]) -> str:
    out = text
    for sec in secrets_to_hide:
        if sec and len(sec) >= 6 and sec in out:
            out = out.replace(sec, "***")
    return out


class CloudflaredTunnelManager:
    """Supervises local 7844 proxy relay + cloudflared subprocess with exponential backoff."""

    def __init__(
        self,
        config: ReplConfig,
        get_rpc_port: Callable[[], int],
        on_change: Callable[[], None] | None = None,
        tun_detector: Any = detect_active_tun_adapter,
        proxy_detector: Any = detect_system_proxy,
    ) -> None:
        self.config = config
        self.get_rpc_port = get_rpc_port
        self.on_change = on_change
        self.tun_detector = tun_detector
        self.proxy_detector = proxy_detector

        self._lock = threading.Lock()
        self._wake_event = threading.Event()
        self._wanted_running = False
        self._reconnect_requested = False
        self._shutting_down = False
        self._thread: threading.Thread | None = None
        self._proc: subprocess.Popen[str] | None = None
        self._relay: Local7844Relay | None = None

        self.state: str = "off"
        self.public_url: str = config.configured_public_base_url
        self.relay_mode: str = "off"
        self.proxy_masked: str = ""
        self.tun_adapter: str | None = None
        self.registered_connections: int = 0
        self.reconnect_count: int = 0
        self.pid: int | None = None
        self.last_error: str | None = None
        self.started_at: str | None = None
        self._bridge_mtime: float = (
            config.bridge_local_path.stat().st_mtime if config.bridge_local_path.exists() else 0.0
        )

    def _reload_bridge_local_if_changed(self) -> None:
        import json

        from gw_repl.config import _apply_bridge_dict

        bp = self.config.bridge_local_path
        if not bp.exists():
            return
        try:
            mtime = bp.stat().st_mtime
            if mtime <= self._bridge_mtime:
                return
            data = json.loads(bp.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                _apply_bridge_dict(self.config, data)
                self._bridge_mtime = mtime
                self._log("Hot-reloaded updated bridge.local.json settings.")
        except Exception as exc:
            self._log(f"WARN: failed to hot-reload bridge.local.json: {exc}")

    def _log(self, msg: str) -> None:
        safe = redact_text(msg, [self.config.tunnel_token, self.config.rpc_token, self.config.cf_access_client_secret])
        line = f"[{_now_iso()}] {safe}\n"
        try:
            self.config.logs_dir.mkdir(parents=True, exist_ok=True)
            with open(self.config.tunnel_log_path, "a", encoding="utf-8") as fh:
                fh.write(line)
        except OSError:
            pass

    def _notify(self) -> None:
        if self.on_change is not None:
            try:
                self.on_change()
            except Exception:
                pass

    def is_wanted(self) -> bool:
        with self._lock:
            return self._wanted_running

    def start(self) -> None:
        with self._lock:
            if self._shutting_down:
                self._shutting_down = False
            self._wanted_running = True
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(
                    target=self._run_loop,
                    name="gw-repl-tunnel-mgr",
                    daemon=True,
                )
                self._thread.start()
        self._wake_event.set()

    def stop(self) -> None:
        with self._lock:
            self._wanted_running = False
            self._reconnect_requested = False
        self._terminate_current_proc()
        self._stop_relay()
        with self._lock:
            self.state = "off"
            self.registered_connections = 0
            self.pid = None
        self._wake_event.set()
        self._notify()

    def shutdown(self) -> None:
        with self._lock:
            self._shutting_down = True
            self._wanted_running = False
        self._terminate_current_proc()
        self._stop_relay()
        self._wake_event.set()
        t = self._thread
        if t is not None and t.is_alive():
            t.join(timeout=3.0)
        with self._lock:
            self.state = "off"
            self.registered_connections = 0
            self.pid = None

    def reconnect(self) -> None:
        with self._lock:
            if not self._wanted_running:
                self.start()
                return
            self._reconnect_requested = True
        self._log("Manual tunnel reconnect requested.")
        self._terminate_current_proc()
        self._wake_event.set()

    def toggle(self) -> bool:
        if self.is_wanted():
            self.stop()
            return False
        self.start()
        return True

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            relay_snap = self._relay.snapshot() if self._relay is not None else None
            base_url = self.public_url.rstrip("/") if self.public_url else ""
            rpc_url = f"{base_url}/rpc" if base_url and not base_url.endswith("/rpc") else base_url
            return {
                "enabled": self._wanted_running,
                "state": self.state,
                "mode": self.config.tunnel_mode,
                "pid": self.pid,
                "public_url": base_url or None,
                "rpc_url": rpc_url or None,
                "relay_mode": self.relay_mode,
                "relay_port": self._relay.port if (self._relay and self._relay.is_running()) else None,
                "proxy": self.proxy_masked or None,
                "tun_adapter": self.tun_adapter,
                "registered_connections": self.registered_connections,
                "reconnect_count": self.reconnect_count,
                "last_error": self.last_error,
                "started_at": self.started_at,
                "relay": relay_snap,
            }

    def _stop_relay(self) -> None:
        with self._lock:
            relay = self._relay
            self._relay = None
        if relay is not None:
            relay.stop()

    def _terminate_current_proc(self) -> None:
        with self._lock:
            proc = self._proc
        if proc is None or proc.poll() is not None:
            return
        if sys.platform == "win32":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True,
                check=False,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        else:
            try:
                proc.terminate()
                proc.wait(timeout=2.0)
            except Exception:
                try:
                    proc.kill()
                except OSError:
                    pass

    def _prepare_relay(self) -> tuple[ProxyDecision, int | None]:
        decision = resolve_proxy_decision(
            proxy_mode=self.config.proxy_mode,
            explicit_proxy_url=self.config.proxy_url,
            tun_detector=self.tun_detector,
            proxy_detector=self.proxy_detector,
        )
        if decision.mode == "relay" and decision.proxy is not None:
            self._stop_relay()
            relay = Local7844Relay(
                proxy=decision.proxy,
                edge_targets=self.config.edge_targets,
            )
            port = relay.start()
            with self._lock:
                self._relay = relay
                self.relay_mode = f"7844->{decision.proxy.scheme.upper()}({decision.proxy.host}:{decision.proxy.port})"
                self.proxy_masked = decision.proxy.masked_url
                self.tun_adapter = None
            return decision, port

        self._stop_relay()
        with self._lock:
            self.relay_mode = decision.mode
            self.proxy_masked = ""
            self.tun_adapter = decision.tun_adapter
        return decision, None

    def _spawn_hidden_cloudflared(self, cmd: list[str], decision: ProxyDecision) -> subprocess.Popen[str]:
        env = os.environ.copy()
        env["PYTHONIOENCODING"] = "utf-8"
        if decision.proxy is not None:
            if decision.proxy.scheme == "http":
                env["HTTP_PROXY"] = decision.proxy.env_url
                env["HTTPS_PROXY"] = decision.proxy.env_url
            else:
                env["ALL_PROXY"] = decision.proxy.env_url

        kwargs: dict[str, Any] = {
            "cwd": str(self.config.root_dir),
            "env": env,
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.STDOUT,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "bufsize": 1,
        }
        if sys.platform == "win32":
            kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
            si = subprocess.STARTUPINFO()
            si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            si.wShowWindow = 0
            kwargs["startupinfo"] = si

        return subprocess.Popen(cmd, **kwargs)

    def _run_loop(self) -> None:
        attempt = 0
        while not self._shutting_down:
            if not self.is_wanted():
                self._wake_event.wait(0.5)
                self._wake_event.clear()
                attempt = 0
                continue

            self._reload_bridge_local_if_changed()
            cf_exe = resolve_cloudflared_binary(self.config)
            if not cf_exe:
                with self._lock:
                    self.state = "error"
                    self.last_error = "cloudflared binary not found (run 'gw-repl install-cloudflared' or set cloudflared_path)"
                self._log(f"ERROR: {self.last_error}")
                self._notify()
                self._wake_event.wait(5.0)
                self._wake_event.clear()
                continue

            mode = (self.config.tunnel_mode or "named").strip().lower()
            if mode == "named" and not self.config.tunnel_token.strip():
                with self._lock:
                    self.state = "error"
                    self.last_error = "tunnel_mode='named' requires tunnel_token in bridge.local.json"
                self._log(f"ERROR: {self.last_error}")
                self._notify()
                self._wake_event.wait(5.0)
                self._wake_event.clear()
                continue

            try:
                decision, relay_port = self._prepare_relay()
                rpc_port = self.get_rpc_port()
                direct_edges = (
                    resolve_direct_edge_addrs(self.config.edge_targets)
                    if relay_port is None and decision.mode == "tun_direct"
                    else None
                )
                cmd = build_cloudflared_command(
                    cloudflared_exe=cf_exe,
                    mode=mode,
                    rpc_port=rpc_port,
                    tunnel_token=self.config.tunnel_token,
                    relay_port=relay_port,
                    direct_edges=direct_edges,
                    tunnel_config_path=self.config.tunnel_config_path,
                )
            except Exception as exc:
                with self._lock:
                    self.state = "error"
                    self.last_error = str(exc)
                self._log(f"Failed to prepare tunnel command: {exc}")
                self._notify()
                delay = min(self.config.tunnel_backoff_max_sec, self.config.tunnel_backoff_base_sec * (2 ** min(attempt, 8)))
                attempt += 1
                self._wake_event.wait(delay)
                self._wake_event.clear()
                continue

            with self._lock:
                self.state = "starting" if attempt == 0 else "reconnecting"
                self.registered_connections = 0
                if mode == "named":
                    self.public_url = self.config.configured_public_base_url
                else:
                    self.public_url = ""
                self._reconnect_requested = False

            self._log(f"Starting cloudflared ({self.relay_mode}): {' '.join(cmd)}")
            self._notify()

            reached_online = False
            try:
                proc = self._spawn_hidden_cloudflared(cmd, decision)
                with self._lock:
                    self._proc = proc
                    self.pid = proc.pid
                    self.started_at = _now_iso()
                self._notify()

                assert proc.stdout is not None
                for raw_line in proc.stdout:
                    line = raw_line.rstrip("\r\n")
                    if not line:
                        continue
                    self._log(line)

                    m_url = QUICK_TUNNEL_URL_RE.search(line)
                    if m_url:
                        found_url = m_url.group(0).rstrip("/")
                        with self._lock:
                            self.public_url = found_url
                        self._export_bridge_safely(found_url)
                        self._notify()

                    if REGISTERED_RE.search(line):
                        reached_online = True
                        attempt = 0
                        with self._lock:
                            self.registered_connections += 1
                            self.state = "online"
                            self.last_error = None
                            pub = self.public_url
                        if pub:
                            self._export_bridge_safely(pub)
                        self._notify()
                    elif UNREGISTERED_RE.search(line):
                        with self._lock:
                            self.registered_connections = max(0, self.registered_connections - 1)
                            if self.registered_connections == 0 and self._wanted_running:
                                self.state = "reconnecting"
                        self._notify()

                rc = proc.wait(timeout=3.0)
            except Exception as exc:
                rc = -1
                with self._lock:
                    self.last_error = str(exc)
                self._log(f"cloudflared execution exception: {exc}")
            finally:
                with self._lock:
                    self._proc = None
                    self.pid = None
                    self.registered_connections = 0

            if self._shutting_down or not self.is_wanted():
                self._stop_relay()
                with self._lock:
                    self.state = "off"
                self._notify()
                continue

            with self._lock:
                manual = self._reconnect_requested
                self._reconnect_requested = False
                self.reconnect_count += 1
                self.state = "reconnecting"
                if rc != 0 and not manual:
                    self.last_error = f"cloudflared exited with code {rc}"

            if manual:
                attempt = 0
                continue

            if reached_online:
                attempt = 0
            delay = min(
                self.config.tunnel_backoff_max_sec,
                self.config.tunnel_backoff_base_sec * (2 ** min(attempt, 10)),
            )
            attempt += 1
            self._log(f"cloudflared exited (rc={rc}); reconnecting in {delay:.2f}s (attempt #{attempt})")
            self._notify()
            self._wake_event.clear()
            self._wake_event.wait(delay)
            self._wake_event.clear()

    def _export_bridge_safely(self, public_url: str) -> None:
        if not public_url or not self.config.rpc_token:
            return
        try:
            export_client_bridge_config(self.config, public_url=public_url)
        except Exception as exc:
            self._log(f"WARN: failed to export gw_repl_bridge.json: {exc}")


def extract_zone_from_cert_pem(cert_path: Path) -> str | None:
    """Extract the authorized domain name offline from ~/.cloudflared/cert.pem X.509 SAN."""
    import ssl
    import tempfile

    if not cert_path.exists():
        return None
    raw = cert_path.read_text(encoding="utf-8", errors="replace")

    m_cert = re.search(
        r"(-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----)",
        raw,
        flags=re.DOTALL,
    )
    if m_cert and hasattr(ssl, "_ssl") and hasattr(ssl._ssl, "_test_decode_cert"):
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile("w", suffix=".pem", delete=False, encoding="utf-8") as tf:
                tf.write(m_cert.group(1) + "\n")
                tmp_path = Path(tf.name)
            decoded = ssl._ssl._test_decode_cert(str(tmp_path))
            for kind, val in decoded.get("subjectAltName", ()):
                if kind == "DNS":
                    dom = str(val).lstrip("*.").strip().lower()
                    if dom and "." in dom and "argotunnel" not in dom and "cloudflare" not in dom:
                        return dom
        except Exception:
            pass
        finally:
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)

    m_tok = re.search(
        r"-----BEGIN ARGO TUNNEL TOKEN-----\s*(.*?)\s*-----END ARGO TUNNEL TOKEN-----",
        raw,
        flags=re.DOTALL,
    )
    if m_tok:
        import base64
        import http.client
        import json

        try:
            b64_clean = "".join(m_tok.group(1).split())
            tok_data = json.loads(base64.b64decode(b64_clean).decode("utf-8"))
            zone_id = tok_data.get("zoneID")
            api_tok = tok_data.get("apiToken")
            if zone_id and api_tok:
                api_host = ".".join(("api", "cloudflare", "com"))
                conn = http.client.HTTPSConnection(api_host, 443, timeout=10)
                try:
                    conn.request(
                        "GET",
                        f"/client/v4/zones/{zone_id}",
                        headers={"Authorization": f"Bearer {api_tok}", "Content-Type": "application/json"},
                    )
                    resp = conn.getresponse()
                    data = json.loads(resp.read().decode("utf-8"))
                    name = (data.get("result") or {}).get("name")
                    if name:
                        return str(name).strip().lower()
                finally:
                    conn.close()
        except Exception:
            pass
    return None


def auto_provision_named_tunnel(
    cfg: ReplConfig,
    tunnel_name: str = "gw-repl",
    subdomain: str = "gw-repl",
    explicit_hostname: str | None = None,
) -> dict[str, str]:
    """One-click Named Tunnel setup: browser login -> create/reuse tunnel -> route DNS -> write local config."""
    import json

    from gw_repl.config import ensure_bridge_local_config

    cf_exe = resolve_cloudflared_binary(cfg)
    if not cf_exe:
        cf_exe = str(download_cloudflared_binary(cfg))

    cert_path = Path.home() / ".cloudflared" / "cert.pem"
    run_flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    if not cert_path.exists():
        proc_login = subprocess.run(
            [cf_exe, "tunnel", "login"],
            cwd=str(cfg.root_dir),
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=run_flags,
        )
        if proc_login.returncode != 0 or not cert_path.exists():
            raise RuntimeError("Cloudflare browser authorization did not complete (cert.pem not found).")

    if explicit_hostname and explicit_hostname.strip():
        hostname = explicit_hostname.strip().lower()
    else:
        zone = extract_zone_from_cert_pem(cert_path)
        if not zone:
            raise RuntimeError("Could not read domain from cert.pem; pass --hostname <sub.domain> explicitly.")
        sub = subdomain.strip().strip(".")
        hostname = f"{sub}.{zone}" if sub else zone

    list_proc = subprocess.run(
        [cf_exe, "tunnel", "list", "-o", "json"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=run_flags,
    )
    tunnel_id = ""
    if list_proc.returncode == 0 and list_proc.stdout.strip():
        try:
            items = json.loads(list_proc.stdout) or []
            for it in items:
                if it.get("name") == tunnel_name and not it.get("deleted_at"):
                    tunnel_id = str(it.get("id") or "")
                    break
        except Exception:
            pass

    if not tunnel_id:
        cr = subprocess.run(
            [cf_exe, "tunnel", "create", tunnel_name],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=run_flags,
        )
        if cr.returncode != 0:
            raise RuntimeError(f"cloudflared tunnel create failed: {cr.stderr or cr.stdout}")

    tok_proc = subprocess.run(
        [cf_exe, "tunnel", "token", tunnel_name],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=run_flags,
    )
    token = tok_proc.stdout.strip().splitlines()[-1].strip() if tok_proc.stdout.strip() else ""
    if tok_proc.returncode != 0 or not token:
        raise RuntimeError(f"cloudflared tunnel token failed: {tok_proc.stderr or tok_proc.stdout}")

    dns_proc = subprocess.run(
        [cf_exe, "tunnel", "route", "dns", "--overwrite-dns", tunnel_name, hostname],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=run_flags,
    )
    if dns_proc.returncode != 0:
        raise RuntimeError(f"cloudflared tunnel route dns failed: {dns_proc.stderr or dns_proc.stdout}")

    local_yml = cfg.root_dir / "cloudflared.local.yml"
    svc_scheme = "http"
    local_yml.write_text(
        "ingress:\n"
        f"  - hostname: {hostname}\n"
        f"    service: {svc_scheme}://127.0.0.1:{cfg.rpc_port}\n"
        "  - service: http_status:404\n",
        encoding="utf-8",
    )

    ensure_bridge_local_config(cfg.root_dir, enable_rpc=True)
    bdata = json.loads(cfg.bridge_local_path.read_text(encoding="utf-8"))
    bdata["rpc_enabled"] = True
    bdata["tunnel_enabled"] = True
    bdata["tunnel_mode"] = "named"
    bdata["tunnel_token"] = token
    bdata["tunnel_config_path"] = str(local_yml)
    bdata["public_hostname"] = hostname
    bdata["cloudflared_path"] = cf_exe
    cfg.bridge_local_path.write_text(json.dumps(bdata, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    pub_scheme = "https"
    updated_cfg = ReplConfig(
        **{
            **cfg.__dict__,
            "tunnel_mode": "named",
            "tunnel_token": token,
            "public_hostname": hostname,
            "tunnel_config_path": str(local_yml),
        }
    )
    exported = export_client_bridge_config(updated_cfg, public_url=f"{pub_scheme}://{hostname}")
    return {
        "hostname": hostname,
        "rpc_url": f"{pub_scheme}://{hostname}/rpc",
        "local_yml": str(local_yml),
        "bridge_export": str(exported),
    }
