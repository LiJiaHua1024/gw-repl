from __future__ import annotations

import subprocess
import sys
import tempfile
from pathlib import Path

from worker import EOF_SENTINEL, ReplWorker


def main() -> None:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        worker = ReplWorker(root)
        try:
            worker.write_state(force=True)

            # 1. Mid-file sentinel must NOT trigger premature execution
            partial_path = root / "inbox" / "001_partial.py"
            partial_path.write_text('s = "# __GW_REPL_EOF__"\nx = 10\n', encoding="utf-8")
            assert worker.process_one() is False, "Should not trigger on mid-file sentinel"

            # 2. Complete file triggers and persists state
            partial_path.write_text(
                's = "# __GW_REPL_EOF__"\nx = 21\nx * 2\n' + EOF_SENTINEL + "\n",
                encoding="utf-8",
            )
            assert worker.process_one() is True
            out1 = (root / "outbox" / "001_partial.out.txt").read_text(encoding="utf-8")
            assert "STATUS: OK" in out1 and "42" in out1, out1

            # 3. Second task sees persisted variable x and tests sh() + spawn() + tail()
            code2 = (
                'r = sh("Write-Output \'hello-sh\'")\n'
                'jid = spawn("demo", "Write-Output \'hello-spawn\'")\n'
                "import time\n"
                "for _ in range(50):\n"
                "    if jobs()[0]['status'] != 'running':\n"
                "        break\n"
                "    time.sleep(0.1)\n"
                "(x, r.stdout.strip(), tail(jid).strip())\n"
                + EOF_SENTINEL
                + "\n"
            )
            (root / "inbox" / "002_state.py").write_text(code2, encoding="utf-8")
            assert worker.process_one() is True

            # 4. wait.py returns result cleanly with exit code 0
            proc = subprocess.run(
                [sys.executable, str(Path(__file__).resolve().parent / "wait.py"), "002_state", "--root", str(root), "--timeout", "5"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            assert proc.returncode == 0, proc.stdout + proc.stderr
            assert "hello-sh" in proc.stdout and "hello-spawn" in proc.stdout and "(21," in proc.stdout, proc.stdout
            print("ALL SMOKE TESTS PASSED!")
            print(proc.stdout)
        finally:
            worker.kernel.job_manager.kill_all()


if __name__ == "__main__":
    main()
