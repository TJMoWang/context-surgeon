"""Zero-dependency local HTTP server for Context Surgeon Web UI."""

from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
import socket
import subprocess
import sys
import time
import traceback
import urllib.parse
import urllib.request
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Optional

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from cli import get_job_status, launch_detached_job  # noqa: E402
from engine.config import (  # noqa: E402
    BACKUP_ROOT,
    CREATE_NEW_PROCESS_GROUP,
    DEFAULT_PORT,
    DETACHED_PROCESS,
    PORT_SEARCH_END,
    SNAPSHOTS_DIR,
    ensure_dirs,
    find_conflicting_processes,
    register_runtime_config,
)
from engine.discovery import find_session_by_key, list_all_sessions  # noqa: E402
from engine.surgeon import clean_zombie_chunks, create_snapshot, list_snapshots, truncate_session  # noqa: E402
from engine.turns import check_health, load_session_turns  # noqa: E402

WEB_INDEX = ROOT / "web" / "index.html"
WEB_ICON_ICO = ROOT / "web" / "icon.ico"
WEB_ICON_PNG = ROOT / "web" / "icon.png"
APP_PROFILE_DIR = BACKUP_ROOT / "app-profile"
SERVER_LOG = BACKUP_ROOT / "server.log"
_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_UI_VER_CACHE: dict = {"sig": None, "ver": ""}


def _get_ui_version() -> str:
    try:
        st = WEB_INDEX.stat()
        sig = (st.st_mtime_ns, st.st_size)
    except OSError:
        return ""
    if _UI_VER_CACHE["sig"] == sig:
        return _UI_VER_CACHE["ver"]
    try:
        ver = hashlib.sha256(WEB_INDEX.read_bytes()).hexdigest()[:12]
        _UI_VER_CACHE["sig"] = sig
        _UI_VER_CACHE["ver"] = ver
        return ver
    except Exception:
        return ""


def _log_server(msg: str) -> None:
    try:
        ensure_dirs()
        ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with open(SERVER_LOG, "a", encoding="utf-8") as f:
            f.write(f"[{ts}] {msg}\n")
    except Exception:
        pass


def _safe_print(msg: str) -> None:
    try:
        if sys.stdout is not None:
            print(msg, flush=True)
    except Exception:
        pass


def _open_browser(url: str) -> None:
    if os.name == "nt":
        try:
            os.startfile(url)  # type: ignore[attr-defined]
            return
        except Exception as exc:
            _log_server(f"os.startfile failed for {url}: {exc}")
    try:
        webbrowser.open(url)
    except Exception as exc:
        _log_server(f"webbrowser.open failed for {url}: {exc}")


def _find_app_browser() -> Optional[str]:
    pf = os.environ.get("ProgramFiles")
    pfx86 = os.environ.get("ProgramFiles(x86)")
    local = os.environ.get("LOCALAPPDATA", "")
    candidates = [
        Path(pf) / "Google" / "Chrome" / "Application" / "chrome.exe" if pf else None,
        Path(pfx86) / "Google" / "Chrome" / "Application" / "chrome.exe" if pfx86 else None,
        Path(local) / "Google" / "Chrome" / "Application" / "chrome.exe" if local else None,
        Path(pfx86) / "Microsoft" / "Edge" / "Application" / "msedge.exe" if pfx86 else None,
        Path(pf) / "Microsoft" / "Edge" / "Application" / "msedge.exe" if pf else None,
    ]
    for c in candidates:
        if c and c.exists():
            return str(c)
    return None


def open_app_window(url: str) -> bool:
    browser = _find_app_browser()
    if not browser:
        _log_server("No Chrome/Edge found for app window; falling back to default browser.")
        _open_browser(url)
        return False
    try:
        APP_PROFILE_DIR.mkdir(parents=True, exist_ok=True)
        flags = (DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP) if os.name == "nt" else 0
        subprocess.Popen(
            [
                browser,
                f"--app={url}",
                f"--user-data-dir={APP_PROFILE_DIR}",
                "--no-first-run",
                "--no-default-browser-check",
                "--window-size=1320,860",
            ],
            close_fds=True,
            creationflags=flags,
        )
        return True
    except Exception as exc:
        _log_server(f"open_app_window failed ({browser}): {exc}")
        _open_browser(url)
        return False


def _wait_for_ready(timeout_sec: float) -> int:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        for p in range(DEFAULT_PORT, PORT_SEARCH_END + 1):
            if _is_own_server_running(p):
                _safe_print(f"READY {p}")
                return 0
        time.sleep(0.2)
    _safe_print(f"Server not ready within {timeout_sec:.1f}s.")
    try:
        if SERVER_LOG.exists():
            lines = SERVER_LOG.read_text(encoding="utf-8", errors="replace").splitlines()
            for line in lines[-20:]:
                _safe_print(line)
    except Exception:
        pass
    return 1


def _is_own_server_running(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.08):
            pass
    except OSError:
        return False
    try:
        with _NO_PROXY_OPENER.open(f"http://127.0.0.1:{port}/api/ping", timeout=0.5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return data.get("app") == "context-surgeon"
    except Exception:
        return False


class SurgeonHandler(BaseHTTPRequestHandler):
    def _local_request(self) -> bool:
        port = self.server.server_port
        host = self.headers.get("Host", "").lower()
        origin = self.headers.get("Origin")
        if host not in (f"127.0.0.1:{port}", f"localhost:{port}") or (
            origin is not None and origin != f"http://{host}"
        ):
            self.send_error(HTTPStatus.FORBIDDEN)
            return False
        return True

    def log_message(self, format: str, *args) -> None:
        return

    def _send_json(self, payload: object, status: int = 200) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _send_html(self, path: Path) -> None:
        raw = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _send_binary(self, path: Path, content_type: str) -> None:
        if not path.exists():
            self._send_json({"ok": False, "error": "Not found"}, status=HTTPStatus.NOT_FOUND)
            return
        raw = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "public, max-age=3600")
        self.end_headers()
        self.wfile.write(raw)

    def _read_json_body(self) -> dict:
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length <= 0:
            return {}
        return json.loads(self.rfile.read(length).decode("utf-8"))

    def do_GET(self) -> None:
        if not self._local_request():
            return
        parsed = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(parsed.query)
        try:
            if parsed.path in ("/", "/index.html"):
                self._send_html(WEB_INDEX)
            elif parsed.path == "/favicon.ico":
                self._send_binary(WEB_ICON_ICO, "image/x-icon")
            elif parsed.path == "/icon.png":
                self._send_binary(WEB_ICON_PNG, "image/png")
            elif parsed.path == "/manifest.json":
                self._send_json({
                    "name": "上下文手术台",
                    "short_name": "上下文手术台",
                    "start_url": "/",
                    "display": "standalone",
                    "background_color": "#0f1117",
                    "theme_color": "#0f1117",
                    "icons": [{"src": "/icon.png", "sizes": "256x256", "type": "image/png"}],
                })
            elif parsed.path == "/api/ping":
                self._send_json({"ok": True, "app": "context-surgeon", "version": "0.1.0", "ui_version": _get_ui_version()})
            elif parsed.path == "/api/sessions":
                sessions = list_all_sessions(check_live=False)
                live_orca = find_conflicting_processes("orca")
                live_agy = find_conflicting_processes("antigravity")
                self._send_json({
                    "ok": True,
                    "sessions": sessions,
                    "live": {
                        "orca": len(live_orca) > 0,
                        "orca_count": len(live_orca),
                        "antigravity": len(live_agy) > 0,
                        "antigravity_count": len(live_agy),
                    },
                })
            elif parsed.path == "/api/session":
                key = (qs.get("key") or [""])[0]
                s = find_session_by_key(key)
                if not s:
                    self._send_json({"ok": False, "error": f"找不到会话：{key}"}, status=404)
                    return
                timeline = load_session_turns(s["paths"])
                health = check_health(s["paths"])
                snaps = list_snapshots(session_key=key)
                self._send_json({"ok": True, "session": s, "timeline": timeline, "health": health, "snapshots": snaps})
            elif parsed.path == "/api/snapshots":
                key = (qs.get("key") or [""])[0]
                self._send_json({"ok": True, "snapshots": list_snapshots(session_key=key or None)})
            elif parsed.path == "/api/job":
                job_id = (qs.get("id") or [""])[0]
                self._send_json(get_job_status(job_id))
            else:
                self._send_json({"ok": False, "error": "Not found"}, status=HTTPStatus.NOT_FOUND)
        except Exception as exc:
            self._send_json({"ok": False, "error": str(exc)}, status=500)

    def do_POST(self) -> None:
        if not self._local_request():
            return
        if self.headers.get_content_type() != "application/json":
            self.send_error(HTTPStatus.UNSUPPORTED_MEDIA_TYPE)
            return
        parsed = urllib.parse.urlparse(self.path)
        try:
            body = self._read_json_body()
            if parsed.path == "/api/preview":
                key = str(body.get("key", ""))
                s = find_session_by_key(key)
                if not s:
                    self._send_json({"ok": False, "error": f"找不到会话：{key}"}, status=404)
                    return
                if body.get("action") == "clean_zombies":
                    res = clean_zombie_chunks(s["paths"], dry_run=True)
                else:
                    keep_max_step = int(body["keep_max_step"])
                    sync_orca = bool(body.get("sync_orca", True))
                    res = truncate_session(s["paths"], keep_max_step=keep_max_step, sync_orca=sync_orca, dry_run=True)
                self._send_json({"ok": True, "preview": res})
            elif parsed.path == "/api/snapshot/create":
                key = str(body.get("key", ""))
                label = str(body.get("label", "manual"))
                s = find_session_by_key(key)
                if not s:
                    self._send_json({"ok": False, "error": f"找不到会话：{key}"}, status=404)
                    return
                snap = create_snapshot(s["paths"], label=label, backup_root=SNAPSHOTS_DIR)
                self._send_json({"ok": True, "snapshot": snap})
            elif parsed.path == "/api/execute":
                res = launch_detached_job(body)
                self._send_json(res)
            else:
                self._send_json({"ok": False, "error": "Not found"}, status=HTTPStatus.NOT_FOUND)
        except Exception as exc:
            self._send_json({"ok": False, "error": str(exc)}, status=500)


def pick_port(requested: Optional[int]) -> tuple[int, bool]:
    """Return (port, already_running)."""
    if requested is not None:
        if _is_own_server_running(requested):
            return requested, True
        return requested, False
    for p in range(DEFAULT_PORT, PORT_SEARCH_END + 1):
        if _is_own_server_running(p):
            return p, True
        # Try binding briefly
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(0.08)
            if s.connect_ex(("127.0.0.1", p)) != 0:
                return p, False
    return DEFAULT_PORT, False


def main() -> None:
    try:
        ensure_dirs()
        register_runtime_config(ROOT)
        parser = argparse.ArgumentParser(description="Context Surgeon Local Web Server")
        parser.add_argument("--port", type=int, default=None)
        parser.add_argument("--no-open", action="store_true")
        parser.add_argument("--app", action="store_true")
        parser.add_argument("--initial-query", default="")
        parser.add_argument("--wait-ready", type=float, default=0.0)
        args = parser.parse_args()

        if args.wait_ready > 0:
            sys.exit(_wait_for_ready(args.wait_ready))

        port, already_running = pick_port(args.port)
        url = f"http://127.0.0.1:{port}/"
        if args.initial_query:
            url += ("?" + args.initial_query.lstrip("?"))

        def _launch_ui() -> None:
            if args.no_open:
                return
            if args.app:
                open_app_window(url)
            else:
                _open_browser(url)

        if already_running:
            msg = f"Context Surgeon server already running at {url}"
            _log_server(msg)
            _safe_print(msg)
            _launch_ui()
            return

        server = ThreadingHTTPServer(("127.0.0.1", port), SurgeonHandler)
        msg = f"Context Surgeon running at {url}"
        _log_server(msg)
        _safe_print(msg)
        _launch_ui()
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()
    except Exception:
        _log_server("Unhandled exception in server.py:\n" + traceback.format_exc())
        raise


if __name__ == "__main__":
    main()
