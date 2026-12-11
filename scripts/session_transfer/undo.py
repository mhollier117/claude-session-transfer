"""Apply-incoming and undo, driven by an import's log (spec 6.4). The log format and the undo
contract are in importer.py's module docstring.

apply_incoming(env, import_id, files=None) swaps in the incoming versions of conflicting project
files. The import wrote each one as a `.incoming` copy beside its original. apply_incoming moves the
original to this import's backups folder, then renames the `.incoming` copy over it. The entries go
into the same log, write-ahead, as the importer's do:

    {"op": "backup", "path": <original>, "backup": <backups/<n>-<name>>}
    {"op": "create", "path": <original>, "sha256", "kind": "applied", "rel", "incoming": <the copy>}

So undo puts the original back, and the copy is gone. The create's sha256 is the hash the import
wrote the copy with. A copy edited since then is still applied, but undo keeps it (as changed)
instead of deleting the edit. A batch logs all its backups and saves the log once, makes them,
then does the same for its creates, so the log is not rewritten twice per file.

undo_import(env, import_id) reverses an import in phases. A single reverse walk cannot restore a
replaced session: a folder cannot be renamed onto one that a later create made again at its path.
Before any of them, it refuses (UndoError "session-live", ruling R28) while a session the import
installed, replaced or moved is running: the installed sid (new_sid for a copy), and the sid of
every transcript it created or backed up. A copy's source session is not touched by its undo.

a. creates, newest first. A present file is deleted when its sha256 matches. With a null sha256, it
   is deleted when the file matches the entry's `expected` hash, or when the entry is `atomic` and
   the file is not newer than the importer's last save of the log plus 2 seconds (ruling R30). Such
   a file can only have come by an atomic rename into a free or just backed-up path, and the log is
   saved right after each one; a newer one (a transcript resumed after a hard stop) is the user's.
   Any other present file is kept and reported as changed; a missing one is already undone.
   A `.git` folder the import created (it is in created_dirs) is removed whole at the end of this
   phase when nobody committed in it (ruling R29, amended and clarified). That holds when every
   ref file in it, at any depth (HEAD, packed-refs, refs/**, reftable/**, in modules/<path>/ and
   worktrees/<name>/ too), is one the import wrote and, if present, still has its logged hash, and
   it has no worktree folder the import did not make. Reflogs never count: a logs/ folder directly
   inside a git dir (a folder holding HEAD that is the .git, modules/<path>/ or worktrees/<name>/).
   Any other `logs` folder (a submodule at logs or vendor/logs, a worktree named logs) is ordinary. A logged ref file that is missing is no change (a hard
   stop inside the install batch). Changes elsewhere in it (the index after `git status`, logs, new
   objects, config, hooks) do not keep it. Otherwise the whole `.git` stays (kept_git_dirs), and so
   do the project files the import wrote in that repo's work tree (kept), so the repo keeps its
   files, and so does any `.git` nested in that work tree. A `.git` that was there before (the
   fetch case) is never removed;
b. temp files a hard stop left beside an atomic create (rewrite_jsonl's `<name>.tmp`), if modified
   since the import began. Only atomic creates: a `.tmp` beside a project file may be the user's;
c. created_dirs that are now empty, deepest first; a folder still holding something stays and is
   reported;
d. backups, newest first: each is moved back to its path. A backup that is missing was logged but
   never made, and is skipped. A path that is taken (by a changed file kept in phase a, or a file
   the user made) is a conflict: both are kept;
e. git refs (ruling R25): under the logged prefix only, refs missing from refs_before are deleted
   and refs that moved are reset to it. A ref of refs_before that is gone now was deleted by the
   user (a fetch never deletes) and stays gone;
f. history.jsonl lines are left, by design, and counted;
g. the log is marked `undone: true`, and a second undo is refused (UndoError "already-undone").

An undo that met an error (a file held open by another program, git failing) leaves the log not
undone, and can be run again. That is safe because its progress is durable (ruling R31):
- phase a records each create's outcome on its entry (`undo`: removed, missing, changed or kept)
  and the log is saved before phase d;
- phase d marks each backup "restoring" (saved) before its move and "restored" (saved) after;
- a re-run skips every entry with an outcome, settles a "restoring" one from what is on disk
  (backup there, path free: move it; path there, backup gone: restored; both there: conflict), and
  never deletes a create or removes a created folder at or below a restored or never-made backup.
Without this, a re-run could not tell an original that the first run put back from the import's
file at the same path, and a round trip has many byte-identical ones.

Known limit (Minor, deferred by the review): two fetches with the same label must be undone newest
first. If the older one is undone first, it puts the prefix back as it was before both. The newer
one's undo then moves any ref that existed before both fetches to the value the older fetch gave
it, because that value is in the newer one's refs_before.

The first time apply-incoming or undo saves a log, it records the importer's last save time as
`import_saved_ns` (the file's modified time before that), so R30 measures against the importer's
save even after the log was saved again.
"""

from __future__ import annotations

import json
import os
import re
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Callable

from . import gitops, liveness
from .archive import _remove_tree
from .env import Env, lp, replace_with_retry
from .gitops import _IMPORT_REF_PREFIX
from .importer import _IMPORTS, _SHA_RE, _describe, _key, _move, _sha256
from .planner import _Private, _executable_config

_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_BACKUP_N_RE = re.compile(r"(\d+)-")
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_SLACK_NS = 2 * 10**9  # file times and the clock are not exact
_REF_FILES = frozenset({"head", "packed-refs"})  # in a .git, casefolded (R29)
_REF_DIRS = frozenset({"refs", "reftable"})
_KEPT_GIT = "new commits or refs since import"
_INSIDE_KEPT = "inside a kept repo's work tree"


class UndoError(Exception):
    """apply-incoming or undo cannot run. details: import_id, reason (invalid-id, not-found,
    unreadable, already-undone, session-live; then also sid)."""

    def __init__(self, message: str, details: dict | None = None):
        super().__init__(message)
        self.details: dict = dict(details or {})


# --------------------------------------------------------------------------- the log


class _ImportLog:
    """An import's log.json, loaded to be read, appended to and saved as importer._Log saves it.
    The dict is changed in place, so its keys keep their order (_prior_copy reads zip_identity
    from the top of the file)."""

    def __init__(self, env: Env, import_id: str) -> None:
        if not isinstance(import_id, str) or not _ID_RE.fullmatch(import_id):
            raise UndoError(f"not an import id: {import_id!r}", {"import_id": import_id, "reason": "invalid-id"})
        self.import_id = import_id
        self.folder = env.claude_dir.joinpath(*_IMPORTS, import_id)
        self.path = self.folder / "log.json"
        self.backups = self.folder / "backups"
        try:
            with open(lp(self.path), "rb") as f:
                data = json.loads(f.read())
                mtime_ns = os.fstat(f.fileno()).st_mtime_ns
        except FileNotFoundError:
            raise UndoError(f"there is no import {import_id} on this machine",
                            {"import_id": import_id, "reason": "not-found"}) from None
        except (OSError, ValueError, RecursionError) as e:
            raise UndoError(f"the log of import {import_id} cannot be read: {_describe(e)}",
                            {"import_id": import_id, "reason": "unreadable"}) from e
        if (not isinstance(data, dict) or not isinstance(data.get("entries"), list)
                or not all(isinstance(e, dict) for e in data["entries"])):
            raise UndoError(f"the log of import {import_id} is not an import log",
                            {"import_id": import_id, "reason": "unreadable"})
        if data.get("undone"):
            raise UndoError(f"import {import_id} is already undone", {"import_id": import_id, "reason": "already-undone"})
        self.data = data
        saved = data.get("import_saved_ns")
        self.import_saved_ns: int = saved if isinstance(saved, int) and not isinstance(saved, bool) else mtime_ns

    @property
    def entries(self) -> list[dict]:
        return self.data["entries"]

    def drop(self, entry: dict) -> None:
        """Remove an entry whose action did not happen (as importer._Log.fail trims them)."""
        self.data["entries"] = [e for e in self.entries if e is not entry]

    def save(self) -> None:
        self.data.setdefault("import_saved_ns", self.import_saved_ns)  # R30's reference, kept once
        body = json.dumps(self.data, ensure_ascii=False, indent=1).encode("utf-8")
        tmp = self.folder / "log.json.tmp"
        with open(lp(tmp), "wb") as f:
            f.write(body)
        replace_with_retry(lp(tmp), lp(self.path))

    def next_backup(self, name: str) -> Path:
        """A free backups/<n>-<name>, n above every number the log's entries or the folder use.
        Entries alone undercount: a failed import's log drops backups that were never made."""
        names = [Path(e["backup"]).name for e in self.entries
                 if e.get("op") == "backup" and isinstance(e.get("backup"), str)]
        try:
            with os.scandir(lp(self.backups)) as it:
                names.extend(x.name for x in it)
        except OSError:
            pass
        n = 1 + max((int(m.group(1)) for m in map(_BACKUP_N_RE.match, names) if m), default=0)
        while os.path.lexists(lp(self.backups / f"{n}-{name}")):
            n += 1
        return self.backups / f"{n}-{name}"


# --------------------------------------------------------------------------- helpers


def _rel_key(rel: str) -> str:
    return rel.replace("\\", "/").strip("/").casefold()


def _under(path: str, folder: str) -> bool:
    return _key(path).startswith(_key(folder) + "\\")


def _unlink(path) -> None:
    """Delete a file; a read-only one (git makes its objects read-only) is made writable first."""
    try:
        os.unlink(lp(path))
    except PermissionError:
        os.chmod(lp(path), stat.S_IWRITE)
        os.unlink(lp(path))


def _not_empty(folder: str) -> bool:
    try:
        with os.scandir(lp(folder)) as it:
            return any(True for _ in it)
    except OSError:
        return False


def _started_ns(data: dict) -> int | None:
    """The import's created_at as nanoseconds since the epoch; None if the log has none."""
    try:
        t = datetime.strptime(data["created_at"], "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=UTC)
    except (KeyError, TypeError, ValueError):
        return None
    return (t - _EPOCH) // timedelta(microseconds=1) * 1000


def _matches(e: dict, saved_ns: int) -> bool:
    """Phase a: is the file at a create's path the one the import wrote? saved_ns: the importer's
    last save of the log (R30). OSError if the file cannot be read."""
    path = e["path"]
    if not os.path.isfile(lp(path)):
        return False  # a folder (or something else) where the import wrote a file
    want = e.get("sha256")
    if want is None and e.get("atomic"):
        return os.stat(lp(path)).st_mtime_ns <= saved_ns + _SLACK_NS
    if want is None:
        want = e.get("expected")
    return isinstance(want, str) and _sha256(path) == want


def _touched_sids(env: Env, data: dict) -> set[str]:
    """R28: the sessions an import installed, replaced or moved: the installed sid (new_sid for a
    copy, none for a skip), and the name of every transcript it created or backed up."""
    action, sid, new_sid = data.get("session_action"), data.get("sid"), data.get("new_sid")
    if action == "copy":
        named = [new_sid]
    elif action in ("install", "replace"):
        named = [sid]
    elif action == "skip":
        named = []
    else:  # an unknown log: both
        named = [sid, new_sid]
    out = {s for s in named if isinstance(s, str) and s}
    projects = _key(env.claude_dir / "projects")
    for e in data["entries"]:
        path = e.get("path")
        if not isinstance(path, str):
            continue
        p = Path(path)
        if (e.get("op") == "create" and e.get("kind") == "transcript") or (
                e.get("op") == "backup" and p.suffix.casefold() == ".jsonl" and _key(p.parent.parent) == projects):
            out.add(p.stem)
    return out


def _git_rel_parts(path: str, git_dir: str) -> list[str]:
    return os.path.relpath(_key(path), _key(git_dir)).split("\\")


def _git_dir_test(git_dir: str, logged: set[str]) -> Callable[[list[str]], bool]:
    """R29 (clarified): is this folder below the .git (parts casefolded; [] is the .git itself) a
    git dir? Only the .git itself, modules/<any path>/ or worktrees/<name>/ holding a HEAD (on disk
    or logged). Only a logs/ folder directly inside a git dir holds reflogs."""
    cache: dict[tuple, bool] = {}

    def is_git_dir(parts: list[str]) -> bool:
        if not parts:
            return True
        if not ((parts[0] == "modules" and len(parts) >= 2) or (parts[0] == "worktrees" and len(parts) == 2)):
            return False
        t = tuple(parts)
        if t not in cache:
            head = os.path.join(git_dir, *parts, "HEAD")
            cache[t] = _key(head) in logged or os.path.isfile(lp(head))
        return cache[t]

    return is_git_dir


def _is_ref_file(parts: list[str], is_git_dir: Callable[[list[str]], bool]) -> bool:
    """R29 (amended, clarified): a ref file at any depth in a .git, so in modules/<path>/ and
    worktrees/<name>/ too: HEAD or packed-refs, or anything under a refs/ or reftable/ folder; never
    anything under a reflog folder (a logs/ folder directly inside a git dir). Any other `logs`
    component (a submodule at logs or vendor/logs, a worktree named logs) is an ordinary folder.
    parts: the path below the .git, casefolded."""
    for i, p in enumerate(parts[:-1]):
        if p in _REF_DIRS:
            return True
        if p == "logs" and is_git_dir(parts[:i]):
            return False
    return parts[-1] in _REF_FILES


def _git_refs_changed(git_dir: str, creates: list[dict]) -> bool:
    """R29 (amended): has anyone committed in this .git since the import? True when it holds a ref
    file the import did not write, a ref file whose content differs from the hash logged for it, or
    a worktree folder (in a worktrees/ folder directly inside a git dir) the import did not make. A
    logged ref file that is missing is no change: a hard stop inside the install batch leaves later
    ones unwritten."""
    gk = _key(git_dir)
    mine = [e for e in creates if e.get("kind") == "git" and _under(e["path"], git_dir)]
    is_git_dir = _git_dir_test(git_dir, {_key(e["path"]) for e in mine})
    logged: dict[str, dict] = {}
    logged_dirs: set[str] = set()
    for e in mine:
        k = _key(e["path"])
        if _is_ref_file(_git_rel_parts(e["path"], git_dir), is_git_dir):
            logged[k] = e
        d = os.path.dirname(k)
        while d.startswith(gk + "\\") and d not in logged_dirs:
            logged_dirs.add(d)
            d = os.path.dirname(d)
    for e in logged.values():
        path = e["path"]
        if not os.path.lexists(lp(path)):
            continue
        want = e.get("sha256") or e.get("expected")
        try:
            if not os.path.isfile(lp(path)) or _sha256(path) != want:
                return True
        except OSError:
            return True
    base = lp(git_dir)
    for dirpath, dirnames, names in os.walk(base):
        rel = os.path.relpath(dirpath, base)
        parts = [] if rel == "." else [p.casefold() for p in rel.split("\\")]
        if not any(p in _REF_DIRS for p in parts):
            if is_git_dir(parts):
                dirnames[:] = [d for d in dirnames if d.casefold() != "logs"]  # its reflogs: never refs
            if parts and parts[-1] == "worktrees" and is_git_dir(parts[:-1]):
                if any(_key(os.path.join(git_dir, rel, d)) not in logged_dirs for d in dirnames):
                    return True  # a worktree added since the import
        for n in names:
            if _is_ref_file(parts + [n.casefold()], is_git_dir) and _key(os.path.join(git_dir, rel, n)) not in logged:
                return True
    return False

def _created_git_dirs(created_dirs: list[str], creates: list[dict]) -> list[str]:
    """The .git folders the import made (in created_dirs) and installed git files into."""
    found: dict[str, str] = {}
    for d in created_dirs:
        if Path(d).name.casefold() == ".git":
            found.setdefault(_key(d), d)
    git_files = [e["path"] for e in creates if e.get("kind") == "git"]
    return [d for d in found.values() if any(_under(p, d) for p in git_files)]


# --------------------------------------------------------------------------- apply-incoming


def apply_incoming(env: Env, import_id: str, files: list[str] | None = None) -> dict:
    """Put the incoming versions of the import's conflicting project files in place (see the
    module docstring). files limits it to those project-relative names ("/" or "\\", any case).

    Returns {import_id, applied, missing, blocked, failed, executable_config, log}:
    - applied: the rels now holding the incoming version;
    - missing: rels whose .incoming copy is gone (applied before, or removed), and names in files
      that the import has no .incoming copy for;
    - blocked: rels whose target is in the Claude dir now (a junction made since, ruling R21);
    - failed: [{rel, error}] for files that could not be moved (left as they were);
    - executable_config: the applied rels that are executable config (planner's list, R22).

    Raises UndoError when the import is unknown or already undone.
    """
    log = _ImportLog(env, import_id)
    wanted = None if files is None else {_rel_key(f): f for f in files}
    out: dict = {"import_id": import_id, "applied": [], "missing": [], "blocked": [], "failed": [],
                 "executable_config": [], "log": str(log.path)}
    private = _Private(env)
    seen: set[str] = set()
    todo: list[dict] = []
    for e in log.entries:
        rel, incoming, original = e.get("rel"), e.get("path"), e.get("original")
        if e.get("op") != "create" or e.get("kind") != "incoming" or not all(
                isinstance(x, str) for x in (rel, incoming, original)):
            continue
        k = _rel_key(rel)
        if k in seen or (wanted is not None and k not in wanted):
            continue
        seen.add(k)
        item = {"rel": rel, "incoming": Path(incoming), "original": Path(original)}
        if not os.path.isfile(lp(incoming)):
            out["missing"].append(rel)
            continue
        if private.refused(item["original"]):
            out["blocked"].append(rel)
            continue
        item["sha256"] = e.get("sha256") or e.get("expected")
        if not isinstance(item["sha256"], str):
            try:
                item["sha256"] = _sha256(incoming)
            except OSError as ex:
                out["failed"].append({"rel": rel, "error": _describe(ex)})
                continue
        todo.append(item)
    if wanted is not None:
        out["missing"].extend(f for k, f in wanted.items() if k not in seen)
    if not todo:
        return out

    # 1. Back up the originals: log every backup, save, then move them.
    for item in todo:
        if os.path.lexists(lp(item["original"])):
            item["backup"] = {"op": "backup", "path": str(item["original"]),
                              "backup": str(log.next_backup(item["original"].name))}
            log.entries.append(item["backup"])
    ready: list[dict] = []
    if any("backup" in item for item in todo):
        log.save()
        os.makedirs(lp(log.backups), exist_ok=True)
    for item in todo:
        if "backup" in item:
            try:
                _move(item["original"], Path(item["backup"]["backup"]))
            except OSError as ex:
                log.drop(item["backup"])
                out["failed"].append({"rel": item["rel"], "error": _describe(ex)})
                continue
        ready.append(item)

    # 2. Move each incoming copy over its (now free) original: log every create, save, then move.
    for item in ready:
        item["create"] = {"op": "create", "path": str(item["original"]), "sha256": item["sha256"],
                          "kind": "applied", "rel": item["rel"], "incoming": str(item["incoming"])}
        log.entries.append(item["create"])
    if ready:
        log.save()
    for item in ready:
        try:
            if os.path.lexists(lp(item["original"])):  # appeared since its backup: never overwritten
                raise FileExistsError(f"{item['original']} appeared while the incoming copy was applied")
            _move(item["incoming"], item["original"])
        except OSError as ex:
            out["failed"].append({"rel": item["rel"], "error": _describe(ex)})
            log.drop(item["create"])
            backup = item.get("backup")
            if backup is not None and not os.path.lexists(lp(item["original"])):
                try:
                    _move(Path(backup["backup"]), item["original"])
                    log.drop(backup)
                except OSError:
                    pass  # still logged: undo puts it back
            continue
        out["applied"].append(item["rel"])
        if _executable_config(item["rel"]):
            out["executable_config"].append(item["rel"])
    log.save()
    return out


# --------------------------------------------------------------------------- undo


def _undo_refs(e: dict, out: dict) -> None:
    """Phase e for one git-refs entry."""
    repo, prefix, before = e.get("repo"), e.get("prefix"), e.get("refs_before")

    def skip(reason: str) -> None:
        out["refs_skipped"].append({"repo": repo, "prefix": prefix, "reason": reason})

    if not isinstance(repo, str) or not isinstance(prefix, str) or not isinstance(before, dict):
        return skip("malformed")
    if (not prefix.startswith(_IMPORT_REF_PREFIX) or not prefix.endswith("/") or ".." in prefix
            or len(prefix) <= len(_IMPORT_REF_PREFIX) + 1):
        return skip("not-an-import-prefix")  # the log is a file anyone can edit
    if not os.path.isdir(lp(repo)):
        return skip("repo-missing")
    if gitops.is_long(repo):
        return skip("long-path")  # ruling R27: git cannot run there
    now = gitops.list_refs(Path(repo), prefix.rstrip("/"))
    if now is None:
        out["errors"].append({"repo": repo, "error": f"git cannot list the refs under {prefix}"})
        return
    now = {ref: sha for ref, sha in now.items() if ref.startswith(prefix)}
    want = {ref: sha for ref, sha in before.items()
            if isinstance(ref, str) and ref.startswith(prefix) and isinstance(sha, str) and _SHA_RE.fullmatch(sha)}
    for ref in sorted(now):
        if ref not in want:
            args, done = ("update-ref", "-d", ref, now[ref]), out["refs_deleted"]
        elif now[ref] != want[ref]:
            args, done = ("update-ref", ref, want[ref], now[ref]), out["refs_reset"]
        else:
            continue
        r = gitops.git(*args, cwd=Path(repo), check=False)
        if r.returncode == 0:
            done.append(ref)
        else:
            out["errors"].append({"repo": repo, "ref": ref,
                                  "error": (r.stderr or "").strip() or f"git exit {r.returncode}"})


def undo_import(env: Env, import_id: str) -> dict:
    """Reverse an import from its log, in the phases of the module docstring.

    Returns {import_id, complete, removed, removed_git_dirs, kept_git_dirs, kept, changed,
    tmp_removed, removed_dirs, kept_dirs, restored, conflicts, skipped_missing_backups,
    refs_deleted, refs_reset, refs_skipped, history_lines_left, errors, log}. removed,
    removed_dirs, skipped_missing_backups and history_lines_left are counts (removed: files deleted
    one by one; a removed .git is listed in removed_git_dirs instead); kept_git_dirs are
    {path, reason} (R29) and kept the project files left for such a repo; conflicts are
    {path, backup}; refs_skipped are {repo, prefix, reason}; errors are {path or repo, error}.
    complete is False when an error left something undone; the log is then not marked undone, and
    undo can be run again.

    Raises UndoError when the import is unknown or already undone, or when a session it installed,
    replaced or moved is running (R28; nothing is changed then).
    """
    log = _ImportLog(env, import_id)
    live = _touched_sids(env, log.data) & liveness.live_session_ids(env.claude_dir)
    if live:
        sid = sorted(live)[0]
        raise UndoError(f"session {sid} is running; close it, then undo",
                        {"import_id": import_id, "reason": "session-live", "sid": sid})
    entries = log.entries
    saved_ns = log.import_saved_ns
    out: dict = {"import_id": import_id, "complete": False, "removed": 0, "removed_git_dirs": [],
                 "kept_git_dirs": [], "kept": [], "changed": [], "tmp_removed": [], "removed_dirs": 0,
                 "kept_dirs": [], "restored": [], "conflicts": [], "skipped_missing_backups": 0,
                 "refs_deleted": [], "refs_reset": [], "refs_skipped": [], "history_lines_left": 0,
                 "errors": [], "log": str(log.path)}
    errors = out["errors"]
    creates = [e for e in entries if e.get("op") == "create" and isinstance(e.get("path"), str)]
    backups = [e for e in entries if e.get("op") == "backup" and isinstance(e.get("path"), str)
               and isinstance(e.get("backup"), str)]
    created_dirs = [d for d in log.data.get("created_dirs") or [] if isinstance(d, str)]
    # R31 (d): paths that hold their original again (a backup marked restored), or never lost it
    # (a backup that is gone: logged, never made). Nothing at or below them is the import's.
    settled = [_key(e["path"]) for e in backups
               if e.get("undo") == "restored" or not os.path.lexists(lp(e["backup"]))]

    def at_or_under(p: str, keys: list[str]) -> bool:
        k = _key(p)
        return any(k == s or k.startswith(s + "\\") for s in keys)

    def at_settled(p: str) -> bool:
        return bool(settled) and at_or_under(p, settled)

    # a. creates, newest first. Each outcome is recorded on its entry (R31): a re-run skips it.
    # A .git the import made goes as a whole, unless someone committed in it: then it stays, and so
    # do the project files of its work tree (R29). A .git kept once stays kept.
    git_dirs = _created_git_dirs(created_dirs, creates)
    kept_roots = []
    for g in git_dirs:
        sticky = any(e.get("undo") == "kept" and _under(e["path"], g) for e in creates)
        if os.path.lexists(lp(g)) and (sticky or _git_refs_changed(g, creates)):
            out["kept_git_dirs"].append({"path": g, "reason": _KEPT_GIT})
            kept_roots.append(str(Path(g).parent))
    for g in git_dirs:  # a repo nested in a kept repo's work tree stays with it
        if os.path.lexists(lp(g)) and str(Path(g).parent) not in kept_roots and any(_under(g, r) for r in kept_roots):
            out["kept_git_dirs"].append({"path": g, "reason": _INSIDE_KEPT})
    kept_roots += [str(Path(k["path"]).parent) for k in out["kept_git_dirs"] if k["reason"] == _INSIDE_KEPT]
    git_keys, root_keys = [_key(g) for g in git_dirs], [_key(r) for r in kept_roots]
    for e in reversed(creates):
        path, done = e["path"], e.get("undo")
        if done is not None:  # decided by an earlier run; still reported while the file is there
            if done in ("changed", "kept") and e.get("kind") != "git" and os.path.lexists(lp(path)):
                out[done].append(path)
            continue
        if git_keys and at_or_under(path, git_keys):
            continue  # decided with its .git, below
        if at_settled(path) or not os.path.lexists(lp(path)):
            e["undo"] = "missing"
            continue
        if e.get("kind") == "project" and root_keys and at_or_under(path, root_keys):
            e["undo"] = "kept"
            out["kept"].append(path)
            continue
        try:
            if not _matches(e, saved_ns):
                e["undo"] = "changed"
                out["changed"].append(path)
                continue
            _unlink(path)
        except OSError as ex:
            errors.append({"path": path, "error": _describe(ex)})
            continue
        e["undo"] = "removed"
        out["removed"] += 1
    for g in git_dirs:
        inside = [e for e in creates if e.get("undo") is None and _under(e["path"], g)]
        if str(Path(g).parent) in kept_roots:
            for e in inside:
                e["undo"] = "kept"
            continue
        if os.path.lexists(lp(g)):
            _remove_tree(Path(g))
            if os.path.lexists(lp(g)):
                errors.append({"path": g, "error": "the folder could not be removed completely"})
                continue
            out["removed_git_dirs"].append(g)
        for e in inside:
            e["undo"] = "removed"

    # b. temp files left beside atomic creates by a hard stop.
    since = _started_ns(log.data)
    for e in reversed(creates):
        if not e.get("atomic") or since is None:
            continue
        tmp = Path(e["path"]).with_suffix(".tmp")  # jsonl.rewrite_jsonl's temp name
        try:
            st = os.stat(lp(tmp), follow_symlinks=False)
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode) or st.st_mtime_ns < since - _SLACK_NS:
            continue
        try:
            _unlink(tmp)
        except OSError as ex:
            errors.append({"path": str(tmp), "error": _describe(ex)})
            continue
        out["tmp_removed"].append(str(tmp))

    # c. created folders that are empty now, deepest first (a folder may be listed twice). Not a
    # kept repo's folders (R29), nor one at or below a restored backup (an original, maybe empty).
    unique: dict[str, str] = {}
    for d in reversed(created_dirs):
        unique.setdefault(_key(d), d)
    for d in sorted(unique.values(), key=lambda d: len(Path(d).parts), reverse=True):
        if any(_key(d) == _key(r) or _under(d, r) for r in kept_roots) or at_settled(d):
            continue
        try:
            os.rmdir(lp(d))
        except FileNotFoundError:
            continue
        except OSError as ex:
            if _not_empty(d):
                out["kept_dirs"].append(d)
            else:
                errors.append({"path": d, "error": _describe(ex)})
            continue
        out["removed_dirs"] += 1
    log.save()  # R31 (a): phase a's outcomes are on disk before any backup comes back

    # d. backups, newest first, write-ahead (R31 b): marked "restoring" and saved, moved, then
    # marked "restored". A "restoring" left by a hard stop is settled from what is on disk.
    todo: list[dict] = []
    for e in reversed(backups):
        path, backup, state = e["path"], e["backup"], e.get("undo")
        if state == "restored":
            continue
        have_backup, have_path = os.path.lexists(lp(backup)), os.path.lexists(lp(path))
        if state == "restoring":
            if have_backup and not have_path:
                todo.append(e)  # the move never happened: do it now
            elif have_path and not have_backup:
                e["undo"] = "restored"  # the move happened; its mark did not
                out["restored"].append(path)
            elif have_path:
                out["conflicts"].append({"path": path, "backup": backup})
            else:
                out["skipped_missing_backups"] += 1
            continue
        if not have_backup:
            out["skipped_missing_backups"] += 1  # logged, never made
        elif have_path:
            out["conflicts"].append({"path": path, "backup": backup})
        else:
            todo.append(e)
    for e in todo:
        e["undo"] = "restoring"
    if todo:
        log.save()
    for e in todo:
        path, backup = e["path"], e["backup"]
        if os.path.lexists(lp(path)):  # taken since the check (by a restore before it)
            out["conflicts"].append({"path": path, "backup": backup})
            continue
        try:
            os.makedirs(lp(Path(path).parent), exist_ok=True)
            _move(Path(backup), Path(path))
        except OSError as ex:
            errors.append({"path": path, "error": _describe(ex)})
            continue
        e["undo"] = "restored"
        out["restored"].append(path)
    if todo:
        log.save()
    # e. git refs; f. history lines.
    for e in reversed(entries):
        if e.get("op") == "git-refs":
            _undo_refs(e, out)
        elif e.get("op") == "history-append" and isinstance(e.get("count"), int):
            out["history_lines_left"] += e["count"]

    # g. the log.
    out["complete"] = not errors
    if errors:
        log.data["undo_errors"] = errors
    else:
        log.data.pop("undo_errors", None)
        log.data["undone"] = True
        log.data["undone_at"] = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    log.save()
    if not errors:
        try:
            os.rmdir(lp(log.backups))  # empty once every backup is back; kept when one is not
        except OSError:
            pass
    return out
