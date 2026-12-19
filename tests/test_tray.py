from __future__ import annotations

import pytest

from gw_repl.tray import STATUS_COLORS, render_tray_icon


def test_render_tray_icon_all_statuses() -> None:
    pytest.importorskip("PIL")
    for status in STATUS_COLORS:
        img = render_tray_icon(status, size=64)
        assert img.size == (64, 64)
        assert img.mode == "RGBA"
