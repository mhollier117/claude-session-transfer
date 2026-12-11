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
    prefix, refs = gitops.fetch_into(dest, src, "abc")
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
    prefix, refs = gitops.fetch_into(dest, src, label)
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
        gitops.fetch_into(deep, repo, "x")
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
