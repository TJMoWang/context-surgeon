"""Turn timeline parsing, safety-refusal flagging, and DB/transcript/chunk health diagnostics."""

from __future__ import annotations

import datetime
import json
import os
import re
import sqlite3
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from .detectors.rules import (
    HARD_SAFETY_PATTERNS,
    SAFETY_PATTERNS,
    SOFT_SAFETY_PATTERNS,
    THINKING_EVASION_PATTERNS,
    _build_safety_snippets,
    _clip_spans,
    _find_safety_matches,
    analyze_safety,
    detect_safety,
)
from .proto_wire import (
    extract_printable_texts_from_proto,
    extract_step_timestamp,
    parse_executor_metadata_step,
    parse_gen_metadata_steps,
)
from .thinking_zh import load_hook_injected_zh_thinking, lookup_cot_cache_zh

USER_REQUEST_RE = re.compile(r"<USER_REQUEST>\s*([\s\S]*?)\s*</USER_REQUEST>", re.IGNORECASE)
META_BLOCK_RE = re.compile(r"<(?:ADDITIONAL_METADATA|USER_SETTINGS_CHANGE|SYSTEM_MESSAGE)\b[^>]*>[\s\S]*?</(?:ADDITIONAL_METADATA|USER_SETTINGS_CHANGE|SYSTEM_MESSAGE)>", re.IGNORECASE)


def _ro_connect(path: str | Path) -> sqlite3.Connection:
    uri = "file:" + str(path).replace("\\", "/") + "?mode=ro"
    return sqlite3.connect(uri, uri=True, timeout=10.0)


def clean_user_content(raw: str) -> str:
    if not raw:
        return ""
    m = USER_REQUEST_RE.search(raw)
    text = m.group(1) if m else META_BLOCK_RE.sub("", raw)
    return text.strip()


def _read_jsonl_entries(path: Path) -> Tuple[List[dict], List[int]]:
    """Return (entries, duplicate_step_indices)."""
    entries: List[dict] = []
    seen = set()
    dups: List[int] = []
    if not path.exists():
        return entries, dups
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except Exception:
                continue
            sidx = obj.get("step_index")
            if isinstance(sidx, int):
                if sidx in seen:
                    dups.append(sidx)
                seen.add(sidx)
            entries.append(obj)
    return entries, dups


def _iso_local(created_at: str) -> str:
    if not created_at:
        return ""
    try:
        s = created_at.replace("Z", "+00:00")
        dt = datetime.datetime.fromisoformat(s).astimezone()
        return dt.strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return created_at


def _build_turns_from_steps(step_objs: List[dict]) -> List[Dict]:
    turns: List[Dict] = []
    cur: Optional[Dict] = None

    def flush() -> None:
        nonlocal cur
        if not cur:
            return
        resp_text = cur["_last_assistant_text"].strip()
        think_text = cur["_last_thinking"].strip()
        user_text = cur["user_text"].strip()
        safety_info = analyze_safety(resp_text, think_text)
        # Also flag short user complaints right after safety triggers without hiding anything
        turns.append({
            "turn_index": len(turns) + 1,
            "user_step_idx": cur["user_step_idx"],
            "last_step_idx": cur["last_step_idx"],
            "created_at": _iso_local(cur["created_at"]),
            "created_at_raw": cur["created_at"],
            "user_text": user_text[:1200],
            "user_text_preview": user_text.replace("\n", " ")[:180],
            "assistant_text": resp_text[:2500],
            "assistant_text_preview": resp_text.replace("\n", " ")[:220],
            "thinking_preview": think_text[:600],
            "tool_count": cur["tool_count"],
            "step_count": cur["step_count"],
            "has_assistant": bool(resp_text),
            "safety_suspect": safety_info["safety_suspect"],
            "safety_severity": safety_info["safety_severity"],
            "safety_reason": safety_info["safety_reason"],
            "safety_snippets": safety_info["safety_snippets"],
            "assistant_highlight_spans": safety_info["assistant_highlight_spans"],
            "thinking_highlight_spans": safety_info["thinking_highlight_spans"],
            "safety_hit_count": safety_info["safety_hit_count"],
            "_full_thinking": think_text,
        })
        cur = None

    for obj in sorted(step_objs, key=lambda x: x.get("step_index", -1)):
        sidx = obj.get("step_index")
        if not isinstance(sidx, int):
            continue
        stype = str(obj.get("type", ""))
        cat = str(obj.get("created_at", ""))
        content = str(obj.get("content", "") or "")
        thinking = str(obj.get("thinking", "") or "")

        if stype == "USER_INPUT":
            flush()
            cur = {
                "user_step_idx": sidx,
                "last_step_idx": sidx,
                "created_at": cat,
                "user_text": clean_user_content(content),
                "_last_assistant_text": "",
                "_last_thinking": "",
                "tool_count": 0,
                "step_count": 1,
            }
        else:
            if cur is None:
                cur = {
                    "user_step_idx": sidx,
                    "last_step_idx": sidx,
                    "created_at": cat,
                    "user_text": "[会话开场 / 非用户输入]",
                    "_last_assistant_text": "",
                    "_last_thinking": "",
                    "tool_count": 0,
                    "step_count": 0,
                }
            cur["last_step_idx"] = max(cur["last_step_idx"], sidx)
            cur["step_count"] += 1
            if stype == "PLANNER_RESPONSE":
                if content.strip():
                    cur["_last_assistant_text"] = content
                if thinking.strip():
                    cur["_last_thinking"] = thinking
                if obj.get("tool_calls"):
                    cur["tool_count"] += len(obj.get("tool_calls") or [])
            elif stype == "GENERIC":
                cur["tool_count"] += 1

    flush()
    return turns


def _fallback_steps_from_db(agy_db: str) -> List[dict]:
    out: List[dict] = []
    if not agy_db or not os.path.exists(agy_db):
        return out
    conn = _ro_connect(agy_db)
    try:
        for idx, stype, meta, payload in conn.execute(
            "SELECT idx, step_type, metadata, step_payload FROM steps ORDER BY idx"
        ):
            sec, _nanos = extract_step_timestamp(meta)
            cat = (
                datetime.datetime.fromtimestamp(sec, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                if sec > 0
                else ""
            )
            texts = extract_printable_texts_from_proto(payload, max_len=600)
            # Pick longest readable text as rough preview
            best = max(texts, key=len) if texts else ""
            tname = "USER_INPUT" if stype == 14 else ("PLANNER_RESPONSE" if stype == 15 else f"STEP_{stype}")
            out.append({
                "step_index": int(idx),
                "type": tname,
                "created_at": cat,
                "content": best,
                "thinking": "",
            })
    finally:
        conn.close()
    return out


def load_session_turns(paths: Dict) -> Dict:
    """Load turn timeline for a session, preferring transcript_full.jsonl then transcript.jsonl then DB."""
    tr_full = Path(paths.get("transcript_full", ""))
    tr_short = Path(paths.get("transcript", ""))
    chosen = tr_full if tr_full.exists() else (tr_short if tr_short.exists() else None)

    dup_indices: List[int] = []
    source_used = "db_fallback"
    step_objs: List[dict] = []

    if chosen is not None:
        source_used = chosen.name
        entries, dup_indices = _read_jsonl_entries(chosen)
        # Keep the latest entry per step_index (matches live DB after zombie-chunk splice)
        by_idx: Dict[int, dict] = {}
        for obj in entries:
            sidx = obj.get("step_index")
            if isinstance(sidx, int):
                by_idx[sidx] = obj
        step_objs = list(by_idx.values())
    else:
        step_objs = _fallback_steps_from_db(paths.get("agy_db", ""))

    turns = _build_turns_from_steps(step_objs)
    hook_map = load_hook_injected_zh_thinking(paths.get("agy_db", ""))
    sorted_hook_idxs = sorted(hook_map.keys())
    for i, t in enumerate(turns):
        start_idx = int(t["user_step_idx"])
        end_idx = int(turns[i + 1]["user_step_idx"]) if i + 1 < len(turns) else None
        matched_hook = [
            hook_map[hidx]
            for hidx in sorted_hook_idxs
            if hidx >= start_idx and (end_idx is None or hidx < end_idx)
        ]
        zh_text = ""
        zh_src = ""
        if matched_hook:
            zh_text = "\n\n---\n\n".join(matched_hook)[:2000].strip()
            zh_src = "hook"
        else:
            full_th = str(t.get("_full_thinking") or "")
            if full_th:
                cached = lookup_cot_cache_zh(full_th)
                if cached:
                    zh_text = cached[:2000].strip()
                    zh_src = "cot-zh-fast"
        t.pop("_full_thinking", None)
        t["thinking_zh"] = zh_text
        t["thinking_zh_source"] = zh_src
        t["thinking_zh_highlight_spans"] = (
            _clip_spans(_find_safety_matches(zh_text), 2000) if zh_text else []
        )

    return {
        "source_used": source_used,
        "total_steps_loaded": len(step_objs),
        "duplicate_step_indices": sorted(set(dup_indices)),
        "duplicate_count": len(dup_indices),
        "turns": turns,
    }


def _check_chunks_parity(jsonl_path: Path, chunks_dir: Path) -> Dict:
    info = {"exists_outer": jsonl_path.exists(), "exists_chunks": chunks_dir.is_dir(), "parity": True, "chunk_count": 0}
    if not jsonl_path.exists() or not chunks_dir.is_dir():
        return info
    chunk_files = sorted(n for n in os.listdir(chunks_dir) if n.endswith(".jsonl"))
    info["chunk_count"] = len(chunk_files)
    if not chunk_files:
        return info
    outer = jsonl_path.read_bytes()
    concat = b"".join((chunks_dir / n).read_bytes() for n in chunk_files)
    info["parity"] = (concat == outer)
    info["outer_size"] = len(outer)
    info["chunks_size"] = len(concat)
    return info


def inspect_orca_continued_outside(
    orca_db: str | Path,
    sid: str,
    epoch: str,
    conv_id: str = "",
) -> Dict:
    """Inspect Orca continued-outside imported items and decide if auto-cleaning is strictly safe."""
    result: Dict = {
        "continued_outside": 0,
        "continued_outside_count": 0,
        "fence0_items": 0,
        "first_fence0_ord": None,
        "last_fence0_ord": None,
        "first_fence0_seq": None,
        "max_ord": 0,
        "non_fence0_after": 0,
        "matches_current_conv": False,
        "is_tail": False,
        "safe_to_auto_clean": False,
        "historical_only": False,
    }
    if not orca_db or not os.path.exists(orca_db) or not sid or not epoch:
        return result

    oc = _ro_connect(orca_db)
    try:
        co_rows = int(oc.execute(
            "SELECT COUNT(*) FROM journal_items WHERE session_id=? AND epoch=? AND item_id LIKE '%continued-outside%'",
            (sid, epoch),
        ).fetchone()[0] or 0)
        f0_cnt, first_f0_ord, last_f0_ord, first_f0_seq = oc.execute(
            "SELECT COUNT(*), MIN(ordinal), MAX(ordinal), MIN(sequence) "
            "FROM journal_items WHERE session_id=? AND epoch=? AND owner_fence = 0",
            (sid, epoch),
        ).fetchone()
        f0_cnt = int(f0_cnt or 0)
        max_ord = int(oc.execute(
            "SELECT MAX(ordinal) FROM journal_items WHERE session_id=? AND epoch=?",
            (sid, epoch),
        ).fetchone()[0] or 0)

        non_fence0_after = 0
        if first_f0_ord is not None:
            non_fence0_after = int(oc.execute(
                "SELECT COUNT(*) FROM journal_items WHERE session_id=? AND epoch=? AND owner_fence != 0 AND ordinal > ?",
                (sid, epoch, int(first_f0_ord)),
            ).fetchone()[0] or 0)

        matches_current_conv = False
        if conv_id:
            hit = oc.execute(
                "SELECT 1 FROM journal_items WHERE session_id=? AND epoch=? AND owner_fence = 0 AND item_id LIKE ? LIMIT 1",
                (sid, epoch, f"%{conv_id}%"),
            ).fetchone()
            matches_current_conv = hit is not None

        safe_seq = int(oc.execute(
            "SELECT MAX(sequence) FROM journal_items WHERE session_id=? AND epoch=? AND owner_fence != 0",
            (sid, epoch),
        ).fetchone()[0] or 0)

        is_tail = (
            first_f0_ord is not None
            and last_f0_ord is not None
            and non_fence0_after == 0
            and int(last_f0_ord) == max_ord
        )
        safe_to_auto_clean = bool(co_rows > 0 and f0_cnt > 0 and is_tail and matches_current_conv)
        historical_only = bool(co_rows > 0 and not safe_to_auto_clean)

        result.update({
            "continued_outside": co_rows,
            "continued_outside_count": co_rows,
            "fence0_items": f0_cnt,
            "first_fence0_ord": int(first_f0_ord) if first_f0_ord is not None else None,
            "last_fence0_ord": int(last_f0_ord) if last_f0_ord is not None else None,
            "first_fence0_seq": int(first_f0_seq) if first_f0_seq is not None else None,
            "max_ord": max_ord,
            "non_fence0_after": non_fence0_after,
            "matches_current_conv": matches_current_conv,
            "is_tail": is_tail,
            "safe_to_auto_clean": safe_to_auto_clean,
            "historical_only": historical_only,
        })

        if safe_to_auto_clean and first_f0_ord is not None:
            del_f0 = int(oc.execute(
                "SELECT COUNT(*) FROM journal_items WHERE session_id=? AND epoch=? AND owner_fence = 0 AND ordinal >= ?",
                (sid, epoch, int(first_f0_ord)),
            ).fetchone()[0] or 0)
            del_ev_from = max(1, int(first_f0_seq) - 1) if first_f0_seq else (safe_seq + 1)
            ev_del = int(oc.execute(
                "SELECT COUNT(*) FROM journal_events WHERE session_id=? AND sequence >= ?",
                (sid, del_ev_from),
            ).fetchone()[0] or 0)
            rollback_seq = max(safe_seq, (int(first_f0_seq) - 2) if first_f0_seq else safe_seq)
            result.update({
                "delete_fence0_items": del_f0,
                "delete_events_from_seq": del_ev_from,
                "delete_events_count": ev_del,
                "rollback_seq": rollback_seq,
            })
        return result
    finally:
        oc.close()


def check_health(paths: Dict) -> Dict:
    """Run comprehensive read-only health audit on DB, metadata indices, transcripts, chunks, and Orca journal."""
    issues: List[Dict] = []
    stats: Dict = {}
    can_auto_clean_zombies = False

    agy_db = Path(paths.get("agy_db", ""))
    if not agy_db.exists():
        return {"ok": False, "issues": [{"level": "error", "code": "missing_db", "message": "未找到会话数据库文件"}], "stats": {}, "can_auto_clean_zombies": False}

    db_step_count = 0
    db_max_idx = -1
    db_step_types: Dict[int, int] = {}
    conn = _ro_connect(agy_db)
    try:
        for sidx, stype in conn.execute("SELECT idx, step_type FROM steps"):
            db_step_types[int(sidx)] = int(stype)
        db_step_count = len(db_step_types)
        db_min_idx = min(db_step_types) if db_step_types else -1
        db_max_idx = max(db_step_types) if db_step_types else -1
        stats["db_steps"] = {"count": db_step_count, "min": db_min_idx, "max": db_max_idx}

        if db_step_count > 0 and (db_min_idx != 0 or db_max_idx != db_step_count - 1):
            issues.append({
                "level": "warning",
                "code": "steps_not_contiguous",
                "message": f"steps.idx 不连续（count={db_step_count}, min={db_min_idx}, max={db_max_idx}）",
            })

        # Check gen_metadata out-of-range references
        gen_oob = []
        gen_cnt = 0
        for gidx, gdata in conn.execute("SELECT idx, data FROM gen_metadata"):
            gen_cnt += 1
            if not gdata:
                continue
            slist, last_s = parse_gen_metadata_steps(gdata)
            if (slist and max(slist) > db_max_idx) or (last_s is not None and last_s > db_max_idx):
                gen_oob.append(int(gidx))
        stats["gen_metadata"] = {"count": gen_cnt, "oob_indices": gen_oob[:20], "oob_count": len(gen_oob)}
        if gen_oob:
            issues.append({
                "level": "error",
                "code": "gen_metadata_oob",
                "message": f"gen_metadata 有 {len(gen_oob)} 行引用了越界 step（>{db_max_idx}）",
            })

        # Check executor_metadata out-of-range references
        exec_oob = []
        exec_cnt = 0
        for eidx, edata in conn.execute("SELECT idx, data FROM executor_metadata"):
            exec_cnt += 1
            if not edata:
                continue
            sref, _eid = parse_executor_metadata_step(edata)
            if sref is not None and sref > db_max_idx:
                exec_oob.append(int(eidx))
        stats["executor_metadata"] = {"count": exec_cnt, "oob_indices": exec_oob[:20], "oob_count": len(exec_oob)}
        if exec_oob:
            issues.append({
                "level": "error",
                "code": "executor_metadata_oob",
                "message": f"executor_metadata 有 {len(exec_oob)} 行引用了越界 step（>{db_max_idx}）",
            })
    finally:
        conn.close()

    # Check transcripts and chunks
    for label, pkey, ckey in (
        ("transcript.jsonl", "transcript", "chunks_transcript"),
        ("transcript_full.jsonl", "transcript_full", "chunks_transcript_full"),
    ):
        tp = Path(paths.get(pkey, ""))
        cp = Path(paths.get(ckey, ""))
        if tp.exists():
            entries, dups = _read_jsonl_entries(tp)
            parity = _check_chunks_parity(tp, cp)
            t_set = {obj["step_index"] for obj in entries if isinstance(obj.get("step_index"), int)}
            db_set = set(db_step_types)
            extra_idxs = sorted(t_set - db_set)
            missing_idxs = sorted(db_set - t_set)
            missing_dialogue = [i for i in missing_idxs if db_step_types.get(i) in (14, 15)]
            stats[label] = {
                "lines": len(entries),
                "duplicate_count": len(dups),
                "extra_count": len(extra_idxs),
                "missing_count": len(missing_idxs),
                "missing_dialogue_count": len(missing_dialogue),
                "chunks": parity,
            }
            if dups:
                can_auto_clean_zombies = True
                issues.append({
                    "level": "error",
                    "code": "zombie_duplicates",
                    "message": f"{label} 存在 {len(dups)} 条重号僵尸记录（总行 {len(entries)} vs 底库 {db_step_count}）",
                })
            if extra_idxs:
                can_auto_clean_zombies = True
                issues.append({
                    "level": "error",
                    "code": "transcript_extra_steps",
                    "message": f"{label} 含 {len(extra_idxs)} 条底库不存在的残留 step（例：{extra_idxs[:5]}）",
                })
            elif not dups and missing_dialogue:
                issues.append({
                    "level": "warning",
                    "code": "transcript_missing_dialogue",
                    "message": f"{label} 缺少 {len(missing_dialogue)} 条对话 step（例：{missing_dialogue[:5]}）",
                })
            if not parity["parity"]:
                can_auto_clean_zombies = True
                issues.append({
                    "level": "warning",
                    "code": "chunk_parity_mismatch",
                    "message": f"{label} 与 chunks/ 分片拼接字节不一致，可能存在残留旧分片",
                })

    # Check Orca continued-outside imported collisions (guard against historical mid-stream entries)
    if paths.get("source") == "orca" and paths.get("orca_db") and os.path.exists(paths["orca_db"]):
        sid = paths.get("orca_session_id", "")
        epoch = paths.get("orca_epoch", "")
        if sid and epoch:
            oc_info = inspect_orca_continued_outside(
                paths["orca_db"],
                sid,
                epoch,
                paths.get("conv_id", ""),
            )
            stats["orca_journal"] = oc_info
            if oc_info["safe_to_auto_clean"]:
                can_auto_clean_zombies = True
                issues.append({
                    "level": "error",
                    "code": "orca_continued_outside",
                    "message": f"Orca 聊天流队尾检测到 {oc_info['continued_outside']} 条当前会话的「continued-outside」异常倒灌标记（{oc_info['fence0_items']} 条 fence=0 导入项）",
                })

    return {
        "ok": len(issues) == 0,
        "issues": issues,
        "stats": stats,
        "can_auto_clean_zombies": can_auto_clean_zombies,
    }
