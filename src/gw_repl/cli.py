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
    detect_cloud_sync_provider,
    detect_real_python,
    load_config,
    resolve_root,
    write_default_config,
)
from gw_repl.log_viewer import launch_log_viewer
from gw_repl.skill_gen import write_skill_file
from gw_repl.supervisor import ReplSupervisor
from gw_repl.tray import run_tray
from gw_repl.wait import wait_for_job, wait_for_many, wait_for_task
from gw_repl.worker import ReplWorker


def _send_control(root: Path, command: str) -> int:
    ctrl_path = root / "control.json"
    ctrl_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = ctrl_path.with_name("control.json.tmp")
    tmp.write_text(json.dumps({"command": command, "ts": time.time()}, indent=2), encoding="utf-8")
    os.replace(tmp, ctrl_path)
    print(f"Sent '{command}' signal to {ctrl_path}")
    return 0


def _cmd_init(args: argparse.Namespace) -> int:
    root = resolve_root(args.root)
    cfg = load_config(cli_root=root, cli_python=args.python)
    cfg.ensure_dirs()
    cfg_path = write_default_config(root, python_exe=cfg.python_exe)
    skill_path = write_skill_file(root, sentinel=cfg.sentinel)
    print(f"Initialized gw-repl workspace at: {root}")
    print(f"  config : {cfg_path}")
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
    state_path = cfg.state_path
    if state_path.exists():
        data = json.loads(state_path.read_text(encoding="utf-8"))
        age = time.time() - float(data.get("heartbeat_epoch", 0))
        print(f"  worker state  : {data.get('status')} (pid={data.get('pid')}, heartbeat {age:.1f}s ago)")
    else:
        print("  worker state  : offline (no state.json)")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="gw-repl", description="Persistent local Python REPL runtime")
    parser.add_argument("--version", action="version", version=f"gw-repl {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Initialize workspace directories, config.toml, and dynamic SKILL.md")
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

    p_status = sub.add_parser("status", help="Show current state.json snapshot")
    p_status.add_argument("--root", default=None, help="Workspace root directory")
    p_status.set_defaults(func=_cmd_status)

    p_doctor = sub.add_parser("doctor", help="Diagnose Python path, optional deps, and worker liveness")
    p_doctor.add_argument("--root", default=None, help="Workspace root directory")
    p_doctor.set_defaults(func=_cmd_doctor)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
