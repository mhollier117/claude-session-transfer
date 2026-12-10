from __future__ import annotations

import json
from pathlib import Path

import pytest

from session_transfer.env import Env, encode_folder_name

_ISOLATED_VARS = ("CLAUDE_CODE_SESSION_ID", "CLAUDE_CONFIG_DIR", "ST_KEEP_STAGING")


@pytest.fixture(autouse=True)
def _isolate_environment(monkeypatch):
    """Ruling R6: no test inherits session/config variables from the real machine."""
    for name in _ISOLATED_VARS:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def machine(tmp_path):
    """Factory: machine(name) -> Env rooted in tmp_path/<name>/ (never the real ~/.claude)."""

    def make(name: str) -> Env:
        root = tmp_path / name
        home = root / "Users" / name
        claude = home / ".claude"
        for sub in ("projects", "file-history", "todos", "tasks", "plans", "paste-cache"):
            (claude / sub).mkdir(parents=True, exist_ok=True)
        return Env(
            claude_dir=claude,
            home=home,
            staging_root=root / "staging",
            username=name,
            computer=name.upper(),
        )

    return make


def default_records(launch: Path, sid: str) -> list[dict]:
    """Realistic Claude Code records. cwd is on the conversation records only, as in real data."""
    L = str(launch)
    ts = "2026-12-10T10:00:00.000Z"
    return [
        {"type": "user", "uuid": "u-1", "parentUuid": None, "sessionId": sid, "cwd": L,
         "promptId": "p-1", "timestamp": ts, "message": {"role": "user", "content": "please read a.py"}},
        {"type": "assistant", "uuid": "u-2", "parentUuid": "u-1", "sessionId": sid, "cwd": L,
         "message": {"role": "assistant", "content": [
             {"type": "thinking", "thinking": f"I should open {L}\\a.py", "signature": "SIG-abc=="},
             {"type": "text", "text": "Reading the file."},
             {"type": "tool_use", "id": "toolu_1", "name": "Read", "input": {"file_path": f"{L}\\a.py"}},
         ]}},
        {"type": "user", "uuid": "u-3", "parentUuid": "u-2", "sessionId": sid, "cwd": L,
         "promptId": "p-1", "timestamp": ts,
         "message": {"role": "user", "content": [
             {"type": "tool_result", "tool_use_id": "toolu_1", "content": f"read {L}\\a.py"}]},
         "toolUseResult": {"type": "text", "file": {"filePath": f"{L}\\a.py"}}},
        {"type": "file-history-snapshot", "messageId": "u-1",
         "snapshot": {"messageId": "u-1", "trackedFileBackups": {
             f"{L}\\a.py": {"backupFileName": "0123456789abcdef@v1", "version": 1,
                              "backupTime": ts, "realParentDir": L}}, "timestamp": ts},
         "isSnapshotUpdate": False},
        {"type": "session-owner", "accountUuid": "acc-1", "organizationUuid": "org-1", "sessionId": sid},
        {"type": "bridge-session", "sessionId": sid, "bridgeSessionId": "cse_x"},
        {"type": "api-request-shape", "sessionId": sid, "shapeHash": "h1",
         "shape": {"system": [], "tools": []}},
        {"type": "custom-title", "customTitle": "My session", "sessionId": sid},
        {"type": "last-prompt", "leafUuid": "u-3", "sessionId": sid},
    ]


def make_session(env: Env, launch: Path, sid: str, records: list[dict] | None = None) -> Path:
    """Write a transcript under env.claude_dir/projects/<encoded launch>/<sid>.jsonl; return its path."""
    recs = default_records(launch, sid) if records is None else records
    folder = env.claude_dir / "projects" / encode_folder_name(str(launch))
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{sid}.jsonl"
    with open(path, "wb") as f:
        for r in recs:
            f.write(json.dumps(r, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n")
    return path
