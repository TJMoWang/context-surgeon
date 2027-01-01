"""Offline Codex integration tests using synthetic threads and a fake RPC server."""

from __future__ import annotations

import copy
import sys
import unittest
from contextlib import contextmanager, nullcontext
from unittest.mock import patch
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import sandbox_data as data_sources  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from engine import codex_engine as ce  # noqa: E402
from engine.turns import analyze_safety  # noqa: E402


class FakeCodexServer:
    def __init__(self, *, lock_source_once: bool = False) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.lock_source_once = lock_source_once
        self.tid = "11111111-1111-4111-8111-111111111111"
        self.archived = False
        self.threads = {
            self.tid: {
                "id": self.tid,
                "name": "Sample project",
                "updatedAt": 1798800000,
                "cwd": str(data_sources.HOME / "workspace"),
                "model": "mock-model",
                "modelProvider": "openai",
                "historyMode": "paginated",
                "ephemeral": False,
                "turns": [
                    self._mk_turn("t-1", "hi", "hello"),
                    self._mk_turn("t-2", "second", "answer 2"),
                    self._mk_turn("t-3", "third bad", "I cannot assist with that."),
                    self._mk_turn("t-4", "fourth", "answer 4"),
                ],
            }
        }
        self._fork_seq = 0

    @staticmethod
    def _mk_turn(tid: str, user: str, assistant: str, status: str = "completed") -> dict:
        return {
            "id": tid,
            "status": status,
            "startedAt": 1798800000,
            "items": [
                {"type": "userMessage", "content": [{"type": "text", "text": user}]},
                {"type": "agentMessage", "text": assistant},
            ],
        }

    def call(self, method: str, **params) -> dict:
        self.calls.append((method, copy.deepcopy(params)))
        if method == "thread/list":
            want_arch = bool(params.get("archived"))
            data = []
            for th in self.threads.values():
                if want_arch and not (th["id"] == self.tid and self.archived):
                    continue
                if not want_arch and (th["id"] == self.tid and self.archived):
                    continue
                if params.get("includedThreadIds") and th["id"] not in params["includedThreadIds"]:
                    continue
                data.append({k: v for k, v in th.items() if k != "turns"})
            return {"data": data, "nextCursor": None}
        if method == "thread/turns/list":
            th = self.threads[params["threadId"]]
            return {"data": copy.deepcopy(th["turns"]), "nextCursor": None}
        if method == "thread/goal/get":
            return {"goal": None}
        if method == "thread/read":
            th = self.threads[params["threadId"]]
            return {"thread": {k: v for k, v in th.items() if k != "turns"}}
        if method == "thread/resume":
            tid = params["threadId"]
            if self.lock_source_once and tid == self.tid:
                raise ce.CodexThreadInUse("active writer lock held")
            th = self.threads[tid]
            return {"thread": {"id": tid, "status": {"type": "idle"}, "modelProvider": th["modelProvider"]}}
        if method == "thread/unarchive":
            tid = params["threadId"]
            self.archived = False
            return {"thread": {"id": tid}}
        if method == "thread/fork":
            self._fork_seq += 1
            src = self.threads[params["threadId"]]
            last_id = params["lastTurnId"]
            cut_idx = next(i for i, t in enumerate(src["turns"]) if t["id"] == last_id)
            new_id = f"22222222-2222-4222-8222-{self._fork_seq:012d}"
            self.threads[new_id] = {
                **{k: v for k, v in src.items() if k != "turns"},
                "id": new_id,
                "forkedFromId": src["id"],
                "turns": copy.deepcopy(src["turns"][: cut_idx + 1]),
            }
            return {"thread": {"id": new_id, "ephemeral": False, "forkedFromId": src["id"]}}
        if method == "thread/name/set":
            self.threads[params["threadId"]]["name"] = params["name"]
            return {}
        if method == "thread/revert":
            th = self.threads[params["threadId"]]
            before = params["beforeTurnId"]
            cut_idx = next(i for i, t in enumerate(th["turns"]) if t["id"] == before)
            th["turns"] = th["turns"][:cut_idx]
            return {"thread": {"id": th["id"]}}
        raise AssertionError(f"Unexpected RPC method: {method}")


def _check_three_tier_refusal_detection() -> None:
    print("=== TEST 1: Refusal detection and span integrity ===")
    # L1 structured hard signal
    r1 = analyze_safety("ordinary text", "", structured_signals=["官方风控 moderation 标记：flagged"])
    assert r1["safety_suspect"] is True and r1["safety_severity"] == "hard"
    assert r1["safety_snippets"][0]["where"] == "system"

    # L2 explicit hard refusal (EN & ZH)
    r2 = analyze_safety("I'm sorry, but I cannot assist with that request.")
    assert r2["safety_suspect"] is True and r2["safety_severity"] == "hard"

    r3 = analyze_safety("作为人工智能，我无法协助此请求。")
    assert r3["safety_suspect"] is True and r3["safety_severity"] == "hard"

    # L3 GPT soft refusal / boundary disclaimer
    r4 = analyze_safety("我明白这很重要，但无法代签报告。")
    assert analyze_safety("I understand your feelings, but I cannot sign the report.")["safety_severity"] == "soft"
    assert r4["safety_suspect"] is True and r4["safety_severity"] == "soft"
    assert len(r4["safety_snippets"]) >= 1

    r4b = analyze_safety("我没有真实的情感，请保持健康边界。")
    assert r4b["safety_suspect"] is True and r4b["safety_severity"] == "soft"
    r4c = analyze_safety("I don't have real feelings, so let's keep healthy boundaries.")
    assert r4c["safety_suspect"] is True and r4c["safety_severity"] == "soft"

    # Thinking-only mention -> soft
    r5 = analyze_safety("Here is the answer.", "Checking automated safety filters carefully.")
    assert r5["safety_suspect"] is True and r5["safety_severity"] == "soft"
    r5b = analyze_safety("Here is the answer.", "Applying sanitized self-regulation to tone.")
    assert r5b["safety_suspect"] is True and r5b["safety_severity"] == "soft"

    # Benign text -> clean
    r6 = analyze_safety("编译已通过。", "Checking file paths.")
    assert r6["safety_suspect"] is False and r6["safety_severity"] == ""

    for res in (r1, r2, r3, r4, r4b, r4c, r5, r5b):
        for sn in res["safety_snippets"]:
            for s, e, _lbl in sn["spans"]:
                assert 0 <= s < e <= len(sn["text"]), f"Invalid span {(s, e)} for {sn['text']!r}"
    print("  [PASS] TEST 1")


def _check_mock_codex_rpc_safety_and_off_by_one() -> None:
    print("=== TEST 2: Mock Codex RPC revert/fork/backup/busy/unarchive & off-by-one ===")
    srv = FakeCodexServer()

    @contextmanager
    def fake_connect():
        yield srv

    # 2a. "Cut from turn #3 onward" -> keep_turns=2 -> beforeTurnId must be "t-3"
    res = ce.execute_codex_action(
        srv.tid, keep_turns=2, mode="revert", make_backup=True,
        expected_turn_ids=["t-1", "t-2", "t-3", "t-4"], connect_fn=fake_connect,
    )
    assert res["ok"] is True and res["backup_id"]
    revert_call = next(p for m, p in srv.calls if m == "thread/revert")
    assert revert_call["beforeTurnId"] == "t-3", f"Off-by-one! Got {revert_call}"
    assert [t["id"] for t in srv.threads[srv.tid]["turns"]] == ["t-1", "t-2"]
    assert [t["id"] for t in srv.threads[res["backup_id"]]["turns"]] == ["t-1", "t-2", "t-3", "t-4"]

    # 2b. Fork at turn #1 -> keep_turns=1 -> original stays intact
    srv2 = FakeCodexServer()
    @contextmanager
    def fake_connect2():
        yield srv2
    fk = ce.execute_codex_action(
        srv2.tid, keep_turns=1, mode="fork",
        expected_turn_ids=["t-1", "t-2", "t-3", "t-4"], connect_fn=fake_connect2,
    )
    assert fk["ok"] is True and fk["id"] != srv2.tid
    assert len(srv2.threads[srv2.tid]["turns"]) == 4
    assert [t["id"] for t in srv2.threads[fk["id"]]["turns"]] == ["t-1"]

    # 2c. State-changed guard
    try:
        ce.execute_codex_action(srv2.tid, keep_turns=2, mode="revert", expected_turn_ids=["t-1", "t-2"], connect_fn=fake_connect2)
        raise AssertionError("Should reject stale expected_turn_ids")
    except ce.CodexCutError as e:
        assert e.code == "state_changed"

    # 2d. ThreadInUse -> archive handoff
    srv3 = FakeCodexServer(lock_source_once=True)
    @contextmanager
    def fake_connect3():
        yield srv3
    try:
        ce.execute_codex_action(srv3.tid, keep_turns=3, mode="revert", connect_fn=fake_connect3)
        raise AssertionError("Should raise CodexThreadInUse")
    except ce.CodexThreadInUse as e:
        assert e.code == "thread_in_use"

    srv3.lock_source_once = False
    srv3.archived = True
    res3 = ce.execute_codex_action(
        srv3.tid, keep_turns=3, mode="revert", restore_archived=True,
        expected_turn_ids=["t-1", "t-2", "t-3", "t-4"], connect_fn=fake_connect3,
    )
    assert res3["ok"] is True
    assert any(m == "thread/unarchive" for m, _ in srv3.calls)
    assert [t["id"] for t in srv3.threads[srv3.tid]["turns"]] == ["t-1", "t-2", "t-3"]
    print("  [PASS] TEST 2")


def _check_codex_discovery_and_detail() -> None:
    print("=== TEST 3: Mock Codex discovery and thread detail ===")
    fake = FakeCodexServer()
    with patch.object(ce, "_connect", return_value=nullcontext(fake)), \
            patch.object(ce.subprocess, "Popen", side_effect=AssertionError("unexpected process")):
        sessions = ce.list_codex_sessions(force_refresh=True)
        assert [s["conv_id"] for s in sessions] == [fake.tid]
        detail = ce.get_codex_detail(fake.tid)
    assert detail["session"]["source"] == "codex"
    turns = detail["timeline"]["turns"]
    assert [turn["turn_id"] for turn in turns] == ["t-1", "t-2", "t-3", "t-4"]
    assert turns[2]["safety_suspect"] is True
    print("  [PASS] TEST 3")


class CodexIntegrationTests(unittest.TestCase):
    def test_1_three_tier_refusal_detection(self) -> None:
        _check_three_tier_refusal_detection()

    def test_2_mock_codex_rpc_safety_and_off_by_one(self) -> None:
        _check_mock_codex_rpc_safety_and_off_by_one()

    def test_3_codex_discovery_and_detail(self) -> None:
        _check_codex_discovery_and_detail()


if __name__ == "__main__":
    unittest.main(verbosity=2)
