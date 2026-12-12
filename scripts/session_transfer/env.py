"""Machine environment, path helpers and Claude Code folder-name encoding."""

from __future__ import annotations

import ctypes
import os
import re
import time
import uuid
from ctypes import wintypes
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


_KNOWN_FOLDER_IDS = {
    "Desktop": "B4BFCC3A-DB2C-424C-B029-7FE99A87C641",  # FOLDERID_Desktop
    "Downloads": "374DE290-123F-4565-9164-39C4925E467B",  # FOLDERID_Downloads
}


class _GUID(ctypes.Structure):
    _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD), ("Data3", wintypes.WORD),
                ("Data4", ctypes.c_ubyte * 8)]


def _shell_known_folder(folder_id: str) -> str | None:
    """SHGetKnownFolderPath for the current user, or None when the call fails."""
    u = uuid.UUID(folder_id)
    guid = _GUID(u.time_low, u.time_mid, u.time_hi_version, (ctypes.c_ubyte * 8)(*u.bytes[8:]))
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    ole32 = ctypes.WinDLL("ole32", use_last_error=True)
    shell32.SHGetKnownFolderPath.argtypes = [ctypes.POINTER(_GUID), wintypes.DWORD, wintypes.HANDLE,
                                             ctypes.POINTER(ctypes.c_void_p)]
    shell32.SHGetKnownFolderPath.restype = ctypes.c_long  # HRESULT
    ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
    ole32.CoTaskMemFree.restype = None
    out = ctypes.c_void_p()
    hr = shell32.SHGetKnownFolderPath(ctypes.byref(guid), 0, None, ctypes.byref(out))
    try:
        return ctypes.wstring_at(out.value) if hr >= 0 and out.value else None
    finally:
        if out.value:  # to be freed whether the call succeeded or not
            ole32.CoTaskMemFree(out)


def known_folder(name: str, home: Path) -> Path:
    """The user's real Desktop or Downloads folder (ruling R32).

    OneDrive can move these out of the profile (``...\\OneDrive - <company>\\Desktop``), so
    ``home\\Desktop`` is not always where the user's Desktop is. The Windows Known Folder is used only
    when home is the real user profile (``%USERPROFILE%``); for any other home (a fake machine in a
    test, ``--home``) the answer is ``home / name``, which also is the fallback when Windows cannot
    answer.
    """
    folder_id = _KNOWN_FOLDER_IDS.get(name)
    if folder_id is None:
        raise ValueError(f"unknown folder {name!r} (expected one of {', '.join(_KNOWN_FOLDER_IDS)})")
    profile = os.environ.get("USERPROFILE")
    if profile and os.path.normcase(os.path.normpath(str(home))) == os.path.normcase(os.path.normpath(profile)):
        try:
            found = _shell_known_folder(folder_id)
        except (OSError, AttributeError):
            found = None
        if found:
            return Path(found)
    return home / name


CLOUD_ONLY_ATTRIBUTES = 0x400000 | 0x40000 | 0x1000
"""Ruling I7: FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS, FILE_ATTRIBUTE_RECALL_ON_OPEN and FILE_ATTRIBUTE_OFFLINE. A
OneDrive file that is only in the cloud has them; opening or reading it downloads it."""


def is_cloud_only(st) -> bool:
    """True for a stat result (os.lstat, or os.DirEntry.stat from a directory listing, which opens nothing)
    of a file whose data is not on this machine (ruling I7)."""
    return bool(getattr(st, "st_file_attributes", 0) & CLOUD_ONLY_ATTRIBUTES)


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
    """Absolute path with existing components in their on-disk casing (ruling R8).

    Casing is the only thing fixed: junctions, symlinks and subst drives are never resolved,
    because Claude Code's cwd is the path as the user typed it. Each existing component is
    replaced by its on-disk name, found by listing its parent (an exact-case match is preferred
    when several entries differ only in case); the drive letter is upper-cased. The first
    component that does not exist ends the walk and the rest is appended unchanged.
    """
    p = os.path.abspath(_strip_long_prefix(str(path)))
    drive, rest = os.path.splitdrive(p)
    if len(drive) == 2 and drive[1] == ":":
        drive = drive.upper()
    parts = [c for c in rest.split("\\") if c]
    current = drive + "\\"
    out: list[str] = []
    for i, name in enumerate(parts):
        found = _on_disk_name(current, name)
        if found is None:
            out.extend(parts[i:])
            break
        out.append(found)
        current = os.path.join(current, found)
    return Path(drive + "\\" + "\\".join(out)) if out else Path(drive + "\\")


def _on_disk_name(parent: str, name: str) -> str | None:
    """The entry of folder parent whose name equals name ignoring case; None if there is none
    (or parent cannot be listed). Goes through lp(), so a path past 259 characters works."""
    folded = name.casefold()
    match: str | None = None
    try:
        with os.scandir(lp(parent)) as it:
            for entry in it:
                if entry.name == name:
                    return entry.name
                if match is None and entry.name.casefold() == folded:
                    match = entry.name
    except OSError:
        return None
    return match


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
