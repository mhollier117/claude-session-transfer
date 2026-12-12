"""Find session zips to import: removable drives, Downloads and the Desktop (spec 6.2 ``find``).

Each root is searched directly and one folder level down, never deeper. A hit is a ``*.zip`` file whose
manifest ``read_manifest`` accepts, so a stray zip, a damaged one or one in a newer format is not offered.
Nothing here writes, extracts or runs anything from a zip.

Ruling I7: a zip in OneDrive that is only in the cloud (env.is_cloud_only, read from the directory listing)
is never opened, since reading it downloads it. It is listed with ``cloud_only: true`` and no manifest
summary; every other row has ``cloud_only: false``.
"""

from __future__ import annotations

import ctypes
import os
from contextlib import contextmanager
from ctypes import wintypes
from datetime import UTC, datetime
from pathlib import Path
from typing import Iterator

from .archive import read_manifest
from .env import Env, is_cloud_only, known_folder, lp
from .safetext import canonical_sid, launch_name_info

_DRIVE_REMOVABLE = 2
_SEM_FAILCRITICALERRORS = 0x0001  # no "there is no disk in the drive" dialog for an empty card reader

_kernel32 = None


def _k32():
    global _kernel32
    if _kernel32 is None:
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.GetLogicalDrives.argtypes = []
        k.GetLogicalDrives.restype = wintypes.DWORD
        k.GetDriveTypeW.argtypes = [wintypes.LPCWSTR]
        k.GetDriveTypeW.restype = wintypes.UINT
        k.SetThreadErrorMode.argtypes = [wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
        k.SetThreadErrorMode.restype = wintypes.BOOL
        _kernel32 = k
    return _kernel32


def removable_roots() -> list[Path]:
    """The root of every removable drive that has a letter right now (``D:\\``), in letter order."""
    k = _k32()
    mask = k.GetLogicalDrives()
    roots: list[Path] = []
    for i in range(26):
        if mask & (1 << i):
            root = f"{chr(ord('A') + i)}:\\"
            if k.GetDriveTypeW(root) == _DRIVE_REMOVABLE:
                roots.append(Path(root))
    return roots


@contextmanager
def _quiet_drives() -> Iterator[None]:
    """Make an empty card reader fail with an error instead of a dialog, for this thread only."""
    try:
        k = _k32()
        old = wintypes.DWORD(0)
        ok = k.SetThreadErrorMode(_SEM_FAILCRITICALERRORS, ctypes.byref(old))
    except (OSError, AttributeError):
        ok = False
    try:
        yield
    finally:
        if ok:
            k.SetThreadErrorMode(old.value, None)


def _key(path: Path) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


def _names(folder: Path) -> tuple[list[tuple[str, os.stat_result]], list[str]]:
    """([(zip file name, its stat from the listing)], folder names) directly inside folder; both empty when it
    cannot be listed. The listing's stat opens nothing, so a cloud-only file is not downloaded (I7)."""
    files: list[tuple[str, os.stat_result]] = []
    folders: list[str] = []
    try:
        with os.scandir(lp(folder)) as it:
            for entry in it:
                try:
                    if entry.is_dir():
                        folders.append(entry.name)
                    elif entry.name.lower().endswith(".zip") and entry.is_file():
                        files.append((entry.name, entry.stat(follow_symlinks=False)))
                except OSError:
                    continue
    except OSError:  # no such folder, an empty card reader, access denied (System Volume Information)
        pass
    return files, folders


def _text(value) -> str | None:
    return value if isinstance(value, str) else None


def _dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def launch_name(launch: str | None) -> str | None:
    """The last folder of a launch folder path ("myproj") when it is fit to suggest as a folder name, else None.

    A drive root has no name, and a name Windows cannot use as a folder (or that could break a
    command) is not offered either (ruling R36): see safetext.launch_name_info.
    """
    return launch_name_info(launch).name


def manifest_summary(manifest: dict) -> dict:
    """{sid, title, project, launch_name, launch_name_unsafe, launch_name_has_quotes, exporter {username,
    computer}, created_at} read defensively: the manifest is only known to have the right format and
    version, so a field of the wrong type reads as None.

    Ruling R36: sid is the lower-case UUID, or None when the manifest's is not one. launch_name (and
    ``project``, the same value under its older key) is None when the folder's name is unusable, with
    launch_name_unsafe true. launch_name_has_quotes marks a usable name that holds ' or U+2018-U+201B:
    the skill still suggests it, saying that it holds a quote character (and quotes it as always).
    """
    source, exporter = _dict(manifest.get("source")), _dict(manifest.get("exporter"))
    name = launch_name_info(_text(source.get("launch_folder")))
    return {
        "sid": canonical_sid(source.get("sid")),
        "title": _text(source.get("title")),
        "project": name.name,
        "launch_name": name.name,
        "launch_name_unsafe": name.unsafe,
        "launch_name_has_quotes": name.has_quotes,
        "exporter": {"username": _text(exporter.get("username")), "computer": _text(exporter.get("computer"))},
        "created_at": _text(manifest.get("created_at")),
    }


def _row(path: Path, st: os.stat_result) -> tuple[int, dict] | None:
    """(mtime_ns, result row) when path is a session zip, or a cloud-only zip (I7: not opened, so not known to be
    one); None otherwise."""
    modified = datetime.fromtimestamp(st.st_mtime_ns / 1e9, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    row = {"path": str(path), "bytes": st.st_size, "modified": modified}
    if is_cloud_only(st):
        return st.st_mtime_ns, {**row, "cloud_only": True}
    try:
        manifest = read_manifest(path)
    except Exception:  # not a zip, not ours, too new, or locked right now: simply not offered
        return None
    return st.st_mtime_ns, {**row, "cloud_only": False, **manifest_summary(manifest)}


def find_zips(env: Env, roots: list[Path] | None = None) -> list[dict]:
    """Session zips in roots and one level below, newest first (by the zip's modified time).

    roots defaults to the removable drives plus ``<home>\\Downloads`` and ``<home>\\Desktop``; an
    explicit list, even an empty one, is used as given. A root that is missing or cannot be read is
    skipped. Each result is {path, bytes, modified, cloud_only, sid, title, project, launch_name, ...,
    exporter, created_at}: modified is the file's UTC modified time, project the launch folder's name,
    exporter {username, computer}. A cloud-only zip (I7) is {path, bytes, modified, cloud_only: true}.
    """
    with _quiet_drives():
        if roots is None:
            roots = [*removable_roots(), known_folder("Downloads", env.home), known_folder("Desktop", env.home)]
        seen: set[str] = set()
        found: list[tuple[int, str, dict]] = []

        def consider(folder: Path, names: list[tuple[str, os.stat_result]]) -> None:
            for name, st in names:
                path = folder / name
                key = _key(path)
                if key in seen:
                    continue
                seen.add(key)
                hit = _row(path, st)
                if hit is not None:
                    found.append((hit[0], hit[1].get("created_at") or "", hit[1]))

        for root in roots:
            root = Path(root)
            files, folders = _names(root)
            consider(root, files)
            for sub in folders:
                consider(root / sub, _names(root / sub)[0])
    found.sort(key=lambda t: (t[0], t[1]), reverse=True)
    return [row for _, _, row in found]
