from __future__ import annotations

import base64
import ipaddress
import json
import os
import socket
import struct
import subprocess
import sys
import threading
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from gw_repl.config import DEFAULT_EDGE_TARGETS

TUN_POSITIVE_KEYWORDS = (
    "mihomo",
    "clash",
    "sing-box",
    "singbox",
    "wintun",
    "nekobox",
    "nekoray",
    "hiddify",
    "flclash",
    "nyanpasu",
    "v2rayn",
    "xray",
    "utun",
)

TUN_EXCLUDE_KEYWORDS = (
    "vmware",
    "virtualbox",
    "hyper-v",
    "wsl",
    "radmin",
    "tailscale",
    "zerotier",
    "hamachi",
    "bluetooth",
    "loopback",
    "npcap",
    "teredo",
    "isatap",
)

COMMON_LOCAL_PROXY_PORTS: tuple[tuple[int, str], ...] = (
    (7897, "http"),
    (7890, "http"),
    (7891, "socks5"),
    (10809, "http"),
    (10808, "socks5"),
    (1080, "socks5"),
    (2080, "http"),
)


class ProxyRelayError(OSError):
    """Raised when proxy handshake or upstream tunnel dialing fails."""


@dataclass(frozen=True)
class ProxySpec:
    scheme: str  # "http" | "socks5"
    host: str
    port: int
    username: str = ""
    password: str = ""
    source: str = "explicit"

    @property
    def masked_url(self) -> str:
        auth = f"{self.username}:***@" if self.username else ""
        return f"{self.scheme}://{auth}{self.host}:{self.port}"

    @property
    def env_url(self) -> str:
        auth = ""
        if self.username:
            u = urllib.parse.quote(self.username, safe="")
            p = urllib.parse.quote(self.password, safe="")
            auth = f"{u}:{p}@"
        return f"{self.scheme}://{auth}{self.host}:{self.port}"


@dataclass(frozen=True)
class ProxyDecision:
    mode: str  # "relay" | "tun_direct" | "direct"
    proxy: ProxySpec | None
    tun_adapter: str | None
    reason: str


def parse_proxy_spec(raw: str, source: str = "explicit") -> ProxySpec:
    s = raw.strip()
    if not s:
        raise ValueError("Empty proxy specification")
    if "://" not in s:
        s = f"http://{s}"
    parsed = urllib.parse.urlsplit(s)
    scheme_raw = (parsed.scheme or "http").lower()
    if scheme_raw in ("http", "https"):
        scheme = "http"
    elif scheme_raw in ("socks5", "socks5h", "socks"):
        scheme = "socks5"
    else:
        raise ValueError(f"Unsupported proxy scheme '{scheme_raw}' in '{raw}'")

    host = parsed.hostname
    port = parsed.port
    if not host or not port:
        raise ValueError(f"Proxy URL must include host and port: '{raw}'")

    username = urllib.parse.unquote(parsed.username) if parsed.username else ""
    password = urllib.parse.unquote(parsed.password) if parsed.password else ""
    return ProxySpec(
        scheme=scheme,
        host=host,
        port=int(port),
        username=username,
        password=password,
        source=source,
    )


def parse_edge_target(raw: str) -> tuple[str, int]:
    s = raw.strip()
    if ":" not in s:
        return (s, 7844)
    host, port_s = s.rsplit(":", 1)
    return (host.strip("[] "), int(port_s))


def classify_tun_adapter(adapters: list[dict[str, Any]]) -> str | None:
    """Return the active proxy TUN adapter name if present, ignoring VM/LAN/VPN adapters."""
    for item in adapters:
        status = str(item.get("Status") or item.get("status") or "Up").strip().lower()
        if status and status not in ("up", "connected"):
            continue
        name = str(item.get("Name") or item.get("name") or "").strip()
        desc = str(item.get("InterfaceDescription") or item.get("description") or "").strip()
        combined = f"{name} {desc}".lower()
        if any(excl in combined for excl in TUN_EXCLUDE_KEYWORDS):
            continue
        if any(pos in combined for pos in TUN_POSITIVE_KEYWORDS):
            return f"{name} ({desc})" if desc and desc.lower() != name.lower() else name
    return None


def detect_active_tun_adapter() -> str | None:
    if sys.platform == "win32":
        cmd = [
            "powershell",
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            (
                "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
                "Get-NetAdapter -ErrorAction SilentlyContinue | "
                "Where-Object { $_.Status -eq 'Up' } | "
                "Select-Object Name, InterfaceDescription, Status | "
                "ConvertTo-Json -Compress"
            ),
        ]
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=4.0,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            out = proc.stdout.strip()
            if out:
                parsed = json.loads(out)
                items = [parsed] if isinstance(parsed, dict) else list(parsed)
                found = classify_tun_adapter(items)
                if found:
                    return found
        except Exception:
            pass

    # Also detect WFP / kernel transparent Fake-IP TUN routing (RFC 2544 198.18.0.0/15)
    try:
        fake_ip_net = ipaddress.ip_network("198.18.0.0/15")
        infos = socket.getaddrinfo("region1.v2.argotunnel.com", 7844, socket.AF_INET, socket.SOCK_STREAM)
        for info in infos:
            ip_str = info[4][0]
            if ipaddress.ip_address(ip_str) in fake_ip_net:
                return f"Fake-IP Transparent TUN ({ip_str})"
    except Exception:
        pass

    if sys.platform == "win32":
        return None

    net_dir = Path("/sys/class/net")
    if net_dir.exists():
        items = []
        for entry in net_dir.iterdir():
            try:
                oper = (entry / "operstate").read_text(encoding="utf-8").strip()
            except OSError:
                oper = "unknown"
            if oper in ("up", "unknown"):
                items.append({"Name": entry.name, "InterfaceDescription": entry.name, "Status": "Up"})
        return classify_tun_adapter(items)
    return None


def _parse_wininet_proxy_server(raw: str) -> ProxySpec | None:
    s = raw.strip()
    if not s:
        return None
    if "=" not in s:
        try:
            return parse_proxy_spec(s, source="wininet")
        except ValueError:
            return None
    mapping: dict[str, str] = {}
    for part in s.split(";"):
        if "=" in part:
            k, v = part.split("=", 1)
            mapping[k.strip().lower()] = v.strip()
    for key, scheme in (("https", "http"), ("http", "http"), ("socks", "socks5"), ("socks5", "socks5")):
        if mapping.get(key):
            val = mapping[key]
            if "://" not in val:
                val = f"{scheme}://{val}"
            try:
                return parse_proxy_spec(val, source="wininet")
            except ValueError:
                continue
    return None


def detect_system_proxy(probe_common_ports: bool = True) -> ProxySpec | None:
    for env_key in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        val = os.environ.get(env_key, "").strip()
        if val:
            try:
                return parse_proxy_spec(val, source=f"env:{env_key}")
            except ValueError:
                continue

    if sys.platform == "win32":
        try:
            import winreg

            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Internet Settings",
            ) as key:
                enabled, _ = winreg.QueryValueEx(key, "ProxyEnable")
                if int(enabled) == 1:
                    server, _ = winreg.QueryValueEx(key, "ProxyServer")
                    spec = _parse_wininet_proxy_server(str(server))
                    if spec is not None:
                        return spec
        except Exception:
            pass

    if probe_common_ports:
        for port, scheme in COMMON_LOCAL_PROXY_PORTS:
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.12):
                    return ProxySpec(
                        scheme=scheme,
                        host="127.0.0.1",
                        port=port,
                        source=f"probe:127.0.0.1:{port}",
                    )
            except OSError:
                continue
    return None


def resolve_proxy_decision(
    proxy_mode: str = "auto",
    explicit_proxy_url: str = "",
    tun_detector: Any = detect_active_tun_adapter,
    proxy_detector: Any = detect_system_proxy,
) -> ProxyDecision:
    mode = (proxy_mode or "auto").strip().lower()
    if mode in ("direct", "off", "none"):
        return ProxyDecision(mode="direct", proxy=None, tun_adapter=None, reason="proxy_mode=direct")

    explicit_spec: ProxySpec | None = None
    if explicit_proxy_url.strip():
        explicit_spec = parse_proxy_spec(explicit_proxy_url.strip(), source="config")

    if mode in ("force", "relay"):
        chosen = explicit_spec or proxy_detector()
        if chosen is None:
            raise ProxyRelayError("proxy_mode=force requested, but no proxy_url or local system proxy was found.")
        return ProxyDecision(mode="relay", proxy=chosen, tun_adapter=None, reason=f"forced via {chosen.source}")

    tun = tun_detector()
    if tun:
        return ProxyDecision(mode="tun_direct", proxy=None, tun_adapter=tun, reason=f"active TUN adapter: {tun}")

    chosen = explicit_spec or proxy_detector()
    if chosen is not None:
        return ProxyDecision(mode="relay", proxy=chosen, tun_adapter=None, reason=f"local proxy via {chosen.source}")

    return ProxyDecision(mode="direct", proxy=None, tun_adapter=None, reason="no TUN and no local proxy detected")


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ProxyRelayError(f"Unexpected EOF from proxy (expected {n} bytes, got {len(buf)})")
        buf.extend(chunk)
    return bytes(buf)


def dial_via_http_connect(
    proxy: ProxySpec,
    target_host: str,
    target_port: int,
    timeout: float = 10.0,
) -> tuple[socket.socket, bytes]:
    sock = socket.create_connection((proxy.host, proxy.port), timeout=timeout)
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        headers = [
            f"CONNECT {target_host}:{target_port} HTTP/1.1",
            f"Host: {target_host}:{target_port}",
            "Proxy-Connection: Keep-Alive",
        ]
        if proxy.username:
            raw_cred = f"{proxy.username}:{proxy.password}".encode("utf-8")
            b64_cred = base64.b64encode(raw_cred).decode("ascii")
            headers.append(f"Proxy-Authorization: Basic {b64_cred}")
        req = ("\r\n".join(headers) + "\r\n\r\n").encode("ascii")
        sock.sendall(req)

        buf = bytearray()
        while b"\r\n\r\n" not in buf:
            if len(buf) > 16384:
                raise ProxyRelayError("HTTP CONNECT response header exceeded 16 KB")
            chunk = sock.recv(4096)
            if not chunk:
                raise ProxyRelayError("Proxy closed connection during HTTP CONNECT handshake")
            buf.extend(chunk)

        hdr_end = buf.index(b"\r\n\r\n") + 4
        hdr_text = bytes(buf[:hdr_end]).decode("latin-1", errors="replace")
        extra = bytes(buf[hdr_end:])
        status_line = hdr_text.splitlines()[0] if hdr_text else ""
        parts = status_line.split(" ", 2)
        if len(parts) < 2 or parts[1] != "200":
            raise ProxyRelayError(f"HTTP CONNECT rejected by proxy ({proxy.masked_url}): {status_line}")

        sock.settimeout(None)
        return sock, extra
    except Exception:
        try:
            sock.close()
        except OSError:
            pass
        raise


def dial_via_socks5(
    proxy: ProxySpec,
    target_host: str,
    target_port: int,
    timeout: float = 10.0,
) -> tuple[socket.socket, bytes]:
    sock = socket.create_connection((proxy.host, proxy.port), timeout=timeout)
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        if proxy.username:
            sock.sendall(b"\x05\x02\x00\x02")
        else:
            sock.sendall(b"\x05\x01\x00")

        ver, method = _recv_exact(sock, 2)
        if ver != 0x05:
            raise ProxyRelayError(f"Invalid SOCKS5 greeting version: {ver}")
        if method == 0xFF:
            raise ProxyRelayError(f"SOCKS5 proxy ({proxy.masked_url}) rejected offered auth methods")
        if method == 0x02:
            u_bytes = proxy.username.encode("utf-8")
            p_bytes = proxy.password.encode("utf-8")
            if len(u_bytes) > 255 or len(p_bytes) > 255:
                raise ProxyRelayError("SOCKS5 credentials exceed 255 bytes")
            sock.sendall(bytes([0x01, len(u_bytes)]) + u_bytes + bytes([len(p_bytes)]) + p_bytes)
            auth_ver, auth_status = _recv_exact(sock, 2)
            if auth_ver != 0x01 or auth_status != 0x00:
                raise ProxyRelayError(f"SOCKS5 username/password authentication failed (status={auth_status})")
        elif method != 0x00:
            raise ProxyRelayError(f"Unsupported SOCKS5 auth method selected: {method}")

        addr_payload: bytes
        try:
            ip_obj = ipaddress.ip_address(target_host)
            if ip_obj.version == 4:
                addr_payload = b"\x01" + ip_obj.packed
            else:
                addr_payload = b"\x04" + ip_obj.packed
        except ValueError:
            host_bytes = target_host.encode("idna")
            if len(host_bytes) > 255:
                raise ProxyRelayError(f"Target hostname too long for SOCKS5: {target_host}")
            addr_payload = bytes([0x03, len(host_bytes)]) + host_bytes

        req = b"\x05\x01\x00" + addr_payload + struct.pack("!H", target_port)
        sock.sendall(req)

        r_ver, rep, _rsv, atyp = _recv_exact(sock, 4)
        if r_ver != 0x05:
            raise ProxyRelayError(f"Invalid SOCKS5 reply version: {r_ver}")
        if atyp == 0x01:
            _recv_exact(sock, 4)
        elif atyp == 0x03:
            dlen = _recv_exact(sock, 1)[0]
            _recv_exact(sock, dlen)
        elif atyp == 0x04:
            _recv_exact(sock, 16)
        else:
            raise ProxyRelayError(f"Unknown SOCKS5 reply ATYP: {atyp}")
        _recv_exact(sock, 2)

        if rep != 0x00:
            raise ProxyRelayError(f"SOCKS5 CONNECT to {target_host}:{target_port} failed with code {rep}")

        sock.settimeout(None)
        return sock, b""
    except Exception:
        try:
            sock.close()
        except OSError:
            pass
        raise


def dial_via_proxy(
    proxy: ProxySpec,
    target_host: str,
    target_port: int,
    timeout: float = 10.0,
) -> tuple[socket.socket, bytes]:
    if proxy.scheme == "socks5":
        return dial_via_socks5(proxy, target_host, target_port, timeout=timeout)
    return dial_via_http_connect(proxy, target_host, target_port, timeout=timeout)


class Local7844Relay:
    """Loopback TCP relay tunneling Cloudflare edge 7844 over local HTTP CONNECT or SOCKS5 proxy."""

    def __init__(
        self,
        proxy: ProxySpec,
        edge_targets: list[str] | tuple[str, ...] = DEFAULT_EDGE_TARGETS,
        bind_host: str = "127.0.0.1",
        bind_port: int = 0,
        dial_timeout: float = 10.0,
    ) -> None:
        if bind_host not in ("127.0.0.1", "localhost"):
            raise ValueError("Local7844Relay must only bind to 127.0.0.1 / localhost")
        self.proxy = proxy
        self.targets = [parse_edge_target(t) for t in (edge_targets or DEFAULT_EDGE_TARGETS)]
        if not self.targets:
            self.targets = [parse_edge_target(t) for t in DEFAULT_EDGE_TARGETS]
        self.bind_host = "127.0.0.1"
        self.bind_port = bind_port
        self.dial_timeout = dial_timeout

        self._server_sock: socket.socket | None = None
        self._accept_thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._lock = threading.Lock()
        self._active_sockets: set[socket.socket] = set()
        self._conn_seq = 0
        self.active_connections = 0
        self.total_connections = 0
        self.bytes_up = 0
        self.bytes_down = 0
        self.last_target: str | None = None
        self.last_error: str | None = None

    @property
    def port(self) -> int:
        if self._server_sock is None:
            return self.bind_port
        return int(self._server_sock.getsockname()[1])

    @property
    def edge_arg(self) -> str:
        return f"127.0.0.1:{self.port}"

    def is_running(self) -> bool:
        return self._server_sock is not None and not self._stop_event.is_set()

    def start(self) -> int:
        if self.is_running():
            return self.port
        self._stop_event.clear()
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind((self.bind_host, self.bind_port))
        srv.listen(64)
        self._server_sock = srv
        self._accept_thread = threading.Thread(
            target=self._accept_loop,
            name="gw-repl-7844-relay",
            daemon=True,
        )
        self._accept_thread.start()
        return self.port

    def stop(self) -> None:
        self._stop_event.set()
        srv = self._server_sock
        self._server_sock = None
        if srv is not None:
            try:
                srv.close()
            except OSError:
                pass
        with self._lock:
            socks = list(self._active_sockets)
            self._active_sockets.clear()
        for s in socks:
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                s.close()
            except OSError:
                pass
        if self._accept_thread is not None:
            self._accept_thread.join(timeout=2.0)
            self._accept_thread = None

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "running": self.is_running(),
                "listen_addr": f"127.0.0.1:{self.port}" if self.is_running() else None,
                "proxy": self.proxy.masked_url,
                "proxy_source": self.proxy.source,
                "targets": [f"{h}:{p}" for h, p in self.targets],
                "active_connections": self.active_connections,
                "total_connections": self.total_connections,
                "bytes_up": self.bytes_up,
                "bytes_down": self.bytes_down,
                "last_target": self.last_target,
                "last_error": self.last_error,
            }

    def _accept_loop(self) -> None:
        srv = self._server_sock
        if srv is None:
            return
        while not self._stop_event.is_set():
            try:
                client_sock, _addr = srv.accept()
            except OSError:
                break
            try:
                client_sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass
            with self._lock:
                seq = self._conn_seq
                self._conn_seq += 1
                self.total_connections += 1
                self.active_connections += 1
                self._active_sockets.add(client_sock)
            threading.Thread(
                target=self._handle_client,
                args=(client_sock, seq),
                name=f"gw-repl-7844-conn-{seq}",
                daemon=True,
            ).start()

    def _dial_with_failover(self, seq: int) -> tuple[socket.socket, bytes, str]:
        n = len(self.targets)
        start_idx = seq % n
        last_exc: Exception | None = None
        for offset in range(n):
            host, port = self.targets[(start_idx + offset) % n]
            try:
                upstream, extra = dial_via_proxy(
                    self.proxy,
                    target_host=host,
                    target_port=port,
                    timeout=self.dial_timeout,
                )
                return upstream, extra, f"{host}:{port}"
            except Exception as exc:
                last_exc = exc
                with self._lock:
                    self.last_error = f"{host}:{port} -> {exc}"
        assert last_exc is not None
        raise last_exc

    def _handle_client(self, client_sock: socket.socket, seq: int) -> None:
        upstream_sock: socket.socket | None = None
        try:
            upstream_sock, extra_from_upstream, target_label = self._dial_with_failover(seq)
            with self._lock:
                if self._stop_event.is_set():
                    upstream_sock.close()
                    return
                self._active_sockets.add(upstream_sock)
                self.last_target = target_label

            if extra_from_upstream:
                client_sock.sendall(extra_from_upstream)
                with self._lock:
                    self.bytes_down += len(extra_from_upstream)

            def _pump(src: socket.socket, dst: socket.socket, is_up: bool) -> None:
                try:
                    while not self._stop_event.is_set():
                        data = src.recv(65536)
                        if not data:
                            break
                        dst.sendall(data)
                        with self._lock:
                            if is_up:
                                self.bytes_up += len(data)
                            else:
                                self.bytes_down += len(data)
                except OSError:
                    pass
                finally:
                    try:
                        dst.shutdown(socket.SHUT_WR)
                    except OSError:
                        pass

            t_up = threading.Thread(target=_pump, args=(client_sock, upstream_sock, True), daemon=True)
            t_down = threading.Thread(target=_pump, args=(upstream_sock, client_sock, False), daemon=True)
            t_up.start()
            t_down.start()
            t_up.join()
            t_down.join()
        except Exception as exc:
            with self._lock:
                self.last_error = str(exc)
        finally:
            with self._lock:
                self.active_connections = max(0, self.active_connections - 1)
                self._active_sockets.discard(client_sock)
                if upstream_sock is not None:
                    self._active_sockets.discard(upstream_sock)
            try:
                client_sock.close()
            except OSError:
                pass
            if upstream_sock is not None:
                try:
                    upstream_sock.close()
                except OSError:
                    pass
