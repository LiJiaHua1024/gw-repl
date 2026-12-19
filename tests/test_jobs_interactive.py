from __future__ import annotations

import sys
import time
from pathlib import Path

from gw_repl.jobs import JobManager


def test_spawn_and_send_stdin(tmp_path: Path) -> None:
    jm = JobManager(tmp_path)
    try:
        cmd = f'"{sys.executable}" -u -c "line = input(); print(\'ECHO:\' + line, flush=True)"'
        jid = jm.spawn("echo_interactive", cmd, shell="cmd")
        time.sleep(0.25)
        jm.send(jid, "hello-agent\n")
        for _ in range(40):
            if jm.jobs()[0]["status"] != "running":
                break
            time.sleep(0.05)
        assert "ECHO:hello-agent" in jm.tail(jid)
    finally:
        jm.kill_all()
