from __future__ import annotations

import argparse
import importlib.util
import json
import os
import shutil
import time
from pathlib import Path

from gw_repl import __version__
from gw_repl.config import (
    MIN_RPC_TOKEN_LEN,
    detect_cloud_sync_provider,
    detect_real_python,
    ensure_bridge_local_config,
    export_client_bridge_config,
    load_config,
    mask_secret,
    resolve_root,
    write_default_config,
)
from gw_repl.drive_bus import is_drive_bus_configured, load_drive_bus_local_config, setup_drive_bus_oauth
from gw_repl.log_viewer import launch_log_viewer
from gw_repl.proxy_relay import resolve_proxy_decision
from gw_repl.skill_gen import write_skill_file
from gw_repl.supervisor import ReplSupervisor
from gw_repl.tray import run_tray
from gw_repl.tunnel import auto_provision_named_tunnel, download_cloudflared_binary, resolve_cloudflared_binary
from gw_repl.wait import wait_for_job, wait_for_many
from gw_repl.worker import ReplWorker


def _send_control(root: Path, command: str) -> int:
    ctrl_path = root / "control.json"
    ctrl_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = ctrl_path.with_name(f"control.{os.getpid()}.tmp")
    tmp.write_text(json.dumps({"command": command, "ts": time.time()}, indent=2), encoding="utf-8")
    os.replace(tmp, ctrl_path)
    print(f"Sent '{command}' signal to {ctrl_path}")
    return 0


def _cmd_init(args: argparse.Namespace) -> int:
    root = resolve_root(args.root)
    cfg = load_config(cli_root=root, cli_python=args.python)
    cfg.ensure_dirs()
    cfg_path = write_default_config(root, python_exe=cfg.python_exe)
    bridge_local = ensure_bridge_local_config(root, enable_rpc=True)
    skill_path = write_skill_file(root, sentinel=cfg.sentinel)
    print(f"Initialized gw-repl workspace at: {root}")
    print(f"  config : {cfg_path}")
    print(f"  bridge : {bridge_local} (untracked local /rpc & tunnel secrets)")
    print(f"  skill  : {skill_path}")
    print(f"  python : {cfg.python_exe}")
    cloud = detect_cloud_sync_provider(root)
    if cloud:
        print(f"  [WARN] Workspace sits inside a {cloud} synced folder ({root}).")
        print("         Cloud sync can lock files or delay inbox/outbox updates; prefer a plain local path like D:\\gw-repl.")
    return 0


def _cmd_start(args: argparse.Namespace) -> int:
    cfg = load_config(cli_root=args.root, cli_python=args.python)
    if args.in_process:
        ReplWorker(cfg).run_forever(once=args.once)
    else:
        ReplSupervisor(cfg).run_forever(once=args.once)
    return 0


def _cmd_tray(args: argparse.Namespace) -> int:
    return run_tray(root=args.root, python_exe=args.python)


def _cmd_logs(args: argparse.Namespace) -> int:
    return launch_log_viewer(resolve_root(args.root))


def _cmd_status(args: argparse.Namespace) -> int:
    root = resolve_root(args.root)
    state_path = root / "state.json"
    if not state_path.exists():
        print(f"OFFLINE (no state.json at {root})")
        return 1
    data = json.loads(state_path.read_text(encoding="utf-8"))
    age = time.time() - float(data.get("heartbeat_epoch", 0))
    print(json.dumps({**data, "heartbeat_age_sec": round(age, 2)}, indent=2, ensure_ascii=False))
    return 0


def _cmd_doctor(args: argparse.Namespace) -> int:
    root = resolve_root(args.root)
    cfg = load_config(cli_root=root)
    py_which = shutil.which("python")
    print(f"gw-repl v{__version__} doctor")
    print(f"  root_dir      : {cfg.root_dir} (exists={cfg.root_dir.exists()})")
    print(f"  config.toml   : {cfg.config_path.exists()}")
    print(
        f"  bridge.local  : {cfg.bridge_local_path.exists()} "
        f"(rpc_enabled={cfg.rpc_enabled}, port={cfg.rpc_port}, "
        f"token_ok={len(cfg.rpc_token) >= MIN_RPC_TOKEN_LEN})"
    )
    print(f"  active python : {cfg.python_exe}")
    print(f"  real python   : {detect_real_python()}")
    cloud = detect_cloud_sync_provider(cfg.root_dir)
    if cloud:
        print(f"  [WARN] Workspace sits inside a {cloud} synced folder; prefer a plain local directory.")
    if py_which and "WindowsApps" in py_which:
        print(f"  [WARN] 'python' in PATH resolves to Microsoft Store alias: {py_which}")
        print("         Disable python.exe App Execution Alias in Windows Settings or use 'py -3'.")
    for mod, purpose in (
        ("pystray", "system tray icon"),
        ("PIL", "tray icon rendering"),
        ("winpty", "interactive PTY jobs on Windows"),
        ("pytest", "test suite"),
    ):
        ok = importlib.util.find_spec(mod) is not None
        print(f"  dep {mod:<8}  : {'OK' if ok else 'missing'} ({purpose})")

    cf_bin = resolve_cloudflared_binary(cfg)
    print(f"  cloudflared   : {cf_bin or 'missing (run gw-repl install-cloudflared)'}")
    try:
        decision = resolve_proxy_decision(proxy_mode=cfg.proxy_mode, explicit_proxy_url=cfg.proxy_url)
        proxy_desc = f" -> {decision.proxy.masked_url}" if decision.proxy else ""
        print(f"  7844 transport: {decision.mode}{proxy_desc} ({decision.reason})")
    except Exception as exc:
        print(f"  7844 transport: error ({exc})")

    print(f"  allowed_roots : {[str(p) for p in cfg.effective_allowed_roots]}")
    db_local = load_drive_bus_local_config(cfg.drive_bus_local_path)
    print(
        f"  drive bus cfg : {cfg.drive_bus_local_path.exists()} "
        f"(enabled={cfg.drive_bus_enabled}, oauth_ok={is_drive_bus_configured(db_local)}, "
        f"folder={cfg.drive_bus_folder_name})"
    )
    print(f"  ptc ripgrep   : {shutil.which('rg') or 'pure-python fallback'}")

    state_path = cfg.state_path
    if state_path.exists():
        data = json.loads(state_path.read_text(encoding="utf-8"))
        age = time.time() - float(data.get("heartbeat_epoch", 0))
        print(f"  worker state  : {data.get('status')} (pid={data.get('pid')}, heartbeat {age:.1f}s ago)")
        rpc = data.get("rpc") if isinstance(data.get("rpc"), dict) else {}
        if rpc:
            last_req = (
                f"last={rpc.get('last_status_code')} {rpc.get('last_op')} (#{rpc.get('total_requests', 0)})"
                if rpc.get("total_requests")
                else "no requests yet"
            )
            print(
                f"  rpc bridge    : {'online' if rpc.get('enabled') else 'off'} "
                f"({rpc.get('listen_addr') or 'stopped'}, {last_req})"
            )
        tun = data.get("tunnel") if isinstance(data.get("tunnel"), dict) else {}
        if tun:
            print(
                f"  cf tunnel     : {tun.get('state', 'off')} "
                f"(url={tun.get('rpc_url') or 'none'}, relay={tun.get('relay_mode')}, "
                f"conns={tun.get('registered_connections', 0)}, reconnects={tun.get('reconnect_count', 0)})"
            )
        dbus = data.get("drive_bus") if isinstance(data.get("drive_bus"), dict) else {}
        if dbus:
            print(
                f"  drive bus     : {dbus.get('state', 'off')} "
                f"(folder={dbus.get('bus_folder_name')}, processed={dbus.get('processed_count', 0)}, "
                f"errors={dbus.get('error_count', 0)})"
            )
    else:
        print("  worker state  : offline (no state.json)")
    return 0


def _cmd_tunnel(args: argparse.Namespace) -> int:
    root = resolve_root(args.root)
    action = args.action
    if action == "status":
        state_path = root / "state.json"
        if not state_path.exists():
            print(f"OFFLINE (no state.json at {root})")
            return 1
        data = json.loads(state_path.read_text(encoding="utf-8"))
        print(
            json.dumps(
                {
                    "rpc": data.get("rpc"),
                    "tunnel": data.get("tunnel"),
                },
                indent=2,
                ensure_ascii=False,
            )
        )
        return 0
    return _send_control(root, f"tunnel_{action}")


def _cmd_export_bridge(args: argparse.Namespace) -> int:
    root = resolve_root(args.root)
    ensure_bridge_local_config(root)
    cfg = load_config(cli_root=root)

    live_pub: str | None = None
    if cfg.state_path.exists():
        try:
            st = json.loads(cfg.state_path.read_text(encoding="utf-8"))
            tun = st.get("tunnel") if isinstance(st.get("tunnel"), dict) else {}
            if tun.get("public_url"):
                live_pub = str(tun["public_url"])
        except Exception:
            pass

    out_path = Path(args.out).expanduser().resolve() if args.out else None
    written = export_client_bridge_config(cfg, public_url=live_pub, out_path=out_path)
    exported = json.loads(written.read_text(encoding="utf-8"))
    print(f"Exported private client bridge config to: {written}")
    print(f"  rpc_url   : {exported.get('rpc_url') or '(empty - set public_hostname or start quick tunnel)'}")
    print(f"  rpc_token : {mask_secret(exported.get('rpc_token'))} (len={len(exported.get('rpc_token', ''))})")
    print("  Next      : Upload/sync gw_repl_bridge.json to your private Google Drive root.")
    return 0


def _cmd_install_cloudflared(args: argparse.Namespace) -> int:
    root = resolve_root(args.root)
    cfg = load_config(cli_root=root)
    print(f"Downloading official cloudflared binary into {cfg.bin_dir} ...")
    dest = download_cloudflared_binary(cfg, proxy_url=args.proxy)
    print(f"Installed cloudflared at: {dest}")
    return 0


def _cmd_setup_named_tunnel(args: argparse.Namespace) -> int:
    root = resolve_root(args.root)
    cfg = load_config(cli_root=root)
    print("Starting one-click Cloudflare Named Tunnel provisioning...")
    print("If prompted in your browser, pick your Cloudflare domain and click 'Authorize'.")
    res = auto_provision_named_tunnel(
        cfg,
        tunnel_name=args.name,
        subdomain=args.subdomain,
        explicit_hostname=args.hostname,
    )
    print(f"Provisioned fixed Named Tunnel: {res['rpc_url']}")
    print(f"  ingress : {res['local_yml']}")
    print(f"  bridge  : {res['bridge_export']}")
    if (root / 'state.json').exists():
        _send_control(root, 'tunnel_reconnect')
    return 0


def _cmd_drive_bus(args: argparse.Namespace) -> int:
    root = resolve_root(args.root)
    action = args.action
    if action == "status":
        state_path = root / "state.json"
        if not state_path.exists():
            print(f"OFFLINE (no state.json at {root})")
            return 1
        data = json.loads(state_path.read_text(encoding="utf-8"))
        print(json.dumps(data.get("drive_bus") or {}, indent=2, ensure_ascii=False))
        return 0
    return _send_control(root, f"drive_bus_{action}")


def _cmd_setup_drive_bus(args: argparse.Namespace) -> int:
    root = resolve_root(args.root)
    cfg = load_config(cli_root=root)
    secret_file = Path(args.client_secret_file).expanduser().resolve() if args.client_secret_file else None
    res = setup_drive_bus_oauth(
        cred_path=cfg.drive_bus_local_path,
        client_id=args.client_id,
        client_secret=args.client_secret,
        client_secret_file=secret_file,
        bus_folder_name=args.folder,
        proxy_url=args.proxy or cfg.proxy_url,
        open_browser=not args.no_browser,
    )
    print(f"Configured 1P Google Drive Bus at: {res['cred_path']}")
    print(f"  folder    : {res['bus_folder_name']} (id={res['bus_folder_id']})")
    if (root / "state.json").exists():
        _send_control(root, "drive_bus_start")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="gw-repl", description="Persistent local Python REPL runtime")
    parser.add_argument("--version", action="version", version=f"gw-repl {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Initialize workspace directories, config.toml, bridge.local.json, and SKILL.md")
    p_init.add_argument("--root", default=None, help="Target workspace root directory")
    p_init.add_argument("--python", default=None, help="Default Python executable for kernel")
    p_init.set_defaults(func=_cmd_init)

    p_start = sub.add_parser("start", help="Start gw-repl supervisor in console mode")
    p_start.add_argument("--root", default=None, help="Workspace root directory")
    p_start.add_argument("--python", default=None, help="Python executable for kernel")
    p_start.add_argument("--once", action="store_true", help="Process at most one task and exit")
    p_start.add_argument("--in-process", action="store_true", help="Run legacy single-process worker")
    p_start.set_defaults(func=_cmd_start)

    p_tray = sub.add_parser("tray", help="Start gw-repl supervisor in the system tray")
    p_tray.add_argument("--root", default=None, help="Workspace root directory")
    p_tray.add_argument("--python", default=None, help="Python executable for kernel")
    p_tray.set_defaults(func=_cmd_tray)

    p_logs = sub.add_parser("logs", help="Open the built-in live log viewer window")
    p_logs.add_argument("--root", default=None, help="Workspace root directory")
    p_logs.set_defaults(func=_cmd_logs)

    p_wait = sub.add_parser("wait", help="Wait synchronously for task results or background jobs")
    p_wait.add_argument("task_ids", nargs="*", help="One or more Task IDs (filenames without .py)")
    p_wait.add_argument("--root", default=None, help="Workspace root directory")
    p_wait.add_argument("--any", dest="wait_any", action="store_true", help="Return as soon as any task_id completes")
    p_wait.add_argument("--all", dest="wait_all", action="store_true", help="Wait until all task_ids complete")
    p_wait.add_argument("--job", default=None, help="Wait for a background job_id instead of task_ids")
    p_wait.add_argument("--match", default=None, help="With --job, return early when log matches regex")
    p_wait.add_argument("--until-output", action="store_true", help="With --job, return early when new log bytes arrive")
    p_wait.add_argument("--tail-lines", type=int, default=80, help="Trailing log lines to print for --job")
    p_wait.add_argument("--timeout", type=float, default=60.0, help="Max seconds to wait")
    p_wait.add_argument("--poll", type=float, default=0.05, help="Poll interval in seconds")
    p_wait.set_defaults(
        func=lambda a: (
            wait_for_job(
                job_id=a.job,
                root_dir=resolve_root(a.root),
                match=a.match,
                until_output=a.until_output,
                tail_lines=a.tail_lines,
                timeout=a.timeout,
                poll=a.poll,
            )
            if a.job
            else wait_for_many(
                task_ids=a.task_ids,
                root_dir=resolve_root(a.root),
                mode="any" if a.wait_any else "all",
                timeout=a.timeout,
                poll=a.poll,
            )
        )
    )

    for cmd_name, help_text in (
        ("stop", "Send graceful stop signal to running supervisor"),
        ("pause", "Pause inbox processing without stopping supervisor"),
        ("resume", "Resume inbox processing"),
        ("restart-kernel", "Restart the isolated Python kernel subprocess"),
    ):
        p = sub.add_parser(cmd_name, help=help_text)
        p.add_argument("--root", default=None, help="Workspace root directory")
        signal_name = cmd_name.replace("-", "_")
        p.set_defaults(func=lambda a, sig=signal_name: _send_control(resolve_root(a.root), sig))

    p_tunnel = sub.add_parser("tunnel", help="Control Cloudflare Tunnel independently without restarting kernels")
    p_tunnel.add_argument("action", choices=("start", "stop", "reconnect", "toggle", "status"))
    p_tunnel.add_argument("--root", default=None, help="Workspace root directory")
    p_tunnel.set_defaults(func=_cmd_tunnel)

    p_export = sub.add_parser("export-bridge", help="Export client-only gw_repl_bridge.json for private Google Drive")
    p_export.add_argument("--root", default=None, help="Workspace root directory")
    p_export.add_argument("--out", default=None, help="Optional output path for gw_repl_bridge.json")
    p_export.set_defaults(func=_cmd_export_bridge)

    p_cf_dl = sub.add_parser("install-cloudflared", help="Download official cloudflared binary into <root>/bin/")
    p_cf_dl.add_argument("--root", default=None, help="Workspace root directory")
    p_cf_dl.add_argument("--proxy", default=None, help="Optional local proxy host:port (e.g. 127.0.0.1:7890)")
    p_cf_dl.set_defaults(func=_cmd_install_cloudflared)

    p_named = sub.add_parser(
        "setup-named-tunnel",
        help="One-click browser authorization to provision a fixed-domain Cloudflare Named Tunnel",
    )
    p_named.add_argument("--root", default=None, help="Workspace root directory")
    p_named.add_argument("--name", default="gw-repl", help="Cloudflare Tunnel name (default: gw-repl)")
    p_named.add_argument("--subdomain", default="gw-repl", help="Subdomain prefix (default: gw-repl)")
    p_named.add_argument("--hostname", default=None, help="Optional explicit full hostname")
    p_named.set_defaults(func=_cmd_setup_named_tunnel)

    p_dbus = sub.add_parser("drive-bus", help="Control 1P Google Drive API Message Bus independently")
    p_dbus.add_argument("action", choices=("start", "stop", "toggle", "status"))
    p_dbus.add_argument("--root", default=None, help="Workspace root directory")
    p_dbus.set_defaults(func=_cmd_drive_bus)

    p_setup_dbus = sub.add_parser(
        "setup-drive-bus",
        help="One-click OAuth2 setup for the zero-popup 1P Google Drive API Message Bus",
    )
    p_setup_dbus.add_argument("--root", default=None, help="Workspace root directory")
    p_setup_dbus.add_argument("--client-secret-file", default=None, help="Path to Google Desktop OAuth JSON file")
    p_setup_dbus.add_argument("--client-id", default=None, help="Google OAuth Desktop Client ID")
    p_setup_dbus.add_argument("--client-secret", default=None, help="Google OAuth Desktop Client Secret")
    p_setup_dbus.add_argument("--folder", default=".gw-repl-bus", help="Private Google Drive bus folder name")
    p_setup_dbus.add_argument("--proxy", default=None, help="Optional local proxy URL (e.g. 127.0.0.1:7897)")
    p_setup_dbus.add_argument("--no-browser", action="store_true", help="Print OAuth URL without opening browser")
    p_setup_dbus.set_defaults(func=_cmd_setup_drive_bus)

    p_status = sub.add_parser("status", help="Show current state.json snapshot")
    p_status.add_argument("--root", default=None, help="Workspace root directory")
    p_status.set_defaults(func=_cmd_status)

    p_doctor = sub.add_parser("doctor", help="Diagnose Python path, PTC tools, Drive Bus, /rpc bridge, and Cloudflare tunnel")
    p_doctor.add_argument("--root", default=None, help="Workspace root directory")
    p_doctor.set_defaults(func=_cmd_doctor)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
