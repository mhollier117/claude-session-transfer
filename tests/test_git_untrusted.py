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
import zipfile
from pathlib import Path

import pytest

from session_transfer import gitops
from session_transfer.env import canonical_path, encode_folder_name, lp
from session_transfer.exporter import ExportOptions, export_dry_run, run_export
from session_transfer.importer import run_import
from session_transfer.planner import build_plan, plan_to_dict

from conftest import make_session
from test_importer import SID, clone, creates, export_zip, git, init_repo, load_log, project, write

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
