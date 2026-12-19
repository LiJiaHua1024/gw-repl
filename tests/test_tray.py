from __future__ import annotations

from pathlib import Path

import pytest

from gw_repl.log_viewer import discover_log_sources, read_tail_text, resolve_latest_outbox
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
