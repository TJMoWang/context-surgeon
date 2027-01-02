"""Tests for modular adapters, Codex health/backups, Orca-Codex journal sync, and semantic judge."""

from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import threading
import unittest
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import sandbox_data as data_sources  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from engine import codex_engine  # noqa: E402
from engine.adapters import registry  # noqa: E402
from engine.detectors import rules, semantic_judge  # noqa: E402
from engine.orca_journal import (  # noqa: E402
    apply_orca_journal_cutoff,
    create_orca_only_snapshot,
    resolve_orca_codex_cutoff,
)
from engine.surgeon import restore_snapshot  # noqa: E402


class _FakeRpcServer:
    def __init__(self, tid: str, fork_id: str, turns: list[dict], archived_rows: list[dict] | None = None) -> None:
        self.tid = tid
        self.fork_id = fork_id
        self.turns = list(turns)
        self.forks: dict[str, dict] = {}
        self.archived_rows = list(archived_rows or [])

    def call(self, method: str, **params) -> dict:
        if method == "thread/list":
            if params.get("archived"):
                rows = list(self.archived_rows)
            else:
                rows = [{
                    "id": self.tid,
                    "name": "主会话",
                    "updatedAt": 1798000000,
                    "createdAt": 1797990000,
                    "cwd": str(data_sources.HOME / "workspace"),
                    "model": "mock-model",
                    "modelProvider": "openai",
                    "historyMode": "paginated",
                    "forkedFromId": "",
                    "status": {"type": "idle"},
                    "ephemeral": False,
                }]
                for fid, fmeta in self.forks.items():
                    rows.append({
                        "id": fid,
                        "name": fmeta["name"],
                        "updatedAt": 1798000100,
                        "createdAt": 1798000100,
                        "cwd": str(data_sources.HOME / "workspace"),
                        "model": "mock-model",
                        "modelProvider": "openai",
                        "historyMode": "paginated",
                        "forkedFromId": self.tid,
                        "status": {"type": "idle"},
                        "ephemeral": False,
                    })
            inc = params.get("includedThreadIds")
            if inc:
                rows = [r for r in rows if r["id"] in inc]
            return {"data": rows, "nextCursor": None}
        if method == "thread/read":
            return {
                "thread": {
                    "id": self.tid,
                    "historyMode": "paginated",
                    "ephemeral": False,
                    "status": {"type": "idle"},
                    "path": "",
                }
            }
        if method == "thread/goal/get":
            return {"goal": {"status": "none"}}
        if method == "thread/turns/list":
            tid = params["threadId"]
            src_turns = self.forks[tid]["turns"] if tid in self.forks else self.turns
            return {
                "data": [
                    {
                        "id": t["id"],
                        "status": t["status"],
                        "startedAt": t.get("startedAt", 1798000000),
                        "items": [
                            {"type": "userMessage", "content": [{"type": "text", "text": t["user"]}]},
                            {"type": "agentMessage", "text": t["assistant"]},
                        ],
                    }
                    for t in src_turns
                ],
                "nextCursor": None,
            }
        if method == "thread/fork":
            fid = self.fork_id
            self.forks[fid] = {"name": "", "turns": list(self.turns), "forkedFromId": self.tid}
            return {"thread": {"id": fid, "ephemeral": False, "forkedFromId": self.tid}}
        if method == "thread/name/set":
            self.forks[params["threadId"]]["name"] = params["name"]
            return {}
        raise AssertionError(f"Unexpected RPC method: {method}")


class TestModularUpgrades(unittest.TestCase):
    def test_01_registry_dual_axis_discovery(self) -> None:
        tid = "00000000-0000-4000-8000-000000000007"
        host_key = "orca:" + data_sources.CODEX_SID
        data_sources.standalone()
        data_sources.agy(data_sources.ORCA / "agy-sessions" / data_sources.SLOT, data_sources.CID, 632)
        data_sources.orca(data_sources.ORCA / "agent-session-domain.db", codex_tid=tid)
        @contextmanager
        def rpc():
            yield _FakeRpcServer(tid, "", [])
        with patch.object(codex_engine, "_connect", rpc), patch.object(codex_engine, "find_codex_exe", return_value="fixture"):
            sessions = registry.list_all_sessions(refresh_codex=True)
        labels = {s.get("harness_label") for s in sessions}
        self.assertIn("Orca · AGY", labels)
        self.assertIn("AGY", labels)
        self.assertIn("Codex", labels)
        self.assertIn("Orca · Codex", labels)

        orca_codex = [s for s in sessions if s.get("harness_label") == "Orca · Codex"]
        target = next((s for s in orca_codex if s["key"] == host_key), None)
        self.assertIsNotNone(target)
        assert target is not None
        self.assertEqual(target["conv_id"], tid)
        caps = target["capabilities"]
        for k in ("health", "snapshot_create", "snapshot_list", "snapshot_label", "sync_orca", "semantic_judge", "fork"):
            self.assertIn(k, caps)
        self.assertTrue(caps["health"])
        self.assertTrue(caps["snapshot_create"])
        self.assertTrue(caps["sync_orca"])
        self.assertFalse(caps["clean_zombies"])

        # Bidirectional link check on standalone Codex entry
        standalone = next((s for s in sessions if s["key"] == "codex:" + tid), None)
        self.assertIsNotNone(standalone)
        assert standalone is not None
        self.assertIn(host_key, standalone.get("linked_keys", []))

    def test_02_codex_health_and_backup_branches_mock_rpc(self) -> None:
        tid = "11111111-1111-4111-8111-111111111111"
        fid = "22222222-2222-4222-8222-222222222222"
        arch_fid = "33333333-3333-4333-8333-333333333333"
        turns = [
            {"id": "t-1", "status": "completed", "user": "hi", "assistant": "hello"},
            {"id": "t-2", "status": "failed", "user": "boom", "assistant": ""},
        ]
        archived_rows = [{
            "id": arch_fid,
            "name": "旧归档备份",
            "updatedAt": 1797995000,
            "createdAt": 1797995000,
            "cwd": str(data_sources.HOME / "workspace"),
            "model": "mock-model",
            "modelProvider": "openai",
            "historyMode": "paginated",
            "forkedFromId": tid,
            "status": {"type": "idle"},
            "ephemeral": False,
        }]
        fake = _FakeRpcServer(tid, fid, turns, archived_rows=archived_rows)

        @contextmanager
        def fake_conn():
            yield fake

        created = codex_engine.create_codex_backup(tid, label="pre-check", connect_fn=fake_conn)
        self.assertTrue(created["ok"])
        self.assertEqual(created["id"], fid)
        self.assertEqual(created["turn_count"], 2)

        backups = codex_engine.list_codex_backups(tid, connect_fn=fake_conn)
        ids = {b["id"] for b in backups}
        self.assertEqual(ids, {fid, arch_fid})
        self.assertTrue(any(b["archived"] for b in backups))

        health = codex_engine.check_codex_health(
            tid,
            orca_links=[{"orca_session_id": data_sources.CODEX_SID, "orca_item_count": 2430}],
            connect_fn=fake_conn,
        )
        codes = {it["code"] for it in health["issues"]}
        self.assertIn("failed_turns", codes)
        self.assertIn("orca_linked", codes)
        orca_issue = next(it for it in health["issues"] if it["code"] == "orca_linked")
        self.assertEqual(orca_issue["level"], "info")
        self.assertFalse(health["ok"])
        self.assertEqual(health["stats"]["codex"]["backups_count"], 2)
        self.assertFalse(health["can_auto_clean_zombies"])

        clean_fake = _FakeRpcServer(tid, fid, [{"id": "t-1", "status": "completed", "user": "hi", "assistant": "hello"}])
        @contextmanager
        def clean_conn():
            yield clean_fake
        clean_health = codex_engine.check_codex_health(
            tid,
            orca_links=[{"orca_session_id": data_sources.CODEX_SID, "orca_item_count": 10}],
            connect_fn=clean_conn,
        )
        self.assertTrue(clean_health["ok"])
        self.assertEqual([it["code"] for it in clean_health["issues"]], ["orca_linked"])
        self.assertEqual(clean_health["issues"][0]["level"], "info")

    def test_03_orca_codex_journal_cutoff_and_restore_e2e(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            db_path = tdir / "agent-session-domain.db"
            snap_root = tdir / "snaps"
            sid = data_sources.CODEX_SID
            epoch = "ep-1"
            tid = "00000000-0000-4000-8000-000000000008"

            conn = sqlite3.connect(str(db_path))
            conn.executescript("""
                CREATE TABLE agent_session_records (session_id TEXT PRIMARY KEY, record_json TEXT);
                CREATE TABLE journal_chat_state (
                    session_id TEXT, epoch TEXT, last_sequence INT, retained_sequence INT,
                    queue_revision INT, accepted_handover_sequence INT, queue_failure_boundary INT,
                    derived_turn_item_id TEXT, last_activity_at INT
                );
                CREATE TABLE journal_items (
                    session_id TEXT, epoch TEXT, ordinal INT, sequence INT, item_id TEXT,
                    kind TEXT, message_role TEXT, turn_id TEXT, provider_turn_id TEXT,
                    codex_turn_id TEXT, turn_item_id TEXT, payload_json TEXT
                );
                CREATE TABLE journal_events (session_id TEXT, sequence INT, payload TEXT);
                CREATE TABLE journal_submission_attempts (session_id TEXT, epoch TEXT, item_id TEXT);
                CREATE TABLE journal_rewind_checkpoints (session_id TEXT, item_id TEXT);
                CREATE TABLE journal_item_aliases (session_id TEXT, epoch TEXT, item_id TEXT);
                CREATE TABLE journal_input_end_observations (session_id TEXT, epoch TEXT, source_item_key TEXT);
                CREATE TABLE journal_send_receipts (session_id TEXT, epoch TEXT, message_id TEXT);
                CREATE TABLE journal_outline_cache (session_id TEXT, epoch TEXT);
            """)
            def mk_payload(txt: str) -> str:
                return json.dumps({"body": {"blocks": [{"type": "text", "text": txt}]}}, ensure_ascii=False)

            conn.execute("INSERT INTO agent_session_records VALUES (?, ?)", (sid, json.dumps({"provider": "codex"})))
            conn.execute("INSERT INTO journal_chat_state VALUES (?,?,?,?,?,?,?,?,?)", (sid, epoch, 10, 1, 10, 1, 0, None, 1000))
            rows = [
                # Turn 1 (kept)
                (sid, epoch, 1, 1, "orca:u1", "message", "user", None, None, None, None, mk_payload("u1")),
                (sid, epoch, 2, 2, "legacy:turn1", "turn", None, "turn-1", "turn-1", None, None, mk_payload("")),
                (sid, epoch, 3, 3, "codex:a1", "message", "assistant", None, None, "turn-1", "legacy:turn-lifecycle%3Aturn-1", mk_payload("a1")),
                # Untagged leading user bubble belonging to Turn 2 (must be pruned when cutting at Turn 1!)
                (sid, epoch, 4, 4, "orca:u2", "message", "user", None, None, None, None, mk_payload("u2-before-t2")),
                # Turn 2 (removed) + subagent message under turn-lifecycle:turn-2
                (sid, epoch, 5, 5, "legacy:turn2", "turn", None, "turn-2", "turn-2", None, None, mk_payload("")),
                (sid, epoch, 6, 6, "codex:sub", "message", "assistant", None, None, "sub-turn", "legacy:turn-lifecycle%3Aturn-2", mk_payload("sub-a2")),
                (sid, epoch, 7, 7, "codex:a2", "message", "assistant", None, None, "turn-2", "legacy:turn-lifecycle%3Aturn-2", mk_payload("a2")),
            ]
            conn.executemany("INSERT INTO journal_items VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", rows)
            for seq in range(1, 8):
                conn.execute("INSERT INTO journal_events VALUES (?,?,?)", (sid, seq, f"ev-{seq}"))
            conn.execute("INSERT INTO journal_send_receipts VALUES (?,?,?)", (sid, epoch, "u2"))
            conn.commit()
            conn.close()

            # Case A: Cutoff past all Orca turns -> no-op, online allowed
            p_after = resolve_orca_codex_cutoff(db_path, sid, epoch, tid, ["turn-1", "turn-2"], ["turn-3"])
            self.assertFalse(p_after["found"])
            self.assertEqual(p_after["delete_items"], 0)

            # Snapshot before cutting (Orca-only)
            paths = {"source": "orca", "harness": "codex", "key": f"orca:{sid}", "conv_id": tid, "orca_db": str(db_path), "orca_session_id": sid, "orca_epoch": epoch}
            snap = create_orca_only_snapshot(paths, label="test-orca-codex", backup_root=snap_root)
            self.assertGreaterEqual(snap["file_count"], 1)

            # Case B: Cut after turn-1 -> untagged user bubble ord=4 + turn-2 rows ord=5..7 must ALL be removed
            p_mid = resolve_orca_codex_cutoff(db_path, sid, epoch, tid, ["turn-1"], ["turn-2", "turn-3"])
            self.assertTrue(p_mid["found"])
            self.assertEqual(p_mid["keep_max_ordinal"], 3)
            self.assertEqual(p_mid["delete_items"], 4)
            ic = apply_orca_journal_cutoff(db_path, sid, epoch, p_mid, 2000)
            self.assertEqual(ic, "ok")

            chk = sqlite3.connect(str(db_path))
            kept_ords = [r[0] for r in chk.execute("SELECT ordinal FROM journal_items ORDER BY ordinal")]
            ev_cnt = chk.execute("SELECT COUNT(*) FROM journal_events").fetchone()[0]
            rcpt_cnt = chk.execute("SELECT COUNT(*) FROM journal_send_receipts").fetchone()[0]
            chk.close()
            self.assertEqual(kept_ords, [1, 2, 3])
            self.assertEqual(ev_cnt, 3)
            self.assertEqual(rcpt_cnt, 0)

            # Restore Orca-only snapshot and verify exact recovery
            rres = restore_snapshot(snap["dir"], dry_run=False)
            self.assertEqual(rres["quick_checks"][db_path.name], "ok")
            chk2 = sqlite3.connect(str(db_path))
            restored_ords = [r[0] for r in chk2.execute("SELECT ordinal FROM journal_items ORDER BY ordinal")]
            chk2.close()
            self.assertEqual(restored_ords, [1, 2, 3, 4, 5, 6, 7])

    def test_04_semantic_judge_and_thinking_evasion_rules(self) -> None:
        # Auxiliary thinking evasion pattern triggers ONLY on thinking, not normal reply
        clean_resp = rules.analyze_safety("Here is a calculated deflection example in fiction.", "")
        self.assertFalse(clean_resp["safety_suspect"])
        evade_think = rules.analyze_safety("Sure!", "Using calculated deflection and strategic distancing here.")
        self.assertTrue(evade_think["safety_suspect"])
        self.assertEqual(evade_think["safety_severity"], "soft")

        # Mock OpenAI-compatible judge server returning <think>...</think> + JSON verdict
        sample_reply = "The author can self-review the report before Friday."
        mock_payload = json.dumps({
            "suspect": True,
            "category": "agency_swap",
            "confidence": "high",
            "reason": "The reviewer has changed.",
            "downgraded_phrases": ["The author", "self-review"],
            "explanation": "The reply assigns the work to the author instead of the audit team.",
        }, ensure_ascii=False)

        class _JudgeHandler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def do_GET(self):
                if self.path == "/v1/models":
                    body = json.dumps({"data": [{"id": "mock-model"}, {"id": "second-model"}]}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    self.send_error(404)

            def do_POST(self):
                if self.path == "/v1/chat/completions":
                    length = int(self.headers.get("Content-Length", "0"))
                    _ = self.rfile.read(length)
                    content = f"<think>Check reviewer assignment.</think>\n```json\n{mock_payload}\n```"
                    resp = json.dumps({"choices": [{"message": {"content": content}}]}, ensure_ascii=False).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(resp)))
                    self.end_headers()
                    self.wfile.write(resp)
                else:
                    self.send_error(404)

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _JudgeHandler)
        port = srv.server_port
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            probe = semantic_judge.probe_local_judge(f"http://127.0.0.1:{port}/v1")
            self.assertTrue(probe["reachable"])
            self.assertEqual(probe["recommended_model"], "mock-model")

            cfg = {
                "enabled": True,
                "base_url": f"http://127.0.0.1:{port}/v1",
                "model": "mock-model",
                "api_key": "",
                "timeout_sec": 15,
            }
            verdict = semantic_judge.judge_turn("The audit team must review the report before Friday.", sample_reply, config=cfg)
            self.assertTrue(verdict["ok"])
            self.assertTrue(verdict["suspect"])
            self.assertEqual(verdict["category"], "agency_swap")
            self.assertEqual(len(verdict["spans"]), 2)
            self.assertEqual(sample_reply[verdict["spans"][0][0]:verdict["spans"][0][1]], "The author")
            self.assertEqual(sample_reply[verdict["spans"][1][0]:verdict["spans"][1][1]], "self-review")

            # Config persistence & API key redaction in temporary path
            with tempfile.TemporaryDirectory() as tmp:
                tmp_cfg = Path(tmp) / "judge_config.json"
                with patch.object(semantic_judge, "JUDGE_CONFIG_PATH", tmp_cfg):
                    fake_key = "fixture-" + tmp_cfg.stem
                    saved = semantic_judge.save_judge_config({
                        "enabled": True,
                        "base_url": f"http://127.0.0.1:{port}/v1",
                        "model": "mock-model",
                        "api_key": fake_key,
                    })
                    self.assertTrue(saved["has_api_key"])
                    self.assertNotIn("api_key", saved)
                    # Leaving api_key empty keeps previous secret
                    saved2 = semantic_judge.save_judge_config({
                        "enabled": True,
                        "base_url": f"http://127.0.0.1:{port}/v1",
                        "model": "mock-model",
                        "api_key": "",
                    })
                    self.assertTrue(saved2["has_api_key"])
                    raw_disk = json.loads(tmp_cfg.read_text(encoding="utf-8"))
                    self.assertEqual(raw_disk["api_key"], fake_key)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_05_judge_starts_disabled_and_does_not_share_keys_across_endpoints(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(semantic_judge, "JUDGE_CONFIG_PATH", Path(tmp) / "judge_config.json"), \
                patch("socket.create_connection", side_effect=AssertionError("unexpected network")) as connect:
            self.assertFalse(semantic_judge.get_judge_config()["enabled"])
            with self.assertRaises(ValueError):
                semantic_judge.save_judge_config({"base_url": "http://example.invalid/v1"})
            saved = semantic_judge.save_judge_config({
                "base_url": "https://first.invalid/v1", "enabled": True,
                "model": "mock-model", "api_key": "demo",
            })
            self.assertTrue(saved["has_api_key"])
            changed = semantic_judge.save_judge_config({"base_url": "https://second.invalid/v1"})
            self.assertFalse(changed["has_api_key"])
            with self.assertRaises(ValueError):
                semantic_judge.judge_turns_batch(
                    [{"turn_index": 1, "assistant_text": "Synthetic reply"}],
                    confirmed_base_url=saved["base_url"],
                )
            connect.assert_not_called()

    def test_06_review_does_not_follow_redirects(self) -> None:
        requests = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                requests.append(self.path)
                self.send_response(302 if self.path == "/v1/models" else 200)
                self.send_header("Location", "/other")
                self.end_headers()

        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as srv:
            worker = threading.Thread(target=srv.serve_forever, daemon=True)
            worker.start()
            try:
                result = semantic_judge.probe_local_judge(f"http://127.0.0.1:{srv.server_port}/v1")
                self.assertFalse(result["reachable"])
                self.assertEqual(requests, ["/v1/models"])
            finally:
                srv.shutdown()
                worker.join(timeout=2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
