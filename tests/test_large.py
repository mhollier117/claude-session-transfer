"""Large-transcript test (Task 14): a synthetic 2 GB transcript is rewritten memory-flat and fast.

Opt-in: set ST_SLOW=1. The transcript is 90% lines without any needle (the last component of an old path),
which the rewrite's byte prefilter copies without parsing; the rest carry old paths in the places real
records do (cwd, tool input and output, a thinking block), and three are 8 MB tool results. The rewrite runs in
a child process (python -I) that reads its own peak working set with GetProcessMemoryInfo: the pytest process's
peak covers its whole life, so it cannot be measured here. Gates: peak working set under 300 MB, rewrite under
120 seconds.

ST_LARGE_EXTRA=1 also measures copy mode (new_sid set: every line holds "sessionId", so the prefilter is
mostly off) and verify_jsonl, and prints the numbers without gating on them.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from session_transfer.jsonl import DROP_TYPES
from session_transfer.pathmap import PathMap

pytestmark = [
    pytest.mark.slow,
    pytest.mark.skipif(os.environ.get("ST_SLOW") != "1", reason="set ST_SLOW=1 to run the 2 GB transcript test"),
]

TARGET_BYTES = 2 * 1024**3
PEAK_LIMIT = 300 * 1024**2
TIME_LIMIT = 120.0
BIG_LINE_BYTES = 8 * 1024**2
BIG_LINES = 3
SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"

SID = "7d0c4a52-91e3-4f6b-8a2d-3c5e9b1f0a74"
NEW_SID = "0b9e8f7a-6d5c-4b3a-9281-7f6e5d4c3b2a"
TS = "2026-12-10T10:00:00.000Z"
OLD_HOME = r"C:\Users\quillon"
OLD_LAUNCH = r"C:\Users\quillon\Work\zephyrine"
NEW_HOME = r"D:\Users\brandt"
NEW_LAUNCH = r"D:\Projects\zephyrine-new"
PAIRS = [(OLD_LAUNCH, NEW_LAUNCH), (OLD_HOME, NEW_HOME)]

_WORDS = ("alpha bravo charlie delta echo foxtrot golf hotel india juliett kilo lima mike november oscar papa "
          "quebec romeo sierra tango uniform victor whiskey xray yankee zulu 0123 4567 89 the quick brown fox "
          "jumps over a lazy dog, then reads ./src/app/main.ts and runs npm test.").split()


def _filler(n: int, seed: int) -> str:
    out: list[str] = []
    size = 0
    i = seed
    while size < n:
        w = _WORDS[(i * 7919) % len(_WORDS)]
        out.append(w)
        size += len(w) + 1
        i += 1
    return " ".join(out)


def _line(obj: dict) -> bytes:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"


def _plain(i: int) -> bytes:
    """A record the prefilter skips: no needle, no escaped ASCII, no folding character, no drop type."""
    if i % 3 == 0:
        return _line({"parentUuid": f"p-{i}", "isSidechain": False, "type": "progress", "uuid": f"g-{i}",
                      "timestamp": TS, "sessionId": SID,
                      "data": {"type": "bash_progress", "output": _filler(600, i), "elapsedTimeSeconds": i % 60}})
    return _line({"parentUuid": f"p-{i}", "isSidechain": False, "type": "assistant", "uuid": f"a-{i}",
                  "timestamp": TS, "sessionId": SID,
                  "message": {"id": f"msg_{i}", "role": "assistant", "model": "claude-test",
                              "content": [{"type": "text", "text": _filler(900, i)}],
                              "usage": {"input_tokens": 12, "output_tokens": 345}}})


def _needle(i: int) -> bytes:
    """A record holding old paths where real ones do; the map changes it (cwd always maps)."""
    f = f"{OLD_LAUNCH}\\src\\module_{i % 97}.py"
    if (i // 10) % 2 == 0:
        return _line({"parentUuid": f"p-{i}", "isSidechain": False, "type": "assistant", "uuid": f"n-{i}",
                      "timestamp": TS, "sessionId": SID, "cwd": OLD_LAUNCH,
                      "message": {"id": f"msg_n{i}", "role": "assistant", "model": "claude-test", "content": [
                          {"type": "thinking", "thinking": f"I should open {f} first. " + _filler(300, i),
                           "signature": "EqQBCkYIBxgCKkB" + "x" * 200},
                          {"type": "text", "text": "Reading it. " + _filler(200, i)},
                          {"type": "tool_use", "id": f"toolu_{i}", "name": "Read", "input": {"file_path": f}}]}})
    return _line({"parentUuid": f"p-{i}", "isSidechain": False, "type": "user", "uuid": f"r-{i}",
                  "timestamp": TS, "sessionId": SID, "cwd": OLD_LAUNCH, "promptId": f"pr-{i}",
                  "message": {"role": "user", "content": [
                      {"type": "tool_result", "tool_use_id": f"toolu_{i - 1}",
                       "content": f"{f}\n" + _filler(400, i) + f"\nconfig: {OLD_HOME}\\.gitconfig"}]},
                  "toolUseResult": {"type": "text", "file": {"filePath": f, "numLines": 40}}})


def _dropped(i: int) -> bytes:
    return _line({"type": "api-request-shape", "sessionId": SID, "shapeHash": f"h{i}",
                  "shape": {"system": [], "tools": []}})


def _big(i: int) -> bytes:
    """An 8 MB tool result (a long listing under the old launch folder): the largest line drives peak memory."""
    row = f"{OLD_LAUNCH}\\node_modules\\pkg-{{n}}\\dist\\index.js  12345 bytes\n"
    rows: list[str] = []
    size = n = 0
    while size < BIG_LINE_BYTES:
        r = row.format(n=n)
        rows.append(r)
        size += len(r) + 4  # each \ and the newline are escaped in JSON
        n += 1
    return _line({"parentUuid": f"p-big-{i}", "isSidechain": False, "type": "user", "uuid": f"big-{i}",
                  "timestamp": TS, "sessionId": SID, "cwd": OLD_LAUNCH,
                  "message": {"role": "user", "content": [
                      {"type": "tool_result", "tool_use_id": f"toolu_big{i}", "content": "".join(rows)}]}})


def _block() -> tuple[bytes, int, int, int]:
    """1000 lines: 900 plain, 99 with old paths, 1 dropped. Returns (bytes, plain, needle, dropped)."""
    lines: list[bytes] = []
    for i in range(1000):
        if i % 10 != 0:
            lines.append(_plain(i))
        elif i == 0:
            lines.append(_dropped(i))
        else:
            lines.append(_needle(i))
    return b"".join(lines), 900, 99, 1


def _passes_prefilter(raw: bytes, needles: list[bytes]) -> bool:
    """The conditions rewrite_jsonl's prefilter checks, for a line this test means it to skip."""
    return (raw.startswith(b"{") and raw.endswith(b"}\n")
            and not any(n in raw.lower() for n in needles)
            and not re.search(rb"\\u00[2-7][0-9a-fA-F]", raw)
            and not any(c in raw for c in (b"\xc4\xb0", b"\xc4\xb1", b"\xc5\xbf", b"\xe2\x84\xaa"))
            and not any(f'"type":"{t}"'.encode() in raw for t in DROP_TYPES))


def make_transcript(path: Path) -> dict:
    """Write about TARGET_BYTES of transcript: the block over and over, with BIG_LINES 8 MB lines spread in."""
    block, plain, needle, dropped = _block()
    big = [_big(i) for i in range(BIG_LINES)]
    blocks = -(-(TARGET_BYTES - sum(map(len, big))) // len(block))
    at = {blocks * (k + 1) // (BIG_LINES + 1): line for k, line in enumerate(big)}
    with open(path, "wb", buffering=16 * 1024**2) as f:
        for i in range(blocks):
            f.write(block)
            if i in at:
                f.write(at[i])
    return {"bytes": path.stat().st_size, "lines": blocks * 1000 + BIG_LINES,
            "plain": blocks * plain, "needle": blocks * needle + BIG_LINES, "dropped": blocks * dropped,
            "largest_line": max(map(len, big)), "block": block}


_CHILD = r"""
import ctypes, json, sys, time
from ctypes import wintypes
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from session_transfer.jsonl import rewrite_jsonl, verify_jsonl
from session_transfer.pathmap import PathMap


class _Counters(ctypes.Structure):
    _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD)] + [(n, ctypes.c_size_t) for n in (
        "PeakWorkingSetSize", "WorkingSetSize", "QuotaPeakPagedPoolUsage", "QuotaPagedPoolUsage",
        "QuotaPeakNonPagedPoolUsage", "QuotaNonPagedPoolUsage", "PagefileUsage", "PeakPagefileUsage")]


def memory():
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    psapi = ctypes.WinDLL("psapi", use_last_error=True)
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(_Counters), wintypes.DWORD]
    psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
    c = _Counters()
    c.cb = ctypes.sizeof(c)
    if not psapi.GetProcessMemoryInfo(kernel32.GetCurrentProcess(), ctypes.byref(c), c.cb):
        raise ctypes.WinError(ctypes.get_last_error())
    return c


mode, src, dst, pairs, new_sid = sys.argv[2:7]
pm = PathMap([tuple(p) for p in json.loads(pairs)])
baseline = memory().PeakWorkingSetSize
t = time.perf_counter()
if mode == "rewrite":
    st = rewrite_jsonl(Path(src), Path(dst), pm, new_sid=new_sid or None)
    out = {"lines_in": st.lines_in, "lines_out": st.lines_out, "changed": st.changed, "dropped": st.dropped,
           "invalid": st.invalid}
else:
    errors = verify_jsonl(Path(src), Path(dst), pm, new_sid=new_sid or None)
    out = {"errors": len(errors), "first_errors": errors[:3]}
out["seconds"] = time.perf_counter() - t
m = memory()
out.update(peak_ws=m.PeakWorkingSetSize, peak_private=m.PeakPagefileUsage, baseline_peak_ws=baseline)
print(json.dumps(out))
"""


def run_child(mode: str, src: Path, dst: Path, new_sid: str | None = None) -> dict:
    r = subprocess.run([sys.executable, "-I", "-c", _CHILD, str(SCRIPTS), mode, str(src), str(dst),
                        json.dumps(PAIRS), new_sid or ""], capture_output=True, text=True, timeout=1800)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout.strip().splitlines()[-1])


def _mb(n: int) -> str:
    return f"{n / 1024**2:.1f} MB"


def test_two_gb_rewrite_is_memory_flat_and_fast(tmp_path):
    pm = PathMap(PAIRS)
    needles = pm.needles()
    assert b"" not in needles  # an empty needle would match every line and turn the prefilter off

    src, dst = tmp_path / "big.jsonl", tmp_path / "big.out.jsonl"
    try:
        made = make_transcript(src)
        block_lines = made.pop("block").splitlines(keepends=True)
        skipped = [raw for raw in block_lines if _passes_prefilter(raw, needles)]
        assert len(skipped) == 900, "the plain lines must pass the prefilter"
        assert made["bytes"] >= TARGET_BYTES
        assert made["plain"] + made["dropped"] >= 0.9 * made["lines"]  # lines without any needle

        r = run_child("rewrite", src, dst)
        print(f"\nlarge rewrite: {_mb(made['bytes'])}, {made['lines']} lines "
              f"({made['plain']} plain, {made['needle']} with old paths, {made['dropped']} dropped), "
              f"largest line {_mb(made['largest_line'])}")
        print(f"  normal mode: {r['seconds']:.1f} s, peak working set {_mb(r['peak_ws'])} "
              f"(baseline {_mb(r['baseline_peak_ws'])}), peak private {_mb(r['peak_private'])}")

        assert (r["lines_in"], r["changed"], r["dropped"], r["invalid"]) == (
            made["lines"], made["needle"], made["dropped"], 0)
        assert r["lines_out"] == made["lines"] - made["dropped"]
        with open(dst, "rb") as f:
            head = [next(f) for _ in range(20)]
        assert any(NEW_LAUNCH.replace("\\", "\\\\").encode() in raw for raw in head)
        assert not any(b'"cwd":"' + OLD_LAUNCH.replace("\\", "\\\\").encode() in raw for raw in head)
        assert r["peak_ws"] < PEAK_LIMIT, f"peak working set {_mb(r['peak_ws'])}"
        assert r["seconds"] < TIME_LIMIT, f"rewrite took {r['seconds']:.1f} s"

        if os.environ.get("ST_LARGE_EXTRA") == "1":  # reported, never gated
            v = run_child("verify", src, dst)
            print(f"  verify (normal): {v['seconds']:.1f} s, peak working set {_mb(v['peak_ws'])}, "
                  f"errors {v['errors']} {v['first_errors']}")
            dst.unlink()
            c = run_child("rewrite", src, dst, NEW_SID)
            print(f"  copy mode: {c['seconds']:.1f} s, peak working set {_mb(c['peak_ws'])}, "
                  f"changed {c['changed']}")
    finally:
        for p in (src, dst):
            try:
                p.unlink()
            except FileNotFoundError:
                pass
