"""Record transform and streaming JSONL rewrite (spec 6.4).

Claude Code transcripts are JSONL, sometimes over 1.5 GB. On import every path string is
rewritten from the old machine's folders to the new ones. Claude's signed or server-verified
blocks are never touched, machine-bound record types are dropped, and a line that does not
change is written as its original bytes.
"""

from __future__ import annotations

import json
import os
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .pathmap import PathMap

DROP_TYPES: frozenset[str] = frozenset(
    {
        "api-request",
        "api-request-shape",
        "api-request-blob",
        "session-owner",
        "bridge-session",
        "dev-mods",
        "history-suppression",
    }
)

SKIP_BLOCK_TYPES: frozenset[str] = frozenset(
    {
        "thinking",
        "redacted_thinking",
        "image",
        "document",
        "server_tool_use",
        "mcp_tool_use",
        "mcp_tool_result",
        "advisor_tool_result",
    }
)

_MAX_ERRORS = 50


class KeyCollisionError(ValueError):
    """Two different keys of one dict map to the same new key."""


def is_skipped_block(d: dict) -> bool:
    t = d.get("type")
    if isinstance(t, str):
        if t in SKIP_BLOCK_TYPES:
            return True
        if t.endswith("_tool_result") and t != "tool_result":
            return True
    return "encrypted_content" in d


def transform_value(value: Any, pm: PathMap) -> Any:
    if isinstance(value, str):
        return pm.map_text(value)
    if isinstance(value, list):
        return [transform_value(v, pm) for v in value]
    if isinstance(value, dict):
        if is_skipped_block(value):
            return value
        out: dict[str, Any] = {}
        for k, v in value.items():
            nk = pm.map_text(k) if isinstance(k, str) else k
            if nk in out:
                raise KeyCollisionError(f"keys collide after mapping: {nk!r}")
            out[nk] = v if k == "signature" else transform_value(v, pm)
        return out
    return value


def transform_record(obj: Any, pm: PathMap, new_sid: str | None) -> Any:
    if new_sid is not None and isinstance(obj, dict) and "sessionId" in obj:
        obj = dict(obj)
        obj["sessionId"] = new_sid
    return transform_value(obj, pm)


def dumps_compact(obj: Any) -> bytes:
    try:
        text = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
        return text.encode("utf-8") + b"\n"
    except UnicodeEncodeError:  # lone surrogate
        return json.dumps(obj, ensure_ascii=True, separators=(",", ":")).encode("ascii") + b"\n"


@dataclass
class RewriteStats:
    lines_in: int = 0
    lines_out: int = 0
    changed: int = 0
    dropped: int = 0
    invalid: int = 0


def _drop_regex(drop_types: frozenset[str]) -> re.Pattern[bytes] | None:
    if not drop_types:
        return None
    alts = b"|".join(re.escape(t.encode("utf-8")) for t in sorted(drop_types))
    return re.compile(rb'"type"\s*:\s*"(?:' + alts + rb')"')


def _is_dropped(obj: Any, drop_types: frozenset[str]) -> bool:
    if not isinstance(obj, dict):
        return False
    t = obj.get("type")
    return isinstance(t, str) and t in drop_types


def _parse(raw: bytes) -> tuple[bool, Any]:
    try:
        return True, json.loads(raw)
    except ValueError:  # JSONDecodeError and UnicodeDecodeError
        return False, None


def rewrite_jsonl(
    src: Path,
    dst: Path,
    pm: PathMap,
    *,
    new_sid: str | None = None,
    drop_types: frozenset = DROP_TYPES,
) -> RewriteStats:
    stats = RewriteStats()
    needles = pm.needles()
    drop_re = _drop_regex(drop_types)
    sid_marker = b'"sessionId"' if new_sid is not None else None
    tmp = dst.with_suffix(".tmp")
    try:
        with open(src, "rb") as fin, open(tmp, "wb") as fout:
            for raw in fin:
                stats.lines_in += 1
                # The prefilter is an optimisation only: a line skips parsing when nothing in it
                # could be changed or dropped, which is exactly when parse-and-compare would
                # write the original bytes back.
                # A line that is not shaped like an object (a cut-off write) is always parsed,
                # so that it is counted as invalid.
                if not needles or not any(n in raw.lower() for n in needles):
                    if (
                        raw[:1] == b"{"
                        and raw.rstrip().endswith(b"}")
                        and (sid_marker is None or sid_marker not in raw)
                        and (drop_re is None or not drop_re.search(raw))
                    ):
                        fout.write(raw)
                        stats.lines_out += 1
                        continue
                if not raw.strip():
                    fout.write(raw)
                    stats.lines_out += 1
                    continue
                ok, obj = _parse(raw)
                if not ok:
                    stats.invalid += 1
                    fout.write(raw)
                    stats.lines_out += 1
                    continue
                if _is_dropped(obj, drop_types):
                    stats.dropped += 1
                    continue
                new_obj = transform_record(obj, pm, new_sid)
                if new_obj == obj:
                    fout.write(raw)
                else:
                    fout.write(dumps_compact(new_obj))
                    stats.changed += 1
                stats.lines_out += 1
        os.replace(tmp, dst)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    return stats


def _collect_protected(value: Any, out: list[str]) -> None:
    """Serialise every thinking block and signature value, in document order."""
    if isinstance(value, dict):
        t = value.get("type")
        if isinstance(t, str) and t in ("thinking", "redacted_thinking"):
            out.append(json.dumps(value, sort_keys=True, ensure_ascii=True))
        for k, v in value.items():
            if k == "signature":
                out.append("signature:" + json.dumps(v, ensure_ascii=True))
            else:
                _collect_protected(v, out)
    elif isinstance(value, list):
        for v in value:
            _collect_protected(v, out)


def verify_jsonl(
    src: Path,
    dst: Path,
    pm: PathMap,
    *,
    new_sid: str | None = None,
    drop_types: frozenset = DROP_TYPES,
) -> list[str]:
    """Check an imported transcript against its source. Returns error strings; [] means pass.

    Never raises on a bad line.
    """
    errors: list[str] = []
    more = 0

    def err(msg: str) -> None:
        nonlocal more
        if len(errors) < _MAX_ERRORS:
            errors.append(msg)
        else:
            more += 1

    src_ids: Counter[tuple[str, str]] = Counter()
    dst_ids: Counter[tuple[str, str]] = Counter()
    kept = 0
    dst_count = 0
    try:
        with open(src, "rb") as fs, open(dst, "rb") as fd:
            dst_lines = iter(fd)

            def count_ids(obj: Any, into: Counter) -> None:
                if isinstance(obj, dict):
                    for key in ("uuid", "parentUuid"):
                        v = obj.get(key)
                        if isinstance(v, str):
                            into[(key, v)] += 1

            for n, sraw in enumerate(fs, 1):
                ok, sobj = _parse(sraw) if sraw.strip() else (False, None)
                if ok and _is_dropped(sobj, drop_types):
                    continue
                kept += 1
                draw = next(dst_lines, None)
                if draw is None:
                    continue  # reported by the count check
                dst_count += 1
                if not ok:
                    if draw != sraw:
                        err(f"source line {n}: not JSON, but the output line differs")
                    continue
                dok, dobj = _parse(draw)
                if not dok:
                    err(f"source line {n}: output line is not valid JSON")
                    continue
                count_ids(sobj, src_ids)
                count_ids(dobj, dst_ids)
                try:
                    expected = transform_record(sobj, pm, new_sid)
                except Exception as e:  # noqa: BLE001 - report, never raise
                    err(f"source line {n}: cannot transform ({type(e).__name__}: {e})")
                    continue
                sp: list[str] = []
                dp: list[str] = []
                _collect_protected(sobj, sp)
                _collect_protected(dobj, dp)
                if sp != dp:
                    err(f"source line {n}: thinking block or signature changed")
                if dobj != expected:
                    err(f"source line {n}: output differs from the expected transform")
                if isinstance(sobj, dict) and isinstance(sobj.get("cwd"), str):
                    want = pm.map_text(sobj["cwd"])
                    got = dobj.get("cwd") if isinstance(dobj, dict) else None
                    if got != want:
                        err(f"source line {n}: cwd is {got!r}, expected {want!r}")
            for _ in dst_lines:
                dst_count += 1
    except OSError as e:
        return [f"cannot read files: {e}"]

    if dst_count != kept:
        err(f"line count: output has {dst_count}, expected {kept} (source minus dropped)")
    if src_ids != dst_ids:
        err("uuid/parentUuid multisets differ between source and output")
    if more:
        errors.append(f"... and {more} more errors")
    return errors


def rewrite_text_file(src: Path, dst: Path, pm: PathMap) -> bool:
    """Map paths in a text file. Not valid UTF-8: copy the bytes and return False."""
    data = Path(src).read_bytes()
    try:
        text = data.decode("utf-8")  # strict; a BOM survives as U+FEFF
        out = pm.map_text(text).encode("utf-8")
        mapped = True
    except UnicodeDecodeError:
        out = data
        mapped = False
    tmp = dst.with_suffix(dst.suffix + ".tmp")
    try:
        tmp.write_bytes(out)
        os.replace(tmp, dst)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    return mapped
