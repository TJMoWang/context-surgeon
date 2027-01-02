"""Regression tests with local fixture databases and an ephemeral loopback server."""
import http.client
import json
import re
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
import uuid
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import sandbox_data as fixtures

import cli
import server
from engine import config, detached_runner as runner, discovery, job_guard as guard, orca_journal as journal
from engine.adapters import registry


class JournalTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=fixtures.ORCA.parent, prefix="orca # %")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = self.root / "agent-session-domain.db"
        fixtures.orca(self.db)

    def test_batched_counts_and_legacy_schema(self):
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("ALTER TABLE journal_chat_state DROP COLUMN history_origin_json")
            conn.execute("INSERT INTO agent_session_records VALUES ('bad', '[]')")
            for n in range(405):
                sid = f"sid-{n}"
                conn.execute("INSERT INTO agent_session_records VALUES (?,?)",
                             (sid, '{"provider":"antigravity"}'))
                conn.execute("INSERT INTO journal_chat_state(session_id, epoch) VALUES (?, '1')", (sid,))
        queries = []
        connect = journal._ro_connect

        def trace(path):
            db = connect(path)
            db.set_trace_callback(queries.append)
            return db

        with patch.object(journal, "_ro_connect", trace):
            rows = journal.read_orca_session_records(self.root)
        self.assertEqual(len(rows), 406)
        self.assertEqual(next(r for r in rows if r["session_id"] == fixtures.SID)["item_count"], 793)
        self.assertLessEqual(len(queries), 5)
        self.assertEqual(journal.orca_provider(fixtures.SID, self.root), "antigravity")

    def test_stale_plans_cannot_delete_or_create_database(self):
        plan = journal.resolve_orca_agy_cutoff(self.db, fixtures.SID, fixtures.EPOCH, fixtures.CID, 580)
        self.assertEqual(plan["delete_items"], 51)
        with closing(sqlite3.connect(self.db)) as conn:
            for statement in (
                "UPDATE journal_items SET item_id='new' WHERE ordinal=770",
                "INSERT INTO journal_events VALUES (?,2379,'{}')",
                "UPDATE journal_chat_state SET epoch='changed'",
            ):
                with self.subTest(sql=statement):
                    with conn:
                        conn.execute(statement, (fixtures.SID,) if "?" in statement else ())
                    with self.assertRaises(ValueError):
                        journal.apply_orca_journal_cutoff(self.db, fixtures.SID, fixtures.EPOCH, plan, 10)
                    self.assertEqual(conn.execute("SELECT COUNT(*) FROM journal_items").fetchone()[0], 793)
        missing = self.root / "missing.db"
        with self.assertRaises(sqlite3.OperationalError):
            journal.apply_orca_journal_cutoff(missing, fixtures.SID, fixtures.EPOCH, plan, 10)
        self.assertFalse(missing.exists())

    def test_empty_live_epoch_and_replaced_epoch_are_distinct(self):
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("DELETE FROM journal_items")
        for resolve, extra in ((journal.resolve_orca_agy_cutoff, (580,)),
                               (journal.resolve_orca_codex_cutoff, (["a"], ["b"]))):
            args = self.db, fixtures.SID, fixtures.EPOCH, fixtures.CID
            self.assertEqual(resolve(*args, *extra)["reason"], "no_journal_items")
            with self.assertRaises(ValueError):
                resolve(self.db, fixtures.SID, "stale", fixtures.CID, *extra)

    def test_dispatch_without_other_harness_scan(self):
        first, second = Mock(), Mock()
        first.name, second.name = "antigravity", "codex"
        first.list_sessions.return_value = [{"last_modified_ms": "invalid"}]
        second.list_sessions.return_value = [{"last_modified_ms": "50"}]
        with patch.object(registry, "_ADAPTERS", [first, second]), \
                patch.object(registry, "orca_provider", return_value="codex"):
            registry.find_session_by_key(" orca:fake ")
            second.find_session.assert_called_once_with("orca:fake")
            first.matches_key.assert_not_called()
            self.assertEqual(registry.list_all_sessions()[0]["last_modified_ms"], "50")


class DetachedTests(unittest.TestCase):
    def setUp(self):
        self.job = guard.job_file("20260101-000000-" + uuid.uuid4().hex[:6])
        self.assertTrue(self.job.is_relative_to(fixtures.HOME))
        self.addCleanup(self.job.unlink, missing_ok=True)
        self.state = dict(job_id=self.job.stem, phase="queued", source="orca", action="truncate",
                          auto_restart=False, keep_max_step=4, paths={"source": "orca"})

    def save(self):
        self.job.write_text(json.dumps(self.state), encoding="utf8")

    def test_job_lock_release_and_paths(self):
        for name in ("", "../config", "20260101-000000-abcdef/.."):
            with self.assertRaises(ValueError):
                cli.get_job_status(name)
        with guard.operation_lock("orca"):
            with self.assertRaises(guard.BusyError), guard.operation_lock("orca"):
                self.fail("Two writers acquired the same lease")
            with guard.operation_lock("antigravity"):
                pass
        with guard.operation_lock("orca"):
            pass

    def test_reopened_host_aborts_before_write_and_replay(self):
        self.save()
        with patch.object(runner, "find_conflicting_processes", side_effect=[[], [{"pid": 1}]]), \
                patch.object(runner.time, "sleep"), patch.object(runner, "truncate_session") as cut, \
                patch.object(runner, "_request_graceful_close") as stop:
            runner.run_job(self.job)
            state = cli.get_job_status(self.job.stem)
            self.assertEqual(state["phase"], "error")
            self.assertIn("重新出现", state["error"])
            with self.assertRaises(ValueError):
                runner.run_job(self.job)
            cut.assert_not_called()
            stop.assert_not_called()

    def test_journal_error_precedes_codex_write(self):
        self.state.update(action="codex_orca_truncate", keep_turns=1, expected_turn_ids=["a", "b"],
                          paths=dict(orca_db="mock", orca_epoch="e", orca_session_id="s", conv_id="c"))
        self.save()
        with patch.object(runner, "find_conflicting_processes", return_value=[]), \
                patch.object(runner.time, "sleep"), patch.object(runner, "execute_codex_action") as cut, \
                patch.object(runner, "create_orca_only_snapshot") as snap, \
                patch.object(runner, "resolve_orca_codex_cutoff", side_effect=ValueError("preflight")):
            runner.run_job(self.job)
            self.assertEqual(cli.get_job_status(self.job.stem)["error"], "preflight")
            cut.assert_not_called()
            snap.assert_not_called()

    def test_detached_dual_cut_and_restore_with_mocked_codex(self):
        db = fixtures.ORCA / "dual-slot" / "agent-session-domain.db"
        fixtures.orca(db)
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute("UPDATE journal_items SET turn_id=CASE WHEN ordinal<=742 THEN 'a' ELSE 'b' END")
        key = f"orca:{fixtures.SID}"
        paths = dict(orca_db=str(db), orca_epoch=fixtures.EPOCH, orca_session_id=fixtures.SID,
                     conv_id=fixtures.CID, source="orca", harness="codex", key=key)
        session = dict(title="test", source="orca", harness="codex", paths=paths)
        with patch.object(cli, "find_session_by_key", return_value=session), \
                patch.object(cli.subprocess, "Popen") as spawn, \
                patch.object(runner, "find_conflicting_processes", return_value=[]), \
                patch.object(runner.time, "sleep"), \
                patch.object(runner, "execute_codex_action", return_value={"ok": True}) as cut:
            request = dict(action="codex_orca_truncate", key=key, auto_restart=False, keep_turns=1)
            with self.assertRaises(ValueError):
                cli.launch_detached_job(request)
            spawn.assert_not_called()
            job = cli.launch_detached_job(dict(request, expected_turn_ids=["a", "b"]))
            runner.run_job(Path(job["job_path"]))
            done = cli.get_job_status(job["job_id"])
            self.assertTrue(done["ok"], done.get("error"))
            self.assertEqual(done["result"]["orca_deleted_items"], 51)
            cut.assert_called_once()
            restore = cli.launch_detached_job(dict(action="restore_snapshot", auto_restart=False,
                                                   snapshot_dir=done["result"]["snapshot"]["dir"]))
            runner.run_job(Path(restore["job_path"]))
            restored = cli.get_job_status(restore["job_id"])
            self.assertTrue(restored["ok"], restored.get("error"))
            with closing(sqlite3.connect(db)) as conn:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM journal_items").fetchone()[0], 793)

    def test_standalone_snapshot_and_moved_cli_backup(self):
        fixtures.standalone()
        snap = registry.create_snapshot("antigravity:" + fixtures.SOLO)
        folder = Path(snap["dir"])
        self.assertEqual(guard.managed_snapshot(str(folder))["source"], "antigravity")
        moved = fixtures.HOME / "moved-backup"
        folder.rename(moved)
        with patch.object(cli.subprocess, "Popen") as spawn:
            payload = dict(action="restore_snapshot", snapshot_dir=str(moved), local_cli=True)
            with self.assertRaises(ValueError):
                cli.launch_detached_job(payload)
            spawn.assert_not_called()
            self.assertTrue(cli.launch_detached_job(payload, local_cli=True)["ok"])

    def test_snapshot_destination_and_archive_confinement(self):
        db = fixtures.ORCA / "test-slot" / "agent-session-domain.db"
        fixtures.orca(db)
        snap = journal.create_orca_only_snapshot({"orca_db": str(db)})
        folder = Path(snap["dir"])
        self.assertEqual(guard.managed_snapshot(str(folder))["source"], "orca")
        path = folder / "SNAPSHOT.json"
        original = path.read_text(encoding="utf8")
        for key in ("src", "rel"):
            data = json.loads(original)
            data["files"][0][key] = str(fixtures.HOME / "outside")
            path.write_text(json.dumps(data), encoding="utf8")
            with self.assertRaises(ValueError):
                guard.managed_snapshot(str(folder))
        with self.assertRaises(ValueError):
            guard.managed_snapshot(str(folder / ".." / folder.name))

    def test_inside_drive_case_and_traversal(self):
        root = fixtures.ORCA.resolve()
        target = root / "child.db"
        alt = str(target)
        if len(alt) >= 2 and alt[1] == ":":
            alt = (alt[0].lower() if alt[0].isupper() else alt[0].upper()) + alt[1:]
        self.assertEqual(guard._inside(alt, root), target)
        with self.assertRaises(ValueError):
            guard._inside(root / ".." / root.name / "child.db", root)
        with self.assertRaises(ValueError):
            guard._inside(fixtures.HOME / "outside.db", root)


@unittest.skipUnless(sys.platform == "win32", "Windows process filters")
class WindowsLiveTests(unittest.TestCase):
    def test_one_powershell_and_one_query_with_precise_filters(self):
        # Exercise the actual PowerShell predicates against synthetic rows only.
        run = subprocess.run
        fixture = """
            function Get-CimInstance {
                [pscustomobject]@{Name='Orca.exe';CommandLine='main'}
                [pscustomobject]@{Name='Orca.exe';CommandLine='daemon-entry.js'}
                [pscustomobject]@{Name='Orca.exe';CommandLine='--type=crashpad-handler'}
                [pscustomobject]@{Name='agy.exe';CommandLine='agy-sessions/abc'}
                [pscustomobject]@{Name='agy.exe';CommandLine='standalone'}
                [pscustomobject]@{Name='Antigravity.exe';CommandLine='--type=crashpad-handler'}
                [pscustomobject]@{Name='Antigravity.exe';CommandLine='main'}
                [pscustomobject]@{Name='language_server.exe';CommandLine='Antigravity'}
                [pscustomobject]@{Name='language_server.exe';CommandLine='other'}
                [pscustomobject]@{Name='Codex.exe';CommandLine='--type=crashpad-handler'}
                [pscustomobject]@{Name='codex.exe';CommandLine='main'}
            }
            function Get-AppxPackage { }
        """

        def offline(cmd, **kwargs):
            self.assertEqual(cmd[-1].count("Get-CimInstance Win32_Process"), 1)
            self.assertIn("Get-AppxPackage", cmd[-1])
            return run([*cmd[:-1], fixture + cmd[-1]], cwd=fixtures.HOME, check=True, **kwargs)

        with patch.object(discovery, "find_codex_on_path", return_value=None), \
                patch.object(subprocess, "run", side_effect=offline) as invoke:
            live = discovery.probe_live_status()
        invoke.assert_called_once()
        self.assertEqual(live, dict(orca=True, orca_count=2, antigravity=True, antigravity_count=2,
                                    codex=True, codex_count=1, codex_available=False))

    def test_strict_checks_remain_fresh_and_slot_specific(self):
        with patch.object(subprocess, "run", return_value=Mock(returncode=0, stdout="[]")) as query:
            for slot in ("aaa", "bbb"):
                config.find_conflicting_processes("orca", slot_hash=slot, strict=True)
                script = query.call_args.args[0][-1]
                self.assertIn(f"CommandLine -match '{slot}'", script)
                self.assertIn("crashpad-handler", script)
                self.assertIn(r"daemon-entry\.js", script)
            self.assertEqual(query.call_count, 2)
            query.return_value.returncode = 1
            with self.assertRaises(RuntimeError):
                config.find_conflicting_processes("orca", strict=True)

    def test_bad_probe_is_unknown_and_never_retries_per_host(self):
        with patch.object(discovery, "find_codex_on_path", return_value="mock"), \
                patch.object(subprocess, "run", return_value=Mock(returncode=0, stdout='{"orca":0}')) as query:
            self.assertTrue(discovery.probe_live_status()["unknown"])
            query.assert_called_once()
            self.assertNotIn("Get-AppxPackage", query.call_args.args[0][-1])
            query.side_effect = subprocess.TimeoutExpired("powershell", 10)
            self.assertTrue(discovery.probe_live_status()["unknown"])
            self.assertEqual(query.call_count, 2)


class RequestTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.SurgeonHandler)
        cls.worker = threading.Thread(target=cls.httpd.serve_forever, args=(0.02,), daemon=True)
        cls.worker.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.worker.join(timeout=3)
        cls.httpd.server_close()

    def request(self, path, body=None, **headers):
        if body is not None:
            headers.setdefault("Content-Type", "application/json")
        with closing(http.client.HTTPConnection("127.0.0.1", self.httpd.server_port, timeout=3)) as conn:
            conn.request("GET" if body is None else "POST", path, body, headers)
            res = conn.getresponse()
            return res.status, res.headers, res.read()

    def test_invalid_requests_never_spawn(self):
        with patch.object(server, "launch_detached_job") as spawn:
            for body, headers, status in (
                ("{}", {"Host": "untrusted.invalid"}, 403),
                ("{}", {"Origin": "http://untrusted.invalid"}, 403),
                ("{}", {"Sec-Fetch-Site": "cross-site"}, 403),
                ("{}", {"Content-Type": "text/plain"}, 415),
                ("{}", {"Content-Length": str(server._MAX_BODY + 1)}, 413),
                ("{}", {"Transfer-Encoding": "chunked"}, 400),
                ("[1]", {}, 400), (b"\xff", {}, 400), ('{"sync_orca":"false"}', {}, 400),
                ('{"keep_turns":true}', {}, 400), ('{"keep_max_step":1.5}', {}, 400),
                ('{"expected_turn_ids":["a","a"]}', {}, 400),
            ):
                with self.subTest(body=body, headers=headers):
                    self.assertEqual(self.request("/api/execute", body, **headers)[0], status)
            spawn.assert_not_called()

    def test_nonce_and_same_origin(self):
        nonces = set()
        for _ in range(2):
            status, headers, raw = self.request("/")
            self.assertEqual(status, 200)
            nonce = re.search(r"script-src 'nonce-([^']+)'", headers["Content-Security-Policy"])[1]
            self.assertIn(f'<script nonce="{nonce}">'.encode(), raw)
            self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
            nonces.add(nonce)
        self.assertEqual(len(nonces), 2)
        with patch.object(server, "launch_detached_job", side_effect=guard.BusyError("busy")) as spawn:
            origin = f"http://127.0.0.1:{self.httpd.server_port}"
            self.assertEqual(self.request("/api/execute", "{}", Origin=origin)[0], 409)
            spawn.assert_called_once()

    def test_review_requires_a_confirmed_destination_before_loading_text(self):
        with patch.object(server, "adapter_get_detail") as detail:
            for target in (None, "", "  ", False):
                data = json.dumps({"key": "mock", "confirmed_base_url": target})
                self.assertEqual(self.request("/api/judge/run", data)[0], 400)
            detail.assert_not_called()

    def test_lightweight_live_route(self):
        with patch.object(server, "_live_cache", (0.0, None)), \
                patch.object(server, "time") as clock, \
                patch.object(server, "probe_live_status", return_value={"codex_count": 1}) as probe, \
                patch.object(server, "list_all_sessions") as scan:
            for now, calls in ((100.0, 1), (103.99, 1), (104.0, 2)):
                clock.monotonic.return_value = now
                status, _, data = self.request("/api/live")
                self.assertEqual(status, 200)
                self.assertEqual(json.loads(data)["live"]["codex_count"], 1)
                self.assertEqual(probe.call_count, calls)
            scan.assert_not_called()

    def test_delete_snapshot_confinement_lock_and_cleanup(self):
        snaps = guard.SNAPSHOTS_DIR
        snaps.mkdir(parents=True, exist_ok=True)
        snap = snaps / "snap_del_test"
        snap.mkdir()
        payload = snap / "data.bin"
        payload.write_bytes(b"x" * 128)
        manifest = {"id": snap.name, "source": "antigravity", "total_size": 128}
        (snap / "SNAPSHOT.json").write_text(json.dumps(manifest), encoding="utf-8")

        no_manifest = snaps / "snap_no_manifest"
        no_manifest.mkdir()
        self.addCleanup(lambda: no_manifest.exists() and __import__("shutil").rmtree(no_manifest, ignore_errors=True))

        for bad in (str(snaps), str(snaps / ".." / "escape"), str(no_manifest)):
            status, _, _ = self.request("/api/snapshot/delete", json.dumps({"snapshot_dir": bad}))
            self.assertEqual(status, 400, bad)
        self.assertTrue(snap.is_dir())

        with guard.operation_lock("antigravity"):
            status, _, raw = self.request("/api/snapshot/delete", json.dumps({"snapshot_dir": str(snap)}))
            self.assertEqual(status, 409, raw)
        self.assertTrue(snap.is_dir())

        status, _, raw = self.request("/api/snapshot/delete", json.dumps({"snapshot_dir": str(snap)}))
        self.assertEqual(status, 200, raw)
        data = json.loads(raw)
        self.assertTrue(data["ok"] and data["deleted"])
        self.assertGreater(data["freed_bytes"], 128)
        self.assertFalse(snap.exists())

        status, _, _ = self.request("/api/snapshot/delete", json.dumps({"snapshot_dir": str(snap)}))
        self.assertEqual(status, 404)


if __name__ == "__main__":
    unittest.main(verbosity=2)
