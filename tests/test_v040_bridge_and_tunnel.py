from __future__ import annotations

import http.client
import json
import os
import socket
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

from gw_repl.config import (
    MAX_RPC_SYNC_WAIT_SEC,
    ensure_bridge_local_config,
    export_client_bridge_config,
    generate_high_entropy_token,
    load_config,
)
from gw_repl.log_viewer import format_tunnel_banner
from gw_repl.proxy_relay import (
    Local7844Relay,
    ProxySpec,
    classify_tun_adapter,
    parse_proxy_spec,
    resolve_proxy_decision,
)
from gw_repl.rpc_server import clamp_sync_wait_timeout
from gw_repl.supervisor import ReplSupervisor


def _start_tcp_echo_upstream() -> tuple[socket.socket, int, threading.Thread]:
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(32)
    port = int(srv.getsockname()[1])

    def _loop() -> None:
        while True:
            try:
                conn, _ = srv.accept()
            except OSError:
                break

            def _echo(c: socket.socket) -> None:
                try:
                    while True:
                        data = c.recv(16384)
                        if not data:
                            break
                        c.sendall(b"EDGE:" + data)
                except OSError:
                    pass
                finally:
                    c.close()

            threading.Thread(target=_echo, args=(conn,), daemon=True).start()

    t = threading.Thread(target=_loop, daemon=True)
    t.start()
    return srv, port, t


def _rpc_post(
    port: int,
    payload: dict[str, Any],
    token: str | None = None,
    extra_headers: dict[str, str] | None = None,
    raw_resp: bool = False,
) -> tuple[int, Any]:
    headers = {"Content-Type": "application/json"}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    if extra_headers:
        headers.update(extra_headers)
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
    try:
        conn.request("POST", "/rpc", body=json.dumps(payload).encode("utf-8"), headers=headers)
        resp = conn.getresponse()
        raw = resp.read()
        status = resp.status
        hdr_dict = {k: v for k, v in resp.getheaders()}
        if raw_resp:
            return status, (raw, hdr_dict)
        return status, json.loads(raw.decode("utf-8"))
    finally:
        conn.close()


def test_tun_adapter_classification_excludes_vmware_wsl_radmin() -> None:
    real_pc_adapters = [
        {"Name": "vEthernet (WSL (Hyper-V firewall))", "InterfaceDescription": "Hyper-V Virtual Ethernet Adapter", "Status": "Up"},
        {"Name": "VMware Network Adapter VMnet8", "InterfaceDescription": "VMware Virtual Ethernet Adapter for VMnet8", "Status": "Up"},
        {"Name": "以太网", "InterfaceDescription": "Realtek PCIe 2.5GbE Family Controller", "Status": "Up"},
        {"Name": "Radmin VPN", "InterfaceDescription": "Famatech Radmin VPN Ethernet Adapter", "Status": "Up"},
    ]
    assert classify_tun_adapter(real_pc_adapters) is None

    with_mihomo = [*real_pc_adapters, {"Name": "Mihomo", "InterfaceDescription": "Meta Tunnel Adapter", "Status": "Up"}]
    detected = classify_tun_adapter(with_mihomo)
    assert detected is not None and "Mihomo" in detected

    dec_tun = resolve_proxy_decision(
        proxy_mode="auto",
        explicit_proxy_url="127.0.0.1:7897",
        tun_detector=lambda: "Mihomo (Wintun)",
        proxy_detector=lambda: None,
    )
    assert dec_tun.mode == "tun_direct"
    assert dec_tun.proxy is None

    dec_relay = resolve_proxy_decision(
        proxy_mode="auto",
        explicit_proxy_url="127.0.0.1:7897",
        tun_detector=lambda: None,
        proxy_detector=lambda: None,
    )
    assert dec_relay.mode == "relay"
    assert dec_relay.proxy is not None
    assert dec_relay.proxy.port == 7897


def test_proxy_7844_http_connect_roundrobin_and_failover() -> None:
    upstream_srv, upstream_port, _ = _start_tcp_echo_upstream()
    seen_connects: list[str] = []
    seen_auth: list[str] = []

    proxy_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    proxy_srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    proxy_srv.bind(("127.0.0.1", 0))
    proxy_srv.listen(32)
    proxy_port = int(proxy_srv.getsockname()[1])

    def _proxy_loop() -> None:
        while True:
            try:
                client, _ = proxy_srv.accept()
            except OSError:
                break

            def _handle(c: socket.socket) -> None:
                try:
                    buf = b""
                    while b"\r\n\r\n" not in buf:
                        chunk = c.recv(4096)
                        if not chunk:
                            return
                        buf += chunk
                    hdr = buf.decode("latin-1")
                    lines = hdr.splitlines()
                    target = lines[0].split(" ")[1]
                    seen_connects.append(target)
                    for ln in lines[1:]:
                        if ln.lower().startswith("proxy-authorization:"):
                            seen_auth.append(ln.split(":", 1)[1].strip())

                    if target == "region1.v2.argotunnel.com:7844" and seen_connects.count(target) == 1:
                        c.sendall(b"HTTP/1.1 502 Bad Gateway\r\n\r\n")
                        return

                    up = socket.create_connection(("127.0.0.1", upstream_port), timeout=5.0)
                    c.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")

                    def _pipe(s1: socket.socket, s2: socket.socket) -> None:
                        try:
                            while True:
                                d = s1.recv(16384)
                                if not d:
                                    break
                                s2.sendall(d)
                        except OSError:
                            pass
                        finally:
                            try:
                                s2.shutdown(socket.SHUT_WR)
                            except OSError:
                                pass

                    t1 = threading.Thread(target=_pipe, args=(c, up), daemon=True)
                    t2 = threading.Thread(target=_pipe, args=(up, c), daemon=True)
                    t1.start()
                    t2.start()
                    t1.join()
                    t2.join()
                    up.close()
                finally:
                    c.close()

            threading.Thread(target=_handle, args=(client,), daemon=True).start()

    threading.Thread(target=_proxy_loop, daemon=True).start()
    proxy_spec = ProxySpec(scheme="http", host="127.0.0.1", port=proxy_port, username="user1", password="pass1")
    relay = Local7844Relay(
        proxy=proxy_spec,
        edge_targets=["region1.v2.argotunnel.com:7844", "region2.v2.argotunnel.com:7844"],
    )
    try:
        rport = relay.start()
        for idx in range(3):
            with socket.create_connection(("127.0.0.1", rport), timeout=5.0) as s:
                msg = f"h2-frame-{idx}".encode("utf-8")
                expected = b"EDGE:" + msg
                s.sendall(msg)
                buf = bytearray()
                while len(buf) < len(expected):
                    part = s.recv(len(expected) - len(buf))
                    if not part:
                        break
                    buf.extend(part)
                assert bytes(buf) == expected

        assert "region1.v2.argotunnel.com:7844" in seen_connects
        assert "region2.v2.argotunnel.com:7844" in seen_connects
        assert any(a.startswith("Basic ") for a in seen_auth)
        snap = relay.snapshot()
        assert snap["total_connections"] == 3
        assert "pass1" not in json.dumps(snap)
    finally:
        relay.stop()
        proxy_srv.close()
        upstream_srv.close()


def test_proxy_7844_socks5_domain_atyp_and_auth() -> None:
    upstream_srv, upstream_port, _ = _start_tcp_echo_upstream()
    seen_domains: list[tuple[int, str, int]] = []

    socks_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    socks_srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    socks_srv.bind(("127.0.0.1", 0))
    socks_srv.listen(16)
    socks_port = int(socks_srv.getsockname()[1])

    def _socks_loop() -> None:
        while True:
            try:
                c, _ = socks_srv.accept()
            except OSError:
                break

            def _handle(conn: socket.socket) -> None:
                try:
                    ver, nmethods = conn.recv(2)
                    methods = conn.recv(nmethods)
                    assert ver == 5 and 0x02 in methods
                    conn.sendall(b"\x05\x02")
                    uver, ulen = conn.recv(2)
                    user = conn.recv(ulen).decode("utf-8")
                    plen = conn.recv(1)[0]
                    pw = conn.recv(plen).decode("utf-8")
                    if (uver, user, pw) != (1, "alice", "s3cr3t"):
                        conn.sendall(b"\x01\x01")
                        return
                    conn.sendall(b"\x01\x00")

                    r_ver, cmd, _rsv, atyp = conn.recv(4)
                    assert (r_ver, cmd, atyp) == (5, 1, 3)
                    dlen = conn.recv(1)[0]
                    domain = conn.recv(dlen).decode("ascii")
                    port = struct.unpack("!H", conn.recv(2))[0]
                    seen_domains.append((atyp, domain, port))

                    up = socket.create_connection(("127.0.0.1", upstream_port), timeout=5.0)
                    conn.sendall(b"\x05\x00\x00\x01\x7f\x00\x00\x01" + struct.pack("!H", upstream_port))

                    def _pipe(s1: socket.socket, s2: socket.socket) -> None:
                        try:
                            while True:
                                d = s1.recv(16384)
                                if not d:
                                    break
                                s2.sendall(d)
                        except OSError:
                            pass
                        finally:
                            try:
                                s2.shutdown(socket.SHUT_WR)
                            except OSError:
                                pass

                    t1 = threading.Thread(target=_pipe, args=(conn, up), daemon=True)
                    t2 = threading.Thread(target=_pipe, args=(up, conn), daemon=True)
                    t1.start()
                    t2.start()
                    t1.join()
                    t2.join()
                    up.close()
                finally:
                    conn.close()

            threading.Thread(target=_handle, args=(c,), daemon=True).start()

    threading.Thread(target=_socks_loop, daemon=True).start()
    socks_spec = ProxySpec(scheme="socks5", host="127.0.0.1", port=socks_port, username="alice", password="s3cr3t")
    relay = Local7844Relay(
        proxy=socks_spec,
        edge_targets=["region1.v2.argotunnel.com:7844", "region2.v2.argotunnel.com:7844"],
    )
    try:
        rport = relay.start()
        with socket.create_connection(("127.0.0.1", rport), timeout=5.0) as s:
            payload = b"quic-fallback-http2-payload" * 50
            expected = b"EDGE:" + payload
            s.sendall(payload)
            chunks = bytearray()
            while len(chunks) < len(expected):
                b = s.recv(len(expected) - len(chunks))
                if not b:
                    break
                chunks.extend(b)
            assert bytes(chunks) == expected
        assert seen_domains == [(3, "region1.v2.argotunnel.com", 7844)]
    finally:
        relay.stop()
        socks_srv.close()
        upstream_srv.close()


def test_rpc_auth_constant_time_bearer_and_cf_access(tmp_path: Path) -> None:
    cfg = load_config(cli_root=tmp_path, cli_python=sys.executable)
    cfg.rpc_enabled = True
    cfg.rpc_port = 0
    cfg.rpc_token = generate_high_entropy_token()
    cfg.cf_access_client_id = "cf-id-demo-12345.access"
    cfg.cf_access_client_secret = generate_high_entropy_token()

    sup = ReplSupervisor(cfg)
    port = sup.start_bridge()
    try:
        code1, res1 = _rpc_post(port, {"op": "status"}, token=None)
        assert code1 == 401 and res1["ok"] is False

        code2, _ = _rpc_post(port, {"op": "status"}, token="wrong_" + cfg.rpc_token)
        assert code2 == 401

        code3, _ = _rpc_post(port, {"op": "status"}, token=cfg.rpc_token)
        assert code3 == 401

        code4, _ = _rpc_post(
            port,
            {"op": "status"},
            token=cfg.rpc_token,
            extra_headers={
                "CF-Access-Client-Id": cfg.cf_access_client_id,
                "CF-Access-Client-Secret": "invalid-secret",
            },
        )
        assert code4 == 401

        code5, res5 = _rpc_post(
            port,
            {"op": "status"},
            token=cfg.rpc_token,
            extra_headers={
                "CF-Access-Client-Id": cfg.cf_access_client_id,
                "CF-Access-Client-Secret": cfg.cf_access_client_secret,
            },
        )
        assert code5 == 200 and res5["ok"] is True
        assert res5["rpc"]["auth_failures"] == 4

        # Verify pooled HTTP/1.1 Keep-Alive connection reuse after a 401 POST does not desynchronize next POST
        pooled = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        try:
            pooled.request("POST", "/rpc", body=b'{"op":"status"}', headers={"Content-Type": "application/json"})
            r_401 = pooled.getresponse()
            _ = r_401.read()
            assert r_401.status == 401

            pooled.request(
                "POST",
                "/rpc",
                body=b'{"op":"status"}',
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {cfg.rpc_token}",
                    "CF-Access-Client-Id": cfg.cf_access_client_id,
                    "CF-Access-Client-Secret": cfg.cf_access_client_secret,
                },
            )
            r_200 = pooled.getresponse()
            body_200 = json.loads(r_200.read().decode("utf-8"))
            assert r_200.status == 200 and body_200["ok"] is True
        finally:
            pooled.close()
    finally:
        sup.stop_bridge()
        sup.stop_all_sessions()


def test_rpc_path_fence_blocks_traversal_prefix_collision_and_symlink_escape(tmp_path: Path) -> None:
    allowed_dir = tmp_path / "workspace"
    allowed_dir.mkdir()
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    prefix_collision_dir = tmp_path / "workspace_evil"
    prefix_collision_dir.mkdir()

    secret_outside = outside_dir / "secret.txt"
    secret_outside.write_text("TOP_SECRET", encoding="utf-8")
    evil_file = prefix_collision_dir / "leak.txt"
    evil_file.write_text("PREFIX_LEAK", encoding="utf-8")

    escape_link = allowed_dir / "linked_outside"
    link_created = False
    if sys.platform == "win32":
        res = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(escape_link), str(outside_dir)],
            capture_output=True,
            check=False,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        link_created = res.returncode == 0 and escape_link.exists()
    else:
        os.symlink(outside_dir, escape_link)
        link_created = True

    cfg = load_config(cli_root=allowed_dir, cli_python=sys.executable)
    cfg.rpc_enabled = True
    cfg.rpc_port = 0
    cfg.rpc_token = generate_high_entropy_token()
    cfg.allowed_roots = [str(allowed_dir)]

    sup = ReplSupervisor(cfg)
    port = sup.start_bridge()
    try:
        c1, r1 = _rpc_post(port, {"op": "fs_read", "path": "../outside/secret.txt"}, token=cfg.rpc_token)
        assert c1 == 403 and r1["error"] == "path_outside_allowed_roots"

        c2, r2 = _rpc_post(port, {"op": "fs_read", "path": str(evil_file)}, token=cfg.rpc_token)
        assert c2 == 403 and r2["error"] == "path_outside_allowed_roots"

        c3, _ = _rpc_post(port, {"op": "fs_write", "path": "CON.txt", "content": "x"}, token=cfg.rpc_token)
        assert c3 == 403

        assert link_created, "Expected junction/symlink creation to succeed for escape test"
        c4, r4 = _rpc_post(port, {"op": "fs_read", "path": "linked_outside/secret.txt"}, token=cfg.rpc_token)
        assert c4 == 403 and r4["error"] == "path_outside_allowed_roots"

        c5, r5 = _rpc_post(
            port,
            {"op": "fs_write", "path": "linked_outside/new_pwn.txt", "content": "pwn"},
            token=cfg.rpc_token,
        )
        assert c5 == 403 and r5["error"] == "path_outside_allowed_roots"
        assert not (outside_dir / "new_pwn.txt").exists()

        sample = "Hello-v0.4.0-" * 200
        cw, rw = _rpc_post(
            port,
            {"op": "fs_write", "path": "subdir/data.txt", "content": sample},
            token=cfg.rpc_token,
        )
        assert cw == 200 and rw["written_bytes"] == len(sample.encode("utf-8"))

        cr1, rr1 = _rpc_post(
            port,
            {"op": "fs_read", "path": "subdir/data.txt", "offset": 0, "max_bytes": 64},
            token=cfg.rpc_token,
        )
        assert cr1 == 200 and rr1["eof"] is False and rr1["next_offset"] == 64

        cr2, rr2 = _rpc_post(
            port,
            {"op": "fs_read", "path": "subdir/data.txt", "offset": 64, "max_bytes": 10000},
            token=cfg.rpc_token,
        )
        assert cr2 == 200 and rr2["eof"] is True
        assert rr1["content"] + rr2["content"] == sample

        cs, (raw_bytes, hdrs) = _rpc_post(
            port,
            {"op": "fs_read", "path": "subdir/data.txt", "offset": 0, "max_bytes": 32, "stream_raw": True},
            token=cfg.rpc_token,
            raw_resp=True,
        )
        assert cs == 200 and raw_bytes == sample.encode("utf-8")[:32]
        assert hdrs["X-GW-EOF"] == "false"

        cl, rl = _rpc_post(port, {"op": "fs_list", "path": "."}, token=cfg.rpc_token)
        names = [e["name"] for e in rl["entries"]]
        assert cl == 200 and "subdir" in names and "linked_outside" not in names
    finally:
        sup.stop_bridge()
        sup.stop_all_sessions()
        if sys.platform == "win32" and escape_link.exists():
            subprocess.run(["cmd", "/c", "rmdir", str(escape_link)], capture_output=True, check=False)


def test_rpc_multi_session_parallel_and_wait_modes(tmp_path: Path) -> None:
    cfg = load_config(cli_root=tmp_path, cli_python=sys.executable)
    cfg.rpc_enabled = True
    cfg.rpc_port = 0
    cfg.rpc_token = generate_high_entropy_token()

    sup = ReplSupervisor(cfg)
    port = sup.start_bridge()
    try:
        c_seed, r_seed = _rpc_post(
            port,
            {
                "op": "exec",
                "tasks": [
                    {"task_id": "seed_a", "session": "alpha", "code": "val = 111\nval"},
                    {"task_id": "seed_b", "session": "beta", "code": "val = 222\nval"},
                ],
                "wait": True,
                "wait_mode": "all",
            },
            token=cfg.rpc_token,
        )
        assert c_seed == 200 and r_seed["status"] == "OK"

        t0 = time.perf_counter()
        c_par, r_par = _rpc_post(
            port,
            {
                "op": "exec",
                "tasks": [
                    {"task_id": "par_a", "session": "alpha", "code": "import time; time.sleep(0.7)\n(SESSION_NAME, val)"},
                    {"task_id": "par_b", "session": "beta", "code": "import time; time.sleep(0.7)\n(SESSION_NAME, val)"},
                ],
                "wait": True,
                "wait_mode": "all",
            },
            token=cfg.rpc_token,
        )
        elapsed = time.perf_counter() - t0
        assert c_par == 200 and r_par["status"] == "OK"
        assert r_par["completed_tasks"]["par_a"]["result"] == "('alpha', 111)"
        assert r_par["completed_tasks"]["par_b"]["result"] == "('beta', 222)"
        assert elapsed < 1.6, f"Expected parallel /rpc execution < 1.6s, got {elapsed:.2f}s"

        c_any, r_any = _rpc_post(
            port,
            {
                "op": "exec",
                "tasks": [
                    {"task_id": "slow_one", "session": "alpha", "code": "import time; time.sleep(0.6)\n'slow'"},
                    {"task_id": "fast_one", "session": "beta", "code": "'fast'"},
                ],
                "wait": True,
                "wait_mode": "any",
            },
            token=cfg.rpc_token,
        )
        assert c_any == 200 and r_any["completed_task"] == "fast_one"
        _rpc_post(port, {"op": "wait", "task_ids": ["slow_one"], "timeout_sec": 5.0}, token=cfg.rpc_token)

        py_lit = sys.executable.replace("\\", "\\\\")
        spawn_code = (
            f'jid = spawn("bg", \'"{py_lit}" -u -c '
            '"import time; print(\\\'BOOT_READY\\\', flush=True); time.sleep(0.35); print(\\\'STEP_TWO\\\', flush=True)"\', '
            'shell="cmd")\njid'
        )
        _, r_sp = _rpc_post(port, {"op": "exec", "session": "alpha", "code": spawn_code}, token=cfg.rpc_token)
        jid = r_sp["completed_tasks"][r_sp["submitted_task_ids"][0]]["result"].strip("'\"")

        _, r_m = _rpc_post(
            port,
            {"op": "wait", "job_id": jid, "match": "BOOT_READY", "timeout_sec": 5.0},
            token=cfg.rpc_token,
        )
        assert r_m["status"] == "MATCHED"
        offset = r_m["log_offset"]

        _, r_u = _rpc_post(
            port,
            {"op": "wait", "job_id": jid, "until_output": True, "from_offset": offset, "timeout_sec": 5.0},
            token=cfg.rpc_token,
        )
        assert r_u["status"] in ("NEW_OUTPUT", "JOB_DONE")
    finally:
        sup.stop_bridge()
        sup.stop_all_sessions()


def test_rpc_45s_hard_clamp_continuation_and_ndjson_stream(tmp_path: Path) -> None:
    assert clamp_sync_wait_timeout(120.0) == MAX_RPC_SYNC_WAIT_SEC == 45.0
    assert clamp_sync_wait_timeout(None, configured_max=999.0) == 45.0

    cfg = load_config(cli_root=tmp_path, cli_python=sys.executable)
    cfg.rpc_enabled = True
    cfg.rpc_port = 0
    cfg.rpc_token = generate_high_entropy_token()

    sup = ReplSupervisor(cfg)
    port = sup.start_bridge()
    try:
        _, r_clamp = _rpc_post(
            port,
            {"op": "exec", "code": "40 + 2", "wait_timeout_sec": 180.0},
            token=cfg.rpc_token,
        )
        assert r_clamp["status"] == "OK"
        assert r_clamp["clamped_timeout_sec"] == 45.0

        c1, r1 = _rpc_post(
            port,
            {
                "op": "exec",
                "task_id": "long_cont_task",
                "code": "import time; time.sleep(0.55)\n'FINISHED_CLEANLY'",
                "wait_timeout_sec": 0.12,
            },
            token=cfg.rpc_token,
        )
        assert c1 == 200
        assert r1["status"] == "TIMEOUT_STILL_RUNNING"
        assert r1["exit_code"] == 2
        assert r1["pending_tasks"] == ["long_cont_task"]

        c2, r2 = _rpc_post(
            port,
            {"op": "wait", "task_ids": r1["pending_tasks"], "timeout_sec": 5.0},
            token=cfg.rpc_token,
        )
        assert c2 == 200
        assert r2["status"] == "OK"
        assert r2["completed_tasks"]["long_cont_task"]["result"] == "'FINISHED_CLEANLY'"

        cs, (raw_ndjson, _) = _rpc_post(
            port,
            {
                "op": "exec",
                "task_id": "stream_hb_task",
                "code": "import time; time.sleep(0.45)\n999",
                "stream": True,
                "heartbeat_sec": 0.12,
                "max_stream_wait_sec": 5.0,
            },
            token=cfg.rpc_token,
            raw_resp=True,
        )
        assert cs == 200
        frames = [json.loads(line) for line in raw_ndjson.decode("utf-8").splitlines() if line.strip()]
        assert any(f["type"] == "heartbeat" for f in frames)
        assert frames[-1]["type"] == "result" and frames[-1]["status"] == "OK"
    finally:
        sup.stop_bridge()
        sup.stop_all_sessions()


def test_tunnel_proxy_cli_flags_backoff_reconnect_and_kernel_independence(tmp_path: Path) -> None:
    dummy_proxy = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    dummy_proxy.bind(("127.0.0.1", 0))
    dummy_proxy.listen(8)
    dummy_proxy_port = int(dummy_proxy.getsockname()[1])

    marker_file = tmp_path / "cf_runs.txt"
    args_log = tmp_path / "cf_args.json"
    fake_cf = tmp_path / "fake_cloudflared.py"
    fake_cf.write_text(
        "import json, pathlib, sys, time\n"
        f"marker = pathlib.Path(r'{marker_file}')\n"
        f"args_log = pathlib.Path(r'{args_log}')\n"
        "count = int(marker.read_text()) + 1 if marker.exists() else 1\n"
        "marker.write_text(str(count))\n"
        "args_log.write_text(json.dumps(sys.argv[1:]))\n"
        "print('2026-12-21T11:00:00Z INF Registered tunnel connection connIndex=0', flush=True)\n"
        "if count == 1:\n"
        "    time.sleep(0.15)\n"
        "    sys.exit(1)\n"
        "while True:\n"
        "    time.sleep(0.2)\n",
        encoding="utf-8",
    )

    ensure_bridge_local_config(tmp_path, enable_rpc=True)
    cfg = load_config(cli_root=tmp_path, cli_python=sys.executable)
    cfg.rpc_port = 0
    cfg.tunnel_mode = "named"
    cfg.tunnel_token = "SECRET_CF_CONNECTOR_TOKEN_987654321"
    cfg.public_hostname = "localhost"
    cfg.proxy_mode = "force"
    cfg.proxy_url = f"127.0.0.1:{dummy_proxy_port}"
    cfg.cloudflared_path = str(fake_cf)
    cfg.tunnel_backoff_base_sec = 0.1
    cfg.tunnel_backoff_max_sec = 0.3

    sup = ReplSupervisor(cfg)
    port = sup.start_bridge()
    try:
        _, r_init = _rpc_post(port, {"op": "exec", "code": "keep_alive_var = 777\nkeep_alive_var"}, token=cfg.rpc_token)
        assert r_init["status"] == "OK"

        sup.start_tunnel()
        deadline = time.time() + 8.0
        while time.time() < deadline:
            tsnap = sup.get_tunnel_snapshot()
            if tsnap["state"] == "online" and tsnap["reconnect_count"] >= 1:
                break
            time.sleep(0.05)

        tsnap = sup.get_tunnel_snapshot()
        assert tsnap["state"] == "online"
        assert tsnap["reconnect_count"] >= 1
        assert tsnap["relay_port"] is not None
        assert "7844->HTTP" in tsnap["relay_mode"]

        recorded_args = json.loads(args_log.read_text(encoding="utf-8"))
        assert "--protocol" in recorded_args and recorded_args[recorded_args.index("--protocol") + 1] == "http2"
        assert "--no-autoupdate" in recorded_args
        assert "--edge" in recorded_args
        edge_val = recorded_args[recorded_args.index("--edge") + 1]
        assert edge_val.startswith("127.0.0.1:")

        tun_log_text = cfg.tunnel_log_path.read_text(encoding="utf-8")
        state_text = cfg.state_path.read_text(encoding="utf-8")
        assert cfg.tunnel_token not in tun_log_text
        assert cfg.tunnel_token not in state_text
        assert cfg.rpc_token not in state_text

        exported_path = export_client_bridge_config(cfg)
        exported_raw = exported_path.read_text(encoding="utf-8")
        assert cfg.tunnel_token not in exported_raw
        exported_obj = json.loads(exported_raw)
        assert exported_obj["rpc_token"] == cfg.rpc_token

        badge, _color, detail, enabled = format_tunnel_banner(json.loads(state_text))
        assert "ONLINE" in badge and enabled is True and "7844->HTTP" in detail

        sup.stop_tunnel()
        assert sup.get_tunnel_snapshot()["state"] == "off"
        _, r_check = _rpc_post(port, {"op": "exec", "code": "keep_alive_var + 1"}, token=cfg.rpc_token)
        assert r_check["completed_tasks"][r_check["submitted_task_ids"][0]]["result"] == "778"
    finally:
        sup.tunnel_manager.shutdown()
        sup.stop_bridge()
        sup.stop_all_sessions()
        dummy_proxy.close()
