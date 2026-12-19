from __future__ import annotations

import sys
from pathlib import Path

from gw_repl import EOF_SENTINEL
from gw_repl.config import load_config
from gw_repl.supervisor import ReplSupervisor, parse_directives


def test_parse_directives() -> None:
    code = "# gw-repl: timeout=15\n# gw-repl: python=C:\\venv\\python.exe\nx = 1\n"
    d = parse_directives(code)
    assert d["timeout"] == "15"
    assert d["python"] == r"C:\venv\python.exe"


def test_supervisor_persistence_and_timeout_recovery(tmp_path: Path) -> None:
    cfg = load_config(cli_root=tmp_path, cli_python=sys.executable)
    sup = ReplSupervisor(cfg)
    sup.kernel.start()
    try:
        # 1. Persist variable across tasks in isolated kernel subprocess
        (cfg.inbox_dir / "t1.py").write_text(f"val = 100\nval + 23\n{EOF_SENTINEL}\n", encoding="utf-8")
        assert sup.process_one() is True
        out1 = (cfg.outbox_dir / "t1.out.txt").read_text(encoding="utf-8")
        assert "STATUS: OK" in out1 and "123" in out1, out1

        (cfg.inbox_dir / "t2.py").write_text(f"val * 2\n{EOF_SENTINEL}\n", encoding="utf-8")
        assert sup.process_one() is True
        out2 = (cfg.outbox_dir / "t2.out.txt").read_text(encoding="utf-8")
        assert "STATUS: OK" in out2 and "200" in out2, out2

        # 2. Infinite loop hits hard timeout -> killed & kernel auto-respawns
        (cfg.inbox_dir / "t3_hang.py").write_text(
            f"# gw-repl: timeout=1.0\nwhile True:\n    pass\n{EOF_SENTINEL}\n",
            encoding="utf-8",
        )
        assert sup.process_one() is True
        out3 = (cfg.outbox_dir / "t3_hang.out.txt").read_text(encoding="utf-8")
        assert "STATUS: TIMEOUT_KILLED" in out3, out3

        # 3. Fresh kernel recovers cleanly after kill
        (cfg.inbox_dir / "t4_recover.py").write_text(f"'recovered'\n{EOF_SENTINEL}\n", encoding="utf-8")
        assert sup.process_one() is True
        out4 = (cfg.outbox_dir / "t4_recover.out.txt").read_text(encoding="utf-8")
        assert "STATUS: OK" in out4 and "recovered" in out4, out4

        # 4. Pause prevents processing until resumed
        sup.pause()
        (cfg.inbox_dir / "t5_paused.py").write_text(f"1 + 1\n{EOF_SENTINEL}\n", encoding="utf-8")
        assert sup.process_one() is False
        sup.resume()
        assert sup.process_one() is True
        assert "STATUS: OK" in (cfg.outbox_dir / "t5_paused.out.txt").read_text(encoding="utf-8")
    finally:
        sup.kernel.stop(kill_jobs=True)
