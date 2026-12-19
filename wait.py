from __future__ import annotations

import sys
from pathlib import Path

_SRC = Path(__file__).resolve().parent / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from gw_repl.wait import main, wait_for_task  # noqa: E402, F401

if __name__ == "__main__":
    raise SystemExit(main())
