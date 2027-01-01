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
    ORCA_EXE,
    SNAPSHOTS_DIR,
    ensure_dirs,
    find_conflicting_processes,
)
from engine.job_guard import job_file, managed_snapshot, operation_lock, operation_locks, validate_options
from engine.codex_engine import execute_codex_action  # noqa: E402
from engine.orca_journal import (  # noqa: E402
    apply_orca_journal_cutoff,
    create_orca_only_snapshot,
    resolve_orca_codex_cutoff,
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
        timeout=10,
        creationflags=CREATE_NO_WINDOW if os.name == "nt" else 0,
    )


def _force_stop_remaining(pids: List[int], source: str) -> None:
    if not pids:
        return
    id_str = ",".join(str(int(x)) for x in pids if int(x) > 0)
    if not id_str:
        return
    # A PID can be reused during the grace period. Recheck the executable.
    names = "'Orca','agy'" if source == "orca" else "'Antigravity','language_server'"
    ps = (f"Get-Process -Id {id_str} -ErrorAction SilentlyContinue | "
          f"Where-Object {{ $_.ProcessName -in @({names}) }} | Stop-Process -Force -ErrorAction SilentlyContinue")
    subprocess.run(
        ["powershell", "-NoProfile", "-Command", ps],
        capture_output=True,
        timeout=10,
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
    expected = job_file(job_path.stem)
    if job_path.resolve() != expected.resolve():
        raise ValueError("只能运行任务目录中的任务文件")
    with operation_lock("job", job_path.stem):
        state = json.loads(job_path.read_text(encoding="utf-8"))
        if state.get("phase") != "queued" or state.get("job_id") != job_path.stem:
            raise ValueError("任务已执行或编号无效")
        try:
            validate_options(state)
            if state["action"] not in ("truncate", "clean_zombies", "codex_orca_truncate", "restore_snapshot"):
                raise ValueError("未知手术类型")
            if state["action"] == "restore_snapshot":
                _verify_snapshot_job(state)
            sources = (state["source"],)
            if state["action"] == "codex_orca_truncate":
                if state["source"] != "orca":
                    raise ValueError("该动作需要 Orca · Codex 会话")
                sources = ("codex", "orca")
            with operation_locks(*sources):
                _execute(job_path, state)
        except Exception as exc:
            _fail(job_path, state, exc)


def _verify_snapshot_job(state):
    manifest = managed_snapshot(state["snapshot_dir"], local_cli=state.get("local_cli") is True)
    if manifest["paths"] != state["paths"] or manifest["source"] != state["source"]:
        raise ValueError("快照信息已变化，请重新确认。")


def _fail(job_path, state, exc):
    state.update(phase="error", ok=False, error=str(exc),
                 finished_at=datetime.datetime.now().isoformat(timespec="seconds"))
    if "codex_result" in state:
        _log(job_path, state, "Codex 已完成，Orca 同步未确认。请先检查两端与快照，不要直接重试。")
    _log(job_path, state, f"手术中止：{exc}")


def _execute(job_path: Path, state: Dict) -> None:
    source = state["source"]
    action = state.get("action", "truncate")
    close_mode = state.get("close_mode", "auto")  # "auto" | "manual"
    auto_restart = bool(state.get("auto_restart", True))
    paths = state.get("paths") or {}
    slot_hash = paths.get("slot_hash") or None
    backup_root = Path(state.get("backup_root") or SNAPSHOTS_DIR)

    # 1. Stop or wait for host process exit
    procs = find_conflicting_processes(source, slot_hash=slot_hash, strict=True)
    if procs:
        if close_mode == "auto":
            state["phase"] = "stopping"
            _log(job_path, state, f"检测到 {len(procs)} 个占用进程，正在发送优雅关闭信号…")
            # Wait briefly so caller (e.g. Orca plugin UI) finishes launching browser view cleanly
            time.sleep(1.5)
            _request_graceful_close(source, slot_hash or "")
            deadline = time.monotonic() + 12.0
            while time.monotonic() < deadline:
                procs = find_conflicting_processes(source, slot_hash=slot_hash, strict=True)
                if not procs:
                    break
                time.sleep(0.6)
            if procs:
                pids = [p["pid"] for p in procs]
                _log(job_path, state, f"仍有 {len(procs)} 个后台残留进程（PID: {pids}），正在强制结束…")
                _force_stop_remaining(pids, source)
                deadline2 = time.monotonic() + 8.0
                while time.monotonic() < deadline2:
                    procs = find_conflicting_processes(source, slot_hash=slot_hash, strict=True)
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
            deadline = time.monotonic() + 300.0
            while time.monotonic() < deadline:
                procs = find_conflicting_processes(source, slot_hash=slot_hash, strict=True)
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
    if find_conflicting_processes(source, slot_hash=slot_hash, strict=True):
        raise RuntimeError("目标进程重新出现，已在写入前中止。")

    # 2. Only truncation and cleanup create a new snapshot.
    if action == "restore_snapshot":
        state["phase"] = "executing"
        _log(job_path, state, "正在核对快照并恢复文件，恢复前不会另存快照。")
    else:
        state["phase"] = "backing_up"
        _log(job_path, state, f"开始执行 {action}（先自动存静止态完整快照再动刀）…")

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

    elif action == "codex_orca_truncate":
        state["phase"] = "backing_up"
        _log(job_path, state, "正在保存静止态 Orca 数据库完整快照…")
        keep_turns = int(state["keep_turns"])
        make_backup = bool(state.get("make_backup", False))
        sync_orca = bool(state.get("sync_orca", True))
        expected_turn_ids = list(state.get("expected_turn_ids") or [])
        # Resolve the journal boundary before the first irreversible operation.
        # apply_orca_journal_cutoff checks the same plan again under a write lock.
        orca_plan = None
        if sync_orca and expected_turn_ids and paths.get("orca_db") and paths.get("orca_epoch"):
            kept_ids = expected_turn_ids[:keep_turns]
            removed_ids = expected_turn_ids[keep_turns:]
            orca_plan = resolve_orca_codex_cutoff(
                paths["orca_db"],
                paths["orca_session_id"],
                paths["orca_epoch"],
                paths["conv_id"],
                kept_ids,
                removed_ids,
            )

        snap = create_orca_only_snapshot(
            paths,
            label=f"auto-orca-codex_to{keep_turns}",
            backup_root=backup_root,
            extra_meta={"keep_turns": keep_turns, "conv_id": paths.get("conv_id", "")},
        )
        state["snapshot"] = snap
        state["phase"] = "executing"
        _log(job_path, state, f"正在通过官方 Codex App Server 原地截断至第 {keep_turns} 轮…")
        codex_res = execute_codex_action(
            paths["conv_id"],
            keep_turns=keep_turns,
            mode="revert",
            make_backup=make_backup,
            expected_turn_ids=expected_turn_ids or None,
        )
        state["codex_result"] = codex_res
        orca_ic = None
        orca_deleted = 0
        if orca_plan is not None:
            if orca_plan.get("found") and int(orca_plan.get("delete_items") or 0) > 0:
                orca_deleted = int(orca_plan["delete_items"])
                _log(job_path, state, f"正在同步清理 Orca 聊天流（切除 {orca_deleted} 项）…")
                orca_ic = apply_orca_journal_cutoff(
                    paths["orca_db"],
                    paths["orca_session_id"],
                    paths["orca_epoch"],
                    orca_plan,
                    int(time.time() * 1000),
                )
            else:
                _log(job_path, state, "Orca 聊天流里无超出红线的旧气泡，无需裁切 Orca 数据库。")
        res = {
            "ok": True,
            "snapshot": snap,
            "codex": codex_res,
            "orca_deleted_items": orca_deleted,
            "orca_integrity_check": orca_ic,
        }

    elif action == "restore_snapshot":
        state["phase"] = "executing"
        _verify_snapshot_job(state)
        snap_dir = state["snapshot_dir"]
        res = restore_snapshot(snap_dir, dry_run=False)
    else:
        raise ValueError(f"Unknown job action: {action}")

    state.pop("codex_result", None)
    state.pop("snapshot", None)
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


def main() -> None:
    ensure_dirs()
    parser = argparse.ArgumentParser(description="Detached Context Surgeon Job Runner")
    parser.add_argument("--job", required=True, help="Path to job JSON file")
    args = parser.parse_args()
    run_job(Path(args.job))


if __name__ == "__main__":
    main()
