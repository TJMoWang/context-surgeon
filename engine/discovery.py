"""Read-only session discovery and host status for the local UI."""

from __future__ import annotations

import datetime
import json
import os
import sqlite3
import subprocess
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

from .config import AGY_DATA_DIR, CREATE_NO_WINDOW, ORCA_DATA_DIR, find_conflicting_processes, host_process_filter
from .codex_engine import CODEX_PROCESS_FILTER, find_codex_on_path, find_codex_session, list_codex_sessions
from .proto_wire import extract_step_timestamp
from .orca_journal import read_orca_session_records


def _windows_live_counts(check_package: bool) -> dict:
    """One CIM snapshot for the status bar. Command lines stay in PowerShell."""
    root = Path(os.environ.get("SystemRoot", ""))
    if not root.is_absolute():
        raise OSError("SystemRoot unavailable")
    ps = root / "System32/WindowsPowerShell/v1.0/powershell.exe"
    script = (
        "$counts = @{orca=0; antigravity=0; codex=0}; "
        "Get-CimInstance Win32_Process -Property Name,CommandLine -ErrorAction Stop | ForEach-Object { "
        f"if ({host_process_filter('orca')}) {{ $counts.orca++ }} "
        f"elseif ({host_process_filter('antigravity')}) {{ $counts.antigravity++ }} "
        f"elseif ({CODEX_PROCESS_FILTER}) {{ $counts.codex++ }} "
        "}; "
    )
    if check_package:
        # Same packaged install as find_codex_exe, without another powershell.exe.
        script += (
            "try { $dir = (Get-AppxPackage -Name OpenAI.Codex -ErrorAction Stop | "
            "Select-Object -First 1).InstallLocation; "
            "if ($dir) { $counts.packaged = Test-Path -PathType Leaf -LiteralPath "
            "(Join-Path $dir 'app\\resources\\codex.exe') } } catch {}; "
        )
    proc = subprocess.run(
        [str(ps), "-NoProfile", "-NonInteractive", "-Command", script + "$counts | ConvertTo-Json -Compress"],
        capture_output=True, encoding="utf-8", errors="replace", timeout=10, creationflags=CREATE_NO_WINDOW,
    )
    counts = json.loads(proc.stdout) if not proc.returncode else None
    if not isinstance(counts, dict) or any(
        type(counts.get(key)) is not int or counts[key] < 0 for key in ("orca", "antigravity", "codex")
    ):
        raise ValueError("Invalid process counters")
    return counts


def probe_live_status() -> dict:
    """Best-effort display only. Offline writes always query the host afresh."""
    available = bool(find_codex_on_path())
    counts = {"orca": 0, "antigravity": 0, "codex": 0}
    live = {"codex_available": available}
    if os.name == "nt":
        try:
            counts = _windows_live_counts(check_package=not available)
            live["codex_available"] = available or counts.get("packaged") is True
        except (OSError, subprocess.TimeoutExpired, ValueError):
            # A failed probe must not show "exited" or block listing sessions.
            live["unknown"] = True
    for name in ("orca", "antigravity", "codex"):
        live[name + "_count"] = counts[name]
        live[name] = bool(counts[name])
    return live


def _ro_connect(db_path: Path) -> sqlite3.Connection:
    uri = db_path.absolute().as_uri() + "?mode=ro"
    return sqlite3.connect(uri, uri=True, timeout=10.0)


def _iso_from_ms(ms: int) -> str:
    if not ms:
        return ""
    try:
        return datetime.datetime.fromtimestamp(ms / 1000.0).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return ""


def _parse_sql_dt_ms(dt_str: str) -> int:
    if not dt_str or dt_str.startswith("0001-"):
        return 0
    try:
        s = dt_str.strip().replace(" ", "T")
        if s.endswith("+00:00"):
            s = s[:-6] + "+00:00"
        # Trim sub-microsecond nanoseconds for Python fromisoformat
        if "." in s:
            head, tail = s.split(".", 1)
            tz = ""
            for sep in ("+", "-"):
                idx = tail.find(sep)
                if idx != -1:
                    tz = tail[idx:]
                    tail = tail[:idx]
                    break
            else:
                if tail.endswith("Z"):
                    tz = "+00:00"
                    tail = tail[:-1]
            tail = (tail + "000000")[:6]
            s = f"{head}.{tail}{tz}"
        dt = datetime.datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return int(dt.timestamp() * 1000)
    except Exception:
        return 0


@dataclass
class SessionPaths:
    source: str  # "orca" | "antigravity"
    key: str  # "orca:<orca_session_id>" | "antigravity:<conv_id>"
    title: str
    conv_id: str
    agy_db: str
    conv_summaries_db: str
    transcript: str
    transcript_full: str
    chunks_transcript: str
    chunks_transcript_full: str
    steps_dir: str
    agyhub_summaries_pb: str = ""
    chapter_titles_pb: str = ""
    orca_session_id: str = ""
    orca_epoch: str = ""
    orca_db: str = ""
    slot_hash: str = ""
    workspace: str = ""

    def to_dict(self) -> Dict:
        return asdict(self)


def _read_agy_db_quick_stats(db_path: Path) -> Dict:
    res = {"step_count": 0, "min_idx": -1, "max_idx": -1, "last_ts_ms": 0}
    if not db_path.exists():
        return res
    try:
        conn = _ro_connect(db_path)
        try:
            row = conn.execute("SELECT COUNT(*), MIN(idx), MAX(idx) FROM steps").fetchone()
            if row and row[0]:
                res["step_count"] = int(row[0])
                res["min_idx"] = int(row[1]) if row[1] is not None else -1
                res["max_idx"] = int(row[2]) if row[2] is not None else -1
                mx = res["max_idx"]
                if mx >= 0:
                    meta_row = conn.execute("SELECT metadata FROM steps WHERE idx = ?", (mx,)).fetchone()
                    if meta_row and meta_row[0]:
                        sec, nanos = extract_step_timestamp(meta_row[0])
                        if sec > 0:
                            res["last_ts_ms"] = sec * 1000 + nanos // 1_000_000
        finally:
            conn.close()
    except Exception:
        pass
    return res


def discover_orca_sessions(orca_data_dir: Path = ORCA_DATA_DIR, check_live: bool = False) -> List[Dict]:
    sessions: List[Dict] = []
    orca_db = orca_data_dir / "agent-session-domain.db"
    agy_root = orca_data_dir / "agy-sessions"
    if not orca_db.exists() or not agy_root.exists():
        return sessions

    # Build conv_id -> slot_hash mapping
    conv_to_slot: Dict[str, str] = {}
    for slot_entry in agy_root.iterdir():
        if not slot_entry.is_dir():
            continue
        conv_dir = slot_entry / "conversations"
        if not conv_dir.is_dir():
            continue
        for f in conv_dir.iterdir():
            if f.is_file() and f.suffix == ".db":
                conv_to_slot[f.stem] = slot_entry.name

    live_pids_by_slot: Dict[str, bool] = {}
    if check_live:
        for p in find_conflicting_processes("orca"):
            if p["name"].lower() == "agy.exe":
                for slot in set(conv_to_slot.values()):
                    if slot in p["cmd_preview"]:
                        live_pids_by_slot[slot] = True

    for row in read_orca_session_records(orca_data_dir, provider="antigravity"):
        sid, rec = row["session_id"], row["record"]
        chain = rec.get("providerHandleChain")
        if not isinstance(chain, list) or not chain or not isinstance(chain[-1], dict):
            continue
        handle = chain[-1].get("handle")
        native_id = handle.get("nativeId") if isinstance(handle, dict) else None
        if not isinstance(native_id, str) or not native_id:
            continue
        slot = conv_to_slot.get(native_id, "")
        if not slot:
            continue

        slot_dir = agy_root / slot
        agy_db = slot_dir / "conversations" / f"{native_id}.db"
        if not agy_db.exists():
            continue

        logs_dir = slot_dir / "brain" / native_id / ".system_generated" / "logs"
        stats = _read_agy_db_quick_stats(agy_db)

        epoch = row["epoch"]
        try:
            mtime_ms = int(agy_db.stat().st_mtime * 1000)
        except FileNotFoundError:
            continue
        try:
            updated = int(rec.get("updatedAt") or 0)
        except (TypeError, ValueError, OverflowError):
            updated = 0
        last_ms = max(row["last_activity_at"], updated, stats["last_ts_ms"], mtime_ms)
        meta = rec.get("providerConversationTitle")
        title = str(rec.get("conversationName") or (meta.get("title") if isinstance(meta, dict) else "") or native_id[:8])
        location = rec.get("location")
        workspace = str(location.get("workspaceId") or "") if isinstance(location, dict) else ""
        if "::" in workspace:
            workspace = workspace.split("::", 1)[1]

        tr_path = logs_dir / "transcript.jsonl"
        tr_full_path = logs_dir / "transcript_full.jsonl"
        has_tr = tr_full_path.exists() or tr_path.exists()

        # Check live lease status
        lease = rec.get("lease") if isinstance(rec.get("lease"), dict) else {}
        is_live = live_pids_by_slot.get(slot, False) if check_live else (lease.get("claimStatus") == "live")

        paths = SessionPaths(
            source="orca",
            key=f"orca:{sid}",
            title=title,
            conv_id=native_id,
            agy_db=str(agy_db),
            conv_summaries_db=str(slot_dir / "conversation_summaries.db"),
            transcript=str(tr_path),
            transcript_full=str(tr_full_path),
            chunks_transcript=str(logs_dir / "chunks" / "transcript"),
            chunks_transcript_full=str(logs_dir / "chunks" / "transcript_full"),
            steps_dir=str(slot_dir / "brain" / native_id / ".system_generated" / "steps"),
            orca_session_id=sid,
            orca_epoch=epoch,
            orca_db=str(orca_db),
            slot_hash=slot,
            workspace=workspace,
        )

        sessions.append({
            "key": paths.key,
            "source": "orca",
            "title": title,
            "conv_id": native_id,
            "orca_session_id": sid,
            "orca_epoch": epoch,
            "orca_item_count": row["item_count"],
            "orca_last_seq": row["last_sequence"],
            "slot_hash": slot,
            "step_count": stats["step_count"],
            "max_step_idx": stats["max_idx"],
            "db_size": agy_db.stat().st_size,
            "last_modified_ms": last_ms,
            "last_modified": _iso_from_ms(last_ms),
            "workspace": workspace,
            "has_transcript": has_tr,
            "is_live": is_live,
            "paths": paths.to_dict(),
        })
    return sessions


def discover_standalone_sessions(agy_data_dir: Path = AGY_DATA_DIR, check_live: bool = False) -> List[Dict]:
    sessions: List[Dict] = []
    conv_dir = agy_data_dir / "conversations"
    if not conv_dir.exists():
        return sessions

    summaries_map: Dict[str, Dict] = {}
    sum_db = agy_data_dir / "conversation_summaries.db"
    if sum_db.exists():
        try:
            cs = _ro_connect(sum_db)
            try:
                for row in cs.execute(
                    "SELECT conversation_id, title, preview, step_count, last_modified_time, workspace_uris, status "
                    "FROM conversation_summaries"
                ):
                    summaries_map[row[0]] = {
                        "title": row[1] or "",
                        "preview": row[2] or "",
                        "step_count": int(row[3] or 0),
                        "last_modified_time": row[4] or "",
                        "workspace_uris": row[5] or "",
                        "status": row[6] or "",
                    }
            finally:
                cs.close()
        except Exception:
            pass

    app_live = False
    if check_live:
        app_live = len(find_conflicting_processes("antigravity")) > 0

    for db_file in conv_dir.iterdir():
        if not db_file.is_file() or db_file.suffix != ".db":
            continue
        conv_id = db_file.stem
        info = summaries_map.get(conv_id, {})
        stats = _read_agy_db_quick_stats(db_file)
        logs_dir = agy_data_dir / "brain" / conv_id / ".system_generated" / "logs"
        tr_path = logs_dir / "transcript.jsonl"
        tr_full_path = logs_dir / "transcript_full.jsonl"

        mtime_ms = int(db_file.stat().st_mtime * 1000)
        dt_ms = _parse_sql_dt_ms(info.get("last_modified_time", ""))
        last_ms = max(dt_ms, stats["last_ts_ms"], mtime_ms)

        title = info.get("title") or (info.get("preview") or "")[:40] or conv_id[:8]
        workspace = ""
        raw_ws = info.get("workspace_uris", "")
        if raw_ws:
            try:
                ws_list = json.loads(raw_ws)
                if ws_list:
                    from urllib.parse import unquote
                    workspace = unquote(ws_list[0].replace("file:///", ""))
            except Exception:
                workspace = raw_ws

        ct_pb = agy_data_dir / "chapter_titles" / f"{conv_id}.pb"
        hub_pb = agy_data_dir / "agyhub_summaries_proto.pb"

        paths = SessionPaths(
            source="antigravity",
            key=f"antigravity:{conv_id}",
            title=title,
            conv_id=conv_id,
            agy_db=str(db_file),
            conv_summaries_db=str(sum_db),
            transcript=str(tr_path),
            transcript_full=str(tr_full_path),
            chunks_transcript=str(logs_dir / "chunks" / "transcript"),
            chunks_transcript_full=str(logs_dir / "chunks" / "transcript_full"),
            steps_dir=str(agy_data_dir / "brain" / conv_id / ".system_generated" / "steps"),
            agyhub_summaries_pb=str(hub_pb) if hub_pb.exists() else "",
            chapter_titles_pb=str(ct_pb) if ct_pb.exists() else "",
            workspace=workspace,
        )

        sessions.append({
            "key": paths.key,
            "source": "antigravity",
            "title": title,
            "conv_id": conv_id,
            "orca_session_id": "",
            "orca_epoch": "",
            "orca_item_count": 0,
            "orca_last_seq": 0,
            "slot_hash": "",
            "step_count": stats["step_count"],
            "max_step_idx": stats["max_idx"],
            "db_size": db_file.stat().st_size,
            "last_modified_ms": last_ms,
            "last_modified": _iso_from_ms(last_ms),
            "workspace": workspace,
            "has_transcript": tr_full_path.exists() or tr_path.exists(),
            "is_live": app_live if check_live else (info.get("status") == "CASCADE_RUN_STATUS_RUNNING"),
            "paths": paths.to_dict(),
        })
    return sessions


def list_all_sessions(
    orca_data_dir: Path = ORCA_DATA_DIR,
    agy_data_dir: Path = AGY_DATA_DIR,
    check_live: bool = False,
    include_codex: bool = True,
    refresh_codex: bool = False,
) -> List[Dict]:
    items = discover_orca_sessions(orca_data_dir, check_live=check_live) + discover_standalone_sessions(
        agy_data_dir, check_live=check_live
    )
    if include_codex:
        items.extend(list_codex_sessions(force_refresh=refresh_codex))
    items.sort(key=lambda x: x.get("last_modified_ms", 0), reverse=True)
    return items


def find_session_by_key(
    key: str,
    orca_data_dir: Path = ORCA_DATA_DIR,
    agy_data_dir: Path = AGY_DATA_DIR,
) -> Optional[Dict]:
    if key.startswith("codex:"):
        return find_codex_session(key[6:])
    for s in list_all_sessions(orca_data_dir, agy_data_dir, check_live=False, include_codex=False):
        if s["key"] == key:
            return s
    return None
