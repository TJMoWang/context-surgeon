"""Pluggable refusal and semantic-downgrade detectors for Context Surgeon."""

from .rules import (
    HARD_SAFETY_PATTERNS,
    SAFETY_PATTERNS,
    SOFT_SAFETY_PATTERNS,
    THINKING_EVASION_PATTERNS,
    _build_safety_snippets,
    _clip_spans,
    _find_safety_matches,
    analyze_safety,
    detect_safety,
)
from .semantic_judge import (
    get_judge_config,
    judge_turn,
    judge_turns_batch,
    probe_local_judge,
    save_judge_config,
)

__all__ = [
    "HARD_SAFETY_PATTERNS",
    "SOFT_SAFETY_PATTERNS",
    "THINKING_EVASION_PATTERNS",
    "SAFETY_PATTERNS",
    "_find_safety_matches",
    "_build_safety_snippets",
    "_clip_spans",
    "analyze_safety",
    "detect_safety",
    "probe_local_judge",
    "get_judge_config",
    "save_judge_config",
    "judge_turn",
    "judge_turns_batch",
]
