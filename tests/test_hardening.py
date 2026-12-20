from __future__ import annotations

from pathlib import Path

from gw_repl.config import detect_cloud_sync_provider
from gw_repl.jobs import JobManager
from gw_repl.worker import _atomic_write_text


def test_atomic_write_text_fsyncs_cleanly(tmp_path: Path) -> None:
    target = tmp_path / "out.txt"
    _atomic_write_text(target, "hello\nworld\n")
    assert target.read_text(encoding="utf-8") == "hello\nworld\n"
    assert not (tmp_path / "out.txt.tmp").exists()


def test_detect_cloud_sync_provider(tmp_path: Path) -> None:
    local_dir = tmp_path / "gw-repl"
    assert detect_cloud_sync_provider(local_dir) is None
    onedrive_dir = tmp_path / "OneDrive" / "gw-repl"
    assert detect_cloud_sync_provider(onedrive_dir) == "OneDrive"
    dropbox_dir = tmp_path / "Dropbox" / "gw-repl"
    assert detect_cloud_sync_provider(dropbox_dir) == "Dropbox"


def test_incremental_tail_since_last(tmp_path: Path) -> None:
    import sys
    import time

    jm = JobManager(tmp_path)
    try:
        cmd = (
            f'"{sys.executable}" -u -c '
            '"import time; print(\'LINE1\', flush=True); time.sleep(0.4); print(\'LINE2\', flush=True)"'
        )
        jid = jm.spawn("inc", cmd, shell="cmd")
        time.sleep(0.25)
        first = jm.tail(jid, since_last=True)
        for _ in range(40):
            if jm.jobs()[0]["status"] != "running":
                break
            time.sleep(0.05)
        second = jm.tail(jid, since_last=True)
        third = jm.tail(jid, since_last=True)
        combined = first + second
        assert "LINE1" in combined and "LINE2" in combined
        assert third == ""
    finally:
        jm.kill_all()
