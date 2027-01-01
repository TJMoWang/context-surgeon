"""Synthetic sessions shared by the adapter and guard tests. Import before engine.*."""
from __future__ import annotations

import datetime as dt
import json
import os
import sqlite3
import sys
import tempfile
from contextlib import closing
from pathlib import Path

# Discovery functions bind default paths at import time. Fail closed on a mixed
# test/application process instead of silently inheriting the live defaults.
if "engine.config" in sys.modules:
    raise RuntimeError("Run this suite in a fresh interpreter with sandbox_data loaded first")

_tmp = tempfile.TemporaryDirectory(prefix="surgeon_sources_")
HOME = Path(_tmp.name)
AGY = HOME / "agy"
ORCA = HOME / "orca"
for key in list(os.environ):
    if key.startswith(("OPENAI_", "CODEX_", "ORCA_", "CONTEXT_SURGEON_")):
        del os.environ[key]
os.environ.update(
    HOME=str(HOME), USERPROFILE=str(HOME), APPDATA=str(HOME), LOCALAPPDATA=str(HOME),
    CODEX_HOME=str(HOME / "codex"), ORCA_USER_DATA_PATH=str(ORCA),
    ANTIGRAVITY_DATA_DIR=str(AGY), CONTEXT_SURGEON_DATA_DIR=str(HOME / "backups"),
    CONTEXT_SURGEON_PYTHON=sys.executable, PYTHONPATH="",
    HTTP_PROXY="http://127.0.0.1:1", HTTPS_PROXY="http://127.0.0.1:1",
    ALL_PROXY="http://127.0.0.1:1", NO_PROXY="localhost,127.0.0.1",
    OPENAI_BASE_URL="http://127.0.0.1:1/v1",
)
(HOME / "codex").mkdir()
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from engine.config import CHUNK_SIZE
from engine.proto_wire import make_timestamp_proto, serialize_proto_fields as proto

# Distinct fixed identifiers make failures reproducible.
SID = "00000000-0000-4000-8000-000000000001"
EPOCH = "00000000-0000-4000-8000-000000000002"
CID = "00000000-0000-4000-8000-000000000003"
SOLO = "00000000-0000-4000-8000-000000000004"
CODEX_SID = "00000000-0000-4000-8000-000000000005"
SLOT = "0" * 31 + "6"


def standalone():
    if not (AGY / "conversations" / f"{SOLO}.db").is_file():
        agy(AGY, SOLO, 24)


def agy(root: Path, cid: str, count: int):
    """Build steps and matching transcript, split logs, summaries and FTS5."""
    db = root / "conversations" / f"{cid}.db"
    summaries = root / "conversation_summaries.db"
    logs = root / "brain" / cid / ".system_generated/logs"
    chunks = logs / "chunks"
    db.parent.mkdir(parents=True, exist_ok=True)
    logs.mkdir(parents=True, exist_ok=True)
    messages = []
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.executescript("""
            CREATE TABLE steps(idx INTEGER PRIMARY KEY, step_type INT, status INT, metadata BLOB, step_payload BLOB);
            CREATE TABLE gen_metadata(idx INTEGER PRIMARY KEY, data BLOB);
            CREATE TABLE executor_metadata(idx INTEGER PRIMARY KEY, data BLOB);
        """)
        for i in range(count):
            sec = 1700000000 + i
            meta = proto([(1, 2, make_timestamp_proto(sec, 0))])
            conn.execute("INSERT INTO steps VALUES (?,?,?,?,?)", (i, 14 + i % 2, 1, meta, b""))
            messages.append(dict(step_index=i, content=f"Synthetic {i} 示例 🌊 " + "x" * 80,
                                 type="PLANNER_RESPONSE" if i % 2 else "USER_INPUT",
                                 created_at=dt.datetime.fromtimestamp(sec, dt.timezone.utc).isoformat()))
    data = "".join(json.dumps(m, ensure_ascii=False) + "\n" for m in messages).encode()
    for name in ("transcript", "transcript_full"):
        (logs / (name + ".jsonl")).write_bytes(data)
        (chunks / name).mkdir(parents=True)
        for i in range(0, len(data), CHUNK_SIZE):
            (chunks / name / f"{i//CHUNK_SIZE:08d}.jsonl").write_bytes(data[i:i+CHUNK_SIZE])
    blob = proto([(2, 0, count), (3, 0, count - 2)])
    with closing(sqlite3.connect(summaries)) as conn, conn:
        conn.executescript("""
            CREATE TABLE conversation_summaries(conversation_id PRIMARY KEY,title,preview,step_count,
              last_modified_time,workspace_uris,status,raw_summary,last_user_input_step_index,last_user_input_time);
            CREATE VIRTUAL TABLE conversations_fts USING fts5(conversation_id UNINDEXED,chunk_index UNINDEXED,
              chunk_first_step,chunk_last_step,last_modified_time,step_count,last_step_created_at,archived,
              user_step_byte_offsets,agent_step_byte_offsets,title,workspace,project,user_body,agent_body);
        """)
        conn.execute("INSERT INTO conversation_summaries VALUES(?,?,?,?,?,?,?,?,?,?)",
                     (cid, "合成会话", "", count, "", "[]", 1, blob, count-2, ""))
        for idx in (-1, 0):
            conn.execute("INSERT INTO conversations_fts(conversation_id,chunk_index,chunk_last_step,step_count)"
                         " VALUES(?,?,?,?)", (cid, idx, count-1, count))
    entry = proto([(1, 2, cid.encode()), (2, 2, blob)])
    (root / "agyhub_summaries_proto.pb").write_bytes(proto([(1, 2, entry)]))
    (root / "chapter_titles").mkdir(exist_ok=True)
    (root / "chapter_titles" / f"{cid}.pb").write_bytes(
        proto([(1, 2, proto([(2, 0, i)])) for i in (1, count-1)]))


def orca(db: Path, *, codex_tid=""):
    db.parent.mkdir(parents=True, exist_ok=True)
    cid = CID
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.executescript("""
            CREATE TABLE agent_session_records(session_id PRIMARY KEY,record_json);
            CREATE TABLE journal_chat_state(session_id PRIMARY KEY,epoch,last_sequence,retained_sequence,
              queue_revision,accepted_handover_sequence,queue_failure_boundary,derived_turn_item_id,
              last_activity_at,history_origin_json);
            CREATE TABLE journal_items(session_id,epoch,ordinal,sequence,item_id,kind,message_role,
              payload_json,owner_fence,turn_id,provider_turn_id,codex_turn_id,turn_item_id,
              PRIMARY KEY(session_id,epoch,ordinal));
            CREATE TABLE journal_events(session_id,sequence,payload);
            CREATE TABLE journal_submission_attempts(session_id,epoch,item_id);
            CREATE TABLE journal_rewind_checkpoints(session_id,item_id);
            CREATE TABLE journal_item_aliases(session_id,epoch,item_id);
            CREATE TABLE journal_input_end_observations(session_id,epoch,source_item_key);
            CREATE TABLE journal_send_receipts(session_id,epoch,message_id);
            CREATE TABLE journal_outline_cache(session_id,epoch);
        """)
        def session(sid, provider, handle):
            record = dict(provider=provider, providerHandleChain=[{"handle":handle}])
            conn.execute("INSERT INTO agent_session_records VALUES(?,?)", (sid, json.dumps(record)))
            conn.execute("INSERT INTO journal_chat_state VALUES(?,?,2378,0,2378,0,0,NULL,1,'{}')", (sid,EPOCH))
        session(SID, "antigravity", {"nativeId":cid})
        if codex_tid:
            session(CODEX_SID, "codex", {"threadId": codex_tid})
        for n in range(1, 794):
            iid = f"{cid}:step-{max(0,n-162)}:{n}"
            conn.execute("INSERT INTO journal_items VALUES(?,?,?,?,?,'message','user','{}',?,NULL,NULL,NULL,NULL)",
                         (SID, EPOCH, n, 1585+n, iid, 1))
            conn.execute("INSERT INTO journal_events VALUES(?,?,'{}')", (SID,1585+n))
