from __future__ import annotations

import builtins
import errno
import io
import json
import os
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from session_transfer.env import Env, encode_folder_name

_ISOLATED_VARS = ("CLAUDE_CODE_SESSION_ID", "CLAUDE_CONFIG_DIR", "ST_KEEP_STAGING")


@pytest.fixture(autouse=True)
def _isolate_environment(monkeypatch):
    """Ruling R6: no test inherits session/config variables from the real machine."""
    for name in _ISOLATED_VARS:
        monkeypatch.delenv(name, raising=False)


_MAX_PATH = 260


def _plain_and_long(args: tuple) -> bool:
    """True when the first argument is a path of 260+ characters without the \\\\?\\ prefix."""
    if not args or isinstance(args[0], int):
        return False
    try:
        s = os.fsdecode(os.fspath(args[0]))
    except TypeError:
        return False
    return not s.startswith("\\\\?\\") and len(os.path.abspath(s)) >= _MAX_PATH


@pytest.fixture
def legacy_long_paths(monkeypatch):
    """Factory: calling it makes this process behave like Windows with LongPathsEnabled=0 (the
    default): a plain path of 260+ characters is "not found", while a \\\\?\\ path still works.

    Call it after creating the fixture files (they are written through plain paths). This machine
    has long paths enabled, so without the simulation a missing lp() would go unnoticed.
    """

    def raising(fn):
        def wrapper(*args, **kwargs):
            if _plain_and_long(args):
                raise FileNotFoundError(errno.ENOENT, "path too long (simulated MAX_PATH)", str(args[0]))
            return fn(*args, **kwargs)
        return wrapper

    def false(fn):
        def wrapper(*args, **kwargs):
            return False if _plain_and_long(args) else fn(*args, **kwargs)
        return wrapper

    def activate() -> None:
        monkeypatch.setattr(builtins, "open", raising(builtins.open))
        monkeypatch.setattr(io, "open", raising(io.open))
        for name in ("stat", "lstat", "scandir", "listdir", "mkdir", "makedirs", "replace", "rename",
                     "remove", "unlink", "utime"):
            monkeypatch.setattr(os, name, raising(getattr(os, name)))
        for name in ("isfile", "isdir", "exists", "lexists", "islink", "isjunction"):
            monkeypatch.setattr(os.path, name, false(getattr(os.path, name)))

    return activate


def _remote(s: str) -> bool:
    """A UNC or device path, plain or behind \\\\?\\ (\\\\server\\x, //server/x, \\\\?\\UNC\\..., \\\\.\\pipe\\...)."""
    s = s.replace("/", "\\")
    if s.startswith("\\\\?\\"):
        return not re.match(r"[A-Za-z]:\\", s[4:])
    return s.startswith("\\\\")


_PROBES = {os: ("stat", "lstat", "scandir", "listdir"),
           os.path: ("isdir", "isfile", "exists", "lexists", "realpath", "islink", "isjunction", "samefile")}


@pytest.fixture
def no_touch(monkeypatch):
    """Factory: no_touch(*markers) -> Touches. From then on every filesystem probe (stat, lstat, scandir,
    listdir, isdir, isfile, exists, lexists, realpath, islink, isjunction, samefile, open) and every
    gitops.git call on a UNC or device path, or on a path holding one of the markers (case-insensitive),
    is recorded in .attempts and raises AssertionError instead of running: nothing reaches the network or
    the named folder. .git_cwds lists every git working directory, allowed or not.

    On 3.12+ os.path.exists / isfile / isdir are C fast paths that never call os.stat, so each is spied on.
    """

    def activate(*markers: str) -> SimpleNamespace:
        seen = SimpleNamespace(attempts=[], git_cwds=[])
        folded = [m.casefold() for m in markers]

        def bad(p) -> bool:
            try:
                s = os.fsdecode(os.fspath(p))
            except TypeError:
                return False
            return _remote(s) or any(m in s.casefold() for m in folded)

        def guard(name: str, fn):
            def wrapper(*args, **kwargs):
                if args and bad(args[0]):
                    seen.attempts.append(f"{name}({args[0]!r})")
                    raise AssertionError(f"{name} was called on {args[0]!r}")
                return fn(*args, **kwargs)
            return wrapper

        for module, names in _PROBES.items():
            for name in names:
                monkeypatch.setattr(module, name, guard(name, getattr(module, name)))
        monkeypatch.setattr(builtins, "open", guard("open", builtins.open))
        monkeypatch.setattr(io, "open", guard("io.open", io.open))

        from session_transfer import gitops
        real_git = gitops.git

        def git(*args, cwd, check=True):
            seen.git_cwds.append(str(cwd))
            if bad(cwd):
                seen.attempts.append(f"git{args!r} in {cwd!r}")
                raise AssertionError(f"git ran in {cwd!r}")
            return real_git(*args, cwd=cwd, check=check)

        monkeypatch.setattr(gitops, "git", git)
        return seen

    return activate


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
