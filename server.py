"""Zero-dependency local HTTP server for Context Surgeon Web UI."""

from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
import secrets
import socket
import threading
import subprocess
import sys
import time
import traceback
import urllib.parse
import urllib.request
import webbrowser
from concurrent.futures import ThreadPoolExecutor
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
    ensure_dirs,
    find_conflicting_processes,
    register_runtime_config,
)
from engine.adapters import (  # noqa: E402
    create_snapshot as adapter_create_snapshot,
    get_detail as adapter_get_detail,
    get_health as adapter_get_health,
    list_all_sessions,
    list_snapshots as adapter_list_snapshots,
    open_native as adapter_open_native,
    preview as adapter_preview,
)
from engine.codex_engine import (  # noqa: E402
    CodexCutError,
    execute_codex_action,
    find_codex_exe,
    find_codex_processes,
    open_codex_thread,
)
from engine.job_guard import BusyError, validate_options
from engine.detectors import (  # noqa: E402
    get_judge_config,
    judge_turns_batch,
    save_judge_config,
)

WEB_INDEX = ROOT / "web" / "index.html"
WEB_ICON_ICO = ROOT / "web" / "icon.ico"
WEB_ICON_PNG = ROOT / "web" / "icon.png"
WEB_ICON_SVG = ROOT / "web" / "icon.svg"
APP_PROFILE_DIR = BACKUP_ROOT / "app-profile"
SERVER_LOG = BACKUP_ROOT / "server.log"
_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_UI_VER_CACHE = (None, "")
_MAX_BODY = 8 * 1024 * 1024
_LIVE_LOCK = threading.Lock()
_live_cache = (0.0, None)


def _get_live() -> dict:
    """Share concurrent UI refreshes, never used to decide if writing is safe."""
    global _live_cache
    with _LIVE_LOCK:
        timestamp, cached = _live_cache
        if cached is not None and time.monotonic() - timestamp < 1:
            return cached.copy()
        with ThreadPoolExecutor(max_workers=3) as pool:
            checks = {
                "orca": pool.submit(find_conflicting_processes, "orca"),
                "antigravity": pool.submit(find_conflicting_processes, "antigravity"),
                "codex": pool.submit(find_codex_processes),
            }
            live = {"codex_available": bool(find_codex_exe())}
            for name, check in checks.items():
                processes = check.result()
                live[name] = bool(processes)
                live[name + "_count"] = len(processes)
        _live_cache = (time.monotonic(), live)
        return live.copy()


class _BodyTooLarge(ValueError):
    pass


def _get_ui_version() -> str:
    global _UI_VER_CACHE
    try:
        st = WEB_INDEX.stat()
        sig = (st.st_mtime_ns, st.st_size)
    except OSError:
        return ""
    cached_sig, cached_version = _UI_VER_CACHE
    if cached_sig == sig:
        return cached_version
    try:
        ver = hashlib.sha256(WEB_INDEX.read_bytes()).hexdigest()[:12]
        _UI_VER_CACHE = (sig, ver)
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
    timeout = 15  # Bound slow header/body reads, independent of operation time.

    def end_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        super().end_headers()

    def _local_request(self) -> bool:
        port = self.server.server_port
        host = self.headers.get("Host", "").lower()
        origin = self.headers.get("Origin")
        if (len(self.headers.get_all("Host", [])) != 1
                or host not in (f"127.0.0.1:{port}", f"localhost:{port}")
                or len(self.headers.get_all("Origin", [])) > 1
                or (origin is not None and origin != f"http://{host}")
                or (self.path.startswith("/api/") and
                    self.headers.get("Sec-Fetch-Site", "none") not in ("same-origin", "none"))):
            self._send_json({"ok": False, "error": "仅允许本地同源请求"}, HTTPStatus.FORBIDDEN)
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
        nonce = secrets.token_urlsafe(24)
        raw_bytes = path.read_bytes()
        if b"<script>" in raw_bytes:
            head, tail = raw_bytes.rsplit(b"<script>", 1)
            raw = head + f'<script nonce="{nonce}">'.encode() + tail
        else:
            raw = raw_bytes
        self.send_response(200)
        self.send_header("Content-Security-Policy", (
            f"default-src 'self'; script-src 'nonce-{nonce}'; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data:; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'"
        ))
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
        sizes = self.headers.get_all("Content-Length", [])
        if ("Transfer-Encoding" in self.headers or len(sizes) != 1
                or not sizes[0].isascii() or not sizes[0].isdecimal()):
            raise ValueError("无效的请求长度")
        length = int(sizes[0])
        if length > _MAX_BODY:
            raise _BodyTooLarge("请求体过大")
        raw = self.rfile.read(length)
        if len(raw) != length:
            raise ValueError("请求体不完整")
        if not raw:
            return {}
        try:
            body = json.loads(raw.decode("utf-8"))
        except (UnicodeError, ValueError, RecursionError) as exc:
            raise ValueError("无法解析 JSON 请求") from exc
        if not isinstance(body, dict):
            raise ValueError("请求必须为 JSON 对象")
        return body

    def _error(self, exc: Exception) -> None:
        if isinstance(exc, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)):
            self.close_connection = True
            return
        if isinstance(exc, _BodyTooLarge):
            status = HTTPStatus.REQUEST_ENTITY_TOO_LARGE
        elif isinstance(exc, BusyError):
            status = HTTPStatus.CONFLICT
        elif isinstance(exc, (ValueError, KeyError, TypeError, CodexCutError)):
            status = HTTPStatus.BAD_REQUEST
        elif isinstance(exc, FileNotFoundError):
            status = HTTPStatus.NOT_FOUND
        elif isinstance(exc, (TimeoutError, subprocess.TimeoutExpired)):
            status = HTTPStatus.GATEWAY_TIMEOUT
        else:
            status = HTTPStatus.INTERNAL_SERVER_ERROR
        payload = {"ok": False, "error": str(exc)}
        if isinstance(exc, CodexCutError):
            payload["code"] = exc.code
        self._send_json(payload, status)

    def do_GET(self) -> None:
        if not self._local_request():
            return
        try:
            parsed = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(parsed.query, max_num_fields=32)
            if parsed.path in ("/", "/index.html"):
                self._send_html(WEB_INDEX)
            elif parsed.path == "/icon.svg":
                self._send_binary(WEB_ICON_SVG, "image/svg+xml; charset=utf-8")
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
                    "icons": [
                        {"src": "/icon.svg?v=2", "sizes": "any", "type": "image/svg+xml"},
                        {"src": "/icon.png?v=2", "sizes": "256x256", "type": "image/png"},
                    ],
                })
            elif parsed.path == "/api/ping":
                self._send_json({"ok": True, "app": "context-surgeon", "version": "0.1.0-preview.3", "ui_version": _get_ui_version()})
            elif parsed.path == "/api/sessions":
                refresh_codex = (qs.get("refresh") or [""])[0] in ("1", "true", "yes")
                sessions = list_all_sessions(check_live=False, refresh_codex=refresh_codex)
                self._send_json({"ok": True, "sessions": sessions, "live": _get_live()})
            elif parsed.path == "/api/live":
                self._send_json({"ok": True, "live": _get_live()})
            elif parsed.path == "/api/session":
                key = (qs.get("key") or [""])[0]
                try:
                    detail = adapter_get_detail(key)
                    self._send_json({"ok": True, **detail})
                except FileNotFoundError as fnf:
                    self._send_json({"ok": False, "error": str(fnf)}, status=404)
            elif parsed.path == "/api/health":
                key = (qs.get("key") or [""])[0]
                try:
                    health = adapter_get_health(key)
                    self._send_json({"ok": True, "health": health})
                except FileNotFoundError as fnf:
                    self._send_json({"ok": False, "error": str(fnf)}, status=404)
            elif parsed.path == "/api/snapshots":
                key = (qs.get("key") or [""])[0]
                self._send_json({"ok": True, "snapshots": adapter_list_snapshots(key or None)})
            elif parsed.path == "/api/judge/config":
                self._send_json({"ok": True, "config": get_judge_config(include_probe=True)})
            elif parsed.path == "/api/job":
                job_id = (qs.get("id") or [""])[0]
                self._send_json(get_job_status(job_id))
            else:
                self._send_json({"ok": False, "error": "Not found"}, status=HTTPStatus.NOT_FOUND)
        except Exception as exc:
            self._error(exc)

    def do_POST(self) -> None:
        if not self._local_request():
            return
        if len(self.headers.get_all("Content-Type", [])) != 1 or self.headers.get_content_type() != "application/json":
            self._send_json({"ok": False, "error": "仅接受 application/json"}, HTTPStatus.UNSUPPORTED_MEDIA_TYPE)
            return
        try:
            parsed = urllib.parse.urlparse(self.path)
            body = self._read_json_body()
            if parsed.path in ("/api/preview", "/api/codex/execute", "/api/execute"):
                validate_options(body)
            if parsed.path == "/api/preview":
                key = str(body.get("key", ""))
                try:
                    res = adapter_preview(key, body)
                    self._send_json({"ok": True, "preview": res})
                except FileNotFoundError as fnf:
                    self._send_json({"ok": False, "error": str(fnf)}, status=404)
            elif parsed.path == "/api/codex/execute":
                try:
                    res = execute_codex_action(
                        str(body.get("id") or body.get("conv_id") or ""),
                        keep_turns=int(body["keep_turns"]),
                        mode=str(body.get("mode") or "revert"),
                        make_backup=bool(body.get("make_backup", False)),
                        restore_archived=bool(body.get("restore_archived", False)),
                        expected_turn_ids=body.get("expected_turn_ids"),
                    )
                    self._send_json(res)
                except CodexCutError as ce:
                    self._send_json({"ok": False, "code": ce.code, "error": str(ce)}, status=409 if ce.code == "thread_in_use" else 400)
            elif parsed.path == "/api/codex/open":
                self._send_json(open_codex_thread(str(body.get("id") or "")))
            elif parsed.path == "/api/open-native":
                self._send_json(adapter_open_native(str(body.get("key") or "")))
            elif parsed.path == "/api/snapshot/create":
                key = str(body.get("key", ""))
                label = str(body.get("label", "manual"))
                try:
                    snap = adapter_create_snapshot(key, label=label)
                    self._send_json({"ok": True, "snapshot": snap})
                except FileNotFoundError as fnf:
                    self._send_json({"ok": False, "error": str(fnf)}, status=404)
            elif parsed.path == "/api/judge/config":
                try:
                    cfg = save_judge_config(body)
                    self._send_json({"ok": True, "config": cfg})
                except ValueError as ve:
                    self._send_json({"ok": False, "error": str(ve)}, status=400)
            elif parsed.path == "/api/judge/run":
                target = body.get("confirmed_base_url")
                if not isinstance(target, str) or not target.strip():
                    raise ValueError("请先确认 AI 复检的发送地址。")
                key = str(body.get("key") or "")
                detail = adapter_get_detail(key)
                turns = (detail.get("timeline") or {}).get("turns") or []
                res = judge_turns_batch(
                    turns,
                    turn_indices=body.get("turn_indices"),
                    max_turns=body.get("max_turns"),
                    confirmed_base_url=target,
                )
                self._send_json(res)
            elif parsed.path == "/api/execute":
                res = launch_detached_job(body)
                self._send_json(res)
            else:
                self._send_json({"ok": False, "error": "Not found"}, status=HTTPStatus.NOT_FOUND)
        except Exception as exc:
            self._error(exc)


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
