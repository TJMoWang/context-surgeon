"""JSON CLI entry point for Context Surgeon (used by Orca plugin worker & automation)."""

from __future__ import annotations

import argparse
import datetime
import json
import os
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Dict

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from engine.config import (  # noqa: E402
    CREATE_NEW_PROCESS_GROUP,
    DETACHED_PROCESS,
    JOBS_DIR,
    SNAPSHOTS_DIR,
    ensure_dirs,
    find_conflicting_processes,
    get_python_exe,
)
from engine.discovery import find_session_by_key, list_all_sessions  # noqa: E402
from engine.surgeon import create_snapshot, list_snapshots, truncate_session, clean_zombie_chunks  # noqa: E402
from engine.turns import check_health, load_session_turns  # noqa: E402


def launch_detached_job(payload: Dict) -> Dict:
    """Create a job JSON and spawn engine/detached_runner.py completely detached."""
    ensure_dirs()
    action = payload.get("action", "truncate")
    close_mode = payload.get("close_mode", "auto")
    auto_restart = bool(payload.get("auto_restart", True))

    if action in ("truncate", "clean_zombies"):
        key = payload.get("key", "")
        session = find_session_by_key(key)
        if not session:
            raise ValueError(f"找不到会话：{key}")
        paths = session["paths"]
        source = session["source"]
        title = session["title"]
    elif action == "restore_snapshot":
        snap_dir = Path(payload.get("snapshot_dir", ""))
        mf_path = snap_dir / "SNAPSHOT.json"
        if not mf_path.exists():
            raise FileNotFoundError(f"快照不存在：{snap_dir}")
        mf = json.loads(mf_path.read_text(encoding="utf-8"))
        paths = mf.get("paths") or {}
        source = mf.get("source", "antigravity")
        title = mf.get("title", snap_dir.name)
    else:
        raise ValueError(f"不支持的动作：{action}")

    job_id = datetime.datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]
    job_path = JOBS_DIR / f"{job_id}.json"
    job_state: Dict = {
        "job_id": job_id,
        "action": action,
        "source": source,
        "title": title,
        "session_key": paths.get("key", ""),
        "paths": paths,
        "close_mode": close_mode,
        "auto_restart": auto_restart,
        "backup_root": str(SNAPSHOTS_DIR),
        "phase": "queued",
        "ok": None,
        "logs": [f"[{datetime.datetime.now().strftime('%H:%M:%S')}] 任务已创建，等待脱离执行器接手…"],
        "created_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "updated_at": datetime.datetime.now().isoformat(timespec="seconds"),
    }
    if action == "truncate":
        job_state["keep_max_step"] = int(payload["keep_max_step"])
        job_state["sync_orca"] = bool(payload.get("sync_orca", True))
    elif action == "restore_snapshot":
        job_state["snapshot_dir"] = str(Path(payload["snapshot_dir"]))

    job_path.write_text(json.dumps(job_state, ensure_ascii=False, indent=2), encoding="utf-8")

    runner = str(ROOT / "engine" / "detached_runner.py")
    py_exe = get_python_exe()
    flags = (DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP) if os.name == "nt" else 0
    subprocess.Popen(
        [py_exe, runner, "--job", str(job_path)],
        cwd=str(ROOT),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        creationflags=flags,
    )
    return {"ok": True, "job_id": job_id, "job_path": str(job_path), "source": source, "session_key": paths.get("key", "")}


def get_job_status(job_id: str) -> Dict:
    safe_id = Path(job_id).name
    p = JOBS_DIR / f"{safe_id}.json"
    if not p.exists():
        return {"ok": False, "error": f"找不到任务：{safe_id}"}
    return json.loads(p.read_text(encoding="utf-8"))


def out_json(obj: object) -> None:
    # Write UTF-8 bytes directly to stdout buffer to avoid Windows console codepage issues
    sys.stdout.buffer.write((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))
    sys.stdout.buffer.flush()


def main() -> None:
    parser = argparse.ArgumentParser(description="Context Surgeon JSON CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("list-sessions")

    p_detail = sub.add_parser("detail")
    p_detail.add_argument("--key", required=True)

    p_health = sub.add_parser("health")
    p_health.add_argument("--key", required=True)

    p_prev = sub.add_parser("preview")
    p_prev.add_argument("--key", required=True)
    p_prev.add_argument("--keep-max-step", type=int, required=True)
    p_prev.add_argument("--no-sync-orca", action="store_true")

    p_snaps = sub.add_parser("list-snapshots")
    p_snaps.add_argument("--key", default="")

    p_mk = sub.add_parser("create-snapshot")
    p_mk.add_argument("--key", required=True)
    p_mk.add_argument("--label", default="manual")

    p_job = sub.add_parser("launch-job")
    p_job.add_argument("--payload-json", required=True)

    p_jst = sub.add_parser("job-status")
    p_jst.add_argument("--id", required=True)

    p_cz = sub.add_parser("preview-zombies")
    p_cz.add_argument("--key", required=True)

    args = parser.parse_args()
    try:
        if args.cmd == "list-sessions":
            sessions = list_all_sessions(check_live=False)
            live_orca = len(find_conflicting_processes("orca")) > 0
            live_agy = len(find_conflicting_processes("antigravity")) > 0
            out_json({"ok": True, "sessions": sessions, "live": {"orca": live_orca, "antigravity": live_agy}})
        elif args.cmd == "detail":
            s = find_session_by_key(args.key)
            if not s:
                out_json({"ok": False, "error": f"找不到会话：{args.key}"})
                return
            turns = load_session_turns(s["paths"])
            health = check_health(s["paths"])
            snaps = list_snapshots(session_key=args.key)
            out_json({"ok": True, "session": s, "timeline": turns, "health": health, "snapshots": snaps})
        elif args.cmd == "health":
            s = find_session_by_key(args.key)
            if not s:
                out_json({"ok": False, "error": f"找不到会话：{args.key}"})
                return
            out_json({"ok": True, "health": check_health(s["paths"])})
        elif args.cmd == "preview":
            s = find_session_by_key(args.key)
            if not s:
                out_json({"ok": False, "error": f"找不到会话：{args.key}"})
                return
            res = truncate_session(
                s["paths"],
                keep_max_step=args.keep_max_step,
                sync_orca=not args.no_sync_orca,
                dry_run=True,
            )
            out_json({"ok": True, "preview": res})
        elif args.cmd == "preview-zombies":
            s = find_session_by_key(args.key)
            if not s:
                out_json({"ok": False, "error": f"找不到会话：{args.key}"})
                return
            res = clean_zombie_chunks(s["paths"], dry_run=True)
            out_json({"ok": True, "preview": res})
        elif args.cmd == "list-snapshots":
            snaps = list_snapshots(session_key=args.key or None)
            out_json({"ok": True, "snapshots": snaps})
        elif args.cmd == "create-snapshot":
            s = find_session_by_key(args.key)
            if not s:
                out_json({"ok": False, "error": f"找不到会话：{args.key}"})
                return
            snap = create_snapshot(s["paths"], label=args.label, backup_root=SNAPSHOTS_DIR)
            out_json({"ok": True, "snapshot": snap})
        elif args.cmd == "launch-job":
            payload = json.loads(args.payload_json)
            out_json(launch_detached_job(payload))
        elif args.cmd == "job-status":
            out_json(get_job_status(args.id))
    except Exception as exc:
        out_json({"ok": False, "error": str(exc)})
        sys.exit(1)


if __name__ == "__main__":
    main()
