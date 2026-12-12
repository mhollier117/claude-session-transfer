"""Import execution (spec 6.4 "Install order and atomicity", "Verification after import").

run_import(env, zip, dest) plans the import with planner.build_plan (which writes nothing), then:

1. refuses a replace of a session that is running, before anything is written (Review Focus 3), and
   checks again after extraction and right before its first backup (ruling I4);
2. returns without writing anything when there is nothing to do, as on a second import of the
   same zip (Review Focus 5);
3. extracts and verifies the zip into the staging folder;
4. installs, in ruling R7's order: project files, git (each staged .git given the folders a zip cannot
   carry, ruling R51, then sanitised, ruling R48a), the Claude side data (session folder,
   file-history, todos, tasks, plans, paste-cache), memory, history.jsonl lines, and the
   transcript last (written to a temp file in its folder, then renamed into place);
5. verifies every installed transcript (jsonl.verify_jsonl) and the hash of every file it copied;
6. removes the staging folder unless ST_KEEP_STAGING=1.

Import log: <claude>/session-transfer/imports/<import_id>/log.json, a write-ahead log for undo:

    {import_id, zip_identity, source_sid, zip, dest, sid, new_sid, status, session_action, label,
     created_at, finished, created_dirs: [path], entries: [...], error?, verification?}

`zip_identity` is the sha256 of the zip's manifest.json bytes and `source_sid` the session id it
holds (ruling R26): a re-import of a zip that was already installed as a copy finds that copy
through them instead of making another one. The planner does the finding (priorcopy.py), so `plan`
and `import` agree: with an earlier copy the plan is status identical, action skip, new_sid None
and plan.prior set; the import then reports the copy's sid and logs new_sid null.

Entries, in the order their actions ran:

    {"op": "create", "path", "sha256", "kind", "expected"?, "atomic"?, "rel"?, "original"?}
    {"op": "backup", "path", "backup"}         path was moved to backup (backups/<n>-<name>)
    {"op": "git-refs", "repo", "prefix", "refs_before"}
                                               a fetch into repo under prefix (refs/remotes/import-*/);
                                               refs_before: {ref: sha} under prefix before it (R25)
    {"op": "history-append", "path", "count"}  lines appended to history.jsonl

- Every entry is in log.json (rewritten atomically) before its action runs. Creates are logged in
  batches that grow with the log, since the whole file is rewritten each time and one rewrite per
  file would be quadratic for node_modules. A batch's entries go in with sha256 null, then its
  files are written, then their hashes are filled in.
- A create only ever happens at a free path: copies use exclusive create, and a file in the way
  is moved to a backup first (a "backup" entry, then the "create").
- `expected` is the content's hash known before writing: the manifest's, or the path-mapped
  text's. A transcript has none; it is `"atomic": true` instead. Transcripts (the main one and
  subagents) are written to a temp file and renamed into place, and the log is saved with their
  hash right after each one, so only a hard stop between the rename and that save leaves a present
  atomic create with a null hash.
- `kind` is one of project, incoming, git, session, file-history, todos, tasks, plans,
  paste-cache, memory, memory-incoming, transcript. `rel` is the project- or memory-relative
  name, and `original` names the file an .incoming copy sits beside.
- `created_dirs` lists the folders the import created, parents first, logged before they are
  made.

On failure the log is trimmed to what exists: entries of files never written, backups never made
and folders never created are removed. The error is recorded and ImportFailed is raised with the
import id. Nothing is rolled back automatically; `undo` (Task 11) does that from the log.

Undo order. A replace moves whole folders (the session folder, file-history/<sid>, tasks/<sid>) to
backups, and creates then make them again at the same paths. A folder cannot be renamed onto an
existing one, so undo must run in phases, not as one interleaved reverse walk:

1. creates, newest first, when the file is present: delete it if its hash still matches (sha256,
   or `expected` when sha256 is null). A present create with a null hash and no `expected` is
   `atomic`: it can only have arrived by an atomic rename into a path that was free or had just
   been backed up (a hard stop before the log was saved again), so delete it. Otherwise keep the
   file and report it as changed. A missing file is already undone;
2. created_dirs, in reverse list order (deepest first): remove each one that is empty;
3. backups, newest first: move each backup back to its path (a path still taken is a conflict to
   report: a changed create was kept there);
4. git-refs: restore refs_before under the prefix and delete the other refs there (only refs the
   import created; a ref it moved goes back). history-append lines are left.

This order restores a replace import exactly (checked against a file, byte and folder snapshot),
also after a hard stop right after a transcript's rename (test_hard_stop_after_transcript_rename).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Callable

from . import gitops, gitsafe, liveness
from . import transcript as tr
from .archive import _remove_tree, extract_verified, open_member
from .env import Env, encode_folder_name, lp, replace_with_retry
from .jsonl import (DROP_TYPES, RewriteStats, dumps_compact, rewrite_jsonl, rewrite_text_file,
                    transform_record, verify_jsonl)
from .pathmap import PathMap
from .planner import ImportPlan, _Private, build_plan, memory_index_missing_lines
from .priorcopy import IMPORTS as _IMPORTS
from .safetext import canonical_sid, is_safe_local_folder, resume_command

_CHUNK = 1024 * 1024
_MIN_BATCH = 64
_TEXT_EXTS = frozenset({".json", ".md", ".txt"})
_SHA_RE = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
_HEADS = "refs/heads/"
_NO_DROP: frozenset[str] = frozenset()
_INSTALLS = ("install", "replace", "copy")
_SOURCE_LIMIT = gitops.GIT_DIR_LIMIT  # a staged .git this long is moved to a short name before a fetch


class ImportFailed(Exception):
    """The import stopped. details: import_id (None when nothing was written), log, error, ..."""

    def __init__(self, message: str, details: dict | None = None):
        super().__init__(message)
        self.details: dict = dict(details or {})


class _SessionLive(Exception):
    """Ruling I4: the session a replace or move would back up became live after the plan."""


# --------------------------------------------------------------------------- file helpers


def _key(p) -> str:
    return os.path.normcase(os.path.abspath(str(p)))


def _sha256(path) -> str:
    h = hashlib.sha256()
    with open(lp(path), "rb") as f:
        while chunk := f.read(_CHUNK):
            h.update(chunk)
    return h.hexdigest()


def _unlink_quiet(path) -> None:
    try:
        os.unlink(lp(path))
    except OSError:
        pass


def _move(src: Path, dst: Path) -> None:
    """Rename src (file or folder) to dst; across volumes (winerror 17), copy and delete."""
    try:
        replace_with_retry(lp(src), lp(dst))
    except OSError as e:
        if getattr(e, "winerror", None) != 17:
            raise
        shutil.move(lp(src), lp(dst))


def _copy_new(src: Path, dst: Path, mtime_ns: int | None = None) -> str:
    """Copy src to dst, which must not exist: exclusive create, so nothing that appeared since the
    plan is overwritten. Restores mtime_ns when given; returns the sha256 of the bytes written. A
    partly written dst is removed again (a dst that already existed is never touched)."""
    os.makedirs(lp(dst.parent), exist_ok=True)
    out = open(lp(dst), "xb")
    h = hashlib.sha256()
    try:
        with out, open(lp(src), "rb") as fin:
            while chunk := fin.read(_CHUNK):
                h.update(chunk)
                out.write(chunk)
        if mtime_ns is not None:
            os.utime(lp(dst), ns=(mtime_ns, mtime_ns))
    except BaseException:
        _unlink_quiet(dst)
        raise
    return h.hexdigest()


def _write_project_file(src: Path, dst: Path, mtime_ns: int) -> str:
    """Install one staged project file (a missing file, or an .incoming copy beside a differing
    one): byte for byte, never over an existing file, with the manifest's modified time."""
    return _copy_new(src, dst, mtime_ns)


def _rewrite_jsonl_file(src: Path, dst: Path, pm: PathMap, new_sid: str | None, drop: frozenset) -> RewriteStats:
    os.makedirs(lp(dst.parent), exist_ok=True)
    return rewrite_jsonl(Path(lp(src)), Path(lp(dst)), pm, new_sid=new_sid, drop_types=drop)


def _describe(e: BaseException) -> str:
    if isinstance(e, subprocess.CalledProcessError):
        err = (e.stderr or "").strip() if isinstance(e.stderr, str) else ""
        return f"git failed (exit {e.returncode}): {err}" if err else f"git failed (exit {e.returncode})"
    return f"{type(e).__name__}: {e}"


# --------------------------------------------------------------------------- the log


@dataclass
class _Job:
    path: Path
    run: Callable[[], str]  # writes the file at path, returns its sha256
    extra: dict

    def entry(self) -> dict:
        return {"op": "create", "path": str(self.path), "sha256": None, **self.extra}


class _Log:
    """The write-ahead import log (see the module docstring)."""

    def __init__(self, folder: Path, header: dict) -> None:
        self.folder = folder
        self.path = folder / "log.json"
        self.backups = folder / "backups"
        self.data: dict = {**header, "finished": False, "created_dirs": [], "entries": []}
        self._n = 0
        self._known: set[str] = set()  # folders known to exist, or already listed in created_dirs
        os.makedirs(lp(folder))  # import ids are unique: never an existing folder
        self.save()

    @property
    def entries(self) -> list[dict]:
        return self.data["entries"]

    def save(self) -> None:
        body = json.dumps(self.data, ensure_ascii=False, indent=1).encode("utf-8")
        tmp = self.folder / "log.json.tmp"
        with open(lp(tmp), "wb") as f:
            f.write(body)
        replace_with_retry(lp(tmp), lp(self.path))

    def _missing_dirs(self, folders) -> list[str]:
        """Folders (and missing parents) that do not exist yet, parents first, each listed once."""
        out: list[str] = []
        for folder in folders:
            chain: list[Path] = []
            d = Path(folder)
            while True:
                k = _key(d)
                if k in self._known:
                    break
                if os.path.isdir(lp(d)):
                    self._known.add(k)
                    break
                chain.append(d)
                if d.parent == d:
                    break
                d = d.parent
            for d in reversed(chain):
                self._known.add(_key(d))
                out.append(str(d))
        return out

    def mkdirs(self, folder: Path) -> None:
        new = self._missing_dirs([folder])
        if new:
            self.data["created_dirs"].extend(new)
            self.save()
        os.makedirs(lp(folder), exist_ok=True)

    def creates(self, jobs: list[_Job]) -> None:
        """Run create jobs in batches that grow with the log. A batch's entries (sha256 null) and
        the folders it will make are saved before any of its files is written; the hashes are
        filled in after. A job that fails leaves no entry for itself or the rest of its batch."""
        i = 0
        while i < len(jobs):
            batch = jobs[i:i + max(_MIN_BATCH, len(self.entries))]
            i += len(batch)
            entries = [job.entry() for job in batch]
            self.data["created_dirs"].extend(self._missing_dirs(job.path.parent for job in batch))
            start = len(self.entries)
            self.entries.extend(entries)
            self.save()
            for k, (job, e) in enumerate(zip(batch, entries)):
                try:
                    e["sha256"] = job.run()
                except BaseException:
                    del self.entries[start + k:]
                    raise
                if e.get("atomic"):
                    self.save()  # a renamed-in transcript is hashed in the log at once
            self.save()

    def backup(self, path: Path) -> Path:
        """Move path (a file or a folder) to backups/<n>-<name>; logged first."""
        self._n += 1
        dst = self.backups / f"{self._n}-{path.name}"
        self.entries.append({"op": "backup", "path": str(path), "backup": str(dst)})
        self.save()
        os.makedirs(lp(self.backups), exist_ok=True)
        _move(path, dst)
        # A folder moved away and made again by a later create must be listed in created_dirs, or
        # undo could not free its path to restore the backup.
        k = _key(path)
        self._known = {x for x in self._known if x != k and not x.startswith(k + "\\")}
        return dst

    def git_refs(self, repo: Path, prefix: str, refs_before: dict[str, str]) -> dict:
        entry = {"op": "git-refs", "repo": str(repo), "prefix": prefix, "refs_before": refs_before}
        self.entries.append(entry)
        self.save()
        return entry

    def history_append(self, path: Path, count: int) -> None:
        self.entries.append({"op": "history-append", "path": str(path), "count": count})
        self.save()

    def finish(self, verification: dict) -> None:
        self.data["finished"] = True
        self.data["verification"] = verification
        self.save()

    def fail(self, error: str) -> None:
        """Trim the log to what exists, record the error and save (best effort)."""
        kept = []
        for e in self.entries:
            if e["op"] == "create" and e.get("sha256") is None:
                # Only after a hard stop inside a batch; in-process failures remove these already.
                if not os.path.lexists(lp(e["path"])):
                    continue
                try:
                    e["sha256"] = _sha256(e["path"])
                except OSError:
                    pass
            elif e["op"] == "backup" and not os.path.lexists(lp(e["backup"])):
                continue
            kept.append(e)
        self.data["entries"] = kept
        self.data["created_dirs"] = [d for d in self.data["created_dirs"] if os.path.isdir(lp(d))]
        self.data["error"] = error
        try:
            self.save()
        except OSError:
            pass


# --------------------------------------------------------------------------- context


@dataclass
class _Side:
    """One Claude-side file to install."""

    src: Path
    target: Path
    mode: str  # "jsonl" (rewrite_jsonl), "text" (path-mapped), "bytes", "paste" (bytes, add if missing)
    kind: str
    mtime_ns: int | None = None
    sha256: str | None = None  # the content's hash when known (a manifest entry copied as is)
    extra: dict = field(default_factory=dict)


@dataclass
class _Ctx:
    env: Env
    plan: ImportPlan
    pm: PathMap
    log: _Log
    files: dict[str, dict]  # casefolded zip path -> manifest entry
    warnings: list[str] = field(default_factory=list)
    byte_checks: list[tuple[Path, str, str]] = field(default_factory=list)  # (path, sha256, label)
    # (source, installed, path map, new sid, dropped types) for verify_jsonl
    transcripts: list[tuple[Path, Path, PathMap, str | None, frozenset]] = field(default_factory=list)
    incoming_files: list[str] = field(default_factory=list)
    memory_incoming: list[str] = field(default_factory=list)
    memory_merged: list[str] = field(default_factory=list)
    git: list[dict] = field(default_factory=list)
    counts: dict[str, int] = field(default_factory=dict)
    transcript_stats: RewriteStats | None = None
    move_launch: str | None = None  # the checked launch folder of the copy a move_existing import moves (R44)
    _scratch_n: int = 0
    _git_n: int = 0

    def count(self, what: str, n: int) -> None:
        self.counts[what] = self.counts.get(what, 0) + n

    def staged(self, arc: str) -> Path:
        return self.plan.staging.joinpath(*arc.split("/"))

    def _scratch(self) -> Path:
        self._scratch_n += 1
        path = self.plan.staging / "mapped" / str(self._scratch_n)
        os.makedirs(lp(path.parent), exist_ok=True)
        return path

    def mapped(self, src: Path, pm: PathMap) -> Path:
        """src path-mapped by jsonl.rewrite_text_file (UTF-8 text; other bytes as they are) into a
        scratch file in staging, so it is installed and verified like any copied file."""
        dst = self._scratch()
        rewrite_text_file(Path(lp(src)), Path(lp(dst)), pm)
        return dst

    def scratch_bytes(self, data: bytes) -> Path:
        dst = self._scratch()
        with open(lp(dst), "wb") as f:
            f.write(data)
        return dst


# --------------------------------------------------------------------------- deciding


def _move_plan(plan: ImportPlan) -> tuple[tr.SessionLocation | None, list[tr.SessionLocation]] | None:
    """move_existing for identical / existing_extends: (copy to install in the destination's
    folder or None when it is already there, copies to move to backups). None: nothing to move."""
    if plan.session_action != "skip" or plan.status not in ("identical", "existing_extends") or not plan.existing:
        return None
    target = _key(plan.target_project_dir)
    if all(_key(loc.project_dir) == target for loc in plan.existing):
        return None
    source = next((loc for loc in plan.existing if plan.compared is not None
                   and _key(loc.transcript) == _key(plan.compared)), plan.existing[0])
    in_place = _key(source.project_dir) == target
    to_backup = [loc for loc in plan.existing if not (in_place and loc is source)]
    return (None if in_place else source), to_backup


def _incoming_heads(zip_path: Path, files: list[dict], arc_prefix: str) -> dict[str, str]:
    """Branch heads of the zip's .git, read as text from the zip (no git runs on it).
    {} when they cannot be told (a symbolic ref, reftable, nothing found): fetch then."""
    n = len(arc_prefix)
    pre = arc_prefix.casefold()
    members = {f["path"][n:]: f["path"] for f in files if f["path"].casefold().startswith(pre)}
    heads: dict[str, str] = {}
    packed = next((arc for rel, arc in members.items() if rel.casefold() == "packed-refs"), None)
    if packed is not None:
        with open_member(zip_path, packed) as fh:
            text = fh.read().decode("utf-8", "replace")
        for line in text.splitlines():
            sha, _, ref = line.strip().partition(" ")
            if _SHA_RE.fullmatch(sha) and ref.startswith(_HEADS):
                heads[ref] = sha
    for rel, arc in members.items():
        if not rel.startswith(_HEADS):
            continue
        with open_member(zip_path, arc) as fh:
            value = fh.read(256).decode("ascii", "replace").strip()
        if not _SHA_RE.fullmatch(value):
            return {}
        heads[rel] = value
    return heads


def _repo_refs(repo: Path, prefix: str) -> dict[str, str] | None:
    return gitops.list_refs(repo, _HEADS.rstrip("/"), prefix.rstrip("/"))


def _import_prefix(label: str) -> str:
    return f"refs/remotes/import-{gitops.ref_label(label)}/"


def _fetch_needed(plan: ImportPlan, g: dict) -> bool:
    """False when every incoming branch is already in the destination repo at the same commit,
    as its own branch or under the import prefix (a re-import): the fetch would change nothing
    but FETCH_HEAD."""
    heads = _incoming_heads(plan.zip_path, plan.manifest["files"], g["arc_prefix"])
    if not heads:
        return True
    prefix = _import_prefix(plan.label)
    have = _repo_refs(g["target"].parent, prefix)
    if have is None:
        return True
    for ref, sha in heads.items():
        if have.get(ref) != sha and have.get(prefix + ref[len(_HEADS):]) != sha:
            return True
    return False


def _has_work(plan: ImportPlan, moves, fetch: dict[str, bool]) -> bool:
    return (plan.session_action != "skip" or moves is not None
            or any(x["action"] in ("write", "incoming") for x in plan.project_actions)
            or any(g["action"] == "install" for g in plan.git_actions)
            or any(fetch.values())
            or any(x["action"] in ("write", "merge-index", "incoming") for x in plan.memory_actions))


def _launch_folder(loc: tr.SessionLocation) -> str | None:
    """Ruling R44: the folder an installed copy was started in, as its transcript records it, or None.

    The transcript is text from a zip (a crafted one keeps any cwd it likes through an import), so a
    cwd counts only when it matches the copy's project folder (its encoded name is that folder's name)
    and is a safe local folder (safetext.is_safe_local_folder: a drive-letter path that exists, never
    UNC, a device or one with control characters). Otherwise None: the folder is not known.
    """
    try:
        cwd, matched = tr.launch_cwd(loc.transcript, loc.project_dir.name)
    except OSError:
        return None
    return cwd if cwd and matched and is_safe_local_folder(cwd) else None


def _resume_folder(plan: ImportPlan, moved: bool) -> Path | None:
    """Where `claude --resume` finds the session after this import; None if it is nowhere or unknown.

    When the only copy sits in another project folder, its launch folder comes from _launch_folder (R44).
    There is no other answer: dest would not find the session, and a project folder's name cannot be
    turned back into a path.
    """
    if plan.session_action != "skip" or moved:
        return plan.dest
    if not plan.existing:
        return None
    if any(_key(loc.project_dir) == _key(plan.target_project_dir) for loc in plan.existing):
        return plan.dest
    loc = next((x for x in plan.existing if plan.compared is not None
                and _key(x.transcript) == _key(plan.compared)), plan.existing[0])
    cwd = _launch_folder(loc)
    return Path(cwd) if cwd else None


def _move_launch(source: tr.SessionLocation, sid: str) -> str | None:
    """Ruling R44: the launch folder of the copy a move_existing import would move (None: its transcript names none).

    The move reads that folder (isdir, then git rev-parse for its memory root), so a folder the zip
    named must not get that far. A cwd that does not match the copy's project folder, or is not a safe
    local folder, raises ImportFailed here, before anything is written: nothing is backed up and no
    command runs in it. The message never repeats the folder.
    """
    try:
        cwd, matched = tr.launch_cwd(source.transcript, source.project_dir.name)
    except OSError as e:
        raise _not_started("move check failed", e) from e
    if cwd is None or (matched and is_safe_local_folder(cwd)):
        return cwd
    raise ImportFailed(
        f"session {sid} cannot be moved safely: the copy in {source.project_dir} records a launch folder that "
        "does not match that project folder, is not a local folder, or is missing",
        {"import_id": None, "reason": "move-unsafe", "sid": sid, "project_dir": str(source.project_dir)})


# --------------------------------------------------------------------------- installing


def _install_project(c: _Ctx) -> None:
    """Spec 6.4 "Project files": write and incoming actions; skip and blocked write nothing."""
    private = _Private(c.env)  # resolved again now: a junction made since the plan is caught
    jobs: list[_Job] = []
    for x in c.plan.project_actions:
        action = x["action"]
        if action not in ("write", "incoming"):
            continue
        target = x["target"]
        if private.refused(target):
            c.warnings.append(f"blocked-claude-dir:{x['rel']}")
            continue
        extra = {"kind": "project" if action == "write" else "incoming", "rel": x["rel"], "expected": x["sha256"]}
        if action == "incoming":
            extra["original"] = str(x["original"])
            c.incoming_files.append(x["rel"])
        jobs.append(_Job(target, partial(_write_project_file, c.staged(x["arc"]), target, x["mtime_ns"]), extra))
        c.byte_checks.append((target, x["sha256"], x["rel"]))
    c.log.creates(jobs)
    c.count("project", len(jobs))


def _git_entry(g: dict) -> dict:
    entry = {"rel": g["rel"], "action": g["action"], "target": str(g["target"]), "kind": g["kind"],
             "head_branch": g.get("head_branch"), "origin": g.get("origin"), "dirty": g.get("dirty")}
    if "sanitized" in g:
        entry["sanitized"] = g["sanitized"]
    return entry


def _install_git(c: _Ctx, fetch: dict[str, bool]) -> None:
    """Spec 6.4 "Git": install a .git where there is none; fetch into a clone of the same repo.

    Ruling R48a: each staged .git is sanitised (gitsafe.sanitize_git_dir) before it is installed or
    fetched from. A file it removed is not installed; a config it wrote again is installed, logged and
    verified with the hash of the sanitised bytes, not the manifest's.
    """
    plan = c.plan
    private = _Private(c.env)
    for g in plan.git_actions:
        entry = _git_entry(g)
        rewritten: set[str] = set()
        layout: list[str] = []
        if g["action"] in ("install", "fetch"):
            staged = c.staged(g["arc_prefix"].rstrip("/"))
            # R51: the empty folders a zip cannot carry (refs/ of a repo whose refs are all packed), made in
            # every git dir of the staged copy before it is sanitised, checked, installed or fetched from.
            layout = gitsafe.complete_layout(staged)
            san = gitsafe.sanitize_git_dir(staged)
            entry["sanitized"] = {"removed_files": san["removed_files"],
                                  "dropped_config_keys": san["dropped_config_keys"]}
            rewritten = {r.casefold() for r in san["rewritten_files"]}
        if g["action"] == "install":
            if private.refused(g["target"]):  # a junction made since the plan (R21, defence in depth)
                entry["action"] = "blocked"
                c.warnings.append("blocked-claude-dir:" + (".git" if g["rel"] == "." else f"{g['rel']}/.git"))
            else:
                pre = g["arc_prefix"].casefold()
                jobs = []
                for f in plan.manifest["files"]:
                    if not f["path"].casefold().startswith(pre):
                        continue
                    src = c.staged(f["path"])
                    if not os.path.lexists(lp(src)):
                        continue  # a pointer file gitsafe removed
                    sha = _sha256(src) if f["path"][len(pre):].casefold() in rewritten else f["sha256"]
                    target = plan.dest.joinpath(*f["path"].split("/")[1:])
                    jobs.append(_Job(target, partial(_copy_new, src, target, f["mtime_ns"]),
                                     {"kind": "git", "rel": f["path"][len("project/"):], "expected": sha}))
                    c.byte_checks.append((target, sha, f["path"][len("project/"):]))
                c.log.creates(jobs)
                # R51: the installed .git gets the layout folders too, logged in created_dirs (undo removes
                # them). Only those still in staging: sanitising may have removed a folder that held one.
                for rel in layout:
                    if os.path.isdir(lp(staged.joinpath(*rel.split("/")))):
                        c.log.mkdirs(g["target"].joinpath(*rel.split("/")))
                c.count("git", len(jobs))
                entry["files"] = len(jobs)
        elif g["action"] == "fetch":
            repo = g["target"].parent
            needed = fetch.get(g["rel"], True)
            source = None if not needed or gitops.is_long(repo) else _fetch_source(c, g)
            if not needed:
                entry["action"] = "up-to-date"
            elif source is None:
                # R27: git cannot run against the repo or the staged source; the files came in anyway.
                entry["action"] = "skip-long-path"
                c.warnings.append(f"git-long-path:{g['rel']}")
            elif not gitops.fetch_source_ok(source := os.path.abspath(str(source))):
                # R50b: the staged .git (sanitised above) is not a plain repository folder; git-upload-pack
                # would look elsewhere for one. Nothing is fetched; the project files came in anyway.
                entry["action"] = "skip-unsafe-git"
                c.warnings.append(f"git-unsafe-source:{g['rel']}")
            else:
                prefix = _import_prefix(plan.label)
                before = gitops.list_refs(repo, prefix.rstrip("/"))  # R25: what undo puts back
                if before is None:
                    raise RuntimeError(f"cannot list the refs of {repo}")
                logged = c.log.git_refs(repo, prefix, before)
                got, refs = gitops.fetch_into(repo, Path(source), plan.label)  # the very path checked
                if got != logged["prefix"]:
                    logged["prefix"] = got
                    c.log.save()
                entry["prefix"], entry["refs"] = got, refs
        c.git.append(entry)


def _fetch_source(c: _Ctx, g: dict) -> Path | None:
    """The staged .git to fetch from, at a path git accepts: a deep one is first moved to a short
    name inside staging (never logged; it goes with the staging folder). None if none fits (R27)."""
    src = c.staged(g["arc_prefix"].rstrip("/"))
    if len(str(src)) < _SOURCE_LIMIT:
        return src
    c._git_n += 1
    short = c.plan.staging / f"git-{c._git_n}"
    if len(str(short)) >= gitops.GIT_DIR_LIMIT:
        return None
    replace_with_retry(lp(src), lp(short))
    return short


def _mode_for(name: str) -> str:
    ext = os.path.splitext(name)[1].lower()
    if ext == ".jsonl":
        return "jsonl"
    return "text" if ext in _TEXT_EXTS else "bytes"


def _install_side(c: _Ctx, items: list[_Side], pm: PathMap, new_sid: str | None, drop: frozenset) -> None:
    """Spec 6.4 "Other Claude data": a missing file is added; an equal one is skipped; a differing
    one is backed up, then replaced (it belongs to this session). Paste-cache files are only ever
    added. Text is path-mapped; transcripts go through rewrite_jsonl."""
    jobs: list[_Job] = []
    for it in items:
        target = it.target
        if it.mode == "jsonl":
            if os.path.lexists(lp(target)):
                c.log.backup(target)
            jobs.append(_Job(target, partial(_jsonl_job, c, it.src, target, pm, new_sid, drop),
                             {"kind": it.kind, "atomic": True, **it.extra}))
            c.transcripts.append((it.src, target, pm, new_sid, drop))
            continue
        if it.mode == "paste" and os.path.lexists(lp(target)):
            continue
        src = c.mapped(it.src, pm) if it.mode == "text" else it.src
        sha = it.sha256 if it.mode != "text" and it.sha256 else _sha256(src)
        if os.path.lexists(lp(target)):
            if os.path.isfile(lp(target)) and _sha256(target) == sha:
                continue
            c.log.backup(target)
        jobs.append(_Job(target, partial(_copy_new, src, target, it.mtime_ns),
                         {"kind": it.kind, "expected": sha, **it.extra}))
        c.byte_checks.append((target, sha, str(target)))
    c.log.creates(jobs)
    c.count("claude", sum(1 for j in jobs if not j.extra["kind"].startswith("memory")))
    c.count("memory", sum(1 for j in jobs if j.extra["kind"].startswith("memory")))


def _jsonl_job(c: _Ctx, src: Path, dst: Path, pm: PathMap, new_sid: str | None, drop: frozenset) -> str:
    _rewrite_jsonl_file(src, dst, pm, new_sid, drop)
    return _sha256(dst)


def _incoming_side_items(c: _Ctx) -> list[_Side]:
    """The zip's Claude side data, in R7's order, with copy's renames (spec 6.4 "copy")."""
    plan = c.plan
    sid, final = plan.sid, plan.new_sid or plan.sid
    cd = c.env.claude_dir
    rules = [
        (f"claude/session/{sid}/", plan.target_project_dir / final, None, "session"),
        (f"claude/file-history/{sid}/", cd / "file-history" / final, "bytes", "file-history"),
        ("claude/todos/", cd / "todos", "text", "todos"),
        (f"claude/tasks/{sid}/", cd / "tasks" / final, None, "tasks"),
        ("claude/plans/", cd / "plans", "text", "plans"),
        ("claude/paste-cache/", cd / "paste-cache", "paste", "paste-cache"),
    ]
    handled = ("claude/transcript/", "claude/memory/", "claude/history.jsonl")
    groups: list[list[_Side]] = [[] for _ in rules]
    for f in plan.manifest["files"]:
        path = f["path"]
        folded = path.casefold()
        if f["kind"] != "claude":
            continue
        for i, (prefix, base, mode, kind) in enumerate(rules):
            if folded.startswith(prefix.casefold()):
                rest = path[len(prefix):]
                if kind == "todos":
                    # Final review: a todo file is this session's only when its name starts with "<sid>-" (and
                    # it is a plain file name). Anything else could replace another session's todo file.
                    if not rest.startswith(f"{sid}-") or "/" in rest:
                        c.warnings.append(f"todo-other-session:{rest}")
                        break
                    rest = rest.replace(sid, final)  # <sid>-agent-<sid>.json names the sid twice
                m = mode or _mode_for(rest)
                groups[i].append(_Side(c.staged(path), base.joinpath(*rest.split("/")), m, kind, f["mtime_ns"],
                                       f["sha256"] if m in ("bytes", "paste") else None))
                break
        else:
            if not folded.startswith(tuple(h.casefold() for h in handled)):
                c.warnings.append(f"unknown-entry:{path}")
    return [it for group in groups for it in group]


def _backup_copy(c: _Ctx, loc: tr.SessionLocation) -> tuple[Path | None, Path | None]:
    t = c.log.backup(loc.transcript) if os.path.lexists(lp(loc.transcript)) else None
    s = c.log.backup(loc.session_dir) if os.path.lexists(lp(loc.session_dir)) else None
    return t, s


def _backup_sid_data(c: _Ctx, sid: str) -> None:
    """file-history/<sid>, tasks/<sid> and todos/<sid>-* (one each per machine, not per folder)."""
    cd = c.env.claude_dir
    for p in (cd / "file-history" / sid, cd / "tasks" / sid):
        if os.path.lexists(lp(p)):
            c.log.backup(p)
    todos = cd / "todos"
    try:
        with os.scandir(lp(todos)) as it:
            names = sorted(e.name for e in it if e.name.startswith(f"{sid}-") and e.is_file())
    except OSError:
        names = []
    for name in names:
        c.log.backup(todos / name)


def _local_memory_dir(env: Env, launch: Path) -> Path:
    root = gitops.memory_root(launch) if os.path.isdir(lp(launch)) else launch
    return env.claude_dir / "projects" / encode_folder_name(str(root)) / "memory"


def _move_map(c: _Ctx, source: tr.SessionLocation) -> PathMap:
    """For a copy of the session moved from another project folder on this machine: its launch
    folder, memory folder and project folder go to the destination's. The launch folder is the one
    run_import already checked (_move_launch, R44): only that is ever looked at."""
    plan = c.plan
    pairs = [(str(source.project_dir), str(plan.target_project_dir))]
    cwd = c.move_launch
    if cwd:
        old_memory = _local_memory_dir(c.env, Path(cwd))
        if _key(old_memory) != _key(plan.memory_dir):
            pairs.append((str(old_memory), str(plan.memory_dir)))
        pairs.append((cwd, str(plan.dest)))
    return PathMap(pairs)


def _tree_items(root: Path, target_root: Path, kind: str) -> list[_Side]:
    items = []
    base = lp(root)
    for dirpath, _dirs, names in os.walk(base):
        for name in sorted(names):
            src = Path(dirpath) / name
            rel = os.path.relpath(str(src), base)
            items.append(_Side(src, target_root / rel, _mode_for(name), kind, os.stat(lp(src)).st_mtime_ns))
    return items


def _check_not_live(env: Env, plan: ImportPlan, when: str) -> None:
    """Ruling I4: raise _SessionLive when the session a replace or move backs up is running now. The plan
    checked it once; extraction and the project files can take minutes, and the user may have opened it."""
    if liveness.is_live(env.claude_dir, plan.sid):
        raise _SessionLive(f"session {plan.sid} was opened {when}; it cannot be replaced or moved while it is live")


def _install_session_side(c: _Ctx, moves) -> tuple[Path, PathMap, str | None, frozenset] | None:
    """Back up what the session replaces, then install its side data. Returns the transcript to
    install last: (source, path map, new sid, dropped types), or None."""
    plan = c.plan
    if plan.session_action == "replace":
        _check_not_live(c.env, plan, "during the import")  # I4: right before the first backup
        for loc in plan.existing:  # every copy, in every folder (spec 6.4)
            _backup_copy(c, loc)
        _backup_sid_data(c, plan.sid)
    if plan.session_action in _INSTALLS:
        _install_side(c, _incoming_side_items(c), c.pm, plan.new_sid, DROP_TYPES)
        arc = c.files[f"claude/transcript/{plan.sid}.jsonl".casefold()]["path"]
        return c.staged(arc), c.pm, plan.new_sid, DROP_TYPES
    if moves is None:
        return None
    source, to_backup = moves
    # Before any backup: the map reads the copy's launch folder and its repo (R27).
    pm = _move_map(c, source) if source is not None else None
    _check_not_live(c.env, plan, "during the import")  # I4: right before the first backup
    backed = {_key(loc.transcript): _backup_copy(c, loc) for loc in to_backup}
    if source is None or pm is None:
        return None
    t_backup, s_backup = backed[_key(source.transcript)]
    if t_backup is None:
        return None
    if s_backup is not None:
        # The importer's own records: nothing is dropped.
        _install_side(c, _tree_items(s_backup, plan.target_project_dir / plan.sid, "session"), pm, None, _NO_DROP)
    return t_backup, pm, None, _NO_DROP


def _merge_index_item(c: _Ctx, x: dict) -> _Side | None:
    """MEMORY.md: append the incoming lines it lacks (planner.memory_index_missing_lines on the
    index as it is now and the mapped incoming text). None when there is nothing to append."""
    target = x["target"]
    incoming_path = c.mapped(c.staged(x["arc"]), c.pm)
    if not os.path.lexists(lp(target)):  # gone since the plan: add it
        return _Side(incoming_path, target, "bytes", "memory", x["mtime_ns"], extra={"rel": x["rel"]})
    with open(lp(target), "rb") as f:
        existing = f.read()
    with open(lp(incoming_path), "rb") as f:
        incoming = f.read()
    try:
        text = existing.decode("utf-8")
        missing = memory_index_missing_lines(text, incoming.decode("utf-8"))
    except UnicodeDecodeError:
        c.warnings.append(f"memory-index-not-merged:{x['rel']}")
        return None
    if not missing:
        return None
    nl = "\r\n" if "\r\n" in text else "\n"
    if text and not text.endswith(("\n", "\r")):
        text += nl
    merged = (text + nl.join(missing) + nl).encode("utf-8")
    c.memory_merged.append(x["rel"])
    return _Side(c.scratch_bytes(merged), target, "bytes", "memory", None, extra={"rel": x["rel"]})


def _install_memory(c: _Ctx) -> None:
    """Spec 6.4 "Memory", as planned: write missing, merge MEMORY.md, differing -> .incoming.md."""
    items: list[_Side] = []
    for x in c.plan.memory_actions:
        action = x["action"]
        if action in ("write", "incoming"):
            extra = {"rel": x["rel"]}
            if action == "incoming":
                extra["original"] = str(x["original"])
                c.memory_incoming.append(x["rel"])
            items.append(_Side(c.staged(x["arc"]), x["target"], "text",
                               "memory" if action == "write" else "memory-incoming", x["mtime_ns"], extra=extra))
        elif action == "merge-index":
            item = _merge_index_item(c, x)
            if item is not None:
                items.append(item)
    _install_side(c, items, c.pm, None, DROP_TYPES)


def _history_key(obj: dict) -> tuple[str, str]:
    return str(obj.get("sessionId")), json.dumps(obj.get("timestamp"), sort_keys=True)


def _history_present(path: Path, sid: str) -> set[tuple[str, str]]:
    out: set[tuple[str, str]] = set()
    needle = sid.encode("utf-8")
    try:
        with open(lp(path), "rb") as f:
            for raw in f:
                if needle not in raw:
                    continue
                try:
                    obj = json.loads(raw)
                except (ValueError, RecursionError):
                    continue
                if isinstance(obj, dict) and obj.get("sessionId") == sid:
                    out.add(_history_key(obj))
    except FileNotFoundError:
        pass
    return out


def _append_history(c: _Ctx) -> None:
    """Append the zip's history.jsonl lines, mapped (and with the new sid for copy), skipping lines
    already present for that session and timestamp."""
    f = c.files.get("claude/history.jsonl")
    if f is None:
        return
    final = c.plan.new_sid or c.plan.sid
    target = c.env.claude_dir / "history.jsonl"
    present = _history_present(target, final)
    lines: list[bytes] = []
    with open(lp(c.staged(f["path"])), "rb") as fin:
        for raw in fin:
            if not raw.strip():
                continue
            try:
                obj = json.loads(raw)
            except (ValueError, RecursionError):
                continue
            if not isinstance(obj, dict):
                continue
            new = transform_record(obj, c.pm, c.plan.new_sid)
            k = _history_key(new)
            if k in present:
                continue
            present.add(k)
            line = raw if new == obj else dumps_compact(new)
            lines.append(line if line.endswith(b"\n") else line + b"\n")
    if not lines:
        return
    c.log.history_append(target, len(lines))
    last = b"\n"
    if os.path.isfile(lp(target)) and os.path.getsize(lp(target)) > 0:
        with open(lp(target), "rb") as r:
            r.seek(-1, os.SEEK_END)
            last = r.read(1)
    with open(lp(target), "ab") as out:
        if last != b"\n":
            out.write(b"\n")
        for line in lines:
            out.write(line)  # one write per line
    c.count("history", len(lines))


def _install_transcript(c: _Ctx, source) -> None:
    """Last (R7): rewrite_jsonl writes a temp file in the target folder, then renames it in."""
    if source is None:
        return
    src, pm, new_sid, drop = source
    dst = c.plan.target_project_dir / f"{c.plan.new_sid or c.plan.sid}.jsonl"
    if os.path.lexists(lp(dst)):
        c.log.backup(dst)

    def run() -> str:
        c.transcript_stats = _rewrite_jsonl_file(src, dst, pm, new_sid, drop)
        return _sha256(dst)

    c.log.creates([_Job(dst, run, {"kind": "transcript", "atomic": True})])
    c.transcripts.append((src, dst, pm, new_sid, drop))


def _verify(c: _Ctx) -> dict:
    """Spec 6.4 "Verification after import"."""
    errors: list[str] = []
    for src, dst, pm, new_sid, drop in c.transcripts:
        for e in verify_jsonl(Path(lp(src)), Path(lp(dst)), pm, new_sid=new_sid, drop_types=drop):
            errors.append(f"{dst.name}: {e}")
    for path, sha, label in c.byte_checks:
        try:
            got = _sha256(path)
        except OSError as e:
            errors.append(f"{label}: cannot be read ({e})")
            continue
        if got != sha:  # the manifest's hash, or the path-mapped text's
            errors.append(f"{label}: sha256 is {got[:12]}..., expected {sha[:12]}...")
    return {"ok": not errors, "errors": errors}


# --------------------------------------------------------------------------- report


def _report(plan: ImportPlan, *, changed: bool, import_id: str | None, log: Path | None, c: _Ctx | None,
            git: list[dict], resume_at: Path | None, verification: dict, staging: Path | None) -> dict:
    sid = plan.new_sid or (plan.prior.sid if plan.prior is not None else plan.sid)  # a prior copy is the session
    stats = c.transcript_stats if c is not None else None
    warnings = list(plan.warnings) + (list(c.warnings) if c else [])
    if resume_at is None and (plan.session_action != "skip" or plan.existing):
        warnings.append("resume-folder-unknown")  # R44: a copy is here, but no safe folder to resume it in
    return {
        "import_id": import_id,
        "status": plan.status,
        "session_action": plan.session_action,
        "changed": changed,
        "sid": sid,
        "source_sid": plan.sid,
        "dest": str(plan.dest),
        # R36 / R43: resume_command is for display. A skill builds its own commands from the two raw
        # fields beside it: the exact folder (unquoted; it can differ from dest) and the canonical id.
        "resume_command": resume_command(resume_at, sid) if resume_at is not None else None,
        "resume_folder": str(resume_at) if resume_at is not None else None,
        "resume_sid": canonical_sid(sid) if resume_at is not None else None,
        "incoming_files": list(c.incoming_files) if c else [],
        "memory_incoming": list(c.memory_incoming) if c else [],
        "memory_merged": list(c.memory_merged) if c else [],
        "git": git,
        "hooks": list(plan.hooks),
        "executable_config": list(plan.executable_config),
        "mcp_servers_used": list(plan.mcp_servers_used),
        "venvs": list(plan.venvs),
        "warnings": warnings,
        "counts": dict(c.counts) if c else {},
        "transcript": (None if stats is None else {
            "lines_in": stats.lines_in, "lines_out": stats.lines_out, "changed": stats.changed,
            "dropped": stats.dropped, "invalid": stats.invalid}),
        "verification": verification,
        "log": str(log) if log is not None else None,
        "staging": str(staging) if staging is not None else None,
    }


# --------------------------------------------------------------------------- earlier copies (R26)


def _prior_folder(plan: ImportPlan) -> Path | None:
    """Where `claude --resume` finds the earlier copy (plan.prior, found by the planner)."""
    loc = plan.prior.location_in(plan.target_project_dir)
    if _key(loc.project_dir) == _key(plan.target_project_dir):
        return plan.dest
    cwd = _launch_folder(loc)  # R44
    return Path(cwd) if cwd else None


# --------------------------------------------------------------------------- run


def _not_started(what: str, e: Exception) -> ImportFailed:
    """An error before anything was written, in the one shape the skill reads."""
    return ImportFailed(f"{what}: {_describe(e)}", {"import_id": None, "log": None, "stage": what.split()[0],
                                                     "error": _describe(e)})


def run_import(env: Env, zip_path: Path, dest: Path, *, session_mode: str = "auto", move_existing: bool = False,
               label: str | None = None) -> dict:
    """Import a session zip into dest (spec 6.4). See the module docstring.

    Raises ImportFailed for every failure. Before anything is written (details: import_id None,
    and stage "plan" or "extract", or reason "session-live" when a replace or a move would touch a
    running session, or reason "move-unsafe" when move_existing would read a launch folder it cannot
    trust, R44); after writing began, details hold import_id, log and error.

    Ruling I4: a replace or move checks the session's liveness again after extraction (before anything
    is written) and right before its first backup (after the project files and git). Either one that
    finds it live raises reason "session-live", with import_id and log set in the second case.

    The report's resume_folder and resume_sid are None, with warning "resume-folder-unknown", when an
    existing copy is here but its launch folder is not known safely (R44).
    """
    zip_path, dest = Path(zip_path), Path(dest)
    try:
        plan = build_plan(env, zip_path, dest, session_mode=session_mode, label=label)
    except Exception as e:
        raise _not_started("plan failed", e) from e
    live_details = {"import_id": None, "reason": "session-live", "sid": plan.sid, "status": plan.status}
    if plan.session_action == "replace" and plan.live:
        raise ImportFailed(f"session {plan.sid} is running; it cannot be replaced while it is live", live_details)
    # R26: the planner found that this zip was already installed here as a copy (plan.prior) and
    # resolved the session as identical to it (no second copy).
    duplicate = plan.prior is not None
    moves = _move_plan(plan) if move_existing and not duplicate else None
    if moves is not None and plan.live:
        raise ImportFailed(f"session {plan.sid} is running; it cannot be moved while it is live", live_details)
    # R44: the launch folder the move would read must be one this machine can trust; refused before any write.
    move_launch = _move_launch(moves[0], plan.sid) if moves is not None and moves[0] is not None else None
    try:
        fetch = {g["rel"]: _fetch_needed(plan, g) for g in plan.git_actions if g["action"] == "fetch"}
    except Exception as e:
        raise _not_started("plan failed", e) from e

    def resume_at(moved: bool) -> Path | None:
        return _prior_folder(plan) if duplicate else _resume_folder(plan, moved)

    if not _has_work(plan, moves, fetch):
        git = []
        for g in plan.git_actions:
            entry = _git_entry(g)
            if g["action"] == "fetch":
                entry["action"] = "up-to-date"
            git.append(entry)
        return _report(plan, changed=False, import_id=None, log=None, c=None, git=git,
                       resume_at=resume_at(False), verification={"ok": True, "errors": []}, staging=None)

    try:
        extract_verified(plan.zip_path, plan.manifest, plan.staging)
    except Exception as e:
        raise _not_started("extract failed", e) from e
    keep = os.environ.get("ST_KEEP_STAGING") == "1"
    log: _Log | None = None
    try:
        if plan.session_action == "replace" or moves is not None:
            _check_not_live(env, plan, "while the zip was extracted")  # I4: before anything is written
        log = _Log(env.claude_dir.joinpath(*_IMPORTS, plan.import_id), {
            "import_id": plan.import_id, "zip_identity": plan.zip_identity, "source_sid": plan.sid,
            "zip": str(plan.zip_path), "dest": str(plan.dest), "sid": plan.sid,
            "new_sid": plan.new_sid, "status": plan.status, "session_action": plan.session_action,
            "label": plan.label, "created_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        })
        c = _Ctx(env, plan, PathMap(plan.pathmap_pairs), log,
                 {f["path"].casefold(): f for f in plan.manifest["files"]}, move_launch=move_launch)
        log.mkdirs(plan.dest)
        _install_project(c)
        _install_git(c, fetch)
        source = _install_session_side(c, moves)
        _install_memory(c)
        if plan.session_action in _INSTALLS:
            _append_history(c)
        _install_transcript(c, source)
        c.count("backups", sum(1 for e in log.entries if e["op"] == "backup"))
        verification = _verify(c)
        log.finish(verification)
    except BaseException as e:
        if log is not None:
            log.fail(_describe(e))
        if isinstance(e, _SessionLive):
            # I4: no backup was made. Before the log existed nothing was written (import_id None); after, the
            # project files and git written so far are logged, and undo reverses them.
            raise ImportFailed(str(e), {**live_details, "import_id": plan.import_id if log is not None else None,
                                        "log": str(log.path) if log is not None else None,
                                        "error": str(e)}) from e
        if isinstance(e, Exception):
            raise ImportFailed(f"import failed: {_describe(e)}", {
                "import_id": plan.import_id if log is not None else None,
                "log": str(log.path) if log is not None else None,
                "error": _describe(e),
            }) from e
        raise
    finally:
        if not keep:
            _remove_tree(plan.staging)
    return _report(plan, changed=True, import_id=plan.import_id, log=log.path, c=c, git=c.git,
                   resume_at=resume_at(moves is not None), verification=verification,
                   staging=plan.staging if keep else None)
