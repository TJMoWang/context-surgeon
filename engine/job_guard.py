"""Trust boundaries shared by the local web service, CLI and detached worker."""

from __future__ import annotations

import json
import os
import re
from contextlib import ExitStack, contextmanager
from pathlib import Path

from .config import AGY_DATA_DIR, JOBS_DIR, ORCA_DATA_DIR, SNAPSHOTS_DIR


class BusyError(RuntimeError):
    pass


@contextmanager
def operation_lock(source: str, job_id: str = ""):
    """Serialize writers of each shared store, including separate CLI processes.

    The OS releases the lease even if the worker exits unexpectedly. Keep the
    lock file in place: unlinking it could give another process a different inode.
    """
    if source == "job":
        source = job_file(job_id).stem
    elif source not in ("antigravity", "orca", "codex"):
        raise ValueError("未知的会话来源")
    JOBS_DIR.mkdir(parents=True, exist_ok=True)
    with (JOBS_DIR / f".{source}.lock").open("a+b") as handle:
        try:
            if os.name == "nt":
                import msvcrt
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise BusyError(f"无法取得 {source} 写锁，请确认没有其他手术在运行。") from exc
        yield


@contextmanager
def operation_locks(*sources: str):
    """Acquire each store once, in name order; unwind even on partial acquisition."""
    with ExitStack() as stack:
        for source in sorted(set(sources)):
            stack.enter_context(operation_lock(source))
        yield


def job_file(job_id: str) -> Path:
    if not isinstance(job_id, str) or not re.fullmatch(r"[0-9]{8}-[0-9]{6}-[0-9a-f]{6}", job_id):
        raise ValueError("任务编号无效")
    path = JOBS_DIR / f"{job_id}.json"
    if path.resolve().parent != JOBS_DIR.resolve() or path.is_symlink():
        raise ValueError("任务路径无效")
    return path


def validate_options(payload: dict) -> None:
    """Never coerce a nonempty 'false' string to True or truncate a float."""
    if not isinstance(payload, dict):
        raise ValueError("请求必须为 JSON 对象")
    for key in ("auto_restart", "make_backup", "restore_archived", "sync_orca"):
        if key in payload and type(payload[key]) is not bool:
            raise ValueError(f"{key} 必须是布尔值")
    for key, minimum in (("keep_max_step", 0), ("keep_turns", 1)):
        if key in payload:
            value = payload[key]
            if isinstance(value, str) and re.fullmatch("[0-9]+", value):
                value = int(value)
            if type(value) is not int or value < minimum:
                raise ValueError(f"{key} 必须是大于等于 {minimum} 的整数")
    ids = payload.get("expected_turn_ids")
    if ids is not None and (not isinstance(ids, list) or
                            any(not isinstance(i, str) or not i.strip() for i in ids) or
                            len(set(ids)) != len(ids)):
        raise ValueError("预览轮次编号无效，请重新预览")
    if payload.get("close_mode", "auto") not in ("auto", "manual"):
        raise ValueError("无效的退出模式")


def _inside(raw, root: Path) -> Path:
    path = Path(raw)
    if ".." in path.parts:
        raise ValueError("快照路径越界")
    root_res = root.resolve()
    resolved = path.resolve()
    if not resolved.is_relative_to(root_res):
        raise ValueError("快照路径越界")
    return resolved


def managed_snapshot_for_delete(folder: str) -> tuple[Path, dict]:
    """Validate a disk snapshot directory strictly under SNAPSHOTS_DIR for deletion."""
    if not isinstance(folder, str) or not folder.strip():
        raise ValueError("快照路径无效")
    raw = Path(folder)
    if ".." in raw.parts or raw.is_symlink():
        raise ValueError("快照路径越界")
    root = SNAPSHOTS_DIR.resolve()
    directory = _inside(folder, SNAPSHOTS_DIR)
    if directory == root or directory.parent != root or directory.is_symlink():
        raise ValueError("请选择快照保险箱中的具体快照目录")
    if not directory.is_dir():
        raise FileNotFoundError("快照不存在或已被删除")
    manifest_path = _inside(directory / "SNAPSHOT.json", directory)
    if not manifest_path.is_file() or manifest_path.is_symlink():
        raise ValueError("快照缺少有效的 SNAPSHOT.json 清单")
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("source") not in ("antigravity", "orca"):
        raise ValueError("快照来源无效")
    return directory, data


def managed_snapshot(folder: str, *, local_cli: bool = False) -> dict:
    """Web restores use listed folders. A local CLI can also select a moved backup."""
    if local_cli:
        directory = Path(folder).resolve()
    else:
        directory = _inside(folder, SNAPSHOTS_DIR)
        if directory.parent != SNAPSHOTS_DIR.resolve():
            raise ValueError("请选择快照列表中的目录")
    manifest = _inside(directory / "SNAPSHOT.json", directory)
    data = json.loads(manifest.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("source") not in ("antigravity", "orca"):
        raise ValueError("快照来源无效")
    paths, files = data.get("paths"), data.get("files")
    if not isinstance(paths, dict) or not isinstance(files, list) or not files:
        raise ValueError("快照清单不完整")
    root = ORCA_DATA_DIR if data["source"] == "orca" else AGY_DATA_DIR
    allowed = set()
    chunks = set()
    for key in ("agy_db", "conv_summaries_db", "orca_db", "agyhub_summaries_pb",
                "chapter_titles_pb", "transcript", "transcript_full",
                "chunks_transcript", "chunks_transcript_full", "steps_dir"):
        if not paths.get(key):
            continue
        dest = _inside(paths[key], root)
        if dest == root.resolve():
            raise ValueError("快照目标目录无效")
        if key.startswith("chunks_"):
            chunks.add(dest)
        elif key.endswith("_db"):
            for suffix in ("", "-wal", "-shm"):
                allowed.add(_inside(str(paths[key]) + suffix, root))
        elif key != "steps_dir":
            allowed.add(dest)
    for entry in files:
        dest = _inside(entry["src"], root)
        if dest not in allowed and dest.parent not in chunks:
            raise ValueError("快照文件与会话路径不匹配")
        rel = Path(entry["rel"])
        if rel.anchor or not rel.name:
            raise ValueError("快照文件路径无效")
        _inside(directory / rel, directory)
    for name in data.get("archived_step_dirs") or []:
        if not isinstance(name, str) or not name.isdecimal() or not paths.get("steps_dir"):
            raise ValueError("快照分步目录无效")
        _inside(directory / "archived_step_dirs" / name, directory)
    return data
