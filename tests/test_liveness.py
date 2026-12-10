from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from session_transfer.liveness import (
    START_UNKNOWN,
    is_live,
    live_session_ids,
    process_start_filetime,
)

# Read before any fixture could matter; CLAUDE_PID is not cleared by conftest.
_CLAUDE_PID = os.environ.get("CLAUDE_PID")


def _registry(tmp_path: Path, entries: dict[str, dict | str]) -> Path:
    claude = tmp_path / ".claude"
    sessions = claude / "sessions"
    sessions.mkdir(parents=True)
    for name, content in entries.items():
        text = content if isinstance(content, str) else json.dumps(content)
        (sessions / name).write_text(text, encoding="utf-8")
    return claude


def test_live_matching_start(tmp_path):
    claude = _registry(tmp_path, {
        "100.json": {"pid": 100, "sessionId": "sid-a", "procStart": "5000"},
        "100.abcd.key": {"peerToken": "x"},
    })
    assert live_session_ids(claude, start_of=lambda pid: 5000) == {"sid-a"}
    assert is_live(claude, "sid-a", start_of=lambda pid: 5000)
    assert not is_live(claude, "sid-other", start_of=lambda pid: 5000)


def test_dead_pid(tmp_path):
    claude = _registry(tmp_path, {"100.json": {"pid": 100, "sessionId": "sid-a", "procStart": "5000"}})
    assert live_session_ids(claude, start_of=lambda pid: None) == set()
    assert not is_live(claude, "sid-a", start_of=lambda pid: None)


def test_reused_pid_different_start(tmp_path):
    claude = _registry(tmp_path, {"100.json": {"pid": 100, "sessionId": "sid-a", "procStart": "5000"}})
    assert live_session_ids(claude, start_of=lambda pid: 9999) == set()


def test_missing_procstart_existing_pid_is_live(tmp_path):
    claude = _registry(tmp_path, {"100.json": {"pid": 100, "sessionId": "sid-a"}})
    assert live_session_ids(claude, start_of=lambda pid: 7) == {"sid-a"}
    assert live_session_ids(claude, start_of=lambda pid: None) == set()


def test_unknown_start_is_treated_as_live(tmp_path):
    # Access denied: the process exists but its start cannot be read. Safe choice: live.
    claude = _registry(tmp_path, {"100.json": {"pid": 100, "sessionId": "sid-a", "procStart": "5000"}})
    assert live_session_ids(claude, start_of=lambda pid: START_UNKNOWN) == {"sid-a"}


def test_corrupt_registry_ignored(tmp_path):
    claude = _registry(tmp_path, {
        "1.json": "{not json",
        "2.json": "[1, 2]",
        "3.json": {"pid": 3},
        "4.json": {"sessionId": "sid-nopid"},
        "5.json": {"pid": "abc", "sessionId": "sid-badpid"},
        "6.json": {"pid": 6, "sessionId": "sid-good", "procStart": "42"},
        "7.json": {"pid": 7, "sessionId": "sid-badstart", "procStart": "zzz"},
    })
    (claude / "sessions" / "8.json").write_bytes(b"\xff\xfe\x00bad")
    assert live_session_ids(claude, start_of=lambda pid: 42) == {"sid-good", "sid-badstart"}


def test_no_sessions_dir(tmp_path):
    assert live_session_ids(tmp_path / "nothing", start_of=lambda pid: 1) == set()


def test_own_pid_has_start():
    start = process_start_filetime(os.getpid())
    assert isinstance(start, int) and start > 0


def test_nonexistent_pid_returns_none():
    assert process_start_filetime(0x7FFFFFF1) is None


def test_real_current_process():
    if not _CLAUDE_PID:
        pytest.skip("CLAUDE_PID not set")
    reg = Path(os.environ["USERPROFILE"]) / ".claude" / "sessions" / f"{_CLAUDE_PID}.json"
    if not reg.exists():
        pytest.skip(f"no registry file {reg}")
    proc_start = json.loads(reg.read_text(encoding="utf-8"))["procStart"]
    assert process_start_filetime(int(_CLAUDE_PID)) == int(proc_start)
