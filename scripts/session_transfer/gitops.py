"""Git helpers (spec 6.4). Every git call in the engine goes through git()."""
from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

# Config overrides prepended to every call:
#   core.hooksPath=NUL       exported/imported repos are untrusted: never run their hooks.
#   safe.directory=*         a .git restored from a zip, or staged by another user/machine, would
#                            otherwise trip git's "dubious ownership" check and every call would fail.
#   core.fsmonitor=false     a copied repo may name an fsmonitor program (a way to run code, and a
#                            daemon that would also keep the folder locked); we never want one started.
_CONFIG = ("-c", "core.hooksPath=NUL", "-c", "safe.directory=*", "-c", "core.fsmonitor=false")

_SKIP_DIRS = {".git", "node_modules"}
_IMPORT_REF_PREFIX = "refs/remotes/import-"


def _env() -> dict[str, str]:
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"  # never block on a credential prompt
    env["GIT_ASKPASS"] = ""
    env["LC_ALL"] = "C"  # same output format on every machine
    return env


def git(*args: str, cwd: Path, check: bool = True) -> subprocess.CompletedProcess[str]:
    """Run git with a list argv (never a shell). A missing git yields returncode 127, never an exception.

    With check=True a non-zero exit raises CalledProcessError (except 127, which is returned).
    """
    argv = ["git", *_CONFIG, *args]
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


def repo_root(path: Path) -> Path | None:
    out = _out("rev-parse", "--show-toplevel", cwd=path)
    return Path(out) if out else None


def _same_path(a: str, b: str) -> bool:
    return os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))


def memory_root(launch: Path) -> Path:
    """Where Claude Code keys project memory: the repo root, or for a worktree the main repo's root."""
    out = _out("rev-parse", "--show-toplevel", "--git-dir", "--git-common-dir", cwd=launch)
    if not out:
        return launch
    lines = out.splitlines()
    if len(lines) != 3:
        return launch
    top, git_dir, common = lines
    git_dir = os.path.join(str(launch), git_dir)  # join is a no-op when git_dir is absolute
    common = os.path.join(str(launch), common)
    if _same_path(git_dir, common):
        return Path(top)
    return Path(os.path.abspath(common)).parent  # worktree: <main>/.git/.. is the main repo


@dataclass
class RepoInfo:
    rel: str  # repo folder relative to the search root, "/" separated; "." for the root itself
    kind: str  # "dir" (.git folder) | "link" (.git file: worktree/submodule)
    head_branch: str | None  # None when detached; for an unborn branch the symbolic name (e.g. "main")
    origin: str | None  # remote.origin.url; None when there is no remote named origin
    root_commits: list[str]  # all parentless commits; [] for a repo with no commits
    dirty: bool  # any change, staged, unstaged or untracked


def _head_branch(repo: Path) -> str | None:
    # symbolic-ref also works on an unborn branch (rev-parse would fail there).
    return _out("symbolic-ref", "--short", "-q", "HEAD", cwd=repo) or None


def _origin(repo: Path) -> str | None:
    # config, not "remote get-url": the latter applies url.<x>.insteadOf rewrites from the local machine.
    return _out("config", "--get", "remote.origin.url", cwd=repo) or None


def _root_commits(repo: Path) -> list[str]:
    out = _out("rev-list", "--max-parents=0", "--all", cwd=repo)
    return out.split() if out else []


def _describe(repo: Path, rel: str, kind: str) -> RepoInfo:
    status = _out("status", "--porcelain", cwd=repo)
    return RepoInfo(rel=rel, kind=kind, head_branch=_head_branch(repo), origin=_origin(repo),
                    root_commits=_root_commits(repo), dirty=bool(status))


def _is_link(path: str) -> bool:
    return os.path.islink(path) or os.path.isjunction(path)


def find_repos(root: Path) -> list[RepoInfo]:
    """Every repo at or below root. Never enters .git, node_modules, virtualenvs, junctions or symlinks."""
    found: list[RepoInfo] = []
    root_s = str(root)
    for dirpath, dirnames, filenames in os.walk(root_s, topdown=True, followlinks=False):
        kind = "dir" if ".git" in dirnames else ("link" if ".git" in filenames else None)
        if kind:
            rel = os.path.relpath(dirpath, root_s).replace(os.sep, "/")
            found.append(_describe(Path(dirpath), rel, kind))
        dirnames[:] = sorted(
            d for d in dirnames
            if d not in _SKIP_DIRS
            and not _is_link(os.path.join(dirpath, d))
            and not os.path.exists(os.path.join(dirpath, d, "pyvenv.cfg"))
        )
    return sorted(found, key=lambda r: r.rel)


def enclosing_repo(launch: Path) -> dict | None:
    """If launch is inside a repo whose root is above it, describe that repo; otherwise None."""
    root = repo_root(launch)
    if root is None or _same_path(str(root), str(launch)):
        return None
    try:
        rel = os.path.relpath(os.path.realpath(str(launch)), os.path.realpath(str(root)))
    except ValueError:  # different drives
        rel = str(launch)
    unpushed: int | None = None
    if _out("remote", cwd=root):
        count = _out("rev-list", "--count", "HEAD", "--not", "--remotes", cwd=root)
        unpushed = int(count) if count is not None and count.isdigit() else None
    return {
        "root": str(root),
        "rel_launch": rel.replace(os.sep, "/"),
        "origin": _origin(root),
        "head_branch": _head_branch(root),
        "head_commit": _out("rev-parse", "--verify", "-q", "HEAD", cwd=root),
        "unpushed": unpushed,
    }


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

    A dict (from enclosing_repo) has no root commits, so it is compared by origin only.
    """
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


def fetch_into(repo_dir: Path, source_repo_dir: Path, label: str) -> tuple[str, list[str]]:
    """Fetch every branch of source into refs/remotes/import-<ref_label(label)>/*.

    Returns (prefix, refs): the sanitised ref prefix used (with trailing "/", for undo) and every ref
    currently under it. That includes stale refs from an earlier import with the same label, because
    the fetch does not prune; it is not only the refs this call created.
    """
    prefix = f"refs/remotes/import-{ref_label(label)}/"
    if git("check-ref-format", f"{prefix}x", cwd=repo_dir, check=False).returncode != 0:
        raise ValueError(f"label {label!r} does not give a valid ref name ({prefix!r})")
    git("fetch", "--no-tags", str(source_repo_dir), f"+refs/heads/*:{prefix}*", cwd=repo_dir)
    return prefix, _refs(repo_dir, prefix)


def delete_refs(repo_dir: Path, prefix: str) -> int:
    """Delete every ref under prefix; only import refs (refs/remotes/import-*) may be deleted."""
    if not prefix.startswith(_IMPORT_REF_PREFIX):
        raise ValueError(f"refusing to delete refs outside {_IMPORT_REF_PREFIX}*: {prefix!r}")
    refs = _refs(repo_dir, prefix)
    for ref in refs:
        git("update-ref", "-d", ref, cwd=repo_dir)
    return len(refs)
