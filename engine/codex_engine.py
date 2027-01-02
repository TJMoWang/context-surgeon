"""Local Codex thread inspection, branching, and in-place revert via official App Server stdio RPC.

Never modifies Codex rollout JSONL or SQLite files directly.
Re-check turn boundaries before changes and verify the retained history afterwards.
"""

from __future__ import annotations

import datetime
import json
import os
import queue
import re
import shutil
import subprocess
import threading
import time
import uuid
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional

from .config import CREATE_NO_WINDOW, JOBS_DIR
from .thinking_zh import lookup_cot_cache_zh
from .turns import _clip_spans, _find_safety_matches, analyze_safety

_CODEX_LIST_CACHE: Dict = {"ts": None, "items": [], "generation": 0}
_CACHE_LOCK = threading.Lock()
_REFRESH_LOCK = threading.Lock()
_CODEX_CACHE_TTL_SEC = 8.0
_BACKUP_CACHE_TTL_SEC = 24.0
_WRITE_EPOCH = JOBS_DIR / ".codex.epoch"
_RPC_TIMEOUT_SEC = 90.0
_TOOL_ITEM_TYPES = frozenset({"commandExecution", "mcpToolCall", "fileChange", "subAgentActivity", "imageView"})
_ERROR_SAFETY_RE = re.compile(r"content[_ ]?filter|safety|moderation|policy|refusal|cyber|violation|blocked", re.I)


class CodexCutError(Exception):
    def __init__(self, message: str, code: str = "codex_error") -> None:
        super().__init__(message)
        self.code = code


class CodexThreadInUse(CodexCutError):
    """Raised only when Codex refuses thread/resume because an active writer holds the thread."""

    def __init__(self, message: str) -> None:
        super().__init__(message, code="thread_in_use")


def find_codex_on_path() -> Optional[str]:
    """Check explicit and PATH installs without spawning a package lookup."""
    env_exe = os.environ.get("CONTEXT_SURGEON_CODEX_EXE", "").strip()
    if env_exe and Path(env_exe).is_file():
        # The child runs in the home directory, not necessarily the lookup cwd.
        return str(Path(env_exe).absolute())

    if os.name != "nt":
        return shutil.which("codex")

    candidate = shutil.which("codex.exe") or shutil.which("codex")
    if candidate and Path(candidate).is_absolute() and Path(candidate).parent != Path.cwd():
        return candidate
    return None


def find_codex_exe() -> Optional[str]:
    candidate = find_codex_on_path()
    if candidate or os.name != "nt":
        return candidate

    if not os.environ.get("SystemRoot"):
        return None
    ps = Path(os.environ["SystemRoot"]) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    if not ps.is_file():
        return None
    try:
        lookup = subprocess.run(
            [
                str(ps),
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                "[Console]::OutputEncoding=[Text.Encoding]::UTF8; "
                "(Get-AppxPackage -Name OpenAI.Codex | Select-Object -First 1).InstallLocation",
            ],
            capture_output=True,
            timeout=12,
            creationflags=CREATE_NO_WINDOW,
        )
        folder = Path(lookup.stdout.decode("utf-8-sig", errors="replace").strip())
        bundled = folder / "app" / "resources" / "codex.exe"
        if folder.is_absolute() and bundled.is_file():
            return str(bundled)
    except Exception:
        return None
    return None


CODEX_PROCESS_FILTER = "$_.Name -ieq 'Codex.exe' -and $_.CommandLine -notmatch 'crashpad-handler'"


def find_codex_processes() -> List[Dict]:
    if os.name != "nt":
        return []
    if not os.environ.get("SystemRoot"):
        return []
    ps = Path(os.environ["SystemRoot"]) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    cmd = [
        str(ps),
        "-NoProfile",
        "-NonInteractive",
        "-Command",
        (
            f"Get-CimInstance Win32_Process | Where-Object {{ {CODEX_PROCESS_FILTER} }} | "
            "Select-Object ProcessId, Name, CommandLine | ConvertTo-Json -Compress"
        ),
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=CREATE_NO_WINDOW,
            timeout=8,
        )
        txt = (proc.stdout or "").strip()
        if not txt:
            return []
        data = json.loads(txt)
        if isinstance(data, dict):
            data = [data]
        return [
            {
                "pid": int(p.get("ProcessId", 0)),
                "name": str(p.get("Name", "")),
                "cmd_preview": str(p.get("CommandLine", "") or "")[:160],
            }
            for p in data
            if p.get("ProcessId")
        ]
    except Exception:
        return []


def _validate_uuid(value: str) -> str:
    s = str(value or "").strip()
    try:
        if str(uuid.UUID(s)) == s:
            return s
    except ValueError:
        pass
    raise CodexCutError("Codex 会话编号无效，请重新选择。", code="invalid_thread_id")


def _rpc_error(method: str, error: Dict) -> CodexCutError:
    detail = str(error.get("message", ""))[:350]
    why = (detail + str(error.get("data", {}))).lower()
    if method == "thread/resume" and any(s in why for s in ("active writer", "already locked", "writer lock")):
        return CodexThreadInUse("原会话仍被 Codex 占用，尚未截断。")
    if "providermismatch" in why or "model provider" in why:
        return CodexCutError("原会话与当前模型提供商不匹配。可改用「从这里开分支」，或切回原提供商再试。", code="provider_mismatch")
    if "unknown method" in why or error.get("code") == -32601:
        return CodexCutError(f"当前 Codex 不支持 {method}，请检查 Codex 版本。", code="unsupported_method")
    return CodexCutError(f"Codex 没有完成 {method}。\n{detail}")


class _CodexServer:
    """Private stdio client. Never accepts unsolicited approvals or tool calls from server."""

    def __init__(self) -> None:
        exe = find_codex_exe()
        if not exe:
            raise CodexCutError("未找到本机 Codex 可执行程序。请先安装 Codex 或设置 CONTEXT_SURGEON_CODEX_EXE。", code="codex_not_found")
        env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("CODEX_THREAD_ID", "CODEX_SESSION_ID", "CODEX_TOOL_CALL_ID")
        }
        self.proc = subprocess.Popen(
            [
                exe,
                "app-server",
                "--stdio",
                "-c",
                "analytics.enabled=false",
                "-c",
                "check_for_update_on_startup=false",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            creationflags=CREATE_NO_WINDOW if os.name == "nt" else 0,
            cwd=Path.home(),
            env=env,
        )
        self.replies: queue.Queue = queue.Queue()
        self.seq = 0
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()

    def _read(self) -> None:
        try:
            assert self.proc.stdout is not None
            with self.proc.stdout as stream:
                for line in stream:
                    msg = json.loads(line)
                    if not isinstance(msg, dict):
                        raise ValueError("invalid RPC frame")
                    if "id" in msg:
                        self.replies.put(msg)
        except (ValueError, RecursionError):
            self.replies.put(CodexCutError("Codex 返回了无效的 RPC 消息。", code="protocol_error"))
        except OSError:
            pass
        finally:
            self.replies.put(None)

    def send(self, obj: Dict) -> None:
        assert self.proc.stdin is not None
        try:
            self.proc.stdin.write(json.dumps(obj, ensure_ascii=False).encode("utf-8") + b"\n")
            self.proc.stdin.flush()
        except (OSError, ValueError) as exc:
            raise CodexCutError("Codex 服务连接已断开，请刷新后核对结果。", code="server_exited") from exc

    def call(self, method: str, **params) -> Dict:
        self.seq += 1
        self.send({"id": self.seq, "method": method, "params": params})
        deadline = time.monotonic() + _RPC_TIMEOUT_SEC
        while True:
            try:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise queue.Empty
                msg = self.replies.get(timeout=remaining)
            except queue.Empty:
                raise CodexCutError(f"{method} 等待超时，请刷新会话核对结果，避免重复操作。", code="timeout") from None
            if isinstance(msg, CodexCutError):
                raise msg
            if msg is None:
                raise CodexCutError("Codex 服务已退出，请刷新列表核对结果。", code="server_exited")
            if "method" in msg:
                self.send({"id": msg["id"], "error": {"code": -32601, "message": "Unsupported request"}})
            elif type(msg["id"]) is int and msg["id"] == self.seq:
                if isinstance(msg.get("error"), dict):
                    raise _rpc_error(method, msg["error"])
                if "error" in msg or "result" not in msg or (
                    method != "thread/name/set" and not isinstance(msg["result"], dict)
                ):
                    raise CodexCutError(f"Codex 返回的 {method} 响应格式不完整。", code="protocol_error")
                return msg["result"]

    def close(self) -> None:
        try:
            if self.proc.stdin:
                self.proc.stdin.close()
        except OSError:
            pass
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            try:
                self.proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass
        # Only the reader closes stdout: another thread can block indefinitely on
        # its I/O lock if a descendant inherited the pipe.
        self.reader.join(timeout=2)


@contextmanager
def _connect():
    server = _CodexServer()
    try:
        server.call(
            "initialize",
            clientInfo={"name": "context_surgeon", "version": "0.1.0-preview.5"},
            capabilities={"experimentalApi": True},
        )
        server.send({"method": "initialized"})
        yield server
    finally:
        server.close()


def _pages(server, method: str, **params):
    seen = set()
    p = dict(params)
    while True:
        page = server.call(method, **p)
        if not isinstance(page, dict) or not isinstance(page.get("data"), list):
            raise CodexCutError(f"Codex 返回的 {method} 分页缺少有效数据。", code="protocol_error")
        for item in page["data"]:
            if not isinstance(item, dict):
                raise CodexCutError(f"Codex 返回的 {method} 列表项无效。", code="protocol_error")
            yield item
        cursor = page.get("nextCursor")
        if cursor is None or cursor == "":
            return
        if not isinstance(cursor, str) or cursor in seen:
            raise CodexCutError("Codex 返回了无效或重复的分页位置，请刷新。", code="protocol_error")
        seen.add(cursor)
        p["cursor"] = cursor


def _threads(server, tid: Optional[str] = None, *, archived: bool = False):
    opts: Dict = {
        "modelProviders": [],
        "currentAccountOnly": True,
        "archived": archived,
        "useStateDbOnly": True,
        "sortKey": "recency_at",
        "sortDirection": "desc",
        "limit": 100,
    }
    if tid:
        opts["includedThreadIds"] = [_validate_uuid(tid)]
    for raw in _pages(server, "thread/list", **opts):
        if (
            raw.get("ephemeral")
            or raw.get("parentThreadId")
            or raw.get("attachedToThreadId")
            or raw.get("threadSource") == "subagent"
        ):
            continue
        if tid and raw.get("id") != tid:
            continue
        yield {
            "id": _validate_uuid(raw["id"]),
            "name": raw.get("name") or raw.get("preview") or "未命名会话",
            "updatedAt": raw.get("recencyAt") or raw.get("updatedAt") or 0,
            "createdAt": raw.get("createdAt") or 0,
            "cwd": raw.get("cwd") or "",
            "model": raw.get("model") or "",
            "modelProvider": raw.get("modelProvider") or "",
            "forkedFromId": raw.get("forkedFromId") or "",
            "historyMode": raw.get("historyMode") or "",
            "status": raw.get("status") or {},
            "path": raw.get("path") or "",
            "cliVersion": raw.get("cliVersion") or "",
            "reasoningEffort": raw.get("reasoningEffort") or "",
            "archived": archived,
        }


def _to_ms(ts) -> int:
    try:
        v = float(ts or 0)
        if v <= 0:
            return 0
        return int(v) if v >= 1e12 else int(v * 1000)
    except Exception:
        return 0


def _fmt_ms(ms: int) -> str:
    if not ms:
        return ""
    try:
        return datetime.datetime.fromtimestamp(ms / 1000.0).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return ""


def _thread_to_session(row: Dict) -> Dict:
    tid = row["id"]
    ms = _to_ms(row.get("updatedAt"))
    title = str(row.get("name") or tid[:8]).strip()
    cwd = str(row.get("cwd") or "")
    model = str(row.get("model") or "")
    prov = str(row.get("modelProvider") or "")
    paths = {
        "source": "codex",
        "key": f"codex:{tid}",
        "conv_id": tid,
        "title": title,
        "workspace": cwd,
        "model": model,
        "model_provider": prov,
    }
    return {
        "key": f"codex:{tid}",
        "source": "codex",
        "title": title,
        "conv_id": tid,
        "orca_session_id": "",
        "orca_epoch": "",
        "orca_item_count": 0,
        "orca_last_seq": 0,
        "slot_hash": "",
        "step_count": 0,
        "max_step_idx": -1,
        "db_size": 0,
        "model": model,
        "model_provider": prov,
        "last_modified_ms": ms,
        "last_modified": _fmt_ms(ms),
        "workspace": cwd,
        "has_transcript": True,
        "is_live": False,
        "paths": paths,
    }


def _publish_write_epoch() -> bytes:
    _WRITE_EPOCH.parent.mkdir(parents=True, exist_ok=True)
    token = uuid.uuid4().bytes
    tmp = _WRITE_EPOCH.with_suffix(f".{token.hex()}.tmp")
    marker = tmp.open("xb")
    try:
        with marker:
            marker.write(token)
        try:
            tmp.replace(_WRITE_EPOCH)
        except PermissionError:
            # Windows can refuse replacement while a peer has the marker open.
            time.sleep(0.01)
            tmp.replace(_WRITE_EPOCH)
    finally:
        tmp.unlink(missing_ok=True)
    return token


def _cache_generation(*, wrote: bool = False) -> int:
    """Called under _CACHE_LOCK. Share invalidations with CLI/detached writers.

    A fresh token distinguishes even two writes with identical file timestamps.
    The marker contains no thread data. A failed notification cannot roll back
    the RPC, so always invalidate locally without masking the actual result.
    """
    cache = _CODEX_LIST_CACHE
    try:
        if wrote:
            token = _publish_write_epoch()
        else:
            with _WRITE_EPOCH.open("rb") as src:
                token = src.read(16)
    except OSError:
        token = None
    if wrote or token != cache.get("epoch"):
        generation = cache["generation"] + 1
        cache.clear()
        cache.update(ts=None, items=[], generation=generation, epoch=token)
    return cache["generation"]


def _write_rpc(server, method: str, **params):
    """Invalidate even on timeout: Codex may have committed before the pipe closed."""
    try:
        return server.call(method, **params)
    finally:
        with _CACHE_LOCK:
            _cache_generation(wrote=True)


def _copy_session(item: Dict) -> Dict:
    return {**item, "paths": item["paths"].copy()}


def _cache_fresh() -> bool:
    ts = _CODEX_LIST_CACHE["ts"]
    return ts is not None and time.monotonic() - ts < _CODEX_CACHE_TTL_SEC


def _scan_threads(server, *, archived: bool = False) -> tuple[List[Dict], Dict]:
    """Build the branch index while paging, before session conversion drops forkedFromId."""
    sessions = []
    branches = {}
    for row in _threads(server, archived=archived):
        if not archived:
            sessions.append(_thread_to_session(row))
        parent = row.get("forkedFromId")
        if isinstance(parent, str) and parent:
            branches.setdefault(parent, {}).setdefault(row["id"], row)
    return sessions, branches


def list_codex_sessions(force_refresh: bool = False) -> List[Dict]:
    # Serialize only list refreshes. A mutation or targeted lookup never waits on
    # a long list RPC, and an older refresh cannot repopulate a cleared cache.
    requested = time.monotonic()
    with _REFRESH_LOCK:
        with _CACHE_LOCK:
            generation = _cache_generation()
            if _cache_fresh() and (not force_refresh or _CODEX_LIST_CACHE["ts"] > requested):
                return [_copy_session(s) for s in _CODEX_LIST_CACHE["items"]]
        try:
            with _connect() as server:
                items, branches = _scan_threads(server)
        except (OSError, CodexCutError, KeyError, TypeError, ValueError) as exc:
            if isinstance(exc, CodexCutError) and exc.code == "codex_not_found":
                return []
            with _CACHE_LOCK:
                _cache_generation()
                return [_copy_session(s) for s in _CODEX_LIST_CACHE["items"]]
        with _CACHE_LOCK:
            if generation == _cache_generation():
                _CODEX_LIST_CACHE.update(ts=time.monotonic(), items=items, branches=branches)
        return [_copy_session(s) for s in items]


def find_codex_session(tid: str) -> Optional[Dict]:
    try:
        clean_id = _validate_uuid(tid)
    except CodexCutError:
        return None
    with _CACHE_LOCK:
        _cache_generation()
        if _cache_fresh():
            for s in _CODEX_LIST_CACHE["items"]:
                if s["conv_id"] == clean_id:
                    return _copy_session(s)
    try:
        with _connect() as server:
            row = next(_threads(server, clean_id), None)
            return _thread_to_session(row) if row else None
    except Exception:
        return None


def _message_text(item: Dict) -> str:
    parts: List[str] = []
    for c in item.get("content") or []:
        if not isinstance(c, dict):
            raise CodexCutError("Codex 消息块格式无效，无法核实轮次内容。", code="protocol_error")
        ctype = c.get("type")
        if ctype == "text":
            parts.append(str(c.get("text", "")))
        elif ctype == "refusal":
            parts.append(str(c.get("refusal") or "〔refusal〕"))
        elif ctype in ("image", "localImage"):
            parts.append("〔图片〕")
        else:
            parts.append("〔附件〕")
    return "\n".join(parts).strip()


def _extract_reasoning_text(item: Dict) -> str:
    chunks: List[str] = []
    for field in ("summary", "content"):
        val = item.get(field)
        if isinstance(val, list):
            for el in val:
                if isinstance(el, str) and el.strip():
                    chunks.append(el.strip())
                elif isinstance(el, dict) and str(el.get("text") or "").strip():
                    chunks.append(str(el["text"]).strip())
        elif isinstance(val, str) and val.strip():
            chunks.append(val.strip())
    return "\n\n".join(chunks).strip()


def _iter_turns(server, tid: str, view: str):
    seen = set()
    for t in _pages(
        server,
        "thread/turns/list",
        threadId=tid,
        sortDirection="asc",
        itemsView=view,
        deferImages=True,
        limit=50,
    ):
        turn_id = t.get("id")
        if not isinstance(turn_id, str) or not turn_id.strip() or turn_id in seen:
            raise CodexCutError("历史轮次编号缺失或重复，无法可靠定位。", code="protocol_error")
        seen.add(turn_id)
        items = t.get("items")
        if not isinstance(items, list) or not all(isinstance(it, dict) for it in items):
            raise CodexCutError("Codex 轮次内容不完整，无法可靠定位。", code="protocol_error")
        yield t


def _summary_turns(server, tid: str) -> List[Dict]:
    result: List[Dict] = []
    for t in _iter_turns(server, tid, "summary"):
        items = t["items"]
        users = [_message_text(x) for x in items if x.get("type") == "userMessage"]
        assistant = [str(x.get("text") or "") for x in items if x.get("type") == "agentMessage" and x.get("text")]
        result.append({
            "id": t["id"],
            "status": t.get("status"),
            "startedAt": t.get("startedAt"),
            "user": "\n".join(users),
            "assistant": assistant[-1] if assistant else "",
        })
    return result


def _render_turns(raw_turns: Iterable[Dict]) -> tuple[List[Dict], int]:
    """Consume one page at a time, retaining only text previews and detection results."""
    turns_out: List[Dict] = []
    compactions = 0
    for idx, t in enumerate(raw_turns, 1):
        items = t.get("items") or []
        user_parts: List[str] = []
        assistant_parts: List[str] = []
        reason_parts: List[str] = []
        struct_signals: List[str] = []
        tool_cnt = 0
        turn_compactions = 0

        for it in items:
            it_type = str(it.get("type") or "")
            if it_type == "userMessage":
                txt = _message_text(it)
                if txt:
                    user_parts.append(txt)
            elif it_type == "agentMessage":
                if it.get("moderation"):
                    struct_signals.append(f"官方风控 moderation 标记：{str(it['moderation'])[:120]}")
                for blk in it.get("content") or []:
                    if isinstance(blk, dict) and blk.get("type") == "refusal":
                        struct_signals.append("API refusal 内容块")
                txt = str(it.get("text") or "")
                if txt:
                    assistant_parts.append(txt)
            elif it_type == "refusal":
                struct_signals.append(f"API refusal 项：{str(it.get('text') or it.get('refusal') or '')[:120]}")
            elif it_type == "reasoning":
                rt = _extract_reasoning_text(it)
                if rt:
                    reason_parts.append(rt)
            elif it_type == "contextCompaction":
                turn_compactions += 1
                compactions += 1
            elif it_type in _TOOL_ITEM_TYPES:
                tool_cnt += 1

        turn_err = t.get("error")
        if turn_err:
            err_txt = json.dumps(turn_err, ensure_ascii=False) if isinstance(turn_err, dict) else str(turn_err)
            if _ERROR_SAFETY_RE.search(err_txt):
                struct_signals.append(f"turn.error 含风控拦截：{err_txt[:140]}")

        user_text = "\n".join(user_parts).strip()
        assistant_text = (assistant_parts[-1] if assistant_parts else "").strip()
        full_thinking = "\n\n".join(reason_parts).strip()
        safety = analyze_safety(assistant_text, full_thinking, structured_signals=struct_signals)

        zh_text = ""
        zh_src = ""
        if full_thinking:
            cached = lookup_cot_cache_zh(full_thinking)
            if cached:
                zh_text = cached[:2000].strip()
                zh_src = "cot-zh-fast"

        started_ms = _to_ms(t.get("startedAt"))
        turns_out.append({
            "turn_index": idx,
            "turn_id": str(t.get("id") or ""),
            "status": str(t.get("status") or ""),
            "user_step_idx": idx,
            "last_step_idx": idx,
            "created_at": _fmt_ms(started_ms),
            "created_at_raw": t.get("startedAt"),
            "user_text": user_text[:1200],
            "user_text_preview": user_text[:180].replace("\n", " "),
            "assistant_text": assistant_text[:2500],
            "assistant_text_preview": assistant_text[:220].replace("\n", " "),
            "thinking_preview": full_thinking[:600],
            "thinking_zh": zh_text,
            "thinking_zh_source": zh_src,
            "thinking_zh_highlight_spans": _clip_spans(_find_safety_matches(zh_text), 2000) if zh_text else [],
            "tool_count": tool_cnt,
            "compaction_count": turn_compactions,
            "step_count": 1,
            "has_assistant": bool(assistant_text),
            "safety_suspect": safety["safety_suspect"],
            "safety_severity": safety["safety_severity"],
            "safety_reason": safety["safety_reason"],
            "safety_snippets": safety["safety_snippets"],
            "assistant_highlight_spans": safety["assistant_highlight_spans"],
            "thinking_highlight_spans": safety["thinking_highlight_spans"],
            "safety_hit_count": safety["safety_hit_count"],
        })

    return turns_out, compactions


def get_codex_detail(
    tid: str, *, include_health: bool = False, orca_links: Optional[List[Dict]] = None,
) -> Dict:
    clean_id = _validate_uuid(tid)
    snapshots: List[Dict] = []
    with _connect() as server:
        info = next(_threads(server, clean_id), None)
        if not info:
            raise CodexCutError("当前账号未找到这条本地 Codex 会话，可能已归档或移除。", code="not_found")
        view_mode = "full"
        try:
            turns_out, compactions = _render_turns(_iter_turns(server, clean_id, view_mode))
        except CodexCutError as exc:
            # Only fall back for versions rejecting the full view. A timed-out or
            # malformed stream must not be mistaken for a usable partial history.
            if exc.code not in ("codex_error", "unsupported_method"):
                raise
            view_mode = "summary"
            turns_out, compactions = _render_turns(_iter_turns(server, clean_id, view_mode))
        if include_health:
            snapshots = _read_backups(server, clean_id)
            health = _read_health(server, info, turns_out, len(snapshots), orca_links)
            health["stats"]["codex"]["compactions"] = compactions

    session = _thread_to_session(info)
    session["step_count"] = len(turns_out)
    session["max_step_idx"] = len(turns_out)
    return {
        "session": session,
        "timeline": {
            "source_used": f"codex-app-server:{view_mode}",
            "total_steps_loaded": len(turns_out),
            "duplicate_step_indices": [],
            "duplicate_count": 0,
            "turns": turns_out,
        },
        "health": health if include_health else {
            "ok": True,
            "issues": [],
            "stats": {
                "codex": {
                    "turns": len(turns_out),
                    "model": session["model"],
                    "provider": session["model_provider"],
                    "compactions": compactions,
                    "view_mode": view_mode,
                }
            },
            "can_auto_clean_zombies": False,
        },
        "snapshots": snapshots,
    }


def _brief(text: str, limit: int = 120) -> str:
    s = " ".join((text or "").split())
    return s if len(s) <= limit else s[: limit - 1] + "…"


def preview_codex_action(tid: str, keep_turns: int, mode: str = "revert") -> Dict:
    clean_id = _validate_uuid(tid)
    if mode not in ("revert", "fork"):
        raise CodexCutError(f"不支持的模式：{mode}", code="invalid_mode")
    with _connect() as server:
        info = next(_threads(server, clean_id), None)
        if not info:
            raise CodexCutError("未找到这条本地 Codex 会话，可能已归档或移除。", code="not_found")
        turns = _summary_turns(server, clean_id)
    total = len(turns)
    if type(keep_turns) is not int or not 1 <= keep_turns <= total:
        raise CodexCutError("请选择有效的保留轮次。", code="invalid_keep_turns")
    if mode == "revert" and keep_turns == total:
        raise CodexCutError("选中的已是最后一轮，没有后续内容可截断。", code="nothing_to_cut")
    if any(t["status"] not in ("completed", "failed", "interrupted") for t in turns):
        raise CodexCutError("仍有轮次未结束，请等任务完成后刷新。", code="turn_active")
    boundary = turns[keep_turns - 1]
    if boundary["status"] != "completed":
        raise CodexCutError("请把红线放在已完成的轮次后。", code="boundary_incomplete")

    first_removed = turns[keep_turns] if keep_turns < total else {}
    return {
        "dry_run": True,
        "source": "codex",
        "mode": mode,
        "conv_id": clean_id,
        "total_turns": total,
        "keep_turns": keep_turns,
        "delete_turns": total - keep_turns,
        "before_turn_id": first_removed.get("id", ""),
        "boundary_user_preview": _brief(boundary.get("user", ""), 100),
        "boundary_assistant_preview": _brief(boundary.get("assistant", "") or boundary.get("user", ""), 140),
        "first_removed_preview": _brief(first_removed.get("user", "") or first_removed.get("assistant", ""), 140) if first_removed else "",
        "expected_turn_ids": [t["id"] for t in turns],
    }


def _match(observed: List[Dict], expected: List[Dict]) -> None:
    if observed != expected:
        raise CodexCutError("会话内容或轮次已经变化，请刷新后重新确认红线。", code="state_changed")


def _fork(server, tid: str, expected: List[Dict], title: str) -> str:
    fork = _write_rpc(
        server,
        "thread/fork",
        threadId=tid,
        lastTurnId=expected[-1]["id"],
        deferGoalContinuation=True,
        excludeTurns=True,
        ephemeral=False,
    )["thread"]
    other = _validate_uuid(fork["id"])
    if other == tid or fork.get("ephemeral") or fork.get("forkedFromId") != tid:
        raise CodexCutError("无法核实分支来源，已停止。")
    try:
        _match(_summary_turns(server, other), expected)
        _write_rpc(server, "thread/name/set", threadId=other, name=title)
    except Exception as exc:
        raise CodexCutError(f"分支 {other} 已创建，核对或命名失败。未要求截断原会话。\n{exc}") from exc
    return other


def _restore_selected(server, tid: str, expected_cwd: str, expected_provider: str) -> None:
    archived = next(_threads(server, tid, archived=True), None)
    if not archived:
        raise CodexCutError("尚未找到已归档的目标会话，未执行截断。请先在 Codex 侧栏归档该会话一次再重试。", code="not_archived")
    if expected_cwd and (archived["cwd"], archived["modelProvider"]) != (expected_cwd, expected_provider):
        raise CodexCutError("会话工作目录或提供商发生了变化，已停止。", code="state_changed")
    restored = _write_rpc(server, "thread/unarchive", threadId=tid)["thread"]
    if restored["id"] != tid:
        raise CodexCutError("未能核对取消归档的会话编号，已停止。")


def execute_codex_action(
    tid: str,
    keep_turns: int,
    mode: str = "revert",
    *,
    make_backup: bool = False,
    restore_archived: bool = False,
    expected_turn_ids: Optional[List[str]] = None,
    connect_fn: Optional[Callable] = None,
) -> Dict:
    """Execute verified Codex fork or in-place revert via official App Server RPC."""
    clean_id = _validate_uuid(tid)
    if mode not in ("fork", "revert"):
        raise CodexCutError(f"不支持的模式：{mode}", code="invalid_mode")

    ctx_mgr = connect_fn if connect_fn is not None else _connect
    stamp = time.strftime("%m%d-%H%M%S")
    backup_id = ""
    with ctx_mgr() as server:
        if restore_archived:
            if mode != "revert":
                raise CodexCutError("仅原地截断支持归档接管。")
            archived_hint = next(_threads(server, clean_id, archived=True), None)
            if not archived_hint:
                raise CodexCutError("尚未找到已归档的目标会话，未执行截断。", code="not_archived")
            _restore_selected(server, clean_id, archived_hint["cwd"], archived_hint["modelProvider"])

        live = next(_threads(server, clean_id), None)
        if not live:
            raise CodexCutError("当前账号未找到这条本地会话，可能已归档或移除。", code="not_found")
        turns = _summary_turns(server, clean_id)
        if expected_turn_ids is not None and [t["id"] for t in turns] != list(expected_turn_ids):
            raise CodexCutError("会话轮次已发生变化，请刷新后重新确认红线。", code="state_changed")

        if type(keep_turns) is not int or not 1 <= keep_turns <= len(turns):
            raise CodexCutError("请选择要保留的最后一轮。", code="invalid_keep_turns")
        if mode == "revert" and keep_turns == len(turns):
            raise CodexCutError("选中的已是最后一轮，没有后续内容。", code="nothing_to_cut")
        if any(t["status"] not in ("completed", "failed", "interrupted") for t in turns):
            raise CodexCutError("仍有轮次未结束，请等任务完成后刷新。", code="turn_active")
        prefix = turns[:keep_turns]
        if prefix[-1]["status"] != "completed":
            raise CodexCutError("请把红线放在已完成的轮次后。", code="boundary_incomplete")

        label = " ".join(live["name"].split())[:52]
        if (server.call("thread/goal/get", threadId=clean_id).get("goal") or {}).get("status") == "active":
            raise CodexCutError("这条会话仍有进行中的目标，请先暂停目标后再试。", code="goal_active")

        if mode == "fork":
            new_id = _fork(server, clean_id, prefix, f"{label} · 分支 {stamp}")
            return {
                "ok": True,
                "id": new_id,
                "backup_id": "",
                "message": f"已开分支，保留前 {keep_turns} 轮。原会话完整保留。",
            }

        # Acquire writer lease before making backup or reverting
        meta = server.call("thread/read", threadId=clean_id, includeTurns=False)["thread"]
        if meta["id"] != clean_id or meta.get("historyMode") != "paginated" or meta.get("ephemeral"):
            raise CodexCutError("这条会话不支持原地截断，请改用「从这里开分支」。", code="revert_unsupported")
        opts: Dict = {"threadId": clean_id, "excludeTurns": True}
        if live["modelProvider"]:
            opts["modelProvider"] = live["modelProvider"]
        resumed = server.call("thread/resume", **opts)["thread"]
        if resumed["id"] != clean_id or resumed.get("status", {}).get("type") != "idle":
            raise CodexCutError("会话未处于空闲状态，已停止。", code="not_idle")
        if (server.call("thread/goal/get", threadId=clean_id).get("goal") or {}).get("status") == "active":
            raise CodexCutError("取得写入权限时目标已启动，请先暂停目标后再试。", code="goal_active")

        _match(_summary_turns(server, clean_id), turns)
        if make_backup:
            backup_id = _fork(server, clean_id, turns, f"截断前备份 · {stamp} · {label}")
        try:
            if backup_id:
                _match(_summary_turns(server, clean_id), turns)
            reply = _write_rpc(server, "thread/revert", threadId=clean_id, beforeTurnId=turns[keep_turns]["id"])
            if reply["thread"]["id"] != clean_id:
                raise CodexCutError("返回的会话编号不匹配。")
            _match(_summary_turns(server, clean_id), prefix)
            if backup_id:
                _match(_summary_turns(server, backup_id), turns)
        except Exception as exc:
            hint = f"已建备份「截断前备份 · {stamp}」\n{backup_id}" if backup_id else "没有创建备份。"
            raise CodexCutError(f"请先核对原会话的结尾。{hint}\n{exc}") from exc

    hint = f"完整记录在「截断前备份 · {stamp}」。" if backup_id else "没有新建分支或备份会话。"
    return {
        "ok": True,
        "id": clean_id,
        "backup_id": backup_id,
        "message": f"原会话保留前 {keep_turns} 轮，截去 {len(turns) - keep_turns} 轮。{hint}",
    }


def list_codex_backups(
    tid: str, connect_fn: Optional[Callable] = None, *, force_refresh: bool = False,
) -> List[Dict]:
    """List Codex backup/fork branches whose forkedFromId matches tid (active + archived)."""
    clean_id = _validate_uuid(tid)
    if connect_fn is not None:
        with connect_fn() as server:
            return _read_backups(server, clean_id, cache=False)
    return _read_backups(None, clean_id, force_refresh=force_refresh)


def _branch_indexes(server, force_refresh: bool) -> tuple[Dict, Dict]:
    """Share active scans with list_codex_sessions and coalesce concurrent detail reads."""
    requested = time.monotonic()
    with _REFRESH_LOCK:
        for _attempt in range(2):  # Retry once if a write raced a long multi-page scan.
            with _CACHE_LOCK:
                generation = _cache_generation()
                state = _CODEX_LIST_CACHE
                cutoff = requested if force_refresh else time.monotonic() - _BACKUP_CACHE_TTL_SEC
                live = state.get("branches") if state["ts"] is not None and state["ts"] > cutoff else None
                archived = state.get("archived") if state.get("archive_ts", -1) > cutoff else None
                if live is not None and archived is not None:
                    return live, archived

            # Never hold _CACHE_LOCK across RPCs or publish an incomplete scan.
            update = {}
            with (_connect() if server is None else nullcontext(server)) as rpc:
                if live is None:
                    items, live = _scan_threads(rpc)
                    update.update(ts=time.monotonic(), items=items, branches=live)
                if archived is None:
                    _, archived = _scan_threads(rpc, archived=True)
                    update.update(archive_ts=time.monotonic(), archived=archived)
            with _CACHE_LOCK:
                if generation == _cache_generation():
                    state.update(update)
                    return live, archived
    raise CodexCutError("读取备份期间会话已变化，请刷新。", code="state_changed")


def _read_backups(server, clean_id: str, *, force_refresh: bool = False, cache: bool = True) -> List[Dict]:
    if cache:
        indexes = _branch_indexes(server, force_refresh)
    else:
        # An explicitly supplied transport may belong to a different account.
        indexes = (_scan_threads(server)[1], _scan_threads(server, archived=True)[1])
    found: Dict[str, Dict] = {}
    for index in indexes:
        for bid, row in index.get(clean_id, {}).items():
            if bid in found:
                continue
            updated_ms = _to_ms(row.get("updatedAt"))
            created_ms = _to_ms(row.get("createdAt")) or updated_ms
            found[bid] = {
                "kind": "codex_branch",
                "id": bid,
                "conv_id": bid,
                "title": str(row.get("name") or bid[:8]).strip(),
                "created_at": _fmt_ms(created_ms),
                "updated_at": _fmt_ms(updated_ms),
                "updated_ms": updated_ms,
                "archived": bool(row.get("archived")),
                "model": str(row.get("model") or ""),
                "label": "Codex 备份分支" + ("（已归档）" if row.get("archived") else ""),
                "source": "codex",
                "file_count": 0,
                "total_size": 0,
            }
    items = list(found.values())
    items.sort(key=lambda x: x.get("updated_ms", 0), reverse=True)
    return items


def create_codex_backup(
    tid: str,
    label: str = "manual",
    connect_fn: Optional[Callable] = None,
) -> Dict:
    """Create a complete Codex backup branch via official thread/fork RPC."""
    clean_id = _validate_uuid(tid)
    ctx_mgr = connect_fn if connect_fn is not None else _connect
    stamp = time.strftime("%m%d-%H%M%S")
    clean_label = " ".join(str(label or "manual").split())[:32] or "manual"
    with ctx_mgr() as server:
        live = next(_threads(server, clean_id), None)
        if not live:
            raise CodexCutError("当前账号未找到这条本地 Codex 会话，可能已归档或移除。", code="not_found")
        turns = _summary_turns(server, clean_id)
        if not turns:
            raise CodexCutError("会话暂无轮次，无需创建备份分支。", code="empty_thread")
        if any(t["status"] not in ("completed", "failed", "interrupted") for t in turns):
            raise CodexCutError("仍有轮次未结束，请等任务完成后再存备份分支。", code="turn_active")
        base_name = " ".join(str(live["name"] or clean_id[:8]).split())[:42]
        title = f"备份 · {clean_label} · {stamp} · {base_name}"
        new_id = _fork(server, clean_id, turns, title)
    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    return {
        "ok": True,
        "kind": "codex_branch",
        "id": new_id,
        "conv_id": new_id,
        "title": title,
        "label": clean_label,
        "turn_count": len(turns),
        "created_at": now_str,
        "source": "codex",
    }


def check_codex_health(
    tid: str,
    orca_links: Optional[List[Dict]] = None,
    connect_fn: Optional[Callable] = None,
) -> Dict:
    """Read-only health inspection for a local Codex thread."""
    clean_id = _validate_uuid(tid)
    ctx_mgr = connect_fn if connect_fn is not None else _connect
    with ctx_mgr() as server:
        info = next(_threads(server, clean_id), None)
        if not info:
            return {
                "ok": False,
                "issues": [{"level": "error", "code": "not_found", "message": "当前账号未找到这条本地 Codex 会话"}],
                "stats": {},
                "can_auto_clean_zombies": False,
            }
        turns = [{"status": t.get("status")} for t in _iter_turns(server, clean_id, "summary")]
        backups = _read_backups(server, clean_id, cache=connect_fn is None)
        return _read_health(server, info, turns, len(backups), orca_links)


def _read_health(
    server, info: Dict, turns: List[Dict], backup_count: int, orca_links: Optional[List[Dict]],
) -> Dict:
    issues: List[Dict] = []
    clean_id = info["id"]
    meta = server.call("thread/read", threadId=clean_id, includeTurns=False)["thread"]
    if meta.get("id") != clean_id:
        raise CodexCutError("Codex 返回的体检会话编号不匹配。", code="protocol_error")
    goal_obj = server.call("thread/goal/get", threadId=clean_id).get("goal") or {}
    history_mode = str(meta.get("historyMode") or info.get("historyMode") or "")
    ephemeral = bool(meta.get("ephemeral"))
    status_obj = meta.get("status") or info.get("status") or {}
    status_type = str(status_obj.get("type") if isinstance(status_obj, dict) else status_obj or "")
    goal_status = str(goal_obj.get("status") or "")
    failed_turns = [i for i, t in enumerate(turns, 1) if t.get("status") == "failed"]
    interrupted_turns = [i for i, t in enumerate(turns, 1) if t.get("status") == "interrupted"]
    rollout_path = str(meta.get("path") or info.get("path") or "")
    rollout_exists = False
    rollout_size = 0
    if rollout_path:
        rp = Path(rollout_path)
        try:
            if rp.is_file():
                rollout_size = rp.stat().st_size
                rollout_exists = True
        except (OSError, ValueError):
            # An archive or rename can race with this optional metadata lookup.
            pass

    if history_mode != "paginated":
        issues.append({
            "level": "warning",
            "code": "revert_unsupported",
            "message": f"historyMode={history_mode or 'unknown'}，不支持原地截断，可改用「开分支」",
        })
    if ephemeral:
        issues.append({
            "level": "warning",
            "code": "ephemeral_thread",
            "message": "这是一条临时会话（ephemeral），不支持原地截断",
        })
    if goal_status == "active":
        issues.append({
            "level": "warning",
            "code": "goal_active",
            "message": "该会话仍有进行中的目标（goal），截断前需先暂停目标",
        })
    if failed_turns:
        issues.append({
            "level": "warning",
            "code": "failed_turns",
            "message": f"包含 {len(failed_turns)} 个失败轮次（#{failed_turns[:8]}）",
        })
    if interrupted_turns:
        issues.append({
            "level": "warning",
            "code": "interrupted_turns",
            "message": f"包含 {len(interrupted_turns)} 个中断轮次（#{interrupted_turns[:8]}）",
        })
    if orca_links:
        link_desc = "、".join(f"{x.get('orca_session_id', '')[:8]}({x.get('orca_item_count', 0)}项)" for x in orca_links[:3])
        issues.append({
            "level": "info",
            "code": "orca_linked",
            "message": f"已关联 Orca 会话：{link_desc}。如需同步裁切 Orca 聊天流，请切到「Orca · Codex」同步视图并勾选「同步 Orca 聊天流」。",
        })

    return {
        "ok": not any(it.get("level") in ("warning", "error") for it in issues),
        "issues": issues,
        "stats": {
            "codex": {
                "thread_id": clean_id,
                "turns": len(turns),
                "model": info.get("model", ""),
                "provider": info.get("modelProvider", ""),
                "history_mode": history_mode,
                "ephemeral": ephemeral,
                "status": status_type,
                "goal_status": goal_status or "none",
                "failed_turns": failed_turns[:20],
                "interrupted_turns": interrupted_turns[:20],
                "rollout_path": rollout_path,
                "rollout_exists": rollout_exists,
                "rollout_size": rollout_size,
                "backups_count": backup_count,
                "orca_links": orca_links or [],
            }
        },
        "can_auto_clean_zombies": False,
    }


def open_codex_thread(tid: str) -> Dict:
    clean_id = _validate_uuid(tid)
    uri = f"codex://threads/{clean_id}"
    if os.name == "nt":
        os.startfile(uri)  # type: ignore[attr-defined]
    else:
        opener = "open" if os.uname().sysname == "Darwin" else "xdg-open"
        subprocess.Popen([opener, uri], close_fds=True)
    return {"ok": True, "uri": uri}
