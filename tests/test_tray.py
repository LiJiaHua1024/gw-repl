from __future__ import annotations

from pathlib import Path

import pytest

from gw_repl.log_viewer import (
    compute_flyout_geometry,
    discover_log_sources,
    read_tail_text,
    resolve_latest_outbox,
    should_suppress_reopen,
)
from gw_repl.tray import STATUS_COLORS, compute_tray_signature, render_tray_icon


def test_render_tray_icon_all_statuses() -> None:
    pytest.importorskip("PIL")
    for status in STATUS_COLORS:
        img = render_tray_icon(status, size=64)
        assert img.size == (64, 64)
        assert img.mode == "RGBA"


def test_tray_signature_deduplicates_heartbeats() -> None:
    snap1 = {"status": "idle", "current_task": None, "jobs": [], "heartbeat_epoch": 1.0}
    snap2 = {"status": "idle", "current_task": None, "jobs": [], "heartbeat_epoch": 3.0}
    snap3 = {"status": "busy", "current_task": "t1", "jobs": [{"status": "running"}], "heartbeat_epoch": 4.0}
    assert compute_tray_signature(snap1) == compute_tray_signature(snap2)
    assert compute_tray_signature(snap1) != compute_tray_signature(snap3)


def test_log_viewer_discovers_sources_and_reads_tail(tmp_path: Path) -> None:
    (tmp_path / "logs").mkdir()
    (tmp_path / "outbox").mkdir()
    sup_log = tmp_path / "logs" / "supervisor.log"
    sup_log.write_text("line1\nline2\n", encoding="utf-8")
    out1 = tmp_path / "outbox" / "task_a.out.txt"
    out1.write_text("STATUS: OK\n", encoding="utf-8")
    job1 = tmp_path / "logs" / "j001_demo.log"
    job1.write_text("job output\n", encoding="utf-8")

    sources = discover_log_sources(tmp_path)
    labels = [lbl for lbl, _ in sources]
    assert "Supervisor Live Log" in labels
    assert "Latest Task Output (auto)" in labels
    assert "Outbox: task_a" in labels
    assert "Job/Log: j001_demo.log" in labels
    assert resolve_latest_outbox(tmp_path) == out1
    assert "line2" in read_tail_text(sup_log)


def test_flyout_geometry_anchors_bottom_right() -> None:
    w, h, x, y = compute_flyout_geometry((0, 0, 1920, 1040), width=700, height=440, margin=12)
    assert (w, h) == (700, 440)
    assert x == 1920 - 700 - 12
    assert y == 1040 - 440 - 12

    # Small screen clamps cleanly inside work area
    w2, h2, x2, y2 = compute_flyout_geometry((0, 0, 600, 400), width=700, height=440, margin=12)
    assert w2 <= 600 - 24
    assert h2 <= 400 - 24
    assert x2 >= 12 and y2 >= 12


def test_flyout_reopen_debounce_prevents_bounce() -> None:
    assert should_suppress_reopen(now_mono=10.2, last_auto_hide_mono=10.0, debounce_sec=0.35) is True
    assert should_suppress_reopen(now_mono=10.5, last_auto_hide_mono=10.0, debounce_sec=0.35) is False
    assert should_suppress_reopen(now_mono=10.1, last_auto_hide_mono=0.0, debounce_sec=0.35) is False
def test_format_transport_rows_splits_tunnel_rpc_and_drive_bus() -> None:
    from gw_repl.log_viewer import format_transport_rows

    rows = format_transport_rows(
        {
            "tunnel": {
                "enabled": True,
                "state": "online",
                "rpc_url": "https://example.test/rpc",
                "relay_mode": "tun_direct",
            },
            "rpc": {"enabled": True, "listen_addr": "127.0.0.1:18790", "total_requests": 0},
            "drive_bus": {"state": "online", "processed_count": 12},
        }
    )
    assert rows["tunnel_badge"] == "● TUNNEL ONLINE"
    assert rows["tunnel_color"] == "#22c55e"
    assert "https://example.test/rpc" in rows["tunnel_detail"]
    assert "tun_direct" in rows["tunnel_detail"]
    assert "DriveBus" not in rows["tunnel_detail"]
    assert rows["rpc_text"] == "● RPC: ready (127.0.0.1:18790)"
    assert rows["dbus_text"] == "● DriveBus: online (#12)"
    assert rows["dbus_color"] == "#22c55e"
