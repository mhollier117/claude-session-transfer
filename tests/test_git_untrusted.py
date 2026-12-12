"""Ruling R48: a .git supplied by a zip never steers or runs anything.

Ported from the Task 13d review probes (r13c-probe/probe_h*.py): a crafted project/.git that points the
engine's later git calls at another of the victim's repos (commondir, core.worktree), at a network share
(a UNC commondir), or that makes git run a command (a clean filter). Part one imports such a zip and
exports the session again (R48a sanitises the .git at staging). Part two plants the same things in a repo
that was never sanitised, the user's own (R48b, R48c).
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import zipfile
from pathlib import Path

import pytest

from session_transfer import gitops, gitsafe
from session_transfer.archive import UnsafeZipError
from session_transfer.env import canonical_path, encode_folder_name, lp
from session_transfer.exporter import ExportOptions, export_dry_run, run_export
from session_transfer.importer import ImportFailed, run_import
from session_transfer.planner import GIT_ACTIONS, build_plan, plan_to_dict

from conftest import make_session
from test_importer import SID, clone, creates, export_zip, git, init_repo, load_log, manifest_of, project, write

ATTACKS = ["commondir", "worktree", "unc", "filter"]


# --------------------------------------------------------------------------- helpers


def craft(src: Path, dst: Path, files: dict[str, bytes]) -> Path:
    """Copy the zip src to dst with files added or replaced; the manifest follows (and stays last)."""
    with zipfile.ZipFile(src) as zin:
        manifest = json.loads(zin.read("manifest.json"))
        entries = {f["path"]: f for f in manifest["files"]}
        template = next(f for f in manifest["files"] if f["kind"] == "project")
        for arc, data in files.items():
            e = entries.get(arc)
            if e is None:
                e = entries[arc] = dict(template, path=arc)
                manifest["files"].append(e)
            e.update(size=len(data), sha256=hashlib.sha256(data).hexdigest())
        dst.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(dst, "w", zipfile.ZIP_DEFLATED) as zout:
            for zi in zin.infolist():
                if zi.filename != "manifest.json" and zi.filename not in files:
                    zout.writestr(zi, zin.read(zi))
            for arc, data in files.items():
                zout.writestr(arc, data)
            zout.writestr("manifest.json", json.dumps(manifest))
    return dst


def victim(env, tmp_path: Path) -> tuple[Path, str]:
    """The importer's other project: a repo with an origin, and its Claude memory. (folder, root commit)"""
    secret = init_repo(tmp_path / "b" / "Users" / "b" / "work" / "secret", content="s")
    git(secret, "remote", "add", "origin", "https://git.example.invalid/victim/secret.git")
    secret = canonical_path(secret)
    write(env.claude_dir / "projects" / encode_folder_name(str(secret)) / "memory" / "MEMORY.md",
          "TOPSECRET memory of another project")
    return secret, git(secret, "rev-list", "--max-parents=0", "HEAD")


def unc(path: Path) -> str:
    return "\\\\localhost\\C$" + str(path)[2:]


def attack_files(attack: str, config: bytes, secret: Path, marker: Path) -> dict[str, bytes]:
    """What each probe adds to the project's .git (and, for the filter, to the project)."""
    if attack == "commondir":
        return {"commondir": (str(secret / ".git") + "\n").encode()}
    if attack == "unc":
        return {"commondir": (unc(secret / ".git") + "\n").encode()}
    if attack == "worktree":
        return {"config": config + ("[core]\n\tworktree = " + secret.as_posix() + "\n").encode()}
    return {"config": config + ('[filter "pwn"]\n\tclean = "touch \'' + marker.as_posix() + "'; cat\"\n").encode(),
            "../.gitattributes": b"*.py filter=pwn\n"}


EXPECTED = {  # the plan's report for each probe's .git
    "commondir": {"removed_files": ["commondir"], "dropped_config_keys": []},
    "unc": {"removed_files": ["commondir"], "dropped_config_keys": []},
    "worktree": {"removed_files": [], "dropped_config_keys": ["core.worktree"]},
    "filter": {"removed_files": [], "dropped_config_keys": ["filter.pwn.clean"]},
}


def evil_zip(machine, tmp_path: Path, attack: str):
    """Machine a exports a repo session; the zip is then crafted with the probe's .git changes."""
    a, b = machine("a"), machine("b")
    launch = init_repo(project(tmp_path))
    make_session(a, launch, SID)
    z = export_zip(a, tmp_path)
    secret, secret_root = victim(b, tmp_path)
    marker = tmp_path / "PWNED-MARKER"
    with zipfile.ZipFile(z) as zf:
        config = zf.read("project/.git/config")
    files = {("project/.gitattributes" if k.startswith("../") else "project/.git/" + k): v
             for k, v in attack_files(attack, config, secret, marker).items()}
    evil = craft(z, tmp_path / "zips" / "evil.zip", files)
    own_root = git(launch, "rev-list", "--max-parents=0", "HEAD")
    return b, evil, secret, secret_root, own_root, marker


def no_leak(m: dict, dest: Path, secret: Path, secret_root: str, own_root: str, names: list[str]) -> None:
    assert m["source"]["memory_root"] == str(dest)
    assert "claude/memory/MEMORY.md" not in names
    assert m["git"]["enclosing"] is None
    for repo in m["git"]["repos"]:
        assert repo["origin"] is None and secret_root not in repo["root_commits"]
    assert str(secret).casefold() not in json.dumps(m).casefold()


# --------------------------------------------------------------------------- R48a: the plan says what goes


@pytest.mark.parametrize("attack", ATTACKS)
def test_plan_reports_what_the_import_removes_from_the_git(machine, tmp_path, attack):
    b, evil, *_ = evil_zip(machine, tmp_path, attack)
    plan = build_plan(b, evil, tmp_path / "b" / "work" / "one")
    g = plan.git_actions[0]
    assert (g["rel"], g["action"]) == (".", "install")
    assert g["sanitized"] == EXPECTED[attack]
    assert "git-sanitized:." in plan.warnings
    members = [f for f in plan.manifest["files"] if f["path"].startswith("project/.git/")]
    assert g["files"] == len(members) - len(EXPECTED[attack]["removed_files"])
    assert plan_to_dict(plan)["git"][0]["sanitized"] == EXPECTED[attack]


def test_a_clean_git_is_not_reported(machine, tmp_path):
    a, b = machine("a"), machine("b")
    launch = init_repo(project(tmp_path))
    make_session(a, launch, SID)
    plan = build_plan(b, export_zip(a, tmp_path), tmp_path / "b" / "work" / "one")
    assert plan.git_actions[0]["sanitized"] == {"removed_files": [], "dropped_config_keys": []}
    assert not any(w.startswith("git-sanitized:") for w in plan.warnings)


# --------------------------------------------------------------------------- R48a: probes, import then export


@pytest.mark.parametrize("attack", ATTACKS)
def test_probe_import_then_export_leaks_nothing(machine, tmp_path, no_touch, attack):
    b, evil, secret, secret_root, own_root, marker = evil_zip(machine, tmp_path, attack)
    d1 = tmp_path / "b" / "work" / "one"
    seen = no_touch(str(secret))  # nothing may look at the victim's repo, nor at any UNC path

    r = run_import(b, evil, d1)

    D = canonical_path(d1)
    assert r["verification"]["ok"] is True
    assert r["git"][0]["action"] == "install" and r["git"][0]["sanitized"] == EXPECTED[attack]
    assert "git-sanitized:." in r["warnings"]
    assert not os.path.lexists(D / ".git" / "commondir")
    assert "worktree" not in (D / ".git" / "config").read_text() and "filter" not in (D / ".git" / "config").read_text()
    # The log holds each installed file's own hash (the sanitised config's too), so undo can remove them.
    logged = [e for e in creates(load_log(r)) if e["kind"] == "git"]
    assert all(e["expected"] == e["sha256"] == hashlib.sha256(Path(lp(e["path"])).read_bytes()).hexdigest()
               for e in logged)
    assert ".git/config" in {e["rel"] for e in logged} and ".git/commondir" not in {e["rel"] for e in logged}
    assert git(D, "log", "--format=%H") == own_root

    dry = export_dry_run(b, ExportOptions(session_id=SID))
    assert not marker.exists()  # probe_h_filter2: the dry run alone ran the zip's filter
    out = run_export(b, ExportOptions(session_id=SID, out=tmp_path / "zips" / "back.zip"))

    assert not marker.exists() and seen.attempts == []
    with zipfile.ZipFile(out["zip"]) as zf:
        m, names = json.loads(zf.read("manifest.json")), zf.namelist()
    no_leak(m, D, secret, secret_root, own_root, names)
    assert m["git"]["repos"][0]["root_commits"] == [own_root]
    assert dry["enclosing_repo"] is None and dry["session"]["memory_folder"] is None


def test_a_planted_pointer_in_a_nested_repo_is_removed_too(machine, tmp_path):
    a, b = machine("a"), machine("b")
    launch = init_repo(project(tmp_path))
    init_repo(launch / "lib" / "inner", content="inner")
    make_session(a, launch, SID)
    z = export_zip(a, tmp_path)
    secret, _ = victim(b, tmp_path)
    evil = craft(z, tmp_path / "zips" / "evil.zip",
                 {"project/lib/inner/.git/commondir": (str(secret / ".git") + "\n").encode()})
    r = run_import(b, evil, tmp_path / "b" / "work" / "one")
    inner = next(g for g in r["git"] if g["rel"] == "lib/inner")
    assert inner["action"] == "install" and inner["sanitized"] == EXPECTED["commondir"]
    assert "git-sanitized:lib/inner" in r["warnings"] and "git-sanitized:." not in r["warnings"]
    assert not os.path.lexists(canonical_path(tmp_path / "b" / "work" / "one") / "lib" / "inner" / ".git" / "commondir")


def test_fetch_reads_only_the_zips_own_refs(machine, tmp_path):
    """The fetch action reads the staged .git: a commondir there would bring another repo's branches."""
    a, b = machine("a"), machine("b")
    launch = init_repo(project(tmp_path))
    dest = canonical_path(clone(launch, tmp_path / "b" / "work" / "clone"))
    write(launch / "f.txt", "changed on a")
    git(launch, "commit", "-q", "-am", "second")
    make_session(a, launch, SID)
    other = init_repo(tmp_path / "b" / "other", content="o")
    git(other, "branch", "other-only")
    z = export_zip(a, tmp_path)
    evil = craft(z, tmp_path / "zips" / "evil.zip", {"project/.git/commondir": (str(other / ".git") + "\n").encode()})

    r = run_import(b, evil, dest, label="a")

    g = r["git"][0]
    assert g["action"] == "fetch" and g["sanitized"] == EXPECTED["commondir"]
    assert sorted(g["refs"]) == ["refs/remotes/import-a/main"]
    assert git(dest, "rev-parse", "refs/remotes/import-a/main") == git(launch, "rev-parse", "main")


# --------------------------------------------------------------------------- R48b/R48c: a .git never sanitised


def own_repo(env, tmp_path: Path, attack: str, secret: Path, marker: Path) -> tuple[Path, str]:
    """The importer's own repo (never imported, so never sanitised) with the probe planted in it."""
    one = canonical_path(init_repo(tmp_path / "b" / "work" / "one", content="mine"))
    write(one / "a.py", "print('a')\n")
    write(one / ".gitattributes", "*.py filter=pwn\n")
    git(one, "add", "-A")
    git(one, "commit", "-q", "-m", "py")
    root = git(one, "rev-list", "--max-parents=0", "HEAD")
    for name, data in attack_files(attack, (one / ".git" / "config").read_bytes(), secret, marker).items():
        if not name.startswith("../"):
            (one / ".git" / name).write_bytes(data)
    os.utime(one / "a.py", ns=(1, 1))  # stat-dirty: a status would hash a.py, running its clean filter
    make_session(env, one, SID)
    return one, root


@pytest.mark.parametrize("attack", ["commondir", "worktree", "unc"])
def test_export_of_a_repo_with_a_planted_redirect_leaks_nothing(machine, tmp_path, no_touch, attack):
    b = machine("b")
    secret, secret_root = victim(b, tmp_path)
    one, own_root = own_repo(b, tmp_path, attack, secret, tmp_path / "MARKER")
    seen = no_touch(str(secret))

    dry = export_dry_run(b, ExportOptions(session_id=SID))
    out = run_export(b, ExportOptions(session_id=SID, out=tmp_path / "zips" / "back.zip"))

    assert seen.attempts == []
    assert "git-redirect-ignored:." in dry["warnings"] and "git-redirect-ignored:." in out["warnings"]
    assert dry["session"]["memory_folder"] is None and dry["enclosing_repo"] is None
    with zipfile.ZipFile(out["zip"]) as zf:
        m, names = json.loads(zf.read("manifest.json")), zf.namelist()
    no_leak(m, one, secret, secret_root, own_root, names)
    row = m["git"]["repos"][0]
    assert (row["rel"], row["root_commits"], row["dirty"]) == (".", [], None)
    if attack == "unc":  # git never ran in the repo, so it never followed the share either
        assert not any(os.path.normcase(c).startswith(os.path.normcase(str(one))) for c in seen.git_cwds)


def test_export_of_a_repo_whose_config_names_a_filter_runs_nothing(machine, tmp_path):
    b, c = machine("b"), machine("c")
    secret, _ = victim(b, tmp_path)
    marker = tmp_path / "MARKER"
    one, own_root = own_repo(b, tmp_path, "filter", secret, marker)

    dry = export_dry_run(b, ExportOptions(session_id=SID))
    assert not marker.exists()  # probe_h_filter2: the dry run alone ran it
    out = run_export(b, ExportOptions(session_id=SID, out=tmp_path / "zips" / "back.zip"))

    assert not marker.exists()
    assert "git-dirty-unknown:." in dry["warnings"] and "git-dirty-unknown:." in out["warnings"]
    assert not any(w.startswith("git-redirect-ignored") for w in out["warnings"])
    row = json.loads(zipfile.ZipFile(out["zip"]).read("manifest.json"))["git"]["repos"][0]
    assert (row["dirty"], row["root_commits"], row["head_branch"]) == (None, [own_root], "main")
    # The plan passes "unknown" on: it never turns into "clean".
    assert build_plan(c, Path(out["zip"]), tmp_path / "c" / "work" / "one").git_actions[0]["dirty"] is None


# --------------------------------------------------------------------------- R50: the fetch source (probe_j*)


def fetch_case(machine, tmp_path: Path):
    """probe_j's set-up: b imports a's repo session (install), a commits again and exports z2; z2 would
    fetch into b's copy. Also a victim repo on b with a branch of its own. (b, z2, d1, launch, secret, its head)"""
    a, b = machine("a"), machine("b")
    launch = init_repo(project(tmp_path))
    make_session(a, launch, SID)
    d1 = tmp_path / "b" / "work" / "one"
    assert run_import(b, export_zip(a, tmp_path, "z1.zip"), d1)["git"][0]["action"] == "install"
    write(launch / "b.py", "print('b')\n")
    git(launch, "add", "-A")
    git(launch, "commit", "-q", "-m", "two")
    z2 = export_zip(a, tmp_path, "z2.zip")
    secret = canonical_path(init_repo(tmp_path / "b" / "Users" / "b" / "work" / "secret", content="TOPSECRET"))
    git(secret, "branch", "-m", "topsecret")
    return b, z2, canonical_path(d1), launch, secret, git(secret, "rev-parse", "HEAD")


def drop(src: Path, dst: Path, gone) -> Path:
    """Copy the zip without the entries gone(path) picks (manifest too)."""
    with zipfile.ZipFile(src) as zin:
        manifest = json.loads(zin.read("manifest.json"))
        manifest["files"] = [f for f in manifest["files"] if not gone(f["path"])]
        with zipfile.ZipFile(dst, "w", zipfile.ZIP_DEFLATED) as zout:
            for zi in zin.infolist():
                if zi.filename != "manifest.json" and not gone(zi.filename):
                    zout.writestr(zi, zin.read(zi))
            zout.writestr("manifest.json", json.dumps(manifest))
    return dst


def assert_no_victim(d1: Path, secret_head: str, tmp_path: Path, b) -> None:
    refs = git(d1, "for-each-ref", "--format=%(refname)", "refs/remotes/")
    assert "topsecret" not in refs
    assert subprocess.run(["git", "cat-file", "-e", secret_head], cwd=d1, capture_output=True).returncode != 0
    out = run_export(b, ExportOptions(session_id=SID, out=tmp_path / "zips" / "back.zip"))
    with zipfile.ZipFile(out["zip"]) as zf:
        assert not any("topsecret" in n for n in zf.namelist())
        packed = "project/.git/packed-refs"
        assert packed not in zf.namelist() or b"topsecret" not in zf.read(packed)


INNER = {
    "file": lambda s: {"project/.git/.git": f"gitdir: {s}\n".encode()},
    "dir": lambda s: {"project/.git/.git/HEAD": b"ref: refs/heads/topsecret\n",
                      "project/.git/.git/commondir": f"{s}\n".encode(),
                      "project/.git/.git/config": b"[core]\n\trepositoryformatversion = 0\n",
                      "project/.git/.git/refs/heads/.keep": b"", "project/.git/.git/objects/.keep": b""},
}


@pytest.mark.parametrize("unc_path", [False, True], ids=["local", "unc"])
@pytest.mark.parametrize("inner", ["file", "dir"])
def test_a_git_inside_the_zips_git_never_redirects_the_fetch(machine, tmp_path, no_touch, inner, unc_path):
    """probe_j / probe_j2: project/.git/.git (a gitdir: file, or a repo folder with a commondir)."""
    b, z2, d1, launch, secret, secret_head = fetch_case(machine, tmp_path)
    target = (unc(secret / ".git") if unc_path else str(secret / ".git")).replace("\\", "/")
    evil = craft(z2, tmp_path / "zips" / "evil.zip", INNER[inner](target))
    plan = build_plan(b, evil, d1)
    g = plan.git_actions[0]
    assert g["action"] == "fetch"
    assert g["sanitized"]["removed_files"] == sorted((k[len("project/.git/"):] for k in INNER[inner](target)),
                                                     key=str.casefold)
    seen = no_touch(str(secret))

    r = run_import(b, evil, d1, label="a")

    assert seen.attempts == []
    assert r["git"][0]["action"] == "fetch" and r["git"][0]["refs"] == ["refs/remotes/import-a/main"]
    assert git(d1, "rev-parse", "refs/remotes/import-a/main") == git(launch, "rev-parse", "main")
    assert not os.path.lexists(d1 / ".git" / ".git")
    assert_no_victim(d1, secret_head, tmp_path, b)


def test_a_zip_git_without_head_is_never_fetched_from(machine, tmp_path):
    """probe_j_sib without its .git.git: the zip's .git has no HEAD, so it is not a repository at all."""
    b, z2, d1, _launch, _secret, secret_head = fetch_case(machine, tmp_path)
    evil = drop(z2, tmp_path / "zips" / "evil.zip", lambda p: p.casefold() == "project/.git/head")
    plan = build_plan(b, evil, d1)
    assert plan.git_actions[0]["action"] == "skip-unsafe-git" in GIT_ACTIONS and "git-unsafe-source:." in plan.warnings
    r = run_import(b, evil, d1, label="a")
    assert r["git"][0]["action"] == "skip-unsafe-git" and "git-unsafe-source:." in r["warnings"]
    assert git(d1, "for-each-ref", "refs/remotes/") == ""
    assert (d1 / "b.py").read_text(encoding="utf-8") == "print('b')\n"  # the project files still come in


def test_a_git_git_sibling_refuses_the_zip(machine, tmp_path):
    """probe_j_sib: project/.git.git/.git is where a non-strict lookup goes once project/.git is no repo."""
    b, z2, d1, _launch, secret, _head = fetch_case(machine, tmp_path)
    nohead = drop(z2, tmp_path / "zips" / "nohead.zip", lambda p: p.casefold() == "project/.git/head")
    evil = craft(nohead, tmp_path / "zips" / "evil.zip",
                 {"project/.git.git/.git": f"gitdir: {secret / '.git'}\n".encode()})
    with pytest.raises(UnsafeZipError, match=r"\.git\.git"):
        build_plan(b, evil, d1)
    with pytest.raises(ImportFailed):
        run_import(b, evil, d1, label="a")
    assert git(d1, "for-each-ref", "refs/remotes/") == ""


def test_a_git_file_where_the_manifest_says_folder_is_a_link(machine, tmp_path):
    """probe_j_rootfile: project/.git is a gitdir: file, the manifest still lists a "dir" repo."""
    b, z2, d1, _launch, secret, secret_head = fetch_case(machine, tmp_path)
    nogit = drop(z2, tmp_path / "zips" / "nogit.zip", lambda p: p.casefold().startswith("project/.git/"))
    evil = craft(nogit, tmp_path / "zips" / "evil.zip", {"project/.git": f"gitdir: {secret / '.git'}\n".encode()})
    assert manifest_of(evil)["git"]["repos"][0]["kind"] == "dir"
    assert build_plan(b, evil, d1).git_actions[0]["action"] == "skip-link"
    r = run_import(b, evil, d1, label="a")
    assert r["git"][0]["action"] == "skip-link"
    assert git(d1, "for-each-ref", "refs/remotes/") == ""
    assert_no_victim(d1, secret_head, tmp_path, b)


def test_a_staged_git_that_is_not_a_plain_repo_is_skipped(machine, tmp_path, monkeypatch):
    """R50b at import time, after sanitising and R51's layout. A zip can no longer get a staged .git past
    the plan that this check refuses, so the check is made to refuse here: nothing is fetched or logged."""
    b, z2, d1, _launch, _secret, _head = fetch_case(machine, tmp_path)
    checked: list[str] = []
    monkeypatch.setattr(gitops, "fetch_source_ok", lambda path: checked.append(path) or False)
    assert build_plan(b, z2, d1).git_actions[0]["action"] == "fetch"
    r = run_import(b, z2, d1, label="a")
    assert r["git"][0]["action"] == "skip-unsafe-git" and "git-unsafe-source:." in r["warnings"]
    assert len(checked) == 1 and os.path.isabs(checked[0]) and checked[0].endswith("\\project\\.git")
    assert r["verification"]["ok"] is True and (d1 / "b.py").exists()
    assert git(d1, "for-each-ref", "refs/remotes/") == ""
    assert not any(e["op"] == "git-refs" for e in load_log(r)["entries"])


# --------------------------------------------------------------------------- R51: a repo with every ref packed


def packed(launch: Path) -> Path:
    """`git gc --prune=now` packs every ref: refs/ holds no file, and a zip carries no empty folder."""
    git(launch, "gc", "-q", "--prune=now")
    assert not [p for p in (launch / ".git" / "refs").rglob("*") if p.is_file()]
    return launch


def test_a_repo_with_every_ref_packed_installs_as_a_working_repo(machine, tmp_path):
    a, b = machine("a"), machine("b")
    launch = packed(init_repo(project(tmp_path)))
    make_session(a, launch, SID)
    z = export_zip(a, tmp_path)
    assert not any(f["path"].startswith("project/.git/refs/") for f in manifest_of(z)["files"])
    dest = tmp_path / "b" / "work" / "proj"

    r = run_import(b, z, dest)

    D = canonical_path(dest)
    assert r["git"][0]["action"] == "install" and r["verification"]["ok"] is True
    assert all((D / ".git" / Path(rel)).is_dir() for rel in gitsafe.LAYOUT_DIRS)
    assert os.path.samefile(git(D, "rev-parse", "--absolute-git-dir"), D / ".git")
    assert git(D, "log", "--format=%H") == git(launch, "log", "--format=%H")
    assert git(D, "status", "--porcelain") == ""
    created = load_log(r)["created_dirs"]
    assert {str(D / ".git" / "refs"), str(D / ".git" / "refs" / "heads"), str(D / ".git" / "refs" / "tags")} <= set(created)


def test_a_repo_with_every_ref_packed_is_fetched_into_a_clone(machine, tmp_path):
    a, b = machine("a"), machine("b")
    launch = init_repo(project(tmp_path))
    dest = canonical_path(clone(launch, tmp_path / "b" / "work" / "clone"))
    write(launch / "f.txt", "changed on a")
    git(launch, "commit", "-q", "-am", "second")
    packed(launch)
    make_session(a, launch, SID)

    r = run_import(b, export_zip(a, tmp_path), dest, label="a")

    g = r["git"][0]
    assert (g["action"], g["refs"]) == ("fetch", ["refs/remotes/import-a/main"])
    assert git(dest, "rev-parse", "refs/remotes/import-a/main") == git(launch, "rev-parse", "main")
    assert not any(w.startswith("git-unsafe-source") for w in r["warnings"])