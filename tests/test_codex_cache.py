"""Isolated Codex index tests. No Codex, Orca or inference service is started."""

import os
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, nullcontext
from pathlib import Path
from threading import Event
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import sandbox_data
from test_codex_integration import FakeCodexServer
from engine import codex_engine as ce
from engine.adapters.codex import CodexAdapter


class CodexBackupIndexTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.rpc = FakeCodexServer()
        self.tid = self.rpc.tid
        sandbox = stack.enter_context(tempfile.TemporaryDirectory(dir=sandbox_data.HOME))
        stack.enter_context(patch.object(ce, "_WRITE_EPOCH", Path(sandbox) / ".codex.epoch"))
        stack.enter_context(patch.object(ce, "_CODEX_LIST_CACHE", {"ts": None, "items": [], "generation": 0}))
        stack.enter_context(patch.object(ce, "_connect", return_value=nullcontext(self.rpc)))
        stack.enter_context(patch.object(ce.subprocess, "Popen", side_effect=AssertionError("unexpected process")))

    def full_scans(self):
        return [p["archived"] for method, p in self.rpc.calls
                if method == "thread/list" and "includedThreadIds" not in p]

    def detail(self, tid=None):
        result = ce.get_codex_detail(tid or self.tid, include_health=True)
        self.assertEqual(result["health"]["stats"]["codex"]["backups_count"], len(result["snapshots"]))
        return result["snapshots"]

    def test_list_and_detail_share_pages_across_parents_without_aliasing(self):
        live = ce.create_codex_backup(self.tid)["id"]
        child = ce.create_codex_backup(live)["id"]
        old = "33333333-3333-4333-8333-333333333333"
        original = self.rpc.call

        def paginated(method, **params):
            result = original(method, **params)
            if method == "thread/list" and params["archived"]:
                if "cursor" not in params:
                    return {"data": [{"id": live, "forkedFromId": self.tid}], "nextCursor": "p2"}
                return {"data": [{"id": old, "updatedAt": 1900000000, "forkedFromId": self.tid}]}
            return result

        self.rpc.calls.clear()
        with patch.object(self.rpc, "call", side_effect=paginated):
            ce.list_codex_sessions()
            first = self.detail()
            self.assertEqual([(b["id"], b["archived"]) for b in first], [(old, True), (live, False)])
            first[0]["title"] = "changed by caller"
            first.append({"kind": "files"})
            self.assertEqual([b["id"] for b in self.detail(live)], [child])
            self.assertNotEqual(self.detail()[0]["title"], "changed by caller")
            self.assertEqual(ce.check_codex_health(self.tid)["stats"]["codex"]["backups_count"], 2)
        self.assertEqual(self.full_scans(), [False, True, True])  # active once, archive pages 1 and 2

    def test_empty_hit_expiration_and_snapshot_dialog_forces_fresh_index(self):
        self.assertEqual(self.detail(), [])
        self.assertEqual(self.detail(), [])
        self.assertEqual(self.full_scans(), [False, True])
        with patch.object(ce, "_BACKUP_CACHE_TTL_SEC", 0):
            self.assertEqual(self.detail(), [])
        self.assertEqual(self.full_scans(), [False, True] * 2)

        # A branch created outside this program has no local write notification.
        new = self.rpc.call("thread/fork", threadId=self.tid, lastTurnId="t-4")["thread"]["id"]
        with patch.object(ce, "_connect", side_effect=AssertionError("unneeded app-server")):
            self.assertEqual(ce.list_codex_backups(self.tid), [])
        client = CodexAdapter()
        with patch.object(client, "find_session", return_value={"conv_id": self.tid}):
            self.assertEqual(client.list_snapshots("codex:" + self.tid)[0]["id"], new)
        self.assertEqual(self.detail()[0]["id"], new)
        self.assertEqual(self.full_scans(), [False, True] * 3)

    def test_each_mutation_invalidates_active_and_archive_even_without_a_new_branch(self):
        self.detail()
        for mode, count in (("backup", 1), ("fork", 2), ("revert", 2)):
            with self.subTest(mode=mode):
                self.rpc.calls.clear()
                if mode == "backup":
                    ce.create_codex_backup(self.tid)
                else:
                    ce.execute_codex_action(self.tid, keep_turns=2, mode=mode)
                self.assertEqual(len(self.detail()), count)
                ce.list_codex_sessions()
                self.assertEqual(self.full_scans(), [False, True])

    def test_peer_generation_notices_writes_even_with_identical_file_timestamps(self):
        # Two processes share only the marker, never the in-memory generation.
        self.detail()
        peer = {"ts": None, "items": [], "generation": 0}
        for count in (1, 2):
            with patch.object(ce, "_CODEX_LIST_CACHE", peer):
                ce.create_codex_backup(self.tid)
            os.utime(ce._WRITE_EPOCH, (1700000000, 1700000000))
            self.assertEqual(len(self.detail()), count)

    def test_concurrent_detail_refresh_and_write_never_republish_stale_index(self):
        scanned, release = Event(), Event()
        original = self.rpc.call

        def stall(method, **params):
            result = original(method, **params)
            if method == "thread/list" and params["archived"]:
                scanned.set()
                self.assertTrue(release.wait(5))
            return result

        with patch.object(self.rpc, "call", side_effect=stall), ThreadPoolExecutor(4) as pool:
            tasks = [pool.submit(self.detail) for _ in range(4)]
            try:
                self.assertTrue(scanned.wait(5))
                new = ce.create_codex_backup(self.tid)
            finally:
                release.set()
            for task in tasks:
                self.assertEqual(task.result(timeout=5)[0]["id"], new["id"])
        self.assertEqual(self.detail()[0]["id"], new["id"])
        self.assertEqual(self.full_scans(), [False, True] * 2)

    def test_incomplete_archive_is_never_cached(self):
        original = self.rpc.call

        def broken(method, **params):
            result = original(method, **params)
            if method == "thread/list" and params["archived"]:
                return {"data": None}
            return result

        with patch.object(self.rpc, "call", side_effect=broken), self.assertRaises(ce.CodexCutError):
            self.detail()
        self.assertEqual(self.detail(), [])
        self.assertEqual(self.full_scans(), [False, True] * 2)

    def test_lost_write_reply_invalidates_even_when_marker_cannot_be_written(self):
        self.detail()
        original = self.rpc.call

        def timeout(method, **params):
            result = original(method, **params)
            if method == "thread/fork":
                raise ce.CodexCutError("reply lost", code="timeout")
            return result

        with patch.object(self.rpc, "call", side_effect=timeout), \
                patch.object(Path, "replace", side_effect=PermissionError), self.assertRaises(ce.CodexCutError) as error:
            ce.create_codex_backup(self.tid)
        self.assertEqual(error.exception.code, "timeout")
        self.assertEqual(len(self.detail()), 1)
        self.assertEqual(self.full_scans(), [False, True] * 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
