"""Export a session to one zip (spec 6.3): dry run, zip, manifest, verification, export note.

What goes into the zip is decided by exporter_collect.Collector before any zip is started. The
layout (spec 6.3) is:

    claude/transcript/<sid>.jsonl     the cut copy
    claude/session/<sid>/...          subagents, tool-results, custom-title.json
    claude/memory/...                 the project memory folder
    claude/file-history/<sid>/...
    claude/todos/<file>
    claude/tasks/<sid>/...
    claude/plans/<file>.md            plan files the transcript names
    claude/history.jsonl              only this session's lines
    claude/paste-cache/<file>         paste-cache files those lines name
    project/...                       the launch folder, .git included
    project/<session-files dir>/...   outside files (relocations)
    manifest.json                     last

Relocation ``new_rel`` values are Windows paths relative to the project root, with backslashes
(``session-files\\scratchpad``), as in the spec's example.
"""

from __future__ import annotations

import errno
import json
import ntpath
import os
import re
import shutil
import tempfile
import time
import unicodedata
import zipfile
import zlib
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from . import FORMAT, FORMAT_VERSION, __version__, gitops
from . import transcript as tr
from .archive import UnsafeZipError, ZipBuilder, validate_zip
from .env import Env, encode_folder_name, known_folder, lp, replace_with_retry
from .priorcopy import IMPORTS
from .exporter_collect import (Collector, Item, PrivateGuard, TreeStats, forms, plan_files, readable,
                               scan_transcript, within)
from .safetext import canonical_sid, is_safe_local_folder, is_safe_local_path

WARN_BYTES = 4 * 1024**3
"""A zip larger than this gets warning "over-4gb" (the FAT32 file limit; transfer is by USB)."""

_MAX_NAME = 120
_ZIP_ATTEMPTS = 3
_CUT_MODES = ("last-prompt", "end")


class ExportError(Exception):
    def __init__(self, message: str, details: list | None = None):
        super().__init__(message)
        self.details: list = list(details or [])


@dataclass
class ExportOptions:
    session_id: str
    out: Path | None = None
    include_external: list[Path] = field(default_factory=list)
    session_only: bool = False
    no_node_modules: bool = False
    no_git: bool = False
    skip_unreadable: bool = False
    cut: str = "auto"  # "auto" | "last-prompt" | "end"


@dataclass
class _Ctx:
    sid: str
    loc: tr.SessionLocation
    launch: Path | None  # None: the transcript's launch folder is not trusted (R45), never looked at
    launch_str: str | None  # the manifest's launch_folder: the cwd that matched its project folder
    launch_unverified: str | None  # R45: the cwd text when none matched (text only)
    cut_mode: str
    cut: tr.CutPoint
    title: str | None
    memory_root: Path | None  # None when the launch folder is not trusted
    memory_dir: Path | None
    memory_folder_name: str
    project_included: bool
    project_reason: str | None
    enclosing: dict | None
    repos: list[gitops.RepoInfo]
    suggested_name: str
    out: Path
    warnings: list[str]


# --------------------------------------------------------------------------- names and time


def _utc_stamp(now: datetime) -> str:
    return now.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _slug(s: str) -> str:
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")


def suggested_name(launch: str, title: str | None, sid: str, now: datetime) -> str:
    """claude-session-<project>-<title or sid8>-<yyyymmdd-HHMM>.zip, slugified, at most 120 characters."""
    project = _slug(ntpath.basename(launch.rstrip("\\/")))[:40].strip("-") or "session"
    head = f"claude-session-{project}-"
    tail = f"-{now.strftime('%Y%m%d-%H%M')}.zip"
    room = _MAX_NAME - len(head) - len(tail)
    middle = _slug(title or "")[:room].strip("-") or _slug(sid[:8]) or "session"
    return head + middle + tail


def _taken(path: Path) -> bool:
    return os.path.lexists(lp(path)) or os.path.lexists(lp(path.with_suffix(".partial")))


def _output_path(env: Env, opts: ExportOptions, name: str) -> Path:
    """The zip path to write: never an existing zip, nor one whose .partial exists (-2, -3, ...)."""
    if opts.out is None:
        out = known_folder("Desktop", env.home) / name  # R32: OneDrive may have moved it
    else:
        out = Path(os.path.abspath(str(opts.out)))
        if os.path.isdir(lp(out)):
            out = out / name
    stem, suffix = out.stem, out.suffix
    candidate = out
    n = 1
    while _taken(candidate):
        n += 1
        candidate = out.with_name(f"{stem}-{n}{suffix}")
    return candidate


# --------------------------------------------------------------------------- step 1


def _session_id(value: str) -> str:
    """The canonical lower-case form of a UUID session id, else the value as given. An upper-case id names the
    same session; compared as given it read as another session's (cut mode "end") and was not found in import
    logs (R47)."""
    return canonical_sid(value) or value


def _cut_mode(sid: str, cut: str) -> str:
    if cut == "auto":
        current = os.environ.get("CLAUDE_CODE_SESSION_ID")
        return "last-prompt" if current and sid == _session_id(current) else "end"
    if cut not in _CUT_MODES:
        raise ExportError(f"unknown cut mode: {cut!r}", [cut])
    return cut


def contains_private_profile(launch: Path, home: Path, claude_dir: Path) -> bool:
    """True when zipping launch would take the user's private profile along (ruling R14).

    That is: a drive root, the home folder itself, an ancestor of home (e.g. C:\\Users), or the
    Claude dir or one of its ancestors (CLAUDE_CONFIG_DIR may sit outside home). Case-insensitive,
    on path-component boundaries, and checked on every path both as written and resolved through
    junctions and symlinks (a launch folder that is a junction to home is home).
    """
    return PrivateGuard(home, claude_dir).private(launch)


def _prepare(env: Env, opts: ExportOptions) -> _Ctx:
    sid = _session_id(opts.session_id)  # before cut-mode detection, notes and the R47 lookup
    warnings: list[str] = []
    locs = tr.find_sessions(env.claude_dir, sid)
    if not locs:
        raise ExportError("session not found", [sid])
    if len(locs) > 1:
        warnings.append(f"session-in-several-folders:{len(locs)}")
        locs.sort(key=lambda l: os.stat(lp(l.transcript)).st_mtime_ns, reverse=True)
    loc = locs[0]

    cwd, matched = tr.launch_cwd(loc.transcript, loc.project_dir.name)
    if cwd is None:
        raise ExportError("no launch folder recorded in the transcript", [str(loc.transcript)])
    # R45: the transcript may have come from a crafted zip, so its cwd is attacker text. Only a cwd that
    # matches the session's project folder, in a form that is looked up exactly as written, is used.
    untrusted = "launch-folder-unverified" if not matched else (
        "launch-folder-unsafe" if not is_safe_local_path(cwd) else None)
    if untrusted:
        warnings.append(untrusted)

    mode = _cut_mode(sid, opts.cut)
    # R39: export invocations stamped by the time of this session's newest export note belong to an
    # export that already finished (a second export without a new Skill call).
    note = tr.newest_export_note(env.claude_dir, sid) if mode == "last-prompt" else None
    finished = tr.parse_timestamp(note.get("exported_at")) if note is not None else None
    try:
        cut = tr.find_cut(loc.transcript, mode, ignore_before=finished)
    except ValueError as e:
        raise ExportError(str(e), [sid]) from e
    title = tr.session_title(loc.transcript, loc.session_dir)
    name = suggested_name(cwd, title, sid, datetime.now())  # text only: slugged to [a-z0-9-]
    projects = env.claude_dir / "projects"

    if untrusted:
        # Session-only, and nothing is looked up at the cwd: no isdir, no git, no private-profile
        # check (it resolves links), no zipping. Memory comes from the session's own project folder,
        # never from a folder name derived from the cwd (that could be another project's memory).
        own = loc.project_dir.name
        memory_dir = projects / own / "memory"
        return _Ctx(sid=sid, loc=loc, launch=None, launch_str=cwd if matched else None,
                    launch_unverified=None if matched else cwd, cut_mode=mode, cut=cut, title=title,
                    memory_root=None, memory_dir=memory_dir if os.path.isdir(lp(memory_dir)) else None,
                    memory_folder_name=own, project_included=False, project_reason=untrusted,
                    enclosing=None, repos=[], suggested_name=name, out=_output_path(env, opts, name),
                    warnings=warnings)

    launch = Path(cwd)
    exists = is_safe_local_folder(cwd)
    # R48c: git's answers about the launch folder's repos are checked against a Python walk; when they
    # name another repo or leave this machine they are ignored (warning "git-redirect-ignored:<rel>").
    memory_root = gitops.memory_root(launch, warnings) if exists else launch
    memory_dir = None
    memory_folder_name = encode_folder_name(str(memory_root))
    for folder in (encode_folder_name(str(memory_root)), encode_folder_name(cwd)):
        if os.path.isdir(lp(projects / folder / "memory")):
            memory_dir, memory_folder_name = projects / folder / "memory", folder
            break

    enclosing = gitops.enclosing_repo(launch, warnings) if exists else None
    if enclosing and enclosing.get("unpushed"):
        warnings.append(f"enclosing-repo-unpushed:{enclosing['unpushed']}")

    if contains_private_profile(launch, env.home, env.claude_dir):
        included, reason = False, "home-or-drive-root"
        warnings.append("home-or-drive-root")
    elif not exists:
        included, reason = False, "launch-folder-missing"
        warnings.append("launch-folder-missing")
    elif opts.session_only:
        included, reason = False, "session-only"
    else:
        included, reason = True, None
    repos = gitops.find_repos(launch, warnings) if included else []  # R48b: "git-dirty-unknown:<rel>" too

    return _Ctx(sid=sid, loc=loc, launch=launch, launch_str=cwd, launch_unverified=None, cut_mode=mode, cut=cut,
                title=title, memory_root=memory_root, memory_dir=memory_dir, memory_folder_name=memory_folder_name,
                project_included=included, project_reason=reason, enclosing=enclosing, repos=repos,
                suggested_name=name, out=_output_path(env, opts, name), warnings=warnings)


# --------------------------------------------------------------------------- steps 3-5


def _collect(env: Env, opts: ExportOptions, ctx: _Ctx, tmp: Path | None, *, measure: bool) -> Collector:
    """Decide every zip entry. With tmp (a real export), the cut transcript and this session's
    history lines are written there; without it (dry run) nothing is written."""
    skip = {k: "output-zip" for p in (ctx.out, ctx.out.with_suffix(".partial")) for k in forms(p)}
    col = Collector(guard=PrivateGuard(env.home, env.claude_dir), skip_paths=skip, no_git=opts.no_git,
                    no_node_modules=opts.no_node_modules, measure=measure)
    sid, cd = ctx.sid, env.claude_dir

    if tmp is not None:
        cut_copy = tmp / f"{sid}.jsonl"
        tr.write_cut_copy(ctx.loc.transcript, cut_copy, ctx.cut)
        st = os.stat(lp(ctx.loc.transcript))
        os.utime(lp(cut_copy), ns=(st.st_atime_ns, st.st_mtime_ns))
        col.claude_file(cut_copy, f"claude/transcript/{sid}.jsonl")
    else:
        col.claude_file(ctx.loc.transcript, f"claude/transcript/{sid}.jsonl")
    col.claude_tree(ctx.loc.session_dir, f"claude/session/{sid}")
    if ctx.memory_dir is not None:
        col.claude_tree(ctx.memory_dir, "claude/memory")
    col.claude_tree(cd / "file-history" / sid, f"claude/file-history/{sid}")
    col.todos(cd, sid)
    col.claude_tree(cd / "tasks" / sid, f"claude/tasks/{sid}")
    plans, col.claude_version = scan_transcript(ctx.loc.transcript, ctx.cut.keep_lines, plan_files(cd))
    for p in plans:
        col.claude_file(p, f"claude/plans/{p.name}")
    col.history(cd, sid, tmp / "history.jsonl" if tmp is not None else None)

    if ctx.project_included:
        col.walk(str(ctx.launch), "project", "project", col.project, rules=True)
    col.relocate([Path(str(p)) for p in opts.include_external], ctx.launch, ctx.project_included)
    return col


def _repos(ctx: _Ctx, col: Collector) -> list[dict]:
    out = []
    for r in ctx.repos:
        d = asdict(r)
        if r.kind == "dir":
            d["included"] = r.rel in col.project.git_dirs
        else:
            link = "project/.git" if r.rel == "." else f"project/{r.rel}/.git"
            d["included"] = link.casefold() in col.seen
        out.append(d)
    return out


def _stats(s: TreeStats) -> dict:
    return {"files": s.files, "bytes": s.bytes, "git_bytes": s.git_bytes,
            "node_modules_bytes": s.node_modules_bytes, "node_modules_files": s.node_modules_files, "venvs": s.venvs,
            "reparse_points": s.reparse_points, "unreadable": s.unreadable,
            "cloud_only": s.cloud_only, "cloud_only_bytes": s.cloud_only_bytes}


# --------------------------------------------------------------------------- dry run

_INSTALLS_SID = ("install", "replace")  # import session actions that put the zip's own session id here
_LOG_HEAD = 16 * 1024  # an import log's header (sid, new_sid, session_action) sits near its top


def session_imported(claude_dir: Path, sid: str) -> bool:
    """Ruling R47: True when a finished, not undone import on this machine installed session sid.

    That is an import log (``<claude>\\session-transfer\\imports\\<id>\\log.json``) with finished true
    and no undone, that installed sid as the zip's session (session_action install or replace) or as
    the new id of a copy (session_action copy, new_sid). Such a transcript came from a zip, so the
    export skill proposes no outside files from it on its own. Unreadable logs are skipped.
    """
    folder = Path(claude_dir).joinpath(*IMPORTS)
    try:
        with os.scandir(lp(folder)) as it:
            names = [e.name for e in it if e.is_dir(follow_symlinks=False)]
    except OSError:
        return False
    needle = sid.encode("ascii")
    for name in names:
        try:
            with open(lp(folder / name / "log.json"), "rb") as f:
                if needle not in f.read(_LOG_HEAD):  # cheap: most logs are about other sessions
                    continue
                f.seek(0)
                log = json.loads(f.read())
        except (OSError, ValueError, RecursionError):
            continue
        if not isinstance(log, dict) or log.get("finished") is not True or log.get("undone"):
            continue
        action = log.get("session_action")
        if (action in _INSTALLS_SID and log.get("sid") == sid) or (action == "copy" and log.get("new_sid") == sid):
            return True
    return False


def export_dry_run(env: Env, opts: ExportOptions) -> dict:
    """Everything the skill shows before exporting. Writes nothing.

    session_imported (R47): the session was installed here by an import (session_imported()), so its
    transcript, and the outside-file candidates read from it, came from a zip.

    cut (R52, transcript.CutPoint.summary): {kept_lines, total_lines, last_kept_prompt_time,
    human_prompts_after_cut}. The run_export result carries it too.

    cloud_only (I7): {files, bytes} of the files in OneDrive that are only in the cloud (project.cloud_only
    and cloud_only_bytes for the project folder alone). The dry run never opens them, which would download
    them; the export does.
    """
    ctx = _prepare(env, opts)
    col = _collect(env, opts, ctx, None, measure=True)
    # A home folder, drive root or profile ancestor is not zipped, nor is an untrusted launch folder
    # (R45), so files the session used there are outside files too.
    cand_root = ctx.launch if ctx.launch is not None and ctx.project_reason != "home-or-drive-root" \
        else env.claude_dir
    candidates = tr.external_candidates(ctx.loc.transcript, cand_root, env.claude_dir, home=env.home)
    # external_candidates compares path strings; the guard also sees junctions, symlinks, share
    # aliases and hard links, and a junction to the project or a folder holding it is caught resolved
    # (R34), so nothing the export would refuse is offered. An unsafe-path candidate (R45) is reported
    # as it is: the guard would look it up.
    guard = PrivateGuard(env.home, env.claude_dir)
    launch_keys = forms(ctx.launch) if ctx.launch is not None else set()
    candidates = [c for c in candidates if c.kind == tr.UNSAFE_PATH or not (
        guard.outside_private(c.path) or guard.in_claude_dir(c.path) or within(launch_keys, forms(c.path)))]
    project = {"included": ctx.project_included, "reason": ctx.project_reason, **_stats(col.project)}
    trees = (col.project, col.claude, col.external)
    return {
        "session": {
            "sid": ctx.sid,
            "title": ctx.title,
            "transcript": str(ctx.loc.transcript),
            "launch_folder": ctx.launch_str,
            "launch_folder_unverified": ctx.launch_unverified,
            "memory_folder": str(ctx.memory_dir) if ctx.memory_dir is not None else None,
        },
        "session_imported": session_imported(env.claude_dir, ctx.sid),
        "project": project,
        "claude": {"files": col.claude.files, "bytes": col.claude.bytes,
                   "unreadable": [i.src for i in col.unreadable if i.kind == "claude"]},
        "relocations": col.relocations,
        "unreadable": [i.src for i in col.unreadable],
        # I7: files in OneDrive that are not downloaded (project, Claude data and outside items). The dry run
        # never opens them; the export downloads them.
        "cloud_only": {"files": sum(t.cloud_only for t in trees), "bytes": sum(t.cloud_only_bytes for t in trees)},
        "repos": _repos(ctx, col),
        "enclosing_repo": ctx.enclosing,
        "candidates": [asdict(c) for c in candidates],
        "warnings": ctx.warnings + col.warnings,
        "suggested_name": ctx.suggested_name,
        "out": str(ctx.out),
        "cut_mode": ctx.cut_mode,
        "cut_after_uuid": ctx.cut.cut_after_uuid,
        "cut": ctx.cut.summary(),  # R52: what the zip's transcript holds, for the skill to show
    }


# --------------------------------------------------------------------------- steps 6-8


class _AddFailed(Exception):
    def __init__(self, item: Item):
        super().__init__(item.src)
        self.item = item


def _manifest(env: Env, opts: ExportOptions, ctx: _Ctx, col: Collector, mcp: list[str],
              warnings: list[str]) -> dict:
    return {
        "format": FORMAT,
        "format_version": FORMAT_VERSION,
        "tool_version": __version__,
        "created_at": _utc_stamp(datetime.now(UTC)),
        "exporter": {"username": env.username, "computer": env.computer,
                     "home": str(env.home), "claude_dir": str(env.claude_dir)},
        "source": {
            "sid": ctx.sid,
            "title": ctx.title,
            "launch_folder": ctx.launch_str,
            "launch_folder_unverified": ctx.launch_unverified,  # R45: text only, nothing reads it to act
            "folder_name": ctx.loc.project_dir.name,
            "memory_root": str(ctx.memory_root) if ctx.memory_root is not None else None,
            "memory_folder_name": ctx.memory_folder_name,
            "memory_included": ctx.memory_dir is not None,
            "project_included": ctx.project_included,
            "claude_version": col.claude_version,
            "cut_mode": ctx.cut_mode,
            "cut_after_uuid": ctx.cut.cut_after_uuid,
            "export_prompt_uuid": ctx.cut.export_prompt_uuid,
            "export_prompt_id": ctx.cut.export_prompt_id,
        },
        "options": {
            "session_only": not ctx.project_included,
            "session_only_requested": opts.session_only,
            "no_node_modules": opts.no_node_modules,
            "no_git": opts.no_git,
            "skip_unreadable": opts.skip_unreadable,
            "cut": opts.cut,
            "include_external": [os.path.abspath(str(p)) for p in opts.include_external],
        },
        "relocations": col.relocations,
        "excluded": col.excluded,
        "mcp_servers_used": mcp,
        "git": {"repos": _repos(ctx, col), "enclosing": ctx.enclosing},
        "warnings": warnings,
    }


_DISK_FULL = (112, 39)  # ERROR_DISK_FULL, ERROR_HANDLE_DISK_FULL
_NOT_FOUND = (2, 3, 15, 53, 67, 161)  # file, path, drive, network path, network name, bad path name
_IN_USE = (32, 33)  # sharing violation, lock violation


def write_reason(e: OSError, out: Path) -> str:
    """Ruling I6: why the zip at out could not be written, in plain words for the skill to show (a missing
    drive or folder, access denied, a full disk, ...), never the raw exception."""
    win = getattr(e, "winerror", None)
    folder = out.parent
    drive = os.path.splitdrive(os.path.abspath(str(out)))[0]
    if win in _DISK_FULL or e.errno == errno.ENOSPC:
        return f"the disk is full ({drive or folder})"
    if win == 21:
        return f"the drive {drive} is not ready (no disk in it?)"
    if win == 19:
        return f"the drive {drive} is write-protected"
    if win in _IN_USE:
        return f"another program has {out.name} or its folder open"
    if isinstance(e, FileNotFoundError) or win in _NOT_FOUND:
        if drive and not os.path.exists(drive + "\\"):
            return f"the drive {drive} is not there (removed, or never connected)"
        return f"the folder {folder} does not exist and could not be created"
    if isinstance(e, PermissionError) or win == 5:
        return f"access to {folder} is denied (a read-only or protected folder)"
    return f"{e.strerror or e} ({folder})"


def _cannot_write(e: OSError, out: Path) -> ExportError:
    return ExportError("cannot write the zip", [write_reason(e, out)])


def _write_zip(out: Path, col: Collector, skip: set[str], manifest_fn) -> list:
    try:
        zb = ZipBuilder(out)  # creates <zip>.partial
    except OSError as e:
        raise _cannot_write(e, out) from e
    with zb:
        for item in col.items:
            if item.arc in skip:
                continue
            try:
                zb.add_file(Path(item.src), item.arc, item.kind)
            except OSError as e:
                if readable(item.src):  # the source is fine: writing failed (disk full, output locked)
                    raise _cannot_write(e, out) from e
                raise _AddFailed(item) from e
        try:
            zb.finish(manifest_fn())  # the manifest, then the rename to the final name
        except OSError as e:
            raise _cannot_write(e, out) from e
        return list(zb.entries)


def _remove(path: Path) -> None:
    for delay in (0, 0.05, 0.1, 0.2, 0.4, 0.8):
        time.sleep(delay)
        try:
            os.unlink(lp(path))
            return
        except FileNotFoundError:
            return
        except OSError:
            continue


def _verify(out: Path, entries: list) -> None:
    """Reopen the zip: the safe-reader rules, every manifest entry's size and hash, and every CRC."""
    try:
        manifest = validate_zip(out)
        with zipfile.ZipFile(lp(out)) as zf:
            bad = zf.testzip()
        if bad is not None:
            raise UnsafeZipError(f"CRC mismatch in {bad!r}")
        listed = {e["path"]: (e["size"], e["sha256"]) for e in manifest["files"]}
        if listed != {e.path: (e.size, e.sha256) for e in entries}:
            raise UnsafeZipError("the manifest does not match the files written")
    except (UnsafeZipError, zipfile.BadZipFile, zlib.error, OSError, RuntimeError, ValueError) as e:
        _remove(out)
        raise ExportError("verification failed", [str(e)]) from e


def _write_note(env: Env, ctx: _Ctx, zip_name: str) -> Path:
    """The export note the round trip needs (spec 6.3 step 2, ruling R2). Never overwrites one."""
    folder = env.claude_dir.joinpath(*tr.EXPORT_NOTES)
    os.makedirs(lp(folder), exist_ok=True)
    now = datetime.now(UTC)
    note = {
        "sid": ctx.sid,
        "cut_after_uuid": ctx.cut.cut_after_uuid,
        "export_prompt_uuid": ctx.cut.export_prompt_uuid,
        "export_prompt_id": ctx.cut.export_prompt_id,
        "exported_at": _utc_stamp(now),
        "zip_name": zip_name,
    }
    stamp = now.strftime("%Y%m%d%H%M%S")
    tmp = folder / f".{ctx.sid}-{stamp}.{os.getpid()}.tmp"
    with open(lp(tmp), "wb") as f:
        f.write(json.dumps(note, ensure_ascii=False, indent=2).encode("utf-8"))
    n = 1
    path = folder / f"{ctx.sid}-{stamp}.json"
    while os.path.lexists(lp(path)):
        n += 1
        path = folder / f"{ctx.sid}-{stamp}-{n}.json"
    replace_with_retry(tmp, path)
    return path


def run_export(env: Env, opts: ExportOptions) -> dict:
    """Write and verify the zip; write the export note when the cut was last-prompt."""
    ctx = _prepare(env, opts)
    tmp = Path(tempfile.mkdtemp(prefix="claude-session-export-"))
    try:
        col = _collect(env, opts, ctx, tmp, measure=False)
        if col.unreadable and not opts.skip_unreadable:
            raise ExportError("unreadable files", [i.src for i in col.unreadable])
        skipped = [i.src for i in col.unreadable]
        for i in col.unreadable:
            col.exclude(i.arc, "unreadable")
        mcp = tr.mcp_servers_used(tmp / f"{ctx.sid}.jsonl")
        try:
            os.makedirs(lp(ctx.out.parent), exist_ok=True)
        except OSError as e:  # I6: a missing drive, a protected folder
            raise _cannot_write(e, ctx.out) from e

        def warnings() -> list[str]:
            return ctx.warnings + col.warnings + ([f"unreadable-skipped:{len(skipped)}"] if skipped else [])

        skip: set[str] = set()
        for _ in range(_ZIP_ATTEMPTS):
            try:
                entries = _write_zip(ctx.out, col, skip,
                                     lambda: _manifest(env, opts, ctx, col, mcp, warnings()))
                break
            except _AddFailed as f:
                # Readable a moment ago, not now (locked or deleted meanwhile). The builder has
                # already removed its .partial; start again without the file, or stop.
                if not opts.skip_unreadable:
                    raise ExportError("unreadable files", [f.item.src]) from f.__cause__
                skip.add(f.item.arc)
                skipped.append(f.item.src)
                col.exclude(f.item.arc, "unreadable")
        else:
            raise ExportError("unreadable files", skipped)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    _verify(ctx.out, entries)
    result_warnings = warnings()
    size = os.stat(lp(ctx.out)).st_size
    if size > WARN_BYTES:
        result_warnings.append("over-4gb")
    note = _write_note(env, ctx, ctx.out.name) if ctx.cut_mode == "last-prompt" else None
    return {
        "zip": str(ctx.out),
        "bytes": size,
        "files": len(entries),
        "warnings": result_warnings,
        "relocations": col.relocations,
        "excluded": col.excluded,
        "cut_after_uuid": ctx.cut.cut_after_uuid,
        "cut_mode": ctx.cut_mode,
        "cut": ctx.cut.summary(),  # R52
        "export_note": str(note) if note is not None else None,
    }
