from __future__ import annotations

import ast
import contextlib
import io
import os
import time
import traceback
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from gw_repl.jobs import JobManager
from gw_repl.ptc import build_ptc_helpers, digest_output

DEFAULT_MAX_INLINE_OUTPUT_CHARS = 24_000


@dataclass
class ExecOutcome:
    ok: bool
    elapsed_sec: float
    stdout: str
    stderr: str
    result_repr: str | None
    tb: str | None
    truncated: bool = False
    full_log_path: str | None = None


class ReplKernel:
    def __init__(
        self,
        root_dir: Path,
        max_inline_output_chars: int = DEFAULT_MAX_INLINE_OUTPUT_CHARS,
        session_name: str = "default",
    ) -> None:
        self.root_dir = root_dir
        self.session_name = session_name
        self.logs_dir = root_dir / "logs"
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        self.max_inline_output_chars = max_inline_output_chars
        prefix = "" if session_name == "default" else session_name
        self.job_manager = JobManager(root_dir, session_prefix=prefix)
        self.namespace: dict[str, Any] = {}
        self._builtin_keys: set[str] = set()
        self.reset()

    def reset(self) -> str:
        self.namespace.clear()
        job_tools = {
            "sh": self.job_manager.sh,
            "spawn": self.job_manager.spawn,
            "send": self.job_manager.send,
            "jobs": self.job_manager.jobs,
            "tail": self.job_manager.tail,
            "kill": self.job_manager.kill,
            "cd": self._cd,
            "cwd": os.getcwd,
        }
        ptc_helpers = build_ptc_helpers(
            root_dir=self.root_dir,
            session_name=self.session_name,
            get_namespace=lambda: self.namespace,
            extra_tools=job_tools,
        )
        self.namespace.update(
            {
                "__name__": "__gw_repl__",
                "__builtins__": __builtins__,
                "ROOT_DIR": self.root_dir,
                "SESSION_NAME": self.session_name,
                "reset": self.reset,
                **job_tools,
                **ptc_helpers,
            }
        )
        self._builtin_keys = set(self.namespace.keys())
        return f"REPL namespace reset for session '{self.session_name}' (background jobs kept)."

    def _cd(self, path: str | Path) -> str:
        os.chdir(path)
        return os.getcwd()

    def namespace_summary(self) -> dict[str, str]:
        summary: dict[str, str] = {}
        for k, v in self.namespace.items():
            if k in self._builtin_keys or k.startswith("__"):
                continue
            summary[k] = type(v).__name__
        return summary

    def execute(self, code: str, task_id: str, filename: str = "<gw-repl>") -> ExecOutcome:
        stdout_buf = io.StringIO()
        stderr_buf = io.StringIO()
        result_repr: str | None = None
        tb_text: str | None = None
        ok = True

        t0 = time.perf_counter()
        try:
            tree = ast.parse(code, filename=filename, mode="exec")
            last_expr: ast.Expression | None = None
            if tree.body and isinstance(tree.body[-1], ast.Expr):
                expr_node = tree.body.pop()
                assert isinstance(expr_node, ast.Expr)
                last_expr = ast.Expression(body=expr_node.value)
                ast.fix_missing_locations(last_expr)

            with contextlib.redirect_stdout(stdout_buf), contextlib.redirect_stderr(stderr_buf):
                if tree.body:
                    compiled_exec = compile(tree, filename, "exec")
                    exec(compiled_exec, self.namespace, self.namespace)
                if last_expr is not None:
                    compiled_eval = compile(last_expr, filename, "eval")
                    val = eval(compiled_eval, self.namespace, self.namespace)
                    if val is not None:
                        self.namespace["_"] = val
                        result_repr = repr(val)
        except BaseException as exc:
            if isinstance(exc, KeyboardInterrupt):
                raise
            ok = False
            tb_text = traceback.format_exc()

        elapsed = time.perf_counter() - t0
        stdout_text = stdout_buf.getvalue()
        stderr_text = stderr_buf.getvalue()

        truncated = False
        full_log_path: str | None = None
        limit = self.max_inline_output_chars
        total_len = len(stdout_text) + len(stderr_text) + len(result_repr or "")
        if total_len > limit:
            truncated = True
            full_path = self.logs_dir / f"{task_id}.full.log"
            full_payload = [
                f"=== TASK {task_id} ===",
                "--- STDOUT ---",
                stdout_text,
                "--- STDERR ---",
                stderr_text,
            ]
            if result_repr is not None:
                full_payload.extend(["--- RESULT ---", result_repr])
            full_path.write_text("\n".join(full_payload), encoding="utf-8")
            full_log_path = str(full_path)

            if len(stdout_text) > limit:
                stdout_text, _ = digest_output(stdout_text, max_chars=limit, full_log_path=full_log_path)
            if len(stderr_text) > limit:
                stderr_text, _ = digest_output(stderr_text, max_chars=limit, full_log_path=full_log_path)
            if result_repr and len(result_repr) > limit:
                result_repr, _ = digest_output(result_repr, max_chars=limit, full_log_path=full_log_path)

        return ExecOutcome(
            ok=ok,
            elapsed_sec=elapsed,
            stdout=stdout_text,
            stderr=stderr_text,
            result_repr=result_repr,
            tb=tb_text,
            truncated=truncated,
            full_log_path=full_log_path,
        )
