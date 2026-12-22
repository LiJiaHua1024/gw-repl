from __future__ import annotations

import argparse
import os
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

from gw_repl.config import load_config
from gw_repl.supervisor import ReplSupervisor

STATUS_COLORS: dict[str, tuple[int, int, int]] = {
    "idle": (34, 197, 94),       # green
    "busy": (59, 130, 246),      # blue
    "paused": (245, 158, 11),    # amber
    "stopped": (239, 68, 68),    # red
}


def render_tray_icon(status: str = "idle", size: int = 64) -> Any:
    """Draw a clean rounded badge icon reflecting current supervisor status."""
    from PIL import Image, ImageDraw  # type: ignore[import-not-found]

    color = STATUS_COLORS.get(status, STATUS_COLORS["idle"])
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    pad = 4
    draw.rounded_rectangle(
        [pad, pad, size - pad, size - pad],
        radius=14,
        fill=(24, 24, 27, 255),
        outline=(63, 63, 70, 255),
        width=2,
    )
    dot_r = 9
    dot_cx, dot_cy = size - 17, 17
    draw.ellipse(
        [dot_cx - dot_r, dot_cy - dot_r, dot_cx + dot_r, dot_cy + dot_r],
        fill=(*color, 255),
    )
    draw.line([(16, 26), (27, 35), (16, 44)], fill=(244, 244, 245, 255), width=4, joint="curve")
    draw.line([(31, 44), (46, 44)], fill=(*color, 255), width=4)
    return img


def compute_tray_signature(snapshot: dict[str, Any]) -> tuple[str, str | None, int, str | None]:
    status = str(snapshot.get("status", "idle"))
    task = snapshot.get("current_task")
    active_jobs = sum(1 for j in snapshot.get("jobs", []) if j.get("status") == "running")
    tun = snapshot.get("tunnel")
    tun_state = str(tun.get("state")) if isinstance(tun, dict) and tun.get("state") else None
    return (status, str(task) if task else None, active_jobs, tun_state)


def _open_path(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    if sys.platform == "win32":
        os.startfile(str(path))  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(path)])
    else:
        subprocess.Popen(["xdg-open", str(path)])


def _open_log_viewer_process(root_dir: Path, python_exe: str) -> None:
    """Fallback: spawn the tkinter live log viewer in a separate windowless process."""
    env = os.environ.copy()
    src_dir = str(Path(__file__).resolve().parent.parent)
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{src_dir}{os.pathsep}{existing_pp}" if existing_pp else src_dir

    exe = python_exe
    if sys.platform == "win32" and exe.lower().endswith("python.exe"):
        candidate = exe[:-10] + "pythonw.exe"
        if Path(candidate).exists():
            exe = candidate

    creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    subprocess.Popen(
        [exe, "-m", "gw_repl.log_viewer", "--root", str(root_dir)],
        cwd=str(root_dir),
        env=env,
        creationflags=creationflags,
    )


def run_tray(root: str | Path | None = None, python_exe: str | None = None) -> int:
    try:
        import pystray  # type: ignore[import-not-found]
    except ModuleNotFoundError:
        print(
            "System tray requires 'pystray' and 'Pillow'.\n"
            "Install with: py -3 -m pip install pystray Pillow\n"
            "Or run in console mode: gw-repl start",
            file=sys.stderr,
        )
        return 1

    cfg = load_config(cli_root=root, cli_python=python_exe)
    icon_cache = {s: render_tray_icon(s) for s in STATUS_COLORS}
    icon_ref: dict[str, Any] = {"icon": None, "last_sig": None, "last_status": "idle"}

    flyout: Any = None
    try:
        from gw_repl.log_viewer import LogFlyoutApp

        flyout = LogFlyoutApp(cfg.root_dir, flyout_mode=True)
    except Exception:
        flyout = None

    def _on_state_change(snapshot: dict[str, Any]) -> None:
        ic = icon_ref.get("icon")
        if ic is None:
            return
        sig = compute_tray_signature(snapshot)
        if sig == icon_ref["last_sig"]:
            return
        icon_ref["last_sig"] = sig
        status, task, active_jobs, tun_state = sig
        title = f"gw-repl [{status}]"
        if task:
            title += f" - {task}"
        title += f" | jobs: {active_jobs}"
        if tun_state and tun_state != "off":
            title += f" | cf: {tun_state}"
        try:
            ic.title = title[:120]
        except Exception:
            pass
        if status != icon_ref["last_status"]:
            icon_ref["last_status"] = status
            try:
                ic.icon = icon_cache.get(status, icon_cache["idle"])
            except Exception:
                pass

    supervisor = ReplSupervisor(cfg, on_state_change=_on_state_change)
    sup_thread = threading.Thread(target=supervisor.run_forever, daemon=True)
    sup_thread.start()

    def _status_label(_item: Any) -> str:
        snap = supervisor.get_snapshot()
        status = snap.get("status", "starting")
        running = sum(1 for j in snap.get("jobs", []) if j.get("status") == "running")
        return f"Status: {status} (jobs: {running})"

    def _tunnel_info_label(_item: Any) -> str:
        tsnap = supervisor.get_tunnel_snapshot()
        st = tsnap.get("state", "off")
        url = tsnap.get("rpc_url") or tsnap.get("public_url") or "local"
        relay = tsnap.get("relay_mode") or "off"
        return f"Tunnel: {st} ({relay}) - {url}"[:96]

    def _drive_bus_info_label(_item: Any) -> str:
        dsnap = supervisor.get_drive_bus_snapshot()
        st = dsnap.get("state", "off")
        cnt = dsnap.get("processed_count", 0)
        return f"Drive Bus: {st} (processed: {cnt})"[:96]

    def _drive_bus_toggle_label(_item: Any) -> str:
        return "Stop 1P Drive Bus" if supervisor.drive_bus.is_wanted() else "Start 1P Drive Bus"

    def _tunnel_toggle_label(_item: Any) -> str:
        return "Stop Cloudflare Tunnel" if supervisor.tunnel_manager.is_wanted() else "Start Cloudflare Tunnel"

    def _pause_label(_item: Any) -> str:
        return "Resume Queue" if supervisor.paused else "Pause Queue"

    def _toggle_pause(_ic: Any, _item: Any) -> None:
        supervisor.toggle_pause()

    def _toggle_drive_bus(_ic: Any, _item: Any) -> None:
        supervisor.toggle_drive_bus()

    def _toggle_tunnel(_ic: Any, _item: Any) -> None:
        supervisor.toggle_tunnel()

    def _reconnect_tunnel(_ic: Any, _item: Any) -> None:
        supervisor.reconnect_tunnel()

    def _restart_kernel(_ic: Any, _item: Any) -> None:
        supervisor.request_restart_kernel()

    def _view_logs(_ic: Any, _item: Any) -> None:
        if flyout is not None:
            flyout.request_toggle()
        else:
            _open_log_viewer_process(cfg.root_dir, cfg.python_exe)

    def _quit(ic: Any, _item: Any) -> None:
        supervisor.request_stop()
        if flyout is not None:
            flyout.request_quit()
        ic.stop()

    menu = pystray.Menu(
        pystray.MenuItem("Toggle Live Logs", _view_logs, default=True),
        pystray.MenuItem(_status_label, None, enabled=False),
        pystray.MenuItem(_drive_bus_info_label, None, enabled=False),
        pystray.MenuItem(_tunnel_info_label, None, enabled=False),
        pystray.MenuItem(f"Root: {cfg.root_dir}", None, enabled=False),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem(_drive_bus_toggle_label, _toggle_drive_bus),
        pystray.MenuItem(_tunnel_toggle_label, _toggle_tunnel),
        pystray.MenuItem("Reconnect Cloudflare Tunnel", _reconnect_tunnel),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem(_pause_label, _toggle_pause),
        pystray.MenuItem("Restart Kernel", _restart_kernel),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Open Workspace Folder", lambda ic, it: _open_path(cfg.root_dir)),
        pystray.MenuItem("Open Logs Folder", lambda ic, it: _open_path(cfg.logs_dir)),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Quit gw-repl", _quit),
    )

    icon = pystray.Icon(
        "gw-repl",
        icon_cache["idle"],
        f"gw-repl [idle] | {cfg.root_dir}",
        menu,
    )
    icon_ref["icon"] = icon
    try:
        if flyout is not None and hasattr(icon, "run_detached"):
            icon.run_detached()
            flyout.run()
        else:
            icon.run()
    finally:
        supervisor.request_stop()
        try:
            icon.stop()
        except Exception:
            pass
        sup_thread.join(timeout=5.0)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run gw-repl in the system tray")
    parser.add_argument("--root", default=None, help="Workspace root directory")
    parser.add_argument("--python", default=None, help="Default Python executable for kernel")
    args = parser.parse_args(argv)
    return run_tray(root=args.root, python_exe=args.python)


if __name__ == "__main__":
    raise SystemExit(main())
