from __future__ import annotations

import sys
import time
from pathlib import Path

from gw_repl import EOF_SENTINEL
from gw_repl.config import load_config
from gw_repl.supervisor import ReplSupervisor


def test_sessions_are_isolated_and_run_in_parallel(tmp_path: Path) -> None:
    cfg = load_config(cli_root=tmp_path, cli_python=sys.executable)
    sup = ReplSupervisor(cfg)
    try:
        # 1. Seed distinct variables in two sessions
        (cfg.inbox_dir / "s1_set.py").write_text(
            f"# gw-repl: session=alpha\nsecret = 'ALPHA'\nsecret\n{EOF_SENTINEL}\n",
            encoding="utf-8",
        )
        (cfg.inbox_dir / "s2_set.py").write_text(
            f"# gw-repl: session=beta\nsecret = 'BETA'\nsecret\n{EOF_SENTINEL}\n",
            encoding="utf-8",
        )
        tasks = sup.dispatch_ready()
        assert len(tasks) == 2
        for t in tasks:
            assert t.done_event.wait(timeout=15.0)

        # 2. Verify variables did not leak across sessions and both run concurrently
        (cfg.inbox_dir / "s1_sleep.py").write_text(
            f"# gw-repl: session=alpha\nimport time; time.sleep(0.8)\n(SESSION_NAME, secret)\n{EOF_SENTINEL}\n",
            encoding="utf-8",
        )
        (cfg.inbox_dir / "s2_sleep.py").write_text(
            f"# gw-repl: session=beta\nimport time; time.sleep(0.8)\n(SESSION_NAME, secret)\n{EOF_SENTINEL}\n",
            encoding="utf-8",
        )
        t0 = time.perf_counter()
        tasks2 = sup.dispatch_ready()
        assert len(tasks2) == 2
        for t in tasks2:
            assert t.done_event.wait(timeout=15.0)
        elapsed = time.perf_counter() - t0

        out1 = (cfg.outbox_dir / "s1_sleep.out.txt").read_text(encoding="utf-8")
        out2 = (cfg.outbox_dir / "s2_sleep.out.txt").read_text(encoding="utf-8")
        assert "('alpha', 'ALPHA')" in out1, out1
        assert "('beta', 'BETA')" in out2, out2
        # Two 0.8s sleeps in parallel should finish well under 1.5s
        assert elapsed < 1.5, f"Expected parallel execution < 1.5s, took {elapsed:.2f}s"

        # 3. Idle non-default sessions are reclaimed while default stays alive
        reclaimed = sup.reclaim_idle_sessions(max_idle_sec=0.0)
        assert set(reclaimed) == {"alpha", "beta"}
        assert "default" in sup.get_snapshot()["sessions"]
    finally:
        sup.stop_all_sessions(kill_jobs=True)
