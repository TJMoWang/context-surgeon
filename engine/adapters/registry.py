"""Central registry dispatching Context Surgeon operations to registered harness adapters."""

from __future__ import annotations

from typing import Dict, List, Optional

from ..job_guard import operation_locks
from ..orca_journal import orca_provider
from ..surgeon import list_snapshots as file_list_snapshots
from .antigravity import AntigravityAdapter
from .base import SessionAdapter
from .codex import CodexAdapter

_ADAPTERS: List[SessionAdapter] = [
    AntigravityAdapter(),
    CodexAdapter(),
]


def get_adapters() -> List[SessionAdapter]:
    return list(_ADAPTERS)


def get_adapter_for_key(key: str) -> Optional[SessionAdapter]:
    clean_key = str(key or "").strip()
    if not clean_key:
        return None
    if clean_key.startswith("orca:"):
        provider = orca_provider(clean_key[5:])
        # An Orca host key contains no harness name. Resolve it via the indexed
        # session record; the adapter still validates the native target.
        if provider:
            for adapter in _ADAPTERS:
                if adapter.name == provider:
                    return adapter
    for adapter in _ADAPTERS:
        if adapter.matches_key(clean_key):
            return adapter
    return None


def list_all_sessions(*, check_live: bool = False, refresh_codex: bool = False, include_codex: bool = True) -> List[Dict]:
    items: List[Dict] = []
    for adapter in _ADAPTERS:
        if not include_codex and adapter.name == "codex":
            continue
        items.extend(adapter.list_sessions(check_live=check_live, refresh=refresh_codex))

    def modified(session):
        try:
            return int(session.get("last_modified_ms") or 0)
        except (TypeError, ValueError, OverflowError):
            return 0

    items.sort(key=modified, reverse=True)
    return items


def find_session_by_key(key: str) -> Optional[Dict]:
    key = str(key or "").strip()
    adapter = get_adapter_for_key(key)
    if not adapter:
        return None
    return adapter.find_session(key)


def get_detail(key: str) -> Dict:
    key = str(key or "").strip()
    adapter = get_adapter_for_key(key)
    if not adapter:
        raise FileNotFoundError(f"找不到会话：{key}")
    return adapter.get_detail(key)


def get_health(key: str) -> Dict:
    key = str(key or "").strip()
    adapter = get_adapter_for_key(key)
    if not adapter:
        raise FileNotFoundError(f"找不到会话：{key}")
    return adapter.get_health(key)


def preview(key: str, params: Dict) -> Dict:
    key = str(key or "").strip()
    adapter = get_adapter_for_key(key)
    if not adapter:
        raise FileNotFoundError(f"找不到会话：{key}")
    return adapter.preview(key, params)


def create_snapshot(key: str, label: str = "manual") -> Dict:
    key = str(key or "").strip()
    adapter = get_adapter_for_key(key)
    if not adapter:
        raise FileNotFoundError(f"找不到会话：{key}")
    source = key.partition(":")[0]
    # A hosted Codex snapshot resolves the Orca session and writes a Codex fork.
    sources = ("codex", "orca") if source == "orca" and adapter.name == "codex" else (source,)
    with operation_locks(*sources):
        return adapter.create_snapshot(key, label=label)


def list_snapshots(key: Optional[str] = None) -> List[Dict]:
    if not key:
        return file_list_snapshots(session_key=None)
    key = str(key or "").strip()
    adapter = get_adapter_for_key(key)
    if not adapter:
        return file_list_snapshots(session_key=key)
    return adapter.list_snapshots(key)


def open_native(key: str) -> Dict:
    key = str(key or "").strip()
    adapter = get_adapter_for_key(key)
    if not adapter:
        raise FileNotFoundError(f"找不到会话：{key}")
    return adapter.open_native(key)
