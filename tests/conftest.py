from __future__ import annotations

from pathlib import Path

import pytest

from session_transfer.env import Env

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
