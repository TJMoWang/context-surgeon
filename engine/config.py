"""Cross-platform auto-discovery configuration and live-process detection for Context Surgeon."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Dict, List, Optional

ENGINE_ROOT = Path(__file__).resolve().parent.parent
RUNTIME_CONFIG_PATH = Path.home() / ".context-surgeon" / "runtime.json"

CHUNK_SIZE = 102400
DEFAULT_PORT = 18765
PORT_SEARCH_END = 18785

CREATE_NEW_PROCESS_GROUP = 0x00000200
DETACHED_PROCESS = 0x00000008
CREATE_NO_WINDOW = 0x08000000


def _is_real_python(path_str: str) -> bool:
    if not path_str:
        return False
    low = path_str.lower()
    if "windowsapps" in low:
        return False
    return Path(path_str).is_file()


def get_python_exe() -> str:
    """Return a working real Python 3 executable (avoiding Windows Store stubs)."""
    env_py = os.environ.get("CONTEXT_SURGEON_PYTHON", "").strip()
    if _is_real_python(env_py):
        return env_py

    if _is_real_python(sys.executable or ""):
        return sys.executable

    for name in ("python3", "python"):
        found = shutil.which(name)
        if found and _is_real_python(found):
            return found

    if os.name == "nt":
        local = os.environ.get("LOCALAPPDATA", "")
        pf = os.environ.get("ProgramFiles", "")
        candidates: List[Path] = []
        if local:
            lp = Path(local)
            candidates.append(lp / "Python" / "bin" / "python.exe")
            prog_py = lp / "Programs" / "Python"
            if prog_py.is_dir():
                for child in sorted(prog_py.glob("Python3*"), reverse=True):
                    candidates.append(child / "python.exe")
        if pf:
            for child in sorted(Path(pf).glob("Python3*"), reverse=True):
                candidates.append(child / "python.exe")
        for c in candidates:
            if _is_real_python(str(c)):
                return str(c)

    return sys.executable or "python"


def _winreg_find_uninstall_exe(name_keyword: str, exe_name: str) -> str:
    """Read-only Windows Uninstall registry lookup for installed desktop apps."""
    if os.name != "nt":
        return ""
    try:
        import winreg
    except ImportError:
        return ""

    kw = name_keyword.lower()
    hives = [
        (winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_LOCAL_MACHINE, r"Software\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_LOCAL_MACHINE, r"Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"),
    ]
    for hive, subkey_path in hives:
        try:
            with winreg.OpenKey(hive, subkey_path) as root_key:
                idx = 0
                while True:
                    try:
                        sub_name = winreg.EnumKey(root_key, idx)
                        idx += 1
                    except OSError:
                        break
                    try:
                        with winreg.OpenKey(root_key, sub_name) as sk:
                            try:
                                disp, _ = winreg.QueryValueEx(sk, "DisplayName")
                            except OSError:
                                continue
                            if kw not in str(disp).lower():
                                continue
                            for val_name in ("DisplayIcon", "InstallLocation"):
                                try:
                                    raw_val, _ = winreg.QueryValueEx(sk, val_name)
                                except OSError:
                                    continue
                                s = str(raw_val).strip().strip('"')
                                if not s:
                                    continue
                                if val_name == "DisplayIcon":
                                    if "," in s:
                                        s = s.rsplit(",", 1)[0].strip().strip('"')
                                    p = Path(s)
                                    if p.is_file() and p.suffix.lower() == ".exe":
                                        return str(p)
                                else:
                                    p = Path(s) / exe_name
                                    if p.is_file():
                                        return str(p)
                    except OSError:
                        continue
        except OSError:
            continue
    return ""


def _derive_orca_exe_from_cli(cli_path: str) -> str:
    if not cli_path:
        return ""
    p = Path(cli_path)
    # Typical layout: <OrcaRoot>/resources/bin/orca(.exe|.cmd)
    if p.parent.name.lower() == "bin" and p.parent.parent.name.lower() == "resources":
        cand = p.parent.parent.parent / "Orca.exe"
        if cand.is_file():
            return str(cand)
    return ""


def detect_orca_cli() -> str:
    env_cli = os.environ.get("ORCA_CLI_COMMAND", "").strip()
    if env_cli and Path(env_cli).is_file():
        return env_cli
    found = shutil.which("orca")
    if found:
        return found
    orca_exe = detect_orca_exe()
    if orca_exe and os.name == "nt":
        cand = Path(orca_exe).parent / "resources" / "bin" / "orca.exe"
        if cand.is_file():
            return str(cand)
    return ""


def detect_orca_exe() -> str:
    env_exe = os.environ.get("CONTEXT_SURGEON_ORCA_EXE", "").strip()
    if env_exe and Path(env_exe).exists():
        return env_exe

    for cli_cand in (os.environ.get("ORCA_CLI_COMMAND", "").strip(), shutil.which("orca") or ""):
        derived = _derive_orca_exe_from_cli(cli_cand)
        if derived:
            return derived

    if os.name == "nt":
        reg_hit = _winreg_find_uninstall_exe("orca", "Orca.exe")
        if reg_hit:
            return reg_hit
        local = os.environ.get("LOCALAPPDATA", "")
        pf = os.environ.get("ProgramFiles", "")
        for c in (
            Path(local) / "Programs" / "Orca" / "Orca.exe" if local else None,
            Path(pf) / "Orca" / "Orca.exe" if pf else None,
        ):
            if c and c.is_file():
                return str(c)
    elif sys.platform == "darwin":
        mac_app = Path("/Applications/Orca.app")
        if mac_app.exists():
            return str(mac_app)
    return ""


def detect_antigravity_exe() -> str:
    env_exe = os.environ.get("CONTEXT_SURGEON_ANTIGRAVITY_EXE", "").strip()
    if env_exe and Path(env_exe).exists():
        return env_exe

    if os.name == "nt":
        reg_hit = _winreg_find_uninstall_exe("antigravity", "Antigravity.exe")
        if reg_hit:
            return reg_hit
        local = os.environ.get("LOCALAPPDATA", "")
        pf = os.environ.get("ProgramFiles", "")
        for c in (
            Path(local) / "Programs" / "antigravity" / "Antigravity.exe" if local else None,
            Path(local) / "Programs" / "Antigravity" / "Antigravity.exe" if local else None,
            Path(pf) / "Antigravity" / "Antigravity.exe" if pf else None,
        ):
            if c and c.is_file():
                return str(c)
    elif sys.platform == "darwin":
        mac_app = Path("/Applications/Antigravity.app")
        if mac_app.exists():
            return str(mac_app)

    found = shutil.which("antigravity")
    if found:
        return found
    return ""


def detect_orca_data_dir() -> Path:
    env_orca = os.environ.get("ORCA_USER_DATA_PATH", "").strip()
    if env_orca:
        return Path(env_orca)
    if os.name == "nt":
        appdata = os.environ.get("APPDATA", "").strip()
        if appdata:
            return Path(appdata) / "orca"
    elif sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "orca"
    else:
        xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
        base = Path(xdg) if xdg else (Path.home() / ".config")
        return base / "orca"
    return Path.home() / ".orca"


def detect_antigravity_data_dir() -> Path:
    env_agy = os.environ.get("ANTIGRAVITY_DATA_DIR", "").strip()
    if env_agy:
        return Path(env_agy)
    return Path.home() / ".gemini" / "antigravity"


def detect_backup_root() -> Path:
    for var in ("CONTEXT_SURGEON_DATA_DIR", "CONTEXT_SURGEON_BACKUP_DIR"):
        val = os.environ.get(var, "").strip()
        if val:
            return Path(val)
    sibling = ENGINE_ROOT.parent / "backups" / "context-surgeon"
    if sibling.is_dir():
        return sibling
    return Path.home() / ".context-surgeon"


ORCA_EXE = detect_orca_exe()
ORCA_CLI = detect_orca_cli()
ANTIGRAVITY_EXE = detect_antigravity_exe()
ORCA_DATA_DIR = detect_orca_data_dir()
AGY_DATA_DIR = detect_antigravity_data_dir()
BACKUP_ROOT = detect_backup_root()
JOBS_DIR = BACKUP_ROOT / "jobs"
SNAPSHOTS_DIR = BACKUP_ROOT / "snapshots"


def register_runtime_config(root_dir: Path | None = None) -> None:
    """Persist detected engine location and console Python path so Orca's plugin worker reads CLI stdout."""
    target_root = (root_dir or ENGINE_ROOT).resolve()
    py_path = Path(get_python_exe())
    if os.name == "nt" and py_path.name.lower() == "pythonw.exe":
        console_py = py_path.with_name("python.exe")
        if console_py.is_file():
            py_path = console_py
    payload = {
        "engine_root": str(target_root),
        "python_exe": str(py_path),
    }
    try:
        RUNTIME_CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = RUNTIME_CONFIG_PATH.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, RUNTIME_CONFIG_PATH)
    except Exception:
        pass


def ensure_dirs() -> None:
    BACKUP_ROOT.mkdir(parents=True, exist_ok=True)
    JOBS_DIR.mkdir(parents=True, exist_ok=True)
    SNAPSHOTS_DIR.mkdir(parents=True, exist_ok=True)


def normalize_win_path(p: str | Path) -> str:
    return str(Path(p).resolve()) if p else ""


def host_process_filter(source: str, slot_hash: Optional[str] = None) -> str:
    """Share the exact PowerShell predicates, never cached process results."""
    if source == "orca":
        if slot_hash:
            safe_slot = slot_hash.replace("'", "''")
            slot_filter = f"$_.CommandLine -match '{safe_slot}'"
        else:
            slot_filter = "$_.CommandLine -match 'agy-sessions'"
        return (
            "($_.Name -ieq 'Orca.exe' "
            "-and $_.CommandLine -notmatch 'crashpad-handler' "
            "-and $_.CommandLine -notmatch 'daemon-entry\\.js') "
            f"-or ($_.Name -ieq 'agy.exe' -and ({slot_filter}))"
        )
    elif source == "antigravity":
        return (
            "($_.Name -ieq 'Antigravity.exe' -and $_.CommandLine -notmatch 'crashpad-handler') "
            "-or ($_.Name -ieq 'language_server.exe' -and ("
            "$_.CommandLine -match 'Antigravity' -or $_.CommandLine -match '--app_data_dir\\s+antigravity'))"
        )
    return ""


def find_conflicting_processes(source: str, slot_hash: Optional[str] = None, *, strict: bool = False) -> List[Dict]:
    """Return list of live processes holding locks/caches for the given source."""
    if os.name != "nt":
        # Process detection is only implemented on Windows.
        return []

    ps_filter = host_process_filter(source, slot_hash)
    if not ps_filter:
        return []

    cmd = [
        "powershell",
        "-NoProfile",
        "-Command",
        (
            f"Get-CimInstance Win32_Process -ErrorAction Stop | Where-Object {{ {ps_filter} }} | "
            "Select-Object ProcessId, Name, CommandLine | ConvertTo-Json -Compress"
        ),
    ]
    creationflags = CREATE_NO_WINDOW if os.name == "nt" else 0
    proc = subprocess.run(
        cmd,
        timeout=10,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=creationflags,
    )
    if proc.returncode and strict:
        raise RuntimeError("无法确认目标程序是否已退出，已停止操作。")
    txt = (proc.stdout or "").strip()
    if not txt:
        return []
    try:
        data = json.loads(txt)
    except ValueError:
        if strict:
            raise RuntimeError("无法解析进程列表，已停止操作。")
        return []
    if isinstance(data, dict):
        data = [data]
    return [
        {
            "pid": int(p.get("ProcessId", 0)),
            "name": str(p.get("Name", "")),
            "cmd_preview": str(p.get("CommandLine", "") or "")[:160],
        }
        for p in data
        if p.get("ProcessId")
    ]
