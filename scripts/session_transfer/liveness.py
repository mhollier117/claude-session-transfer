"""Answer "is Claude Code session X running right now?" (read-only).

Claude Code registers each running session in ``<claude_dir>/sessions/<pid>.json`` with the
process creation time as a string FILETIME in ``procStart``. A session is live when that pid
exists AND its creation time still equals ``procStart`` (a reused pid has a different start).
"""

from __future__ import annotations

import ctypes
import json
from ctypes import wintypes
from pathlib import Path
from typing import Callable

_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_ERROR_ACCESS_DENIED = 5

# Returned by process_start_filetime when the process exists but its start time cannot be read
# (access denied: other user's or elevated process). Never a real creation time. live_session_ids
# treats it as live, the safe choice: refusing a replace wrongly is cheap, overwriting a running
# transcript is not.
START_UNKNOWN = 0

_kernel32 = None


def _k32():
    global _kernel32
    if _kernel32 is None:
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k.OpenProcess.restype = wintypes.HANDLE
        k.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
        k.GetProcessTimes.restype = wintypes.BOOL
        k.CloseHandle.argtypes = [wintypes.HANDLE]
        k.CloseHandle.restype = wintypes.BOOL
        _kernel32 = k
    return _kernel32


def process_start_filetime(pid: int) -> int | None:
    """Creation time of ``pid`` as a FILETIME int; None if no such process; START_UNKNOWN if it exists
    but cannot be queried."""
    if not isinstance(pid, int) or pid <= 0 or pid > 0xFFFFFFFF:
        return None
    k = _k32()
    handle = k.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        if ctypes.get_last_error() == _ERROR_ACCESS_DENIED:
            return START_UNKNOWN
        return None
    try:
        ft = [wintypes.FILETIME() for _ in range(4)]
        if not k.GetProcessTimes(handle, *[ctypes.byref(f) for f in ft]):
            return START_UNKNOWN
        return (ft[0].dwHighDateTime << 32) | ft[0].dwLowDateTime
    finally:
        k.CloseHandle(handle)


def _registered(claude_dir: Path):
    """Yield (pid, session_id, proc_start or None) for each valid registry file."""
    sessions = Path(claude_dir) / "sessions"
    try:
        files = sorted(sessions.glob("*.json"))
    except OSError:
        return
    for path in files:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        pid, sid = data.get("pid"), data.get("sessionId")
        if isinstance(pid, bool) or not isinstance(pid, int) or not isinstance(sid, str) or not sid:
            continue
        try:
            proc_start = int(data["procStart"])
        except (KeyError, TypeError, ValueError):
            proc_start = None
        yield pid, sid, proc_start


def live_session_ids(
    claude_dir: Path, start_of: Callable[[int], int | None] = process_start_filetime
) -> set[str]:
    live: set[str] = set()
    for pid, sid, proc_start in _registered(claude_dir):
        start = start_of(pid)
        if start is None:
            continue
        if proc_start is None or start == START_UNKNOWN or start == proc_start:
            live.add(sid)
    return live


def is_live(
    claude_dir: Path, sid: str, start_of: Callable[[int], int | None] = process_start_filetime
) -> bool:
    return sid in live_session_ids(claude_dir, start_of)
