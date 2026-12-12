"""Import plan (spec 6.4): decide everything an import would do, as a dry run that writes nothing.

build_plan validates the zip and reads it in place: the manifest, the transcript's uuids (streamed
from the entry), the memory files, and the config files of each .git it installs or fetches from
(ruling R48a: gitsafe reports what the import will take out of them). It never extracts and never
runs git against anything from the zip. On this machine it reads the destination (hashes of existing files, the identity of
existing repos through gitops), and the Claude dir (existing copies of the session, export notes,
the live-session registry). The resulting ImportPlan is complete: run_import (Task 10) executes it
without deciding anything again.

Paths inside the zip and the manifest use "/" (``rel`` values too); every ``target`` is an absolute
Path on this machine.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import stat
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable

from . import gitops, gitsafe
from . import transcript as tr
from .archive import UnsafeZipError, check_entry_name, open_member, validate_zip
from .env import Env, canonical_path, encode_folder_name, lp
from .liveness import is_live
from .pathmap import PathMap
from .priorcopy import PriorCopy, find_prior_copy, zip_identity
from .safetext import canonical_sid, launch_name_info, require_sid

SESSION_MODES = ("auto", "replace", "copy", "skip")
STATUSES = ("new", "identical", "incoming_extends", "existing_extends", "diverged")
SESSION_ACTIONS = ("install", "replace", "copy", "skip")
PROJECT_ACTIONS = ("write", "skip", "incoming", "blocked")
GIT_ACTIONS = ("install", "fetch", "skip-different", "skip-link", "not-included", "skip-home-root", "blocked",
               "skip-long-path", "skip-unsafe-git")
MEMORY_ACTIONS = ("write", "skip", "merge-index", "incoming")

# spec 6.4 table, "Default (auto)" column.
_AUTO_ACTION = {
    "new": "install",
    "identical": "skip",
    "incoming_extends": "replace",
    "existing_extends": "skip",
    "diverged": "copy",
}
_PROJECT = "project/"
_MEMORY = "claude/memory/"
_INDEX = "memory.md"
_CHUNK = 1024 * 1024
_FOLDER_NAME_RE = re.compile(r"[A-Za-z0-9-]+")  # what encode_folder_name produces
_DRIVE_ROOT_RE = re.compile(r"[a-z]:")  # a normcased drive root without its backslash
_DRIVE_ROOT_TEXT = re.compile(r"[A-Za-z]:[\\/]*")  # a drive root as a manifest writes it: C:\, C:/ or C:
# Ruling R22: project files that can make Claude Code run something for the importer later.
_EXEC_FILES = frozenset({".mcp.json"})
_EXEC_CLAUDE_FILES = frozenset({"settings.json", "settings.local.json"})
_EXEC_CLAUDE_DIRS = frozenset({"hooks", "commands", "agents", "skills"})


# --------------------------------------------------------------------------- status


def session_status(existing: set[str] | None, incoming: set[str], tail: set[str]) -> str:
    """Spec 6.4 session-ID status. existing is None when the session is absent here.

    tail (the existing copy's export turn, from this machine's export note) is removed from
    existing before comparing, except that an exact match is identical whatever the note says.
    """
    if existing is None:
        return "new"
    if existing == incoming:
        return "identical"
    mine = existing - tail
    if mine == incoming:
        return "identical"
    if mine < incoming:
        return "incoming_extends"
    if incoming < mine:
        return "existing_extends"
    return "diverged"


# --------------------------------------------------------------------------- plan


@dataclass
class ImportPlan:
    manifest: dict
    dest: Path  # canonical_path(dest): the exact string used for cwd, folder names and resume
    staging: Path  # env.staging_root / import_id; only a path, nothing is created
    label: str  # for refs/remotes/import-<label>/*; defaults to the exporter's username
    status: str  # STATUSES
    # Every copy of the session on this machine; when `prior` is set, the earlier copy of this zip instead.
    existing: list[tr.SessionLocation]
    live: bool
    sid: str
    new_sid: str | None  # set when session_action is "copy"
    target_project_dir: Path
    memory_dir: Path
    pathmap_pairs: list[tuple[str, str]]  # spec 6.4 order; PathMap drops duplicates and keeps identities only to shadow
    # {rel, action, target, arc, size, sha256, mtime_ns}; "incoming" also has "original".
    project_actions: list[dict]
    # {rel, action, target (the .git path), kind, included, head_branch, origin, dirty};
    # "install"/"fetch" add arc_prefix, files (manifest entries under it that the import keeps) and
    # sanitized (R48a: {removed_files, dropped_config_keys}, warning "git-sanitized:<rel>" when either
    # is non-empty); "fetch" adds refs. R50c: "skip-link" whenever the zip holds project/<rel>/.git as a
    # file, and "skip-unsafe-git" (warning "git-unsafe-source:<rel>") when it holds no .git/HEAD.
    git_actions: list[dict]
    # {rel, action, target, arc, size, sha256, mtime_ns}; "merge-index" adds lines, "incoming" original.
    memory_actions: list[dict]
    warnings: list[str]
    # <repo rel>/.git/hooks/* and <repo rel>/.git/modules/**/hooks/* a restored .git brings (I5); also in
    # executable_config.
    hooks: list[str] = field(default_factory=list)
    zip_path: Path | None = None
    import_id: str = ""
    session_mode: str = "auto"  # as asked
    session_action: str = "install"  # as resolved: SESSION_ACTIONS
    memory_root: Path | None = None
    compared: Path | None = None  # the existing transcript compared (the largest copy)
    incoming_only: int = 0  # uuids only the zip has (after the export tail is left out)
    existing_only: int = 0  # uuids only the existing copy has
    venvs: list[str] = field(default_factory=list)  # project-relative folders left out as virtualenvs
    mcp_servers_used: list[str] = field(default_factory=list)
    # Ruling R22: rels the import writes or installs that can run code for the importer later
    # (Claude settings, .mcp.json, .claude hooks/commands/agents/skills, installed .git/config and, I5, the
    # installed repos' git hooks).
    executable_config: list[str] = field(default_factory=list)
    # Ruling R26: sha256 of the zip's manifest.json bytes (run_import logs it), and the copy an earlier
    # import of this same zip already made here. With a prior copy the session resolves to status
    # "identical", action "skip", new_sid None, and the copy's own sid is prior.sid.
    zip_identity: str = ""
    prior: PriorCopy | None = None
    # Ruling R52: when this machine's export note for the session was used, how many records of the compared
    # copy its export tail left out of the comparison (0 if the note's export prompt is not in that copy).
    # None when no note was used (no existing copy, no note, or an earlier copy of this zip stands in).
    tail_records: int | None = None
    # Disk space (final review): every byte the import writes (the staging copy of the whole zip, the project
    # files and git, the Claude data), and per volume what lands there and its free space (disk_needs). Warning
    # "low-disk-space" when a volume has less free than its bytes plus 10%.
    write_bytes: int = 0
    volumes: list[dict] = field(default_factory=list)


# --------------------------------------------------------------------------- manifest


@dataclass
class _Source:
    sid: str
    transcript_arc: str
    launch: str | None  # None: the exporter could not verify its launch folder (R45), a session-only zip
    folder_name: str
    memory_folder_name: str
    old_claude: str
    old_home: str
    username: str
    relocations: list[dict]
    repos: list[dict]
    files: list[dict]


def _text(obj, key: str, where: str) -> str:
    v = obj.get(key) if isinstance(obj, dict) else None
    if not isinstance(v, str) or not v:
        raise UnsafeZipError(f"manifest {where}.{key} is missing or not a string")
    return v


def _safe_rel(rel: str, what: str) -> None:
    try:
        check_entry_name(rel)
    except UnsafeZipError as e:
        raise UnsafeZipError(f"manifest {what} {rel!r} is not a safe relative path: {e}") from None


def _read_source(manifest: dict) -> _Source:
    """The manifest fields the plan turns into paths, checked (validate_zip checks only files[])."""
    source, exporter = manifest.get("source"), manifest.get("exporter")
    # Ruling R36: the id names files and folders and goes into commands: a UUID, lower-cased, or refused.
    sid = require_sid(_text(source, "sid", "source"))
    names: dict[str, str] = {}
    for key in ("folder_name", "memory_folder_name"):
        v = _text(source, key, "source")
        if not _FOLDER_NAME_RE.fullmatch(v):
            raise UnsafeZipError(f"manifest source.{key} {v!r} is not a Claude Code folder name")
        names[key] = v
    username = exporter.get("username") if isinstance(exporter, dict) else None

    files = manifest["files"]  # shape-checked by validate_zip
    for f in files:
        top = f["path"].split("/", 1)[0]
        if top != f["kind"]:
            raise UnsafeZipError(f"manifest entry {f['path']!r} has kind {f['kind']!r} but lies under {top!r}/")
    transcript_arc = f"claude/transcript/{sid}.jsonl"
    if transcript_arc.casefold() not in {f["path"].casefold() for f in files}:
        raise UnsafeZipError(f"the zip has no transcript for session {sid} ({transcript_arc})")

    relocations = manifest.get("relocations") or []
    if not isinstance(relocations, list):
        raise UnsafeZipError("manifest relocations is not a list")
    for r in relocations:
        if not isinstance(r, dict):
            raise UnsafeZipError("manifest relocation entry is not an object")
        _text(r, "old_abs", "relocations[]")
        _safe_rel(_text(r, "new_rel", "relocations[]").replace("\\", "/"), "relocation new_rel")

    git = manifest.get("git") or {}
    repos = git.get("repos") if isinstance(git, dict) else None
    if repos is None:
        repos = []
    if not isinstance(repos, list):
        raise UnsafeZipError("manifest git.repos is not a list")
    seen: set[str] = set()
    for r in repos:
        if not isinstance(r, dict) or not isinstance(r.get("rel"), str):
            raise UnsafeZipError("manifest git repo entry has no string rel")
        rel = r["rel"]
        if rel != ".":
            _safe_rel(rel, "git repo rel")
            if any(c.casefold() == ".git" for c in rel.split("/")):
                raise UnsafeZipError(f"manifest git repo rel {rel!r} is inside a .git folder")
        if r.get("kind") not in ("dir", "link"):
            raise UnsafeZipError(f"manifest git repo {rel!r} has an unknown kind {r.get('kind')!r}")
        roots = r.get("root_commits")
        if roots is not None and not (isinstance(roots, list) and all(isinstance(c, str) for c in roots)):
            raise UnsafeZipError(f"manifest git repo {rel!r} has invalid root_commits")
        if r.get("origin") is not None and not isinstance(r.get("origin"), str):
            raise UnsafeZipError(f"manifest git repo {rel!r} has an invalid origin")
        if rel.casefold() in seen:
            raise UnsafeZipError(f"manifest lists git repo {rel!r} twice")
        seen.add(rel.casefold())

    # R45: null or missing when the exporter's transcript named no launch folder it could verify. The zip
    # is then session-only; launch_folder_unverified (text) is never read.
    launch = _text(source, "launch_folder", "source") if source.get("launch_folder") is not None else None

    return _Source(
        sid=sid,
        transcript_arc=transcript_arc,
        launch=launch,
        folder_name=names["folder_name"],
        memory_folder_name=names["memory_folder_name"],
        old_claude=_text(exporter, "claude_dir", "exporter"),
        old_home=_text(exporter, "home", "exporter"),
        username=username if isinstance(username, str) else "",
        relocations=relocations,
        repos=repos,
        files=files,
    )


# --------------------------------------------------------------------------- small helpers


def _key(p: Path) -> str:
    return os.path.normcase(str(p))


def _size(path: Path) -> int:
    try:
        return os.stat(lp(path)).st_size
    except OSError:
        return -1


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(lp(path), "rb") as f:
        while chunk := f.read(_CHUNK):
            h.update(chunk)
    return h.hexdigest()


def _read_bytes(path: Path) -> bytes | None:
    """The file's bytes; None when it is not a regular file or cannot be read."""
    try:
        if not stat.S_ISREG(os.stat(lp(path)).st_mode):
            return None
        with open(lp(path), "rb") as f:
            return f.read()
    except OSError:
        return None


def _in_git(rel: str) -> bool:
    return any(c.casefold() == ".git" for c in rel.split("/"))


def _strip_lp(s: str) -> str:
    if s.startswith("\\\\?\\UNC\\"):
        return "\\\\" + s[len("\\\\?\\UNC\\"):]
    if s.startswith("\\\\?\\"):
        return s[len("\\\\?\\"):]
    return s


def _real(p: Path | str) -> str:
    """os.path.realpath through \\\\?\\ (junctions and symlinks resolved; a missing tail kept)."""
    try:
        return _strip_lp(os.path.realpath(lp(p)))
    except (OSError, ValueError):
        return os.path.abspath(str(p))


def _norm(p: Path | str) -> str:
    return os.path.normcase(os.path.normpath(str(p))).rstrip("\\")


def _within(child: str, parent: str) -> bool:
    """Both _norm()ed: child is parent or below it, on component boundaries."""
    return child == parent or child.startswith(parent + "\\")


def _home_or_drive_root(dest: Path, home: Path) -> bool:
    """dest is home, an ancestor of home, or a drive root, as written or resolved (ruling R21)."""
    homes = {_norm(home), _norm(_real(home))}
    for d in {_norm(dest), _norm(_real(dest))}:
        if _DRIVE_ROOT_RE.fullmatch(d) or any(_within(h, d) for h in homes):
            return True
    return False


class _Private:
    """Ruling R21: targets the import must never write: anything at or under the importer's Claude
    dir, and home\\.claude.json / .claude.json.backup. Each target is checked as written and as
    resolved (a folder on the way may be a junction or symlink), case-insensitively."""

    def __init__(self, env: Env) -> None:
        self._dirs = {_norm(env.claude_dir), _norm(_real(env.claude_dir))}
        files = [env.home / ".claude.json", env.home / ".claude.json.backup"]
        self._files = {_norm(f) for f in files} | {_norm(_real(f)) for f in files}
        self._parents: dict[str, str] = {}

    def refused(self, target: Path) -> bool:
        k = _key(target.parent)
        parent = self._parents.get(k)
        if parent is None:
            parent = self._parents[k] = _real(target.parent)
        forms = {_norm(target), _norm(os.path.join(parent, target.name))}
        if os.path.lexists(lp(target)):
            forms.add(_norm(_real(target)))  # the target itself may be a link
        return any(_within(f, d) for f in forms for d in self._dirs) or bool(forms & self._files)


def _executable_config(rel: str) -> bool:
    """Ruling R22, at any depth: .mcp.json, .claude/settings(.local).json, .claude/<hooks|commands|
    agents|skills>/..., compared case-insensitively."""
    parts = [p.casefold() for p in rel.split("/")]
    if parts[-1] in _EXEC_FILES:
        return True
    if len(parts) >= 2 and parts[-2] == ".claude" and parts[-1] in _EXEC_CLAUDE_FILES:
        return True
    return any(parts[i] == ".claude" and parts[i + 1] in _EXEC_CLAUDE_DIRS for i in range(len(parts) - 2))


def _zip_uuids(zip_path: Path, arc: str) -> set[str]:
    """transcript.message_uuids, streamed from the zip entry instead of a file."""
    out: set[str] = set()
    with open_member(zip_path, arc) as f:
        for raw in f:
            try:
                obj = json.loads(raw)
            except (ValueError, RecursionError):
                continue
            if isinstance(obj, dict):
                u = obj.get("uuid")
                if isinstance(u, str) and u:
                    out.add(u)
    return out


def _read_member(zip_path: Path, arc: str) -> bytes:
    with open_member(zip_path, arc) as f:
        return f.read()


def _mapped(data: bytes, pm: PathMap) -> bytes:
    """What jsonl.rewrite_text_file writes for these bytes: mapped UTF-8 text, else the bytes."""
    try:
        text = data.decode("utf-8")  # strict; a BOM survives as U+FEFF
    except UnicodeDecodeError:
        return data
    return pm.map_text(text).encode("utf-8")


# --------------------------------------------------------------------------- session id


def _export_tail(claude_dir: Path, sid: str, transcript: Path) -> set[str] | None:
    """The existing copy's export dialogue, from the newest export note (rulings R33, R37): from the
    export prompt up to the first sign of later work after the note's exported_at. None when no note
    with an export prompt was used."""
    note = tr.newest_export_note(claude_dir, sid)
    if note is None:
        return None
    prompt_uuid, prompt_id = note.get("export_prompt_uuid"), note.get("export_prompt_id")
    at = note.get("exported_at")
    if not isinstance(prompt_uuid, str) or not prompt_uuid:
        return None
    return tr.export_tail_uuids(transcript, prompt_uuid, at if isinstance(at, str) else None,
                                export_prompt_id=prompt_id if isinstance(prompt_id, str) and prompt_id else None)


def _session_action(status: str, mode: str) -> str:
    if mode == "auto":
        return _AUTO_ACTION[status]
    if mode == "replace" and status == "new":
        return "install"  # nothing to replace
    return mode


# --------------------------------------------------------------------------- git and memory root


def _git_actions(src: _Source, zip_path: Path, dest: Path, label: str, private: _Private, home_root: bool,
                 home: Path, warnings: list[str]) -> tuple[list[dict], list[str]]:
    actions: list[dict] = []
    hooks: list[str] = []
    entries = {f["path"].casefold() for f in src.files}
    for r in src.repos:
        rel = r["rel"]
        base = dest if rel == "." else dest / Path(rel)
        prefix = f"{_PROJECT}.git/" if rel == "." else f"{_PROJECT}{rel}/.git/"
        included = r.get("included") is True
        if not included:
            action = "not-included"
        elif r["kind"] == "link" or prefix.rstrip("/").casefold() in entries:
            # A worktree/submodule link names a gitdir on the exporter's machine. R50c: the zip's own entries
            # decide, not the manifest: a project/<rel>/.git FILE is a link whatever git.repos says.
            action = "skip-link"
        elif (prefix + "HEAD").casefold() not in entries:
            # R50c: without HEAD the zip's .git is no repository; git-upload-pack would look beside it.
            action = "skip-unsafe-git"
            warnings.append(f"git-unsafe-source:{rel}")
        elif home_root if rel == "." else _home_or_drive_root(base, home):
            # R21/R23: a .git at home (or above, or a drive root) would change the memory root of
            # every project below it. A nested repo base counts too, resolved: dest\h may be a
            # junction to home. (For "." the bare dest-is-home-or-drive-root warning is already set.)
            action = "skip-home-root"
            if rel != ".":
                warnings.append(f"dest-is-home-or-drive-root:{rel}")
        elif private.refused(base / ".git"):
            action = "blocked"
            warnings.append(f"blocked-claude-dir:{prefix[len(_PROJECT):].rstrip('/')}")
        elif os.path.lexists(lp(base / ".git")):
            if gitops.is_long(base):
                # R27: git cannot run against a repo this deep, so it can neither be compared nor
                # fetched into. Its files still come in (as project files do); the .git stays as is.
                action = "skip-long-path"
                warnings.append(f"git-long-path:{rel}")
            else:
                # Reads the destination repo only (root commits, origin); never the zip's .git.
                action = "fetch" if gitops.same_repo(r, base) else "skip-different"
        else:
            action = "install"
        dirty = r.get("dirty")  # R48b: None ("could not be told") stays None, never "clean"
        d = {"rel": rel, "action": action, "target": base / ".git", "kind": r["kind"], "included": included,
             "head_branch": r.get("head_branch"), "origin": r.get("origin"),
             "dirty": dirty if isinstance(dirty, bool) else None}
        if action in ("install", "fetch"):
            folded = prefix.casefold()
            members = [f["path"] for f in src.files if f["path"].casefold().startswith(folded)]
            # R48a: what the import takes out of this .git before installing it or fetching from it,
            # read from the zip in place by the same code the importer runs on the staged copy.
            sanitized = gitsafe.zip_report(zip_path, {p[len(prefix):]: p for p in members})
            d["arc_prefix"] = prefix
            d["files"] = len(members) - len(sanitized["removed_files"])
            d["sanitized"] = sanitized
            if sanitized["removed_files"] or sanitized["dropped_config_keys"]:
                warnings.append(f"git-sanitized:{rel}")
            if action == "fetch":
                d["refs"] = f"refs/remotes/import-{gitops.ref_label(label)}/*"
            else:
                # I5: the .git's own hooks and those of its submodule git dirs (.git/modules/**/hooks).
                hooks += [prefix[len(_PROJECT):] + h for h in gitsafe.hook_files(p[len(prefix):] for p in members)]
        if action == "skip-different":
            warnings.append(f"git-different-repo:{rel}")
        actions.append(d)
    return actions, sorted(hooks)


def _memory_root(dest: Path, warnings: list[str]) -> Path:
    """gitops.memory_root as it will be once dest exists (no root .git installed there)."""
    if os.path.isdir(lp(dest)):
        return gitops.memory_root(dest, warnings)
    anc = dest.parent
    while not os.path.isdir(lp(anc)):
        if anc.parent == anc:
            return dest
        anc = anc.parent
    # dest will be created below anc: inside anc's repo, if anc is in one (and git's answer about it can
    # be trusted, R48c; otherwise dest is its own memory root, as memory_root falls back to the launch folder).
    if gitops.repo_root(anc) is None:
        return dest
    return gitops.memory_root(anc, warnings)


# --------------------------------------------------------------------------- path map


def _pairs(src: _Source, env: Env, dest: Path, target_project_dir: Path, memory_dir: Path,
           new_sid: str | None) -> list[tuple[str, str]]:
    """Spec 6.4 "Path map", in its order: old (exporter's machine) -> new (this machine)."""
    old_projects = Path(src.old_claude) / "projects"
    pairs = [(r["old_abs"], str(dest / Path(r["new_rel"]))) for r in src.relocations]
    if new_sid:
        pairs.append((str(old_projects / src.folder_name / src.sid), str(target_project_dir / new_sid)))
    # Ruling R20: when the old launch folder was its own memory root, pair 3 (same old prefix as
    # pair 4) would send old memory paths to <target_project_dir>\memory; this longer pair wins.
    pairs.append((str(old_projects / src.memory_folder_name / "memory"), str(memory_dir)))
    pairs.append((str(old_projects / src.folder_name), str(target_project_dir)))
    pairs.append((str(old_projects / src.memory_folder_name), str(memory_dir.parent)))
    pairs.append((src.old_claude, str(env.claude_dir)))
    # R45: a session-only zip without a launch folder has no such pair. Nor has a drive-root launch folder
    # (final review): C:\ -> dest would rewrite every C:\ path in the session.
    if src.launch is not None and not _DRIVE_ROOT_TEXT.fullmatch(src.launch):
        pairs.append((src.launch, str(dest)))
    pairs.append((src.old_home, str(env.home)))
    return pairs


# --------------------------------------------------------------------------- files


def _project_incoming_name(name: str, n: int) -> str:
    return f"{name}.incoming" if n == 1 else f"{name}.incoming-{n}"


def _memory_incoming_name(name: str, n: int) -> str:
    suffix = ".incoming" if n == 1 else f".incoming-{n}"
    stem, ext = os.path.splitext(name)
    if ext.lower() == ".md":
        return f"{stem}{suffix}{ext}"
    return f"{name}{suffix}"


def _incoming_slot(target: Path, claimed: set[str], name_of: Callable[[str, int], str],
                   holds_incoming: Callable[[Path], bool]) -> tuple[str, Path]:
    """Where a differing incoming copy goes: the first free .incoming name beside target.

    A name another action of this plan writes is never used. An existing copy that already holds
    the incoming content (an earlier import of this zip) means there is nothing to do: ("skip", it).
    """
    n = 1
    while True:
        cand = target.with_name(name_of(target.name, n))
        k = _key(cand)
        if k not in claimed:
            if not os.path.lexists(lp(cand)):
                claimed.add(k)
                return "incoming", cand
            if holds_incoming(cand):
                return "skip", cand
        n += 1


def _file_state(path: Path, size: int, sha256: str) -> str:
    """"missing", "same", "different" or "unreadable" compared with a manifest entry."""
    p = lp(path)
    if not os.path.lexists(p):
        return "missing"
    try:
        st = os.stat(p)
    except OSError:
        return "unreadable"
    if not stat.S_ISREG(st.st_mode) or st.st_size != size:
        return "different"
    try:
        return "same" if _sha256(path) == sha256 else "different"
    except OSError:
        return "unreadable"


class _Parents:
    """Can a file be created in this folder? Yes if it is a folder, or missing below one."""

    def __init__(self) -> None:
        self._cache: dict[str, bool] = {}

    def ok(self, folder: Path) -> bool:
        k = _key(folder)
        hit = self._cache.get(k)
        if hit is not None:
            return hit
        p = lp(folder)
        if os.path.isdir(p):
            result = True
        elif os.path.lexists(p) or folder.parent == folder:
            result = False  # a file (or something else) is in the way, or no such drive
        else:
            result = self.ok(folder.parent)
        self._cache[k] = result
        return result


def _entry(rel: str, action: str, target: Path, f: dict) -> dict:
    return {"rel": rel, "action": action, "target": target, "arc": f["path"], "size": f["size"],
            "sha256": f["sha256"], "mtime_ns": f["mtime_ns"]}


def _project_actions(files: list[dict], dest: Path, private: _Private, warnings: list[str],
                     home: Path | None = None) -> list[dict]:
    """Spec 6.4 "Project files": every project/ entry outside any .git.

    home is given when dest is not home itself: a target whose resolved parent folder is the
    importer's home (a junction inside dest points there) is blocked (R23).
    """
    home_key = _norm(_real(home)) if home is not None else None
    resolved_parents: dict[str, str] = {}
    entries = []
    for f in files:
        if f["kind"] != "project":
            continue
        rel = f["path"][len(_PROJECT):]
        if _in_git(rel):
            continue  # .git folders are git's business; a .git link file is never written
        entries.append((rel, f, dest / Path(rel)))
    claimed = {_key(target) for _rel, _f, target in entries}
    parents = _Parents()
    out: list[dict] = []
    for rel, f, target in entries:
        if private.refused(target):  # ruling R21; its .incoming sibling would sit there too
            warnings.append(f"blocked-claude-dir:{rel}")
            out.append(_entry(rel, "blocked", target, f))
            continue
        if home_key is not None:
            pk = _key(target.parent)
            real_parent = resolved_parents.get(pk)
            if real_parent is None:
                real_parent = resolved_parents[pk] = _norm(_real(target.parent))
            if real_parent == home_key:
                warnings.append(f"blocked-home-root:{rel}")
                out.append(_entry(rel, "blocked", target, f))
                continue
        if not parents.ok(target.parent):
            warnings.append(f"blocked-by-file:{rel}")
            out.append(_entry(rel, "blocked", target, f))
            continue
        state = _file_state(target, f["size"], f["sha256"])
        if state == "missing":
            out.append(_entry(rel, "write", target, f))
        elif state == "same":
            out.append(_entry(rel, "skip", target, f))
        else:
            if state == "unreadable":
                warnings.append(f"unreadable-target:{rel}")
            action, slot = _incoming_slot(
                target, claimed, _project_incoming_name,
                lambda p, f=f: _file_state(p, f["size"], f["sha256"]) == "same")
            d = _entry(rel, action, slot, f)
            if action == "incoming":
                d["original"] = target
            out.append(d)
    return out


def memory_index_missing_lines(existing: str, incoming: str) -> list[str]:
    """Lines of the incoming MEMORY.md that the existing one lacks, in order, each once.

    Lines compare without trailing whitespace and line endings; blank lines and a leading BOM are
    ignored. run_import appends exactly these lines when it merges the index.
    """
    have = {line.rstrip() for line in existing.lstrip("\ufeff").splitlines()}
    out: list[str] = []
    seen: set[str] = set()
    for line in incoming.lstrip("\ufeff").splitlines():
        s = line.rstrip()
        if not s.strip() or s in have or s in seen:
            continue
        seen.add(s)
        out.append(line)
    return out


def _memory_actions(zip_path: Path, files: list[dict], memory_dir: Path, pm: PathMap,
                    warnings: list[str]) -> list[dict]:
    """Spec 6.4 "Memory". Incoming text is compared after path mapping, as it will be written."""
    entries = []
    folded = _MEMORY.casefold()
    for f in files:
        if f["kind"] == "claude" and f["path"].casefold().startswith(folded):
            rel = f["path"][len(_MEMORY):]
            entries.append((rel, f, memory_dir / Path(rel)))
    claimed = {_key(target) for _rel, _f, target in entries}
    out: list[dict] = []
    for rel, f, target in entries:
        if not os.path.lexists(lp(target)):
            out.append(_entry(rel, "write", target, f))
            continue
        incoming = _mapped(_read_member(zip_path, f["path"]), pm)
        existing = _read_bytes(target)
        if existing == incoming:
            out.append(_entry(rel, "skip", target, f))
            continue
        if existing is None and os.path.isfile(lp(target)):
            warnings.append(f"unreadable-memory:{rel}")
        if rel.casefold() == _INDEX and existing is not None:
            try:
                missing = memory_index_missing_lines(existing.decode("utf-8"), incoming.decode("utf-8"))
            except UnicodeDecodeError:
                missing = None
            if missing is not None:
                d = _entry(rel, "merge-index" if missing else "skip", target, f)
                if missing:
                    d["lines"] = len(missing)
                out.append(d)
                continue
        action, slot = _incoming_slot(target, claimed, _memory_incoming_name,
                                      lambda p, data=incoming: _read_bytes(p) == data)
        d = _entry(rel, action, slot, f)
        if action == "incoming":
            d["original"] = target
        out.append(d)
    return out


# --------------------------------------------------------------------------- build


def _venvs(manifest: dict) -> tuple[list[str], bool]:
    """(the virtualenv folders to recreate, whether an unsafe one was dropped), project-relative.

    Ruling R36: a venv exclusion's path must be project/<rel>, and check_entry_name must accept it
    (no "..", not absolute, no drive letter, no backslash). The report tells the user to recreate
    these folders, so nothing else is listed.
    """
    out: list[str] = []
    dropped = False
    excluded = manifest.get("excluded")
    for e in excluded if isinstance(excluded, list) else []:
        if not (isinstance(e, dict) and e.get("reason") == "venv"):
            continue
        path = e.get("path")
        try:
            if not isinstance(path, str) or not path.startswith(_PROJECT):
                raise UnsafeZipError("not a path inside project/")
            check_entry_name(path)
        except UnsafeZipError:
            dropped = True
            continue
        out.append(path[len(_PROJECT):])
    return out, dropped


def _mcp(manifest: dict) -> list[str]:
    servers = manifest.get("mcp_servers_used")
    return [s for s in servers if isinstance(s, str) and s] if isinstance(servers, list) else []


_DISK_MARGIN = 1.1  # final review: warn when a volume's free space is below what lands there plus 10%


def _nearest_folder(p: Path) -> Path | None:
    """p, or its nearest ancestor that is an existing folder (dest may not exist yet); None if none does."""
    while not os.path.isdir(lp(p)):
        if p.parent == p:
            return None
        p = p.parent
    return p


def disk_needs(needs: list[tuple[Path, int]]) -> tuple[list[dict], bool]:
    """Ruling (final review), the import's disk space: needs lists (where bytes are written, how many). Bytes
    landing on one volume (the same st_dev, so a folder mounted from another volume counts there) are added up
    and compared with that volume's free space (shutil.disk_usage). Returns ([{volume, write_bytes, free_bytes}]
    in first-seen order, whether any volume has less free than its bytes plus 10%). A volume whose free space
    cannot be read has free_bytes None and never counts as short."""
    volumes: dict[int, dict] = {}
    for where, n in needs:
        folder = _nearest_folder(Path(where))
        if folder is None:
            continue
        try:
            dev = os.stat(lp(folder)).st_dev
        except OSError:
            continue
        v = volumes.get(dev)
        if v is None:
            try:
                free: int | None = shutil.disk_usage(lp(folder)).free
            except (OSError, ValueError):
                free = None
            v = volumes[dev] = {"volume": os.path.splitdrive(str(folder))[0] or str(folder), "write_bytes": 0,
                                "free_bytes": free}
        v["write_bytes"] += n
    rows = list(volumes.values())
    low = any(v["free_bytes"] is not None and v["free_bytes"] < v["write_bytes"] * _DISK_MARGIN for v in rows)
    return rows, low


def build_plan(env: Env, zip_path: Path, dest: Path, *, session_mode: str = "auto",
               label: str | None = None, new_sid: str | None = None) -> ImportPlan:
    """Validate the zip and decide every action of the import. Writes nothing (spec 6.4).

    new_sid is the session id a copy gets (default: a fresh uuid4); giving one also leaves out the
    earlier-copy check below.

    Earlier copy (ruling R26): when the session would be installed as a copy, but an earlier import
    of this same zip already made a copy that is still here (priorcopy.find_prior_copy), the plan
    says so instead of making a second one: status "identical", session_action "skip", new_sid None,
    ``existing`` the earlier copy, ``prior`` set, and the warning ``already-imported-as:<sid>``. Paths
    in memory files map to the earlier copy's session folder.
    """
    if session_mode not in SESSION_MODES:
        raise ValueError(f"unknown session mode {session_mode!r} (expected one of {', '.join(SESSION_MODES)})")
    if new_sid is not None and canonical_sid(new_sid) != new_sid:  # becomes a file and folder name
        raise ValueError(f"new_sid {new_sid!r} is not a canonical uuid")
    zip_path = Path(zip_path)
    manifest = validate_zip(zip_path)
    src = _read_source(manifest)
    dest = canonical_path(Path(dest))
    if os.path.lexists(lp(dest)) and not os.path.isdir(lp(dest)):
        raise ValueError(f"the destination is not a folder: {dest}")
    label = label or src.username or "import"
    sid = src.sid
    warnings: list[str] = []
    if isinstance(manifest.get("warnings"), list) and "launch-folder-guessed" in manifest["warnings"]:
        warnings.append("launch-folder-guessed")  # older zips (before R45)
    if src.launch is None:
        warnings.append("launch-folder-unverified")  # R45: old paths under it stay as they are
    if launch_name_info(src.launch).unsafe:  # R36: not refused, the import does not depend on the name
        warnings.append("unsafe-launch-name")
    home_root = _home_or_drive_root(dest, env.home)
    if home_root:
        warnings.append("dest-is-home-or-drive-root")
    private = _Private(env)

    # Session id status (spec 6.4 table), from uuids streamed out of the zip.
    incoming = _zip_uuids(zip_path, src.transcript_arc)
    target_project_dir = env.claude_dir / "projects" / encode_folder_name(str(dest))
    existing = tr.find_sessions(env.claude_dir, sid)
    # Also probe the destination's own transcript directly, through \\?\ (its path is often past
    # 259 characters): a copy missed here would read "new" and be overwritten.
    direct = target_project_dir / f"{sid}.jsonl"
    if os.path.isfile(lp(direct)) and all(_key(x.transcript) != _key(direct) for x in existing):
        existing.append(tr.SessionLocation(sid, direct, target_project_dir, target_project_dir / sid))
    existing_set: set[str] | None = None
    tail: set[str] = set()
    tail_records: int | None = None
    compared: Path | None = None
    if existing:
        if len(existing) > 1:
            warnings.append(f"session-in-several-folders:{len(existing)}")
        compared = max(existing, key=lambda loc: _size(loc.transcript)).transcript
        existing_set = tr.message_uuids(compared)
        noted = _export_tail(env.claude_dir, sid, compared)
        if noted is not None:  # R52: how many of the existing copy's records the comparison leaves out
            tail = noted
            tail_records = len(noted & existing_set)
        for loc in existing:
            if _key(loc.project_dir) != _key(target_project_dir):
                warnings.append(f"existing-other-folder:{loc.project_dir}")
    status = session_status(existing_set, incoming, tail)
    incoming_only = existing_only = 0
    if existing_set is not None:
        mine = existing_set if existing_set == incoming else existing_set - tail
        incoming_only, existing_only = len(incoming - mine), len(mine - incoming)
    live = is_live(env.claude_dir, sid)
    session_action = _session_action(status, session_mode)
    # Ruling R26: this zip was already installed here as a copy, and that copy is still here. It is the
    # copy this import would make, so the session counts as identical to it: no second copy.
    identity = zip_identity(zip_path)
    prior = find_prior_copy(env, identity, sid) if session_action == "copy" and new_sid is None else None
    if prior is not None:
        status, session_action, new_sid = "identical", "skip", None
        existing, compared, incoming_only, existing_only = list(prior.locations), None, 0, 0
        tail_records = None
    elif session_action == "copy":
        new_sid = new_sid or str(uuid.uuid4())
    else:
        new_sid = None
    if session_action == "replace" and live:
        warnings.append("replace-refused-live")  # run_import raises; the skill explains

    # Git first: whether a root .git is installed at dest decides the memory root.
    git_actions, hooks = _git_actions(src, zip_path, dest, label, private, home_root, env.home, warnings)
    if any(g["rel"] == "." and g["action"] == "install" for g in git_actions):
        memory_root = dest
    else:
        memory_root = _memory_root(dest, warnings)
    memory_dir = env.claude_dir / "projects" / encode_folder_name(str(memory_root)) / "memory"

    # The session folder of the copy this import makes, or of the earlier one it stands in for.
    pairs = _pairs(src, env, dest, target_project_dir, memory_dir, prior.sid if prior is not None else new_sid)
    project_actions = _project_actions(src.files, dest, private, warnings, None if home_root else env.home)
    memory_actions = _memory_actions(zip_path, src.files, memory_dir, PathMap(pairs), warnings)

    # Ruling R22: listed for the skill to show, not blocked (they are part of the project's state).
    listed = {f["path"].casefold() for f in src.files}
    executable = [x["rel"] for x in project_actions if x["action"] == "write" and _executable_config(x["rel"])]
    for g in git_actions:
        if g["action"] == "install" and (g["arc_prefix"] + "config").casefold() in listed:
            executable.append(g["arc_prefix"][len(_PROJECT):] + "config")
    executable += hooks  # I5: the hooks of installed repos (fetched ones are never installed)
    executable.sort()

    (venvs, unsafe_venv), mcp = _venvs(manifest), _mcp(manifest)
    if venvs:
        warnings.append("venvs:" + ",".join(venvs))
    if unsafe_venv:
        warnings.append("unsafe-venv-path")  # R36: dropped from the list; its text is never repeated
    if mcp:
        warnings.append("mcp-servers:" + ",".join(mcp))
    if prior is not None:
        warnings.append(f"already-imported-as:{prior.sid}")

    # Disk space (final review): the zip is extracted to staging whole, then the project files and git go to
    # dest and the session's Claude data (or only the memory) to the Claude dir.
    files = src.files
    project_bytes = sum(x["size"] for x in project_actions if x["action"] in ("write", "incoming"))
    for g in git_actions:
        if g["action"] == "install":
            pre = g["arc_prefix"].casefold()
            project_bytes += sum(f["size"] for f in files if f["path"].casefold().startswith(pre))
    if session_action in ("install", "replace", "copy"):
        claude_bytes = sum(f["size"] for f in files if f["kind"] == "claude")
    else:
        claude_bytes = sum(x["size"] for x in memory_actions if x["action"] in ("write", "incoming", "merge-index"))
    staging_bytes = sum(f["size"] for f in files)
    import_id = f"{datetime.now():%Y%m%d-%H%M%S}-{secrets.token_hex(3)}"
    volumes, low = disk_needs([(dest, project_bytes), (env.claude_dir, claude_bytes),
                               (env.staging_root / import_id, staging_bytes)])
    if low:
        warnings.append("low-disk-space")
    return ImportPlan(
        manifest=manifest, dest=dest, staging=env.staging_root / import_id, label=label,
        status=status, existing=existing, live=live, sid=sid, new_sid=new_sid,
        target_project_dir=target_project_dir, memory_dir=memory_dir, pathmap_pairs=pairs,
        project_actions=project_actions, git_actions=git_actions, memory_actions=memory_actions,
        warnings=warnings, hooks=hooks, zip_path=zip_path, import_id=import_id,
        session_mode=session_mode, session_action=session_action, memory_root=memory_root,
        compared=compared, incoming_only=incoming_only, existing_only=existing_only,
        venvs=venvs, mcp_servers_used=mcp, executable_config=executable, zip_identity=identity, prior=prior,
        tail_records=tail_records, write_bytes=project_bytes + claude_bytes + staging_bytes, volumes=volumes,
    )


# --------------------------------------------------------------------------- output


def _plain(value):
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    return value


def _count(actions: list[dict], action: str) -> int:
    return sum(1 for x in actions if x["action"] == action)


def _listed(actions: list[dict], action: str) -> list[dict]:
    keep = ("rel", "target", "original", "size")
    return [{k: _plain(x[k]) for k in keep if k in x} for x in actions if x["action"] == action]


def plan_to_dict(plan: ImportPlan) -> dict:
    """JSON-ready summary for the CLI and the import skill (spec 6.5 import step 4).

    Writes and skips are counted; conflicts, blocked files, memory merges, git actions and hooks
    are listed in full.
    """
    m = plan.manifest
    source = m.get("source") if isinstance(m.get("source"), dict) else {}
    exporter = m.get("exporter") if isinstance(m.get("exporter"), dict) else {}
    pa, ma = plan.project_actions, plan.memory_actions
    return {
        "import_id": plan.import_id,
        "zip": str(plan.zip_path) if plan.zip_path is not None else None,
        "dest": str(plan.dest),
        "staging": str(plan.staging),
        "label": plan.label,
        "source": {
            "sid": plan.sid,  # checked and lower-cased (R36), not the manifest's own text
            "title": source.get("title"),
            "launch_folder": source.get("launch_folder"),
            "claude_version": source.get("claude_version"),
            "exporter": exporter.get("username"),
            "computer": exporter.get("computer"),
            "created_at": m.get("created_at"),
        },
        "session": {
            "sid": plan.sid,
            "status": plan.status,
            "mode": plan.session_mode,
            "action": plan.session_action,
            "new_sid": plan.new_sid,
            "live": plan.live,
            "target_project_dir": str(plan.target_project_dir),
            "transcript": str(plan.prior.location_in(plan.target_project_dir).transcript if plan.prior is not None
                              else plan.target_project_dir / f"{plan.new_sid or plan.sid}.jsonl"),
            "existing": [{"transcript": str(x.transcript), "project_dir": str(x.project_dir),
                          "session_dir": str(x.session_dir)} for x in plan.existing],
            "compared": str(plan.compared) if plan.compared is not None else None,
            "incoming_only": plan.incoming_only,
            "existing_only": plan.existing_only,
            "tail_records": plan.tail_records,
        },
        "project": {
            "write": _count(pa, "write"),
            "skip": _count(pa, "skip"),
            "write_bytes": sum(x["size"] for x in pa if x["action"] == "write"),
            "incoming": _listed(pa, "incoming"),
            "blocked": [x["rel"] for x in pa if x["action"] == "blocked"],
        },
        "git": [_plain(g) for g in plan.git_actions],
        "hooks": list(plan.hooks),
        "executable_config": list(plan.executable_config),
        "memory": {
            "root": str(plan.memory_root) if plan.memory_root is not None else None,
            "dir": str(plan.memory_dir),
            "write": _count(ma, "write"),
            "skip": _count(ma, "skip"),
            "merge_index": [x["rel"] for x in ma if x["action"] == "merge-index"],
            "incoming": _listed(ma, "incoming"),
        },
        "venvs": list(plan.venvs),
        "mcp_servers_used": list(plan.mcp_servers_used),
        "files": len(m["files"]),  # I2: the import handles about 30 files a second; the skill picks the background
        "claude_files": sum(1 for f in m["files"] if f.get("kind") == "claude"),
        "disk": {"write_bytes": plan.write_bytes, "volumes": [dict(v) for v in plan.volumes]},
        "pathmap_pairs": [[old, new] for old, new in plan.pathmap_pairs],
        "warnings": list(plan.warnings),
    }
