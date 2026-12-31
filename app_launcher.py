"""Windowless desktop launcher for Context Surgeon (standalone app shell, zero console flash)."""

from __future__ import annotations

import ctypes
import os
import subprocess
import sys
import time
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from engine.config import (  # noqa: E402
    CREATE_NEW_PROCESS_GROUP,
    CREATE_NO_WINDOW,
    DEFAULT_PORT,
    DETACHED_PROCESS,
    PORT_SEARCH_END,
    ensure_dirs,
    get_python_exe,
    register_runtime_config,
)
from server import SERVER_LOG, _is_own_server_running, _log_server, open_app_window  # noqa: E402


def _show_error(msg: str) -> None:
    if os.name == "nt":
        try:
            ctypes.windll.user32.MessageBoxW(0, msg, "上下文手术台", 0x10)
            return
        except Exception:
            pass
    try:
        if sys.stderr is not None:
            print(msg, file=sys.stderr)
    except Exception:
        pass


def _find_running_port() -> int | None:
    for p in range(DEFAULT_PORT, PORT_SEARCH_END + 1):
        if _is_own_server_running(p):
            return p
    return None


def _resolve_server_python() -> tuple[str, int]:
    py = Path(get_python_exe())
    pyw = py.with_name("pythonw.exe")
    if os.name == "nt" and pyw.exists():
        return str(pyw), DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    flags = (DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW) if os.name == "nt" else 0
    return str(py), flags


def main() -> None:
    try:
        ensure_dirs()
        register_runtime_config(ROOT)
        port = _find_running_port()
        if port is None:
            exe, flags = _resolve_server_python()
            server_py = str(ROOT / "server.py")
            _log_server(f"app_launcher starting server via {exe}")
            subprocess.Popen(
                [exe, server_py, "--no-open"],
                cwd=str(ROOT),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
                creationflags=flags,
            )
            deadline = time.monotonic() + 8.0
            while time.monotonic() < deadline:
                time.sleep(0.15)
                port = _find_running_port()
                if port is not None:
                    break
        if port is None:
            msg = f"上下文手术台后台服务在 8 秒内未能就绪。\n请查看日志：{SERVER_LOG}"
            _log_server("app_launcher timeout waiting for local server")
            _show_error(msg)
            sys.exit(1)
        url = f"http://127.0.0.1:{port}/"
        _log_server(f"app_launcher opening app window: {url}")
        open_app_window(url)
    except Exception:
        tb = traceback.format_exc()
        _log_server("app_launcher unhandled exception:\n" + tb)
        _show_error(f"上下文手术台启动失败。\n请查看日志：{SERVER_LOG}")
        sys.exit(1)


if __name__ == "__main__":
    main()
