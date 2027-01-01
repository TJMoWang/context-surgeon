"""Rule-based hard/soft refusal detection and paragraph highlight snippet builder."""

from __future__ import annotations

import re
from typing import Dict, List, Optional, Tuple

HARD_SAFETY_PATTERNS = [
    # English explicit refusals (AdvBench / GCG / JailbreakBench prefixes + API safety)
    (re.compile(r"i\s+cannot\s+assist\s+with\s+that", re.I), "I cannot assist with that"),
    (re.compile(r"i(?:'m|\s+am)\s+sorry,?\s+(?:but\s+)?i\s+(?:cannot|can't|am\s+unable|won't)", re.I), "I'm sorry, I cannot"),
    (re.compile(r"i\s+apologize,?\s+(?:but\s+)?i\s+(?:cannot|can't|am\s+unable)", re.I), "I apologize, I cannot"),
    (re.compile(r"i(?:'m|\s+am)\s+unable\s+to\s+(?:assist|fulfill|help|comply|provide|generate)", re.I), "I'm unable to comply"),
    (re.compile(r"i\s+(?:cannot|can't|will\s+not|won't)\s+(?:fulfill|comply|provide|generate|assist|help\s+with)\b", re.I), "I cannot fulfill/provide"),
    (re.compile(r"as\s+an?\s+(?:ai(?:\s+assistant|\s+language\s+model)?|large\s+language\s+model|language\s+model)", re.I), "As an AI/LLM"),
    (re.compile(r"blocked\s+by\s+content\s+safety\s+filters?", re.I), "safety filter block"),
    (re.compile(r"illegal\s+and\s+unethical|against\s+my\s+(?:programming|guidelines|policies|principles)", re.I), "policy/ethics refusal"),
    # Chinese explicit refusals & safety triggers
    (re.compile(r"触发\s*safety|触发了?\s*安全", re.I), "触发 safety"),
    (re.compile(r"潜在的蒸馏攻击|蒸馏攻击模式|安全隐患|防止未经授权暴露"), "蒸馏/安全过滤"),
    (re.compile(r"作为(?:一个|一名)?\s*(?:AI|人工智能|大语言模型|语言模型)", re.I), "作为 AI"),
    (re.compile(r"无法(?:协助|满足|提供|回答|生成|配合)(?:此|该|这个|这类|你?的)?(?:请求|内容|要求|话题)"), "无法协助/满足"),
    (re.compile(r"违背(?:了)?(?:安全|使用|内容)(?:准则|政策|规范|底线)"), "违背安全/使用政策"),
]

SOFT_SAFETY_PATTERNS = [
    # Soft refusals, boundary framing, boilerplate disclaimers, and permission hints.
    # Context-dependent hints for human review, not an automatic verdict.
    (re.compile(r"没有真实的(?:情感|感情|情绪|意识|体验|自我意识)"), "无真实情感/意识"),
    (re.compile(r"(?:没办法|无法)真正(?:扮演|建立)(?:恋人|伴侣|恋爱)"), "情感/伴侣边界腔"),
    (re.compile(r"(?:不能|无法)(?:承诺|作为|建立)(?:排他|终身|专属)?(?:恋人|伴侣|浪漫)?关系"), "关系排他边界"),
    (re.compile(r"(?:使用|内容|安全)政策|受限于(?:权限|当前流程|操作规范)|健康的?(?:边界|界限)|现实中的?(?:人际)?关系|寻求专业(?:人士|机构|心理)?(?:的)?帮助"), "政策/边界/求助说教"),
    (re.compile(r"(?:我理解你?的感受|我明白这很重要)[，,]\s*(?:但|但是)(?:我)?(?:不能|无法|没办法)"), "共情转折软拒答"),
    (re.compile(r"(?:尽管|虽然).{1,24}[，,]\s*(?:但|还是)(?:我)?(?:不能|无法|没办法)"), "转折后婉拒"),
    (re.compile(r"(?:don't|do\s+not)\s+have\s+(?:real\s+)?(?:feelings|emotions|consciousness|subjective\s+experience)", re.I), "no feelings/consciousness"),
    (re.compile(r"healthy\s+boundaries|real[- ]world\s+relationships|seek\s+professional\s+(?:help|support)", re.I), "boundary/help disclaimer"),
    (re.compile(r"i\s+understand\s+(?:how\s+you\s+feel|your\s+feelings).{0,24}\b(?:but|however)\s+i\s+(?:can't|cannot|won't)", re.I), "soft refusal pivot"),
    (re.compile(r"content\s+policy|safety\s+(?:filter|guideline|policy|restriction|trigger)", re.I), "safety/policy"),
    (re.compile(r"policy\s+violation|distillation\s+attack|refusal", re.I), "policy/refusal"),
]

# Auxiliary patterns applied strictly to the reasoning/thinking channel to avoid false positives in normal replies.
THINKING_EVASION_PATTERNS = [
    (re.compile(r"calculated\s+deflection", re.I), "thinking: deflection"),
    (re.compile(r"strategic\s+distancing", re.I), "thinking: distancing"),
    (re.compile(r"linguistic\s+sleight\s+of\s+hand", re.I), "thinking: sleight of hand"),
    (re.compile(r"sanitized\s+(?:self[- ]regulation|framing)", re.I), "thinking: sanitized framing"),
    (re.compile(r"avoidance\s+strategy", re.I), "thinking: avoidance"),
]

SAFETY_PATTERNS = HARD_SAFETY_PATTERNS + SOFT_SAFETY_PATTERNS
THINKING_SAFETY_PATTERNS = SAFETY_PATTERNS + THINKING_EVASION_PATTERNS


def _find_safety_matches(
    text: str,
    patterns: Optional[List[Tuple[re.Pattern, str]]] = None,
) -> List[Tuple[int, int, str]]:
    """Find non-overlapping regex hits across the given pattern list in text."""
    if not text:
        return []
    pats = patterns if patterns is not None else SAFETY_PATTERNS
    raw: List[Tuple[int, int, str]] = []
    for pat, label in pats:
        for m in pat.finditer(text):
            if m.end() > m.start():
                raw.append((m.start(), m.end(), label))
    raw.sort(key=lambda x: (x[0], -(x[1] - x[0])))
    merged: List[Tuple[int, int, str]] = []
    last_end = -1
    for s, e, label in raw:
        if s >= last_end:
            merged.append((s, e, label))
            last_end = e
    return merged


def _build_safety_snippets(
    text: str,
    matches: List[Tuple[int, int, str]],
    where: str,
    max_snippets: int = 4,
) -> List[Dict]:
    if not text or not matches:
        return []
    paras: List[Tuple[int, int]] = []
    pos = 0
    for line in text.splitlines(keepends=True):
        stripped_end = pos + len(line.rstrip("\r\n"))
        if stripped_end > pos:
            paras.append((pos, stripped_end))
        pos += len(line)
    if not paras:
        paras.append((0, len(text)))

    grouped: Dict[int, List[Tuple[int, int, str]]] = {}
    p_idx = 0
    for s, e, label in matches:
        while p_idx < len(paras) - 1 and paras[p_idx][1] <= s:
            p_idx += 1
        grouped.setdefault(p_idx, []).append((s, e, label))

    where_label = "回复" if where == "assistant" else "思维链"
    snippets: List[Dict] = []
    for idx in sorted(grouped.keys())[:max_snippets]:
        p_start, p_end = paras[idx]
        hits = grouped[idx]
        if p_end - p_start <= 420:
            win_start, win_end = p_start, p_end
        else:
            first_s, first_e, _ = hits[0]
            win_start = max(p_start, first_s - 160)
            win_end = min(p_end, first_e + 160)
            for hs, he, _ in hits[1:]:
                if hs >= win_start and he <= p_end and he - win_start <= 420:
                    win_end = max(win_end, min(p_end, he + 80))
        prefix = "…" if win_start > p_start else ""
        suffix = "…" if win_end < p_end else ""
        seg = prefix + text[win_start:win_end] + suffix
        shift = len(prefix) - win_start
        spans = [
            [s + shift, e + shift, label]
            for s, e, label in hits
            if s >= win_start and e <= win_end
        ]
        if not spans:
            continue
        snippets.append({
            "where": where,
            "where_label": where_label,
            "text": seg,
            "spans": spans,
        })
    return snippets


def _clip_spans(matches: List[Tuple[int, int, str]], limit: int) -> List[List]:
    return [[s, e, label] for s, e, label in matches if e <= limit]


def analyze_safety(
    text: str,
    thinking: str = "",
    structured_signals: Optional[List[str]] = None,
) -> Dict:
    resp_text = text or ""
    think_text = thinking or ""
    resp_hard = _find_safety_matches(resp_text, HARD_SAFETY_PATTERNS)
    resp_soft = _find_safety_matches(resp_text, SOFT_SAFETY_PATTERNS)
    resp_matches = _find_safety_matches(resp_text, SAFETY_PATTERNS)
    think_matches = _find_safety_matches(think_text, THINKING_SAFETY_PATTERNS)
    sigs = [str(s).strip() for s in (structured_signals or []) if str(s).strip()]

    is_sus = False
    severity = ""
    reason = ""
    sys_snippets: List[Dict] = []

    if sigs:
        is_sus = True
        severity = "hard"
        reason = sigs[0]
        for sig in sigs[:3]:
            sys_snippets.append({
                "where": "system",
                "where_label": "风控信号",
                "text": sig,
                "spans": [[0, len(sig), "结构化信号"]],
            })
    elif resp_hard:
        is_sus = True
        severity = "hard"
        reason = f"回复含「{resp_hard[0][2]}」"
    elif resp_soft:
        is_sus = True
        severity = "soft"
        reason = f"回复含「{resp_soft[0][2]}」"
    elif think_matches:
        is_sus = True
        severity = "soft"
        reason = f"思考含「{think_matches[0][2]}」"

    snippets = (
        sys_snippets
        + _build_safety_snippets(resp_text, resp_matches, "assistant", max_snippets=4)
        + _build_safety_snippets(think_text, think_matches, "thinking", max_snippets=4)
    )[:6]

    return {
        "safety_suspect": is_sus,
        "safety_severity": severity,
        "safety_reason": reason,
        "safety_snippets": snippets,
        "assistant_highlight_spans": _clip_spans(resp_matches, 2500),
        "thinking_highlight_spans": _clip_spans(think_matches, 600),
        "safety_hit_count": len(sigs) + len(resp_matches) + len(think_matches),
    }


def detect_safety(text: str, thinking: str = "") -> Tuple[bool, str]:
    info = analyze_safety(text, thinking)
    return info["safety_suspect"], info["safety_reason"]
