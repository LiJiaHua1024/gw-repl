from __future__ import annotations

import json
import threading
import time
from pathlib import Path

from gw_repl.wait import wait_for_job, wait_for_many


def _seed_state(root: Path, jobs: list[dict] | None = None) -> None:
    (root / "outbox").mkdir(parents=True, exist_ok=True)
    (root / "logs").mkdir(parents=True, exist_ok=True)
    (root / "state.json").write_text(
        json.dumps(
            {
                "pid": 1234,
                "status": "idle",
                "heartbeat_epoch": time.time(),
                "jobs": jobs or [],
            }
        ),
        encoding="utf-8",
    )


def test_wait_any_returns_first_completed(tmp_path: Path, capsys) -> None:
    _seed_state(tmp_path)

    def _writer() -> None:
        time.sleep(0.15)
        (tmp_path / "outbox" / "t2.out.txt").write_text("STATUS: OK\nTASK_ID: t2\n", encoding="utf-8")

    threading.Thread(target=_writer, daemon=True).start()
    rc = wait_for_many(["t1", "t2"], tmp_path, mode="any", timeout=3.0, poll=0.02)
    out = capsys.readouterr().out
    assert rc == 0
    assert "COMPLETED_TASK: t2" in out
    assert "PENDING_TASKS: t1" in out


def test_wait_all_waits_for_both(tmp_path: Path, capsys) -> None:
    _seed_state(tmp_path)

    def _writer() -> None:
        time.sleep(0.1)
        (tmp_path / "outbox" / "a.out.txt").write_text("STATUS: OK\nTASK_ID: a\n", encoding="utf-8")
        time.sleep(0.1)
        (tmp_path / "outbox" / "b.out.txt").write_text("STATUS: OK\nTASK_ID: b\n", encoding="utf-8")

    threading.Thread(target=_writer, daemon=True).start()
    rc = wait_for_many(["a", "b"], tmp_path, mode="all", timeout=3.0, poll=0.02)
    out = capsys.readouterr().out
    assert rc == 0
    assert "===== TASK a =====" in out
    assert "===== TASK b =====" in out


def test_wait_job_match_and_until_output(tmp_path: Path, capsys) -> None:
    log_path = tmp_path / "logs" / "j001_srv.log"
    _seed_state(
        tmp_path,
        jobs=[{"id": "j001_srv", "status": "running", "pid": 999, "elapsed_sec": 1.0, "log_path": str(log_path)}],
    )
    log_path.write_text("booting...\n", encoding="utf-8")

    def _append_ready() -> None:
        time.sleep(0.15)
        with open(log_path, "a", encoding="utf-8") as fh:
            fh.write("Server READY on port 8000\n")

    threading.Thread(target=_append_ready, daemon=True).start()
    rc = wait_for_job("j001_srv", tmp_path, match=r"READY on port \d+", timeout=3.0, poll=0.02)
    out = capsys.readouterr().out
    assert rc == 0
    assert "STATUS: MATCHED" in out
    assert "READY on port 8000" in out

    def _append_more() -> None:
        time.sleep(0.15)
        with open(log_path, "a", encoding="utf-8") as fh:
            fh.write("incoming request /health\n")

    threading.Thread(target=_append_more, daemon=True).start()
    rc2 = wait_for_job("j001_srv", tmp_path, until_output=True, timeout=3.0, poll=0.02)
    out2 = capsys.readouterr().out
    assert rc2 == 0
    assert "STATUS: NEW_OUTPUT" in out2
    assert "incoming request /health" in out2


def test_wait_job_completion(tmp_path: Path, capsys) -> None:
    log_path = tmp_path / "logs" / "j002_test.log"
    _seed_state(
        tmp_path,
        jobs=[{"id": "j002_test", "status": "running", "pid": 888, "elapsed_sec": 0.5, "log_path": str(log_path)}],
    )
    log_path.write_text("running tests...\n", encoding="utf-8")

    def _finish() -> None:
        time.sleep(0.15)
        with open(log_path, "a", encoding="utf-8") as fh:
            fh.write("10 passed in 0.4s\n")
        _seed_state(
            tmp_path,
            jobs=[
                {
                    "id": "j002_test",
                    "status": "done",
                    "exit_code": 0,
                    "pid": 888,
                    "elapsed_sec": 0.7,
                    "log_path": str(log_path),
                }
            ],
        )

    threading.Thread(target=_finish, daemon=True).start()
    rc = wait_for_job("j002_test", tmp_path, timeout=3.0, poll=0.02)
    out = capsys.readouterr().out
    assert rc == 0
    assert "STATUS: JOB_DONE" in out
    assert "10 passed" in out
