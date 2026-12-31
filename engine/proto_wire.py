"""Pure-stdlib Protobuf wire-format helpers for Antigravity databases and .pb indices."""

from __future__ import annotations

from typing import Dict, List, Optional, Tuple

Field = Tuple[int, int, object]


def encode_varint(val: int) -> bytes:
    if val < 0:
        val &= (1 << 64) - 1
    out = bytearray()
    while True:
        b = val & 0x7F
        val >>= 7
        if val:
            out.append(b | 0x80)
        else:
            out.append(b)
            break
    return bytes(out)


def decode_varint(buf: bytes, pos: int) -> Tuple[int, int]:
    val = 0
    shift = 0
    n = len(buf)
    while pos < n:
        b = buf[pos]
        pos += 1
        val |= (b & 0x7F) << shift
        if not (b & 0x80):
            return val, pos
        shift += 7
        if shift > 70:
            raise ValueError("Varint too long")
    raise ValueError("Truncated varint")


def decode_packed_varints(buf: bytes) -> List[int]:
    pos = 0
    out: List[int] = []
    n = len(buf)
    while pos < n:
        v, pos = decode_varint(buf, pos)
        out.append(v)
    return out


def parse_proto_fields(buf: bytes) -> List[Field]:
    pos = 0
    fields: List[Field] = []
    n = len(buf)
    while pos < n:
        tag, pos = decode_varint(buf, pos)
        fn = tag >> 3
        wt = tag & 7
        if fn == 0:
            raise ValueError("Invalid protobuf field number 0")
        if wt == 0:
            v, pos = decode_varint(buf, pos)
            fields.append((fn, wt, v))
        elif wt == 1:
            if pos + 8 > n:
                raise ValueError("Truncated fixed64")
            fields.append((fn, wt, buf[pos : pos + 8]))
            pos += 8
        elif wt == 2:
            ln, pos = decode_varint(buf, pos)
            if pos + ln > n:
                raise ValueError("Truncated length-delimited field")
            fields.append((fn, wt, buf[pos : pos + ln]))
            pos += ln
        elif wt == 5:
            if pos + 4 > n:
                raise ValueError("Truncated fixed32")
            fields.append((fn, wt, buf[pos : pos + 4]))
            pos += 4
        else:
            raise ValueError(f"Unsupported wire type {wt}")
    return fields


def serialize_proto_fields(fields: List[Field]) -> bytes:
    out = bytearray()
    for fn, wt, v in fields:
        out.extend(encode_varint((fn << 3) | wt))
        if wt == 0:
            out.extend(encode_varint(int(v)))
        elif wt == 2:
            b = bytes(v)
            out.extend(encode_varint(len(b)))
            out.extend(b)
        else:
            out.extend(bytes(v))
    return bytes(out)


def make_timestamp_proto(sec: int, nanos: int) -> bytes:
    parts: List[Field] = [(1, 0, int(sec))]
    if nanos:
        parts.append((2, 0, int(nanos)))
    return serialize_proto_fields(parts)


def parse_timestamp_proto(buf: bytes) -> Tuple[int, int]:
    sec = 0
    nanos = 0
    for fn, wt, v in parse_proto_fields(buf):
        if fn == 1 and wt == 0:
            sec = int(v)
        elif fn == 2 and wt == 0:
            nanos = int(v)
    return sec, nanos


def extract_step_timestamp(meta_blob: Optional[bytes]) -> Tuple[int, int]:
    """Extract (sec, nanos) from steps.metadata field 1."""
    if not meta_blob:
        return (0, 0)
    try:
        for fn, wt, v in parse_proto_fields(meta_blob):
            if fn == 1 and wt == 2:
                return parse_timestamp_proto(bytes(v))
    except Exception:
        pass
    return (0, 0)


def parse_gen_metadata_steps(data: bytes) -> Tuple[List[int], Optional[int]]:
    """Return (referenced_step_indices, last_step_index) from a gen_metadata blob."""
    step_indices: List[int] = []
    last_step_index: Optional[int] = None
    try:
        for fn, wt, v in parse_proto_fields(data):
            if fn == 2 and wt == 2:
                try:
                    step_indices.extend(decode_packed_varints(bytes(v)))
                except Exception:
                    pass
            elif fn == 2 and wt == 0:
                step_indices.append(int(v))
            elif fn == 1 and wt == 2:
                try:
                    for sfn, swt, sv in parse_proto_fields(bytes(v)):
                        if sfn == 20 and swt == 2:
                            kv = parse_proto_fields(bytes(sv))
                            if (
                                len(kv) >= 2
                                and kv[0][0] == 1
                                and kv[0][1] == 2
                                and bytes(kv[0][2]) == b"last_step_index"
                                and kv[1][0] == 2
                                and kv[1][1] == 2
                            ):
                                raw_s = bytes(kv[1][2]).decode("utf-8", "replace")
                                if raw_s.lstrip("-").isdigit():
                                    last_step_index = int(raw_s)
                except Exception:
                    pass
    except Exception:
        pass
    return step_indices, last_step_index


def parse_executor_metadata_step(data: bytes) -> Tuple[Optional[int], Optional[str]]:
    """Return (step_ref, exec_id) from an executor_metadata blob."""
    step_ref: Optional[int] = None
    exec_id: Optional[str] = None
    try:
        for fn, wt, v in parse_proto_fields(data):
            if fn == 3 and wt == 0:
                step_ref = int(v)
            elif fn == 9 and wt == 2:
                exec_id = bytes(v).decode("utf-8", "replace")
    except Exception:
        pass
    return step_ref, exec_id


def patch_raw_summary_blob(
    blob: bytes,
    step_count: int,
    last_user_step_idx: int,
    mod_sec: int,
    mod_nanos: int,
    user_sec: int,
    user_nanos: int,
) -> bytes:
    """Patch Antigravity summary protobuf preserving all unknown fields."""
    fields = parse_proto_fields(blob)
    patched: List[Field] = []
    seen_f2 = seen_f3 = seen_f10 = seen_f16 = False

    for fn, wt, v in fields:
        if fn == 2 and wt == 0:
            patched.append((fn, wt, int(step_count)))
            seen_f2 = True
        elif fn == 3 and wt == 2:
            patched.append((fn, wt, make_timestamp_proto(mod_sec, mod_nanos)))
            seen_f3 = True
        elif fn == 10 and wt == 2 and last_user_step_idx >= 0 and user_sec > 0:
            patched.append((fn, wt, make_timestamp_proto(user_sec, user_nanos)))
            seen_f10 = True
        elif fn == 16 and wt == 0:
            patched.append((fn, wt, max(0, int(last_user_step_idx)) if last_user_step_idx >= 0 else 0))
            seen_f16 = True
        else:
            patched.append((fn, wt, v))

    if not seen_f2:
        patched.append((2, 0, int(step_count)))
    if not seen_f3 and mod_sec > 0:
        patched.append((3, 2, make_timestamp_proto(mod_sec, mod_nanos)))
    if not seen_f10 and last_user_step_idx >= 0 and user_sec > 0:
        patched.append((10, 2, make_timestamp_proto(user_sec, user_nanos)))
    if not seen_f16 and last_user_step_idx >= 0:
        patched.append((16, 0, int(last_user_step_idx)))

    res = serialize_proto_fields(patched)
    # Round-trip verification
    verify_fields = parse_proto_fields(res)
    scalars = {fn: int(v) for fn, wt, v in verify_fields if wt == 0}
    assert scalars.get(2) == int(step_count), f"raw_summary step_count mismatch: {scalars.get(2)}"
    if last_user_step_idx >= 0:
        assert scalars.get(16) == int(last_user_step_idx), f"raw_summary field 16 mismatch: {scalars.get(16)}"
    return res


def patch_agyhub_summaries_pb(
    pb_bytes: bytes,
    conv_id: str,
    step_count: int,
    last_user_step_idx: int,
    mod_sec: int,
    mod_nanos: int,
    user_sec: int,
    user_nanos: int,
) -> Tuple[bytes, bool]:
    """Patch one conversation entry inside agyhub_summaries_proto.pb, preserving all others."""
    top_fields = parse_proto_fields(pb_bytes)
    new_top: List[Field] = []
    updated = False

    for fn, wt, v in top_fields:
        if fn == 1 and wt == 2:
            entry_fields = parse_proto_fields(bytes(v))
            entry_cid = None
            for efn, ewt, ev in entry_fields:
                if efn == 1 and ewt == 2:
                    entry_cid = bytes(ev).decode("utf-8", "replace")
                    break
            if entry_cid == conv_id:
                new_entry: List[Field] = []
                for efn, ewt, ev in entry_fields:
                    if efn == 2 and ewt == 2:
                        new_raw = patch_raw_summary_blob(
                            bytes(ev),
                            step_count=step_count,
                            last_user_step_idx=last_user_step_idx,
                            mod_sec=mod_sec,
                            mod_nanos=mod_nanos,
                            user_sec=user_sec,
                            user_nanos=user_nanos,
                        )
                        new_entry.append((efn, ewt, new_raw))
                        updated = True
                    else:
                        new_entry.append((efn, ewt, ev))
                new_top.append((fn, wt, serialize_proto_fields(new_entry)))
            else:
                new_top.append((fn, wt, v))
        else:
            new_top.append((fn, wt, v))

    return serialize_proto_fields(new_top), updated


def patch_chapter_titles_pb(pb_bytes: bytes, keep_max_step: int) -> Tuple[Optional[bytes], int, int]:
    """Filter chapter_titles/<conv_id>.pb keeping only chapters with end_step <= keep_max_step.

    Returns (new_bytes_or_None_if_empty, kept_count, removed_count).
    """
    top_fields = parse_proto_fields(pb_bytes)
    kept_fields: List[Field] = []
    kept = 0
    removed = 0

    for fn, wt, v in top_fields:
        if fn == 1 and wt == 2:
            ch_fields = parse_proto_fields(bytes(v))
            end_step = 0
            for cfn, cwt, cv in ch_fields:
                if cfn == 2 and cwt == 0:
                    end_step = int(cv)
            if end_step <= keep_max_step:
                kept_fields.append((fn, wt, v))
                kept += 1
            else:
                removed += 1
        else:
            kept_fields.append((fn, wt, v))

    if kept == 0 and removed > 0:
        return None, 0, removed
    return serialize_proto_fields(kept_fields), kept, removed


def extract_printable_texts_from_proto(buf: Optional[bytes], max_len: int = 800) -> List[str]:
    """Best-effort UTF-8 text extractor for fallback preview directly from steps.step_payload."""
    if not buf:
        return []
    found: List[str] = []

    def walk(b: bytes, depth: int = 0) -> None:
        if depth > 5 or len(found) >= 12:
            return
        try:
            fields = parse_proto_fields(b)
        except Exception:
            return
        for _fn, wt, v in fields:
            if wt != 2:
                continue
            chunk = bytes(v)
            if not chunk:
                continue
            try:
                s = chunk.decode("utf-8")
                if len(s) >= 2 and sum(1 for c in s if c.isprintable() or c in "\r\n\t") / len(s) > 0.92:
                    # Skip pure UUID/hex/short ascii keys if we already have prose
                    if len(s.strip()) >= 2:
                        found.append(s.strip()[:max_len])
                    continue
            except Exception:
                pass
            walk(chunk, depth + 1)

    walk(buf, 0)
    return found
