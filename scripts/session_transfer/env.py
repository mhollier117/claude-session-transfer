"""Machine environment, path helpers and Claude Code folder-name encoding."""

from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass
from pathlib import Path

_LONG_PREFIX = "\\\\?\\"
_UNC_PREFIX = "\\\\?\\UNC\\"
_MAX_FOLDER_UNITS = 200


@dataclass(frozen=True)
class Env:
    claude_dir: Path
    home: Path
    staging_root: Path
    username: str
    computer: str


def default_env() -> Env:
    home = Path(os.environ.get("USERPROFILE") or Path.home())
    config = os.environ.get("CLAUDE_CONFIG_DIR")
    claude_dir = Path(config) if config else home / ".claude"
    local = os.environ.get("LOCALAPPDATA") or str(home / "AppData" / "Local")
    return Env(
        claude_dir=claude_dir,
        home=home,
        staging_root=Path(local) / "claude-session-transfer" / "staging",
        username=os.environ.get("USERNAME", ""),
        computer=os.environ.get("COMPUTERNAME", ""),
    )


def _utf16_units(s: str) -> list[int]:
    data = s.encode("utf-16-le", errors="surrogatepass")
    return [int.from_bytes(data[i : i + 2], "little") for i in range(0, len(data), 2)]


def java_hash(s: str) -> int:
    """Java String.hashCode(): signed 32-bit over UTF-16 code units."""
    h = 0
    for unit in _utf16_units(s):
        h = (h * 31 + unit) & 0xFFFFFFFF
    return h - 0x100000000 if h & 0x80000000 else h


def _base36(n: int) -> str:
    digits = "0123456789abcdefghijklmnopqrstuvwxyz"
    if n == 0:
        return "0"
    out = []
    while n:
        n, r = divmod(n, 36)
        out.append(digits[r])
    return "".join(reversed(out))


def encode_folder_name(path: str) -> str:
    """Claude Code's project folder name (JS semantics, per UTF-16 code unit).

    Every unit outside [A-Za-z0-9] becomes '-', so a character above U+FFFF becomes '--'.
    Over 200 units: first 200, then '-', then base36(abs(java_hash(path))).
    """
    units = [
        chr(u) if (48 <= u <= 57 or 65 <= u <= 90 or 97 <= u <= 122) else "-"
        for u in _utf16_units(path)
    ]
    encoded = "".join(units)
    if len(encoded) <= _MAX_FOLDER_UNITS:
        return encoded
    return encoded[:_MAX_FOLDER_UNITS] + "-" + _base36(abs(java_hash(path)))


def _strip_long_prefix(p: str) -> str:
    if p.startswith(_UNC_PREFIX):
        return "\\\\" + p[len(_UNC_PREFIX) :]
    if p.startswith(_LONG_PREFIX):
        return p[len(_LONG_PREFIX) :]
    return p


def canonical_path(path: Path) -> Path:
    """Absolute, resolved path with existing components in their on-disk casing.

    If the tail does not exist yet, the existing prefix is canonicalised and the
    rest is appended unchanged.
    """
    p = Path(os.path.abspath(_strip_long_prefix(str(path))))
    existing = p
    tail: list[str] = []
    while not os.path.lexists(existing):
        parent = existing.parent
        if parent == existing:
            return p
        tail.append(existing.name)
        existing = parent
    resolved = Path(_strip_long_prefix(os.path.realpath(existing)))
    for name in reversed(tail):
        resolved = resolved / name
    return resolved


def lp(path) -> str:
    """Absolute path with the \\\\?\\ prefix (UNC becomes \\\\?\\UNC\\). Idempotent."""
    s = str(path)
    if s.startswith(_LONG_PREFIX):
        return s
    s = os.path.abspath(s)
    if s.startswith("\\\\"):
        return _UNC_PREFIX + s[2:]
    return _LONG_PREFIX + s


def _norm(p: Path) -> str:
    return os.path.normcase(os.path.normpath(str(p))).rstrip("\\/")


def is_home_or_drive_root(path: Path, home: Path) -> bool:
    n = _norm(path)
    if n == _norm(home):
        return True
    return bool(re.fullmatch(r"[a-z]:", n)) or n == ""


def replace_with_retry(src: Path, dst: Path) -> None:
    """os.replace that rides out Defender / the search indexer briefly holding a fresh file.

    Retries on PermissionError and on OSError with winerror 5 (access denied) or 32 (sharing
    violation). The backoff starts at 50 ms and doubles, about 3 seconds in total, then the
    last error is re-raised.
    """
    delay = 0.05
    waited = 0.0
    while True:
        try:
            os.replace(src, dst)
            return
        except OSError as e:
            transient = isinstance(e, PermissionError) or getattr(e, "winerror", None) in (5, 32)
            if not transient or waited >= 3.0:
                raise
        time.sleep(delay)
        waited += delay
        delay *= 2
