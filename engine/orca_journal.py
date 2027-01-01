"""Shared Orca agent-session-domain.db reader, cutoff resolver, snapshotter, and atomic cleaner.

Used by both AntigravityAdapter (via surgeon.py) and CodexAdapter so Orca journal
surgery logic lives in one maintainable place.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import re
import shutil
import sqlite3
from pathlib import Path
from typing import Dict, List, Optional, Sequence
from urllib.parse import unquote

from .config import ORCA_DATA_DIR, SNAPSHOTS_DIR

STEP_DASH_RE = re.compile(r"step-(\d+)")
STEP_COLON_RE = re.compile(r":(?:turn:)?step:(\d+)$")
TURN_LIFECYCLE_RE = re.compile(r"turn-lifecycle:([0-9a-f-]+)", re.I)
CONTINUED_OUTSIDE_RE = re.compile(r"continued-outside:([0-9a-f-]+)", re.I)


def _ro_connect(db_path: str | Path) -> sqlite3.Connection:
    uri = Path(db_path).absolute().as_uri() + "?mode=ro"
    return sqlite3.connect(uri, uri=True, timeout=15.0)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _sanitize_label(label: str) -> str:
    cleaned = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff_-]+", "_", (label or "manual").strip())
    return cleaned[:40] or "snapshot"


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


def _extract_payload_text(payload_json: str, limit: int = 140) -> str:
    if not payload_json:
        return ""
    try:
        p = json.loads(payload_json)
        txt = "".join(
            b.get("text", "")
            for b in p.get("body", {}).get("blocks", [])
            if b.get("type") == "text"
        )
        return txt.replace("\n", " ")[:limit]
    except Exception:
        return ""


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


def _extract_codex_turn_id_from_row(
    turn_id: object,
    provider_turn_id: object,
    codex_turn_id: object,
    turn_item_id: object,
    item_id: object,
) -> str:
    for val in (provider_turn_id, turn_id, codex_turn_id):
        if val:
            s = str(val).strip()
            if s:
                return s
    if turn_item_id:
        dec = unquote(str(turn_item_id))
        m = TURN_LIFECYCLE_RE.search(dec)
        if m:
            return m.group(1)
    if item_id:
        dec = unquote(str(item_id))
        m = CONTINUED_OUTSIDE_RE.search(dec)
        if m:
            return m.group(1)
    return ""


def _number(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError, OverflowError):
        return 0


def _record(raw) -> Dict:
    try:
        value = json.loads(raw)
        return value if isinstance(value, dict) else {}
    except (TypeError, ValueError, RecursionError):
        return {}


def orca_provider(session_id: str, orca_data_dir: Path = ORCA_DATA_DIR) -> str:
    """Resolve a single Orca key without enumerating both providers' databases."""
    db = Path(orca_data_dir) / "agent-session-domain.db"
    if not session_id or not db.is_file():
        return ""
    conn = _ro_connect(db)
    try:
        row = conn.execute("SELECT record_json FROM agent_session_records WHERE session_id=?",
                           (session_id,)).fetchone()
        return str(_record(row[0]).get("provider") or "") if row else ""
    finally:
        conn.close()


def read_orca_session_records(
    orca_data_dir: Path = ORCA_DATA_DIR,
    provider: Optional[str] = None,
) -> List[Dict]:
    """Fetch records and counts from one consistent read snapshot, in bounded batches."""
    orca_db = Path(orca_data_dir) / "agent-session-domain.db"
    if not orca_db.is_file():
        return []
    out = []
    conn = _ro_connect(orca_db)
    try:
        conn.execute("BEGIN")
        # Older Orca versions don't include history_origin_json.
        columns = {c[1] for c in conn.execute("PRAGMA table_info(journal_chat_state)")}
        origin = "c.history_origin_json" if "history_origin_json" in columns else "NULL"
        rows = conn.execute(
            f"SELECT r.session_id, r.record_json, c.epoch, c.last_sequence, c.last_activity_at, {origin} "
            "FROM agent_session_records r LEFT JOIN journal_chat_state c ON c.session_id=r.session_id"
        )
        for sid, raw, epoch, seq, activity, meta in rows:
            rec = _record(raw)
            prov = str(rec.get("provider") or "")
            if not rec or (provider and prov != provider):
                continue
            out.append(dict(session_id=sid, provider=prov, record=rec, orca_db=str(orca_db),
                            epoch=str(epoch or ""), last_sequence=_number(seq),
                            last_activity_at=_number(activity), provider_metadata_json=str(meta or ""),
                            item_count=0, max_ordinal=0))
        active = [row for row in out if row["epoch"]]
        for start in range(0, len(active), 400):
            batch = {row["session_id"]: row for row in active[start:start + 400]}
            marks = ",".join("?" * len(batch))
            for sid, count, last in conn.execute(
                "SELECT i.session_id, COUNT(*), MAX(i.ordinal) FROM journal_items i "
                "JOIN journal_chat_state c ON c.session_id=i.session_id AND c.epoch=i.epoch "
                f"WHERE i.session_id IN ({marks}) GROUP BY i.session_id", tuple(batch)
            ):
                batch[sid].update(item_count=count, max_ordinal=_number(last))
        return out
    finally:
        conn.close()


def resolve_orca_agy_cutoff(
    orca_db_path: str | Path,
    orca_session_id: str,
    orca_epoch: str,
    native_id: str,
    keep_max_step: int,
) -> Dict:
    """Resolve the exact Orca journal_items ordinal/sequence corresponding to Antigravity keep_max_step."""
    conn = _ro_connect(orca_db_path)
    try:
        conn.execute("BEGIN")
        sequence = _current_sequence(conn, orca_session_id, orca_epoch)
        rows = conn.execute(
            "SELECT ordinal, sequence, item_id, kind, message_role "
            "FROM journal_items WHERE session_id=? AND epoch=? ORDER BY ordinal",
            (orca_session_id, orca_epoch),
        ).fetchall()
        if not rows:
            return {"found": False, "reason": "no_journal_items"}

        keep_max_ord = None
        first_native_ord = None
        anchor_role = ""

        for ord_val, _, item_id, kind, role in rows:
            step_num = _extract_step_from_orca_item_id(str(item_id), native_id)
            if step_num is None:
                continue
            if first_native_ord is None:
                first_native_ord = int(ord_val)
            if step_num <= keep_max_step:
                keep_max_ord = int(ord_val)
                anchor_role = str(role or kind or "")

        if keep_max_ord is None:
            if first_native_ord is not None and first_native_ord > 1:
                keep_max_ord = first_native_ord - 1
                anchor_role = "pre-native"
            else:
                return {"found": False, "reason": "no_anchor_before_step"}

        return _finalize_cutoff_plan(conn, orca_session_id, orca_epoch, sequence,
                                     rows, keep_max_ord, anchor_role)
    finally:
        conn.close()


def resolve_orca_codex_cutoff(
    orca_db_path: str | Path,
    orca_session_id: str,
    orca_epoch: str,
    thread_id: str,
    kept_turn_ids: Sequence[str],
    removed_turn_ids: Sequence[str],
) -> Dict:
    """Resolve Orca journal cutoff for a Codex thread using turn lifecycle IDs."""
    del thread_id  # Reserved for future subagent-aware filtering
    kept_set = {str(x).strip() for x in (kept_turn_ids or []) if str(x).strip()}
    removed_set = {str(x).strip() for x in (removed_turn_ids or []) if str(x).strip()}

    conn = _ro_connect(orca_db_path)
    try:
        conn.execute("BEGIN")
        sequence = _current_sequence(conn, orca_session_id, orca_epoch)
        rows = conn.execute(
            "SELECT ordinal, sequence, item_id, kind, message_role, turn_id, provider_turn_id, "
            "codex_turn_id, turn_item_id "
            "FROM journal_items WHERE session_id=? AND epoch=? ORDER BY ordinal",
            (orca_session_id, orca_epoch),
        ).fetchall()
        if not rows:
            return {
                "found": False,
                "reason": "no_journal_items",
                "delete_items": 0,
                "delete_events": 0,
                "orca_synced_turns": 0,
            }

        matched_kept_turns = set()
        first_removed_ord: Optional[int] = None
        last_kept_ord_before_removed: Optional[int] = None
        last_kept_role = ""

        # Track per-row turn association once
        row_turn_ids: List[str] = []
        for r in rows:
            ord_val = int(r[0])
            tid = _extract_codex_turn_id_from_row(r[5], r[6], r[7], r[8], r[2])
            row_turn_ids.append(tid)
            if not tid:
                continue
            if tid in removed_set:
                if first_removed_ord is None:
                    first_removed_ord = ord_val
            elif tid in kept_set:
                matched_kept_turns.add(tid)

        if first_removed_ord is None:
            return {
                "found": False,
                "reason": "already_before_cutoff",
                "delete_items": 0,
                "delete_events": 0,
                "orca_synced_turns": len(matched_kept_turns),
            }

        for r, tid in zip(rows, row_turn_ids):
            ord_val = int(r[0])
            if ord_val >= first_removed_ord:
                break
            if tid and tid in kept_set:
                last_kept_ord_before_removed = ord_val
                last_kept_role = str(r[4] or r[3] or "")

        # Anchor at the last item of the previous kept turn so any untagged leading user bubble
        # or status row immediately before the removed turn anchor is pruned cleanly too.
        if last_kept_ord_before_removed is not None:
            keep_max_ord = last_kept_ord_before_removed
            anchor_role = last_kept_role
        else:
            keep_max_ord = 0
            idx = len(rows) - 1
            while idx >= 0 and int(rows[idx][0]) >= first_removed_ord:
                idx -= 1
            while idx >= 0:
                kind = str(rows[idx][3] or "")
                role = str(rows[idx][4] or "")
                tid = row_turn_ids[idx]
                if not tid and (kind == "status" or (kind == "message" and role == "user")):
                    idx -= 1
                    continue
                keep_max_ord = int(rows[idx][0])
                anchor_role = role or kind
                break

        plan = _finalize_cutoff_plan(conn, orca_session_id, orca_epoch, sequence,
                                     rows, keep_max_ord, anchor_role or "pre-turn")
        plan["orca_synced_turns"] = len(matched_kept_turns)
        plan["first_removed_ordinal"] = first_removed_ord
        return plan
    finally:
        conn.close()


def _finalize_cutoff_plan(
    conn: sqlite3.Connection,
    orca_session_id: str,
    epoch: str,
    sequence: int,
    rows: List[tuple],
    keep_max_ord: int,
    anchor_role: str,
) -> Dict:
    keep_max_seq = 0
    del_item_ids: List[str] = []
    del_msg_ids: List[str] = []
    for row in rows:
        ord_val, seq_val, item_id = row[:3]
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

    # Payloads can be megabytes. Fetch only the two previews the user will see.
    def preview_at(ordinal: int, limit: int) -> str:
        entry = conn.execute(
            "SELECT payload_json FROM journal_items WHERE session_id=? AND epoch=? AND ordinal=?",
            (orca_session_id, epoch, ordinal),
        ).fetchone()
        return _extract_payload_text(entry[0], limit) if entry else ""

    anchor_preview = "" if anchor_role == "pre-native" else preview_at(keep_max_ord, 140)
    last_user_preview = ""
    for row in reversed(rows):
        if int(row[0]) <= keep_max_ord and row[3] == "message" and row[4] == "user":
            last_user_preview = preview_at(row[0], 200)
            break

    return {
        "found": True,
        "_journal_state": _journal_state(conn, orca_session_id, epoch, sequence),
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


def _current_sequence(conn, sid, epoch):
    # A cleared old epoch must not be mistaken for a valid empty journal.
    row = conn.execute("SELECT last_sequence FROM journal_chat_state WHERE session_id=? AND epoch=?",
                       (sid, epoch)).fetchone()
    if row is None:
        raise ValueError("Orca 会话版本已改变，请刷新并重新预览。")
    return row[0]


def _journal_state(conn, sid, epoch, sequence) -> tuple:
    items = conn.execute("SELECT COUNT(*),MAX(ordinal),MAX(sequence) FROM journal_items "
                         "WHERE session_id=? AND epoch=?", (sid, epoch)).fetchone()
    events = conn.execute("SELECT COUNT(*),MAX(sequence) FROM journal_events WHERE session_id=?",
                          (sid,)).fetchone()
    return (sid, epoch, sequence, *items, *events)


def apply_orca_journal_cutoff(
    orca_db_path: str | Path,
    sid: str,
    epoch: str,
    orca_plan: Dict,
    mod_ms: int,
) -> str:
    """Atomically apply a resolved Orca journal cutoff across all dependent tables."""
    keep_ord = int(orca_plan["keep_max_ordinal"])
    keep_seq = int(orca_plan["keep_max_sequence"])
    del_item_ids = list(orca_plan.get("_del_item_ids") or [])
    del_msg_ids = list(orca_plan.get("_del_msg_ids") or [])

    # Do not create a missing DB. Recheck the read plan under the same writer
    # transaction as the deletes, including side-table keys and epoch.
    oc = sqlite3.connect(Path(orca_db_path).absolute().as_uri() + "?mode=rw", uri=True, timeout=30.0)
    try:
        with oc:
            oc.execute("BEGIN IMMEDIATE")
            sequence = _current_sequence(oc, sid, epoch)
            if tuple(orca_plan.get("_journal_state", ())) != _journal_state(oc, sid, epoch, sequence):
                raise ValueError("Orca 日志已变化，请刷新并重新预览。")
            actual = oc.execute(
                "SELECT item_id FROM journal_items WHERE session_id=? AND epoch=? AND ordinal>? ORDER BY ordinal",
                (sid, epoch, keep_ord))
            if [str(row[0]) for row in actual] != del_item_ids:
                raise ValueError("Orca 消息已变化，请刷新并重新预览。")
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
        return str(ic_oc)
    finally:
        oc.close()


def create_orca_only_snapshot(
    paths: Dict,
    label: str = "orca-codex-manual",
    backup_root: Path = SNAPSHOTS_DIR,
    extra_meta: Optional[Dict] = None,
) -> Dict:
    """Create a verifiable snapshot containing only Orca agent-session-domain.db (+ WAL/SHM)."""
    orca_db_str = paths.get("orca_db", "")
    if not orca_db_str:
        raise ValueError("Missing orca_db path for Orca-only snapshot")
    orca_db = Path(orca_db_str)
    if not orca_db.exists():
        raise FileNotFoundError(f"Orca DB not found: {orca_db}")

    backup_root = Path(backup_root)
    backup_root.mkdir(parents=True, exist_ok=True)
    ts = datetime.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    conv_id = str(paths.get("conv_id") or paths.get("orca_session_id") or "unknown")
    snap_name = f"{ts}_orca-codex_{_sanitize_label(conv_id[:8])}_{_sanitize_label(label)}"
    snap_dir = backup_root / snap_name
    snap_dir.mkdir(exist_ok=False)

    files = _copy_sqlite_with_sidecars(orca_db, snap_dir / "orca" / orca_db.name)
    manifest = {
        "id": snap_name,
        "created_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "label": label,
        "source": "orca",
        "harness": paths.get("harness", "codex"),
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
        "total_size": sum(int(f["size"]) for f in files),
    }
