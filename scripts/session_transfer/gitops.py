"""Git helpers (spec 6.4). Every git call in the engine goes through git().

Ruling R48: a repo's own files may never steer or run anything.

- R48b: no call runs hooks, an fsmonitor or the untracked cache (_CONFIG), none inherits a variable
  that points git at another repository (_env), and `dirty` is never computed with a clean filter the
  repo's own config defines (_dirty): it is None then, with warning "git-dirty-unknown:<rel>". The
  system and global config stay on (ruling R49): they belong to the machine and the user, not the zip.
- R48c: before git runs in a repo the export uses, Python reads what git would follow first
  (_pointers_safe: commondir, a .git file's gitdir, core.worktree and include paths in the repo
  config, alternates). Anything that leaves the repo or this machine means git never runs there.
  Otherwise one rev-parse is checked against the Python walk (_trust): the top must be the folder
  holding the .git, and the git dir and common dir must be that .git (a worktree's or submodule's
  link may name another, local, git dir). When either check fails git's answer is ignored: the
  launch folder is the memory root, a repo row has no origin, commits, branch or dirty state, and the
  warning "git-redirect-ignored:<rel>" is added (rel: the repo folder relative to the launch folder,
  or the row's rel).
"""
from __future__ import annotations

import os
import re
import stat
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

from . import gitsafe
from .env import lp
from .safetext import is_safe_local_folder, is_safe_local_path

# Config overrides prepended to every call:
#   core.hooksPath=NUL         exported/imported repos are untrusted: never run their hooks.
#   safe.directory=*           a .git restored from a zip, or staged by another user/machine, would
#                              otherwise trip git's "dubious ownership" check and every call would fail.
#   core.fsmonitor=false       a copied repo may name an fsmonitor program (a way to run code, and a
#                              daemon that would also keep the folder locked); we never want one started.
#   core.untrackedCache=false  never use (or write) the untracked cache a copied index carries (R48b).
#   core.longpaths=true        files inside a repo (objects, refs) may pass 260 characters even when
#                              the repo folder itself is short enough for git (see LONG_PATH).
_CONFIG = ("-c", "core.hooksPath=NUL", "-c", "safe.directory=*", "-c", "core.fsmonitor=false",
           "-c", "core.untrackedCache=false", "-c", "core.longpaths=true")

# Inherited variables that would point git at another repository than the folder it runs in (R48c).
_REPO_VARS = frozenset({"GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
                        "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE"})

# Config scopes that belong to the user, not to a repo: a filter defined there is the user's own program
# (`git lfs install` puts filter.lfs in the global config). "command" is our own -c options.
_USER_SCOPES = frozenset({"system", "global", "command"})
_INCLUDE_DEPTH = 10  # git's own limit
_ALTERNATES_DEPTH = 5  # git's own limit

_SKIP_DIRS = {".git", "node_modules"}
_IMPORT_REF_PREFIX = "refs/remotes/import-"

LONG_PATH = 240
"""Ruling R27: a folder path this long or longer is never git's working directory.

CreateProcess rejects a cwd past about 258 characters (WinError 267), `git -C` cannot change to
it, and Git for Windows refuses a $GIT_DIR past about 220 characters in every form (--git-dir,
GIT_DIR, relative or \\\\?\\; checked with 2.56.1). So git cannot run against such a repo at all:
repo_root and memory_root walk up for .git in Python instead, git() reports failure instead of
crashing, and callers skip the git work (the planner's "skip-long-path")."""

GIT_DIR_LIMIT = 200
"""A git dir passed to git as an argument (a fetch source) must be shorter than this (git's own
limit is about 220)."""


def _strip(s: str) -> str:
    if s.startswith("\\\\?\\UNC\\"):
        return "\\\\" + s[len("\\\\?\\UNC\\"):]
    if s.startswith("\\\\?\\"):
        return s[len("\\\\?\\"):]
    return s


def is_long(path) -> bool:
    """True when path is too long to be git's working directory (R27)."""
    return len(os.path.abspath(_strip(str(path)))) >= LONG_PATH


def _env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k.upper() not in _REPO_VARS}
    env["GIT_TERMINAL_PROMPT"] = "0"  # never block on a credential prompt
    env["GIT_ASKPASS"] = ""
    env["LC_ALL"] = "C"  # same output format on every machine
    # Final review: `status` refreshes and rewrites the index when it can take index.lock. On the exporter's own
    # repo that lock can collide with the user's git (or an IDE) running at the same moment; never take it.
    env["GIT_OPTIONAL_LOCKS"] = "0"
    # Ruling R49 (reversing that part of R48b): the system and global config are left on. Git for
    # Windows installs the system config and the administrator controls it; its core.autocrlf=true and
    # other machine defaults are what makes `dirty` right. Only repo-local config can come from a zip.
    return env


def git(*args: str, cwd: Path, check: bool = True) -> subprocess.CompletedProcess[str]:
    """Run git with a list argv (never a shell). A missing git yields returncode 127, never an exception.

    With check=True a non-zero exit raises CalledProcessError (except 127, which is returned).
    A cwd of LONG_PATH characters or more is never handed to CreateProcess: the call fails with
    returncode 128, as git itself would (ruling R27).
    """
    argv = ["git", *_CONFIG, *args]
    if is_long(cwd):
        proc = subprocess.CompletedProcess(argv, 128, "", f"fatal: path too long for git (R27): {cwd}")
        if check:
            raise subprocess.CalledProcessError(128, argv, proc.stdout, proc.stderr)
        return proc
    try:
        proc = subprocess.run(
            argv, cwd=str(cwd), env=_env(), stdin=subprocess.DEVNULL, capture_output=True,
            text=True, encoding="utf-8", errors="replace",
        )
    except FileNotFoundError:
        return subprocess.CompletedProcess(argv, 127, "", "git not found")
    if check and proc.returncode != 0:
        raise subprocess.CalledProcessError(proc.returncode, argv, proc.stdout, proc.stderr)
    return proc


def _out(*args: str, cwd: Path) -> str | None:
    """Stripped stdout of a successful call, else None."""
    r = git(*args, cwd=cwd, check=False)
    return r.stdout.strip() if r.returncode == 0 else None


def _read_text(path: str, limit: int = 4096) -> str | None:
    try:
        with open(lp(path), "rb") as f:
            return f.read(limit).decode("utf-8", "replace")
    except OSError:
        return None


def _gitdir_line(dot_git: str) -> str | None:
    """The git dir a .git file names ("gitdir: <path>", relative to its folder when not absolute), as
    an absolute path (not looked at); None when the file is unreadable or malformed (git fails too)."""
    text = _read_text(dot_git)
    line = text.splitlines()[0].strip() if text and text.strip() else ""
    if not line.startswith("gitdir:") or not line[len("gitdir:"):].strip():
        return None
    return _git_path(line[len("gitdir:"):].strip(), os.path.dirname(dot_git))


def _walk_up(path) -> tuple[str, str, str] | None:
    """(work tree, git dir, kind) of the repo holding path, found without git (R27, R48c).

    Walks up from path: a .git folder holding HEAD is a repo root (kind "dir"); a .git file is a
    worktree or submodule link (kind "link") whose "gitdir:" line names its git dir. An unreadable or
    malformed .git file ends the walk with None, as git fails there.
    """
    d = os.path.abspath(_strip(str(path)))
    while True:
        g = os.path.join(d, ".git")
        if os.path.isdir(lp(g)):
            if os.path.isfile(lp(os.path.join(g, "HEAD"))):
                return d, g, "dir"
        elif os.path.isfile(lp(g)):
            git_dir = _gitdir_line(g)
            return (d, git_dir, "link") if git_dir is not None else None
        parent = os.path.dirname(d)
        if parent == d:
            return None
        d = parent


def _same_path(a: str, b: str) -> bool:
    return os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))


def _git_path(text: str, base: str) -> str:
    """A path as git prints or stores it (C:/x/y, or relative to base) as a plain absolute Windows path."""
    return os.path.normpath(os.path.join(base, text.replace("/", "\\")))


def _warn(warnings: list[str] | None, text: str) -> None:
    if warnings is not None and text not in warnings:
        warnings.append(text)


def _rel(top: str, launch) -> str:
    """The repo folder relative to the launch folder, "/"-separated ("." for the same folder)."""
    try:
        return os.path.relpath(top, os.path.abspath(_strip(str(launch)))).replace(os.sep, "/")
    except ValueError:
        return top


# --------------------------------------------------------------------------- R48c: before git runs


def _include_target(value: str, folder: str) -> str | None:
    """Where an include path points (relative to the including file's folder, ~ for home), when that is
    a safe local path; None otherwise."""
    if value.startswith("~"):
        value = os.path.expanduser(value)
        if value.startswith("~"):
            return None  # ~user: not something to resolve here
    target = _git_path(value, folder)
    return target if is_safe_local_path(target) else None


def _config_redirects(path: str, link: bool, depth: int = 0) -> bool:
    """True when the config file at path, or one it includes, could send git elsewhere before it answers:
    an include path that is not a safe local path, or core.worktree (in a .git folder's config always;
    in a link's git dir, where a submodule legitimately has one, when it is not a safe local folder)."""
    try:
        with open(lp(path), "rb") as f:
            data = f.read(gitsafe.CONFIG_LIMIT + 1)
    except OSError:
        return False  # no config (or none git could read either: git then fails on its own)
    if len(data) > gitsafe.CONFIG_LIMIT:
        return True
    folder = os.path.dirname(path)
    for e in gitsafe.parse_config(data)[0]:
        if (e.section, e.subsection, e.key) == ("core", None, "worktree"):
            if not link or e.value is None or not is_safe_local_folder(_git_path(e.value, folder)):
                return True
        elif e.key == "path" and e.value is not None and (
                (e.section == "include" and e.subsection is None) or (e.section == "includeif" and e.subsection)):
            target = _include_target(e.value, folder)
            if target is None or depth >= _INCLUDE_DEPTH:
                return True
            if os.path.isfile(lp(target)) and _config_redirects(target, link, depth + 1):
                return True
    return False


def _alternates_redirect(objects: str, depth: int = 0) -> bool:
    """True when objects/info/alternates (or an alternate's own, recursively) names an object store that
    is not at a safe local path, or one written in a quoted form."""
    text = _read_text(os.path.join(objects, "info", "alternates"), limit=65536)
    for line in (text or "").split("\n"):
        line = line.rstrip("\r")
        if not line or line.startswith("#"):
            continue
        if line.startswith('"'):
            return True
        target = _git_path(line, objects)
        if not is_safe_local_path(target):
            return True
        if depth < _ALTERNATES_DEPTH and os.path.isdir(lp(target)) and _alternates_redirect(target, depth + 1):
            return True
    return False


def _pointers_safe(top: str, git_dir: str, kind: str) -> str | None:
    """The repo's common git dir, when nothing git reads before answering can send it to another
    repository or off this machine; None otherwise. Python only, before any git call (R48c).

    - A .git folder: it holds no commondir or gitdir (git writes those only for worktrees and
      submodules, under worktrees/ and modules/), and its config sets no core.worktree.
    - A .git file (worktree, submodule): its git dir, and the commondir that git dir names, are safe
      local folders (safetext.is_safe_local_folder); a core.worktree in its config is one too.
    - Either: every include path in the config (and in the git dir's config.worktree, which takes the
      same core.worktree rule) is a safe local path, and so is every alternate object store.
    """
    if kind == "dir":
        if any(os.path.lexists(lp(os.path.join(git_dir, n))) for n in ("commondir", "gitdir")):
            return None
        common = git_dir
    else:
        if not is_safe_local_folder(git_dir):
            return None
        common = git_dir
        rel = (_read_text(os.path.join(git_dir, "commondir")) or "").strip()
        if rel:
            common = _git_path(rel, git_dir)
            if not is_safe_local_folder(common):
                return None
    # The shared config, and the per-worktree one git reads once extensions.worktreeConfig is set
    # (checked whether or not it is: a stale one is no reason to let git follow it).
    for cfg in (os.path.join(common, "config"), os.path.join(git_dir, "config.worktree")):
        if _config_redirects(cfg, link=kind == "link"):
            return None
    if _alternates_redirect(os.path.join(common, "objects")):
        return None
    return common


_OK, _REDIRECT, _FAILED = "ok", "redirect", "failed"


class _Answer(NamedTuple):
    state: str  # _OK: the paths below are the repo's own; _REDIRECT: ignore git; _FAILED: git could not say
    top: str | None = None  # the work tree, as git prints it
    git_dir: str | None = None
    common: str | None = None


def _trust(top: str, git_dir: str, kind: str) -> _Answer:
    """Check the repo whose .git the Python walk found in top (R48c; see the module docstring).

    A folder too long for git (R27) gets the walk's own answer once its pointers are safe.
    """
    common = _pointers_safe(top, git_dir, kind)
    if common is None:
        return _Answer(_REDIRECT)
    if is_long(top):
        return _Answer(_OK, top, git_dir, common)
    r = git("rev-parse", "--show-toplevel", "--git-dir", "--git-common-dir", cwd=Path(top), check=False)
    lines = r.stdout.splitlines() if r.returncode == 0 else []
    if len(lines) != 3:
        return _Answer(_FAILED)
    got_top, got_dir, got_common = (_git_path(x, top) for x in lines)  # relative ones are relative to top
    if not all(is_safe_local_folder(p) for p in (got_top, got_dir, got_common)):
        return _Answer(_REDIRECT)
    if not (_same_path(got_top, top) and _same_path(got_dir, git_dir) and _same_path(got_common, common)):
        return _Answer(_REDIRECT)
    return _Answer(_OK, got_top, got_dir, got_common)


def repo_root(path: Path) -> Path | None:
    """The work tree of the repo holding path; None when there is none, or git's answer about it cannot be
    trusted (R48c) or not had."""
    found = _walk_up(path)
    if found is None:
        return None
    a = _trust(*found)
    return Path(a.top) if a.state == _OK else None


def memory_root(launch: Path, warnings: list[str] | None = None) -> Path:
    """Where Claude Code keys project memory: the repo root, or for a worktree the main repo's root.

    The launch folder itself when it is in no repo, git cannot answer, or git's answer cannot be trusted
    (R48c: then warning "git-redirect-ignored:<rel>" goes into warnings).
    """
    found = _walk_up(launch)
    if found is None:
        return launch
    a = _trust(*found)
    if a.state == _REDIRECT:
        _warn(warnings, f"git-redirect-ignored:{_rel(found[0], launch)}")
    if a.state != _OK:
        return launch
    if _same_path(a.git_dir, a.common):
        return Path(a.top)
    return Path(a.common).parent  # worktree: <main>/.git/.. is the main repo


@dataclass
class RepoInfo:
    rel: str  # repo folder relative to the search root, "/" separated; "." for the root itself
    kind: str  # "dir" (.git folder) | "link" (.git file: worktree/submodule)
    head_branch: str | None  # None when detached; for an unborn branch the symbolic name (e.g. "main")
    origin: str | None  # remote.origin.url; None when there is no remote named origin
    root_commits: list[str]  # all parentless commits; [] for a repo with no commits
    # Any change, staged, unstaged or untracked. None when it cannot be told safely (R48b: the repo's
    # config defines a clean filter) or git's answers about the repo were ignored (R48c).
    dirty: bool | None


def _head_branch(repo: Path) -> str | None:
    # symbolic-ref also works on an unborn branch (rev-parse would fail there).
    return _out("symbolic-ref", "--short", "-q", "HEAD", cwd=repo) or None


def _origin(repo: Path) -> str | None:
    # config, not "remote get-url": the latter applies url.<x>.insteadOf rewrites from the local machine.
    return _out("config", "--get", "remote.origin.url", cwd=repo) or None


def _root_commits(repo: Path) -> list[str]:
    out = _out("rev-list", "--max-parents=0", "--all", cwd=repo)
    return out.split() if out else []


def _repo_filters(repo: Path) -> bool:
    """True when the repo's own config (or a file it includes) defines a filter driver, or that cannot be
    told. `git config` only reads config: it runs no filter. Filters in the user's global config are the
    user's own programs and do not count (R48b)."""
    r = git("config", "--show-scope", "--get-regexp", r"^filter\.", cwd=repo, check=False)
    if r.returncode == 1:
        return False  # none at all
    if r.returncode != 0:
        return True
    return any(line.partition("\t")[0] not in _USER_SCOPES for line in r.stdout.splitlines() if line.strip())


def _dirty(repo: Path) -> bool | None:
    """Any change, staged, unstaged or untracked; None when status would have to run a clean filter the
    repo's own config defines (R48b: status hashes changed files through their filters)."""
    if is_long(repo):
        return False  # R27: git cannot run there (status fails, as before)
    if _repo_filters(repo):
        return None
    return bool(_out("status", "--porcelain", cwd=repo))


def _git_dir_of(folder: Path, kind: str) -> str | None:
    dot_git = os.path.join(str(folder), ".git")
    return dot_git if kind == "dir" else _gitdir_line(dot_git)


def _describe(repo: Path, rel: str, kind: str, warnings: list[str] | None) -> RepoInfo:
    git_dir = _git_dir_of(repo, kind)
    a = _trust(str(repo), git_dir, kind) if git_dir is not None else _Answer(_FAILED)
    if a.state == _REDIRECT:  # R48c: no git call at all, and nothing git would say
        _warn(warnings, f"git-redirect-ignored:{rel}")
        return RepoInfo(rel=rel, kind=kind, head_branch=None, origin=None, root_commits=[], dirty=None)
    dirty = _dirty(repo)
    if dirty is None:
        _warn(warnings, f"git-dirty-unknown:{rel}")
    return RepoInfo(rel=rel, kind=kind, head_branch=_head_branch(repo), origin=_origin(repo),
                    root_commits=_root_commits(repo), dirty=dirty)


def _is_link(path: str) -> bool:
    return os.path.islink(path) or os.path.isjunction(path)


def find_repos(root: Path, warnings: list[str] | None = None) -> list[RepoInfo]:
    """Every repo at or below root. Never enters .git, node_modules, virtualenvs, junctions or symlinks.

    warnings gets "git-redirect-ignored:<rel>" for a repo whose git answers were ignored (R48c) and
    "git-dirty-unknown:<rel>" for one whose dirty state was not computed (R48b).
    """
    found: list[RepoInfo] = []
    root_s = str(root)
    for dirpath, dirnames, filenames in os.walk(root_s, topdown=True, followlinks=False):
        kind = "dir" if ".git" in dirnames else ("link" if ".git" in filenames else None)
        if kind:
            rel = os.path.relpath(dirpath, root_s).replace(os.sep, "/")
            found.append(_describe(Path(dirpath), rel, kind, warnings))
        dirnames[:] = sorted(
            d for d in dirnames
            if d not in _SKIP_DIRS
            and not _is_link(os.path.join(dirpath, d))
            and not os.path.exists(os.path.join(dirpath, d, "pyvenv.cfg"))
        )
    return sorted(found, key=lambda r: r.rel)


def enclosing_repo(launch: Path, warnings: list[str] | None = None) -> dict | None:
    """If launch is inside a repo whose root is above it, describe that repo; otherwise None.

    The repo is the one the Python walk finds (R48c). When git's answers about it cannot be trusted, only
    its root and rel_launch are given (the rest None) and warning "git-redirect-ignored:<rel>" is added.
    """
    found = _walk_up(launch)
    if found is None or _same_path(found[0], str(launch)):
        return None
    a = _trust(*found)
    if a.state == _FAILED:
        return None
    root = a.top if a.state == _OK else found[0]
    try:
        rel = os.path.relpath(os.path.realpath(str(launch)), os.path.realpath(root))
    except ValueError:  # different drives
        rel = str(launch)
    info = {"root": str(Path(root)), "rel_launch": rel.replace(os.sep, "/"), "origin": None, "head_branch": None,
            "head_commit": None, "unpushed": None}
    if a.state == _REDIRECT:
        _warn(warnings, f"git-redirect-ignored:{_rel(found[0], launch)}")
        return info
    cwd = Path(root)
    if _out("remote", cwd=cwd):
        count = _out("rev-list", "--count", "HEAD", "--not", "--remotes", cwd=cwd)
        info["unpushed"] = int(count) if count is not None and count.isdigit() else None
    info.update(origin=_origin(cwd), head_branch=_head_branch(cwd),
                head_commit=_out("rev-parse", "--verify", "-q", "HEAD", cwd=cwd))
    return info


_SCP_RE = re.compile(r"^(?:[^@/:]+@)?([^:/]+):(?!//)(.+)$")
_URL_RE = re.compile(r"^[a-z][a-z0-9+.-]*://(?:[^@/]*@)?([^/:]+)(?::\d+)?/(.*)$", re.IGNORECASE)


def normalize_origin(url: str | None) -> str | None:
    """Reduce a remote URL to lower-case host/path so https and ssh forms of one repo compare equal."""
    if not url or not url.strip():
        return None
    u = url.strip().replace("\\", "/")
    m = _URL_RE.match(u)
    if m:
        host_path = f"{m.group(1)}/{m.group(2)}"
    else:
        m = _SCP_RE.match(u) if not re.match(r"^[A-Za-z]:/", u) else None  # not a drive letter
        host_path = f"{m.group(1)}/{m.group(2)}" if m else u
    host_path = host_path.lower().rstrip("/")
    if host_path.endswith(".git"):
        host_path = host_path[:-4]
    return host_path.rstrip("/") or None


def same_repo(info: RepoInfo | dict, repo_dir: Path) -> bool:
    """True if repo_dir shares a root commit with info, or has the same (normalised) origin URL.

    A dict (from enclosing_repo) has no root commits, so it is compared by origin only. A repo_dir whose
    git answers cannot be trusted (R48c) is never the same repo: git would describe another one.
    """
    kind = "dir" if os.path.isdir(lp(os.path.join(str(repo_dir), ".git"))) else "link"
    git_dir = _git_dir_of(repo_dir, kind)
    if git_dir is None or _trust(str(repo_dir), git_dir, kind).state != _OK:
        return False
    if isinstance(info, dict):
        roots = set(info.get("root_commits") or [])
        origin = info.get("origin")
    else:
        roots = set(info.root_commits)
        origin = info.origin
    if roots & set(_root_commits(repo_dir)):
        return True
    a, b = normalize_origin(origin), normalize_origin(_origin(repo_dir))
    return a is not None and a == b


def _refs(repo_dir: Path, prefix: str) -> list[str]:
    out = _out("for-each-ref", "--format=%(refname)", prefix, cwd=repo_dir)
    return out.splitlines() if out else []


def list_refs(repo_dir: Path, *patterns: str) -> dict[str, str] | None:
    """{refname: sha} of the refs matching patterns (prefixes such as "refs/heads"); None when git
    cannot list them (a path past LONG_PATH, no repo, no git)."""
    r = git("for-each-ref", "--format=%(objectname) %(refname)", *patterns, cwd=repo_dir, check=False)
    if r.returncode != 0:
        return None
    out: dict[str, str] = {}
    for line in r.stdout.splitlines():
        sha, _, ref = line.partition(" ")
        if ref:
            out[ref] = sha
    return out


def ref_label(label: str) -> str:
    """Make any string (e.g. a Windows username with spaces) safe as part of a ref name."""
    s = re.sub(r"[^A-Za-z0-9._-]+", "-", label)
    while ".." in s or "--" in s:
        s = s.replace("..", ".").replace("--", "-")
    s = s.strip(".-_")
    if s.endswith(".lock"):
        s = s[: -len(".lock")]
    s = s[:40].strip(".-_")
    return s or "user"


_REPARSE_POINT = 0x400  # FILE_ATTRIBUTE_REPARSE_POINT: a junction, symlink or other reparse point


def _plain(path: str, folder: bool) -> bool:
    """path is a real folder (folder=True) or regular file, itself no reparse point (lstat, never followed)."""
    try:
        st = os.lstat(lp(path))
    except (OSError, ValueError):
        return False
    if getattr(st, "st_file_attributes", 0) & _REPARSE_POINT or stat.S_ISLNK(st.st_mode):
        return False
    return stat.S_ISDIR(st.st_mode) if folder else stat.S_ISREG(st.st_mode)


def fetch_source_ok(path: str) -> bool:
    """Ruling R50b: path may be fetched from. It is an absolute, safe local path (is_safe_local_path) to a
    real folder, not a reparse point, holding a regular file HEAD and real folders objects/ and refs/,
    and nothing named .git (a file or folder) directly inside it.

    git-upload-pack's lookup otherwise tries <path>/.git before the path, then <path>.git, and follows a
    gitdir: file wherever it finds one; strict mode (fetch_into) stops the first two, and this stops a
    path that is itself not a plain repository, a gitdir: file included.
    """
    if not (isinstance(path, str) and os.path.isabs(path) and is_safe_local_path(path) and _plain(path, True)):
        return False
    if not (_plain(os.path.join(path, "HEAD"), False) and _plain(os.path.join(path, "objects"), True)
            and _plain(os.path.join(path, "refs"), True)):
        return False
    try:
        with os.scandir(lp(path)) as it:
            return not any(e.name.casefold() == ".git" for e in it)
    except OSError:
        return False


def fetch_into(repo_dir: Path, source_repo_dir: Path, label: str) -> tuple[str, list[str]]:
    """Fetch every branch of source into refs/remotes/import-<ref_label(label)>/*.

    source_repo_dir is a git dir itself (a .git folder), never a work tree: R50 fetches with
    `git-upload-pack --strict`, which takes the path literally. One fetch_source_ok refuses raises
    ValueError before git runs.

    Returns (prefix, refs): the sanitised ref prefix used (with trailing "/", for undo) and every ref
    currently under it. That includes stale refs from an earlier import with the same label, because
    the fetch does not prune; it is not only the refs this call created.
    """
    prefix = f"refs/remotes/import-{ref_label(label)}/"
    # check-ref-format needs no repo: a short cwd keeps a long repo_dir from reading as a bad label.
    if git("check-ref-format", f"{prefix}x", cwd=Path(tempfile.gettempdir()), check=False).returncode != 0:
        raise ValueError(f"label {label!r} does not give a valid ref name ({prefix!r})")
    source = os.path.abspath(str(source_repo_dir))
    if not fetch_source_ok(source):
        raise ValueError(f"the fetch source is not a plain git folder (R50): {source}")
    # R48b: a staged source is a local path (protocol.file.allow, which newer git needs for one), and its
    # submodules are never fetched. Hooks and fsmonitor are off for every call (_CONFIG). R50a: strict
    # upload-pack looks up exactly the path checked above, nothing beside or inside it.
    git("-c", "protocol.file.allow=always", "fetch", "--no-tags", "--no-recurse-submodules",
        "--upload-pack=git-upload-pack --strict", source, f"+refs/heads/*:{prefix}*", cwd=repo_dir)
    return prefix, _refs(repo_dir, prefix)


def delete_refs(repo_dir: Path, prefix: str) -> int:
    """Delete every ref under prefix; only import refs (refs/remotes/import-*) may be deleted."""
    if not prefix.startswith(_IMPORT_REF_PREFIX):
        raise ValueError(f"refusing to delete refs outside {_IMPORT_REF_PREFIX}*: {prefix!r}")
    refs = _refs(repo_dir, prefix)
    for ref in refs:
        git("update-ref", "-d", ref, cwd=repo_dir)
    return len(refs)
