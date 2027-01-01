"""Pluggable session adapter package separating Host UI (Orca/Standalone) from Harness Engine."""

from .base import SessionAdapter, make_capabilities
from .registry import (
    find_session_by_key,
    get_adapter_for_key,
    get_detail,
    get_health,
    list_all_sessions,
    list_snapshots,
    open_native,
    preview,
    create_snapshot,
)

__all__ = [
    "SessionAdapter",
    "make_capabilities",
    "get_adapter_for_key",
    "list_all_sessions",
    "find_session_by_key",
    "get_detail",
    "get_health",
    "preview",
    "create_snapshot",
    "list_snapshots",
    "open_native",
]
