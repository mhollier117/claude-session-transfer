"""Text from an untrusted zip that ends up in commands or folder names (ruling R36).

A zip's manifest holds values the import skill shows the user and builds PowerShell commands from:
the session id, the original folder's name, virtualenv paths, and the command that resumes the
session. The skill quotes them; the engine also refuses or neutralises an unsafe value where it
first reads it, so a crafted manifest cannot reach a command line through any one layer failing.

- ``canonical_sid`` / ``require_sid``: a session id is a UUID, lower-case, or it is refused.
- ``launch_name_info``: the original folder's name as a suggested destination folder, or None.
- ``is_safe_local_path``: whether a path from a zip or a transcript may be looked up at all (R44b, R45).
- ``is_safe_local_folder``: whether a folder path from the zip is one the engine may use (ruling R44).
- ``resume_command``: the one command the engine prints to resume a session, safe to paste.

Only ``is_safe_local_folder`` touches the disk, and only after a path's form has passed.
"""

from __future__ import annotations

import ntpath
import os
import re
from pathlib import Path
from typing import NamedTuple

from .archive import UnsafeZipError, is_reserved_name
from .env import lp

_LOCAL_FORM = re.compile(r"[A-Za-z]:\\")
_CONTROLS = re.compile("[\x00-\x1f\x7f-\x9f]")
_SID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
# PowerShell reads all five as the quote of a single-quoted string; inside one, a doubled quote is one quote.
_SINGLE_QUOTES = "'" + "".join(map(chr, range(0x2018, 0x201C)))  # ' and U+2018, U+2019, U+201A, U+201B
_DOUBLED = str.maketrans({c: c + c for c in _SINGLE_QUOTES})
_NOT_IN_A_NAME = frozenset('<>:"/\\|?*')
_ECHO = 80  # how much of a refused value an error message repeats


# --------------------------------------------------------------------------- session id


def canonical_sid(value) -> str | None:
    """The lower-case canonical form of a session id; None unless value is a string holding exactly a UUID.

    Upper-case input is accepted. Braces, a urn: prefix, missing hyphens, spaces and a trailing
    newline are not a canonical UUID. The check uses fullmatch, so "$" cannot let a newline through.
    """
    if isinstance(value, str) and _SID_RE.fullmatch(value):
        return value.lower()
    return None


def require_sid(value) -> str:
    """canonical_sid, or UnsafeZipError ("session id is not a UUID") for a manifest value that is not one."""
    sid = canonical_sid(value)
    if sid is None:
        shown = repr(value)
        if len(shown) > _ECHO:
            shown = shown[:_ECHO] + "..."
        raise UnsafeZipError(f"manifest session id is not a UUID: {shown}")
    return sid


# --------------------------------------------------------------------------- folder names


def is_safe_folder_name(name: str) -> bool:
    """A name worth suggesting as a folder: not empty, "." or "..", no control character (U+0000-U+001F,
    U+007F), none of < > : " / \\ | ? *, and no trailing space or dot. Quote characters are allowed."""
    if name in ("", ".", ".."):
        return False
    if name[-1] in " .":
        return False
    return not any(ord(c) < 0x20 or c == "\x7f" or c in _NOT_IN_A_NAME for c in name)


def has_quote_chars(name: str) -> bool:
    """The name holds ' or one of U+2018-U+201B (Office makes such names; PowerShell reads them all as quotes)."""
    return any(c in _SINGLE_QUOTES for c in name)


class LaunchName(NamedTuple):
    name: str | None  # None when there is nothing safe to suggest
    unsafe: bool  # a name was there but cannot be a folder name (a drive root has none)
    has_quotes: bool  # a safe name that holds quote characters: ask for a name instead of suggesting it


def launch_name_info(launch) -> LaunchName:
    """The last folder of a launch folder path, judged by is_safe_folder_name.

    A missing or non-string launch folder gives (None, False, False): nothing to judge.
    """
    if not isinstance(launch, str) or not launch:
        return LaunchName(None, False, False)
    name = ntpath.basename(launch.rstrip("\\/"))
    if not is_safe_folder_name(name):
        return LaunchName(None, True, False)
    return LaunchName(name, False, has_quote_chars(name))


# --------------------------------------------------------------------------- a folder the zip names


def is_safe_local_path(path) -> bool:
    """True for a local drive-letter path (``X:\\...``) that is looked up exactly as written (rulings R44, R44b).

    The form alone: nothing here touches the disk, so it may be asked of any path text a zip or a
    transcript supplies, before anything looks at that path. Refused:

    - anything but a string, a relative path, a drive-relative one (``C:x``), a UNC path (``\\\\server\\share``,
      ``\\\\?\\UNC\\...``: an SMB connection that can leak NTLM credentials) or a ``\\\\?\\`` / ``\\\\.\\`` path
      (``\\\\.\\`` names a device): all of them are not ``X:\\``;
    - a control character, U+0000-U+001F or U+007F-U+009F (a newline would split a pasted command);
    - R44b, a path the lookup (``lp(abspath(path))``) would rewrite into another one:
      - not already normalised (``os.path.normpath(p) == p``): ``..`` or ``.`` components, a ``/``
        separator, a doubled or trailing separator;
      - a component ending in a dot or a space (Windows strips them: ``C:\\Windows.`` is ``C:\\Windows``);
      - a ``:`` after the drive's (a stream: ``C:\\Windows::$INDEX_ALLOCATION`` is the folder itself);
      - a reserved device name as a component (``C:\\NUL`` is looked up as ``\\\\?\\UNC\\.\\NUL``);
      - and as a last guard, a path whose lp() form is not exactly ``\\\\?\\`` + the path.

    This is a different question from quoting: a folder named ``it's $(x)`` passes (it is quoted when
    shown), and a path that is quoted well is not thereby a folder worth entering.
    """
    if not isinstance(path, str) or not _LOCAL_FORM.match(path) or _CONTROLS.search(path):
        return False
    if os.path.normpath(path) != path or ":" in path[2:]:
        return False
    for comp in path[3:].split("\\"):
        if comp and (comp[-1] in " ." or is_reserved_name(comp)):  # only "X:\\" has an empty one
            return False
    try:
        return lp(path) == "\\\\?\\" + path
    except (OSError, ValueError):
        return False


def is_safe_local_folder(path) -> bool:
    """True only for a folder that exists on this machine at a path is_safe_local_path accepts (ruling R44).

    For a folder path read out of text the zip supplied (a transcript's ``cwd``): the engine may show
    it, ``Set-Location`` into it, or run git there only if this holds. The form is checked first, and
    only a path that passes it is looked up, so nothing here ever reaches the network or a device.
    """
    if not is_safe_local_path(path):
        return False
    try:
        return os.path.isdir(lp(path))
    except (OSError, ValueError):
        return False


# --------------------------------------------------------------------------- resume command


def resume_command(folder: Path | str, sid: str) -> str:
    """``Set-Location -LiteralPath '<folder>'; claude --resume <uuid>``, safe to paste into PowerShell.

    The folder sits in a single-quoted string, where nothing expands; each ' and U+2018-U+201B in it
    is doubled. Double quotes are never used: PowerShell expands $() and backticks inside them. sid
    must be a UUID (it comes out lower-case); anything else raises ValueError.
    """
    canonical = canonical_sid(sid)
    if canonical is None:
        raise ValueError("session id is not a UUID")
    return f"Set-Location -LiteralPath '{str(folder).translate(_DOUBLED)}'; claude --resume {canonical}"
