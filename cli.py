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
    SNAPSHOTS_DIR,
    ensure_dirs,
    find_conflicting_processes,
    get_python_exe,
)
from engine.job_guard import job_file, managed_snapshot, operation_lock, validate_options
from engine.surgeon import delete_snapshot
from engine.adapters import (  # noqa: E402
    create_snapshot as adapter_create_snapshot,
    find_session_by_key,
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
from engine.detectors import (  # noqa: E402
    get_judge_config,
    judge_turns_batch,
    save_judge_config,
)


def launch_detached_job(payload: Dict, *, local_cli: bool = False) -> Dict:
    """Create a job JSON and spawn engine/detached_runner.py completely detached."""
    validate_options(payload)
    ensure_dirs()
    action = payload.get("action", "truncate")
    close_mode = payload.get("close_mode", "auto")
    auto_restart = bool(payload.get("auto_restart", True))

    if action in ("truncate", "clean_zombies", "codex_orca_truncate"):
        key = payload.get("key", "")
        session = find_session_by_key(key)
        if not session:
            raise ValueError(f"找不到会话：{key}")
        paths = session["paths"]
        source = session["source"]
        title = session["title"]
        if action == "codex_orca_truncate":
            if source != "orca" or session.get("harness") != "codex":
                raise ValueError("该动作需要 Orca · Codex 会话")
            ids = payload.get("expected_turn_ids")
            if payload.get("sync_orca", True) and (not ids or int(payload["keep_turns"]) >= len(ids)):
                raise ValueError("同步截断需要有效的预览轮次，请重新预览")
        elif not paths.get("agy_db") or source not in ("antigravity", "orca"):
            raise ValueError("该动作需要 Antigravity 会话")
    elif action == "restore_snapshot":
        snap_dir = Path(payload.get("snapshot_dir", ""))
        mf = managed_snapshot(str(snap_dir), local_cli=local_cli)
        paths = mf.get("paths") or {}
        source = mf.get("source", "antigravity")
        title = mf.get("title", snap_dir.name)
    else:
        raise ValueError(f"不支持的动作：{action}")

    job_id = datetime.datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]
    job_path = job_file(job_id)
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
    elif action == "codex_orca_truncate":
        job_state["keep_turns"] = int(payload["keep_turns"])
        job_state["make_backup"] = bool(payload.get("make_backup", False))
        job_state["sync_orca"] = bool(payload.get("sync_orca", True))
        job_state["expected_turn_ids"] = list(payload.get("expected_turn_ids") or [])
    elif action == "restore_snapshot":
        job_state["snapshot_dir"] = str(snap_dir.absolute())
        job_state["local_cli"] = local_cli

    with job_path.open("x", encoding="utf-8") as out:
        json.dump(job_state, out, ensure_ascii=False, indent=2)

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
    p = job_file(job_id)
    if not p.exists():
        return {"ok": False, "error": f"找不到任务：{job_id}"}
    return json.loads(p.read_text(encoding="utf-8"))


def out_json(obj: object) -> None:
    # Write UTF-8 bytes directly to stdout buffer to avoid Windows console codepage issues
    sys.stdout.buffer.write((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))
    sys.stdout.buffer.flush()


def main() -> None:
    parser = argparse.ArgumentParser(description="Context Surgeon JSON CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_list = sub.add_parser("list-sessions")
    p_list.add_argument("--refresh", action="store_true")

    p_detail = sub.add_parser("detail")
    p_detail.add_argument("--key", required=True)

    p_health = sub.add_parser("health")
    p_health.add_argument("--key", required=True)

    p_prev = sub.add_parser("preview")
    p_prev.add_argument("--key", required=True)
    p_prev.add_argument("--keep-max-step", type=int, default=0)
    p_prev.add_argument("--keep-turns", type=int, default=0)
    p_prev.add_argument("--mode", default="revert")
    p_prev.add_argument("--no-sync-orca", action="store_true")

    p_cexe = sub.add_parser("codex-execute")
    p_cexe.add_argument("--payload-json", required=True)

    p_copen = sub.add_parser("codex-open")
    p_copen.add_argument("--id", required=True)

    p_onative = sub.add_parser("open-native")
    p_onative.add_argument("--key", required=True)

    p_jcfg = sub.add_parser("judge-config")
    p_jcfg.add_argument("--set-json", default="", help="Use - to read JSON from stdin. Never put API keys in arguments.")

    p_jrun = sub.add_parser("judge-run")
    p_jrun.add_argument("--payload-json", required=True)

    p_snaps = sub.add_parser("list-snapshots")
    p_snaps.add_argument("--key", default="")

    p_mk = sub.add_parser("create-snapshot")
    p_mk.add_argument("--key", required=True)
    p_mk.add_argument("--label", default="manual")

    p_rm = sub.add_parser("delete-snapshot")
    p_rm.add_argument("--dir", required=True)

    p_job = sub.add_parser("launch-job")
    p_job.add_argument("--payload-json", required=True)

    p_jst = sub.add_parser("job-status")
    p_jst.add_argument("--id", required=True)

    p_cz = sub.add_parser("preview-zombies")
    p_cz.add_argument("--key", required=True)

    args = parser.parse_args()
    try:
        if args.cmd == "list-sessions":
            sessions = list_all_sessions(check_live=False, refresh_codex=args.refresh)
            live_orca = len(find_conflicting_processes("orca")) > 0
            live_agy = len(find_conflicting_processes("antigravity")) > 0
            live_codex = len(find_codex_processes()) > 0
            out_json({
                "ok": True,
                "sessions": sessions,
                "live": {
                    "orca": live_orca,
                    "antigravity": live_agy,
                    "codex": live_codex,
                    "codex_available": bool(find_codex_exe()),
                },
            })
        elif args.cmd == "detail":
            detail = adapter_get_detail(args.key)
            out_json({"ok": True, **detail})
        elif args.cmd == "health":
            out_json({"ok": True, "health": adapter_get_health(args.key)})
        elif args.cmd == "preview":
            params = {
                "keep_max_step": args.keep_max_step,
                "keep_turns": args.keep_turns or args.keep_max_step,
                "mode": args.mode,
                "sync_orca": not args.no_sync_orca,
            }
            res = adapter_preview(args.key, params)
            out_json({"ok": True, "preview": res})
        elif args.cmd == "codex-execute":
            payload = json.loads(args.payload_json)
            validate_options(payload)
            try:
                with operation_lock("codex"):
                    res = execute_codex_action(
                        str(payload.get("id") or payload.get("conv_id") or ""),
                        keep_turns=int(payload["keep_turns"]),
                        mode=str(payload.get("mode") or "revert"),
                        make_backup=bool(payload.get("make_backup", False)),
                        restore_archived=bool(payload.get("restore_archived", False)),
                        expected_turn_ids=payload.get("expected_turn_ids"),
                    )
                out_json(res)
            except CodexCutError as ce:
                out_json({"ok": False, "code": ce.code, "error": str(ce)})
                sys.exit(1)
        elif args.cmd == "codex-open":
            out_json(open_codex_thread(args.id))
        elif args.cmd == "open-native":
            out_json(adapter_open_native(args.key))
        elif args.cmd == "judge-config":
            if args.set_json:
                supplied = json.load(sys.stdin) if args.set_json == "-" else json.loads(args.set_json)
                if args.set_json != "-" and supplied.get("api_key"):
                    raise ValueError("请用 --set-json - 从标准输入读取密钥。")
                cfg = save_judge_config(supplied)
            else:
                cfg = get_judge_config(include_probe=True)
            out_json({"ok": True, "config": cfg})
        elif args.cmd == "judge-run":
            payload = json.loads(args.payload_json)
            target = payload.get("confirmed_base_url")
            if not isinstance(target, str) or not target.strip():
                raise ValueError("请先确认 AI 复检的发送地址。")
            key = str(payload.get("key") or "")
            detail = adapter_get_detail(key)
            turns = (detail.get("timeline") or {}).get("turns") or []
            res = judge_turns_batch(
                turns,
                turn_indices=payload.get("turn_indices"),
                max_turns=payload.get("max_turns"),
                confirmed_base_url=target,
            )
            out_json(res)
        elif args.cmd == "preview-zombies":
            res = adapter_preview(args.key, {"action": "clean_zombies"})
            out_json({"ok": True, "preview": res})
        elif args.cmd == "list-snapshots":
            snaps = adapter_list_snapshots(args.key or None)
            out_json({"ok": True, "snapshots": snaps})
        elif args.cmd == "create-snapshot":
            snap = adapter_create_snapshot(args.key, label=args.label)
            out_json({"ok": True, "snapshot": snap})
        elif args.cmd == "delete-snapshot":
            out_json(delete_snapshot(args.dir))
        elif args.cmd == "launch-job":
            payload = json.loads(args.payload_json)
            out_json(launch_detached_job(payload, local_cli=True))
        elif args.cmd == "job-status":
            out_json(get_job_status(args.id))
    except Exception as exc:
        out_json({"ok": False, "error": str(exc)})
        sys.exit(1)


if __name__ == "__main__":
    main()
