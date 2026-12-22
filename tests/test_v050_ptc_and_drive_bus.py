from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from gw_repl.config import ReplConfig, detect_real_python, generate_high_entropy_token
from gw_repl.drive_bus import (
    DriveBusManager,
    compact_drive_response,
    parse_request_id,
)
from gw_repl.kernel import ReplKernel
from gw_repl.log_viewer import format_tunnel_banner
from gw_repl.ptc import (
    digest_output,
    ptc_batch_read,
    ptc_edit,
    ptc_find,
    ptc_grep,
    ptc_outline,
    ptc_parallel,
    ptc_read,
    ptc_tree,
    ptc_write,
)
from gw_repl.supervisor import ReplSupervisor


# ---------------------------------------------------------------------------
# 1. MiniMax-style PTC Primitives, ptcStore, ptcScripts & Output Digestion
# ---------------------------------------------------------------------------


def test_ptc_tree_find_grep_outline_read_edit_write(tmp_path: Path) -> None:
    proj = tmp_path / "sample_repo"
    (proj / "src").mkdir(parents=True)
    (proj / "__pycache__").mkdir()
    (proj / "__pycache__" / "junk.pyc").write_bytes(b"\x00\x01junk")

    py_file = proj / "src" / "app.py"
    ptc_write(
        py_file,
        "class Service:\n"
        "    def greet(self, name: str) -> str:\n"
        "        return f'hello {name}'\n\n"
        "async def run_job(x: int) -> int:\n"
        "    return x * 2\n",
    )
    md_file = proj / "README.md"
    ptc_write(md_file, "# Demo\n\n## Usage\nRun app.py\n")

    # tree skips __pycache__
    t_str = ptc_tree(proj, max_depth=3)
    assert "src/" in t_str
    assert "app.py" in t_str
    assert "__pycache__" not in t_str

    # find matches *.py and skips ignored dirs
    found = ptc_find("*.py", proj)
    assert found == [str(Path("src") / "app.py")]

    # grep finds matches with context (forces pure-python path when context > 0)
    matches = ptc_grep(r"def greet", proj, glob="*.py", context=1)
    assert len(matches) == 1
    assert matches[0].line == 2
    assert "class Service:" in matches[0].context_before[0]

    # outline extracts AST classes/functions with line ranges & Markdown headings
    py_outline = ptc_outline(py_file)
    assert "class Service  [L1-L3]" in py_outline
    assert "def greet(self, name)  [L2-L3]" in py_outline
    assert "async def run_job(x)  [L5-L6]" in py_outline
    md_outline = ptc_outline(md_file)
    assert "L1: # Demo" in md_outline
    assert "L3: ## Usage" in md_outline

    # read bounded span with pagination hint
    r = ptc_read(py_file, start=1, end=3)
    assert r.total_lines == 6
    assert r.truncated is True
    assert "1: class Service:" in str(r)
    assert "3 more lines" in str(r)

    # edit unique match + dry_run + multi-match guard
    dry = ptc_edit(py_file, "hello {name}", "hi {name}", dry_run=True)
    assert dry.dry_run is True
    assert "-        return f'hello {name}'" in dry.diff
    assert "hello {name}" in py_file.read_text(encoding="utf-8")

    applied = ptc_edit(py_file, "hello {name}", "hi {name}")
    assert applied.replacements == 1
    assert "hi {name}" in py_file.read_text(encoding="utf-8")

    with pytest.raises(ValueError, match="matched 2 times"):
        ptc_edit(py_file, "return", "RET")

    all_rep = ptc_edit(py_file, "return", "return  # ok", replace_all=True)
    assert all_rep.replacements == 2


def test_ptc_parallel_and_batch_read(tmp_path: Path) -> None:
    # parallel preserves order and supports return_exceptions=True
    nums = list(range(12))
    sq = ptc_parallel(lambda n: n * n, nums, max_workers=4)
    assert sq == [n * n for n in nums]

    def _maybe_fail(x: int) -> int:
        if x == 3:
            raise ValueError("boom")
        return x + 1

    mixed = ptc_parallel(_maybe_fail, [1, 2, 3, 4], max_workers=3, return_exceptions=True)
    assert mixed[0] == 2 and mixed[1] == 3 and isinstance(mixed[2], ValueError) and mixed[3] == 5

    # batch_read reads concurrently, captures missing file errors, and enforces max_total_chars
    for i in range(4):
        ptc_write(tmp_path / f"f{i}.txt", "\n".join(f"f{i}-line-{j}" for j in range(25)) + "\n")
    res = ptc_batch_read(
        ["f0.txt", "f1.txt", "missing.txt", "f2.txt", "f3.txt"],
        base_dir=tmp_path,
        max_lines=10,
        max_workers=4,
        max_total_chars=650,
    )
    assert len(res) == 4
    assert "missing.txt" in res.errors
    assert res.truncated is True
    rendered = str(res)
    assert "f0-line-0" in rendered
    assert "omitted by max_total_chars" in rendered
    assert "=== READ ERRORS ===" in rendered

    # ReplKernel exposes both top-level and tools.* facades cleanly
    k = ReplKernel(root_dir=tmp_path, session_name="par_test")
    out = k.execute(
        "assert hasattr(tools, 'batch_read') and hasattr(tools, 'parallel')\n"
        "r = batch_read(find('*.txt', r'" + str(tmp_path) + "'), base_dir=r'" + str(tmp_path) + "', max_lines=5)\n"
        "(len(r), parallel(lambda x: x * 3, [1, 2, 3]))\n",
        task_id="t_par",
    )
    assert out.ok is True
    assert out.result_repr == "(4, [3, 6, 9])"


def test_digest_output_line_aware_head_and_tail() -> None:
    lines = [f"line-{i:04d} payload" for i in range(400)]
    big = "\n".join(lines)
    digested, was_cut = digest_output(big, max_chars=800, full_log_path="E:\\gw-repl\\logs\\t1.full.log")
    assert was_cut is True
    assert "line-0000 payload" in digested
    assert "line-0399 payload" in digested
    assert "TRUNCATED" in digested
    assert "lines /" in digested
    assert "read(r'E:\\gw-repl\\logs\\t1.full.log'" in digested


def test_kernel_ptc_store_scripts_and_clean_namespace(tmp_path: Path) -> None:
    kernel = ReplKernel(root_dir=tmp_path, max_inline_output_chars=1200, session_name="ptc_test")

    # Builtin PTC helpers should NOT pollute namespace_summary()
    assert kernel.namespace_summary() == {}

    # Both top-level and tools.* facade work
    out1 = kernel.execute(
        "assert hasattr(tools, 'grep') and hasattr(tools, 'store') and hasattr(tools, 'run_script')\n"
        "msg = store('big_data', {'items': list(range(50))}, persist=True)\n"
        "user_x = 123\n"
        "msg\n",
        task_id="t_store",
    )
    assert out1.ok is True
    assert "Stored 'big_data'" in (out1.result_repr or "")
    assert kernel.namespace_summary() == {"_": "str", "msg": "str", "user_x": "int"}

    # Persisted store survives a brand new ReplKernel for the same session
    kernel2 = ReplKernel(root_dir=tmp_path, max_inline_output_chars=1200, session_name="ptc_test")
    out2 = kernel2.execute("len(load('big_data')['items'])", task_id="t_load")
    assert out2.ok is True
    assert out2.result_repr == "50"

    # Reusable scripts: save_script -> list_scripts -> run_script with kwargs -> del_script
    out3 = kernel2.execute(
        "save_script('calc_sum', 'total = sum(nums) * scale\\ntotal', desc='Weighted sum')\n"
        "res = run_script('calc_sum', nums=[2, 3, 5], scale=4)\n"
        "names = [s['name'] for s in list_scripts()]\n"
        "(res, names, del_script('calc_sum'))\n",
        task_id="t_scripts",
    )
    assert out3.ok is True
    assert out3.result_repr == "(40, ['calc_sum'], True)"

    # Large stdout triggers line-aware head+tail digestion + full log file
    out4 = kernel2.execute(
        "for i in range(300):\n    print(f'row-{i:03d}-abcdefghij')\n",
        task_id="t_big",
    )
    assert out4.ok is True
    assert out4.truncated is True
    assert out4.full_log_path and Path(out4.full_log_path).exists()
    assert "row-000-abcdefghij" in out4.stdout
    assert "row-299-abcdefghij" in out4.stdout
    assert "TRUNCATED" in out4.stdout


# ---------------------------------------------------------------------------
# 2. Zero-Popup 1P Google Drive API Message Bus (Offline Mocked REST Client)
# ---------------------------------------------------------------------------


class FakeDriveClient:
    """In-memory mock of DriveBusClientProtocol for fast offline unit/integration tests."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._seq = 0
        self.folders: dict[str, str] = {}
        self.files: dict[str, dict[str, Any]] = {}  # file_id -> {id, name, folder_id, payload, trashed}

    def _next_id(self, prefix: str) -> str:
        with self._lock:
            self._seq += 1
            return f"{prefix}_{self._seq}"

    def ensure_bus_folder(self, folder_name: str) -> str:
        with self._lock:
            if folder_name not in self.folders:
                self.folders[folder_name] = f"folder_{len(self.folders) + 1}"
            return self.folders[folder_name]

    def put_request(self, folder_id: str, task_id: str, payload: dict[str, Any] | str) -> str:
        fid = self._next_id("req")
        with self._lock:
            self.files[fid] = {
                "id": fid,
                "name": f"req_{task_id}.json",
                "folder_id": folder_id,
                "payload": payload,
                "trashed": False,
            }
        return fid

    def list_pending_requests(self, folder_id: str) -> list[dict[str, Any]]:
        with self._lock:
            return [
                {"id": f["id"], "name": f["name"]}
                for f in self.files.values()
                if f["folder_id"] == folder_id
                and not f["trashed"]
                and parse_request_id(f["name"]) is not None
            ]

    def download_json(self, file_id: str) -> dict[str, Any]:
        with self._lock:
            payload = self.files[file_id]["payload"]
        if isinstance(payload, str):
            return json.loads(payload)
        return dict(payload)

    def upload_json(
        self,
        folder_id: str,
        filename: str,
        payload: dict[str, Any],
        existing_file_id: str | None = None,
    ) -> str:
        with self._lock:
            if existing_file_id and existing_file_id in self.files:
                self.files[existing_file_id]["payload"] = dict(payload)
                return existing_file_id
        fid = self._next_id("file")
        with self._lock:
            self.files[fid] = {
                "id": fid,
                "name": filename,
                "folder_id": folder_id,
                "payload": dict(payload),
                "trashed": False,
            }
        return fid

    def find_files_by_name(self, folder_id: str, filename: str) -> list[dict[str, Any]]:
        with self._lock:
            return [
                {"id": f["id"], "name": f["name"]}
                for f in reversed(list(self.files.values()))
                if f["folder_id"] == folder_id and f["name"] == filename and not f["trashed"]
            ]

    def trash_file(self, file_id: str) -> None:
        with self._lock:
            if file_id in self.files:
                self.files[file_id]["trashed"] = True

    def find_response(self, task_id: str) -> dict[str, Any] | None:
        target = f"res_{task_id}.json"
        with self._lock:
            for f in self.files.values():
                if f["name"] == target and not f["trashed"]:
                    return dict(f["payload"])
        return None

    def find_heartbeat(self) -> dict[str, Any] | None:
        with self._lock:
            for f in self.files.values():
                if f["name"] == "heartbeat.json" and not f["trashed"]:
                    return dict(f["payload"])
        return None


def _wait_for_response(client: FakeDriveClient, task_id: str, timeout: float = 10.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        res = client.find_response(task_id)
        if res is not None:
            return res
        time.sleep(0.03)
    raise AssertionError(f"Timed out waiting for Drive Bus response res_{task_id}.json")


def test_drive_bus_helpers_and_compaction() -> None:
    assert parse_request_id("req_20261222_001.json") == "20261222_001"
    assert parse_request_id("res_20261222_001.json") is None
    assert parse_request_id("heartbeat.json") is None
    assert parse_request_id("req_.json") is None

    big_payload = {
        "ok": True,
        "completed_tasks": {
            "t1": {
                "stdout": "\n".join(f"line {i}" for i in range(3000)),
                "raw_output": "x" * 100_000,
            }
        },
    }
    compacted = compact_drive_response(big_payload, max_bytes=32_000)
    assert "TRUNCATED" in compacted["completed_tasks"]["t1"]["raw_output"]


def test_drive_bus_end_to_end_exec_ptc_and_path_fence(tmp_path: Path) -> None:
    allowed_dir = tmp_path / "workspace"
    allowed_dir.mkdir()
    outside_file = tmp_path / "secret_outside.txt"
    outside_file.write_text("TOP_SECRET", encoding="utf-8")

    cfg = ReplConfig(
        root_dir=allowed_dir,
        python_exe=detect_real_python(),
        rpc_enabled=False,
        rpc_token=generate_high_entropy_token(),
        allowed_roots=[str(allowed_dir)],
        drive_bus_enabled=False,
        drive_bus_poll_active_sec=0.1,
        drive_bus_poll_idle_sec=0.2,
    )
    sup = ReplSupervisor(cfg)
    fake_drive = FakeDriveClient()
    sup.drive_bus = DriveBusManager(sup, client_factory=lambda: fake_drive)
    sup.write_state(force=True)

    try:
        # First poll creates bus folder + heartbeat.json
        assert sup.drive_bus.poll_once() == 0
        folder_id = fake_drive.ensure_bus_folder(".gw-repl-bus")
        hb = fake_drive.find_heartbeat()
        assert hb is not None
        assert hb["workspace_root"] == str(allowed_dir.resolve())

        # 1. Status request over Drive Bus
        req_status_id = fake_drive.put_request(folder_id, "s1", {"op": "status"})
        assert sup.drive_bus.poll_once() == 1
        res_status = _wait_for_response(fake_drive, "s1")
        assert res_status["status_code"] == 200
        assert res_status["ok"] is True
        assert fake_drive.files[req_status_id]["trashed"] is True

        # 2. Multi-session parallel PTC exec over Drive Bus
        fake_drive.put_request(
            folder_id,
            "ptc_batch",
            {
                "op": "exec",
                "tasks": [
                    {
                        "session": "alpha",
                        "code": "store('k', [10, 20, 30]); sum(load('k'))",
                    },
                    {
                        "session": "beta",
                        "code": "write('hello_bus.txt', 'from-drive-bus\\n'); read('hello_bus.txt').total_lines",
                    },
                ],
                "wait": True,
                "wait_mode": "all",
                "wait_timeout_sec": 20,
            },
        )
        assert sup.drive_bus.poll_once() == 1
        res_exec = _wait_for_response(fake_drive, "ptc_batch", timeout=15.0)
        assert res_exec["status_code"] == 200
        assert res_exec["ok"] is True
        results = list(res_exec["completed_tasks"].values())
        assert sorted(r["result"] for r in results) == ["1", "60"]

        # 3. Path fence blocks fs_read outside allowed_roots with 403
        fake_drive.put_request(
            folder_id,
            "fence_test",
            {"op": "fs_read", "path": str(outside_file)},
        )
        assert sup.drive_bus.poll_once() == 1
        res_fence = _wait_for_response(fake_drive, "fence_test")
        assert res_fence["status_code"] == 403
        assert res_fence["error"] == "path_outside_allowed_roots"

        # 4. Malformed JSON request returns clean 400 without crashing daemon
        fake_drive.put_request(folder_id, "bad_json", "{not valid json")
        assert sup.drive_bus.poll_once() == 1
        res_bad = _wait_for_response(fake_drive, "bad_json")
        assert res_bad["status_code"] == 400
        assert res_bad["error"] == "invalid_request_json"

        # 5. Banner formats Drive Bus state cleanly
        snap = sup.drive_bus.snapshot()
        assert snap["state"] == "online"
        assert snap["processed_count"] == 4
        _, _, detail, _ = format_tunnel_banner({"tunnel": {"state": "off"}, "rpc": {}, "drive_bus": snap})
        assert "DriveBus: online (#4)" in detail
    finally:
        sup.drive_bus.shutdown()
        sup.stop_all_sessions(kill_jobs=True)
def test_drive_bus_deduplicates_heartbeat_and_responses(tmp_path: Path) -> None:
    """Verify DriveBusManager collapses duplicate heartbeat.json and res_<id>.json files in place."""
    fake = FakeDriveClient()
    folder_id = fake.ensure_bus_folder(".gw-repl-bus")

    hb1 = fake.upload_json(folder_id, "heartbeat.json", {"version": "old-1"})
    hb2 = fake.upload_json(folder_id, "heartbeat.json", {"version": "old-2"})
    hb3 = fake.upload_json(folder_id, "heartbeat.json", {"version": "old-3"})
    res_old1 = fake.upload_json(folder_id, "res_dup_case.json", {"stale": 1})
    res_old2 = fake.upload_json(folder_id, "res_dup_case.json", {"stale": 2})

    req_fid = fake.put_request(
        folder_id,
        "dup_case",
        {"op": "exec", "session": "dedup", "code": "print('dedup_ok')"},
    )

    import sys
    cfg = ReplConfig(root_dir=tmp_path, python_exe=sys.executable, rpc_enabled=False, tunnel_enabled=False, drive_bus_enabled=False)
    sup = ReplSupervisor(cfg)
    try:
        bus = DriveBusManager(sup, client_factory=lambda: fake)
        dispatched = bus.poll_once()
        assert dispatched == 1

        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            snap = bus.snapshot()
            if snap["processed_count"] >= 1 and snap["in_flight"] == 0:
                break
            time.sleep(0.05)

        bus2 = DriveBusManager(sup, client_factory=lambda: fake)
        bus2.poll_once()

        live_hbs = fake.find_files_by_name(folder_id, "heartbeat.json")
        assert len(live_hbs) == 1
        assert live_hbs[0]["id"] in (hb1, hb2, hb3)

        live_res = fake.find_files_by_name(folder_id, "res_dup_case.json")
        assert len(live_res) == 1
        assert live_res[0]["id"] in (res_old1, res_old2)
        payload = fake.download_json(live_res[0]["id"])
        assert payload["ok"] is True
        assert payload["request_id"] == "dup_case"
        assert payload["request_file_id"] == req_fid
        assert fake.files[req_fid]["trashed"] is True
    finally:
        sup.stop_all_sessions() if hasattr(sup, "stop_all_sessions") else sup._stop_all_sessions() if hasattr(sup, "_stop_all_sessions") else sup.request_stop()


def test_drive_rest_client_deduplicates_bus_folders(tmp_path: Path) -> None:
    """Verify DriveRestClient keeps one canonical .gw-repl-bus folder, migrates pending reqs, and trashes duplicates."""
    from gw_repl.drive_bus import DriveRestClient

    cred_path = tmp_path / "drive_bus.local.json"
    cred_path.write_text(
        json.dumps({"client_id": "cid", "client_secret": "csec", "refresh_token": "rtok"}),
        encoding="utf-8",
    )
    client = DriveRestClient(cred_path=cred_path)

    calls: list[tuple[str, str]] = []

    def fake_request_raw(url: str, method: str = "GET", body: bytes | None = None, content_type: str | None = None) -> bytes:
        calls.append((method, url))
        if method == "GET" and "application%2Fvnd.google-apps.folder" in url:
            return json.dumps(
                {
                    "files": [
                        {"id": "folder_canonical", "name": ".gw-repl-bus", "createdTime": "2026-12-20T00:00:00Z"},
                        {"id": "folder_dup", "name": ".gw-repl-bus", "createdTime": "2026-12-21T00:00:00Z"},
                    ]
                }
            ).encode("utf-8")
        if method == "GET" and "folder_dup" in url:
            return json.dumps(
                {"files": [{"id": "req_stray_1", "name": "req_stray_task.json"}]}
            ).encode("utf-8")
        if method == "PATCH":
            return json.dumps({"id": "ok"}).encode("utf-8")
        return b"{}"

    client._request_raw = fake_request_raw  # type: ignore[method-assign]
    chosen = client.ensure_bus_folder(".gw-repl-bus")
    assert chosen == "folder_canonical"

    assert any(m == "PATCH" and "req_stray_1" in u and "addParents=folder_canonical" in u for m, u in calls)
    assert any(m == "PATCH" and "/files/folder_dup" in u for m, u in calls)
    saved = json.loads(cred_path.read_text(encoding="utf-8"))
    assert saved["bus_folder_id"] == "folder_canonical"
