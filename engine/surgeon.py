"""Atomic context truncation, zombie-chunk cleanup, snapshot creation, and rollback engine."""

from __future__ import annotations

import datetime
import hashlib
import json
import os
import re
import shutil
import sqlite3
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from urllib.parse import unquote

from .config import CHUNK_SIZE, SNAPSHOTS_DIR
from .proto_wire import (
    extract_step_timestamp,
    parse_executor_metadata_step,
    parse_gen_metadata_steps,
    patch_agyhub_summaries_pb,
    patch_chapter_titles_pb,
    patch_raw_summary_blob,
)
from .turns import inspect_orca_continued_outside

STEP_DASH_RE = re.compile(r"step-(\d+)")
STEP_COLON_RE = re.compile(r":(?:turn:)?step:(\d+)$")


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _format_sql_dt(sec: int, nanos: int) -> str:
    if sec <= 0:
        return "0001-01-01 00:00:00+00:00"
    dt = datetime.datetime.fromtimestamp(sec, datetime.timezone.utc)
    if nanos > 0:
        frac = f"{nanos:09d}".rstrip("0") or "0"
        return f"{dt.strftime('%Y-%m-%d %H:%M:%S')}.{frac}+00:00"
    return f"{dt.strftime('%Y-%m-%d %H:%M:%S')}+00:00"


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".surgeon.tmp")
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, path)


def _rebuild_chunks(jsonl_path: Path, chunks_dir: Path, chunk_size: int = CHUNK_SIZE) -> int:
    data = jsonl_path.read_bytes()
    chunks_dir.mkdir(parents=True, exist_ok=True)
    for name in os.listdir(chunks_dir):
        if name.endswith(".jsonl"):
            (chunks_dir / name).unlink()
    num_chunks = (len(data) + chunk_size - 1) // chunk_size if data else 0
    for i in range(num_chunks):
        chunk_data = data[i * chunk_size : (i + 1) * chunk_size]
        (chunks_dir / f"{i:08d}.jsonl").write_bytes(chunk_data)
    rebuilt_files = sorted(n for n in os.listdir(chunks_dir) if n.endswith(".jsonl"))
    concat = b"".join((chunks_dir / n).read_bytes() for n in rebuilt_files)
    if concat != data or _sha256_bytes(concat) != _sha256_bytes(data):
        raise RuntimeError(f"Chunk rebuild parity verification failed for {chunks_dir}")
    return len(rebuilt_files)


def _copy_sqlite_with_sidecars(src: Path, dst: Path) -> List[Dict]:
    recorded: List[Dict] = []
    if not src.exists():
        return recorded
    dst.parent.mkdir(parents=True, exist_ok=True)
    for suf in ("", "-wal", "-shm"):
        s = Path(str(src) + suf)
        if s.exists():
            d = Path(str(dst) + suf)
            shutil.copy2(s, d)
            recorded.append({
                "src": str(s),
                "rel": str(d.relative_to(dst.parent.parent)),
                "size": d.stat().st_size,
                "sha256": _sha256_file(d),
            })
    return recorded


def _remove_wal_shm(db_path: Path) -> None:
    for suf in ("-wal", "-shm"):
        p = Path(str(db_path) + suf)
        if p.exists():
            p.unlink()


def _sanitize_label(label: str) -> str:
    cleaned = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff_-]+", "_", (label or "manual").strip())
    return cleaned[:40] or "snapshot"


def create_snapshot(
    paths: Dict,
    label: str = "manual",
    backup_root: Path = SNAPSHOTS_DIR,
    extra_meta: Optional[Dict] = None,
) -> Dict:
    """Create a complete verifiable snapshot of all DBs, .pb indices, transcripts, and chunks."""
    backup_root = Path(backup_root)
    backup_root.mkdir(parents=True, exist_ok=True)
    ts = datetime.datetime.now().strftime("%Y%m%d-%H%M%S-%f")[:19]
    source = paths.get("source", "antigravity")
    conv_id = paths.get("conv_id", "unknown")
    snap_name = f"{ts}_{source}_{conv_id[:8]}_{_sanitize_label(label)}"
    snap_dir = backup_root / snap_name
    snap_dir.mkdir(parents=True, exist_ok=True)

    files: List[Dict] = []

    # 1. Antigravity conversation DB + summaries DB
    files.extend(_copy_sqlite_with_sidecars(Path(paths["agy_db"]), snap_dir / "agy" / Path(paths["agy_db"]).name))
    if paths.get("conv_summaries_db"):
        p_cs = Path(paths["conv_summaries_db"])
        if p_cs.exists():
            files.extend(_copy_sqlite_with_sidecars(p_cs, snap_dir / "agy" / p_cs.name))

    # 2. Standalone protobuf indices
    if paths.get("agyhub_summaries_pb"):
        p_hub = Path(paths["agyhub_summaries_pb"])
        if p_hub.exists():
            d_hub = snap_dir / "agy" / p_hub.name
            d_hub.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(p_hub, d_hub)
            files.append({"src": str(p_hub), "rel": str(d_hub.relative_to(snap_dir)), "size": d_hub.stat().st_size, "sha256": _sha256_file(d_hub)})
    if paths.get("chapter_titles_pb"):
        p_ct = Path(paths["chapter_titles_pb"])
        if p_ct.exists():
            d_ct = snap_dir / "agy" / "chapter_titles" / p_ct.name
            d_ct.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(p_ct, d_ct)
            files.append({"src": str(p_ct), "rel": str(d_ct.relative_to(snap_dir)), "size": d_ct.stat().st_size, "sha256": _sha256_file(d_ct)})

    # 3. Transcripts + chunks
    for key in ("transcript", "transcript_full"):
        if paths.get(key):
            p_tr = Path(paths[key])
            if p_tr.exists():
                d_tr = snap_dir / "logs" / p_tr.name
                d_tr.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(p_tr, d_tr)
                files.append({"src": str(p_tr), "rel": str(d_tr.relative_to(snap_dir)), "size": d_tr.stat().st_size, "sha256": _sha256_file(d_tr)})

    for key, sub in (("chunks_transcript", "transcript"), ("chunks_transcript_full", "transcript_full")):
        if paths.get(key):
            p_cd = Path(paths[key])
            if p_cd.is_dir():
                d_cd = snap_dir / "chunks" / sub
                d_cd.mkdir(parents=True, exist_ok=True)
                for name in sorted(os.listdir(p_cd)):
                    sp = p_cd / name
                    if sp.is_file():
                        dp = d_cd / name
                        shutil.copy2(sp, dp)
                        files.append({"src": str(sp), "rel": str(dp.relative_to(snap_dir)), "size": dp.stat().st_size, "sha256": _sha256_file(dp)})

    # 4. Orca DB
    if source == "orca" and paths.get("orca_db"):
        p_odb = Path(paths["orca_db"])
        if p_odb.exists():
            files.extend(_copy_sqlite_with_sidecars(p_odb, snap_dir / "orca" / p_odb.name))

    manifest = {
        "id": snap_name,
        "created_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "label": label,
        "source": source,
        "session_key": paths.get("key", ""),
        "title": paths.get("title", ""),
        "conv_id": conv_id,
        "paths": paths,
        "files": files,
        "archived_step_dirs": [],
        "extra": extra_meta or {},
    }
    (snap_dir / "SNAPSHOT.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return {
        "id": snap_name,
        "dir": str(snap_dir),
        "created_at": manifest["created_at"],
        "file_count": len(files),
        "total_size": sum(f["size"] for f in files),
    }


def list_snapshots(backup_root: Path = SNAPSHOTS_DIR, session_key: Optional[str] = None) -> List[Dict]:
    root = Path(backup_root)
    if not root.exists():
        return []
    out: List[Dict] = []
    for entry in sorted(root.iterdir(), reverse=True):
        if not entry.is_dir():
            continue
        mf = entry / "SNAPSHOT.json"
        if not mf.exists():
            continue
        try:
            data = json.loads(mf.read_text(encoding="utf-8"))
        except Exception:
            continue
        if session_key and data.get("session_key") != session_key:
            continue
        files = data.get("files") or []
        out.append({
            "id": data.get("id", entry.name),
            "dir": str(entry),
            "created_at": data.get("created_at", ""),
            "label": data.get("label", ""),
            "source": data.get("source", ""),
            "session_key": data.get("session_key", ""),
            "title": data.get("title", ""),
            "conv_id": data.get("conv_id", ""),
            "file_count": len(files),
            "total_size": sum(int(f.get("size", 0)) for f in files),
            "archived_step_dir_count": len(data.get("archived_step_dirs") or []),
            "extra": data.get("extra") or {},
        })
    return out


def _extract_step_from_orca_item_id(item_id: str, native_id: str) -> Optional[int]:
    if not native_id or native_id not in item_id:
        return None
    dec1 = unquote(item_id)
    dec2 = unquote(dec1)
    m = STEP_DASH_RE.search(dec2)
    if m:
        return int(m.group(1))
    m2 = STEP_COLON_RE.search(dec1)
    if m2:
        return int(m2.group(1))
    return None


def resolve_orca_cutoff(
    orca_db_path: str | Path,
    orca_session_id: str,
    orca_epoch: str,
    native_id: str,
    keep_max_step: int,
) -> Dict:
    """Resolve the exact Orca journal_items ordinal/sequence corresponding to keep_max_step."""
    uri = "file:" + str(orca_db_path).replace("\\", "/") + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=15.0)
    try:
        rows = conn.execute(
            "SELECT ordinal, sequence, item_id, kind, message_role, payload_json "
            "FROM journal_items WHERE session_id=? AND epoch=? ORDER BY ordinal",
            (orca_session_id, orca_epoch),
        ).fetchall()
        if not rows:
            return {"found": False, "reason": "no_journal_items"}

        keep_max_ord = None
        first_native_ord = None
        anchor_preview = ""
        anchor_role = ""

        for ord_val, seq_val, item_id, kind, role, payload_json in rows:
            step_num = _extract_step_from_orca_item_id(str(item_id), native_id)
            if step_num is None:
                continue
            if first_native_ord is None:
                first_native_ord = int(ord_val)
            if step_num <= keep_max_step:
                keep_max_ord = int(ord_val)
                anchor_role = str(role or kind or "")
                try:
                    p = json.loads(payload_json)
                    txt = "".join(
                        b.get("text", "")
                        for b in p.get("body", {}).get("blocks", [])
                        if b.get("type") == "text"
                    )
                    anchor_preview = txt.replace("\n", " ")[:140]
                except Exception:
                    anchor_preview = ""

        if keep_max_ord is None:
            if first_native_ord is not None and first_native_ord > 1:
                keep_max_ord = first_native_ord - 1
                anchor_role = "pre-native"
            else:
                return {"found": False, "reason": "no_anchor_before_step"}

        # Compute max sequence <= keep_max_ord
        keep_max_seq = 0
        del_item_ids: List[str] = []
        del_msg_ids: List[str] = []
        for ord_val, seq_val, item_id, _kind, _role, _pj in rows:
            if int(ord_val) <= keep_max_ord:
                if int(seq_val) > keep_max_seq:
                    keep_max_seq = int(seq_val)
            else:
                iid = str(item_id)
                del_item_ids.append(iid)
                if iid.startswith("orca:"):
                    del_msg_ids.append(iid[5:])

        del_events_cnt = conn.execute(
            "SELECT COUNT(*) FROM journal_events WHERE session_id=? AND sequence > ?",
            (orca_session_id, keep_max_seq),
        ).fetchone()[0]

        # Extract the last kept user prompt preview for agent_session_records.lastTurn
        last_user_preview = ""
        for ord_val, _seq_val, _iid, kind, role, pj in reversed(rows):
            if int(ord_val) <= keep_max_ord and kind == "message" and role == "user":
                try:
                    p = json.loads(pj)
                    last_user_preview = "".join(
                        b.get("text", "")
                        for b in p.get("body", {}).get("blocks", [])
                        if b.get("type") == "text"
                    )[:200]
                except Exception:
                    pass
                break

        return {
            "found": True,
            "keep_max_ordinal": keep_max_ord,
            "keep_max_sequence": keep_max_seq,
            "delete_items": len(del_item_ids),
            "delete_events": int(del_events_cnt),
            "delete_msg_ids": len(del_msg_ids),
            "anchor_role": anchor_role,
            "anchor_preview": anchor_preview,
            "last_user_preview": last_user_preview,
            "_del_item_ids": del_item_ids,
            "_del_msg_ids": del_msg_ids,
        }
    finally:
        conn.close()


def _dedupe_and_filter_jsonl(
    jsonl_path: Path, keep_max_step: int
) -> Tuple[List[str], int, int]:
    """Keep latest entry per step_index for step_index <= keep_max_step, preserving order.

    Returns (kept_lines, total_raw_lines, removed_count).
    """
    raw_lines = jsonl_path.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)
    by_idx: Dict[int, str] = {}
    for ln in raw_lines:
        stripped = ln.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except Exception:
            continue
        sidx = obj.get("step_index")
        if isinstance(sidx, int) and sidx <= keep_max_step:
            if not ln.endswith("\n"):
                ln += "\n"
            by_idx[sidx] = ln
    kept = [by_idx[k] for k in sorted(by_idx.keys())]
    return kept, len(raw_lines), len(raw_lines) - len(kept)


def _compute_gen_and_exec_cutoffs(conn: sqlite3.Connection, keep_max_step: int) -> Tuple[List[int], List[int]]:
    """Return lists of gen_metadata.idx and executor_metadata.idx to DELETE."""
    gen_del: List[int] = []
    for gidx, gdata in conn.execute("SELECT idx, data FROM gen_metadata ORDER BY idx"):
        if not gdata:
            continue
        slist, last_s = parse_gen_metadata_steps(gdata)
        if (slist and any(s > keep_max_step for s in slist)) or (
            last_s is not None and last_s > keep_max_step
        ):
            gen_del.append(int(gidx))

    exec_del: List[int] = []
    for eidx, edata in conn.execute("SELECT idx, data FROM executor_metadata ORDER BY idx"):
        if not edata:
            continue
        sref, _eid = parse_executor_metadata_step(edata)
        if sref is not None and sref > keep_max_step:
            exec_del.append(int(eidx))
    return gen_del, exec_del


def truncate_session(
    paths: Dict,
    keep_max_step: int,
    sync_orca: bool = True,
    dry_run: bool = True,
    backup_root: Path = SNAPSHOTS_DIR,
    skip_backup: bool = False,
    label: str = "before-truncate",
) -> Dict:
    """Preview or atomically execute an in-place truncation keeping steps <= keep_max_step."""
    agy_db = Path(paths["agy_db"])
    if not agy_db.exists():
        raise FileNotFoundError(f"Conversation DB not found: {agy_db}")

    uri_ro = "file:" + str(agy_db).replace("\\", "/") + "?mode=ro"
    c_ro = sqlite3.connect(uri_ro, uri=True, timeout=15.0)
    try:
        cnt, mn, mx = c_ro.execute("SELECT COUNT(*), MIN(idx), MAX(idx) FROM steps").fetchone()
        total_steps = int(cnt or 0)
        max_idx = int(mx) if mx is not None else -1
        if keep_max_step < 0 or keep_max_step >= max_idx:
            raise ValueError(f"keep_max_step={keep_max_step} 必须在 0..{max_idx - 1} 之间")

        anchor_row = c_ro.execute(
            "SELECT idx, step_type, status, metadata FROM steps WHERE idx = ?",
            (keep_max_step,),
        ).fetchone()
        if not anchor_row:
            raise ValueError(f"Anchor step {keep_max_step} not found in DB")
        mod_sec, mod_nanos = extract_step_timestamp(anchor_row[3])
        if mod_sec <= 0:
            mod_sec = int(datetime.datetime.now(datetime.timezone.utc).timestamp())

        last_user_row = c_ro.execute(
            "SELECT idx, metadata FROM steps WHERE idx <= ? AND step_type = 14 ORDER BY idx DESC LIMIT 1",
            (keep_max_step,),
        ).fetchone()
        if last_user_row:
            last_user_idx = int(last_user_row[0])
            user_sec, user_nanos = extract_step_timestamp(last_user_row[1])
        else:
            last_user_idx = -1
            user_sec, user_nanos = 0, 0

        steps_del_cnt = int(
            c_ro.execute("SELECT COUNT(*) FROM steps WHERE idx > ?", (keep_max_step,)).fetchone()[0]
        )
        gen_del_ids, exec_del_ids = _compute_gen_and_exec_cutoffs(c_ro, keep_max_step)
        keep_step_count = int(
            c_ro.execute("SELECT COUNT(*) FROM steps WHERE idx <= ?", (keep_max_step,)).fetchone()[0]
        )
    finally:
        c_ro.close()

    # Plan orphan step dirs
    steps_dir = Path(paths["steps_dir"]) if paths.get("steps_dir") else None
    orphan_dirs: List[str] = []
    if steps_dir and steps_dir.is_dir():
        for name in os.listdir(steps_dir):
            if name.isdigit() and int(name) > keep_max_step:
                orphan_dirs.append(name)
        orphan_dirs.sort(key=int)

    # Plan transcript deletions
    tr_plan = {}
    for key in ("transcript", "transcript_full"):
        if not paths.get(key):
            continue
        p = Path(paths[key])
        if p.is_file():
            kept, total_l, rm_l = _dedupe_and_filter_jsonl(p, keep_max_step)
            tr_plan[key] = {"total": total_l, "keep": len(kept), "remove": rm_l}

    # Plan standalone FTS & chapter_titles
    fts_del_cnt = 0
    sum_db = Path(paths["conv_summaries_db"]) if paths.get("conv_summaries_db") else None
    has_fts = False
    conv_id = paths["conv_id"]
    if sum_db and sum_db.is_file():
        cs_ro = sqlite3.connect("file:" + str(sum_db).replace("\\", "/") + "?mode=ro", uri=True, timeout=10.0)
        try:
            has_fts = bool(
                cs_ro.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='conversations_fts'"
                ).fetchone()
            )
            if has_fts:
                fts_del_cnt = int(
                    cs_ro.execute(
                        "SELECT COUNT(*) FROM conversations_fts WHERE conversation_id=? AND chunk_index >= 0 AND chunk_last_step > ?",
                        (conv_id, keep_max_step),
                    ).fetchone()[0]
                )
        finally:
            cs_ro.close()

    chapter_del_cnt = 0
    ct_pb = Path(paths.get("chapter_titles_pb", "")) if paths.get("chapter_titles_pb") else None
    if ct_pb and ct_pb.exists():
        try:
            _new_ct, _kept_ct, chapter_del_cnt = patch_chapter_titles_pb(ct_pb.read_bytes(), keep_max_step)
        except Exception:
            chapter_del_cnt = 0

    # Plan Orca cutoff
    orca_plan: Optional[Dict] = None
    if paths.get("source") == "orca" and sync_orca and paths.get("orca_db") and paths.get("orca_epoch"):
        orca_plan = resolve_orca_cutoff(
            paths["orca_db"],
            paths["orca_session_id"],
            paths["orca_epoch"],
            conv_id,
            keep_max_step,
        )

    preview = {
        "dry_run": dry_run,
        "source": paths.get("source"),
        "session_key": paths.get("key"),
        "conv_id": conv_id,
        "total_steps_before": total_steps,
        "keep_max_step": keep_max_step,
        "keep_step_count": keep_step_count,
        "last_user_step_idx": last_user_idx,
        "delete_steps": steps_del_cnt,
        "delete_gen_metadata": len(gen_del_ids),
        "delete_executor_metadata": len(exec_del_ids),
        "delete_fts_rows": fts_del_cnt,
        "delete_chapters": chapter_del_cnt,
        "orphan_step_dirs": orphan_dirs,
        "transcripts": tr_plan,
        "orca": (
            {k: v for k, v in orca_plan.items() if not k.startswith("_")}
            if orca_plan
            else None
        ),
        "has_agyhub_pb": bool(paths.get("agyhub_summaries_pb") and Path(paths["agyhub_summaries_pb"]).exists()),
        "has_chapter_pb": bool(ct_pb and ct_pb.exists()),
    }

    if dry_run:
        return preview

    # === APPLY PHASE ===
    snap_info = None
    if not skip_backup:
        snap_info = create_snapshot(
            paths,
            label=f"{label}_to{keep_max_step}",
            backup_root=backup_root,
            extra_meta={"keep_max_step": keep_max_step, "before_steps": total_steps},
        )
        preview["snapshot"] = snap_info

    # 1. Truncate Antigravity conversation DB
    c1 = sqlite3.connect(str(agy_db), timeout=30.0)
    try:
        with c1:
            c1.execute("DELETE FROM steps WHERE idx > ?", (keep_max_step,))
            if gen_del_ids:
                ph = ",".join("?" * len(gen_del_ids))
                c1.execute(f"DELETE FROM gen_metadata WHERE idx IN ({ph})", gen_del_ids)
            if exec_del_ids:
                ph = ",".join("?" * len(exec_del_ids))
                c1.execute(f"DELETE FROM executor_metadata WHERE idx IN ({ph})", exec_del_ids)
        c1.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        ic1 = c1.execute("PRAGMA integrity_check").fetchone()[0]
        if ic1 != "ok":
            raise RuntimeError(f"integrity_check failed on {agy_db}: {ic1}")
        after_cnt, after_max = c1.execute("SELECT COUNT(*), MAX(idx) FROM steps").fetchone()
        if int(after_max) != keep_max_step or int(after_cnt) != keep_step_count:
            raise RuntimeError(f"Post-truncate DB mismatch: count={after_cnt}, max={after_max}")
    finally:
        c1.close()

    # 2. Update conversation_summaries.db (+ raw_summary + conversations_fts)
    mod_sql_dt = _format_sql_dt(mod_sec, mod_nanos)
    user_sql_dt = _format_sql_dt(user_sec, user_nanos)
    if sum_db and sum_db.is_file():
        cs = sqlite3.connect(str(sum_db), timeout=30.0)
        try:
            row = cs.execute(
                "SELECT raw_summary FROM conversation_summaries WHERE conversation_id = ?",
                (conv_id,),
            ).fetchone()
            new_blob = None
            if row and row[0]:
                new_blob = patch_raw_summary_blob(
                    bytes(row[0]),
                    step_count=keep_step_count,
                    last_user_step_idx=last_user_idx,
                    mod_sec=mod_sec,
                    mod_nanos=mod_nanos,
                    user_sec=user_sec,
                    user_nanos=user_nanos,
                )
            with cs:
                if row is not None:
                    cs.execute(
                        """
                        UPDATE conversation_summaries
                        SET step_count = ?,
                            last_user_input_step_index = ?,
                            last_modified_time = ?,
                            last_user_input_time = ?,
                            raw_summary = ?
                        WHERE conversation_id = ?
                        """,
                        (keep_step_count, last_user_idx, mod_sql_dt, user_sql_dt, new_blob, conv_id),
                    )
                if has_fts:
                    # FTS5: delete stale chunks and rewrite metadata row (chunk_index = -1)
                    cs.execute(
                        "DELETE FROM conversations_fts WHERE conversation_id=? AND chunk_index >= 0 AND chunk_last_step > ?",
                        (conv_id, keep_max_step),
                    )
                    meta_row = cs.execute(
                        "SELECT conversation_id, chunk_index, chunk_first_step, chunk_last_step, "
                        "last_modified_time, step_count, last_step_created_at, archived, "
                        "user_step_byte_offsets, agent_step_byte_offsets, title, workspace, project, user_body, agent_body "
                        "FROM conversations_fts WHERE conversation_id=? AND chunk_index = -1",
                        (conv_id,),
                    ).fetchone()
                    if meta_row:
                        cs.execute(
                            "DELETE FROM conversations_fts WHERE conversation_id=? AND chunk_index = -1",
                            (conv_id,),
                        )
                        new_meta = list(meta_row)
                        new_meta[4] = mod_sql_dt
                        new_meta[5] = keep_step_count
                        new_meta[6] = mod_sql_dt
                        cs.execute(
                            "INSERT INTO conversations_fts ("
                            "conversation_id, chunk_index, chunk_first_step, chunk_last_step, "
                            "last_modified_time, step_count, last_step_created_at, archived, "
                            "user_step_byte_offsets, agent_step_byte_offsets, title, workspace, project, user_body, agent_body"
                            ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            new_meta,
                        )
            cs.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            ic_cs = cs.execute("PRAGMA integrity_check").fetchone()[0]
            if ic_cs != "ok":
                raise RuntimeError(f"integrity_check failed on {sum_db}: {ic_cs}")
        finally:
            cs.close()

    # 3. Update standalone agyhub_summaries_proto.pb
    hub_pb_str = paths.get("agyhub_summaries_pb", "")
    if hub_pb_str and Path(hub_pb_str).exists():
        hub_pb = Path(hub_pb_str)
        patched_hub, updated = patch_agyhub_summaries_pb(
            hub_pb.read_bytes(),
            conv_id=conv_id,
            step_count=keep_step_count,
            last_user_step_idx=last_user_idx,
            mod_sec=mod_sec,
            mod_nanos=mod_nanos,
            user_sec=user_sec,
            user_nanos=user_nanos,
        )
        if updated:
            _atomic_write_bytes(hub_pb, patched_hub)
        preview["agyhub_pb_updated"] = updated

    # 4. Update standalone chapter_titles/<conv_id>.pb
    if ct_pb and ct_pb.exists():
        new_ct, kept_ct, rm_ct = patch_chapter_titles_pb(ct_pb.read_bytes(), keep_max_step)
        if rm_ct > 0:
            if new_ct is None:
                ct_pb.unlink()
            else:
                _atomic_write_bytes(ct_pb, new_ct)
        preview["chapters_kept"] = kept_ct
        preview["chapters_removed"] = rm_ct

    # 5. Truncate transcripts + rebuild 102,400B chunks with byte-exact SHA-256 verification
    rebuilt_info = {}
    for pkey, ckey in (
        ("transcript", "chunks_transcript"),
        ("transcript_full", "chunks_transcript_full"),
    ):
        if not paths.get(pkey):
            continue
        tp = Path(paths[pkey])
        cp = Path(paths[ckey]) if paths.get(ckey) else None
        if tp.is_file():
            kept_lines, _tot, _rm = _dedupe_and_filter_jsonl(tp, keep_max_step)
            out_bytes = "".join(kept_lines).encode("utf-8")
            _atomic_write_bytes(tp, out_bytes)
            chunk_cnt = _rebuild_chunks(tp, cp, chunk_size=CHUNK_SIZE) if cp else 0
            rebuilt_info[pkey] = {"lines": len(kept_lines), "bytes": len(out_bytes), "chunks": chunk_cnt}
    preview["rebuilt_transcripts"] = rebuilt_info

    # 6. Archive orphan .system_generated/steps/<idx> directories into snapshot folder
    archived_names: List[str] = []
    if orphan_dirs and snap_info:
        arch_dir = Path(snap_info["dir"]) / "archived_step_dirs"
        arch_dir.mkdir(parents=True, exist_ok=True)
        for name in orphan_dirs:
            src_d = steps_dir / name
            if src_d.exists():
                shutil.move(str(src_d), str(arch_dir / name))
                archived_names.append(name)
        mf_path = Path(snap_info["dir"]) / "SNAPSHOT.json"
        if mf_path.exists():
            mf = json.loads(mf_path.read_text(encoding="utf-8"))
            mf["archived_step_dirs"] = archived_names
            mf_path.write_text(json.dumps(mf, ensure_ascii=False, indent=2), encoding="utf-8")

    # 7. Sync Orca agent-session-domain.db if requested
    if orca_plan and orca_plan.get("found"):
        sid = paths["orca_session_id"]
        epoch = paths["orca_epoch"]
        keep_ord = orca_plan["keep_max_ordinal"]
        keep_seq = orca_plan["keep_max_sequence"]
        del_item_ids = orca_plan["_del_item_ids"]
        del_msg_ids = orca_plan["_del_msg_ids"]
        mod_ms = mod_sec * 1000 + mod_nanos // 1_000_000

        oc = sqlite3.connect(paths["orca_db"], timeout=30.0)
        try:
            with oc:
                oc.execute(
                    "DELETE FROM journal_items WHERE session_id=? AND epoch=? AND ordinal > ?",
                    (sid, epoch, keep_ord),
                )
                oc.execute(
                    "DELETE FROM journal_events WHERE session_id=? AND sequence > ?",
                    (sid, keep_seq),
                )
                if del_item_ids:
                    for i in range(0, len(del_item_ids), 400):
                        batch = del_item_ids[i : i + 400]
                        ph = ",".join("?" * len(batch))
                        oc.execute(
                            f"DELETE FROM journal_submission_attempts WHERE session_id=? AND epoch=? AND item_id IN ({ph})",
                            (sid, epoch, *batch),
                        )
                        oc.execute(
                            f"DELETE FROM journal_rewind_checkpoints WHERE session_id=? AND item_id IN ({ph})",
                            (sid, *batch),
                        )
                        oc.execute(
                            f"DELETE FROM journal_item_aliases WHERE session_id=? AND epoch=? AND item_id IN ({ph})",
                            (sid, epoch, *batch),
                        )
                        oc.execute(
                            f"DELETE FROM journal_input_end_observations WHERE session_id=? AND epoch=? AND source_item_key IN ({ph})",
                            (sid, epoch, *batch),
                        )
                if del_msg_ids:
                    for i in range(0, len(del_msg_ids), 400):
                        batch = del_msg_ids[i : i + 400]
                        ph = ",".join("?" * len(batch))
                        oc.execute(
                            f"DELETE FROM journal_send_receipts WHERE session_id=? AND epoch=? AND message_id IN ({ph})",
                            (sid, epoch, *batch),
                        )
                oc.execute(
                    "DELETE FROM journal_outline_cache WHERE session_id=? AND epoch=?",
                    (sid, epoch),
                )
                oc.execute(
                    """
                    UPDATE journal_chat_state
                    SET last_sequence = ?,
                        retained_sequence = MIN(retained_sequence, ?),
                        queue_revision = CASE WHEN queue_revision > ? THEN ? ELSE queue_revision END,
                        accepted_handover_sequence = CASE WHEN accepted_handover_sequence > ? THEN ? ELSE accepted_handover_sequence END,
                        queue_failure_boundary = CASE WHEN queue_failure_boundary > ? THEN 0 ELSE queue_failure_boundary END,
                        derived_turn_item_id = NULL,
                        last_activity_at = ?
                    WHERE session_id = ? AND epoch = ?
                    """,
                    (keep_seq, keep_seq, keep_seq, keep_seq, keep_seq, keep_seq, keep_seq, mod_ms, sid, epoch),
                )
                rec_row = oc.execute(
                    "SELECT record_json FROM agent_session_records WHERE session_id=?",
                    (sid,),
                ).fetchone()
                if rec_row and rec_row[0]:
                    rec = json.loads(rec_row[0])
                    rec["updatedAt"] = mod_ms
                    rec["lastTurn"] = {
                        "state": "settled",
                        "at": mod_ms,
                        "outcome": "success",
                        "prompt": orca_plan.get("last_user_preview", ""),
                        "reply": orca_plan.get("anchor_preview", ""),
                    }
                    oc.execute(
                        "UPDATE agent_session_records SET record_json=? WHERE session_id=?",
                        (json.dumps(rec, ensure_ascii=False, separators=(",", ":")), sid),
                    )
            oc.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            ic_oc = oc.execute("PRAGMA integrity_check").fetchone()[0]
            if ic_oc != "ok":
                raise RuntimeError(f"integrity_check failed on Orca DB: {ic_oc}")
            preview["orca_integrity_check"] = ic_oc
        finally:
            oc.close()

    preview["integrity_check"] = "ok"
    return preview


def _parse_created_at_sec(cat: str) -> int:
    if not cat:
        return 0
    try:
        s = cat.replace("Z", "+00:00")
        return int(datetime.datetime.fromisoformat(s).timestamp())
    except Exception:
        return 0


def clean_zombie_chunks(
    paths: Dict,
    dry_run: bool = True,
    backup_root: Path = SNAPSHOTS_DIR,
    skip_backup: bool = False,
) -> Dict:
    """Remove duplicate zombie transcript lines whose timestamp doesn't match the live DB, and rebuild chunks/."""
    agy_db = Path(paths["agy_db"])
    uri_ro = "file:" + str(agy_db).replace("\\", "/") + "?mode=ro"
    conn = sqlite3.connect(uri_ro, uri=True, timeout=15.0)
    try:
        db_ts_by_idx: Dict[int, int] = {}
        for idx, meta in conn.execute("SELECT idx, metadata FROM steps ORDER BY idx"):
            sec, _ = extract_step_timestamp(meta)
            db_ts_by_idx[int(idx)] = sec
    finally:
        conn.close()

    report: Dict = {"dry_run": dry_run, "session_key": paths.get("key"), "db_steps": len(db_ts_by_idx), "files": {}}

    plans = []
    for pkey, ckey in (
        ("transcript", "chunks_transcript"),
        ("transcript_full", "chunks_transcript_full"),
    ):
        if not paths.get(pkey):
            continue
        tp = Path(paths[pkey])
        cp = Path(paths[ckey]) if paths.get(ckey) else None
        if not tp.is_file():
            continue
        raw_lines = tp.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)
        # Group lines by step_index
        grouped: Dict[int, List[Tuple[int, str, dict]]] = {}
        for lineno, ln in enumerate(raw_lines):
            try:
                obj = json.loads(ln.strip())
            except Exception:
                continue
            sidx = obj.get("step_index")
            if isinstance(sidx, int):
                grouped.setdefault(sidx, []).append((lineno, ln if ln.endswith("\n") else ln + "\n", obj))

        kept_lines: List[str] = []
        removed_info: List[Dict] = []
        for sidx in sorted(grouped.keys()):
            if sidx not in db_ts_by_idx:
                for _, _, obj in grouped[sidx]:
                    removed_info.append({"step_index": sidx, "created_at": obj.get("created_at", ""), "reason": "not_in_db"})
                continue
            cands = grouped[sidx]
            if len(cands) == 1:
                kept_lines.append(cands[0][1])
            else:
                target_sec = db_ts_by_idx[sidx]
                best = min(
                    cands,
                    key=lambda item: (abs(_parse_created_at_sec(str(item[2].get("created_at", ""))) - target_sec), -item[0]),
                )
                kept_lines.append(best[1])
                for item in cands:
                    if item is not best:
                        removed_info.append({
                            "step_index": sidx,
                            "created_at": item[2].get("created_at", ""),
                            "reason": "duplicate_timestamp_mismatch",
                        })

        report["files"][pkey] = {
            "total": len(raw_lines),
            "kept": len(kept_lines),
            "removed_zombies": len(removed_info),
            "removed_sample": removed_info[:5],
        }
        plans.append((pkey, tp, cp, kept_lines))

    # Check Orca continued-outside imported items (strict tail + current conv_id guard)
    orca_cleanup = None
    if paths.get("source") == "orca" and paths.get("orca_db") and Path(paths["orca_db"]).exists():
        sid = paths.get("orca_session_id", "")
        epoch = paths.get("orca_epoch", "")
        if sid and epoch:
            oc_info = inspect_orca_continued_outside(
                paths["orca_db"],
                sid,
                epoch,
                paths.get("conv_id", ""),
            )
            if oc_info["safe_to_auto_clean"]:
                orca_cleanup = {
                    "continued_outside_count": int(oc_info["continued_outside_count"]),
                    "first_fence0_ord": int(oc_info["first_fence0_ord"]),
                    "delete_fence0_items": int(oc_info["delete_fence0_items"]),
                    "delete_events_from_seq": int(oc_info["delete_events_from_seq"]),
                    "delete_events_count": int(oc_info["delete_events_count"]),
                    "rollback_seq": int(oc_info["rollback_seq"]),
                }
            elif oc_info["continued_outside"] > 0:
                report["orca_skipped_reason"] = "historical_or_non_tail"
                report["orca_guard_info"] = {
                    "non_fence0_after": oc_info["non_fence0_after"],
                    "matches_current_conv": oc_info["matches_current_conv"],
                    "is_tail": oc_info["is_tail"],
                }
    report["orca_cleanup"] = orca_cleanup

    if dry_run:
        return report

    if not skip_backup:
        report["snapshot"] = create_snapshot(paths, label="before-zombie-clean", backup_root=backup_root)

    for pkey, tp, cp, kept_lines in plans:
        out_bytes = "".join(kept_lines).encode("utf-8")
        _atomic_write_bytes(tp, out_bytes)
        chunks_cnt = _rebuild_chunks(tp, cp, chunk_size=CHUNK_SIZE)
        report["files"][pkey]["rebuilt_chunks"] = chunks_cnt
        report["files"][pkey]["sha256"] = _sha256_bytes(out_bytes)

    if orca_cleanup:
        sid = paths["orca_session_id"]
        epoch = paths["orca_epoch"]
        oc = sqlite3.connect(paths["orca_db"], timeout=30.0)
        try:
            with oc:
                oc.execute(
                    "DELETE FROM journal_items WHERE session_id=? AND epoch=? AND owner_fence = 0 AND ordinal >= ?",
                    (sid, epoch, orca_cleanup["first_fence0_ord"]),
                )
                oc.execute(
                    "DELETE FROM journal_events WHERE session_id=? AND sequence >= ?",
                    (sid, orca_cleanup["delete_events_from_seq"]),
                )
                oc.execute(
                    "DELETE FROM journal_outline_cache WHERE session_id=? AND epoch=?",
                    (sid, epoch),
                )
                rseq = orca_cleanup["rollback_seq"]
                oc.execute(
                    """
                    UPDATE journal_chat_state
                    SET last_sequence = ?,
                        retained_sequence = MIN(retained_sequence, ?),
                        queue_revision = CASE WHEN queue_revision > ? THEN ? ELSE queue_revision END,
                        queue_failure_boundary = 0,
                        derived_turn_item_id = NULL
                    WHERE session_id = ? AND epoch = ?
                    """,
                    (rseq, rseq, rseq, rseq, sid, epoch),
                )
            oc.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            ic_oc = oc.execute("PRAGMA integrity_check").fetchone()[0]
            if ic_oc != "ok":
                raise RuntimeError(f"Orca DB integrity_check failed after zombie cleanup: {ic_oc}")
            report["orca_cleanup"]["integrity_check"] = ic_oc
        finally:
            oc.close()

    return report


def restore_snapshot(snapshot_dir: str | Path, dry_run: bool = False) -> Dict:
    """Restore all backed-up files and archived step dirs from a snapshot folder."""
    sdir = Path(snapshot_dir)
    mf_path = sdir / "SNAPSHOT.json"
    if not mf_path.exists():
        raise FileNotFoundError(f"SNAPSHOT.json not found in {sdir}")
    mf = json.loads(mf_path.read_text(encoding="utf-8"))
    files = mf.get("files") or []
    paths = mf.get("paths") or {}

    # Verify all recorded files before clearing any live WAL or chunks.
    # Destinations come from the manifest. Only restore trusted snapshots.
    if not files or not paths.get("agy_db") or not any(f.get("src") == paths["agy_db"] for f in files):
        raise ValueError("Snapshot is missing its session database")
    for f in files:
        payload = (sdir / f["rel"]).resolve()
        if not payload.is_relative_to(sdir.resolve()) or not payload.is_file():
            raise FileNotFoundError(f"Missing snapshot file: {f['rel']}")
        if not f.get("src") or payload.stat().st_size != f["size"] or _sha256_file(payload) != f["sha256"]:
            raise ValueError(f"Snapshot file failed verification: {f['rel']}")
    arch_dir = sdir / "archived_step_dirs"
    archived = mf.get("archived_step_dirs") or []
    for name in archived:
        if not name.isdecimal() or not paths.get("steps_dir") or not (arch_dir / name).is_dir():
            raise ValueError(f"Invalid or missing archived step: {name}")

    result = {
        "dry_run": dry_run,
        "snapshot_id": mf.get("id", sdir.name),
        "session_key": mf.get("session_key", ""),
        "source": mf.get("source", ""),
        "file_count": len(files),
        "restored_archived_step_dirs": mf.get("archived_step_dirs") or [],
    }
    if dry_run:
        return result

    # 1. Remove stale -wal/-shm for every .db target BEFORE copying snapshots back
    db_targets = set()
    for f in files:
        src_p = Path(f["src"])
        if src_p.suffix == ".db":
            db_targets.add(src_p)
    for db_p in db_targets:
        _remove_wal_shm(db_p)

    # 2. Clear target chunk dirs before copying backed-up chunk files
    for key in ("chunks_transcript", "chunks_transcript_full"):
        if paths.get(key):
            cd = Path(paths[key])
            if cd.is_dir():
                for name in os.listdir(cd):
                    if name.endswith(".jsonl"):
                        (cd / name).unlink()

    # 3. Copy back every recorded file
    for f in files:
        src_file = sdir / f["rel"]
        dst_file = Path(f["src"])
        dst_file.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_file, dst_file)

    # 4. Restore archived step dirs
    for name in archived:
        dest = Path(paths["steps_dir"]) / name
        if not dest.exists():
            shutil.copytree(arch_dir / name, dest)

    # 5. Verify restored SQLite DBs pass quick_check
    checks = {}
    for db_p in sorted(db_targets):
        if db_p.exists():
            c = sqlite3.connect("file:" + str(db_p).replace("\\", "/") + "?mode=ro", uri=True, timeout=15.0)
            try:
                qc = c.execute("PRAGMA quick_check").fetchone()[0]
                checks[db_p.name] = qc
                if qc != "ok":
                    raise RuntimeError(f"Restored DB failed quick_check: {db_p} -> {qc}")
            finally:
                c.close()
    result["quick_checks"] = checks
    return result
