from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from session_transfer import gitops
from session_transfer.env import lp
from session_transfer.gitops import RepoInfo

IDENT = ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]


def run(cwd: Path, *args: str) -> str:
    """Fixture helper: call git directly (ruling R5)."""
    r = subprocess.run(["git", *IDENT, *args], cwd=cwd, capture_output=True, text=True, check=True)
    return r.stdout.strip()


def init_repo(path: Path, commit: bool = True, branch: str = "main") -> Path:
    path.mkdir(parents=True, exist_ok=True)
    run(path, "init", "-q", "-b", branch)
    if commit:
        (path / "f.txt").write_text("x", encoding="utf-8")
        run(path, "add", "f.txt")
        run(path, "commit", "-q", "-m", "first")
    return path


def same(a: Path | str, b: Path | str) -> bool:
    return os.path.samefile(a, b)


def test_find_repos_root_and_nested(tmp_path):
    root = init_repo(tmp_path / "proj")
    init_repo(root / "sub" / "inner", commit=False)
    # Folders that must never be entered.
    init_repo(root / "node_modules" / "pkg")
    venv = root / "venv"
    venv.mkdir()
    (venv / "pyvenv.cfg").write_text("home = x", encoding="utf-8")
    init_repo(venv / "lib" / "dep")
    run(root, "remote", "add", "origin", "https://example.invalid/o/r.git")

    repos = gitops.find_repos(root)
    assert [r.rel for r in repos] == [".", "sub/inner"]
    top, inner = repos
    assert top.kind == "dir" and inner.kind == "dir"
    assert top.head_branch == "main"
    assert top.origin == "https://example.invalid/o/r.git"
    assert len(top.root_commits) == 1 and len(top.root_commits[0]) == 40
    assert top.dirty is True  # the nested folders above are untracked content
    clean = init_repo(tmp_path / "clean")
    assert gitops.find_repos(clean)[0].dirty is False
    # Unborn branch: the symbolic ref name is returned, no commits, no origin.
    assert inner.head_branch == "main"
    assert inner.root_commits == []
    assert inner.origin is None
    (clean / "f.txt").write_text("changed", encoding="utf-8")
    assert gitops.find_repos(clean)[0].dirty is True


def test_find_repos_worktree_link(tmp_path):
    root = init_repo(tmp_path / "proj")
    run(root, "worktree", "add", "-q", "-b", "wt-branch", str(root / "wt"))
    repos = {r.rel: r for r in gitops.find_repos(root)}
    assert set(repos) == {".", "wt"}
    assert repos["."].kind == "dir"
    assert repos["wt"].kind == "link"
    assert repos["wt"].head_branch == "wt-branch"


def test_find_repos_does_not_follow_junctions(tmp_path):
    outside = init_repo(tmp_path / "outside")
    root = tmp_path / "proj"
    root.mkdir()
    link = root / "linked"
    if os.name == "nt":
        r = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(outside)],
                           capture_output=True, text=True)
        if r.returncode != 0:
            pytest.skip("cannot create junction")
    else:
        link.symlink_to(outside, target_is_directory=True)
    assert gitops.find_repos(root) == []


def test_enclosing_repo_subfolder_unpushed(tmp_path):
    bare = tmp_path / "remote.git"
    bare.mkdir()
    run(bare, "init", "-q", "--bare", "-b", "main")
    repo = init_repo(tmp_path / "repo")
    (repo / "sub").mkdir()
    # No remote yet: unpushed is None.
    info = gitops.enclosing_repo(repo / "sub")
    assert info is not None and info["unpushed"] is None
    assert info["origin"] is None
    run(repo, "remote", "add", "origin", str(bare))
    run(repo, "push", "-q", "origin", "main")
    (repo / "g.txt").write_text("y", encoding="utf-8")
    run(repo, "add", "g.txt")
    run(repo, "commit", "-q", "-m", "second")

    info = gitops.enclosing_repo(repo / "sub")
    assert info is not None
    assert same(info["root"], repo)
    assert info["rel_launch"] == "sub"
    assert info["origin"] == str(bare)
    assert info["head_branch"] == "main"
    assert info["head_commit"] == run(repo, "rev-parse", "HEAD")
    assert info["unpushed"] == 1
    # Launching at the root itself is not "enclosed".
    assert gitops.enclosing_repo(repo) is None
    # Not in a repo at all.
    plain = tmp_path / "plain"
    plain.mkdir()
    assert gitops.enclosing_repo(plain) is None


def test_memory_root_subfolder(tmp_path):
    repo = init_repo(tmp_path / "repo")
    (repo / "a" / "b").mkdir(parents=True)
    assert same(gitops.memory_root(repo / "a" / "b"), repo)
    plain = tmp_path / "plain"
    plain.mkdir()
    assert gitops.memory_root(plain) == plain
    assert gitops.repo_root(plain) is None
    assert same(gitops.repo_root(repo / "a"), repo)


def test_memory_root_worktree(tmp_path):
    repo = init_repo(tmp_path / "main repo")
    wt = tmp_path / "wt"
    run(repo, "worktree", "add", "-q", "-b", "w", str(wt))
    (wt / "deep").mkdir()
    assert same(gitops.repo_root(wt), wt)
    got = gitops.memory_root(wt / "deep")
    assert got.is_absolute()
    assert same(got, repo)


def test_same_repo_by_root_commit(tmp_path):
    a = init_repo(tmp_path / "a")
    b = tmp_path / "b"
    run(tmp_path, "clone", "-q", str(a), str(b))
    run(b, "remote", "remove", "origin")  # leave only the shared root commit
    c = init_repo(tmp_path / "c", commit=False)  # unrelated history (distinct content: same-second
    (c / "other.txt").write_text("different", encoding="utf-8")  # commits with equal content share a hash)
    run(c, "add", "other.txt")
    run(c, "commit", "-q", "-m", "other")
    info_a = gitops.find_repos(a)[0]
    assert gitops.same_repo(info_a, b) is True
    assert gitops.same_repo(info_a, c) is False


def test_same_repo_by_origin_url(tmp_path):
    target = init_repo(tmp_path / "t")
    run(target, "remote", "add", "origin", "git@GitHub.com:Owner/Repo.git")
    other = RepoInfo("x", "dir", "main", "https://github.com/owner/repo/", [], False)
    assert gitops.same_repo(other, target) is True
    assert gitops.same_repo({"origin": "ssh://git@github.com/owner/repo.git"}, target) is True
    assert gitops.same_repo({"origin": "https://github.com/owner/other"}, target) is False
    assert gitops.same_repo({"origin": None}, target) is False


def test_normalize_origin():
    n = gitops.normalize_origin
    assert n("https://github.com/o/r") == n("git@github.com:o/r.git") == "github.com/o/r"
    assert n("HTTPS://GitHub.com/O/R.git/") == "github.com/o/r"
    assert n("ssh://git@github.com:22/o/r") == "github.com/o/r"
    assert n("https://user:tok@github.com/o/r.git") == "github.com/o/r"
    assert n("") is None and n(None) is None


def test_fetch_into_creates_import_refs(tmp_path):
    src = init_repo(tmp_path / "src")
    run(src, "tag", "v1")
    run(src, "branch", "feature/x")
    dest = init_repo(tmp_path / "dest")
    prefix, refs = gitops.fetch_into(dest, src / ".git", "abc")
    assert prefix == "refs/remotes/import-abc/"
    assert sorted(refs) == ["refs/remotes/import-abc/feature/x", "refs/remotes/import-abc/main"]
    assert run(dest, "rev-parse", "refs/remotes/import-abc/main") == run(src, "rev-parse", "main")
    assert run(dest, "tag", "-l") == ""  # --no-tags
    assert run(dest, "branch", "--list") .strip().lstrip("* ") == "main"  # local branches untouched
    assert gitops.delete_refs(dest, "refs/remotes/import-abc/") == 2
    assert run(dest, "for-each-ref", "refs/remotes/") == ""
    assert gitops.delete_refs(dest, "refs/remotes/import-abc/") == 0
    with pytest.raises(ValueError):
        gitops.delete_refs(dest, "refs/heads/")


@pytest.mark.parametrize("label,slug", [
    ("John Smith", "John-Smith"), ("a..b", "a.b"), ("x~1", "x-1"), ("a:b", "a-b"),
    ("", "user"), ("  ", "user"), ("-._", "user"), ("x.lock", "x"), ("a" * 60, "a" * 40),
    ("Jürgen O'Neil", "J-rgen-O-Neil"),
])
def test_fetch_into_sanitises_label(tmp_path, label, slug):
    assert gitops.ref_label(label) == slug
    src = init_repo(tmp_path / "src")
    dest = init_repo(tmp_path / "dest")
    prefix, refs = gitops.fetch_into(dest, src / ".git", label)
    assert prefix == f"refs/remotes/import-{slug}/"
    assert refs == [f"{prefix}main"]
    assert gitops.delete_refs(dest, prefix) == 1


def test_hooks_never_run(tmp_path):
    repo = init_repo(tmp_path / "repo", commit=False)
    marker = tmp_path / "marker.txt"
    hook = repo / ".git" / "hooks" / "pre-commit"
    hook.write_text(f"#!/bin/sh\necho ran > '{marker.as_posix()}'\n", encoding="utf-8", newline="\n")
    hook.chmod(0o755)
    (repo / "f.txt").write_text("x", encoding="utf-8")
    run_add = gitops.git("add", "f.txt", cwd=repo)
    assert run_add.returncode == 0
    gitops.git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", "m", cwd=repo)
    assert not marker.exists()
    # Sanity: the hook does fire when called without the override.
    (repo / "g.txt").write_text("y", encoding="utf-8")
    run(repo, "add", "g.txt")
    subprocess.run(["git", *IDENT, "commit", "-q", "-m", "m2"], cwd=repo, check=True, capture_output=True)
    assert marker.exists()


# --------------------------------------------------------------------------- long paths (R27)


def long_copy(repo: Path, dst: Path) -> Path:
    """A copy of repo's .git in a folder too deep for git to run in."""
    os.makedirs(lp(dst), exist_ok=True)
    shutil.copytree(lp(repo / ".git"), lp(dst / ".git"))
    return dst


def test_long_repo_found_without_git(tmp_path):
    repo = init_repo(tmp_path / "short")
    deep = long_copy(repo, tmp_path.joinpath("d" * 120, "e" * 120))
    sub = deep / "sub" / "x"
    os.makedirs(lp(sub))
    assert gitops.is_long(deep) and gitops.is_long(lp(deep)) and not gitops.is_long(repo)
    assert gitops.repo_root(sub) == deep
    assert gitops.memory_root(sub) == deep
    plain = tmp_path.joinpath("p" * 120, "q" * 120)
    os.makedirs(lp(plain))
    assert gitops.repo_root(plain) is None and gitops.memory_root(plain) == plain
    # A folder named .git without HEAD is not a repo: the walk goes on up past it.
    fake = tmp_path.joinpath("f" * 120, "g" * 120)
    os.makedirs(lp(fake / ".git"))
    assert gitops.repo_root(fake) is None

    # git never gets the deep folder as its cwd: a failure, not WinError 267.
    r = gitops.git("status", cwd=deep, check=False)
    assert r.returncode == 128 and "too long" in r.stderr
    with pytest.raises(subprocess.CalledProcessError):
        gitops.git("status", cwd=deep)
    with pytest.raises(subprocess.CalledProcessError):
        gitops.fetch_into(deep, repo / ".git", "x")
    assert gitops.list_refs(deep, "refs/heads") is None
    assert gitops.list_refs(repo, "refs/heads") == {"refs/heads/main": run(repo, "rev-parse", "main")}
    assert gitops.list_refs(repo, "refs/remotes/import-x") == {}


def test_long_worktree_and_submodule_links(tmp_path):
    main = init_repo(tmp_path / "main repo")
    gitdir = main / ".git" / "worktrees" / "w"
    gitdir.mkdir(parents=True)
    (gitdir / "commondir").write_text("../..\n", encoding="utf-8")
    (gitdir / "HEAD").write_text("ref: refs/heads/w\n", encoding="utf-8")
    wt = tmp_path.joinpath("w" * 120, "t" * 120)
    os.makedirs(lp(wt / "deep"))
    with open(lp(wt / ".git"), "w", encoding="utf-8") as f:
        f.write(f"gitdir: {gitdir}\n")
    assert gitops.repo_root(wt / "deep") == wt
    assert gitops.memory_root(wt / "deep") == main  # a worktree's memory is its main repo's

    # A submodule link (its git dir has no commondir) is its own memory root; relative gitdir works.
    sub = tmp_path.joinpath("s" * 120, "m" * 120)
    os.makedirs(lp(sub))
    modules = sub.parent / "modules" / "m"
    os.makedirs(lp(modules))
    with open(lp(sub / ".git"), "w", encoding="utf-8") as f:
        f.write("gitdir: ../modules/m\n")
    assert gitops.memory_root(sub) == sub
    # A malformed link file ends the search: git fails there too.
    bad = tmp_path.joinpath("b" * 120, "c" * 120)
    os.makedirs(lp(bad))
    with open(lp(bad / ".git"), "w", encoding="utf-8") as f:
        f.write("not a link\n")
    assert gitops.repo_root(bad) is None and gitops.memory_root(bad) == bad


def test_git_always_enables_long_paths():
    assert "core.longpaths=true" in gitops._CONFIG


def test_git_missing_and_check(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    r = gitops.git("status", cwd=tmp_path)
    assert r.returncode == 127 and r.stderr == "git not found"


def test_git_check_raises_on_failure(tmp_path):
    with pytest.raises(subprocess.CalledProcessError):
        gitops.git("rev-parse", "--verify", "nope", cwd=tmp_path)
    assert gitops.git("rev-parse", "--verify", "nope", cwd=tmp_path, check=False).returncode != 0


# --------------------------------------------------------------------------- R48b: no filters, no hooks


def py_repo(path: Path) -> Path:
    """A committed repo with a.py and a .gitattributes naming filter "pwn" for *.py (not defined yet)."""
    repo = init_repo(path)
    (repo / "a.py").write_text("print('a')\n", encoding="utf-8")
    (repo / ".gitattributes").write_text("*.py filter=pwn\n", encoding="utf-8")
    run(repo, "add", "-A")
    run(repo, "commit", "-q", "-m", "py")
    return repo


def stat_dirty(repo: Path) -> None:
    os.utime(repo / "a.py", ns=(1, 1))  # status must hash a.py again, which runs its clean filter


def touch_filter(marker: Path) -> str:
    return f"touch '{marker.as_posix()}'; cat"


def test_dirty_is_unknown_when_the_repo_config_names_a_filter(tmp_path):
    marker = tmp_path / "MARKER"
    repo = py_repo(tmp_path / "repo")
    run(repo, "config", "filter.pwn.clean", touch_filter(marker))
    stat_dirty(repo)
    warnings: list[str] = []

    info = gitops.find_repos(repo, warnings)[0]

    assert info.dirty is None and not marker.exists()
    assert warnings == ["git-dirty-unknown:."]
    assert info.head_branch == "main" and len(info.root_commits) == 1  # the rest is still read
    run(repo, "status", "--porcelain")  # sanity: plain git status does run the filter here
    assert marker.exists()


def test_dirty_is_unknown_for_a_filter_in_a_file_the_repo_config_includes(tmp_path):
    marker = tmp_path / "MARKER"
    repo = py_repo(tmp_path / "repo")
    (repo / ".git" / "more.cfg").write_text(f'[filter "pwn"]\n\tclean = "{touch_filter(marker)}"\n',
                                            encoding="utf-8")
    run(repo, "config", "include.path", "more.cfg")
    stat_dirty(repo)
    assert gitops.find_repos(repo)[0].dirty is None and not marker.exists()


def test_a_filter_in_the_users_global_config_still_lets_dirty_be_computed(tmp_path, monkeypatch):
    """Global config is the user's own (`git lfs install` puts filter.lfs there): status still runs."""
    glob = tmp_path / "global.cfg"
    glob.write_text('[filter "mine"]\n\tclean = cat\n[user]\n\tname = t\n\temail = t@example.invalid\n',
                    encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(glob))
    clean = init_repo(tmp_path / "clean")
    warnings: list[str] = []
    assert gitops.find_repos(clean, warnings)[0].dirty is False
    (clean / "f.txt").write_text("changed", encoding="utf-8")
    assert gitops.find_repos(clean, warnings)[0].dirty is True
    assert warnings == []


def test_git_runs_without_inherited_repo_variables(tmp_path, monkeypatch):
    repo = init_repo(tmp_path / "repo")
    elsewhere = init_repo(tmp_path / "elsewhere")
    monkeypatch.setenv("GIT_DIR", str(elsewhere / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(elsewhere))
    monkeypatch.delenv("GIT_CONFIG_NOSYSTEM", raising=False)
    env = gitops._env()
    assert "GIT_DIR" not in env and "GIT_WORK_TREE" not in env
    assert "GIT_CONFIG_NOSYSTEM" not in env  # R49: the system config is the administrator's, and trusted
    top = gitops.git("rev-parse", "--show-toplevel", cwd=repo).stdout.strip()
    assert same(top, repo)


def test_status_never_rewrites_the_index(tmp_path):
    """Final review: `dirty` runs `git status` on the exporter's own repo. Without GIT_OPTIONAL_LOCKS=0 status takes
    index.lock and rewrites a stale index, which can collide with the user's git running at the same moment."""
    repo = init_repo(tmp_path / "repo")
    f, index = repo / "f.txt", repo / ".git" / "index"
    later = f.stat().st_mtime_ns + 5 * 10**9
    os.utime(f, ns=(later, later))  # same content, newer time: the index entry is stale
    before = (index.stat().st_mtime_ns, index.read_bytes())
    assert gitops._env()["GIT_OPTIONAL_LOCKS"] == "0"
    assert gitops._dirty(repo) is False
    assert (index.stat().st_mtime_ns, index.read_bytes()) == before


def test_dirty_follows_the_system_config_autocrlf(tmp_path, monkeypatch):
    """R49: Git for Windows' system config sets core.autocrlf=true. A clean checkout then has CRLF files over
    LF blobs; once their stat data is stale (as after a copy or an import), status hashes them through
    autocrlf, and only with the system config does it see them unchanged."""
    system = tmp_path / "system.cfg"
    system.write_text("[core]\n\tautocrlf = true\n", encoding="utf-8")
    empty = tmp_path / "global.cfg"
    empty.write_text("", encoding="utf-8")
    monkeypatch.delenv("GIT_CONFIG_NOSYSTEM", raising=False)
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", str(system))  # a test cannot edit the real system config
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(empty))  # nor may the user's global config decide autocrlf
    repo = tmp_path / "repo"
    repo.mkdir()
    run(repo, "init", "-q", "-b", "main")
    (repo / "a.txt").write_bytes(b"one\r\ntwo\r\n")
    run(repo, "add", "a.txt")
    run(repo, "commit", "-q", "-m", "crlf")
    assert run(repo, "cat-file", "-p", "HEAD:a.txt") == "one\ntwo"  # the blob is LF (fixture check)
    os.utime(repo / "a.txt", ns=(1, 1))  # stale stat data: status must hash the file again
    warnings: list[str] = []
    assert gitops.find_repos(repo, warnings)[0].dirty is False
    assert warnings == []


def test_every_call_disables_hooks_fsmonitor_and_the_untracked_cache():
    pairs = {gitops._CONFIG[i + 1] for i in range(0, len(gitops._CONFIG), 2)}
    assert {"core.hooksPath=NUL", "core.fsmonitor=false", "core.untrackedCache=false"} <= pairs


def test_fetch_allows_local_paths_and_never_recurses(tmp_path, monkeypatch):
    calls: list[tuple] = []
    real = gitops.git

    def spy(*args, cwd, check=True):
        calls.append(args)
        return real(*args, cwd=cwd, check=check)

    src, dest = init_repo(tmp_path / "src"), init_repo(tmp_path / "dest")
    monkeypatch.setattr(gitops, "git", spy)
    gitops.fetch_into(dest, src / ".git", "x")
    fetch = next(a for a in calls if "fetch" in a)
    i = fetch.index("fetch")
    assert fetch[:i] == ("-c", "protocol.file.allow=always")
    assert "--no-recurse-submodules" in fetch[i:] and "--no-tags" in fetch[i:]
    # R50a: upload-pack looks up exactly the path it is given (no <path>/.git, <path>.git or gitdir: files).
    assert "--upload-pack=git-upload-pack --strict" in fetch[i:]
    assert fetch[-2] == os.path.abspath(str(src / ".git"))


# --------------------------------------------------------------------------- R50: the fetch source


def junction(link: Path, target: Path) -> Path:
    r = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], capture_output=True, text=True)
    if r.returncode != 0:
        pytest.skip("cannot create junction")
    return link


@pytest.mark.parametrize("damage", ["none", "no-head", "head-is-a-folder", "no-objects", "no-refs", "git-file",
                                    "git-folder", "junction", "relative", "work-tree", "missing"])
def test_fetch_source_ok_takes_only_a_plain_git_dir(tmp_path, monkeypatch, damage):
    src = init_repo(tmp_path / "src")
    g = src / ".git"
    path = str(g)
    if damage == "no-head":
        (g / "HEAD").unlink()
    elif damage == "head-is-a-folder":
        (g / "HEAD").unlink()
        (g / "HEAD").mkdir()
    elif damage == "no-objects":
        shutil.rmtree(g / "objects", onexc=lambda f, p, e: (os.chmod(p, 0o700), f(p)))
    elif damage == "no-refs":
        shutil.rmtree(g / "refs")
    elif damage == "git-file":
        (g / ".git").write_text("gitdir: C:/elsewhere/.git\n", encoding="utf-8")
    elif damage == "git-folder":
        (g / ".Git").mkdir()
    elif damage == "junction":
        path = str(junction(tmp_path / "link", g))
    elif damage == "relative":
        monkeypatch.chdir(src)
        path = ".git"
    elif damage == "work-tree":
        path = str(src)
    elif damage == "missing":
        path = str(tmp_path / "nowhere")
    assert gitops.fetch_source_ok(path) is (damage == "none")


def test_fetch_into_refuses_a_source_that_is_not_a_plain_git_dir(tmp_path):
    src, dest = init_repo(tmp_path / "src"), init_repo(tmp_path / "dest")
    other = init_repo(tmp_path / "other")
    run(other, "branch", "secret")
    (src / ".git" / ".git").write_text(f"gitdir: {other / '.git'}\n", encoding="utf-8")
    with pytest.raises(ValueError, match="not a plain git folder"):
        gitops.fetch_into(dest, src / ".git", "x")
    assert run(dest, "for-each-ref", "refs/remotes/") == ""


def test_strict_upload_pack_never_follows_a_gitdir_file_given_as_the_source(tmp_path, monkeypatch):
    """Even past fetch_source_ok (patched away here), strict upload-pack takes the source path literally."""
    src, dest = init_repo(tmp_path / "src"), init_repo(tmp_path / "dest")
    other = init_repo(tmp_path / "other")
    run(other, "branch", "secret")
    (src / ".git" / ".git").write_text(f"gitdir: {other / '.git'}\n", encoding="utf-8")
    monkeypatch.setattr(gitops, "fetch_source_ok", lambda path: True)
    prefix, refs = gitops.fetch_into(dest, src / ".git", "x")
    assert refs == [f"{prefix}main"] and run(dest, "rev-parse", f"{prefix}main") == run(src, "rev-parse", "main")


# --------------------------------------------------------------------------- R48c: git's answers are checked


def two_repos(tmp_path: Path) -> tuple[Path, Path]:
    """(secret, one): another repo with an origin, and the repo the export uses (distinct histories)."""
    secret = init_repo(tmp_path / "secret")
    run(secret, "remote", "add", "origin", "https://example.invalid/victim/secret.git")
    one = init_repo(tmp_path / "one", commit=False)
    (one / "mine.txt").write_text("mine", encoding="utf-8")
    run(one, "add", "-A")
    run(one, "commit", "-q", "-m", "mine")
    (one / "sub").mkdir()
    return secret, one


def unc(path: Path) -> str:
    return "\\\\localhost\\C$" + str(path)[2:]


def assert_redirect_ignored(one: Path, launch: Path, rel: str) -> None:
    """Every entry point gives the launch folder / an empty row instead of git's answer, and says so."""
    w: list[str] = []
    assert gitops.memory_root(launch, w) == launch
    assert w == [f"git-redirect-ignored:{rel}"]
    assert gitops.repo_root(launch) is None
    w = []
    row = gitops.find_repos(one, w)[0]
    assert (row.rel, row.origin, row.root_commits, row.dirty, row.head_branch) == (".", None, [], None, None)
    assert w == ["git-redirect-ignored:."]
    w = []
    enc = gitops.enclosing_repo(one / "sub", w)
    assert enc == {"root": str(one), "rel_launch": "sub", "origin": None, "head_branch": None,
                   "head_commit": None, "unpushed": None}
    assert w == ["git-redirect-ignored:.."]


def test_a_planted_commondir_is_ignored(tmp_path):
    secret, one = two_repos(tmp_path)
    (one / ".git" / "commondir").write_text(str(secret / ".git") + "\n", encoding="utf-8")
    assert_redirect_ignored(one, one, ".")
    assert_redirect_ignored(one, one / "sub", "..")


def test_core_worktree_in_the_repo_config_is_ignored(tmp_path):
    secret, one = two_repos(tmp_path)
    run(one, "config", "core.worktree", str(secret))
    assert_redirect_ignored(one, one, ".")


@pytest.mark.parametrize("plant", ["commondir", "alternates", "include", "gitdir-file", "worktree-config"])
def test_a_pointer_off_the_machine_is_never_looked_up(tmp_path, no_touch, plant):
    secret, one = two_repos(tmp_path)
    if plant == "worktree-config":  # git reads config.worktree once extensions.worktreeConfig is set
        run(one, "config", "extensions.worktreeConfig", "true")
        (one / ".git" / "config.worktree").write_text(f"[core]\n\tworktree = {unc(secret).replace(chr(92), '/')}\n",
                                                      encoding="utf-8")
    elif plant == "commondir":
        (one / ".git" / "commondir").write_text(unc(secret / ".git") + "\n", encoding="utf-8")
    elif plant == "alternates":
        (one / ".git" / "objects" / "info" / "alternates").write_text(unc(secret / ".git" / "objects") + "\n",
                                                                      encoding="utf-8")
    elif plant == "include":
        run(one, "config", "include.path", unc(tmp_path / "x.cfg"))
    else:
        shutil.rmtree(one / ".git", onexc=lambda f, p, e: (os.chmod(p, 0o700), f(p)))
        (one / ".git").write_text(f"gitdir: {unc(secret / '.git')}\n", encoding="utf-8")
    seen = no_touch(str(secret))

    w: list[str] = []
    assert gitops.memory_root(one / "sub", w) == one / "sub"
    row = gitops.find_repos(one, w)[0]
    enc = gitops.enclosing_repo(one / "sub", w)

    assert (row.origin, row.root_commits) == (None, [])
    assert enc["origin"] is None and enc["head_commit"] is None
    assert w == ["git-redirect-ignored:..", "git-redirect-ignored:."]
    assert seen.attempts == []
    assert not any(os.path.normcase(c).startswith(os.path.normcase(str(one))) for c in seen.git_cwds)


def test_a_long_repo_with_a_planted_commondir_is_ignored(tmp_path):
    secret, one = two_repos(tmp_path)
    deep = long_copy(one, tmp_path.joinpath("d" * 120, "e" * 120))
    with open(lp(deep / ".git" / "commondir"), "w", encoding="utf-8") as f:
        f.write(str(secret / ".git") + "\n")
    w: list[str] = []
    assert gitops.memory_root(deep, w) == deep and w == ["git-redirect-ignored:."]
    assert gitops.repo_root(deep) is None


def test_same_repo_does_not_believe_a_redirected_repo(tmp_path):
    secret, one = two_repos(tmp_path)
    info = gitops.find_repos(secret)[0]
    assert gitops.same_repo(info, one) is False
    (one / ".git" / "commondir").write_text(str(secret / ".git") + "\n", encoding="utf-8")
    assert gitops.same_repo(info, one) is False  # git alone would now answer with secret's commits and origin


def test_the_users_own_worktree_is_still_trusted(tmp_path):
    main = init_repo(tmp_path / "main repo")
    run(main, "remote", "add", "origin", "https://example.invalid/o/main.git")
    wt = tmp_path / "wt"
    run(main, "worktree", "add", "-q", "-b", "w", str(wt))
    w: list[str] = []
    assert same(gitops.memory_root(wt, w), main)
    rows = {r.rel: r for r in gitops.find_repos(main, w)}
    row = gitops.find_repos(wt, w)[0]
    assert (row.kind, row.head_branch, row.origin) == ("link", "w", "https://example.invalid/o/main.git")
    assert row.root_commits == rows["."].root_commits
    assert w == []
