"""Zip writer, manifest and safe reader (spec 6.3 steps 6-7, 6.4 "Inspect").

The exporter streams files into :class:`ZipBuilder`. The importer treats the zip as untrusted:
:func:`validate_zip` enforces every name, size and manifest rule before anything is written, and
:func:`extract_verified` streams each entry into a fresh staging folder while checking sha256.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import time
import zipfile
import zlib
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, BinaryIO, Iterator

from . import FORMAT, FORMAT_VERSION
from .env import lp, replace_with_retry

STORED_EXTS: frozenset[str] = frozenset(
    {".zip", ".gz", ".7z", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".mp4", ".pdf",
     ".docx", ".xlsx", ".pptx", ".whl", ".jar"}
)

MANIFEST_NAME = "manifest.json"
_CHUNK = 1024 * 1024
_MAX_MANIFEST_BYTES = 256 * 1024 * 1024
_DEFAULT_MAX_TOTAL = 300 * 1024**3
_KINDS = frozenset({"claude", "project"})
_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_DRIVE_RE = re.compile(r"[A-Za-z]:")
_BAD_CHARS = set('<>"|?*') | {chr(c) for c in range(32)}
_RESERVED = (
    {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"}
    | {f"COM{i}" for i in "123456789¹²³"}
    | {f"LPT{i}" for i in "123456789¹²³"}
)
_ZIP_DATE_MIN = (1980, 1, 1, 0, 0, 0)
_ZIP_DATE_MAX = (2107, 12, 31, 23, 59, 58)


class UnsafeZipError(Exception):
    """The zip (or its manifest) breaks a safety rule, or a file does not match the manifest."""


@dataclass
class FileEntry:
    path: str
    size: int
    sha256: str
    mtime_ns: int
    kind: str


# ------------------------------------------------------------------ names


def is_reserved_name(component: str) -> bool:
    """A path component Windows reads as a device (CON, NUL, COM1, LPT¹, CONIN$, ...): the part before the
    first dot, without trailing spaces, compared case-insensitively ("nul .txt" and "Com1.log" are devices)."""
    stem = component.partition(".")[0]
    return stem.rstrip(" ").upper() in _RESERVED


def check_entry_name(name: str) -> None:
    """Raise UnsafeZipError unless `name` is a safe relative entry name for Windows extraction."""

    def bad(why: str) -> UnsafeZipError:
        return UnsafeZipError(f"unsafe entry name {name!r}: {why}")

    if not name:
        raise bad("empty name")
    if "\\" in name:
        raise bad("backslash (entry names use '/')")
    if name.startswith("/"):
        raise bad("absolute path")
    if _DRIVE_RE.match(name):
        raise bad("drive letter")
    if ":" in name:
        raise bad("':' (alternate data stream)")
    if name.endswith("/"):
        raise bad("directory entry")
    for comp in name.split("/"):
        if comp == "":
            raise bad("empty path component")
        if comp == "..":
            raise bad("'..' path component")
        if comp == ".":
            raise bad("'.' path component")
        if comp.endswith(".") or comp.endswith(" "):
            raise bad(f"component {comp!r} has a trailing dot or space (Windows strips it)")
        if len(comp.encode("utf-16-le")) // 2 > 255:
            raise bad("component longer than 255 UTF-16 units")
        if any(c in _BAD_CHARS for c in comp):
            raise bad(f"component {comp!r} has a character Windows does not allow")
        if is_reserved_name(comp):
            raise bad(f"reserved device name {comp!r}")
        if comp.casefold() == ".git.git":
            # Ruling R50: where git-upload-pack's lookup goes when <repo>/.git is not a repository.
            raise bad(f"component {comp!r} (.git.git)")
        stem, _, ext = comp.partition(".")
        if len(stem) <= 8 and len(ext) <= 3 and re.search(r"~[0-9]+$", stem):
            # 8.3 aliases (GIT~1) can resolve to an existing folder or file such as .git
            raise bad(f"component {comp!r} looks like an 8.3 short name")


def _is_symlink_attr(zi: zipfile.ZipInfo) -> bool:
    return (zi.external_attr >> 16) & 0o170000 == 0o120000


# ------------------------------------------------------------------ writer


def _zip_date(mtime_ns: int) -> tuple[int, int, int, int, int, int]:
    try:
        t = time.localtime(mtime_ns // 1_000_000_000)
    except (OverflowError, OSError, ValueError):
        return _ZIP_DATE_MIN
    d = (t.tm_year, t.tm_mon, t.tm_mday, t.tm_hour, t.tm_min, min(t.tm_sec, 58))
    if d < _ZIP_DATE_MIN:
        return _ZIP_DATE_MIN
    if d > _ZIP_DATE_MAX:
        return _ZIP_DATE_MAX
    return d


def _new_info(arcname: str, mtime_ns: int) -> zipfile.ZipInfo:
    zi = zipfile.ZipInfo(arcname, date_time=_zip_date(mtime_ns))
    if os.path.splitext(arcname)[1].lower() in STORED_EXTS:
        zi.compress_type = zipfile.ZIP_STORED
    else:
        # No per-entry level: zipfile then uses zlib's default, which is level 6.
        zi.compress_type = zipfile.ZIP_DEFLATED
    zi.external_attr = 0o100644 << 16
    return zi


class ZipBuilder:
    """Streams files into `<zip_path>.partial`, then renames it to `zip_path` in finish()."""

    def __init__(self, zip_path: Path):
        self.zip_path = Path(zip_path)
        self.partial = self.zip_path.with_suffix(".partial")
        self.entries: list[FileEntry] = []
        self._seen: set[str] = set()
        self._finished = False
        self._closed = False
        self._zf = zipfile.ZipFile(
            lp(self.partial), "w", zipfile.ZIP_DEFLATED, allowZip64=True
        )

    def __enter__(self) -> ZipBuilder:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if not self._finished:
            self.abort()

    def _claim(self, arcname: str) -> None:
        check_entry_name(arcname)
        if arcname == MANIFEST_NAME:
            raise UnsafeZipError(f"{MANIFEST_NAME} is reserved for the manifest")
        folded = arcname.casefold()
        if folded in self._seen:
            raise UnsafeZipError(f"duplicate entry name (case-insensitive): {arcname!r}")
        self._seen.add(folded)

    def add_file(self, src: Path, arcname: str, kind: str) -> FileEntry:
        self._claim(arcname)
        mtime_ns = os.stat(lp(src)).st_mtime_ns
        zi = _new_info(arcname, mtime_ns)
        h = hashlib.sha256()
        size = 0
        with open(lp(src), "rb") as fin, self._zf.open(zi, "w", force_zip64=True) as fout:
            while chunk := fin.read(_CHUNK):
                h.update(chunk)
                size += len(chunk)
                fout.write(chunk)
        entry = FileEntry(arcname, size, h.hexdigest(), mtime_ns, kind)
        self.entries.append(entry)
        return entry

    def add_bytes(self, data: bytes, arcname: str, kind: str) -> FileEntry:
        self._claim(arcname)
        mtime_ns = time.time_ns()
        zi = _new_info(arcname, mtime_ns)
        with self._zf.open(zi, "w", force_zip64=True) as fout:
            fout.write(data)
        entry = FileEntry(arcname, len(data), hashlib.sha256(data).hexdigest(), mtime_ns, kind)
        self.entries.append(entry)
        return entry

    def finish(self, manifest: dict) -> Path:
        """Write manifest.json (last), close, and rename `.partial` to the final name."""
        manifest.setdefault("format", FORMAT)
        manifest.setdefault("format_version", FORMAT_VERSION)
        manifest["files"] = [asdict(e) for e in self.entries]
        body = json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")
        try:
            zi = _new_info(MANIFEST_NAME, time.time_ns())
            with self._zf.open(zi, "w", force_zip64=True) as fout:
                fout.write(body)
            self._zf.close()
            self._closed = True
            replace_with_retry(lp(self.partial), lp(self.zip_path))  # I6: long output paths too
        except BaseException:
            self.abort()
            raise
        self._finished = True
        return self.zip_path

    def abort(self) -> None:
        """Close and delete the `.partial` file. Safe to call more than once.

        Best effort (ruling I6): a .partial that Defender or the indexer still holds is retried with ruling
        R12's backoff (about 3 seconds), then left. abort runs while another error is on its way out, and it
        must never replace that error with its own.
        """
        if not self._closed:
            self._closed = True
            try:
                self._zf.close()
            except Exception:
                pass
        _unlink_best_effort(self.partial)


def _unlink_best_effort(path: Path) -> None:
    delay, waited = 0.05, 0.0
    while True:
        try:
            os.unlink(lp(path))
            return
        except FileNotFoundError:
            return
        except (OSError, ValueError) as e:
            transient = isinstance(e, PermissionError) or getattr(e, "winerror", None) in (5, 32)
            if not transient or waited >= 3.0:
                return
        time.sleep(delay)
        waited += delay
        delay *= 2


# ------------------------------------------------------------------ reader


def _open_zip(zip_path: Path) -> zipfile.ZipFile:
    try:
        return zipfile.ZipFile(lp(zip_path), "r")
    except (zipfile.BadZipFile, zipfile.LargeZipFile, EOFError, ValueError) as e:
        raise UnsafeZipError(f"not a readable zip file: {e}") from e


def _read_manifest(zf: zipfile.ZipFile) -> dict:
    try:
        zi = zf.getinfo(MANIFEST_NAME)
    except KeyError:
        raise UnsafeZipError(f"{MANIFEST_NAME} is missing from the zip") from None
    if zi.file_size > _MAX_MANIFEST_BYTES:
        raise UnsafeZipError(f"{MANIFEST_NAME} is implausibly large")
    try:
        with zf.open(zi) as f:
            raw = f.read(_MAX_MANIFEST_BYTES + 1)
        if len(raw) > _MAX_MANIFEST_BYTES:
            raise UnsafeZipError(f"{MANIFEST_NAME} is implausibly large")
        manifest = json.loads(raw.decode("utf-8"))
    except (zipfile.BadZipFile, zlib.error, UnicodeDecodeError, ValueError, RuntimeError, NotImplementedError) as e:
        raise UnsafeZipError(f"{MANIFEST_NAME} cannot be read: {e}") from e
    if not isinstance(manifest, dict):
        raise UnsafeZipError(f"{MANIFEST_NAME} is not a JSON object")
    if manifest.get("format") != FORMAT:
        raise UnsafeZipError(f"wrong manifest format {manifest.get('format')!r}, expected {FORMAT!r}")
    version = manifest.get("format_version")
    if not isinstance(version, int) or isinstance(version, bool) or version < 1:
        raise UnsafeZipError(f"manifest format_version {version!r} is not a positive integer")
    if version > FORMAT_VERSION:
        raise UnsafeZipError(
            f"manifest format_version {version} is newer than this tool understands ({FORMAT_VERSION})"
        )
    return manifest


def read_manifest(zip_path: Path) -> dict:
    with _open_zip(zip_path) as zf:
        return _read_manifest(zf)


def _manifest_files(manifest: dict) -> dict[str, dict]:
    """Shape-check manifest["files"]; return {casefolded path: entry}."""
    files = manifest.get("files")
    if not isinstance(files, list):
        raise UnsafeZipError("manifest 'files' is not a list")
    out: dict[str, dict] = {}
    for e in files:
        if not isinstance(e, dict):
            raise UnsafeZipError("manifest 'files' holds a non-object entry")
        path, size, digest = e.get("path"), e.get("size"), e.get("sha256")
        mtime, kind = e.get("mtime_ns"), e.get("kind")
        if not isinstance(path, str):
            raise UnsafeZipError("manifest entry has no string 'path'")
        for key, val in (("size", size), ("mtime_ns", mtime)):
            if not isinstance(val, int) or isinstance(val, bool) or val < 0:
                raise UnsafeZipError(f"manifest entry {path!r} has an invalid {key}")
        if not isinstance(digest, str) or not _SHA256_RE.fullmatch(digest):
            raise UnsafeZipError(f"manifest entry {path!r} has an invalid sha256")
        if kind not in _KINDS:
            raise UnsafeZipError(f"manifest entry {path!r} has an invalid kind {kind!r}")
        folded = path.casefold()
        if folded in out:
            raise UnsafeZipError(f"manifest lists {path!r} twice (duplicate, case-insensitive)")
        out[folded] = e
    return out


def _check_prefix_collisions(folded_paths: set[str]) -> None:
    for p in folded_paths:
        parts = p.split("/")
        for i in range(1, len(parts)):
            if "/".join(parts[:i]) in folded_paths:
                raise UnsafeZipError(f"{p!r}: a path is both a file and a folder")


def validate_zip(zip_path: Path, max_total: int = _DEFAULT_MAX_TOTAL) -> dict:
    """Check the zip against spec 6.4 "Inspect". Returns the manifest or raises UnsafeZipError."""
    with _open_zip(zip_path) as zf:
        infos = zf.infolist()
        seen: dict[str, str] = {}
        total = 0
        listed: dict[str, zipfile.ZipInfo] = {}
        for zi in infos:
            name = zi.filename
            if zi.is_dir() or name.endswith("/"):
                raise UnsafeZipError(f"unexpected directory entry {name!r}")
            folded = name.casefold()
            if folded in seen:
                raise UnsafeZipError(
                    f"duplicate entry name (case-insensitive): {name!r} and {seen[folded]!r}"
                )
            seen[folded] = name
            if name != MANIFEST_NAME:
                check_entry_name(name)
                listed[folded] = zi
                total += zi.file_size  # the manifest is bounded separately (_MAX_MANIFEST_BYTES)
            if _is_symlink_attr(zi):
                raise UnsafeZipError(f"entry {name!r} is a symlink")
            if zi.flag_bits & 0x1:
                raise UnsafeZipError(f"entry {name!r} is encrypted")
            if zi.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
                raise UnsafeZipError(f"entry {name!r} uses an unsupported compression method")
        manifest = _read_manifest(zf)
        by_path = _manifest_files(manifest)
        for e in by_path.values():
            check_entry_name(e["path"])
        unlisted = sorted(listed[f].filename for f in listed.keys() - by_path.keys())
        if unlisted:
            raise UnsafeZipError(f"entry not listed in the manifest: {unlisted[0]!r}")
        missing = sorted(by_path[f]["path"] for f in by_path.keys() - listed.keys())
        if missing:
            raise UnsafeZipError(f"manifest lists an entry that is missing from the zip: {missing[0]!r}")
        for folded, e in by_path.items():
            zi = listed[folded]
            if zi.file_size != e["size"]:
                raise UnsafeZipError(
                    f"size mismatch for {zi.filename!r}: zip has {zi.file_size}, manifest says {e['size']}"
                )
        _check_prefix_collisions(set(by_path))
        if total > max_total:
            raise UnsafeZipError(f"total uncompressed size {total} is over the limit of {max_total}")
        return manifest


@contextmanager
def open_member(zip_path: Path, arcname: str) -> Iterator[BinaryIO]:
    """Yield a binary stream of one entry, read straight from the zip (ruling R3); nothing is extracted.

    The name is checked with check_entry_name and looked up case-insensitively, as validate_zip
    matches manifest paths to entries. A missing or ambiguous entry, a symlink or encrypted entry,
    and corrupt data (a bad DEFLATE stream, or the CRC check that fires at the end of the entry)
    raise UnsafeZipError. Other exceptions raised by the caller's code pass through unchanged.
    Run validate_zip first: this does not check the entry's size or hash against the manifest.
    """
    check_entry_name(arcname)
    with _open_zip(zip_path) as zf:
        folded = arcname.casefold()
        matches = [zi for zi in zf.infolist() if zi.filename.casefold() == folded]
        if not matches:
            raise UnsafeZipError(f"entry {arcname!r} is not in the zip")
        if len(matches) > 1:
            raise UnsafeZipError(f"duplicate entry name (case-insensitive): {arcname!r}")
        zi = matches[0]
        if _is_symlink_attr(zi):
            raise UnsafeZipError(f"entry {zi.filename!r} is a symlink")
        try:
            stream = zf.open(zi)
        except (zipfile.BadZipFile, zlib.error, EOFError, RuntimeError, NotImplementedError) as e:
            raise UnsafeZipError(f"corrupt entry {zi.filename!r}: {e}") from e
        with stream:
            try:
                yield stream
            except (zipfile.BadZipFile, zlib.error, EOFError) as e:
                raise UnsafeZipError(f"corrupt entry {zi.filename!r}: {e}") from e


# ------------------------------------------------------------------ extraction


def _remove_tree(path: Path) -> None:
    """Best-effort rmtree that clears the read-only attribute (.git/objects files are read-only)."""

    def onexc(func, p, exc):
        try:
            os.chmod(p, stat.S_IWRITE)
            func(p)
        except OSError:
            pass

    shutil.rmtree(lp(path), onexc=onexc)


def extract_verified(zip_path: Path, manifest: dict, staging: Path) -> None:
    """Extract every manifest file into the fresh folder `staging`, verifying size and sha256.

    On any mismatch (or other failure) `staging` is removed again; mismatches raise UnsafeZipError.
    """
    staging = Path(staging)
    if os.path.lexists(lp(staging)):
        raise FileExistsError(f"staging folder already exists: {staging}")
    os.makedirs(lp(staging))
    try:
        by_path = _manifest_files(manifest)
        with _open_zip(zip_path) as zf:
            infos = {zi.filename.casefold(): zi for zi in zf.infolist()}
            for folded, e in by_path.items():
                check_entry_name(e["path"])
                zi = infos.get(folded)
                if zi is None:
                    raise UnsafeZipError(f"manifest lists an entry that is missing from the zip: {e['path']!r}")
                check_entry_name(zi.filename)
                dest = staging.joinpath(*zi.filename.split("/"))
                os.makedirs(lp(dest.parent), exist_ok=True)
                _extract_one(zf, zi, e, dest)
    except BaseException:
        _remove_tree(staging)
        raise


def _extract_one(zf: zipfile.ZipFile, zi: zipfile.ZipInfo, e: dict, dest: Path) -> None:
    want_size = e["size"]
    h = hashlib.sha256()
    written = 0
    try:
        with zf.open(zi) as fin, open(lp(dest), "xb") as fout:
            while chunk := fin.read(_CHUNK):
                written += len(chunk)
                if written > want_size:
                    raise UnsafeZipError(f"size mismatch for {zi.filename!r}: more than {want_size} bytes")
                h.update(chunk)
                fout.write(chunk)
    except (zipfile.BadZipFile, zlib.error, EOFError, RuntimeError, NotImplementedError) as ex:
        raise UnsafeZipError(f"corrupt entry {zi.filename!r}: {ex}") from ex
    if written != want_size:
        raise UnsafeZipError(f"size mismatch for {zi.filename!r}: got {written} bytes, manifest says {want_size}")
    if h.hexdigest() != e["sha256"]:
        raise UnsafeZipError(f"sha256 mismatch for {zi.filename!r}")
    try:
        os.utime(lp(dest), ns=(e["mtime_ns"], e["mtime_ns"]))
    except (OSError, OverflowError, ValueError) as ex:
        raise UnsafeZipError(f"cannot set the modified time of {zi.filename!r}: {ex}") from ex
