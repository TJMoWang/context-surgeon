"""Adapter for standalone Antigravity and Orca-hosted Antigravity sessions."""

from __future__ import annotations

from typing import Dict, List, Optional

from ..discovery import discover_orca_sessions, discover_standalone_sessions
from ..surgeon import clean_zombie_chunks, create_snapshot as agy_create_snapshot
from ..surgeon import list_snapshots as agy_list_snapshots
from ..surgeon import truncate_session
from ..turns import check_health as agy_check_health
from ..turns import load_session_turns
from .base import SessionAdapter, make_capabilities


def _enrich(session: Dict) -> Dict:
    is_orca = session.get("source") == "orca"
    out = dict(session)
    out["host"] = "orca" if is_orca else "standalone"
    out["harness"] = "antigravity"
    out["harness_label"] = "Orca · AGY" if is_orca else "AGY"
    out.setdefault("linked_keys", [])
    out["capabilities"] = make_capabilities(
        health=True,
        snapshot_create=True,
        snapshot_list=True,
        snapshot_label="快照",
        clean_zombies=True,
        revert=True,
        fork=False,
        open_native=False,
        sync_orca=is_orca,
        offline_required=True,
        semantic_judge=True,
    )
    return out


class AntigravityAdapter(SessionAdapter):
    name = "antigravity"

    def matches_key(self, key: str) -> bool:
        if key.startswith("antigravity:"):
            return True
        if key.startswith("orca:"):
            return self.find_session(key) is not None
        return False

    def list_sessions(self, *, check_live: bool = False, refresh: bool = False) -> List[Dict]:
        del refresh
        items = discover_orca_sessions(check_live=check_live) + discover_standalone_sessions(check_live=check_live)
        return [_enrich(s) for s in items]

    def find_session(self, key: str) -> Optional[Dict]:
        if not (key.startswith("orca:") or key.startswith("antigravity:")):
            return None
        discover = discover_orca_sessions if key.startswith("orca:") else discover_standalone_sessions
        return next((_enrich(s) for s in discover(check_live=False) if s["key"] == key), None)

    def get_detail(self, key: str) -> Dict:
        s = self.find_session(key)
        if not s:
            raise FileNotFoundError(f"找不到会话：{key}")
        timeline = load_session_turns(s["paths"])
        health = agy_check_health(s["paths"])
        snaps = agy_list_snapshots(session_key=key)
        return {"session": s, "timeline": timeline, "health": health, "snapshots": snaps}

    def get_health(self, key: str) -> Dict:
        s = self.find_session(key)
        if not s:
            raise FileNotFoundError(f"找不到会话：{key}")
        return agy_check_health(s["paths"])

    def preview(self, key: str, params: Dict) -> Dict:
        s = self.find_session(key)
        if not s:
            raise FileNotFoundError(f"找不到会话：{key}")
        if params.get("action") == "clean_zombies":
            return clean_zombie_chunks(s["paths"], dry_run=True)
        keep_max_step = int(params["keep_max_step"])
        sync_orca = bool(params.get("sync_orca", True))
        return truncate_session(s["paths"], keep_max_step=keep_max_step, sync_orca=sync_orca, dry_run=True)

    def create_snapshot(self, key: str, label: str = "manual") -> Dict:
        s = self.find_session(key)
        if not s:
            raise FileNotFoundError(f"找不到会话：{key}")
        return agy_create_snapshot(s["paths"], label=label)

    def list_snapshots(self, key: Optional[str] = None) -> List[Dict]:
        return agy_list_snapshots(session_key=key or None)
