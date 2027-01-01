"""Base interface and capability schema for Context Surgeon session adapters."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Dict, List, Optional


def make_capabilities(**overrides) -> Dict:
    """Return normalized capability flags consumed by Web UI and Orca sidebar."""
    caps = {
        "health": True,
        "snapshot_create": False,
        "snapshot_list": False,
        "snapshot_label": "快照",
        "clean_zombies": False,
        "revert": True,
        "fork": False,
        "open_native": False,
        "sync_orca": False,
        "offline_required": False,
        "semantic_judge": True,
    }
    caps.update(overrides)
    return caps


class SessionAdapter(ABC):
    name: str = ""

    @abstractmethod
    def matches_key(self, key: str) -> bool:
        raise NotImplementedError

    @abstractmethod
    def list_sessions(self, *, check_live: bool = False, refresh: bool = False) -> List[Dict]:
        raise NotImplementedError

    @abstractmethod
    def find_session(self, key: str) -> Optional[Dict]:
        raise NotImplementedError

    @abstractmethod
    def get_detail(self, key: str) -> Dict:
        raise NotImplementedError

    @abstractmethod
    def get_health(self, key: str) -> Dict:
        raise NotImplementedError

    @abstractmethod
    def preview(self, key: str, params: Dict) -> Dict:
        raise NotImplementedError

    def create_snapshot(self, key: str, label: str = "manual") -> Dict:
        raise NotImplementedError(f"{self.name} 暂不支持创建快照")

    def list_snapshots(self, key: Optional[str] = None) -> List[Dict]:
        return []

    def open_native(self, key: str) -> Dict:
        raise NotImplementedError(f"{self.name} 暂不支持直接打开原客户端")
