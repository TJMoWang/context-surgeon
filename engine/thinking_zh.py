"""Read-only loader for existing Chinese thinking summaries (Antigravity hook DB + Orca cot-zh-fast cache)."""

from __future__ import annotations

import json
import os
import re
import sqlite3
from pathlib import Path
from typing import Dict, List, Tuple

from .config import ORCA_DATA_DIR
from .proto_wire import parse_proto_fields

_MARKER_TEXT = "思考摘要（中译）"
_MARKER_BYTES = _MARKER_TEXT.encode("utf-8")

_PLUGINS_DATA_DIR = ORCA_DATA_DIR / "plugins-data"
_CACHE_STATE: Dict = {"sig": None, "by_hash": {}}

_SPAN_TAG_RE = re.compile(r"</?(?:span|sub)(?:\s+[^>]*)?>", re.IGNORECASE)
_FENCE_RE = re.compile(
    r"(^|\r?\n)([ \t]{0,3}(`{3,}|~{3,})[^\n]*\r?\n[\s\S]*?(?:\r?\n[ \t]{0,3}\3[ \t]*(?=\r?\n|$)|$))"
)
_PROTECT_RE = re.compile(
    r"\[[^\]\n]*\]\([^)\n]+\)"
    r"|`[^`\n]+`"
    r"|\bhttps?://[^\s)\]}]+"
    r"|\\\\?\ufffd"
    r"|\\u[0-9a-f]{4}"
    r"|[A-Za-z]:\\[^\s`\"'()\[\]{}<>,;，。；：、]+"
    r"|(?:(?<=^)|(?<=[\s(\[{\"':：]))(?:[\w.@-]+(?:[\\/][\w.@-]+)+\.[A-Za-z0-9]+)"
    r"|\b(?!(?:e\.g|i\.e|etc\.al)\b)[A-Za-z_][\w-]*(?:\.[A-Za-z_][\w-]*)+\b"
    r"|\[\[\d+\]\]",
    re.IGNORECASE,
)
_BASE36_CHARS = "0123456789abcdefghijklmnopqrstuvwxyz"


def _extract_injected_markdown(payload: bytes) -> str:
    """Recursively walk protobuf length-delimited fields to extract user_markdown."""
    def walk(buf: bytes, depth: int = 0) -> str:
        if depth > 6 or not buf:
            return ""
        try:
            fields = parse_proto_fields(buf)
        except Exception:
            return ""
        for _fn, wt, val in fields:
            if wt != 2:
                continue
            b = bytes(val)
            try:
                s = b.decode("utf-8")
                if _MARKER_TEXT in s and s.lstrip().startswith("---"):
                    return s
            except UnicodeDecodeError:
                pass
            sub = walk(b, depth + 1)
            if sub:
                return sub
        return ""

    return walk(payload)


def _clean_injected_markdown(md: str) -> str:
    lines = md.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    out: List[str] = []
    skipped_header = False
    for raw in lines:
        s = raw.strip()
        if not out and not skipped_header and s == "---":
            continue
        if _MARKER_TEXT in s and not skipped_header and (s.startswith(">") or s.startswith("**")):
            skipped_header = True
            continue
        # Strip leading blockquote markers
        cleaned = re.sub(r"^\s*>\s?", "", raw)
        cleaned = _SPAN_TAG_RE.sub("", cleaned)
        cleaned = cleaned.strip()
        if not cleaned and not out:
            continue
        out.append(cleaned)
    text = "\n".join(out)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text


def load_hook_injected_zh_thinking(agy_db: str | Path) -> Dict[int, str]:
    """Read-only extraction of cot-zh-fast hook injected Chinese thinking blocks (step_type=101)."""
    result: Dict[int, str] = {}
    if not agy_db:
        return result
    p = Path(agy_db)
    if not p.exists():
        return result
    uri = "file:" + str(p).replace("\\", "/") + "?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=10.0)
    except Exception:
        return result
    try:
        for idx, payload in conn.execute("SELECT idx, step_payload FROM steps WHERE step_type = 101 ORDER BY idx"):
            if not payload or _MARKER_BYTES not in payload:
                continue
            md = _extract_injected_markdown(bytes(payload))
            if not md:
                continue
            cleaned = _clean_injected_markdown(md)
            if cleaned:
                result[int(idx)] = cleaned
    except Exception:
        return result
    finally:
        conn.close()
    return result


def js_fnv1a_base36(val: str) -> str:
    """Exact replica of orca-cot-zh-fast/lib/translator.mjs hash() over UTF-16 code units."""
    u16 = val.encode("utf-16-le")
    h = 2166136261
    for i in range(0, len(u16), 2):
        code = u16[i] | (u16[i + 1] << 8)
        h ^= code
        h = (h * 16777619) & 0xFFFFFFFF
    if h == 0:
        return "0"
    digits: List[str] = []
    while h:
        digits.append(_BASE36_CHARS[h % 36])
        h //= 36
    return "".join(reversed(digits))


def _find_cot_cache_files() -> List[Path]:
    if not _PLUGINS_DATA_DIR.is_dir():
        return []
    try:
        return sorted(_PLUGINS_DATA_DIR.glob("*cot-zh-fast*/storage.json"))
    except OSError:
        return []


def _load_cot_cache_map() -> Dict[str, str]:
    files = _find_cot_cache_files()
    if not files:
        return {}
    sig_parts: List[Tuple[str, int, int]] = []
    for p in files:
        try:
            st = p.stat()
            sig_parts.append((str(p), st.st_mtime_ns, st.st_size))
        except OSError:
            continue
    sig = tuple(sig_parts)
    if not sig:
        return {}
    if _CACHE_STATE["sig"] == sig:
        return _CACHE_STATE["by_hash"]
    by_hash: Dict[str, str] = {}
    for p in files:
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            tc = data.get("translation-cache") or {}
            for k, v in tc.items():
                if not isinstance(k, str) or not isinstance(v, str):
                    continue
                parts = k.split(":")
                if len(parts) == 3 and parts[0] == "tr":
                    by_hash[parts[2]] = v
        except Exception:
            continue
    _CACHE_STATE["sig"] = sig
    _CACHE_STATE["by_hash"] = by_hash
    return by_hash


def _protect_text(text: str) -> Tuple[str, List[str]]:
    values: List[str] = []

    def repl(m: re.Match) -> str:
        tok = f"[[{len(values)}]]"
        values.append(m.group(0))
        return tok

    return _PROTECT_RE.sub(repl, text), values


def _restore_text(text: str, values: List[str]) -> str:
    return re.sub(
        r"\[\[(\d+)\]\]",
        lambda m: values[int(m.group(1))] if int(m.group(1)) < len(values) else m.group(0),
        text,
    )


def _split_fenced_segments(text: str) -> List[Tuple[str, str]]:
    segs: List[Tuple[str, str]] = []
    cursor = 0
    for m in _FENCE_RE.finditer(text):
        lead = m.group(1)
        block_start = m.start() + len(lead)
        if block_start > cursor:
            segs.append(("prose", text[cursor:block_start]))
        segs.append(("code", m.group(2)))
        cursor = m.end()
    if cursor < len(text):
        segs.append(("prose", text[cursor:]))
    return segs


def _safe_split_point(window: str, rest: str, max_chars: int) -> int:
    para = window.rfind("\n\n")
    end = para + 2 if para > int(max_chars * 0.25) else -1
    if end < 0:
        line = window.rfind("\n")
        if line > int(max_chars * 0.2):
            end = line + 1
    if end < 0:
        spaces = list(re.finditer(r"\s+", window))
        end = spaces[-1].end() if spaces else max_chars
    token_start = window.rfind("[[", 0, end)
    if token_start >= 0:
        tm = re.match(r"^\[\[\d+\]\]", rest[token_start:])
        if tm and token_start + tm.end() > end:
            end = token_start or tm.end()
    return max(1, end)


def _split_for_translation(text: str, max_chars: int = 2500) -> List[str]:
    chunks: List[str] = []
    rest = text
    while len(rest) > max_chars:
        window = rest[:max_chars]
        end = _safe_split_point(window, rest, max_chars)
        chunks.append(rest[:end])
        rest = rest[end:]
    if rest:
        chunks.append(rest)
    return chunks


def lookup_cot_cache_zh(think_text: str) -> str:
    """Read-only lookup in local cot-zh-fast plugin translation caches. Returns '' on miss."""
    source = (think_text or "").strip()
    if not source:
        return ""
    by_hash = _load_cot_cache_map()
    if not by_hash:
        return ""

    # 1. Fast whole-text lookup (raw or protected)
    h_raw = js_fnv1a_base36(source)
    if h_raw in by_hash:
        return by_hash[h_raw].strip()
    p_full, p_vals = _protect_text(source)
    h_prot = js_fnv1a_base36(p_full.strip())
    if h_prot in by_hash:
        return _restore_text(by_hash[h_prot], p_vals).strip()

    # 2. Exact segmented lookup matching orca-cot-zh-fast/lib/translator.mjs
    segs = _split_fenced_segments(source)
    out_segs: List[str] = []
    hit_any = False
    for stype, stext in segs:
        if stype == "code":
            out_segs.append(stext)
            continue
        prot_text, vals = _protect_text(stext)
        chunks = _split_for_translation(prot_text, max_chars=2500)
        out_chunks: List[str] = []
        for chunk in chunks:
            body = chunk.strip()
            if not body or not re.search(r"[A-Za-z]", re.sub(r"\[\[\d+\]\]", "", body)):
                out_chunks.append(chunk)
                continue
            start = chunk.find(body)
            hv = js_fnv1a_base36(body)
            zh = by_hash.get(hv)
            if zh is None:
                return ""
            hit_any = True
            out_chunks.append(chunk[:start] + zh + chunk[start + len(body) :])
        out_segs.append(_restore_text("".join(out_chunks), vals))
    if not hit_any:
        return ""
    return "".join(out_segs).strip()
