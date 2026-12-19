from __future__ import annotations

import argparse
import json
import os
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


def discover_log_sources(root_dir: Path) -> list[tuple[str, Path | None]]:
    """Return selectable (label, path) entries for the live log viewer."""
    root = root_dir.resolve()
    sources: list[tuple[str, Path | None]] = []

    sup_log = root / "logs" / "supervisor.log"
    sources.append(("Supervisor Live Log", sup_log))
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
            [p for p in logs_dir.glob("*.log") if p.name != "supervisor.log"],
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


def _send_control(root_dir: Path, command: str) -> None:
    ctrl = root_dir / "control.json"
    tmp = ctrl.with_name("control.json.tmp")
    tmp.write_text(json.dumps({"command": command, "ts": time.time()}, indent=2), encoding="utf-8")
    os.replace(tmp, ctrl)


def launch_log_viewer(root_dir: Path) -> int:
    import tkinter as tk
    from tkinter import ttk

    root_dir = root_dir.resolve()
    win = tk.Tk()
    win.title(f"gw-repl Live Logs - {root_dir}")
    win.geometry("920x600")
    win.configure(bg="#18181b")

    style = ttk.Style(win)
    try:
        style.theme_use("clam")
    except tk.TclError:
        pass
    style.configure("Dark.TFrame", background="#18181b")
    style.configure("Dark.TLabel", background="#18181b", foreground="#e4e4e7", font=("Segoe UI", 9))
    style.configure("Dark.TButton", background="#27272a", foreground="#f4f4f5", padding=(8, 4))
    style.map("Dark.TButton", background=[("active", "#3f3f46")])
    style.configure("Dark.TCheckbutton", background="#18181b", foreground="#e4e4e7")

    top_bar = ttk.Frame(win, style="Dark.TFrame", padding=(10, 8))
    top_bar.pack(fill=tk.X)

    status_var = tk.StringVar(value="● loading...")
    status_lbl = tk.Label(
        top_bar,
        textvariable=status_var,
        bg="#18181b",
        fg="#22c55e",
        font=("Segoe UI", 10, "bold"),
    )
    status_lbl.pack(side=tk.LEFT, padx=(0, 12))

    source_var = tk.StringVar(value="Supervisor Live Log")
    source_combo = ttk.Combobox(top_bar, textvariable=source_var, state="readonly", width=34)
    source_combo.pack(side=tk.LEFT, padx=(0, 8))

    auto_scroll = tk.BooleanVar(value=True)
    ttk.Checkbutton(top_bar, text="Auto-scroll", variable=auto_scroll, style="Dark.TCheckbutton").pack(
        side=tk.LEFT, padx=(0, 10)
    )

    pause_btn_text = tk.StringVar(value="Pause")

    def _toggle_pause() -> None:
        cmd = "resume" if pause_btn_text.get() == "Resume" else "pause"
        _send_control(root_dir, cmd)

    ttk.Button(top_bar, textvariable=pause_btn_text, command=_toggle_pause, style="Dark.TButton").pack(
        side=tk.RIGHT, padx=(4, 0)
    )
    ttk.Button(
        top_bar,
        text="Restart Kernel",
        command=lambda: _send_control(root_dir, "restart_kernel"),
        style="Dark.TButton",
    ).pack(side=tk.RIGHT, padx=(4, 0))

    text_frame = ttk.Frame(win, style="Dark.TFrame", padding=(10, 0, 10, 10))
    text_frame.pack(fill=tk.BOTH, expand=True)

    text = tk.Text(
        text_frame,
        bg="#09090b",
        fg="#e4e4e7",
        insertbackground="#f4f4f5",
        selectbackground="#3f3f46",
        font=("Consolas", 10),
        wrap=tk.NONE,
        borderwidth=1,
        relief=tk.FLAT,
        padx=8,
        pady=8,
    )
    y_scroll = ttk.Scrollbar(text_frame, orient=tk.VERTICAL, command=text.yview)
    x_scroll = ttk.Scrollbar(text_frame, orient=tk.HORIZONTAL, command=text.xview)
    text.configure(yscrollcommand=y_scroll.set, xscrollcommand=x_scroll.set, state=tk.DISABLED)

    y_scroll.pack(side=tk.RIGHT, fill=tk.Y)
    x_scroll.pack(side=tk.BOTTOM, fill=tk.X)
    text.pack(fill=tk.BOTH, expand=True)

    state_cache: dict[str, Any] = {"sources": [], "last_sig": None}

    def _refresh(force: bool = False) -> None:
        state_path = root_dir / "state.json"
        if state_path.exists():
            try:
                st = json.loads(state_path.read_text(encoding="utf-8"))
                status = str(st.get("status", "unknown"))
                task = st.get("current_task")
                running_jobs = sum(1 for j in st.get("jobs", []) if j.get("status") == "running")
                label = f"● {status.upper()}"
                if task:
                    label += f" ({task})"
                label += f" | jobs: {running_jobs}"
                status_var.set(label)
                status_lbl.configure(fg=STATUS_HEX.get(status, "#a1a1aa"))
                pause_btn_text.set("Resume" if st.get("paused") else "Pause")
            except Exception:
                pass
        else:
            status_var.set("● OFFLINE")
            status_lbl.configure(fg="#ef4444")

        sources = discover_log_sources(root_dir)
        labels = [s[0] for s in sources]
        if labels != [s[0] for s in state_cache["sources"]]:
            state_cache["sources"] = sources
            source_combo["values"] = labels
            if source_var.get() not in labels and labels:
                source_var.set(labels[0])

        selected_label = source_var.get()
        selected_path: Path | None = None
        for lbl, p in state_cache["sources"]:
            if lbl == selected_label:
                selected_path = resolve_latest_outbox(root_dir) if p is None else p
                break

        sig: tuple[str, float, int] | None = None
        if selected_path and selected_path.exists():
            st_file = selected_path.stat()
            sig = (str(selected_path), st_file.st_mtime, st_file.st_size)
        else:
            sig = (str(selected_path), 0.0, 0)

        if force or sig != state_cache["last_sig"]:
            state_cache["last_sig"] = sig
            content = read_tail_text(selected_path)
            y_pos = text.yview()
            text.configure(state=tk.NORMAL)
            text.delete("1.0", tk.END)
            text.insert("1.0", content)
            text.configure(state=tk.DISABLED)
            if auto_scroll.get():
                text.see(tk.END)
            else:
                text.yview_moveto(y_pos[0])

        win.after(500, _refresh)

    source_combo.bind("<<ComboboxSelected>>", lambda _e: _refresh(force=True))
    ttk.Button(top_bar, text="Refresh", command=lambda: _refresh(force=True), style="Dark.TButton").pack(
        side=tk.LEFT
    )

    _refresh(force=True)
    win.mainloop()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="gw-repl live log viewer window")
    parser.add_argument("--root", default=None, help="Workspace root directory")
    args = parser.parse_args(argv)
    return launch_log_viewer(resolve_root(args.root))


if __name__ == "__main__":
    raise SystemExit(main())
