"""Detached runner that safely stops host app (or waits for manual exit), runs surgery, verifies, and relaunches."""

from __future__ import annotations

import argparse
import datetime
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Dict, List

# Ensure parent folder is importable when launched directly
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from engine.config import (  # noqa: E402
    ANTIGRAVITY_EXE,
    CREATE_NEW_PROCESS_GROUP,
    CREATE_NO_WINDOW,
    DETACHED_PROCESS,
    JOBS_DIR,
    ORCA_EXE,
    SNAPSHOTS_DIR,
    ensure_dirs,
    find_conflicting_processes,
)
from engine.surgeon import clean_zombie_chunks, restore_snapshot, truncate_session  # noqa: E402


def _now_str() -> str:
    return datetime.datetime.now().strftime("%H:%M:%S")


def _write_job(job_path: Path, state: Dict) -> None:
    tmp = job_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, job_path)


def _log(job_path: Path, state: Dict, msg: str) -> None:
    state.setdefault("logs", []).append(f"[{_now_str()}] {msg}")
    state["updated_at"] = datetime.datetime.now().isoformat(timespec="seconds")
    _write_job(job_path, state)


def _request_graceful_close(source: str, slot_hash: str = "") -> None:
    """Attempt graceful CloseMainWindow on target desktop app first."""
    proc_name = "Orca" if source == "orca" else "Antigravity"
    ps = (
        f"$procs = Get-Process -Name '{proc_name}' -ErrorAction SilentlyContinue; "
        "foreach ($p in $procs) { try { if ($p.MainWindowHandle -ne 0) { [void]$p.CloseMainWindow() } } catch {} }"
    )
    subprocess.run(
        ["powershell", "-NoProfile", "-Command", ps],
        capture_output=True,
        creationflags=CREATE_NO_WINDOW if os.name == "nt" else 0,
    )


def _force_stop_remaining(pids: List[int]) -> None:
    if not pids:
        return
    id_str = ",".join(str(int(x)) for x in pids if int(x) > 0)
    if not id_str:
        return
    ps = f"Stop-Process -Id {id_str} -Force -ErrorAction SilentlyContinue"
    subprocess.run(
        ["powershell", "-NoProfile", "-Command", ps],
        capture_output=True,
        creationflags=CREATE_NO_WINDOW if os.name == "nt" else 0,
    )


def _relaunch_app(source: str) -> bool:
    exe = ORCA_EXE if source == "orca" else ANTIGRAVITY_EXE
    if not Path(exe).exists():
        return False
    flags = (DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP) if os.name == "nt" else 0
    subprocess.Popen([exe], close_fds=True, creationflags=flags)
    return True


def run_job(job_path: Path) -> None:
    state = json.loads(job_path.read_text(encoding="utf-8"))
    source = state.get("source", "antigravity")
    action = state.get("action", "truncate")
    close_mode = state.get("close_mode", "auto")  # "auto" | "manual"
    auto_restart = bool(state.get("auto_restart", True))
    paths = state.get("paths") or {}
    slot_hash = paths.get("slot_hash") or None
    backup_root = Path(state.get("backup_root") or SNAPSHOTS_DIR)

    try:
        # 1. Stop or wait for host process exit
        procs = find_conflicting_processes(source, slot_hash=slot_hash)
        if procs:
            if close_mode == "auto":
                state["phase"] = "stopping"
                _log(job_path, state, f"检测到 {len(procs)} 个占用进程，正在发送优雅关闭信号…")
                # Wait briefly so caller (e.g. Orca plugin UI) finishes launching browser view cleanly
                time.sleep(1.5)
                _request_graceful_close(source, slot_hash or "")
                deadline = time.time() + 12.0
                while time.time() < deadline:
                    procs = find_conflicting_processes(source, slot_hash=slot_hash)
                    if not procs:
                        break
                    time.sleep(0.6)
                if procs:
                    pids = [p["pid"] for p in procs]
                    _log(job_path, state, f"仍有 {len(procs)} 个后台残留进程（PID: {pids}），正在强制结束…")
                    _force_stop_remaining(pids)
                    deadline2 = time.time() + 8.0
                    while time.time() < deadline2:
                        procs = find_conflicting_processes(source, slot_hash=slot_hash)
                        if not procs:
                            break
                        time.sleep(0.5)
                if procs:
                    state["remaining_processes"] = procs
                    raise RuntimeError(f"未能完全退出目标进程，中止操作以保护数据：{procs}")
                _log(job_path, state, "已检测到目标进程退出。")
            else:
                state["phase"] = "waiting_manual_exit"
                _log(job_path, state, f"等待手动完全退出 {'Orca' if source == 'orca' else 'Antigravity'}（超时 300 秒）…")
                deadline = time.time() + 300.0
                while time.time() < deadline:
                    procs = find_conflicting_processes(source, slot_hash=slot_hash)
                    state["remaining_processes"] = procs
                    if not procs:
                        break
                    _write_job(job_path, state)
                    time.sleep(1.0)
                if procs:
                    raise RuntimeError("等待手动退出超时（300 秒），已安全中止且未改动任何文件。")
                state["remaining_processes"] = []
                _log(job_path, state, "已检测到目标进程完全退出，准备执行离线手术。")
        else:
            _log(job_path, state, "未检测到占用进程。")

        # Small settle delay for OS to flush WAL file handles
        time.sleep(0.8)

        # 2. Only truncation and cleanup create a new snapshot.
        if action == "restore_snapshot":
            state["phase"] = "executing"
            _log(job_path, state, "正在核对快照并恢复文件，恢复前不会另存快照。")
        else:
            state["phase"] = "backing_up"
            _log(job_path, state, f"开始执行 {action}（先自动存快照）…")

        if action == "truncate":
            state["phase"] = "executing"
            keep_max_step = int(state["keep_max_step"])
            sync_orca = bool(state.get("sync_orca", True))
            res = truncate_session(
                paths,
                keep_max_step=keep_max_step,
                sync_orca=sync_orca,
                dry_run=False,
                backup_root=backup_root,
                skip_backup=False,
                label="auto-truncate",
            )
        elif action == "clean_zombies":
            state["phase"] = "executing"
            res = clean_zombie_chunks(
                paths,
                dry_run=False,
                backup_root=backup_root,
                skip_backup=False,
            )
        elif action == "restore_snapshot":
            state["phase"] = "executing"
            snap_dir = state["snapshot_dir"]
            res = restore_snapshot(snap_dir, dry_run=False)
        else:
            raise ValueError(f"Unknown job action: {action}")

        state["result"] = res
        _log(job_path, state, f"{action} 已完成。")

        # 3. Relaunch app if requested
        if auto_restart:
            state["phase"] = "restarting"
            _log(job_path, state, f"正在重新拉起 {'Orca' if source == 'orca' else 'Antigravity'}…")
            relaunched = _relaunch_app(source)
            state["relaunched"] = relaunched
            _log(job_path, state, "已发起重启，稍候片刻即可回到原会话。" if relaunched else "未找到可执行文件，请手动打开。")

        state["phase"] = "done"
        state["ok"] = True
        state["finished_at"] = datetime.datetime.now().isoformat(timespec="seconds")
        _write_job(job_path, state)
    except Exception as exc:
        state["phase"] = "error"
        state["ok"] = False
        state["error"] = str(exc)
        state["finished_at"] = datetime.datetime.now().isoformat(timespec="seconds")
        _log(job_path, state, f"手术中止：{exc}")


def main() -> None:
    ensure_dirs()
    parser = argparse.ArgumentParser(description="Detached Context Surgeon Job Runner")
    parser.add_argument("--job", required=True, help="Path to job JSON file")
    args = parser.parse_args()
    run_job(Path(args.job))


if __name__ == "__main__":
    main()
