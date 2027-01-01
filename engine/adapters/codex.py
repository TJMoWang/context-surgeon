"""Adapter for standalone Codex threads and Orca-hosted Codex sessions."""

from __future__ import annotations

import datetime
import json
from pathlib import Path
from typing import Dict, List, Optional

from ..codex_engine import (
    CodexCutError,
    check_codex_health,
    create_codex_backup,
    find_codex_session,
    get_codex_detail,
    list_codex_backups,
    list_codex_sessions,
    open_codex_thread,
    preview_codex_action,
)
from ..config import ORCA_DATA_DIR
from ..orca_journal import read_orca_session_records, resolve_orca_codex_cutoff
from ..surgeon import list_snapshots as file_list_snapshots
from .base import SessionAdapter, make_capabilities


def _extract_orca_codex_thread_id(rec: Dict, meta_json: str) -> str:
    chain = rec.get("providerHandleChain") or []
    for entry in reversed(chain if isinstance(chain, list) else []):
        if not isinstance(entry, dict) or not isinstance(entry.get("handle"), dict):
            continue
        handle = entry["handle"]
        tid = str(handle.get("threadId") or "").strip()
        if tid:
            return tid
    if meta_json:
        try:
            meta = json.loads(meta_json)
            if not isinstance(meta, dict):
                return ""
            for container in (meta, meta.get("raw")):
                if not isinstance(container, dict) or not isinstance(container.get("providerHandle"), dict):
                    continue
                ph = container["providerHandle"]
                tid = str(ph.get("threadId") or "").strip()
                if tid:
                    return tid
        except (ValueError, TypeError, RecursionError):
            pass
    return ""


def _codex_caps(*, is_orca: bool) -> Dict:
    return make_capabilities(
        health=True,
        snapshot_create=True,
        snapshot_list=True,
        snapshot_label="备份分支",
        clean_zombies=False,
        revert=True,
        fork=True,
        open_native=True,
        sync_orca=is_orca,
        offline_required=False,
        semantic_judge=True,
    )


def discover_orca_codex_sessions(
    codex_by_id: Optional[Dict[str, Dict]] = None,
    orca_data_dir: Path = ORCA_DATA_DIR,
) -> List[Dict]:
    """Discover Orca sessions backed by provider='codex' and link them to Codex threads."""
    records = read_orca_session_records(orca_data_dir=orca_data_dir, provider="codex")
    sessions: List[Dict] = []
    for row in records:
        rec = row["record"]
        sid = row["session_id"]
        tid = _extract_orca_codex_thread_id(rec, row.get("provider_metadata_json", ""))
        if not tid:
            continue
        item_cnt = int(row.get("item_count") or 0)

        codex_meta = (codex_by_id or {}).get(tid) or {}
        title = (
            rec.get("conversationName")
            or codex_meta.get("title")
            or tid[:8]
        )
        location = rec.get("location")
        workspace = str(location.get("workspaceId") or "") if isinstance(location, dict) else ""
        if "::" in workspace:
            workspace = workspace.split("::", 1)[1]
        if not workspace:
            workspace = str(codex_meta.get("workspace") or "")

        try:
            updated_ms = int(rec.get("updatedAt") or 0)
        except (TypeError, ValueError, OverflowError):
            updated_ms = 0
        last_ms = max(
            int(row.get("last_activity_at") or 0),
            updated_ms,
            int(codex_meta.get("last_modified_ms") or 0),
        )
        last_mod = str(codex_meta.get("last_modified") or "")
        if last_ms and (not last_mod or last_ms > int(codex_meta.get("last_modified_ms") or 0)):
            try:
                last_mod = datetime.datetime.fromtimestamp(last_ms / 1000.0).strftime("%Y-%m-%d %H:%M:%S")
            except (OSError, ValueError, OverflowError):
                pass

        key = f"orca:{sid}"
        paths = {
            "source": "orca",
            "harness": "codex",
            "key": key,
            "title": title,
            "conv_id": tid,
            "orca_session_id": sid,
            "orca_epoch": row["epoch"],
            "orca_db": row["orca_db"],
            "workspace": workspace,
            "model": str(codex_meta.get("model") or ""),
            "model_provider": str(codex_meta.get("model_provider") or ""),
        }
        sessions.append({
            "key": key,
            "source": "orca",
            "host": "orca",
            "harness": "codex",
            "harness_label": "Orca · Codex",
            "title": title,
            "conv_id": tid,
            "linked_key": f"codex:{tid}",
            "linked_keys": [f"codex:{tid}"],
            "orca_session_id": sid,
            "orca_epoch": row["epoch"],
            "orca_item_count": item_cnt,
            "orca_last_seq": int(row.get("last_sequence") or 0),
            "slot_hash": "",
            "step_count": int(codex_meta.get("step_count") or 0),
            "max_step_idx": int(codex_meta.get("max_step_idx") or -1),
            "db_size": 0,
            "model": str(codex_meta.get("model") or ""),
            "model_provider": str(codex_meta.get("model_provider") or ""),
            "last_modified_ms": last_ms,
            "last_modified": last_mod,
            "workspace": workspace,
            "has_transcript": True,
            "is_live": False,
            "capabilities": _codex_caps(is_orca=True),
            "paths": paths,
        })
    return sessions


def _enrich_standalone(session: Dict, linked_orca_keys: Optional[List[str]] = None) -> Dict:
    out = dict(session)
    out["host"] = "standalone"
    out["harness"] = "codex"
    out["harness_label"] = "Codex"
    out["linked_keys"] = list(linked_orca_keys or [])
    out["capabilities"] = _codex_caps(is_orca=False)
    return out


class CodexAdapter(SessionAdapter):
    name = "codex"

    def list_sessions(self, *, check_live: bool = False, refresh: bool = False) -> List[Dict]:
        del check_live
        raw_codex = list_codex_sessions(force_refresh=refresh)
        codex_by_id = {s["conv_id"]: s for s in raw_codex}
        orca_codex = discover_orca_codex_sessions(codex_by_id=codex_by_id)

        orca_by_tid: Dict[str, List[str]] = {}
        for osess in orca_codex:
            orca_by_tid.setdefault(osess["conv_id"], []).append(osess["key"])

        enriched_standalone = [
            _enrich_standalone(s, linked_orca_keys=orca_by_tid.get(s["conv_id"]))
            for s in raw_codex
        ]
        return enriched_standalone + orca_codex

    @staticmethod
    def _orca_links_for_tid(tid: str, sessions: List[Dict]) -> List[Dict]:
        links: List[Dict] = []
        for osess in sessions:
            if osess["conv_id"] == tid:
                links.append({
                    "key": osess["key"],
                    "orca_session_id": osess["orca_session_id"],
                    "orca_epoch": osess["orca_epoch"],
                    "orca_item_count": osess["orca_item_count"],
                    "title": osess["title"],
                })
        return links

    def _inspect_target(self, key: str) -> tuple[str, Optional[Dict], List[Dict]]:
        """Resolve links once. Codex itself verifies the requested ID during inspection."""
        sessions = discover_orca_codex_sessions()
        if key.startswith("codex:"):
            tid = key[6:]
            host = None
        else:
            host = next((s for s in sessions if s["key"] == key), None)
            if not host:
                raise CodexCutError(f"找不到 Codex 会话：{key}", code="not_found")
            tid = host["conv_id"]
        return tid, host, self._orca_links_for_tid(tid, sessions)

    def matches_key(self, key: str) -> bool:
        if key.startswith("codex:"):
            return True
        if key.startswith("orca:"):
            return any(s["key"] == key for s in discover_orca_codex_sessions())
        return False

    def find_session(self, key: str) -> Optional[Dict]:
        if key.startswith("codex:"):
            raw = find_codex_session(key[6:])
            if not raw:
                return None
            links = [s["key"] for s in discover_orca_codex_sessions() if s["conv_id"] == raw["conv_id"]]
            return _enrich_standalone(raw, linked_orca_keys=links)
        if key.startswith("orca:"):
            for s in discover_orca_codex_sessions():
                if s["key"] == key:
                    return s
        return None

    def get_detail(self, key: str) -> Dict:
        tid, session_ref, orca_links = self._inspect_target(key)
        detail = get_codex_detail(tid, include_health=True, orca_links=orca_links)
        codex_sess = detail["session"]

        merged_sess = dict(codex_sess)
        if session_ref:
            merged_sess.update({
                "key": session_ref["key"],
                "source": "orca",
                "host": "orca",
                "harness": "codex",
                "harness_label": "Orca · Codex",
                "title": session_ref["title"] or codex_sess.get("title", ""),
                "linked_key": f"codex:{tid}",
                "linked_keys": [f"codex:{tid}"],
                "orca_session_id": session_ref["orca_session_id"],
                "orca_epoch": session_ref["orca_epoch"],
                "orca_item_count": session_ref["orca_item_count"],
                "orca_last_seq": session_ref["orca_last_seq"],
                "capabilities": _codex_caps(is_orca=True),
                "paths": {**session_ref["paths"], "model": codex_sess.get("model", ""), "model_provider": codex_sess.get("model_provider", "")},
            })
            detail["health"]["stats"]["codex"]["orca_item_count"] = session_ref["orca_item_count"]
            detail["snapshots"].extend(file_list_snapshots(session_key=key))
        else:
            merged_sess = _enrich_standalone(codex_sess, linked_orca_keys=[x["key"] for x in orca_links])

        detail["session"] = merged_sess
        return detail

    def get_health(self, key: str) -> Dict:
        tid, _, orca_links = self._inspect_target(key)
        result = check_codex_health(tid, orca_links=orca_links)
        if any(issue.get("code") == "not_found" for issue in result["issues"]):
            raise CodexCutError(f"找不到 Codex 会话：{key}", code="not_found")
        return result

    def preview(self, key: str, params: Dict) -> Dict:
        session_ref = self.find_session(key)
        if not session_ref:
            raise CodexCutError(f"找不到 Codex 会话：{key}", code="not_found")
        tid = session_ref["conv_id"]
        keep_turns = int(params.get("keep_turns") or params.get("keep_max_step"))
        mode = str(params.get("mode") or "revert")
        sync_orca = bool(params.get("sync_orca", True))
        res = preview_codex_action(tid, keep_turns=keep_turns, mode=mode)
        res["session_key"] = session_ref["key"]
        res["host"] = session_ref.get("host", "standalone")
        res["harness"] = "codex"
        res["needs_orca_offline"] = False

        if session_ref.get("host") == "orca" and mode == "revert" and sync_orca:
            all_ids = list(res.get("expected_turn_ids") or [])
            kept_ids = all_ids[:keep_turns]
            removed_ids = all_ids[keep_turns:]
            orca_plan = resolve_orca_codex_cutoff(
                session_ref["paths"]["orca_db"],
                session_ref["orca_session_id"],
                session_ref["orca_epoch"],
                tid,
                kept_ids,
                removed_ids,
            )
            res["orca"] = {k: v for k, v in orca_plan.items() if not k.startswith("_")}
            res["needs_orca_offline"] = bool(orca_plan.get("found") and int(orca_plan.get("delete_items") or 0) > 0)
        return res

    def create_snapshot(self, key: str, label: str = "manual") -> Dict:
        session_ref = self.find_session(key)
        if not session_ref:
            raise CodexCutError(f"找不到 Codex 会话：{key}", code="not_found")
        return create_codex_backup(session_ref["conv_id"], label=label)

    def list_snapshots(self, key: Optional[str] = None) -> List[Dict]:
        if not key:
            return []
        session_ref = self.find_session(key)
        if not session_ref:
            return []
        items = list_codex_backups(session_ref["conv_id"], force_refresh=True)
        if session_ref.get("host") == "orca":
            items.extend(file_list_snapshots(session_key=key))
        return items

    def open_native(self, key: str) -> Dict:
        session_ref = self.find_session(key)
        if not session_ref:
            raise CodexCutError(f"找不到 Codex 会话：{key}", code="not_found")
        return open_codex_thread(session_ref["conv_id"])
