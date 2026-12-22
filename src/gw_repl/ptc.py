from __future__ import annotations

import ast
from concurrent.futures import ThreadPoolExecutor
import difflib
import fnmatch
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

DEFAULT_IGNORE_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".venv",
        "venv",
        "node_modules",
        "dist",
        "build",
        ".next",
        ".nuxt",
        "target",
        ".idea",
        ".vscode",
        ".ptc_store",
    }
)

SCRIPT_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$")

_NON_PY_SYMBOL_PATTERNS: dict[str, list[re.Pattern[str]]] = {
    "js": [
        re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s+([A-Za-z_$][\w$]*)\s*\("),
        re.compile(r"^\s*(?:export\s+)?(?:default\s+)?class\s+([A-Za-z_$][\w$]*)"),
        re.compile(r"^\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*(?:async\s*)?\("),
        re.compile(r"^\s*(?:export\s+)?interface\s+([A-Za-z_$][\w$]*)"),
        re.compile(r"^\s*(?:export\s+)?type\s+([A-Za-z_$][\w$]*)\s*="),
    ],
    "rust": [
        re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?fn\s+([A-Za-z_]\w*)"),
        re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:struct|enum|trait|mod)\s+([A-Za-z_]\w*)"),
        re.compile(r"^\s*impl(?:<[^>]*>)?\s+([A-Za-z_][\w:<>,\s]*)"),
    ],
    "go": [
        re.compile(r"^\s*func\s+(?:\([^)]*\)\s*)?([A-Za-z_]\w*)\s*\("),
        re.compile(r"^\s*type\s+([A-Za-z_]\w*)\s+(?:struct|interface)\b"),
    ],
    "c_like": [
        re.compile(r"^\s*(?:public|private|protected|internal|static|abstract|final|sealed|\s)*(?:class|struct|interface|enum|record)\s+([A-Za-z_]\w*)"),
        re.compile(r"^\s*(?:public|private|protected|internal|static|virtual|override|async|\s)+[\w<>\[\]\*&\s]+\s+([A-Za-z_]\w*)\s*\([^;]*\)\s*(?:\{|$)"),
    ],
}

_EXT_TO_FAMILY: dict[str, str] = {
    ".js": "js",
    ".jsx": "js",
    ".mjs": "js",
    ".cjs": "js",
    ".ts": "js",
    ".tsx": "js",
    ".mts": "js",
    ".rs": "rust",
    ".go": "go",
    ".java": "c_like",
    ".kt": "c_like",
    ".cs": "c_like",
    ".c": "c_like",
    ".h": "c_like",
    ".cpp": "c_like",
    ".hpp": "c_like",
    ".cc": "c_like",
}


def _atomic_write_utf8(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())
    for attempt in range(5):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if attempt == 4:
                tmp.unlink(missing_ok=True)
                raise
            time.sleep(0.02 * (attempt + 1))


def digest_output(
    text: str,
    max_chars: int = 4000,
    head_ratio: float = 0.45,
    tail_ratio: float = 0.45,
    full_log_path: str | None = None,
) -> tuple[str, bool]:
    """Line-aware head+tail compression for large outputs with exact omitted stats."""
    if len(text) <= max_chars:
        return text, False

    max_chars = max(200, int(max_chars))
    head_budget = max(80, int(max_chars * head_ratio))
    tail_budget = max(80, int(max_chars * tail_ratio))

    # Snap head cut to a clean newline boundary when reasonable
    head_cut = text[:head_budget]
    last_nl = head_cut.rfind("\n")
    if last_nl >= int(head_budget * 0.5):
        head_part = text[:last_nl]
        head_end_idx = last_nl
    else:
        head_part = head_cut
        head_end_idx = len(head_cut)

    # Snap tail cut to a clean newline boundary when reasonable
    tail_start_raw = max(head_end_idx, len(text) - tail_budget)
    tail_cut = text[tail_start_raw:]
    first_nl = tail_cut.find("\n")
    if 0 <= first_nl <= int(tail_budget * 0.5):
        tail_part = tail_cut[first_nl + 1 :]
        tail_start_idx = tail_start_raw + first_nl + 1
    else:
        tail_part = tail_cut
        tail_start_idx = tail_start_raw

    omitted = text[head_end_idx:tail_start_idx]
    omitted_chars = len(omitted)
    omitted_lines = omitted.count("\n")

    hint = ""
    if full_log_path:
        hint = f"; full log: {full_log_path} — inspect with read(r'{full_log_path}', start=1, end=120)"
    marker = f"\n... [TRUNCATED {omitted_lines} lines / {omitted_chars} chars{hint}] ...\n"
    return f"{head_part}{marker}{tail_part}", True


@dataclass
class GrepMatch:
    path: str
    line: int
    text: str
    context_before: list[str] = field(default_factory=list)
    context_after: list[str] = field(default_factory=list)

    def __str__(self) -> str:
        return f"{self.path}:{self.line}: {self.text}"

    def __repr__(self) -> str:
        return f"GrepMatch({self.path!r}:{self.line}, {self.text.strip()[:80]!r})"


@dataclass
class ReadResult:
    path: str
    start_line: int
    end_line: int
    total_lines: int
    truncated: bool
    text: str

    def __str__(self) -> str:
        header = f"# {self.path} (L{self.start_line}-L{self.end_line} / {self.total_lines} lines)"
        footer = ""
        if self.truncated and self.end_line < self.total_lines:
            next_start = self.end_line + 1
            footer = f"\n... [{self.total_lines - self.end_line} more lines; call read({self.path!r}, start={next_start})]"
        return f"{header}\n{self.text}{footer}"

    def __repr__(self) -> str:
        return str(self)


@dataclass
class EditResult:
    path: str
    replacements: int
    dry_run: bool
    diff: str

    def __str__(self) -> str:
        mode = "DRY-RUN " if self.dry_run else ""
        return f"{mode}Edited {self.path} ({self.replacements} replacement(s))\n{self.diff}".rstrip()

    def __repr__(self) -> str:
        return str(self)


@dataclass
class WriteResult:
    path: str
    bytes_written: int
    lines: int

    def __str__(self) -> str:
        return f"Wrote {self.path} ({self.lines} lines, {self.bytes_written} bytes)"

    def __repr__(self) -> str:
        return str(self)


def ptc_tree(
    path: str | Path = ".",
    max_depth: int = 3,
    max_entries: int = 200,
    ignore: set[str] | frozenset[str] | list[str] | None = None,
) -> str:
    """Return a compact directory tree string skipping build/cache noise."""
    root = Path(path).expanduser().resolve()
    if not root.exists():
        raise FileNotFoundError(f"Directory does not exist: {path}")
    if not root.is_dir():
        return str(root.name)

    skip = set(DEFAULT_IGNORE_DIRS)
    if ignore is not None:
        skip.update(str(x) for x in ignore)

    lines: list[str] = [f"{root.name}/"]
    count = 0
    truncated = False

    def _walk(cur: Path, depth: int, prefix: str) -> None:
        nonlocal count, truncated
        if depth > max_depth or truncated:
            return
        try:
            children = sorted(
                cur.iterdir(),
                key=lambda p: (0 if p.is_dir() else 1, p.name.lower()),
            )
        except OSError:
            return

        filtered = [c for c in children if c.name not in skip]
        for idx, child in enumerate(filtered):
            if count >= max_entries:
                truncated = True
                return
            is_last = idx == len(filtered) - 1
            branch = "└── " if is_last else "├── "
            count += 1
            if child.is_dir():
                lines.append(f"{prefix}{branch}{child.name}/")
                next_prefix = prefix + ("    " if is_last else "│   ")
                _walk(child, depth + 1, next_prefix)
            else:
                lines.append(f"{prefix}{branch}{child.name}")

    _walk(root, 1, "")
    if truncated:
        lines.append(f"... [truncated at {max_entries} entries; narrow path or increase max_entries]")
    return "\n".join(lines)


def ptc_find(
    pattern: str = "*",
    path: str | Path = ".",
    max_results: int = 200,
    files_only: bool = True,
    ignore: set[str] | frozenset[str] | list[str] | None = None,
) -> list[str]:
    """Find files/dirs matching a glob pattern relative to path, skipping ignored dirs."""
    root = Path(path).expanduser().resolve()
    if not root.exists():
        raise FileNotFoundError(f"Path does not exist: {path}")

    skip = set(DEFAULT_IGNORE_DIRS)
    if ignore is not None:
        skip.update(str(x) for x in ignore)

    matches: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in skip)
        rel_dir = Path(dirpath).relative_to(root)
        if not files_only:
            for d in dirnames:
                rel = str((rel_dir / d) if str(rel_dir) != "." else Path(d))
                if fnmatch.fnmatch(d, pattern) or fnmatch.fnmatch(rel.replace("\\", "/"), pattern):
                    matches.append(rel)
                    if len(matches) >= max_results:
                        return matches
        for fname in sorted(filenames):
            rel = str((rel_dir / fname) if str(rel_dir) != "." else Path(fname))
            if fnmatch.fnmatch(fname, pattern) or fnmatch.fnmatch(rel.replace("\\", "/"), pattern):
                matches.append(rel)
                if len(matches) >= max_results:
                    return matches
    return matches


def _grep_with_rg(
    rg_bin: str,
    pattern: str,
    root: Path,
    glob: str | None,
    max_matches: int,
    case_sensitive: bool,
) -> list[GrepMatch] | None:
    cmd = [rg_bin, "--json", "--line-number", "--color=never"]
    if not case_sensitive:
        cmd.append("-i")
    if glob:
        cmd.extend(["--glob", glob])
    cmd.extend(["--", pattern, str(root)])
    creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
            creationflags=creationflags,
        )
    except Exception:
        return None
    if proc.returncode not in (0, 1):
        return None

    results: list[GrepMatch] = []
    for line in proc.stdout.splitlines():
        if not line.strip():
            continue
        try:
            evt = json.loads(line)
        except json.JSONDecodeError:
            continue
        if evt.get("type") != "match":
            continue
        data = evt.get("data") or {}
        path_text = (data.get("path") or {}).get("text") or ""
        line_num = int(data.get("line_number") or 0)
        line_text = ((data.get("lines") or {}).get("text") or "").rstrip("\r\n")
        try:
            rel_p = str(Path(path_text).resolve().relative_to(root)) if root.is_dir() else Path(path_text).name
        except Exception:
            rel_p = path_text
        results.append(GrepMatch(path=rel_p, line=line_num, text=line_text))
        if len(results) >= max_matches:
            break
    return results


def ptc_grep(
    pattern: str,
    path: str | Path = ".",
    glob: str | None = None,
    max_matches: int = 100,
    context: int = 0,
    case_sensitive: bool = True,
) -> list[GrepMatch]:
    """Search files for regex pattern using ripgrep when available, with pure-Python fallback."""
    root = Path(path).expanduser().resolve()
    if not root.exists():
        raise FileNotFoundError(f"Path does not exist: {path}")

    if context == 0:
        rg_bin = shutil.which("rg")
        if rg_bin:
            rg_res = _grep_with_rg(rg_bin, pattern, root, glob, max_matches, case_sensitive)
            if rg_res is not None:
                return rg_res

    flags = 0 if case_sensitive else re.IGNORECASE
    regex = re.compile(pattern, flags)
    results: list[GrepMatch] = []

    def _scan_file(fpath: Path, rel_label: str) -> None:
        try:
            raw = fpath.read_bytes()
        except OSError:
            return
        if b"\x00" in raw[:4096]:
            return
        lines = raw.decode("utf-8", errors="replace").splitlines()
        for idx, text_line in enumerate(lines):
            if regex.search(text_line):
                before = lines[max(0, idx - context) : idx] if context > 0 else []
                after = lines[idx + 1 : idx + 1 + context] if context > 0 else []
                results.append(
                    GrepMatch(
                        path=rel_label,
                        line=idx + 1,
                        text=text_line,
                        context_before=before,
                        context_after=after,
                    )
                )
                if len(results) >= max_matches:
                    return

    if root.is_file():
        _scan_file(root, root.name)
        return results

    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in DEFAULT_IGNORE_DIRS)
        rel_dir = Path(dirpath).relative_to(root)
        for fname in sorted(filenames):
            if glob and not fnmatch.fnmatch(fname, glob):
                continue
            fpath = Path(dirpath) / fname
            rel_label = str((rel_dir / fname) if str(rel_dir) != "." else Path(fname))
            _scan_file(fpath, rel_label)
            if len(results) >= max_matches:
                return results
    return results


def _format_py_args(args: ast.arguments) -> str:
    parts: list[str] = []
    for a in args.posonlyargs:
        parts.append(a.arg)
    if args.posonlyargs:
        parts.append("/")
    for a in args.args:
        parts.append(a.arg)
    if args.vararg:
        parts.append(f"*{args.vararg.arg}")
    elif args.kwonlyargs:
        parts.append("*")
    for a in args.kwonlyargs:
        parts.append(a.arg)
    if args.kwarg:
        parts.append(f"**{args.kwarg.arg}")
    return ", ".join(parts)


def ptc_outline(path: str | Path) -> str:
    """Return a compact structural skeleton (classes, functions, headings) with line spans."""
    target = Path(path).expanduser().resolve()
    if not target.is_file():
        raise FileNotFoundError(f"File does not exist: {path}")

    text = target.read_text(encoding="utf-8", errors="replace")
    lines = text.splitlines()
    ext = target.suffix.lower()
    out: list[str] = [f"# Outline: {target.name} ({len(lines)} lines)"]

    if ext == ".py":
        try:
            tree = ast.parse(text, filename=str(target))
        except SyntaxError as exc:
            out.append(f"  [SyntaxError at L{exc.lineno}: {exc.msg}]")
            return "\n".join(out)

        def _visit(body: list[ast.stmt], indent: int) -> None:
            pad = "  " * indent
            for node in body:
                if isinstance(node, ast.ClassDef):
                    bases = ", ".join(ast.unparse(b) for b in node.bases) if node.bases else ""
                    base_str = f"({bases})" if bases else ""
                    end = getattr(node, "end_lineno", node.lineno)
                    out.append(f"{pad}class {node.name}{base_str}  [L{node.lineno}-L{end}]")
                    _visit(node.body, indent + 1)
                elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
                    sig = _format_py_args(node.args)
                    end = getattr(node, "end_lineno", node.lineno)
                    out.append(f"{pad}{prefix} {node.name}({sig})  [L{node.lineno}-L{end}]")

        _visit(tree.body, 0)
        return "\n".join(out)

    if ext in (".md", ".markdown"):
        for idx, line in enumerate(lines, start=1):
            if line.lstrip().startswith("#"):
                out.append(f"L{idx}: {line.strip()}")
        return "\n".join(out)

    family = _EXT_TO_FAMILY.get(ext)
    if family:
        pats = _NON_PY_SYMBOL_PATTERNS[family]
        for idx, line in enumerate(lines, start=1):
            for pat in pats:
                if pat.search(line):
                    out.append(f"L{idx}: {line.strip()[:120]}")
                    break
        return "\n".join(out)

    out.append(f"(no structural parser for '{ext or 'plain'}'; showing first 15 non-empty lines)")
    shown = 0
    for idx, line in enumerate(lines, start=1):
        if line.strip():
            out.append(f"L{idx}: {line[:120]}")
            shown += 1
            if shown >= 15:
                break
    return "\n".join(out)


def ptc_read(
    path: str | Path,
    start: int = 1,
    end: int | None = None,
    max_lines: int = 200,
    numbered: bool = True,
) -> ReadResult:
    """Read a bounded 1-indexed line span from a UTF-8 text file."""
    target = Path(path).expanduser().resolve()
    if not target.is_file():
        raise FileNotFoundError(f"File does not exist: {path}")

    all_lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
    total = len(all_lines)
    s = max(1, int(start))
    if end is not None:
        e = min(total, max(s - 1, int(end)))
        truncated = e < total
    else:
        e = min(total, s + max(1, int(max_lines)) - 1)
        truncated = e < total

    selected = all_lines[s - 1 : e]
    if numbered:
        width = max(3, len(str(max(e, 1))))
        body = "\n".join(f"{i:>{width}}: {line}" for i, line in enumerate(selected, start=s))
    else:
        body = "\n".join(selected)

    return ReadResult(
        path=str(target),
        start_line=s,
        end_line=e,
        total_lines=total,
        truncated=truncated,
        text=body,
    )


@dataclass
class BatchReadResult:
    items: list[ReadResult]
    errors: dict[str, str] = field(default_factory=dict)
    max_total_chars: int = 20_000
    truncated: bool = False

    def __len__(self) -> int:
        return len(self.items)

    def __iter__(self) -> Iterator[ReadResult]:
        return iter(self.items)

    def __getitem__(self, idx: int) -> ReadResult:
        return self.items[idx]

    def __str__(self) -> str:
        parts: list[str] = []
        used = 0
        omitted = 0
        for item in self.items:
            block = str(item)
            if parts and (used + len(block) + 2) > self.max_total_chars:
                omitted += 1
                continue
            if not parts and len(block) > self.max_total_chars:
                block, _ = digest_output(block, max_chars=self.max_total_chars)
            parts.append(block)
            used += len(block) + 2
        if omitted > 0:
            parts.append(
                f"... [{omitted} more file(s) omitted by max_total_chars={self.max_total_chars}; "
                "filter paths or inspect result.items[i] directly]"
            )
        if self.errors:
            err_lines = [f"! {p}: {msg}" for p, msg in self.errors.items()]
            parts.append("=== READ ERRORS ===\n" + "\n".join(err_lines))
        return "\n\n".join(parts)

    def __repr__(self) -> str:
        return str(self)


def ptc_parallel(
    fn: Callable[[Any], Any],
    items: Iterable[Any],
    max_workers: int = 8,
    return_exceptions: bool = False,
) -> list[Any]:
    """Run fn(item) concurrently in a thread pool while strictly preserving input order."""
    seq = list(items)
    if not seq:
        return []
    workers = max(1, min(int(max_workers), len(seq)))

    def _runner(item: Any) -> Any:
        if not return_exceptions:
            return fn(item)
        try:
            return fn(item)
        except Exception as exc:
            return exc

    if workers == 1:
        return [_runner(x) for x in seq]
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(_runner, seq))


def ptc_batch_read(
    paths: Iterable[str | Path],
    start: int = 1,
    end: int | None = None,
    max_lines: int = 120,
    numbered: bool = True,
    max_workers: int = 8,
    max_total_chars: int = 20_000,
    base_dir: str | Path | None = None,
) -> BatchReadResult:
    """Concurrently read multiple files with bounded spans and total output budgeting."""
    base = Path(base_dir).expanduser().resolve() if base_dir is not None else None
    raw_paths = list(paths)

    def _resolve_one(p: str | Path) -> Path:
        cp = Path(p)
        if base is not None and not cp.is_absolute():
            return base / cp
        return cp

    def _read_one(p: str | Path) -> tuple[str, ReadResult | Exception]:
        resolved = _resolve_one(p)
        try:
            return str(p), ptc_read(resolved, start=start, end=end, max_lines=max_lines, numbered=numbered)
        except Exception as exc:
            return str(p), exc

    outcomes = ptc_parallel(_read_one, raw_paths, max_workers=max_workers, return_exceptions=False)
    items: list[ReadResult] = []
    errors: dict[str, str] = {}
    total_chars = 0
    for label, res in outcomes:
        if isinstance(res, Exception):
            errors[label] = str(res)
        else:
            items.append(res)
            total_chars += len(str(res)) + 2
    budget = max(500, int(max_total_chars))
    return BatchReadResult(
        items=items,
        errors=errors,
        max_total_chars=budget,
        truncated=total_chars > budget,
    )


def ptc_edit(
    path: str | Path,
    old: str,
    new: str,
    replace_all: bool = False,
    dry_run: bool = False,
) -> EditResult:
    """Perform an exact-match atomic surgical edit and return a unified diff preview."""
    target = Path(path).expanduser().resolve()
    if not target.is_file():
        raise FileNotFoundError(f"File does not exist: {path}")
    if not old:
        raise ValueError("'old' text cannot be empty.")

    before = target.read_text(encoding="utf-8")
    count = before.count(old)
    if count == 0:
        raise ValueError(f"Target text not found in {target}.")
    if count > 1 and not replace_all:
        raise ValueError(
            f"Target text matched {count} times in {target}; pass replace_all=True or include more surrounding context."
        )

    after = before.replace(old, new) if replace_all else before.replace(old, new, 1)
    replacements = count if replace_all else 1

    diff_lines = list(
        difflib.unified_diff(
            before.splitlines(),
            after.splitlines(),
            fromfile=f"a/{target.name}",
            tofile=f"b/{target.name}",
            lineterm="",
            n=2,
        )
    )
    diff_text = "\n".join(diff_lines[:80])
    if len(diff_lines) > 80:
        diff_text += f"\n... [{len(diff_lines) - 80} more diff lines omitted]"

    if not dry_run:
        _atomic_write_utf8(target, after)

    return EditResult(path=str(target), replacements=replacements, dry_run=dry_run, diff=diff_text)


def ptc_write(path: str | Path, content: str, create_dirs: bool = True) -> WriteResult:
    """Atomically write UTF-8 text content to path."""
    target = Path(path).expanduser().resolve()
    if create_dirs:
        target.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write_utf8(target, content)
    return WriteResult(
        path=str(target),
        bytes_written=len(content.encode("utf-8")),
        lines=content.count("\n") + (0 if not content or content.endswith("\n") else 1),
    )


def _describe_value(val: Any) -> str:
    tname = type(val).__name__
    if isinstance(val, (str, bytes)):
        return f"{tname}(len={len(val)})"
    if isinstance(val, (list, tuple, set, dict)):
        return f"{tname}(len={len(val)})"
    return tname


class PtcStore:
    """MiniMax-style session key-value store (ptcStore) keeping heavy intermediate data out of LLM context."""

    def __init__(self, root_dir: Path, session_name: str = "default") -> None:
        self.root_dir = root_dir.resolve()
        self.session_name = session_name
        self.store_dir = self.root_dir / ".ptc_store"
        self.disk_path = self.store_dir / f"{session_name}.json"
        self._mem: dict[str, Any] = {}
        self._load_disk_initial()

    def _load_disk_initial(self) -> None:
        if not self.disk_path.exists():
            return
        try:
            data = json.loads(self.disk_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                self._mem.update(data)
        except Exception:
            pass

    def _persist_disk(self) -> None:
        serializable: dict[str, Any] = {}
        for k, v in self._mem.items():
            try:
                json.dumps(v)
                serializable[k] = v
            except (TypeError, ValueError):
                continue
        _atomic_write_utf8(self.disk_path, json.dumps(serializable, indent=2, ensure_ascii=False) + "\n")

    def store(self, key: str, value: Any, persist: bool = False) -> str:
        k = str(key).strip()
        if not k:
            raise ValueError("Store key cannot be empty.")
        self._mem[k] = value
        persisted_note = ""
        if persist:
            json.dumps(value)  # fail loudly if user explicitly requested persist=True on non-JSON value
            self._persist_disk()
            persisted_note = " [persisted]"
        return f"Stored {k!r} ({_describe_value(value)}){persisted_note}"

    def load(self, key: str, default: Any = None) -> Any:
        k = str(key).strip()
        if k in self._mem:
            return self._mem[k]
        if self.disk_path.exists():
            try:
                data = json.loads(self.disk_path.read_text(encoding="utf-8"))
                if isinstance(data, dict) and k in data:
                    self._mem[k] = data[k]
                    return data[k]
            except Exception:
                pass
        return default

    def keys(self) -> list[dict[str, str]]:
        return [{"key": k, "summary": _describe_value(v)} for k, v in sorted(self._mem.items())]

    def delete(self, key: str) -> bool:
        k = str(key).strip()
        existed = k in self._mem
        self._mem.pop(k, None)
        if self.disk_path.exists():
            try:
                data = json.loads(self.disk_path.read_text(encoding="utf-8"))
                if isinstance(data, dict) and k in data:
                    data.pop(k, None)
                    _atomic_write_utf8(self.disk_path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")
                    existed = True
            except Exception:
                pass
        return existed

    def clear(self) -> str:
        count = len(self._mem)
        self._mem.clear()
        if self.disk_path.exists():
            try:
                self.disk_path.unlink()
            except OSError:
                pass
        return f"Cleared {count} stored key(s)."


class PtcScriptLibrary:
    """MiniMax-style reusable saved script library (ptcScripts) under <root>/scripts/."""

    def __init__(self, root_dir: Path, get_namespace: Callable[[], dict[str, Any]]) -> None:
        self.root_dir = root_dir.resolve()
        self.scripts_dir = self.root_dir / "scripts"
        self._get_namespace = get_namespace

    def _validate_name(self, name: str) -> str:
        clean = str(name or "").strip().removesuffix(".py")
        if not SCRIPT_NAME_RE.match(clean):
            raise ValueError(f"Invalid script name {name!r}; use 1-64 chars of [a-zA-Z0-9_-].")
        return clean

    def _script_path(self, name: str) -> Path:
        return self.scripts_dir / f"{self._validate_name(name)}.py"

    def save_script(self, name: str, code: str, desc: str = "") -> str:
        clean = self._validate_name(name)
        body = str(code or "").rstrip("\n") + "\n"
        # Syntax-check before saving
        ast.parse(body, filename=f"<script:{clean}>", mode="exec")
        header = f"# desc: {desc.strip()}\n" if desc.strip() else ""
        full_src = header + body
        path = self._script_path(clean)
        _atomic_write_utf8(path, full_src)
        return f"Saved script {clean!r} ({len(full_src.splitlines())} lines) -> {path}"

    def read_script(self, name: str) -> str:
        path = self._script_path(name)
        if not path.is_file():
            raise FileNotFoundError(f"Saved script {name!r} does not exist.")
        return path.read_text(encoding="utf-8")

    def list_scripts(self) -> list[dict[str, Any]]:
        if not self.scripts_dir.exists():
            return []
        items: list[dict[str, Any]] = []
        for p in sorted(self.scripts_dir.glob("*.py")):
            desc = ""
            try:
                first_line = p.read_text(encoding="utf-8", errors="replace").splitlines()[0]
                if first_line.startswith("# desc:"):
                    desc = first_line[7:].strip()
            except Exception:
                pass
            st = p.stat()
            items.append(
                {
                    "name": p.stem,
                    "desc": desc,
                    "size_bytes": st.st_size,
                    "mtime": round(st.st_mtime, 3),
                }
            )
        return items

    def del_script(self, name: str) -> bool:
        path = self._script_path(name)
        if path.is_file():
            path.unlink()
            return True
        return False

    def run_script(self, name: str, **kwargs: Any) -> Any:
        clean = self._validate_name(name)
        path = self._script_path(clean)
        if not path.is_file():
            raise FileNotFoundError(f"Saved script {clean!r} does not exist.")
        src = path.read_text(encoding="utf-8")
        tree = ast.parse(src, filename=str(path), mode="exec")
        last_expr: ast.Expression | None = None
        if tree.body and isinstance(tree.body[-1], ast.Expr):
            expr_node = tree.body.pop()
            assert isinstance(expr_node, ast.Expr)
            last_expr = ast.Expression(body=expr_node.value)
            ast.fix_missing_locations(last_expr)

        ns = self._get_namespace()
        prev_kwargs = ns.get("SCRIPT_KWARGS", None)
        had_kwargs = "SCRIPT_KWARGS" in ns
        saved_keys: dict[str, tuple[bool, Any]] = {}
        ns["SCRIPT_KWARGS"] = dict(kwargs)
        for k, v in kwargs.items():
            saved_keys[k] = (k in ns, ns.get(k))
            ns[k] = v

        try:
            if tree.body:
                exec(compile(tree, str(path), "exec"), ns, ns)
            if last_expr is not None:
                return eval(compile(last_expr, str(path), "eval"), ns, ns)
            return ns.get("RESULT")
        finally:
            if had_kwargs:
                ns["SCRIPT_KWARGS"] = prev_kwargs
            else:
                ns.pop("SCRIPT_KWARGS", None)
            for k, (existed, old_val) in saved_keys.items():
                if existed:
                    ns[k] = old_val
                else:
                    ns.pop(k, None)


class PtcToolsNamespace:
    """Structured `tools.*` facade matching MiniMax-style PTC ergonomics."""

    def __init__(
        self,
        store: PtcStore,
        scripts: PtcScriptLibrary,
        extra: dict[str, Any] | None = None,
    ) -> None:
        self.tree = ptc_tree
        self.find = ptc_find
        self.grep = ptc_grep
        self.outline = ptc_outline
        self.read = ptc_read
        self.batch_read = ptc_batch_read
        self.parallel = ptc_parallel
        self.edit = ptc_edit
        self.write = ptc_write
        self.digest = digest_output
        self.store = store.store
        self.load = store.load
        self.store_keys = store.keys
        self.store_del = store.delete
        self.store_clear = store.clear
        self.save_script = scripts.save_script
        self.run_script = scripts.run_script
        self.list_scripts = scripts.list_scripts
        self.read_script = scripts.read_script
        self.del_script = scripts.del_script
        if extra:
            for k, v in extra.items():
                setattr(self, k, v)

    def __repr__(self) -> str:
        names = sorted(k for k in vars(self) if not k.startswith("_"))
        return f"<gw_repl.ptc.tools: {', '.join(names)}>"


def build_ptc_helpers(
    root_dir: Path,
    session_name: str,
    get_namespace: Callable[[], dict[str, Any]],
    extra_tools: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the full dictionary of PTC helpers + `tools` facade for ReplKernel injection."""
    ptc_store = PtcStore(root_dir=root_dir, session_name=session_name)
    ptc_scripts = PtcScriptLibrary(root_dir=root_dir, get_namespace=get_namespace)
    tools_ns = PtcToolsNamespace(store=ptc_store, scripts=ptc_scripts, extra=extra_tools)
    return {
        "tools": tools_ns,
        "tree": ptc_tree,
        "find": ptc_find,
        "grep": ptc_grep,
        "outline": ptc_outline,
        "read": ptc_read,
        "batch_read": ptc_batch_read,
        "parallel": ptc_parallel,
        "edit": ptc_edit,
        "write": ptc_write,
        "digest": digest_output,
        "store": ptc_store.store,
        "load": ptc_store.load,
        "store_keys": ptc_store.keys,
        "store_del": ptc_store.delete,
        "store_clear": ptc_store.clear,
        "save_script": ptc_scripts.save_script,
        "run_script": ptc_scripts.run_script,
        "list_scripts": ptc_scripts.list_scripts,
        "read_script": ptc_scripts.read_script,
        "del_script": ptc_scripts.del_script,
    }
