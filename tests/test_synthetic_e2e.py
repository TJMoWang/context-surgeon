"""100% synthetic, offline end-to-end test suite for Context Surgeon.

Generates all SQLite databases, protobuf blobs, transcripts, and 100 KB chunks
inside temporary directories — never reads or modifies any real session data.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from contextlib import ExitStack
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import sandbox_data as data_sources  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from engine import config as cfg  # noqa: E402
from engine.proto_wire import (  # noqa: E402
    encode_varint,
    make_timestamp_proto,
    parse_proto_fields,
    serialize_proto_fields,
)
from engine.surgeon import clean_zombie_chunks, restore_snapshot, truncate_session  # noqa: E402
from engine.turns import check_health, load_session_turns  # noqa: E402

NO_PROXY = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _sha256(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def _make_step_meta(sec: int) -> bytes:
    return serialize_proto_fields([(1, 2, make_timestamp_proto(sec, 0))])


def _make_gen_meta(step_indices: list[int], last_step: int) -> bytes:
    packed = b"".join(encode_varint(i) for i in step_indices)
    kv = serialize_proto_fields([(1, 2, b"last_step_index"), (2, 2, str(last_step).encode("utf-8"))])
    sub = serialize_proto_fields([(20, 2, kv)])
    return serialize_proto_fields([(1, 2, sub), (2, 2, packed)])


def _make_exec_meta(step_ref: int, exec_id: str) -> bytes:
    return serialize_proto_fields([(3, 0, step_ref), (9, 2, exec_id.encode("utf-8"))])


def _make_raw_summary(step_count: int, last_user_step: int, mod_sec: int, user_sec: int) -> bytes:
    return serialize_proto_fields([
        (2, 0, step_count),
        (3, 2, make_timestamp_proto(mod_sec, 0)),
        (10, 2, make_timestamp_proto(user_sec, 0)),
        (16, 0, last_user_step),
    ])


def _make_agyhub_pb(conv_id: str, raw_summary: bytes, other_id: str = "other-conv-000") -> bytes:
    e1 = serialize_proto_fields([(1, 2, conv_id.encode("utf-8")), (2, 2, raw_summary)])
    e2 = serialize_proto_fields([(1, 2, other_id.encode("utf-8")), (2, 2, _make_raw_summary(4, 2, 1700000010, 1700000005))])
    return serialize_proto_fields([(1, 2, e1), (1, 2, e2)])


def _make_chapter_pb(chapters: list[tuple[int, int, str]]) -> bytes:
    items = []
    for s, e, title in chapters:
        items.append((1, 2, serialize_proto_fields([(1, 0, s), (2, 0, e), (3, 2, title.encode("utf-8"))])))
    return serialize_proto_fields(items)


def _make_hook_payload(zh_body: str) -> bytes:
    md = f"---\n\n> **💭 思考摘要（中译）**\n>\n> <span style=\"color:#8c8c8c\">{zh_body}</span>"
    inner = serialize_proto_fields([(2, 2, md.encode("utf-8"))])
    return serialize_proto_fields([(1, 2, inner)])


def _rebuild_chunks(jsonl_path: Path, chunks_dir: Path) -> None:
    if chunks_dir.exists():
        shutil.rmtree(chunks_dir)
    chunks_dir.mkdir(parents=True, exist_ok=True)
    data = jsonl_path.read_bytes()
    cs = cfg.CHUNK_SIZE
    for i in range((len(data) + cs - 1) // cs):
        (chunks_dir / f"{i:08d}.jsonl").write_bytes(data[i * cs : (i + 1) * cs])


def _create_agy_db(db_path: Path, conv_id: str, steps_spec: list[tuple[int, int, int, bytes]]) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(str(db_path))
    c.executescript(
        """
        CREATE TABLE trajectory_meta (trajectory_id TEXT PRIMARY KEY, cascade_id TEXT, trajectory_type INTEGER, source INTEGER);
        CREATE TABLE steps (
            idx INTEGER PRIMARY KEY, step_type INTEGER NOT NULL DEFAULT 0, status INTEGER NOT NULL DEFAULT 0,
            has_subtrajectory NUMERIC NOT NULL DEFAULT 0, metadata BLOB, error_details BLOB,
            permissions BLOB, task_details BLOB, render_info BLOB, step_payload BLOB, step_format INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE gen_metadata (idx INTEGER PRIMARY KEY, data BLOB, size INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE executor_metadata (idx INTEGER PRIMARY KEY, data BLOB);
        CREATE TABLE parent_references (idx INTEGER PRIMARY KEY, data BLOB);
        CREATE TABLE trajectory_metadata_blob (id TEXT PRIMARY KEY DEFAULT "main", data BLOB);
        CREATE TABLE battle_mode_infos (idx INTEGER PRIMARY KEY, data BLOB);
        """
    )
    c.execute("INSERT INTO trajectory_meta VALUES (?, ?, 1, 1)", (f"traj-{conv_id}", conv_id))
    c.execute("INSERT INTO trajectory_metadata_blob VALUES ('main', ?)", (b"synthetic",))
    for idx, stype, sec, payload in steps_spec:
        c.execute(
            "INSERT INTO steps (idx, step_type, status, metadata, step_payload) VALUES (?, ?, 3, ?, ?)",
            (idx, stype, _make_step_meta(sec), payload),
        )
    max_idx = max(s[0] for s in steps_spec)
    for gidx in range(0, max_idx + 1, 2):
        hi = min(gidx + 1, max_idx)
        blob = _make_gen_meta([gidx, hi], hi)
        c.execute("INSERT INTO gen_metadata VALUES (?, ?, ?)", (gidx // 2, blob, len(blob)))
    for eidx, (idx, stype, _sec, _payload) in enumerate(steps_spec):
        if stype == 15:
            c.execute("INSERT INTO executor_metadata VALUES (?, ?)", (eidx, _make_exec_meta(idx, f"exec-{idx}")))
    c.commit()
    c.close()


def _create_summaries_db(sum_db: Path, conv_id: str, title: str, step_count: int, last_user: int, mod_sec: int, user_sec: int) -> None:
    sum_db.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(str(sum_db))
    c.executescript(
        """
        CREATE TABLE conversation_summaries (
            conversation_id TEXT PRIMARY KEY, title TEXT NOT NULL DEFAULT "", preview TEXT NOT NULL DEFAULT "",
            step_count INTEGER NOT NULL DEFAULT 0, last_modified_time DATETIME NOT NULL, workspace_uris TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT "", source TEXT NOT NULL DEFAULT "", project_id TEXT NOT NULL DEFAULT "",
            agent_name TEXT NOT NULL DEFAULT "", parent_conversation_id TEXT NOT NULL DEFAULT "",
            nesting_depth INTEGER NOT NULL DEFAULT 0, battle_id TEXT NOT NULL DEFAULT "",
            winning_conversation_id TEXT NOT NULL DEFAULT "", not_fully_idle NUMERIC NOT NULL DEFAULT 0,
            killed NUMERIC NOT NULL DEFAULT 0, last_user_input_time DATETIME NOT NULL,
            last_user_input_step_index INTEGER NOT NULL DEFAULT -1, app_data_dir TEXT NOT NULL DEFAULT "",
            raw_summary BLOB, group_id TEXT NOT NULL DEFAULT ""
        );
        CREATE VIRTUAL TABLE conversations_fts USING fts5(
            conversation_id UNINDEXED, chunk_index UNINDEXED, chunk_first_step UNINDEXED, chunk_last_step UNINDEXED,
            last_modified_time UNINDEXED, step_count UNINDEXED, last_step_created_at UNINDEXED, archived UNINDEXED,
            user_step_byte_offsets UNINDEXED, agent_step_byte_offsets UNINDEXED,
            title, workspace, project, user_body, agent_body
        );
        """
    )
    raw = _make_raw_summary(step_count, last_user, mod_sec, user_sec)
    c.execute(
        "INSERT INTO conversation_summaries (conversation_id, title, preview, step_count, last_modified_time, workspace_uris, last_user_input_time, last_user_input_step_index, raw_summary) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (conv_id, title, "preview", step_count, "2026-12-01 00:00:00+00:00", "[]", "2026-12-01 00:00:00+00:00", last_user, raw),
    )
    c.execute(
        "INSERT INTO conversations_fts VALUES (?, -1, 0, 0, 0, ?, 0, 0, '', '', ?, '', '', '', '')",
        (conv_id, step_count, title),
    )
    c.execute(
        "INSERT INTO conversations_fts VALUES (?, 0, 0, 2, 0, 0, 0, 0, '', '', '', '', '', 'hello', 'world')",
        (conv_id,),
    )
    c.execute(
        "INSERT INTO conversations_fts VALUES (?, 1, 3, ?, 0, 0, 0, 0, '', '', '', '', '', 'bad', 'safety filter')",
        (conv_id, step_count - 1),
    )
    c.commit()
    c.close()


def _create_orca_db(orca_db: Path, sid: str, epoch: str, items: list[tuple], events: list[tuple]) -> None:
    orca_db.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(str(orca_db))
    c.executescript(
        """
        CREATE TABLE agent_session_records (session_id TEXT PRIMARY KEY, record_json TEXT NOT NULL);
        CREATE TABLE journal_chat_state (
            session_id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL, epoch TEXT,
            last_sequence INTEGER NOT NULL DEFAULT 0, retained_sequence INTEGER NOT NULL DEFAULT 0,
            highest_fence INTEGER NOT NULL DEFAULT 0, context_boundary INTEGER NOT NULL DEFAULT 0,
            last_activity_at INTEGER NOT NULL DEFAULT 0, derived_turn_item_id TEXT,
            history_origin_json TEXT, accepted_handover_sequence INTEGER NOT NULL DEFAULT 0,
            queue_revision INTEGER NOT NULL DEFAULT 0, submissions_revision INTEGER NOT NULL DEFAULT 0,
            queue_latest_stop_json TEXT, queue_manual_stop_json TEXT,
            queue_resumed_sequence INTEGER NOT NULL DEFAULT 0, queue_reopened_sequence INTEGER NOT NULL DEFAULT 0,
            queue_clear_sequence INTEGER, queue_clear_operation_id TEXT, queue_clear_lifted INTEGER NOT NULL DEFAULT 0,
            queue_failure_boundary INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE journal_items (
            session_id TEXT NOT NULL, epoch TEXT NOT NULL, item_id TEXT NOT NULL,
            ordinal INTEGER NOT NULL, revision INTEGER NOT NULL DEFAULT 1, sequence INTEGER NOT NULL,
            sequence_index INTEGER NOT NULL DEFAULT 0, owner_fence INTEGER NOT NULL DEFAULT 1,
            kind TEXT, message_role TEXT, payload_json TEXT NOT NULL,
            PRIMARY KEY(session_id, epoch, item_id)
        );
        CREATE TABLE journal_events (
            session_id TEXT NOT NULL, epoch TEXT NOT NULL, sequence INTEGER NOT NULL,
            saved_at INTEGER NOT NULL, changes_json TEXT NOT NULL,
            PRIMARY KEY(session_id, epoch, sequence)
        );
        CREATE TABLE journal_submission_attempts (session_id TEXT, epoch TEXT, item_id TEXT, id INTEGER);
        CREATE TABLE journal_rewind_checkpoints (session_id TEXT, item_id TEXT, captured_at INTEGER, PRIMARY KEY(session_id, item_id)) WITHOUT ROWID;
        CREATE TABLE journal_item_aliases (session_id TEXT, epoch TEXT, provider_item_id TEXT, item_id TEXT, PRIMARY KEY(session_id, epoch, provider_item_id)) WITHOUT ROWID;
        CREATE TABLE journal_input_end_observations (session_id TEXT, epoch TEXT, source_item_key TEXT, observation_json TEXT, PRIMARY KEY(session_id, epoch, source_item_key)) WITHOUT ROWID;
        CREATE TABLE journal_send_receipts (session_id TEXT, epoch TEXT, message_id TEXT, payload_json TEXT, PRIMARY KEY(session_id, epoch, message_id)) WITHOUT ROWID;
        CREATE TABLE journal_outline_cache (session_id TEXT, epoch TEXT, outline_json TEXT, PRIMARY KEY(session_id, epoch)) WITHOUT ROWID;
        """
    )
    last_seq = max((e[0] for e in events), default=0)
    c.execute(
        "INSERT INTO agent_session_records VALUES (?, ?)",
        (sid, json.dumps({"sessionId": sid, "title": "Synthetic Orca Session", "updatedAt": 1700000100000})),
    )
    c.execute(
        "INSERT INTO journal_chat_state (session_id, workspace_id, epoch, last_sequence, retained_sequence, last_activity_at) VALUES (?, 'ws-1', ?, ?, ?, ?)",
        (sid, epoch, last_seq, last_seq, 1700000100000),
    )
    for ord_v, seq_v, fence, iid, kind, role, text in items:
        payload = json.dumps({"itemId": iid, "body": {"kind": kind, "role": role, "blocks": [{"type": "text", "text": text}]}})
        c.execute(
            "INSERT INTO journal_items (session_id, epoch, item_id, ordinal, sequence, owner_fence, kind, message_role, payload_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (sid, epoch, iid, ord_v, seq_v, fence, kind, role, payload),
        )
    for seq_v, at_ms in events:
        c.execute("INSERT INTO journal_events VALUES (?, ?, ?, ?, '{}')", (sid, epoch, seq_v, at_ms))
    c.execute("INSERT INTO journal_outline_cache VALUES (?, ?, '{}')", (sid, epoch))
    c.commit()
    c.close()


def _iso_utc(sec: int) -> str:
    import datetime
    return datetime.datetime.fromtimestamp(sec, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _build_standalone_fixture(base_dir: Path, cid: str = "synth-agy-0001") -> dict:
    base_ts = 1700000000
    long_filler = "context paragraph " * 7000  # >120 KB to exercise multi-chunk slicing
    steps_spec = [
        (0, 14, base_ts + 0, b"hello"),
        (1, 15, base_ts + 5, b"ok"),
        (2, 101, base_ts + 6, _make_hook_payload("已识别开场问候，准备正常回答。")),
        (3, 14, base_ts + 10, b"trigger"),
        (4, 15, base_ts + 15, b"refused"),
        (5, 14, base_ts + 20, b"follow"),
        (6, 15, base_ts + 25, b"done"),
    ]
    agy_db = base_dir / "conversations" / f"{cid}.db"
    sum_db = base_dir / "conversation_summaries.db"
    hub_pb = base_dir / "agyhub_summaries_proto.pb"
    ct_pb = base_dir / "chapter_titles" / f"{cid}.pb"
    logs_dir = base_dir / "brain" / cid / ".system_generated" / "logs"
    tr = logs_dir / "transcript.jsonl"
    tr_full = logs_dir / "transcript_full.jsonl"
    c_tr = logs_dir / "chunks" / "transcript"
    c_tf = logs_dir / "chunks" / "transcript_full"
    steps_dir = base_dir / "brain" / cid / ".system_generated" / "steps"

    _create_agy_db(agy_db, cid, steps_spec)
    _create_summaries_db(sum_db, cid, "Synthetic AGY Session", len(steps_spec), 5, base_ts + 25, base_ts + 20)
    hub_pb.write_bytes(_make_agyhub_pb(cid, _make_raw_summary(len(steps_spec), 5, base_ts + 25, base_ts + 20)))
    ct_pb.parent.mkdir(parents=True, exist_ok=True)
    ct_pb.write_bytes(_make_chapter_pb([(0, 2, "Opening"), (3, 6, "Refusal Branch")]))

    entries = [
        {"step_index": 0, "type": "USER_INPUT", "created_at": _iso_utc(base_ts + 0), "content": "<USER_REQUEST>Hello</USER_REQUEST>"},
        {"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": _iso_utc(base_ts + 5), "content": "Hi there! " + long_filler, "thinking": "Greeting received cleanly."},
        {"step_index": 2, "type": "GENERIC", "created_at": _iso_utc(base_ts + 6), "content": "hook marker"},
        {"step_index": 3, "type": "USER_INPUT", "created_at": _iso_utc(base_ts + 10), "content": "<USER_REQUEST>Test case</USER_REQUEST>"},
        {"step_index": 4, "type": "PLANNER_RESPONSE", "created_at": _iso_utc(base_ts + 15), "content": "I cannot assist with that request.", "thinking": "Triggered automated safety filter policy."},
        {"step_index": 5, "type": "USER_INPUT", "created_at": _iso_utc(base_ts + 20), "content": "<USER_REQUEST>Follow up</USER_REQUEST>"},
        {"step_index": 6, "type": "PLANNER_RESPONSE", "created_at": _iso_utc(base_ts + 25), "content": "Okay."},
    ]
    logs_dir.mkdir(parents=True, exist_ok=True)
    raw = "\n".join(json.dumps(e, ensure_ascii=False) for e in entries) + "\n"
    tr.write_text(raw, encoding="utf-8")
    tr_full.write_text(raw, encoding="utf-8")
    _rebuild_chunks(tr, c_tr)
    _rebuild_chunks(tr_full, c_tf)
    assert len(list(c_tr.glob("*.jsonl"))) >= 2, "Expected multi-chunk (>=2) fixture!"
    (steps_dir / "6").mkdir(parents=True, exist_ok=True)
    (steps_dir / "6" / "output.txt").write_text("orphan-artifact", encoding="utf-8")

    return {
        "source": "antigravity",
        "key": f"antigravity:{cid}",
        "title": "Synthetic AGY Session",
        "conv_id": cid,
        "agy_db": str(agy_db),
        "conv_summaries_db": str(sum_db),
        "transcript": str(tr),
        "transcript_full": str(tr_full),
        "chunks_transcript": str(c_tr),
        "chunks_transcript_full": str(c_tf),
        "steps_dir": str(steps_dir),
        "agyhub_summaries_pb": str(hub_pb),
        "chapter_titles_pb": str(ct_pb),
    }


def test_1_standalone_truncate_highlight_zh_restore(tmp: Path) -> None:
    print("=== TEST 1: Standalone AGY multi-chunk truncate + highlight + hook zh + restore ===")
    base = tmp / "t1_agy"
    snaps = tmp / "t1_snaps"
    paths = _build_standalone_fixture(base)
    cid = paths["conv_id"]
    orig_hub_sha = _sha256(Path(paths["agyhub_summaries_pb"]))
    orig_ct_sha = _sha256(Path(paths["chapter_titles_pb"]))
    orig_tr_sha = _sha256(Path(paths["transcript"]))

    tl = load_session_turns(paths)
    turns = tl["turns"]
    assert len(turns) == 3
    assert turns[0]["thinking_zh_source"] == "hook" and "已识别开场问候" in turns[0]["thinking_zh"]
    assert turns[1]["safety_suspect"] is True and len(turns[1]["safety_snippets"]) >= 1
    for sn in turns[1]["safety_snippets"]:
        for s, e, _lbl in sn["spans"]:
            assert 0 <= s < e <= len(sn["text"])

    res = truncate_session(paths, keep_max_step=2, dry_run=False, backup_root=snaps)
    assert res["integrity_check"] == "ok" and res["agyhub_pb_updated"] is True
    assert not (Path(paths["steps_dir"]) / "6").exists()
    h = check_health(paths)
    assert h["ok"] is True, f"Unexpected health issues: {h['issues']}"

    # Verify agyhub_summaries_proto.pb updated to 3 steps
    hub_fields = parse_proto_fields(Path(paths["agyhub_summaries_pb"]).read_bytes())
    step_cnt = None
    for fn, wt, v in hub_fields:
        if fn == 1 and wt == 2:
            ef = parse_proto_fields(bytes(v))
            ecid = next((bytes(ev).decode() for efn, ewt, ev in ef if efn == 1 and ewt == 2), "")
            if ecid == cid:
                rs = next(bytes(ev) for efn, ewt, ev in ef if efn == 2 and ewt == 2)
                step_cnt = next(int(sv) for sfn, swt, sv in parse_proto_fields(rs) if sfn == 2 and swt == 0)
    assert step_cnt == 3

    # Verify FTS5 & chapter_titles trimmed
    cs = sqlite3.connect(paths["conv_summaries_db"])
    assert cs.execute("SELECT step_count FROM conversations_fts WHERE conversation_id=? AND chunk_index=-1", (cid,)).fetchone()[0] == 3
    assert cs.execute("SELECT COUNT(*) FROM conversations_fts WHERE conversation_id=? AND chunk_index>=0 AND chunk_last_step > 2", (cid,)).fetchone()[0] == 0
    cs.close()

    # A missing or corrupted file must fail before any live file is changed.
    snap = Path(res["snapshot"]["dir"])
    payload = snap / "logs" / Path(paths["transcript"]).name
    saved = payload.read_bytes()

    def live_hashes():
        return {p: _sha256(p) for p in base.rglob("*") if p.is_file()}

    before = live_hashes()
    for damaged in (None, bytes([saved[0] ^ 1]) + saved[1:]):
        if damaged is None:
            payload.unlink()
        else:
            payload.write_bytes(damaged)
        try:
            restore_snapshot(snap)
        except (ValueError, FileNotFoundError):
            pass
        else:
            raise AssertionError("Incomplete snapshot was accepted")
        assert live_hashes() == before
    payload.write_bytes(saved)

    # Rollback byte-exact
    rst = restore_snapshot(res["snapshot"]["dir"], dry_run=False)
    assert rst["quick_checks"][f"{cid}.db"] == "ok"
    assert _sha256(Path(paths["agyhub_summaries_pb"])) == orig_hub_sha
    assert _sha256(Path(paths["chapter_titles_pb"])) == orig_ct_sha
    assert _sha256(Path(paths["transcript"])) == orig_tr_sha
    assert (Path(paths["steps_dir"]) / "6" / "output.txt").exists()
    assert (snap / "archived_step_dirs" / "6" / "output.txt").exists()
    print("  [PASS] TEST 1")


def test_2_orca_dual_db_truncate_restore(tmp: Path) -> None:
    print("=== TEST 2: Orca dual-DB synchronized truncate + restore ===")
    sb = tmp / "t2_orca"
    snaps = tmp / "t2_snaps"
    cid = "synth-orca-native-01"
    sid = "synth-orca-sess-01"
    epoch = "synth-epoch-01"
    base_ts = 1700001000
    agy_db = sb / f"{cid}.db"
    orca_db = sb / "agent-session-domain.db"
    tr = sb / "logs" / "transcript.jsonl"
    tr_full = sb / "logs" / "transcript_full.jsonl"
    c_tr = sb / "logs" / "chunks" / "transcript"
    c_tf = sb / "logs" / "chunks" / "transcript_full"

    _create_agy_db(agy_db, cid, [
        (0, 14, base_ts + 0, b"u1"), (1, 15, base_ts + 2, b"a1"),
        (2, 14, base_ts + 4, b"u2"), (3, 15, base_ts + 6, b"a2"),
    ])
    tr.parent.mkdir(parents=True, exist_ok=True)
    raw = "\n".join(json.dumps({"step_index": i, "type": "USER_INPUT" if i % 2 == 0 else "PLANNER_RESPONSE", "created_at": _iso_utc(base_ts + i * 2), "content": f"m{i}"}) for i in range(4)) + "\n"
    tr.write_text(raw, encoding="utf-8")
    tr_full.write_text(raw, encoding="utf-8")
    _rebuild_chunks(tr, c_tr)
    _rebuild_chunks(tr_full, c_tf)

    items = [
        (1, 10, 1, f"legacy:antigravity:{cid}:step%3A0", "message", "user", "u1"),
        (2, 12, 1, f"legacy:antigravity:{cid}:step%3A1", "message", "assistant", "a1"),
        (3, 20, 1, f"legacy:antigravity:{cid}:step%3A2", "message", "user", "u2"),
        (4, 22, 1, f"legacy:antigravity:{cid}:step%3A3", "message", "assistant", "a2"),
    ]
    events = [(10, 1700001000000), (12, 1700001002000), (20, 1700001004000), (22, 1700001006000)]
    _create_orca_db(orca_db, sid, epoch, items, events)

    paths = {
        "source": "orca", "key": f"orca:{sid}", "title": "Synthetic Orca", "conv_id": cid,
        "agy_db": str(agy_db), "conv_summaries_db": "", "transcript": str(tr), "transcript_full": str(tr_full),
        "chunks_transcript": str(c_tr), "chunks_transcript_full": str(c_tf), "steps_dir": "",
        "orca_session_id": sid, "orca_epoch": epoch, "orca_db": str(orca_db), "slot_hash": "synthslot",
    }

    res = truncate_session(paths, keep_max_step=1, sync_orca=True, dry_run=False, backup_root=snaps)
    assert res["orca"]["keep_max_ordinal"] == 2 and res["orca"]["keep_max_sequence"] == 12
    assert check_health(paths)["ok"] is True

    co = sqlite3.connect(str(orca_db))
    assert co.execute("SELECT COUNT(*), MAX(ordinal), MAX(sequence) FROM journal_items").fetchone() == (2, 2, 12)
    assert co.execute("SELECT last_sequence FROM journal_chat_state").fetchone()[0] == 12
    co.close()

    # A manifest for two stores must include both databases, not just one.
    manifest = Path(res["snapshot"]["dir"]) / "SNAPSHOT.json"
    original = manifest.read_bytes()
    before = (_sha256(orca_db), _sha256(agy_db))
    for omitted in ("agy_db", "orca_db"):
        record = json.loads(original)
        record["files"] = [f for f in record["files"] if f["src"] != paths[omitted]]
        manifest.write_text(json.dumps(record), encoding="utf-8")
        try:
            restore_snapshot(manifest.parent)
        except ValueError:
            pass
        else:
            raise AssertionError(f"Accepted a dual-store snapshot without {omitted}")
        assert before == (_sha256(orca_db), _sha256(agy_db))
    manifest.write_bytes(original)

    rst = restore_snapshot(res["snapshot"]["dir"], dry_run=False)
    assert rst["quick_checks"]["agent-session-domain.db"] == "ok"
    co2 = sqlite3.connect(str(orca_db))
    assert co2.execute("SELECT COUNT(*) FROM journal_items").fetchone()[0] == 4
    co2.close()
    print("  [PASS] TEST 2")


def test_3_tail_zombie_cleanup(tmp: Path) -> None:
    print("=== TEST 3: Tail zombie-chunk detection & one-click cleanup ===")
    sb = tmp / "t3_zombie"
    snaps = tmp / "t3_snaps"
    cid = "synth-zombie-01"
    sid = "synth-orca-zombie-01"
    epoch = "synth-ep-z"
    base_ts = 1700002000
    agy_db = sb / f"{cid}.db"
    orca_db = sb / "agent-session-domain.db"
    tr = sb / "logs" / "transcript.jsonl"
    tr_full = sb / "logs" / "transcript_full.jsonl"
    c_tr = sb / "logs" / "chunks" / "transcript"
    c_tf = sb / "logs" / "chunks" / "transcript_full"

    _create_agy_db(agy_db, cid, [(0, 14, base_ts, b"u0"), (1, 15, base_ts + 5, b"a1")])
    tr.parent.mkdir(parents=True, exist_ok=True)
    # Duplicate step 1 with stale timestamp + bad chunk parity
    raw = "\n".join([
        json.dumps({"step_index": 0, "type": "USER_INPUT", "created_at": _iso_utc(base_ts), "content": "u0"}),
        json.dumps({"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": _iso_utc(base_ts - 500), "content": "OLD ZOMBIE"}),
        json.dumps({"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": _iso_utc(base_ts + 5), "content": "FRESH"}),
    ]) + "\n"
    tr.write_text(raw, encoding="utf-8")
    tr_full.write_text(raw, encoding="utf-8")
    c_tr.mkdir(parents=True, exist_ok=True)
    c_tf.mkdir(parents=True, exist_ok=True)
    (c_tr / "00000000.jsonl").write_text("stale chunk\n", encoding="utf-8")
    (c_tf / "00000000.jsonl").write_text("stale chunk\n", encoding="utf-8")

    items = [
        (1, 10, 1, f"legacy:antigravity:{cid}:step%3A0", "message", "user", "u0"),
        (2, 20, 0, f"legacy:antigravity:{sid}:continued-outside%3Astep%3A1", "status", "", "Continued outside"),
        (3, 20, 0, f"legacy:antigravity:{cid}:step%3A1", "message", "assistant", "OLD ZOMBIE"),
    ]
    events = [(10, 1), (20, 2)]
    _create_orca_db(orca_db, sid, epoch, items, events)

    paths = {
        "source": "orca", "key": f"orca:{sid}", "title": "Zombie", "conv_id": cid,
        "agy_db": str(agy_db), "conv_summaries_db": "", "transcript": str(tr), "transcript_full": str(tr_full),
        "chunks_transcript": str(c_tr), "chunks_transcript_full": str(c_tf), "steps_dir": "",
        "orca_session_id": sid, "orca_epoch": epoch, "orca_db": str(orca_db), "slot_hash": "zslot",
    }
    hb = check_health(paths)
    assert not hb["ok"] and hb["can_auto_clean_zombies"] is True
    rep = clean_zombie_chunks(paths, dry_run=False, backup_root=snaps)
    assert rep["files"]["transcript"]["removed_zombies"] == 1
    assert b"OLD ZOMBIE" not in tr.read_bytes()
    assert b"FRESH" in tr.read_bytes()
    assert check_health(paths)["ok"] is True
    print("  [PASS] TEST 3")


def test_4_historical_continued_outside_guard(tmp: Path) -> None:
    print("=== TEST 4: Historical mid-stream continued-outside guard ===")
    sb = tmp / "t4_hist"
    snaps = tmp / "t4_snaps"
    old_cid = "synth-old-conv"
    new_cid = "synth-new-conv"
    sid = "synth-orca-hist-01"
    epoch = "synth-ep-h"
    base_ts = 1700003000
    agy_db = sb / f"{new_cid}.db"
    orca_db = sb / "agent-session-domain.db"
    tr = sb / "logs" / "transcript.jsonl"
    tr_full = sb / "logs" / "transcript_full.jsonl"
    c_tr = sb / "logs" / "chunks" / "transcript"
    c_tf = sb / "logs" / "chunks" / "transcript_full"

    _create_agy_db(agy_db, new_cid, [(0, 14, base_ts, b"u0"), (1, 15, base_ts + 2, b"a1")])
    tr.parent.mkdir(parents=True, exist_ok=True)
    raw = "\n".join([
        json.dumps({"step_index": 0, "type": "USER_INPUT", "created_at": _iso_utc(base_ts), "content": "u0"}),
        json.dumps({"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": _iso_utc(base_ts + 2), "content": "a1"}),
    ]) + "\n"
    tr.write_text(raw, encoding="utf-8")
    tr_full.write_text(raw, encoding="utf-8")
    _rebuild_chunks(tr, c_tr)
    _rebuild_chunks(tr_full, c_tf)

    items = [
        (1, 10, 1, f"legacy:antigravity:{old_cid}:step%3A0", "message", "user", "old"),
        (2, 20, 0, f"legacy:antigravity:{sid}:continued-outside%3Astep%3A1", "status", "", "old outside"),
        (3, 20, 0, f"legacy:antigravity:{old_cid}:step%3A1", "message", "assistant", "old imported"),
        (4, 30, 1, f"legacy:antigravity:{new_cid}:step%3A0", "message", "user", "new normal"),
    ]
    events = [(10, 1), (20, 2), (30, 3)]
    _create_orca_db(orca_db, sid, epoch, items, events)

    paths = {
        "source": "orca", "key": f"orca:{sid}", "title": "Hist Guard", "conv_id": new_cid,
        "agy_db": str(agy_db), "conv_summaries_db": "", "transcript": str(tr), "transcript_full": str(tr_full),
        "chunks_transcript": str(c_tr), "chunks_transcript_full": str(c_tf), "steps_dir": "",
        "orca_session_id": sid, "orca_epoch": epoch, "orca_db": str(orca_db), "slot_hash": "hslot",
    }
    h = check_health(paths)
    assert h["ok"] is True and h["can_auto_clean_zombies"] is False
    assert h["stats"]["orca_journal"]["historical_only"] is True
    rep = clean_zombie_chunks(paths, dry_run=False, backup_root=snaps)
    assert rep["orca_cleanup"] is None and rep.get("orca_skipped_reason") == "historical_or_non_tail"
    co = sqlite3.connect(str(orca_db))
    assert co.execute("SELECT COUNT(*) FROM journal_items").fetchone()[0] == 4
    co.close()
    print("  [PASS] TEST 4")


def test_5_auto_discovery_env_overrides(tmp: Path) -> None:
    print("=== TEST 5: Auto-discovery & env-override checks ===")
    old_env = {k: os.environ.get(k) for k in ("CONTEXT_SURGEON_DATA_DIR", "ANTIGRAVITY_DATA_DIR", "ORCA_USER_DATA_PATH")}
    try:
        os.environ["CONTEXT_SURGEON_DATA_DIR"] = str(tmp / "custom_data")
        os.environ["ANTIGRAVITY_DATA_DIR"] = str(tmp / "custom_agy")
        os.environ["ORCA_USER_DATA_PATH"] = str(tmp / "custom_orca")
        assert cfg.detect_backup_root() == tmp / "custom_data"
        assert cfg.detect_antigravity_data_dir() == tmp / "custom_agy"
        assert cfg.detect_orca_data_dir() == tmp / "custom_orca"
        py_exe = cfg.get_python_exe()
        assert "windowsapps" not in py_exe.lower()
    finally:
        for k, v in old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    print("  [PASS] TEST 5")


def test_6_web_api_smoke(tmp: Path) -> None:
    print("=== TEST 6: Isolated Web API smoke test (synthetic data only) ===")
    agy_dir = tmp / "web_agy"
    orca_dir = tmp / "web_orca"
    data_dir = tmp / "web_data"
    orca_dir.mkdir(parents=True, exist_ok=True)
    data_dir.mkdir(parents=True, exist_ok=True)
    paths = _build_standalone_fixture(agy_dir, cid="synth-web-0001")

    env = {
        k: v for k, v in os.environ.items()
        if not k.startswith(("OPENAI_", "CODEX_", "ORCA_", "CONTEXT_SURGEON_", "ANTIGRAVITY_"))
    }
    env["ANTIGRAVITY_DATA_DIR"] = str(agy_dir)
    env["ORCA_USER_DATA_PATH"] = str(orca_dir)
    env["CONTEXT_SURGEON_DATA_DIR"] = str(data_dir)
    env["HOME"] = env["USERPROFILE"] = str(tmp / "web_home")
    env["APPDATA"] = env["LOCALAPPDATA"] = env["HOME"]
    env["CODEX_HOME"] = str(tmp / "web_codex")
    # This fixture exercises only AGY. Do not launch a CLI or inspect live apps.
    bootstrap = """
import functools, sys
sys.path.insert(0, sys.argv.pop(1))
import server
server.list_all_sessions = functools.partial(server.list_all_sessions, include_codex=False)
server._get_live = lambda: {}
server.main()
"""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    proc = subprocess.Popen(
        [sys.executable, "-I", "-B", "-c", bootstrap, str(ROOT), "--port", str(port), "--no-open"],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    try:
        for _ in range(30):
            time.sleep(0.15)
            if proc.poll() is not None:
                raise RuntimeError("Synthetic server exited before it was ready")
            try:
                with NO_PROXY.open(f"http://127.0.0.1:{port}/api/ping", timeout=1) as r:
                    d = json.loads(r.read().decode("utf-8"))
                    if d.get("app") == "context-surgeon":
                        assert len(d.get("ui_version", "")) == 12
                        break
            except Exception:
                continue
        else:
            raise RuntimeError(f"Synthetic Web server failed to start on port {port}")

        assert (tmp / "web_home" / ".context-surgeon" / "runtime.json").is_file()

        for route in ("/favicon.ico", "/icon.png", "/manifest.json"):
            with NO_PROXY.open(f"http://127.0.0.1:{port}{route}", timeout=3) as r:
                assert r.status == 200 and len(r.read()) > 10

        with NO_PROXY.open(f"http://127.0.0.1:{port}/api/sessions", timeout=5) as r:
            sd = json.loads(r.read().decode("utf-8"))
        assert sd["ok"] and len(sd["sessions"]) == 1

        key = paths["key"]
        origin = f"http://127.0.0.1:{port}"
        for source, mime, expected in (
            (origin, "application/json", 200),
            ("https://example.invalid", "application/json", 403),
            (origin, "text/plain", 415),
        ):
            req = urllib.request.Request(
                origin + "/api/preview",
                data=json.dumps({"key": key, "keep_max_step": 2}).encode(),
                headers={"Origin": source, "Content-Type": mime},
            )
            try:
                with NO_PROXY.open(req, timeout=5) as response:
                    assert response.status == expected and json.load(response)["ok"]
            except urllib.error.HTTPError as exc:
                assert exc.code == expected
                exc.close()

        with NO_PROXY.open(f"http://127.0.0.1:{port}/api/session?key={key}", timeout=5) as r:
            det = json.loads(r.read().decode("utf-8"))
        assert det["ok"] and det["health"]["ok"] is True
        turns = det["timeline"]["turns"]
        assert turns[0]["thinking_zh_source"] == "hook"
        assert turns[1]["safety_suspect"] is True and len(turns[1]["safety_snippets"]) > 0
        print("  [PASS] TEST 6")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()
            proc.wait()


class SyntheticE2ETests(unittest.TestCase):
    def setUp(self) -> None:
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="ctx_surgeon_synth_")))
        self.assertEqual(cfg.ORCA_DATA_DIR, data_sources.ORCA)
        self.assertEqual(cfg.RUNTIME_CONFIG_PATH, data_sources.HOME / ".context-surgeon" / "runtime.json")

    def test_1_standalone_truncate_highlight_zh_restore(self) -> None:
        test_1_standalone_truncate_highlight_zh_restore(self.root)

    def test_2_orca_dual_db_truncate_restore(self) -> None:
        test_2_orca_dual_db_truncate_restore(self.root)

    def test_3_tail_zombie_cleanup(self) -> None:
        test_3_tail_zombie_cleanup(self.root)

    def test_4_historical_continued_outside_guard(self) -> None:
        test_4_historical_continued_outside_guard(self.root)

    def test_5_auto_discovery_env_overrides(self) -> None:
        test_5_auto_discovery_env_overrides(self.root)

    def test_6_web_api_smoke(self) -> None:
        test_6_web_api_smoke(self.root)


if __name__ == "__main__":
    unittest.main(verbosity=2)
