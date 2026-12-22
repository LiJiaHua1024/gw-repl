from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Protocol

from gw_repl import __version__
from gw_repl.ptc import digest_output

if TYPE_CHECKING:
    from gw_repl.supervisor import ReplSupervisor

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
DRIVE_API_BASE = "https://www.googleapis.com/drive/v3"
DRIVE_UPLOAD_BASE = "https://www.googleapis.com/upload/drive/v3"
DRIVE_FULL_SCOPE = "https://www.googleapis.com/auth/drive"

DEFAULT_BUS_FOLDER_NAME = ".gw-repl-bus"
DEFAULT_POLL_ACTIVE_SEC = 0.4
DEFAULT_POLL_IDLE_SEC = 1.5
DEFAULT_ACTIVE_BURST_SEC = 15.0
DEFAULT_HEARTBEAT_SEC = 30.0
DEFAULT_CLEANUP_INTERVAL_SEC = 1800.0
DEFAULT_RESPONSE_TTL_SEC = 86400.0
MAX_DRIVE_RESPONSE_BYTES = 512 * 1024


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    for attempt in range(5):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if attempt == 4:
                tmp.unlink(missing_ok=True)
                raise
            time.sleep(0.02 * (attempt + 1))


def load_drive_bus_local_config(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def is_drive_bus_configured(data: dict[str, Any]) -> bool:
    return bool(
        str(data.get("client_id", "")).strip()
        and str(data.get("refresh_token", "")).strip()
    )


def parse_request_id(filename: str) -> str | None:
    """Extract <task_id> from 'req_<task_id>.json', returning None for non-request files."""
    name = filename.strip()
    if not (name.startswith("req_") and name.endswith(".json")):
        return None
    req_id = name[4:-5].strip()
    return req_id if req_id else None


def compact_drive_response(payload: dict[str, Any], max_bytes: int = MAX_DRIVE_RESPONSE_BYTES) -> dict[str, Any]:
    """Ensure a Drive Bus JSON response stays bounded for fast 1P Drive reads."""
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    if len(raw) <= max_bytes:
        return payload

    slim = json.loads(raw.decode("utf-8"))
    per_field_budget = max(8_000, max_bytes // 4)
    completed = slim.get("completed_tasks")
    if isinstance(completed, dict):
        for entry in completed.values():
            if not isinstance(entry, dict):
                continue
            for key in ("raw_output", "stdout", "stderr", "result", "traceback"):
                val = entry.get(key)
                if isinstance(val, str) and len(val) > per_field_budget:
                    entry[key], _ = digest_output(val, max_chars=per_field_budget)
    if isinstance(slim.get("content"), str) and len(slim["content"]) > per_field_budget:
        slim["content"], _ = digest_output(slim["content"], max_chars=per_field_budget)
        slim["drive_bus_truncated"] = True
    return slim


class DriveBusClientProtocol(Protocol):
    def ensure_bus_folder(self, folder_name: str) -> str: ...
    def list_pending_requests(self, folder_id: str) -> list[dict[str, Any]]: ...
    def download_json(self, file_id: str) -> dict[str, Any]: ...
    def upload_json(
        self,
        folder_id: str,
        filename: str,
        payload: dict[str, Any],
        existing_file_id: str | None = None,
    ) -> str: ...
    def trash_file(self, file_id: str) -> None: ...


class DriveRestClient:
    """Pure-stdlib Google Drive REST v3 client with OAuth2 auto-refresh and proxy support."""

    def __init__(
        self,
        cred_path: Path,
        proxy_url: str = "",
        timeout_sec: float = 20.0,
    ) -> None:
        self.cred_path = cred_path.resolve()
        self.proxy_url = proxy_url.strip()
        self.timeout_sec = timeout_sec
        self._token_lock = threading.Lock()
        self._creds: dict[str, Any] = load_drive_bus_local_config(self.cred_path)
        self._opener = self._build_opener()

    def _build_opener(self) -> urllib.request.OpenerDirector:
        if self.proxy_url:
            proxy = self.proxy_url
            if "://" not in proxy:
                proxy = f"http://{proxy}"
            return urllib.request.build_opener(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
        return urllib.request.build_opener()

    def reload_creds(self) -> dict[str, Any]:
        with self._token_lock:
            self._creds = load_drive_bus_local_config(self.cred_path)
            return dict(self._creds)

    def _save_creds_locked(self) -> None:
        _atomic_write_json(self.cred_path, self._creds)

    def ensure_access_token(self, force_refresh: bool = False) -> str:
        with self._token_lock:
            now = time.time()
            access_token = str(self._creds.get("access_token") or "").strip()
            expiry = float(self._creds.get("token_expiry_epoch") or 0.0)
            if not force_refresh and access_token and (expiry - now) > 60.0:
                return access_token

            client_id = str(self._creds.get("client_id") or "").strip()
            client_secret = str(self._creds.get("client_secret") or "").strip()
            refresh_token = str(self._creds.get("refresh_token") or "").strip()
            if not client_id or not refresh_token:
                raise RuntimeError("Drive Bus OAuth credentials incomplete; run 'gw-repl setup-drive-bus'.")

            form: dict[str, str] = {
                "client_id": client_id,
                "refresh_token": refresh_token,
                "grant_type": "refresh_token",
            }
            if client_secret:
                form["client_secret"] = client_secret

            body = urllib.parse.urlencode(form).encode("utf-8")
            req = urllib.request.Request(
                GOOGLE_TOKEN_URL,
                data=body,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                method="POST",
            )
            with self._opener.open(req, timeout=self.timeout_sec) as resp:
                data = json.loads(resp.read().decode("utf-8"))

            new_token = str(data.get("access_token") or "").strip()
            if not new_token:
                raise RuntimeError(f"OAuth token refresh returned no access_token: {data}")
            expires_in = float(data.get("expires_in") or 3600.0)
            self._creds["access_token"] = new_token
            self._creds["token_expiry_epoch"] = round(now + expires_in, 1)
            self._save_creds_locked()
            return new_token

    def _request_raw(
        self,
        url: str,
        method: str = "GET",
        body: bytes | None = None,
        content_type: str | None = None,
        retry_auth: bool = True,
    ) -> bytes:
        token = self.ensure_access_token()
        headers: dict[str, str] = {"Authorization": f"Bearer {token}"}
        if content_type:
            headers["Content-Type"] = content_type
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with self._opener.open(req, timeout=self.timeout_sec) as resp:
                return resp.read()
        except urllib.error.HTTPError as exc:
            if exc.code == 401 and retry_auth:
                self.ensure_access_token(force_refresh=True)
                return self._request_raw(url, method=method, body=body, content_type=content_type, retry_auth=False)
            detail = exc.read().decode("utf-8", errors="replace")[:400]
            raise RuntimeError(f"Drive API HTTP {exc.code} on {method} {url}: {detail}") from exc

    def ensure_bus_folder(self, folder_name: str = DEFAULT_BUS_FOLDER_NAME) -> str:
        with self._token_lock:
            cached = str(self._creds.get("bus_folder_id") or "").strip()

        escaped = folder_name.replace("'", "\\'")
        q = (
            f"name = '{escaped}' and mimeType = 'application/vnd.google-apps.folder' "
            "and trashed = false and 'me' in owners"
        )
        qs = urllib.parse.urlencode(
            {
                "q": q,
                "orderBy": "createdTime asc",
                "fields": "files(id,name,createdTime)",
                "pageSize": 50,
            }
        )
        raw = self._request_raw(f"{DRIVE_API_BASE}/files?{qs}")
        files = json.loads(raw.decode("utf-8")).get("files") or []

        if files:
            file_ids = [str(f["id"]) for f in files if f.get("id")]
            folder_id = cached if cached and cached in file_ids else file_ids[0]
            # Deduplicate any extra identically named bus folders so Drive never splits traffic
            for dup_id in file_ids:
                if dup_id == folder_id:
                    continue
                try:
                    for pending in self.list_pending_requests(dup_id):
                        pid = str(pending.get("id") or "").strip()
                        if not pid:
                            continue
                        move_qs = urllib.parse.urlencode(
                            {"addParents": folder_id, "removeParents": dup_id, "fields": "id"}
                        )
                        self._request_raw(
                            f"{DRIVE_API_BASE}/files/{urllib.parse.quote(pid)}?{move_qs}",
                            method="PATCH",
                            body=b"{}",
                            content_type="application/json; charset=utf-8",
                        )
                except Exception:
                    pass
                try:
                    self.trash_file(dup_id)
                except Exception:
                    pass
        else:
            meta_body = json.dumps(
                {"name": folder_name, "mimeType": "application/vnd.google-apps.folder"}
            ).encode("utf-8")
            created = json.loads(
                self._request_raw(
                    f"{DRIVE_API_BASE}/files?fields=id",
                    method="POST",
                    body=meta_body,
                    content_type="application/json; charset=utf-8",
                ).decode("utf-8")
            )
            folder_id = str(created["id"])

        with self._token_lock:
            self._creds["bus_folder_name"] = folder_name
            self._creds["bus_folder_id"] = folder_id
            self._save_creds_locked()
        return folder_id

    def find_files_by_name(self, folder_id: str, filename: str) -> list[dict[str, Any]]:
        escaped = filename.replace("'", "\\'")
        q = f"'{folder_id}' in parents and name = '{escaped}' and trashed = false"
        qs = urllib.parse.urlencode(
            {
                "q": q,
                "orderBy": "modifiedTime desc",
                "fields": "files(id,name,createdTime,modifiedTime)",
                "pageSize": 50,
            }
        )
        raw = self._request_raw(f"{DRIVE_API_BASE}/files?{qs}")
        return list(json.loads(raw.decode("utf-8")).get("files") or [])

    def cleanup_stale_responses(
        self,
        folder_id: str,
        max_age_sec: float = DEFAULT_RESPONSE_TTL_SEC,
    ) -> int:
        cutoff = datetime.fromtimestamp(time.time() - max_age_sec, tz=timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        q = (
            f"'{folder_id}' in parents and name contains 'res_' "
            f"and modifiedTime < '{cutoff}' and trashed = false"
        )
        qs = urllib.parse.urlencode({"q": q, "fields": "files(id,name)", "pageSize": 100})
        raw = self._request_raw(f"{DRIVE_API_BASE}/files?{qs}")
        files = json.loads(raw.decode("utf-8")).get("files") or []
        trashed = 0
        for item in files:
            name = str(item.get("name") or "")
            fid = str(item.get("id") or "")
            if not (name.startswith("res_") and name.endswith(".json") and fid):
                continue
            try:
                self.trash_file(fid)
                trashed += 1
            except Exception:
                pass
        return trashed

    def list_pending_requests(self, folder_id: str) -> list[dict[str, Any]]:
        q = f"'{folder_id}' in parents and name contains 'req_' and trashed = false"
        qs = urllib.parse.urlencode(
            {
                "q": q,
                "orderBy": "createdTime asc",
                "fields": "files(id,name,createdTime,modifiedTime)",
                "pageSize": 50,
            }
        )
        raw = self._request_raw(f"{DRIVE_API_BASE}/files?{qs}")
        files = json.loads(raw.decode("utf-8")).get("files") or []
        return [f for f in files if parse_request_id(str(f.get("name") or "")) is not None]

    def download_json(self, file_id: str) -> dict[str, Any]:
        raw = self._request_raw(f"{DRIVE_API_BASE}/files/{urllib.parse.quote(file_id)}?alt=media")
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("Drive Bus request JSON must be an object.")
        return data

    def upload_json(
        self,
        folder_id: str,
        filename: str,
        payload: dict[str, Any],
        existing_file_id: str | None = None,
    ) -> str:
        json_bytes = (json.dumps(payload, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
        if existing_file_id:
            url = f"{DRIVE_UPLOAD_BASE}/files/{urllib.parse.quote(existing_file_id)}?uploadType=media&fields=id"
            raw = self._request_raw(
                url,
                method="PATCH",
                body=json_bytes,
                content_type="application/json; charset=utf-8",
            )
            return str(json.loads(raw.decode("utf-8")).get("id") or existing_file_id)

        boundary = f"gwrepl_{secrets.token_hex(12)}"
        meta_bytes = json.dumps(
            {
                "name": filename,
                "parents": [folder_id],
                "mimeType": "application/json",
            },
            ensure_ascii=False,
        ).encode("utf-8")
        multipart = (
            f"--{boundary}\r\n"
            "Content-Type: application/json; charset=UTF-8\r\n\r\n"
        ).encode("utf-8") + meta_bytes + (
            f"\r\n--{boundary}\r\n"
            "Content-Type: application/json; charset=UTF-8\r\n\r\n"
        ).encode("utf-8") + json_bytes + f"\r\n--{boundary}--\r\n".encode("utf-8")

        url = f"{DRIVE_UPLOAD_BASE}/files?uploadType=multipart&fields=id"
        raw = self._request_raw(
            url,
            method="POST",
            body=multipart,
            content_type=f"multipart/related; boundary={boundary}",
        )
        return str(json.loads(raw.decode("utf-8"))["id"])

    def trash_file(self, file_id: str) -> None:
        body = json.dumps({"trashed": True}).encode("utf-8")
        self._request_raw(
            f"{DRIVE_API_BASE}/files/{urllib.parse.quote(file_id)}",
            method="PATCH",
            body=body,
            content_type="application/json; charset=utf-8",
        )


class DriveBusManager:
    """Zero-popup 1P Google Drive API message bus daemon coupled to ReplSupervisor."""

    def __init__(
        self,
        supervisor: ReplSupervisor,
        client_factory: Callable[[], DriveBusClientProtocol] | None = None,
        on_change: Callable[[], None] | None = None,
    ) -> None:
        self.supervisor = supervisor
        self.config = supervisor.config
        self._client_factory = client_factory
        self._on_change = on_change

        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._wanted = False
        self._thread: threading.Thread | None = None
        self._client: DriveBusClientProtocol | None = None

        self._state = "off"
        self._bus_folder_id: str = ""
        self._heartbeat_file_id: str = ""
        self._last_heartbeat_mono: float = 0.0
        self._last_cleanup_mono: float = 0.0
        self._last_activity_mono: float = 0.0
        self._last_poll_at: str | None = None
        self._last_error: str | None = None
        self._processed_count: int = 0
        self._error_count: int = 0
        self._in_flight: set[str] = set()
        self._done_file_ids: set[str] = set()

    def is_wanted(self) -> bool:
        with self._lock:
            return self._wanted

    def _emit_change(self) -> None:
        if self._on_change:
            try:
                self._on_change()
            except Exception:
                pass

    def _set_state(self, state: str, error: str | None = None) -> None:
        changed = False
        with self._lock:
            if self._state != state or self._last_error != error:
                self._state = state
                self._last_error = error
                changed = True
        if changed:
            self._emit_change()

    def _get_client(self) -> DriveBusClientProtocol:
        if self._client is not None:
            return self._client
        if self._client_factory is not None:
            self._client = self._client_factory()
            return self._client
        self._client = DriveRestClient(
            cred_path=self.config.drive_bus_local_path,
            proxy_url=self.config.proxy_url,
        )
        return self._client

    def start(self) -> None:
        with self._lock:
            if self._wanted and self._thread is not None and self._thread.is_alive():
                return
            self._wanted = True
            self._stop_event.clear()
            self._state = "starting"
            self._last_error = None
            self._thread = threading.Thread(
                target=self._run_loop,
                name="gw-repl-drive-bus",
                daemon=True,
            )
            self._thread.start()
        self._emit_change()

    def stop(self) -> None:
        with self._lock:
            self._wanted = False
            self._stop_event.set()
            t = self._thread
        if t is not None and t.is_alive():
            t.join(timeout=3.0)
        with self._lock:
            self._thread = None
            self._state = "off"
        self._emit_change()

    def shutdown(self) -> None:
        self.stop()

    def snapshot(self) -> dict[str, Any]:
        local_cfg = load_drive_bus_local_config(self.config.drive_bus_local_path)
        with self._lock:
            return {
                "enabled": self._wanted,
                "configured": is_drive_bus_configured(local_cfg) or self._client_factory is not None,
                "state": self._state,
                "bus_folder_name": self.config.drive_bus_folder_name,
                "bus_folder_id": self._bus_folder_id or str(local_cfg.get("bus_folder_id") or ""),
                "poll_active_sec": self.config.drive_bus_poll_active_sec,
                "poll_idle_sec": self.config.drive_bus_poll_idle_sec,
                "processed_count": self._processed_count,
                "error_count": self._error_count,
                "in_flight": len(self._in_flight),
                "last_poll_at": self._last_poll_at,
                "last_error": self._last_error,
            }

    def _upsert_unique_json(
        self,
        client: DriveBusClientProtocol,
        folder_id: str,
        filename: str,
        payload: dict[str, Any],
        cached_file_id: str | None = None,
    ) -> str:
        """Update an existing Drive file in place and trash any same-name duplicates."""
        finder = getattr(client, "find_files_by_name", None)
        matches: list[dict[str, Any]] = []
        target_id = cached_file_id
        if callable(finder):
            try:
                matches = list(finder(folder_id, filename) or [])
            except Exception:
                matches = []
            match_ids = [str(m.get("id") or "").strip() for m in matches if m.get("id")]
            if target_id and target_id not in match_ids:
                target_id = None
            if not target_id and match_ids:
                target_id = match_ids[0]

        try:
            new_id = client.upload_json(folder_id, filename, payload, existing_file_id=target_id)
        except Exception:
            if target_id:
                new_id = client.upload_json(folder_id, filename, payload, existing_file_id=None)
            else:
                raise

        for m in matches:
            dup_id = str(m.get("id") or "").strip()
            if dup_id and dup_id != new_id:
                try:
                    client.trash_file(dup_id)
                except Exception as exc:
                    self.supervisor._log(f"WARN [drive-bus] failed to trash duplicate {filename} ({dup_id}): {exc}")
        return new_id

    def _publish_heartbeat(self, client: DriveBusClientProtocol, folder_id: str, force: bool = False) -> None:
        now = time.monotonic()
        if not force and (now - self._last_heartbeat_mono) < self.config.drive_bus_heartbeat_sec:
            return
        sup_snap = self.supervisor.get_snapshot()
        hb_payload: dict[str, Any] = {
            "version": __version__,
            "status": sup_snap.get("status", "idle"),
            "updated_at": _now_iso(),
            "host": socket.gethostname(),
            "workspace_root": str(self.config.root_dir.resolve()),
            "allowed_roots": [str(p) for p in self.config.effective_allowed_roots],
            "sessions": sorted((sup_snap.get("sessions") or {}).keys()),
            "active_jobs": sum(1 for j in (sup_snap.get("jobs") or []) if j.get("status") == "running"),
        }
        hb_id = self._heartbeat_file_id or None
        new_id = self._upsert_unique_json(client, folder_id, "heartbeat.json", hb_payload, cached_file_id=hb_id)
        self._heartbeat_file_id = new_id
        self._last_heartbeat_mono = now

    def _handle_request_file(
        self,
        client: DriveBusClientProtocol,
        folder_id: str,
        file_id: str,
        filename: str,
        req_id: str,
    ) -> None:
        try:
            try:
                req_payload = client.download_json(file_id)
            except Exception as exc:
                status_code, resp_payload = 400, {
                    "ok": False,
                    "error": "invalid_request_json",
                    "detail": str(exc),
                }
            else:
                status_code, resp_payload = self.supervisor.rpc_server.dispatch_payload(req_payload)

            envelope: dict[str, Any] = {
                "request_id": req_id,
                "request_file_id": file_id,
                "status_code": status_code,
                "responded_at": _now_iso(),
                **resp_payload,
            }
            envelope = compact_drive_response(envelope)
            self._upsert_unique_json(client, folder_id, f"res_{req_id}.json", envelope, cached_file_id=None)

            try:
                client.trash_file(file_id)
            except Exception as exc:
                self.supervisor._log(f"WARN [drive-bus] failed to trash processed {filename}: {exc}")

            with self._lock:
                self._processed_count += 1
                self._last_activity_mono = time.monotonic()
                self._done_file_ids.add(file_id)
                if len(self._done_file_ids) > 2000:
                    self._done_file_ids.clear()
            self.supervisor._log(f"DRIVE-BUS {status_code} {req_id}")
        except Exception as exc:
            with self._lock:
                self._error_count += 1
                self._last_error = str(exc)
            self.supervisor._log(f"ERROR [drive-bus] handling {filename}: {exc}")
        finally:
            with self._lock:
                self._in_flight.discard(file_id)
            self._emit_change()

    def poll_once(self) -> int:
        """Run a single poll iteration (also directly callable in unit tests). Returns dispatched count."""
        client = self._get_client()
        if not self._bus_folder_id:
            self._bus_folder_id = client.ensure_bus_folder(self.config.drive_bus_folder_name)
            self._publish_heartbeat(client, self._bus_folder_id, force=True)

        self._publish_heartbeat(client, self._bus_folder_id, force=False)
        now_mono = time.monotonic()
        cleaner = getattr(client, "cleanup_stale_responses", None)
        if callable(cleaner) and (now_mono - self._last_cleanup_mono) >= DEFAULT_CLEANUP_INTERVAL_SEC:
            self._last_cleanup_mono = now_mono
            try:
                cleaner(self._bus_folder_id)
            except Exception:
                pass
        pending = client.list_pending_requests(self._bus_folder_id)
        with self._lock:
            self._last_poll_at = _now_iso()

        dispatched = 0
        for item in pending:
            fid = str(item.get("id") or "").strip()
            fname = str(item.get("name") or "").strip()
            req_id = parse_request_id(fname)
            if not fid or not req_id:
                continue
            with self._lock:
                if fid in self._in_flight or fid in self._done_file_ids:
                    continue
                self._in_flight.add(fid)
                self._last_activity_mono = time.monotonic()
            t = threading.Thread(
                target=self._handle_request_file,
                args=(client, self._bus_folder_id, fid, fname, req_id),
                name=f"gw-repl-dbus-{req_id[:20]}",
                daemon=True,
            )
            t.start()
            dispatched += 1

        self._set_state("online", error=None)
        return dispatched

    def _run_loop(self) -> None:
        backoff = 1.0
        self.supervisor._log("Drive Bus daemon started (1P Google Drive API zero-popup transport).")
        while not self._stop_event.is_set():
            try:
                self.poll_once()
                backoff = 1.0
                now = time.monotonic()
                in_burst = (now - self._last_activity_mono) <= DEFAULT_ACTIVE_BURST_SEC
                delay = self.config.drive_bus_poll_active_sec if in_burst else self.config.drive_bus_poll_idle_sec
                self._stop_event.wait(max(0.1, delay))
            except Exception as exc:
                with self._lock:
                    self._error_count += 1
                self._set_state("error", error=str(exc)[:240])
                self.supervisor._log(f"ERROR [drive-bus] poll loop: {exc} (retry in {backoff:.1f}s)")
                self._stop_event.wait(backoff)
                backoff = min(15.0, backoff * 2.0)
        self._set_state("off", error=None)
        self.supervisor._log("Drive Bus daemon stopped.")


def _load_oauth_client_file(client_secret_file: Path) -> tuple[str, str]:
    raw = json.loads(client_secret_file.read_text(encoding="utf-8"))
    block = raw.get("installed") or raw.get("web") or raw
    cid = str(block.get("client_id") or "").strip()
    csec = str(block.get("client_secret") or "").strip()
    if not cid:
        raise ValueError(f"No client_id found in {client_secret_file}")
    return cid, csec


def setup_drive_bus_oauth(
    cred_path: Path,
    client_id: str | None = None,
    client_secret: str | None = None,
    client_secret_file: Path | None = None,
    bus_folder_name: str = DEFAULT_BUS_FOLDER_NAME,
    proxy_url: str = "",
    open_browser: bool = True,
    timeout_sec: float = 180.0,
) -> dict[str, Any]:
    """One-click Desktop OAuth2 PKCE flow writing untracked drive_bus.local.json and creating .gw-repl-bus/."""
    existing = load_drive_bus_local_config(cred_path)
    if client_secret_file is not None:
        cid, csec = _load_oauth_client_file(client_secret_file)
    else:
        cid = (client_id or str(existing.get("client_id") or "")).strip()
        csec = (client_secret if client_secret is not None else str(existing.get("client_secret") or "")).strip()

    if not cid:
        raise ValueError(
            "Missing OAuth client_id. Pass --client-secret-file <google_oauth_desktop.json> "
            "or --client-id <id> --client-secret <secret>."
        )

    code_verifier = secrets.token_urlsafe(48)
    code_challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(code_verifier.encode("ascii")).digest())
        .decode("ascii")
        .rstrip("=")
    )
    state_token = secrets.token_urlsafe(24)

    result_box: dict[str, Any] = {}
    done_evt = threading.Event()

    class _CallbackHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(parsed.query)
            if parsed.path != "/callback":
                self.send_response(404)
                self.end_headers()
                return
            if qs.get("state", [""])[0] != state_token:
                result_box["error"] = "OAuth state mismatch."
            elif "error" in qs:
                result_box["error"] = qs["error"][0]
            elif "code" in qs:
                result_box["code"] = qs["code"][0]
            else:
                result_box["error"] = "Missing authorization code."

            html = (
                "<html><body style='font-family:Segoe UI,sans-serif;padding:32px;background:#18181b;color:#f4f4f5'>"
                "<h2>gw-repl Drive Bus Authorized</h2>"
                "<p>You can close this tab and return to your terminal.</p></body></html>"
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)
            done_evt.set()

    server = HTTPServer(("127.0.0.1", 0), _CallbackHandler)
    port = server.server_address[1]
    redirect_uri = f"http://127.0.0.1:{port}/callback"
    srv_thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
    srv_thread.start()

    auth_params = urllib.parse.urlencode(
        {
            "client_id": cid,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": DRIVE_FULL_SCOPE,
            "access_type": "offline",
            "prompt": "consent",
            "state": state_token,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
        }
    )
    auth_url = f"{GOOGLE_AUTH_URL}?{auth_params}"
    print(f"Authorize gw-repl Drive Bus in your browser:\n  {auth_url}\n", flush=True)
    if open_browser:
        try:
            webbrowser.open(auth_url)
        except Exception:
            pass

    try:
        if not done_evt.wait(timeout=timeout_sec):
            raise TimeoutError(f"OAuth browser authorization timed out after {timeout_sec:.0f}s.")
    finally:
        server.shutdown()
        server.server_close()

    if result_box.get("error"):
        raise RuntimeError(f"OAuth authorization failed: {result_box['error']}")
    auth_code = str(result_box["code"])

    form: dict[str, str] = {
        "client_id": cid,
        "code": auth_code,
        "code_verifier": code_verifier,
        "redirect_uri": redirect_uri,
        "grant_type": "authorization_code",
    }
    if csec:
        form["client_secret"] = csec

    opener = (
        urllib.request.build_opener(
            urllib.request.ProxyHandler(
                {
                    "http": proxy_url if "://" in proxy_url else f"http://{proxy_url}",
                    "https": proxy_url if "://" in proxy_url else f"http://{proxy_url}",
                }
            )
        )
        if proxy_url
        else urllib.request.build_opener()
    )
    req = urllib.request.Request(
        GOOGLE_TOKEN_URL,
        data=urllib.parse.urlencode(form).encode("utf-8"),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    with opener.open(req, timeout=20.0) as resp:
        tok_data = json.loads(resp.read().decode("utf-8"))

    refresh_token = str(tok_data.get("refresh_token") or existing.get("refresh_token") or "").strip()
    access_token = str(tok_data.get("access_token") or "").strip()
    if not refresh_token or not access_token:
        raise RuntimeError(f"Google OAuth did not return a refresh_token: {tok_data}")

    saved: dict[str, Any] = {
        "enabled": True,
        "client_id": cid,
        "client_secret": csec,
        "refresh_token": refresh_token,
        "access_token": access_token,
        "token_expiry_epoch": round(time.time() + float(tok_data.get("expires_in") or 3600.0), 1),
        "bus_folder_name": bus_folder_name,
        "bus_folder_id": str(existing.get("bus_folder_id") or ""),
        "poll_active_sec": float(existing.get("poll_active_sec", DEFAULT_POLL_ACTIVE_SEC)),
        "poll_idle_sec": float(existing.get("poll_idle_sec", DEFAULT_POLL_IDLE_SEC)),
        "heartbeat_interval_sec": float(existing.get("heartbeat_interval_sec", DEFAULT_HEARTBEAT_SEC)),
    }
    _atomic_write_json(cred_path, saved)

    client = DriveRestClient(cred_path=cred_path, proxy_url=proxy_url)
    folder_id = client.ensure_bus_folder(bus_folder_name)
    return {
        "cred_path": str(cred_path),
        "bus_folder_name": bus_folder_name,
        "bus_folder_id": folder_id,
    }
