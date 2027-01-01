"""Codex read/write regressions with a fake stdio transport and synthetic threads."""
import io
import queue
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, nullcontext
from pathlib import Path
from threading import Event
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import sandbox_data  # noqa: F401 -- set isolated paths before importing the engine
from test_codex_integration import FakeCodexServer
from engine import codex_engine as ce
from engine.adapters import codex as adapter


class CodexHardeningTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.rpc = FakeCodexServer()
        self.tid = self.rpc.tid
        self.turns = self.rpc.threads[self.tid]["turns"]
        self.connect = stack.enter_context(patch.object(ce, "_connect", return_value=nullcontext(self.rpc)))
        stack.enter_context(patch.object(ce, "_CODEX_LIST_CACHE", {"ts": None, "items": [], "generation": 0}))
        stack.enter_context(patch.object(ce.subprocess, "Popen", side_effect=AssertionError("unexpected process")))

    def test_combined_inspection_once_and_linked_snapshots(self):
        self.turns[1]["items"].append({"type": "contextCompaction"})
        self.turns[2]["status"] = "failed"
        branch = ce.create_codex_backup(self.tid)
        self.rpc.calls.clear()
        self.connect.reset_mock()
        record = {
            "record": {"providerHandleChain": [{"handle": {"threadId": self.tid}}],
                       "conversationName": "Orca title", "updatedAt": "broken", "location": []},
            "session_id": "host", "epoch": "e1", "orca_db": "fake", "item_count": 5,
        }
        with patch.object(adapter, "read_orca_session_records", return_value=[record]) as read, \
             patch.object(adapter, "file_list_snapshots", return_value=[{"kind": "files"}]):
            detail = adapter.CodexAdapter().get_detail("orca:host")
        self.connect.assert_called_once()
        read.assert_called_once()
        calls = [m for m, _ in self.rpc.calls]
        self.assertEqual(calls.count("thread/turns/list"), 1)
        self.assertEqual(calls.count("thread/list"), 3)  # targeted + live and archived
        stats = detail["health"]["stats"]["codex"]
        self.assertEqual(stats["backups_count"], 1)
        self.assertEqual(stats["failed_turns"], [3])
        self.assertEqual(stats["compactions"], 1)
        self.assertEqual(stats["orca_item_count"], 5)
        self.assertEqual(detail["snapshots"][0]["id"], branch["id"])
        self.assertEqual(detail["snapshots"][1]["kind"], "files")
        self.assertEqual(detail["session"]["title"], "Orca title")
        self.assertEqual(detail["timeline"]["turns"][2]["safety_severity"], "hard")

    def test_only_unsupported_view_falls_back(self):
        original = self.rpc.call
        def reject_full(method, **params):
            if params.get("itemsView") == "full":
                raise ce.CodexCutError("view unavailable", code=code)
            return original(method, **params)
        with patch.object(self.rpc, "call", side_effect=reject_full) as invoke:
            code = "unsupported_method"
            self.assertEqual(ce.get_codex_detail(self.tid)["timeline"]["source_used"], "codex-app-server:summary")
            for code in ("timeout", "server_exited", "protocol_error"):
                invoke.reset_mock()
                with self.assertRaises(ce.CodexCutError) as exc:
                    ce.get_codex_detail(self.tid)
                self.assertEqual(exc.exception.code, code)
                self.assertEqual(invoke.call_count, 2)

    def test_standalone_links_survive_bad_optional_metadata(self):
        record = {
            "record": {"providerHandleChain": [None, {"handle": []}]},
            "provider_metadata_json": '{"raw":{"providerHandle":{"threadId":"' + self.tid + '"}}}',
            "session_id": "host", "epoch": "e1", "orca_db": "fake", "item_count": 7,
        }
        client = adapter.CodexAdapter()
        with patch.object(adapter, "read_orca_session_records", return_value=[record]):
            standalone, hosted = client.list_sessions()
            detail = client.get_detail(standalone["key"])
        self.assertEqual(standalone["linked_keys"], [hosted["key"]])
        self.assertEqual(detail["session"]["linked_keys"], [hosted["key"]])
        self.assertEqual(detail["health"]["stats"]["codex"]["orca_links"][0]["orca_item_count"], 7)
        self.assertEqual(detail["session"]["harness_label"], "Codex")
        self.assertEqual(detail["snapshots"], [])

    def test_bad_page_never_yields_partial_history_for_a_cut(self):
        first = {"data": self.turns[:2], "nextCursor": "c"}
        for last in ({}, {"data": None}, {"data": self.turns[:1]}, {"data": [None]},
                     {"data": [], "nextCursor": "c"}, {"data": [], "nextCursor": []}):
            with self.subTest(page=last):
                server = Mock()
                server.call.side_effect = [first, last]
                with self.assertRaises(ce.CodexCutError) as exc:
                    ce._summary_turns(server, self.tid)
                self.assertEqual(exc.exception.code, "protocol_error")

    def test_rechecks_after_writer_lease(self):
        original = self.rpc.call
        for scenario in ("goal_active", "state_changed"):
            resumed = False
            def raced(method, **params):
                nonlocal resumed
                if method == "thread/resume":
                    resumed = True
                    if scenario == "state_changed":
                        self.turns[-1]["items"][-1]["text"] = "changed"
                if method == "thread/goal/get" and resumed and scenario == "goal_active":
                    return {"goal": {"status": "active"}}
                return original(method, **params)
            with patch.object(self.rpc, "call", side_effect=raced), self.assertRaises(ce.CodexCutError) as exc:
                ce.execute_codex_action(self.tid, 2)
            self.assertEqual(exc.exception.code, scenario)
            self.assertNotIn("thread/revert", [method for method, _ in self.rpc.calls])

    def test_empty_list_and_lookup_expiration(self):
        self.rpc.archived = True
        self.assertEqual(ce.list_codex_sessions(), [])
        self.assertEqual(ce.list_codex_sessions(), [])
        self.connect.assert_called_once()
        self.rpc.archived = False
        sessions = ce.list_codex_sessions(force_refresh=True)
        sessions[0]["paths"]["title"] = "tampered"
        self.assertEqual(ce.find_codex_session(self.tid)["paths"]["title"], "Sample project")
        self.rpc.archived = True
        with patch.object(ce, "_CODEX_CACHE_TTL_SEC", 0):
            self.assertIsNone(ce.find_codex_session(self.tid))

    def test_concurrent_list_queries_share_one_connection(self):
        with ThreadPoolExecutor(max_workers=5) as pool:
            lists = list(pool.map(lambda _: ce.list_codex_sessions(), range(20)))
        self.assertTrue(all(rows[0]["conv_id"] == self.tid for rows in lists))
        self.connect.assert_called_once()

    def test_refresh_cannot_repopulate_cache_across_write(self):
        started, release = Event(), Event()
        original = self.rpc.call
        def stalled(method, **params):
            page = original(method, **params)
            if method == "thread/list" and not params.get("includedThreadIds"):
                started.set()
                self.assertTrue(release.wait(3))
            return page
        with patch.object(self.rpc, "call", side_effect=stalled), ThreadPoolExecutor(1) as pool:
            task = pool.submit(ce.list_codex_sessions)
            try:
                self.assertTrue(started.wait(3))
                branch = ce.create_codex_backup(self.tid)
            finally:
                release.set()
            task.result(timeout=3)
        self.assertIn(branch["id"], {s["conv_id"] for s in ce.list_codex_sessions()})

    def test_timeout_after_fork_invalidates_even_when_reply_is_lost(self):
        self.assertEqual(len(ce.list_codex_sessions()), 1)
        original = self.rpc.call
        def timeout(method, **params):
            result = original(method, **params)
            if method == "thread/fork":
                raise ce.CodexCutError("reply lost", code="timeout")
            return result
        with patch.object(self.rpc, "call", side_effect=timeout), self.assertRaises(ce.CodexCutError):
            ce.create_codex_backup(self.tid)
        self.assertEqual(len(ce.list_codex_sessions()), 2)

    def test_transport_malformed_frames_and_deadline(self):
        server = ce._CodexServer.__new__(ce._CodexServer)
        server.proc = Mock(stdin=io.BytesIO(), stdout=io.BytesIO(b'{"id":true,"result":{}}\n[]\n'))
        server.replies = queue.Queue()
        server.seq = 0
        server._read()
        self.assertTrue(server.proc.stdout.closed)
        with self.assertRaises(ce.CodexCutError) as exc:
            server.call("initialize")
        self.assertEqual(exc.exception.code, "protocol_error")
        with patch.object(ce, "_RPC_TIMEOUT_SEC", 0), self.assertRaises(ce.CodexCutError) as exc:
            server.call("thread/list")
        self.assertEqual(exc.exception.code, "timeout")
        server.proc.stdin.close()
        with self.assertRaises(ce.CodexCutError) as exc:
            server.call("thread/list")
        self.assertEqual(exc.exception.code, "server_exited")


if __name__ == "__main__":
    unittest.main(verbosity=2)
