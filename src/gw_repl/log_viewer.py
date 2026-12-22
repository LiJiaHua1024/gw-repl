from __future__ import annotations

import argparse
import ctypes
import json
import os
import queue
import sys
import time
from pathlib import Path
from typing import Any

from gw_repl.config import resolve_root

STATUS_HEX: dict[str, str] = {
    "idle": "#22c55e",
    "busy": "#3b82f6",
    "paused": "#f59e0b",
    "stopped": "#ef4444",
}

TUNNEL_STATE_HEX: dict[str, str] = {
    "online": "#22c55e",
    "starting": "#f59e0b",
    "reconnecting": "#f59e0b",
    "error": "#ef4444",
    "off": "#71717a",
}

DEFAULT_FLYOUT_WIDTH = 780
DEFAULT_FLYOUT_HEIGHT = 500
AUTO_HIDE_DEBOUNCE_SEC = 0.35


def format_tunnel_banner(st: dict[str, Any], now_epoch: float | None = None) -> tuple[str, str, str, bool]:
    """Return (badge_text, badge_color_hex, detail_text, tunnel_enabled) from a state.json dict."""
    now = time.time() if now_epoch is None else now_epoch
    tunnel = st.get("tunnel") if isinstance(st.get("tunnel"), dict) else {}
    rpc = st.get("rpc") if isinstance(st.get("rpc"), dict) else {}

    t_state = str(tunnel.get("state") or "off").lower()
    enabled = bool(tunnel.get("enabled", False))
    badge = f"● TUNNEL {t_state.upper()}"
    color = TUNNEL_STATE_HEX.get(t_state, "#71717a")

    parts: list[str] = []
    pub = tunnel.get("rpc_url") or tunnel.get("public_url")
    if pub:
        parts.append(str(pub))
    elif rpc.get("enabled") and rpc.get("listen_addr"):
        parts.append(f"local http://{rpc['listen_addr']}/rpc")
    else:
        parts.append("bridge off")

    relay_mode = tunnel.get("relay_mode")
    if relay_mode and relay_mode != "off":
        parts.append(str(relay_mode))

    total_reqs = int(rpc.get("total_requests") or 0)
    last_op = rpc.get("last_op")
    last_code = rpc.get("last_status_code")
    last_ep = rpc.get("last_request_epoch")
    if total_reqs > 0 and last_op:
        age_str = ""
        if isinstance(last_ep, (int, float)) and last_ep > 0:
            age = max(0, int(now - float(last_ep)))
            age_str = f" {age}s ago"
        parts.append(f"RPC #{total_reqs}: {last_code} {last_op}{age_str}")
    elif rpc.get("enabled"):
        parts.append("RPC: ready")

    dbus = st.get("drive_bus") if isinstance(st.get("drive_bus"), dict) else {}
    db_state = str(dbus.get("state") or "off").lower()
    if db_state != "off":
        parts.append(f"DriveBus: {db_state} (#{int(dbus.get('processed_count') or 0)})")

    if t_state == "error" and tunnel.get("last_error"):
        err_short = str(tunnel["last_error"])[:60]
        parts.append(f"err: {err_short}")

    return (badge, color, "  •  ".join(parts), enabled)

def format_transport_rows(st: dict[str, Any], now_epoch: float | None = None) -> dict[str, Any]:
    """Return structured status strings/colors split across two compact UI rows (no overflow)."""
    now = time.time() if now_epoch is None else now_epoch
    tunnel = st.get("tunnel") if isinstance(st.get("tunnel"), dict) else {}
    rpc = st.get("rpc") if isinstance(st.get("rpc"), dict) else {}
    dbus = st.get("drive_bus") if isinstance(st.get("drive_bus"), dict) else {}

    t_state = str(tunnel.get("state") or "off").lower()
    t_enabled = bool(tunnel.get("enabled", False))
    t_badge = f"● TUNNEL {t_state.upper()}"
    t_color = TUNNEL_STATE_HEX.get(t_state, "#71717a")

    t_parts: list[str] = []
    pub = tunnel.get("rpc_url") or tunnel.get("public_url")
    if pub:
        t_parts.append(str(pub))
    elif rpc.get("enabled") and rpc.get("listen_addr"):
        t_parts.append(f"http://{rpc['listen_addr']}/rpc")
    else:
        t_parts.append("bridge off")

    relay_mode = tunnel.get("relay_mode")
    if relay_mode and relay_mode != "off":
        t_parts.append(str(relay_mode))

    if t_state == "error" and tunnel.get("last_error"):
        t_parts.append(f"err: {str(tunnel['last_error'])[:48]}")

    # Row 2: RPC + DriveBus independent badges
    rpc_enabled = bool(rpc.get("enabled", False))
    total_reqs = int(rpc.get("total_requests") or 0)
    last_op = rpc.get("last_op")
    last_code = rpc.get("last_status_code")
    last_ep = rpc.get("last_request_epoch")
    if not rpc_enabled:
        rpc_text = "● RPC: off"
        rpc_color = "#71717a"
    elif total_reqs > 0 and last_op:
        age_str = ""
        if isinstance(last_ep, (int, float)) and last_ep > 0:
            age_str = f" {max(0, int(now - float(last_ep)))}s ago"
        rpc_text = f"● RPC #{total_reqs}: {last_code} {last_op}{age_str}"
        rpc_color = "#22c55e" if str(last_code) == "200" else "#f59e0b"
    else:
        listen_addr = rpc.get("listen_addr") or "127.0.0.1"
        rpc_text = f"● RPC: ready ({listen_addr})"
        rpc_color = "#22c55e"

    db_state = str(dbus.get("state") or "off").lower()
    db_count = int(dbus.get("processed_count") or 0)
    db_color = TUNNEL_STATE_HEX.get(db_state, "#71717a")
    if db_state == "off":
        db_text = "● DriveBus: off"
    elif db_state == "error" and dbus.get("last_error"):
        db_text = f"● DriveBus: err ({str(dbus['last_error'])[:36]})"
    else:
        db_text = f"● DriveBus: {db_state} (#{db_count})"

    return {
        "tunnel_badge": t_badge,
        "tunnel_color": t_color,
        "tunnel_detail": "  •  ".join(t_parts),
        "tunnel_enabled": t_enabled,
        "rpc_text": rpc_text,
        "rpc_color": rpc_color,
        "dbus_text": db_text,
        "dbus_color": db_color,
    }


def discover_log_sources(root_dir: Path) -> list[tuple[str, Path | None]]:
    """Return selectable (label, path) entries for the live log viewer."""
    root = root_dir.resolve()
    sources: list[tuple[str, Path | None]] = []

    sup_log = root / "logs" / "supervisor.log"
    tun_log = root / "logs" / "tunnel.log"
    sources.append(("Supervisor Live Log", sup_log))
    sources.append(("Tunnel & 7844 Relay Log", tun_log))
    sources.append(("Latest Task Output (auto)", None))

    outbox_dir = root / "outbox"
    if outbox_dir.exists():
        out_files = sorted(
            outbox_dir.glob("*.out.txt"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )[:15]
        for p in out_files:
            sources.append((f"Outbox: {p.stem.removesuffix('.out')}", p))

    logs_dir = root / "logs"
    if logs_dir.exists():
        log_files = sorted(
            [p for p in logs_dir.glob("*.log") if p.name not in ("supervisor.log", "tunnel.log")],
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )[:15]
        for p in log_files:
            sources.append((f"Job/Log: {p.name}", p))

    return sources


def resolve_latest_outbox(root_dir: Path) -> Path | None:
    outbox_dir = root_dir / "outbox"
    if not outbox_dir.exists():
        return None
    files = list(outbox_dir.glob("*.out.txt"))
    if not files:
        return None
    return max(files, key=lambda p: p.stat().st_mtime)


def read_tail_text(path: Path | None, max_bytes: int = 128_000) -> str:
    if path is None or not path.exists():
        return "(no log content yet)"
    try:
        size = path.stat().st_size
        with open(path, "rb") as fh:
            if size > max_bytes:
                fh.seek(size - max_bytes)
                raw = fh.read()
                prefix = f"... [showing last {max_bytes // 1024} KB of {path.name}] ...\n"
            else:
                raw = fh.read()
                prefix = ""
        return prefix + raw.decode("utf-8", errors="replace")
    except OSError as exc:
        return f"(failed to read {path}: {exc})"


def get_work_area(screen_w: int, screen_h: int) -> tuple[int, int, int, int]:
    """Return (left, top, right, bottom) of the primary monitor excluding taskbar."""
    if sys.platform == "win32":
        try:
            class _RECT(ctypes.Structure):
                _fields_ = [
                    ("left", ctypes.c_long),
                    ("top", ctypes.c_long),
                    ("right", ctypes.c_long),
                    ("bottom", ctypes.c_long),
                ]

            rect = _RECT()
            if ctypes.windll.user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(rect), 0):
                if rect.right > rect.left and rect.bottom > rect.top:
                    return (int(rect.left), int(rect.top), int(rect.right), int(rect.bottom))
        except Exception:
            pass
    return (0, 0, screen_w, max(0, screen_h - 48))


def compute_flyout_geometry(
    work_area: tuple[int, int, int, int],
    width: int = DEFAULT_FLYOUT_WIDTH,
    height: int = DEFAULT_FLYOUT_HEIGHT,
    margin: int = 12,
) -> tuple[int, int, int, int]:
    """Compute (width, height, x, y) anchored at the bottom-right of the work area."""
    left, top, right, bottom = work_area
    avail_w = max(320, right - left - 2 * margin)
    avail_h = max(240, bottom - top - 2 * margin)
    w = min(width, avail_w)
    h = min(height, avail_h)
    x = max(left + margin, right - w - margin)
    y = max(top + margin, bottom - h - margin)
    return (w, h, x, y)


def should_suppress_reopen(
    now_mono: float,
    last_auto_hide_mono: float,
    debounce_sec: float = AUTO_HIDE_DEBOUNCE_SEC,
) -> bool:
    """Prevent a tray click that just triggered FocusOut auto-hide from immediately reopening."""
    return last_auto_hide_mono > 0.0 and (now_mono - last_auto_hide_mono) < debounce_sec


def _send_control(root_dir: Path, command: str) -> None:
    ctrl = root_dir / "control.json"
    tmp = ctrl.with_name(f"control.{os.getpid()}.tmp")
    tmp.write_text(json.dumps({"command": command, "ts": time.time()}, indent=2), encoding="utf-8")
    os.replace(tmp, ctrl)


def _force_foreground_win32(win: Any) -> None:
    if sys.platform != "win32":
        return
    try:
        hwnd = int(win.winfo_id())
        parent = ctypes.windll.user32.GetParent(hwnd)
        target = parent if parent else hwnd
        ctypes.windll.user32.SetForegroundWindow(target)
    except Exception:
        pass


class LogFlyoutApp:
    """Pre-warmed instant tray flyout (or standalone window) for gw-repl live logs and Tunnel status."""

    def __init__(
        self,
        root_dir: Path,
        flyout_mode: bool = True,
        width: int = DEFAULT_FLYOUT_WIDTH,
        height: int = DEFAULT_FLYOUT_HEIGHT,
    ) -> None:
        import tkinter as tk
        from tkinter import ttk

        self._tk = tk
        self._ttk = ttk
        self.root_dir = root_dir.resolve()
        self.flyout_mode = flyout_mode
        self.width = width
        self.height = height

        self._cmd_queue: queue.Queue[str] = queue.Queue()
        self._visible = not flyout_mode
        self._closed = False
        self._refresh_job: str | None = None
        self._focus_out_job: str | None = None
        self._last_auto_hide_mono: float = 0.0
        self._drag_origin: tuple[int, int] | None = None
        self._current_rpc_url: str = ""
        self._state_cache: dict[str, Any] = {"sources": [], "last_sig": None}

        win = tk.Tk()
        self.win = win
        win.title(f"gw-repl Live Logs - {self.root_dir}")
        win.configure(bg="#3f3f46" if flyout_mode else "#18181b")

        if flyout_mode:
            win.withdraw()
            win.overrideredirect(True)
            win.attributes("-topmost", True)
            self._position_bottom_right()
        else:
            win.geometry("940x620")

        style = ttk.Style(win)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure("Dark.TFrame", background="#18181b")
        style.configure("Dark.TLabel", background="#18181b", foreground="#e4e4e7", font=("Segoe UI", 9))
        style.configure(
            "Dark.TButton",
            background="#27272a",
            foreground="#f4f4f5",
            bordercolor="#3f3f46",
            lightcolor="#27272a",
            darkcolor="#27272a",
            focuscolor="#27272a",
            relief="solid",
            borderwidth=1,
            padding=(8, 2),
            font=("Segoe UI", 8),
        )
        style.map(
            "Dark.TButton",
            background=[("active", "#3f3f46"), ("pressed", "#52525b")],
            bordercolor=[("active", "#52525b")],
        )
        style.configure(
            "Compact.TButton",
            background="#27272a",
            foreground="#e4e4e7",
            bordercolor="#3f3f46",
            lightcolor="#27272a",
            darkcolor="#27272a",
            focuscolor="#27272a",
            relief="solid",
            borderwidth=1,
            padding=(6, 1),
            font=("Segoe UI", 8),
        )
        style.map(
            "Compact.TButton",
            background=[("active", "#3f3f46"), ("pressed", "#52525b")],
            bordercolor=[("active", "#52525b")],
        )
        style.configure(
            "Pinned.TButton",
            background="#2563eb",
            foreground="#ffffff",
            bordercolor="#3b82f6",
            lightcolor="#2563eb",
            darkcolor="#2563eb",
            focuscolor="#2563eb",
            relief="solid",
            borderwidth=1,
            padding=(8, 2),
            font=("Segoe UI", 8),
        )
        style.map("Pinned.TButton", background=[("active", "#1d4ed8")])
        style.configure(
            "Dark.TCheckbutton",
            background="#18181b",
            foreground="#e4e4e7",
            indicatorbackground="#27272a",
            indicatorforeground="#22c55e",
            focuscolor="#18181b",
            font=("Segoe UI", 8),
        )
        style.map(
            "Dark.TCheckbutton",
            background=[("active", "#18181b")],
            indicatorbackground=[("selected", "#27272a"), ("active", "#3f3f46")],
        )
        style.configure(
            "Dark.TCombobox",
            fieldbackground="#27272a",
            background="#27272a",
            foreground="#f4f4f5",
            arrowcolor="#d4d4d8",
            bordercolor="#3f3f46",
            lightcolor="#27272a",
            darkcolor="#27272a",
            selectbackground="#27272a",
            selectforeground="#f4f4f5",
            padding=(6, 2),
            font=("Segoe UI", 9),
        )
        style.map(
            "Dark.TCombobox",
            fieldbackground=[("readonly", "#27272a"), ("active", "#3f3f46")],
            foreground=[("readonly", "#f4f4f5")],
            background=[("readonly", "#27272a"), ("active", "#3f3f46")],
            arrowcolor=[("active", "#ffffff")],
        )
        style.configure(
            "Dark.Vertical.TScrollbar",
            troughcolor="#121215",
            background="#3f3f46",
            bordercolor="#121215",
            lightcolor="#3f3f46",
            darkcolor="#3f3f46",
            arrowcolor="#a1a1aa",
            gripcount=0,
        )
        style.map("Dark.Vertical.TScrollbar", background=[("active", "#52525b")])
        style.configure(
            "Dark.Horizontal.TScrollbar",
            troughcolor="#121215",
            background="#3f3f46",
            bordercolor="#121215",
            lightcolor="#3f3f46",
            darkcolor="#3f3f46",
            arrowcolor="#a1a1aa",
            gripcount=0,
        )
        style.map("Dark.Horizontal.TScrollbar", background=[("active", "#52525b")])

        win.option_add("*TCombobox*Listbox.background", "#1f1f23")
        win.option_add("*TCombobox*Listbox.foreground", "#e4e4e7")
        win.option_add("*TCombobox*Listbox.selectBackground", "#2563eb")
        win.option_add("*TCombobox*Listbox.selectForeground", "#ffffff")

        container = tk.Frame(win, bg="#18181b")
        container.pack(fill=tk.BOTH, expand=True, padx=1 if flyout_mode else 0, pady=1 if flyout_mode else 0)

        header = tk.Frame(container, bg="#1f1f23", padx=10, pady=6)
        header.pack(fill=tk.X)

        self.pinned = tk.BooleanVar(value=False)
        if flyout_mode:
            close_btn = tk.Button(
                header,
                text="×",
                command=self.hide,
                bg="#1f1f23",
                fg="#a1a1aa",
                activebackground="#ef4444",
                activeforeground="#ffffff",
                relief=tk.FLAT,
                font=("Segoe UI", 11, "bold"),
                padx=6,
                pady=0,
                cursor="hand2",
            )
            close_btn.pack(side=tk.RIGHT, padx=(4, 0))

            self.pin_btn = ttk.Button(
                header,
                text="Pin",
                command=self._toggle_pin,
                style="Dark.TButton",
            )
            self.pin_btn.pack(side=tk.RIGHT, padx=(4, 0))

        self.status_var = tk.StringVar(value="● loading...")
        self.status_lbl = tk.Label(
            header,
            textvariable=self.status_var,
            bg="#1f1f23",
            fg="#22c55e",
            font=("Segoe UI", 10, "bold"),
            anchor="w",
        )
        self.status_lbl.pack(side=tk.LEFT, fill=tk.X, expand=True)

        if flyout_mode:
            for w in (header, self.status_lbl):
                w.bind("<ButtonPress-1>", self._on_drag_start)
                w.bind("<B1-Motion>", self._on_drag_move)

        # Two-row transport status panel (pack right buttons BEFORE expanding labels to prevent clipping)
        transport_panel = tk.Frame(container, bg="#121215", padx=10, pady=4)
        transport_panel.pack(fill=tk.X)

        tunnel_row = tk.Frame(transport_panel, bg="#121215")
        tunnel_row.pack(fill=tk.X)

        ttk.Button(
            tunnel_row,
            text="Reconnect",
            command=lambda: _send_control(self.root_dir, "tunnel_reconnect"),
            style="Compact.TButton",
        ).pack(side=tk.RIGHT, padx=(4, 0))

        self.tunnel_toggle_text = tk.StringVar(value="Tunnel On")
        ttk.Button(
            tunnel_row,
            textvariable=self.tunnel_toggle_text,
            command=lambda: _send_control(self.root_dir, "tunnel_toggle"),
            style="Compact.TButton",
        ).pack(side=tk.RIGHT, padx=(4, 0))

        self.copy_url_text = tk.StringVar(value="Copy URL")
        ttk.Button(
            tunnel_row,
            textvariable=self.copy_url_text,
            command=self._copy_rpc_url,
            style="Compact.TButton",
        ).pack(side=tk.RIGHT, padx=(6, 0))

        self.tunnel_badge_var = tk.StringVar(value="● TUNNEL OFF")
        self.tunnel_badge_lbl = tk.Label(
            tunnel_row,
            textvariable=self.tunnel_badge_var,
            bg="#121215",
            fg="#71717a",
            font=("Segoe UI", 8, "bold"),
        )
        self.tunnel_badge_lbl.pack(side=tk.LEFT, padx=(0, 8))

        self.tunnel_detail_var = tk.StringVar(value="bridge off")
        self.tunnel_detail_lbl = tk.Label(
            tunnel_row,
            textvariable=self.tunnel_detail_var,
            bg="#121215",
            fg="#a1a1aa",
            font=("Consolas", 8),
            anchor="w",
        )
        self.tunnel_detail_lbl.pack(side=tk.LEFT, fill=tk.X, expand=True)

        # Row 2: RPC & 1P Google Drive Bus live indicators
        bus_row = tk.Frame(transport_panel, bg="#121215")
        bus_row.pack(fill=tk.X, pady=(3, 0))

        self.rpc_status_var = tk.StringVar(value="● RPC: off")
        self.rpc_status_lbl = tk.Label(
            bus_row,
            textvariable=self.rpc_status_var,
            bg="#121215",
            fg="#71717a",
            font=("Consolas", 8),
            anchor="w",
        )
        self.rpc_status_lbl.pack(side=tk.LEFT, padx=(0, 14))

        self.dbus_status_var = tk.StringVar(value="● DriveBus: off")
        self.dbus_status_lbl = tk.Label(
            bus_row,
            textvariable=self.dbus_status_var,
            bg="#121215",
            fg="#71717a",
            font=("Consolas", 8),
            anchor="w",
        )
        self.dbus_status_lbl.pack(side=tk.LEFT, fill=tk.X, expand=True)

        tk.Frame(container, bg="#27272a", height=1).pack(fill=tk.X)

        # Compact toolbar (pack right buttons FIRST so they never clip)
        toolbar = ttk.Frame(container, style="Dark.TFrame", padding=(10, 6))
        toolbar.pack(fill=tk.X)

        self.pause_btn_text = tk.StringVar(value="Pause")
        ttk.Button(
            toolbar,
            textvariable=self.pause_btn_text,
            command=self._toggle_pause,
            style="Dark.TButton",
        ).pack(side=tk.RIGHT, padx=(4, 0))
        ttk.Button(
            toolbar,
            text="Restart Kernel",
            command=lambda: _send_control(self.root_dir, "restart_kernel"),
            style="Dark.TButton",
        ).pack(side=tk.RIGHT, padx=(4, 0))

        self.source_var = tk.StringVar(value="Supervisor Live Log")
        self.source_combo = ttk.Combobox(
            toolbar,
            textvariable=self.source_var,
            state="readonly",
            width=28,
            style="Dark.TCombobox",
        )
        self.source_combo.pack(side=tk.LEFT, padx=(0, 8))
        self.source_combo.bind("<<ComboboxSelected>>", lambda _e: self._refresh(force=True))

        self.auto_scroll = tk.BooleanVar(value=True)
        ttk.Checkbutton(
            toolbar,
            text="Auto-scroll",
            variable=self.auto_scroll,
            style="Dark.TCheckbutton",
        ).pack(side=tk.LEFT, padx=(0, 8))

        # Pack footer BEFORE expanding log area so footer is never pushed off-screen
        if flyout_mode:
            footer = tk.Label(
                container,
                text="Click outside or press Esc to hide  •  Left-click tray to toggle  •  Pin to keep open",
                bg="#18181b",
                fg="#71717a",
                font=("Segoe UI", 8),
                anchor="w",
                padx=10,
                pady=4,
            )
            footer.pack(side=tk.BOTTOM, fill=tk.X)

            win.bind("<Escape>", lambda _e: self.hide())
            win.bind("<FocusOut>", self._on_focus_out)
            win.protocol("WM_DELETE_WINDOW", self.hide)
        else:
            win.bind("<Escape>", lambda _e: win.destroy())

        text_frame = ttk.Frame(container, style="Dark.TFrame", padding=(10, 0, 10, 4))
        text_frame.pack(fill=tk.BOTH, expand=True)

        self.text = tk.Text(
            text_frame,
            bg="#09090b",
            fg="#e4e4e7",
            insertbackground="#f4f4f5",
            selectbackground="#3f3f46",
            font=("Consolas", 9),
            wrap=tk.NONE,
            borderwidth=0,
            highlightthickness=1,
            highlightbackground="#27272a",
            highlightcolor="#3f3f46",
            relief=tk.FLAT,
            padx=8,
            pady=6,
        )
        y_scroll = ttk.Scrollbar(
            text_frame,
            orient=tk.VERTICAL,
            command=self.text.yview,
            style="Dark.Vertical.TScrollbar",
        )
        x_scroll = ttk.Scrollbar(
            text_frame,
            orient=tk.HORIZONTAL,
            command=self.text.xview,
            style="Dark.Horizontal.TScrollbar",
        )
        self.text.configure(yscrollcommand=y_scroll.set, xscrollcommand=x_scroll.set, state=tk.DISABLED)

        y_scroll.pack(side=tk.RIGHT, fill=tk.Y)
        x_scroll.pack(side=tk.BOTTOM, fill=tk.X)
        self.text.pack(fill=tk.BOTH, expand=True)

        win.after(25, self._drain_queue)
        if not flyout_mode:
            self._refresh(force=True)
            self._schedule_refresh()

    def request_toggle(self) -> None:
        self._cmd_queue.put("toggle")

    def request_show(self) -> None:
        self._cmd_queue.put("show")

    def request_hide(self) -> None:
        self._cmd_queue.put("hide")

    def request_quit(self) -> None:
        self._cmd_queue.put("quit")

    def _copy_rpc_url(self) -> None:
        if not self._current_rpc_url:
            return
        try:
            self.win.clipboard_clear()
            self.win.clipboard_append(self._current_rpc_url)
            self.copy_url_text.set("Copied!")
            self.win.after(1500, lambda: self.copy_url_text.set("Copy URL"))
        except Exception:
            pass

    def _position_bottom_right(self) -> None:
        screen_w = self.win.winfo_screenwidth()
        screen_h = self.win.winfo_screenheight()
        work_area = get_work_area(screen_w, screen_h)
        w, h, x, y = compute_flyout_geometry(work_area, self.width, self.height)
        self.win.geometry(f"{w}x{h}+{x}+{y}")

    def _on_drag_start(self, event: Any) -> None:
        self._drag_origin = (event.x_root - self.win.winfo_x(), event.y_root - self.win.winfo_y())

    def _on_drag_move(self, event: Any) -> None:
        if self._drag_origin is None:
            return
        x = event.x_root - self._drag_origin[0]
        y = event.y_root - self._drag_origin[1]
        self.win.geometry(f"+{x}+{y}")

    def _toggle_pin(self) -> None:
        now_pinned = not self.pinned.get()
        self.pinned.set(now_pinned)
        self.pin_btn.configure(
            text="Pinned" if now_pinned else "Pin",
            style="Pinned.TButton" if now_pinned else "Dark.TButton",
        )

    def _toggle_pause(self) -> None:
        cmd = "resume" if self.pause_btn_text.get() == "Resume" else "pause"
        _send_control(self.root_dir, cmd)

    def _on_focus_out(self, _event: Any) -> None:
        if not self.flyout_mode or not self._visible or self.pinned.get():
            return
        if self._focus_out_job is not None:
            try:
                self.win.after_cancel(self._focus_out_job)
            except Exception:
                pass
        self._focus_out_job = self.win.after(110, self._check_focus_and_hide)

    def _check_focus_and_hide(self) -> None:
        self._focus_out_job = None
        if not self.flyout_mode or not self._visible or self.pinned.get():
            return
        try:
            focused = self.win.focus_displayof()
        except Exception:
            focused = None
        if focused is None:
            self._last_auto_hide_mono = time.monotonic()
            self.hide()

    def show(self) -> None:
        if self._closed:
            return
        if self.flyout_mode and not self.pinned.get():
            self._position_bottom_right()
        self._visible = True
        self._refresh(force=True)
        self.win.deiconify()
        self.win.lift()
        if self.flyout_mode:
            self.win.attributes("-topmost", True)
        self.win.update_idletasks()
        _force_foreground_win32(self.win)
        try:
            self.win.focus_force()
        except Exception:
            pass
        self._schedule_refresh()

    def hide(self) -> None:
        if self._closed:
            return
        self._visible = False
        if self._refresh_job is not None:
            try:
                self.win.after_cancel(self._refresh_job)
            except Exception:
                pass
            self._refresh_job = None
        self.win.withdraw()

    def toggle(self) -> None:
        if self._visible:
            self.hide()
            return
        if should_suppress_reopen(time.monotonic(), self._last_auto_hide_mono):
            self._last_auto_hide_mono = 0.0
            return
        self.show()

    def _drain_queue(self) -> None:
        if self._closed:
            return
        try:
            while True:
                cmd = self._cmd_queue.get_nowait()
                if cmd == "toggle":
                    self.toggle()
                elif cmd == "show":
                    self.show()
                elif cmd == "hide":
                    self.hide()
                elif cmd == "quit":
                    self._closed = True
                    self.win.quit()
                    self.win.destroy()
                    return
        except queue.Empty:
            pass
        if not self._closed:
            self.win.after(25, self._drain_queue)

    def _schedule_refresh(self) -> None:
        if self._closed or not self._visible:
            return
        if self._refresh_job is not None:
            try:
                self.win.after_cancel(self._refresh_job)
            except Exception:
                pass
        self._refresh_job = self.win.after(400, self._on_refresh_tick)

    def _on_refresh_tick(self) -> None:
        self._refresh_job = None
        if self._closed or not self._visible:
            return
        self._refresh(force=False)
        self._schedule_refresh()

    def _refresh(self, force: bool = False) -> None:
        tk = self._tk
        state_path = self.root_dir / "state.json"
        if state_path.exists():
            try:
                st = json.loads(state_path.read_text(encoding="utf-8"))
                status = str(st.get("status", "unknown"))
                task = st.get("current_task")
                running_jobs = sum(1 for j in st.get("jobs", []) if j.get("status") == "running")
                sessions_map = st.get("sessions")
                sess_count = len(sessions_map) if isinstance(sessions_map, dict) else 1
                label = f"● {status.upper()}"
                if task:
                    label += f" ({task})"
                label += f" | {sess_count} sess | {running_jobs} jobs"
                self.status_var.set(label)
                self.status_lbl.configure(fg=STATUS_HEX.get(status, "#a1a1aa"))
                self.pause_btn_text.set("Resume" if st.get("paused") else "Pause")

                rows = format_transport_rows(st)
                self.tunnel_badge_var.set(rows["tunnel_badge"])
                self.tunnel_badge_lbl.configure(fg=rows["tunnel_color"])
                self.tunnel_detail_var.set(rows["tunnel_detail"])
                self.tunnel_toggle_text.set("Tunnel Off" if rows["tunnel_enabled"] else "Tunnel On")
                self.rpc_status_var.set(rows["rpc_text"])
                self.rpc_status_lbl.configure(fg=rows["rpc_color"])
                self.dbus_status_var.set(rows["dbus_text"])
                self.dbus_status_lbl.configure(fg=rows["dbus_color"])
                tun_info = st.get("tunnel") if isinstance(st.get("tunnel"), dict) else {}
                rpc_info = st.get("rpc") if isinstance(st.get("rpc"), dict) else {}
                self._current_rpc_url = str(
                    tun_info.get("rpc_url")
                    or (f"http://{rpc_info['listen_addr']}/rpc" if rpc_info.get("listen_addr") else "")
                )
            except Exception:
                pass
        else:
            self.status_var.set("● OFFLINE")
            self.status_lbl.configure(fg="#ef4444")
            self.tunnel_badge_var.set("● TUNNEL OFF")
            self.tunnel_badge_lbl.configure(fg="#71717a")
            self.tunnel_detail_var.set("bridge off")
            self.rpc_status_var.set("● RPC: off")
            self.rpc_status_lbl.configure(fg="#71717a")
            self.dbus_status_var.set("● DriveBus: off")
            self.dbus_status_lbl.configure(fg="#71717a")

        sources = discover_log_sources(self.root_dir)
        labels = [s[0] for s in sources]
        if labels != [s[0] for s in self._state_cache["sources"]]:
            self._state_cache["sources"] = sources
            self.source_combo["values"] = labels
            if self.source_var.get() not in labels and labels:
                self.source_var.set(labels[0])

        selected_label = self.source_var.get()
        selected_path: Path | None = None
        for lbl, p in self._state_cache["sources"]:
            if lbl == selected_label:
                selected_path = resolve_latest_outbox(self.root_dir) if p is None else p
                break

        if selected_path and selected_path.exists():
            st_file = selected_path.stat()
            sig: tuple[str, float, int] = (str(selected_path), st_file.st_mtime, st_file.st_size)
        else:
            sig = (str(selected_path), 0.0, 0)

        if force or sig != self._state_cache["last_sig"]:
            self._state_cache["last_sig"] = sig
            content = read_tail_text(selected_path)
            y_pos = self.text.yview()
            self.text.configure(state=tk.NORMAL)
            self.text.delete("1.0", tk.END)
            self.text.insert("1.0", content)
            self.text.configure(state=tk.DISABLED)
            if self.auto_scroll.get():
                self.text.see(tk.END)
            else:
                self.text.yview_moveto(y_pos[0])

    def run(self) -> int:
        self.win.mainloop()
        return 0


def launch_log_viewer(root_dir: Path) -> int:
    app = LogFlyoutApp(root_dir, flyout_mode=False)
    return app.run()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="gw-repl live log viewer window")
    parser.add_argument("--root", default=None, help="Workspace root directory")
    args = parser.parse_args(argv)
    return launch_log_viewer(resolve_root(args.root))


if __name__ == "__main__":
    raise SystemExit(main())
