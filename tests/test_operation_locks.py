"""Write-lock regression tests, using only temporary lock files and mock actions."""

import json
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, call, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import sandbox_data as fixtures

import server
from engine import detached_runner as runner, job_guard as guard
from engine.adapters import registry


class OperationLockTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue(guard.JOBS_DIR.is_relative_to(fixtures.HOME))

    def test_lock_order_deduplication_and_partial_release(self):
        with patch.object(guard, "operation_lock", wraps=guard.operation_lock) as lock:
            with guard.operation_locks("orca", "codex", "orca"):
                self.assertEqual(lock.call_args_list, [call("codex"), call("orca")])

        with guard.operation_lock("orca"):
            with self.assertRaises(guard.BusyError), guard.operation_locks("codex", "orca"):
                self.fail("Second lock was already held")
            # The failed acquisition of Orca must have released Codex.
            with guard.operation_lock("codex"):
                pass

    def test_cli_writer_excluded_across_processes(self):
        # Stub the write inside the child too, so even a broken lock cannot start Codex.
        child = ("import sys; sys.path.insert(0, sys.argv.pop(1)); import cli; "
                 "cli.execute_codex_action = lambda *a, **kw: {'ok': True}; cli.main()")
        args = [sys.executable, "-I", "-B", "-X", "utf8", "-c", child, str(fixtures.ROOT),
                "codex-execute", "--payload-json", json.dumps({"id": "fake", "keep_turns": 1})]
        with guard.operation_lock("codex"):
            result = subprocess.run(args, cwd=fixtures.HOME, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 1, result.stderr)
        payload = json.loads(result.stdout)
        self.assertFalse(payload["ok"])
        self.assertIn("codex 写锁", payload["error"])

    def test_http_conflict_precedes_write(self):
        handler = server.SurgeonHandler.__new__(server.SurgeonHandler)
        handler.headers = handler.MessageClass()
        handler.headers["Content-Type"] = "application/json"
        handler.path = "/api/codex/execute"
        handler._local_request = Mock(return_value=True)
        handler._read_json_body = Mock(return_value={"id": "fake", "keep_turns": 1})
        handler._send_json = Mock()
        with guard.operation_lock("codex"), patch.object(server, "execute_codex_action") as write:
            handler.do_POST()
        write.assert_not_called()
        payload, status = handler._send_json.call_args.args
        self.assertEqual(status, 409)
        self.assertFalse(payload["ok"])
        self.assertIn("codex 写锁", payload["error"])

    def test_hosted_backup_guards_both_stores(self):
        with patch.object(registry, "orca_provider", return_value="codex"), \
                patch.object(registry.CodexAdapter, "create_snapshot") as backup:
            for source in ("codex", "orca"):
                with self.subTest(source=source), guard.operation_lock(source):
                    with self.assertRaises(guard.BusyError):
                        registry.create_snapshot("orca:fake")
            backup.assert_not_called()
            registry.create_snapshot("orca:fake")
            backup.assert_called_once()

    def test_dual_job_conflict_before_any_host_actions(self):
        job = guard.job_file("20260101-000000-abc123")
        self.addCleanup(job.unlink, missing_ok=True)
        state = dict(job_id=job.stem, phase="queued", source="orca", action="codex_orca_truncate")
        with patch.object(runner, "_execute") as execute:
            for source in ("codex", "orca"):
                with self.subTest(source=source), guard.operation_lock(source):
                    job.write_text(json.dumps(state), encoding="utf-8")
                    runner.run_job(job)
                    result = json.loads(job.read_text(encoding="utf-8"))
                    self.assertEqual(result["phase"], "error")
                    self.assertIn(f"{source} 写锁", result["error"])
            execute.assert_not_called()


if __name__ == "__main__":
    unittest.main(verbosity=2)
