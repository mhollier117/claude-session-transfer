from __future__ import annotations

import _winapi
import ctypes
import json
import os
import re
import shutil
import subprocess
import uuid
import zipfile
from ctypes import wintypes
from pathlib import Path

import pytest

from session_transfer.archive import UnsafeZipError
from session_transfer.env import canonical_path, encode_folder_name, lp
from session_transfer.exporter import ExportOptions, run_export
from session_transfer.liveness import process_start_filetime
from session_transfer.pathmap import PathMap
from session_transfer.planner import (
    GIT_ACTIONS,
    ImportPlan,
    build_plan,
    memory_index_missing_lines,
    plan_to_dict,
    session_status,
)

from conftest import default_records, make_session

SID = "11111111-2222-3333-4444-555555555555"
SID2 = "22222222-3333-4444-5555-666666666666"
TS = "2026-12-10T10:00:00.000Z"
IDENT = ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]


# --------------------------------------------------------------------------- helpers


def git(cwd: Path, *args: str) -> str:
    """Fixture helper: call git directly (ruling R5)."""
    r = subprocess.run(["git", *IDENT, *args], cwd=cwd, capture_output=True, text=True, check=True)
    return r.stdout.strip()


def init_repo(path: Path, content: str = "x", message: str = "first") -> Path:
    """A repo with one commit. Different content/message gives a different root commit."""
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-q", "-b", "main")
    (path / "f.txt").write_text(content, encoding="utf-8")
    git(path, "add", "f.txt")
    git(path, "commit", "-q", "-m", message)
    return path


def clone(src: Path, dst: Path) -> Path:
    dst.parent.mkdir(parents=True, exist_ok=True)
    git(dst.parent, "clone", "-q", str(src), str(dst))
    return dst


def write(path: Path, text: str = "x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))
    return path


def project(tmp_path: Path, name: str = "myproj") -> Path:
    launch = tmp_path / "a" / "work" / name
    write(launch / "a.py", "print('a')\n")
    write(launch / "sub" / "b.txt", "bee")
    return launch


def two_turn_records(launch: Path, sid: str = SID) -> list[dict]:
    """default_records, then a finished second reply and an 'export this' turn (u-5, u-6)."""
    L = str(launch)
    return default_records(launch, sid) + [
        {"type": "assistant", "uuid": "u-4", "parentUuid": "u-3", "sessionId": sid, "cwd": L,
         "message": {"role": "assistant", "content": [{"type": "text", "text": "Done."}]}},
        {"type": "user", "uuid": "u-5", "parentUuid": "u-4", "sessionId": sid, "cwd": L, "promptId": "p-2",
         "timestamp": TS, "message": {"role": "user", "content": "export this session"}},
        {"type": "assistant", "uuid": "u-6", "parentUuid": "u-5", "sessionId": sid, "cwd": L,
         "message": {"role": "assistant", "content": [{"type": "text", "text": "Exporting."}]}},
    ]


def export_zip(env, tmp_path: Path, name: str = "s.zip", sid: str = SID, **kw) -> Path:
    r = run_export(env, ExportOptions(session_id=sid, out=tmp_path / "zips" / name, **kw))
    return Path(r["zip"])


def manifest_of(zip_path: Path) -> dict:
    with zipfile.ZipFile(zip_path) as zf:
        return json.loads(zf.read("manifest.json"))


def with_manifest(src: Path, dst: Path, change) -> Path:
    """Copy src to dst with change(manifest) applied; the manifest stays the last entry."""
    with zipfile.ZipFile(src) as zin, zipfile.ZipFile(dst, "w", zipfile.ZIP_DEFLATED) as zout:
        manifest = json.loads(zin.read("manifest.json"))
        for zi in zin.infolist():
            if zi.filename != "manifest.json":
                zout.writestr(zi, zin.read(zi))
        change(manifest)
        zout.writestr("manifest.json", json.dumps(manifest))
    return dst


def by_rel(actions: list[dict]) -> dict[str, str]:
    return {x["rel"]: x["action"] for x in actions}


def tree(root: Path) -> dict[str, tuple]:
    """Every folder and file below root, with sizes and modified times (folders included, so an
    empty folder created by the plan would show)."""
    out: dict[str, tuple] = {}
    for dirpath, _dirs, files in os.walk(root):
        out[dirpath] = ("dir", os.stat(dirpath).st_mtime_ns)
        for f in files:
            p = os.path.join(dirpath, f)
            st = os.stat(p)
            out[p] = (st.st_size, st.st_mtime_ns)
    return out


def register_live(env, sid: str) -> None:
    pid = os.getpid()
    write(env.claude_dir / "sessions" / f"{pid}.json",
          json.dumps({"pid": pid, "sessionId": sid, "cwd": "C:\\x",
                      "procStart": str(process_start_filetime(pid))}))


def note(env, sid: str, prompt_uuid: str | None, prompt_id: str | None, at: str, name: str) -> Path:
    return write(env.claude_dir / "session-transfer" / "exports" / name,
                 json.dumps({"sid": sid, "cut_after_uuid": "x", "export_prompt_uuid": prompt_uuid,
                             "export_prompt_id": prompt_id, "exported_at": at, "zip_name": "z.zip"}))


# Exclusive (share mode 0) handle, as Excel or a running database might hold.
_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
_k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                             wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
_k32.CreateFileW.restype = wintypes.HANDLE
_k32.CloseHandle.argtypes = [wintypes.HANDLE]
_k32.CloseHandle.restype = wintypes.BOOL
_INVALID_HANDLE = wintypes.HANDLE(-1).value


class exclusive_lock:
    def __init__(self, path: Path):
        self.path = path
        self.handle = None

    def __enter__(self):
        h = _k32.CreateFileW(str(self.path), 0x80000000, 0, None, 3, 0x80, None)  # GENERIC_READ, OPEN_EXISTING
        assert h not in (None, 0, _INVALID_HANDLE), ctypes.get_last_error()
        self.handle = h
        return self

    def __exit__(self, *exc):
        _k32.CloseHandle(self.handle)


# --------------------------------------------------------------------------- status


def test_status_table():
    # Every row of the spec 6.4 table.
    assert session_status(None, {"a", "b"}, set()) == "new"
    assert session_status({"a", "b"}, {"a", "b"}, set()) == "identical"
    assert session_status({"a"}, {"a", "b"}, set()) == "incoming_extends"
    assert session_status({"a", "b"}, {"a"}, set()) == "existing_extends"
    assert session_status({"a", "c"}, {"a", "b"}, set()) == "diverged"
    # The tail case: the existing copy's export turn (t1, t2) is left out of the comparison.
    assert session_status({"a", "t1", "t2"}, {"a", "b"}, {"t1", "t2"}) == "incoming_extends"
    assert session_status({"a", "t1", "t2"}, {"a", "b"}, set()) == "diverged"
    assert session_status({"a", "t1"}, {"a"}, {"t1"}) == "identical"
    assert session_status({"a", "b", "t1"}, {"a"}, {"t1"}) == "existing_extends"
    # A stale note never turns an exact re-import into incoming_extends.
    assert session_status({"a", "t1"}, {"a", "t1"}, {"t1"}) == "identical"
    # A present transcript with no uuids at all.
    assert session_status(set(), {"a"}, set()) == "incoming_extends"


# --------------------------------------------------------------------------- new / files


def test_plan_new_into_empty_dest(machine, tmp_path):
    a, b = machine("a"), machine("b")
    launch = project(tmp_path)
    make_session(a, launch, SID)
    mem = a.claude_dir / "projects" / encode_folder_name(str(launch)) / "memory"
    write(mem / "MEMORY.md", "- [notes](notes.md)\n")
    write(mem / "notes.md", f"see {launch}\\a.py\n")
    z = export_zip(a, tmp_path)
    m = manifest_of(z)
    dest = tmp_path / "b" / "work" / "My Proj é'x"  # spaces, an apostrophe, non-ASCII; not created yet

    plan = build_plan(b, z, dest)

    D = canonical_path(dest)
    assert isinstance(plan, ImportPlan)
    assert plan.manifest == m and plan.zip_path == z
    assert plan.dest == D and not dest.exists()
    assert (plan.status, plan.session_mode, plan.session_action) == ("new", "auto", "install")
    assert plan.sid == SID and plan.new_sid is None
    assert plan.existing == [] and plan.live is False
    name = encode_folder_name(str(D))
    assert plan.target_project_dir == b.claude_dir / "projects" / name
    assert plan.memory_root == D
    assert plan.memory_dir == b.claude_dir / "projects" / name / "memory"

    files = {f["path"]: f for f in m["files"]}
    assert by_rel(plan.project_actions) == {"a.py": "write", "sub/b.txt": "write"}
    for x in plan.project_actions:
        f = files["project/" + x["rel"]]
        assert x["target"] == D / Path(x["rel"])
        assert (x["arc"], x["size"], x["sha256"], x["mtime_ns"]) == (f["path"], f["size"], f["sha256"],
                                                                     f["mtime_ns"])
    assert by_rel(plan.memory_actions) == {"MEMORY.md": "write", "notes.md": "write"}
    assert all(x["target"] == plan.memory_dir / x["rel"] for x in plan.memory_actions)
    assert plan.git_actions == [] and plan.hooks == []
    assert plan.label == "a"  # the exporter's username
    assert re.fullmatch(r"\d{8}-\d{6}-[0-9a-f]{6}", plan.import_id)
    assert plan.staging == b.staging_root / plan.import_id
    assert plan.warnings == []
    assert build_plan(b, z, dest, label="Bob K").label == "Bob K"

    d = plan_to_dict(plan)
    json.dumps(d)
    assert d["dest"] == str(D) and d["staging"] == str(plan.staging) and d["import_id"] == plan.import_id
    assert d["source"]["exporter"] == "a" and d["source"]["title"] == "My session"
    s = d["session"]
    assert (s["status"], s["action"], s["new_sid"], s["live"]) == ("new", "install", None, False)
    assert s["transcript"] == str(plan.target_project_dir / f"{SID}.jsonl")
    assert d["project"]["write"] == 2 and d["project"]["skip"] == 0 and d["project"]["incoming"] == []
    assert d["memory"]["write"] == 2 and d["memory"]["merge_index"] == [] and d["memory"]["incoming"] == []
    assert d["git"] == [] and d["hooks"] == [] and d["warnings"] == []


def test_plan_conflicts_marked_incoming(machine, tmp_path):
    a, b = machine("a"), machine("b")
    launch = tmp_path / "a" / "work" / "myproj"
    write(launch / "a.py", "print('a')\n")
    write(launch / "same-size.txt", "AAAA")
    write(launch / "d.txt", "dee")
    write(launch / "d.txt.incoming", "a project file that happens to have this name")
    write(launch / "e.txt", "new e")
    write(launch / "sub" / "b.txt", "bee")
    make_session(a, launch, SID)
    z = export_zip(a, tmp_path)

    dest = tmp_path / "b" / "work" / "proj"
    write(dest / "a.py", "print('changed on b')\n")
    write(dest / "a.py.incoming", "an older incoming copy")  # taken, so the next free name is -2
    write(dest / "same-size.txt", "BBBB")  # same size, different content
    write(dest / "d.txt", "dee on b")  # d.txt.incoming is claimed by the zip's own file
    write(dest / "e.txt", "e on b")
    write(dest / "e.txt.incoming", "new e")  # an earlier import of this zip already left it

    plan = build_plan(b, z, dest)

    D = canonical_path(dest)
    got = {x["rel"]: (x["action"], x["target"]) for x in plan.project_actions}
    assert got == {
        "a.py": ("incoming", D / "a.py.incoming-2"),
        "same-size.txt": ("incoming", D / "same-size.txt.incoming"),
        "d.txt": ("incoming", D / "d.txt.incoming-2"),
        "d.txt.incoming": ("write", D / "d.txt.incoming"),
        "e.txt": ("skip", D / "e.txt.incoming"),
        "sub/b.txt": ("write", D / "sub" / "b.txt"),
    }
    incoming = [x for x in plan.project_actions if x["action"] == "incoming"]
    assert all(x["original"] == D / Path(x["rel"]) for x in incoming)
    targets = [str(x["target"]).casefold() for x in plan.project_actions]
    assert len(set(targets)) == len(targets)  # no two actions write one file

    d = plan_to_dict(plan)
    json.dumps(d)
    assert sorted(c["rel"] for c in d["project"]["incoming"]) == ["a.py", "d.txt", "same-size.txt"]
    assert {c["rel"]: c["target"] for c in d["project"]["incoming"]}["a.py"] == str(D / "a.py.incoming-2")
    assert d["project"]["write"] == 2 and d["project"]["skip"] == 1


def test_plan_identical_files_skipped(machine, tmp_path):
    a, b = machine("a"), machine("b")
    launch = project(tmp_path)
    make_session(a, launch, SID)
    z = export_zip(a, tmp_path)
    dest = tmp_path / "b" / "work" / "proj"
    write(dest / "a.py", "print('a')\n")
    write(dest / "sub" / "b.txt", "bee")

    plan = build_plan(b, z, dest)

    D = canonical_path(dest)
    assert by_rel(plan.project_actions) == {"a.py": "skip", "sub/b.txt": "skip"}
    assert {x["rel"]: x["target"] for x in plan.project_actions} == {"a.py": D / "a.py",
                                                                    "sub/b.txt": D / "sub" / "b.txt"}
    assert plan_to_dict(plan)["project"] == {"write": 0, "skip": 2, "write_bytes": 0, "incoming": [],
                                             "blocked": []}


def test_plan_unreadable_or_blocked_targets(machine, tmp_path):
    a, b = machine("a"), machine("b")
    launch = project(tmp_path)
    make_session(a, launch, SID)
    z = export_zip(a, tmp_path)
    dest = tmp_path / "b" / "work" / "proj"
    locked = write(dest / "a.py", "print('A')\n")  # same size as the incoming file
    write(dest / "sub", "a file where the zip has a folder")

    with exclusive_lock(locked):
        plan = build_plan(b, z, dest)

    D = canonical_path(dest)
    got = {x["rel"]: (x["action"], x["target"]) for x in plan.project_actions}
    assert got == {"a.py": ("incoming", D / "a.py.incoming"), "sub/b.txt": ("blocked", D / "sub" / "b.txt")}
    assert "unreadable-target:a.py" in plan.warnings
    assert "blocked-by-file:sub/b.txt" in plan.warnings
    assert plan_to_dict(plan)["project"]["blocked"] == ["sub/b.txt"]


def test_plan_rejects_a_file_as_destination(machine, tmp_path):
    a, b = machine("a"), machine("b")
    launch = project(tmp_path)
    make_session(a, launch, SID)
    z = export_zip(a, tmp_path)
    with pytest.raises(ValueError, match="not a folder"):
        build_plan(b, z, write(tmp_path / "b" / "a-file", "x"))
    with pytest.raises(ValueError, match="session mode"):
        build_plan(b, z, tmp_path / "b" / "work" / "proj", session_mode="merge")


# --------------------------------------------------------------------------- git


def git_project(tmp_path: Path) -> Path:
    """Root repo with a hook and an origin, a nested repo with a hook, and a worktree link file."""
    launch = init_repo(tmp_path / "a" / "work" / "myproj")
    git(launch, "remote", "add", "origin", "https://example.invalid/team/proj.git")
    write(launch / ".git" / "hooks" / "pre-commit", "#!/bin/sh\nexit 0\n")
    nested = init_repo(launch / "nested", content="nested", message="nested first")
    write(nested / ".git" / "hooks" / "post-checkout", "#!/bin/sh\n")
    git(launch, "worktree", "add", "-q", "-b", "wt-branch", str(launch / "wt"))
    return launch


def test_plan_git_install_fetch_skip(machine, tmp_path):
    a, b = machine("a"), machine("b")
    launch = git_project(tmp_path)
    make_session(a, launch, SID)
    z = export_zip(a, tmp_path)
    m = manifest_of(z)
    work = tmp_path / "b" / "work"

    # 1. Empty destination: both .git folders are installed, the worktree link is only reported.
    dest = work / "empty"
    plan = build_plan(b, z, dest)
    D = canonical_path(dest)
    ga = {g["rel"]: g for g in plan.git_actions}
    assert by_rel(plan.git_actions) == {".": "install", "nested": "install", "wt": "skip-link"}
    assert ga["."]["target"] == D / ".git" and ga["nested"]["target"] == D / "nested" / ".git"
    root_files = [f for f in m["files"] if f["path"].startswith("project/.git/")]
    nested_files = [f for f in m["files"] if f["path"].startswith("project/nested/.git/")]
    # R48a: the worktree's admin folder names the exporter's folder; its pointer files are not installed.
    assert ga["."]["sanitized"] == {"removed_files": ["worktrees/wt/commondir", "worktrees/wt/gitdir"],
                                    "dropped_config_keys": []}
    assert "git-sanitized:." in plan.warnings and "git-sanitized:nested" not in plan.warnings
    assert ga["."]["arc_prefix"] == "project/.git/" and ga["."]["files"] == len(root_files) - 2 > 0
    assert ga["nested"]["arc_prefix"] == "project/nested/.git/"
    assert ga["nested"]["files"] == len(nested_files) > 0
    assert ga["."]["kind"] == "dir" and ga["."]["head_branch"] == "main"
    assert ga["."]["origin"] == "https://example.invalid/team/proj.git"
    assert ga["wt"]["kind"] == "link" and ga["wt"]["head_branch"] == "wt-branch"
    rels = {x["rel"] for x in plan.project_actions}
    assert {"f.txt", "nested/f.txt", "wt/f.txt"} <= rels
    # Nothing inside a .git, and not the wt/.git link file, is ever a project file.
    assert not any(".git" in r.casefold().split("/") for r in rels)
    assert plan.hooks == [".git/hooks/pre-commit", "nested/.git/hooks/post-checkout"]
    assert plan.memory_root == D  # the root .git will be installed at dest
    assert not any(w.startswith("git-different-repo") for w in plan.warnings)

    # 2. A clone of the same repos (root commit match): fetch both; no hook comes along.
    dest = clone(launch, work / "clone")
    clone(launch / "nested", dest / "nested")
    plan = build_plan(b, z, dest)
    ga = {g["rel"]: g for g in plan.git_actions}
    assert by_rel(plan.git_actions) == {".": "fetch", "nested": "fetch", "wt": "skip-link"}
    assert ga["."]["refs"] == "refs/remotes/import-a/*"
    assert ga["."]["arc_prefix"] == "project/.git/"
    assert plan.hooks == []
    assert by_rel(plan.project_actions)["f.txt"] == "skip"

    # 3. A different repo at dest: skipped with a warning; the nested repo is still installed.
    dest = init_repo(work / "other", content="something else", message="unrelated")
    plan = build_plan(b, z, dest)
    assert by_rel(plan.git_actions) == {".": "skip-different", "nested": "install", "wt": "skip-link"}
    assert "git-different-repo:." in plan.warnings
    assert plan.hooks == ["nested/.git/hooks/post-checkout"]
    assert plan.memory_root == canonical_path(dest)

    # 4. Same origin URL (ssh form), different history: still the same repo, so fetch.
    dest = init_repo(work / "same-origin", content="rewritten", message="rewrite")
    git(dest, "remote", "add", "origin", "git@example.invalid:team/proj")
    assert by_rel(build_plan(b, z, dest).git_actions)["."] == "fetch"

    # 5. Exported without .git: listed, not installed.
    z2 = export_zip(a, tmp_path, "nogit.zip", no_git=True)
    plan = build_plan(b, z2, work / "empty2")
    assert by_rel(plan.git_actions) == {".": "not-included", "nested": "not-included", "wt": "skip-link"}
    assert plan.hooks == []
    assert plan.memory_root == canonical_path(work / "empty2")
    d = plan_to_dict(plan)
    json.dumps(d)
    assert [g["action"] for g in d["git"]] == ["not-included", "not-included", "skip-link"]


def test_plan_lists_restored_hooks(machine, tmp_path):
    a, b = machine("a"), machine("b")
    launch = init_repo(tmp_path / "a" / "work" / "myproj")
    write(launch / ".git" / "hooks" / "pre-commit", "#!/bin/sh\n")
    write(launch / ".git" / "hooks" / "post-merge", "#!/bin/sh\n")
    write(launch / ".git" / "hooks" / "pre-push.sample", "#!/bin/sh\n")
    make_session(a, launch, SID)
    z = export_zip(a, tmp_path)
    assert any(f["path"].endswith(".sample") for f in manifest_of(z)["files"])

    plan = build_plan(b, z, tmp_path / "b" / "work" / "new")
    assert plan.hooks == [".git/hooks/post-merge", ".git/hooks/pre-commit"]
    assert plan_to_dict(plan)["hooks"] == plan.hooks
    assert set(plan.hooks) <= set(plan.executable_config)  # I5: they can run commands later

    # Fetched into an existing clone, the incoming .git (and its hooks) is never installed.
    plan = build_plan(b, z, clone(launch, tmp_path / "b" / "work" / "clone"))
    assert by_rel(plan.git_actions) == {".": "fetch"}
    assert plan.hooks == []
    assert not any("/hooks/" in x for x in plan.executable_config)


def test_plan_lists_submodule_hooks(machine, tmp_path):
    """I5: a submodule's git dir lives in .git/modules/<path>/ (nested paths too) and its hooks are installed with
    the .git: they are listed, and in executable_config. A ref or a removed folder named hooks is not a hook."""
    a, b = machine("a"), machine("b")
    launch = init_repo(tmp_path / "a" / "work" / "myproj")
    g = launch / ".git"
    for git_dir in ("modules/lib", "modules/vendor/deep"):  # submodule git dirs: a folder holding HEAD
        write(g / git_dir / "HEAD", "ref: refs/heads/main\n")
        write(g / git_dir / "hooks" / "post-checkout", "#!/bin/sh\n")
        write(g / git_dir / "hooks" / "pre-push.sample", "#!/bin/sh\n")
    write(g / "modules" / "lib" / "refs" / "heads" / "hooks" / "x", "0" * 40 + "\n")  # a branch named hooks/x
    write(g / "modules" / "lib" / "remotes" / "hooks" / "y", "x")  # sanitising removes remotes/ (R50d)
    write(g / "modules" / "nohead" / "hooks" / "z", "x")  # no HEAD: not a git dir
    write(g / "hooks" / "pre-commit", "#!/bin/sh\n")
    make_session(a, launch, SID)
    z = export_zip(a, tmp_path)

    plan = build_plan(b, z, tmp_path / "b" / "work" / "new")
    want = [".git/hooks/pre-commit", ".git/modules/lib/hooks/post-checkout",
            ".git/modules/vendor/deep/hooks/post-checkout"]
    assert plan.hooks == want
    assert set(want) <= set(plan.executable_config)
    assert ".git/modules/nohead/hooks/z" not in plan.executable_config


# --------------------------------------------------------------------------- session id


def test_plan_existing_other_folder_reported(machine, tmp_path):
    a, b = machine("a"), machine("b")
    launch = project(tmp_path)
    make_session(a, launch, SID)
    z = export_zip(a, tmp_path)
    old_place = canonical_path(tmp_path / "b" / "work" / "old-place")
    loc = make_session(b, old_place, SID)  # the same uuids, in another folder
    dest = tmp_path / "b" / "work" / "new-place"

    plan = build_plan(b, z, dest)

    assert plan.status == "identical" and plan.session_action == "skip"
    assert [x.transcript for x in plan.existing] == [loc]
    assert f"existing-other-folder:{loc.parent}" in plan.warnings
    assert not any(w.startswith("session-in-several-folders") for w in plan.warnings)
    s = plan_to_dict(plan)["session"]
    assert s["existing"] == [{"transcript": str(loc), "project_dir": str(loc.parent),
                              "session_dir": str(loc.parent / SID)}]
    assert s["compared"] == str(loc)

    # A second, larger copy: both are listed, the largest is compared, and the plan warns.
    third = canonical_path(tmp_path / "b" / "work" / "third")
    extra = {"type": "user", "uuid": "u-99", "parentUuid": "u-3", "sessionId": SID, "cwd": str(third),
             "promptId": "p-9", "timestamp": TS, "message": {"role": "user", "content": "more"}}
    loc2 = make_session(b, third, SID, default_records(third, SID) + [extra])
    plan = build_plan(b, z, dest)
    assert {x.transcript for x in plan.existing} == {loc, loc2}
    assert "session-in-several-folders:2" in plan.warnings
    assert f"existing-other-folder:{loc2.parent}" in plan.warnings
    assert plan.status == "existing_extends" and plan.session_action == "skip"
    assert (plan.incoming_only, plan.existing_only) == (0, 1)
    assert plan_to_dict(plan)["session"]["compared"] == str(loc2)


def test_plan_live_flag(machine, tmp_path):
    a, b = machine("a"), machine("b")
    launch = project(tmp_path)
    make_session(a, launch, SID)
    z = export_zip(a, tmp_path)
    dest = canonical_path(tmp_path / "b" / "work" / "proj")
    make_session(b, dest, SID, default_records(dest, SID)[:2])  # u-1, u-2: the zip extends it

    plan = build_plan(b, z, dest)
    assert plan.status == "incoming_extends" and plan.session_action == "replace"
    assert plan.live is False and "replace-refused-live" not in plan.warnings
    assert not any(w.startswith("existing-other-folder") for w in plan.warnings)
    assert (plan.incoming_only, plan.existing_only) == (1, 0)

    register_live(b, SID)
    plan = build_plan(b, z, dest)
    assert plan.live is True and plan.session_action == "replace"
    assert "replace-refused-live" in plan.warnings
    plan = build_plan(b, z, dest, session_mode="replace")
    assert "replace-refused-live" in plan.warnings
    plan = build_plan(b, z, dest, session_mode="copy")
    assert plan.session_action == "copy" and uuid.UUID(plan.new_sid).version == 4
    assert plan.new_sid != SID and "replace-refused-live" not in plan.warnings
    plan = build_plan(b, z, dest, session_mode="skip")
    assert plan.session_action == "skip" and plan.new_sid is None

    # Review Focus 3: a live sid that is not installed here is a plain "new" install.
    make_session(a, launch, SID2)
    z2 = export_zip(a, tmp_path, "two.zip", sid=SID2)
    register_live(b, SID2)
    for mode in ("auto", "replace"):
        plan = build_plan(b, z2, dest, session_mode=mode)
        assert (plan.status, plan.session_action, plan.live) == ("new", "install", True)
        assert "replace-refused-live" not in plan.warnings


def test_plan_uses_newest_export_note(machine, tmp_path):
    a = machine("a")
    launch = project(tmp_path)
    make_session(a, launch, SID, two_turn_records(launch))
    z = export_zip(a, tmp_path, cut="last-prompt")  # cut before u-5; the export note names u-5 / p-2
    folder = a.claude_dir / "session-transfer" / "exports"
    assert len(list(folder.glob("*.json"))) == 1

    # A re-imports its own zip: the export turn (u-5, u-6) is left out, so nothing is new.
    plan = build_plan(a, z, launch)
    assert plan.status == "identical"
    # R52: the plan says how many of the copy's records the export tail left out of the comparison.
    assert plan.tail_records == 2 and plan_to_dict(plan)["session"]["tail_records"] == 2

    # Older notes, other sessions' notes and broken files do not change that.
    note(a, SID, "u-1", "p-1", "2000-01-01T00:00:00.000000Z", f"{SID}-20000101000000.json")
    note(a, "other-sid", "u-1", "p-1", "2999-01-01T00:00:00.000000Z", "other-sid-29990101000000.json")
    write(folder / f"{SID}-broken.json", "{not json")
    write(folder / f"{SID}-list.json", "[1, 2]")
    assert build_plan(a, z, launch).status == "identical"

    # Without a note the export turn counts: the existing copy holds two uuids more.
    for p in folder.glob("*.json"):
        p.unlink()
    plan = build_plan(a, z, launch)
    assert plan.status == "existing_extends" and plan.session_action == "skip"
    assert (plan.incoming_only, plan.existing_only) == (0, 2)
    assert plan.tail_records is None  # no note used

    # A newest note with no export prompt gives an empty tail.
    note(a, SID, None, None, "2999-01-01T00:00:00.000000Z", f"{SID}-29990101000000.json")
    note(a, SID, "u-5", "p-2", "2026-01-01T00:00:00.000000Z", f"{SID}-20260101000000.json")
    plan = build_plan(a, z, launch)
    assert plan.status == "existing_extends" and plan.tail_records is None
    # A note whose export prompt this copy does not hold: used, but it leaves nothing out.
    note(a, SID, "u-gone", "p-9", "2999-01-02T00:00:00.000000Z", f"{SID}-29990102000000.json")
    plan = build_plan(a, z, launch)
    assert plan.status == "existing_extends" and plan.tail_records == 0
    # A new session here: no copy to compare, so nothing to report.
    assert build_plan(machine("c"), z, tmp_path / "c" / "work" / "proj").tail_records is None


LATER = "2099-01-01T00:00:00.000Z"  # after any export note's exported_at


def said(launch: Path, role: str, uuid: str, parent: str, content, ts: str = TS, **kw) -> dict:
    return {"type": role, "uuid": uuid, "parentUuid": parent, "sessionId": SID, "cwd": str(launch),
            "timestamp": ts, **kw, "message": {"role": role, "content": content}}


def export_turn_records(launch: Path) -> list[dict]:
    """default_records and a reply (u-4); then the export turn: the request (u-5), the Skill call (u-6) and
    the export command run in the background (u-7, tool_use toolu_bg)."""
    return default_records(launch, SID) + [
        said(launch, "assistant", "u-4", "u-3", [{"type": "text", "text": "Done."}]),
        said(launch, "user", "u-5", "u-4", "export this session", promptId="p-2"),
        said(launch, "assistant", "u-6", "u-5", [{"type": "tool_use", "id": "toolu_skill", "name": "Skill",
                                                  "input": {"skill": "session-transfer:session-export"}}]),
        said(launch, "assistant", "u-7", "u-6", [{"type": "tool_use", "id": "toolu_bg", "name": "PowerShell",
                                                  "input": {"command": "st.py export", "run_in_background": True}}]),
    ]


def notice_of(launch: Path, uuid: str, parent: str, pid: str, tool_use_id: str) -> dict:
    text = (f"<task-notification>\n<task-id>b1</task-id>\n<tool-use-id>{tool_use_id}</tool-use-id>\n"
            "<status>completed</status>\n</task-notification>")
    return said(launch, "user", uuid, parent, text, ts=LATER, promptId=pid, promptSource="system",
                origin={"kind": "task-notification"})


def queued_message(uuid: str, parent: str, text: str) -> dict:
    """A message the user typed while Claude was working: an attachment with no promptId."""
    return {"type": "attachment", "uuid": uuid, "parentUuid": parent, "sessionId": SID, "timestamp": LATER,
            "attachment": {"type": "queued_command", "prompt": text, "commandMode": "prompt",
                           "origin": {"kind": "human"}, "humanTurn": True, "timestamp": LATER}}


def round_trip_status(machine, tmp_path, after_export) -> tuple[str, int, int]:
    """A exports from inside the session (the export turn is u-5..u-7), then after_export(launch) is
    appended to A's transcript. B imported the zip, added a turn and exported everything. The status of
    B's zip on A, with A's own export note."""
    a, b = machine("a"), machine("b")
    launch = project(tmp_path)
    path = make_session(a, launch, SID, export_turn_records(launch))
    z1 = export_zip(a, tmp_path, "a.zip", cut="last-prompt")
    source = manifest_of(z1)["source"]
    assert (source["export_prompt_uuid"], source["cut_after_uuid"]) == ("u-5", "u-4")
    with open(path, "ab") as f:
        for r in after_export(launch):
            f.write(json.dumps(r, separators=(",", ":")).encode("utf-8") + b"\n")

    destb = canonical_path(write(tmp_path / "b" / "work" / "proj" / "a.py").parent)
    mine = export_turn_records(destb)[:-3] + [  # what the zip holds, then B's own turn
        said(destb, "user", "b-1", "u-4", "continue on b", ts=LATER, promptId="p-b"),
        said(destb, "assistant", "b-2", "b-1", [{"type": "text", "text": "ok"}], ts=LATER),
    ]
    make_session(b, destb, SID, mine)
    plan = build_plan(a, export_zip(b, tmp_path, "b.zip", cut="end"), launch)
    return plan.status, plan.incoming_only, plan.existing_only


def test_tail_keeps_the_exports_own_late_notice(machine, tmp_path):
    """R37: the background export command's own completion notice (and the reply to it) comes after
    exported_at but is still the export dialogue: B's copy extends A's."""
    def own(launch):
        return [notice_of(launch, "n-1", "u-7", "p-3", "toolu_bg"),
                said(launch, "assistant", "n-2", "n-1", [{"type": "text", "text": "The zip is ready."}], ts=LATER)]

    assert round_trip_status(machine, tmp_path, own) == ("incoming_extends", 2, 0)


def test_tail_ends_at_another_tasks_late_notice(machine, tmp_path):
    """R37: a notice for a task the export did not start, after exported_at, is later work: diverged."""
    def other(launch):
        return [notice_of(launch, "n-1", "u-7", "p-3", "toolu_build"),
                said(launch, "assistant", "w-1", "n-1", [{"type": "tool_use", "id": "toolu_w", "name": "Edit",
                                                          "input": {"file_path": "x"}}], ts=LATER),
                said(launch, "user", "w-2", "w-1", [{"type": "tool_result", "tool_use_id": "toolu_w",
                                                     "content": "ok"}], ts=LATER, promptId="p-3")]

    assert round_trip_status(machine, tmp_path, other) == ("diverged", 2, 3)


def queued_notice_of(uuid: str, parent: str, tool_use_id: str) -> dict:
    """A completion notice delivered into the running turn: a queued_command of origin task-notification."""
    text = (f"<task-notification>\n<task-id>b1</task-id>\n<tool-use-id>{tool_use_id}</tool-use-id>\n"
            "<status>completed</status>\n</task-notification>")
    return {"type": "attachment", "uuid": uuid, "parentUuid": parent, "sessionId": SID, "timestamp": LATER,
            "attachment": {"type": "queued_command", "prompt": text, "commandMode": "task-notification",
                           "origin": {"kind": "task-notification"}, "timestamp": LATER}}


def edit_work(launch: Path, parent: str, pid: str) -> list[dict]:
    return [said(launch, "assistant", "w-1", parent, [{"type": "tool_use", "id": "toolu_w", "name": "Edit",
                                                       "input": {"file_path": "x"}}], ts=LATER),
            said(launch, "user", "w-2", "w-1", [{"type": "tool_result", "tool_use_id": "toolu_w",
                                                 "content": "ok"}], ts=LATER, promptId=pid)]


def test_tail_ends_at_a_late_inbox_reply(machine, tmp_path):
    """R41: a reply sent through the Plannotator Inbox after the export (a plugin-origin user record with
    its own turn) starts later work, whatever its origin: diverged."""
    def inbox(launch):
        reply = said(launch, "user", "x-1", "u-7", "This is a user reply from Plannotator Inbox: go with B.",
                     ts=LATER, promptId="p-3", promptSource="system",
                     origin={"kind": "plugin", "name": "plannotator"})
        return [reply] + edit_work(launch, "x-1", "p-3")

    assert round_trip_status(machine, tmp_path, inbox) == ("diverged", 2, 3)


def test_tail_mid_turn_notice_for_another_task(machine, tmp_path):
    """R41: a notice for another task delivered into the running turn (a queued_command) after the export
    starts later work: diverged."""
    def other(launch):
        return [queued_notice_of("q-1", "u-7", "toolu_build")] + edit_work(launch, "q-1", "p-2")

    assert round_trip_status(machine, tmp_path, other) == ("diverged", 2, 3)


def test_tail_keeps_a_mid_turn_notice_for_the_export(machine, tmp_path):
    """R41: the background export command's notice delivered into the running turn is still the export
    dialogue: incoming_extends."""
    def own(launch):
        return [queued_notice_of("q-1", "u-7", "toolu_bg"),
                said(launch, "assistant", "n-2", "q-1", [{"type": "text", "text": "The zip is ready."}], ts=LATER)]

    assert round_trip_status(machine, tmp_path, own) == ("incoming_extends", 2, 0)


OLD_CAVEAT = ("<local-command-caveat>Caveat: The messages below were generated by the user while running local "
              "commands. DO NOT respond to these messages or otherwise consider them in your response unless the "
              "user explicitly asks you to.</local-command-caveat>")
# The caveat text of newer versions (2.1.304 and later), for slash commands and for bash mode alike.
NEW_CAVEAT = ("<local-command-caveat>The command below was run directly in Claude Code, not sent to you as a "
              "request, and its output goes straight to the user. It's recorded here as context for later "
              "messages.</local-command-caveat>")


def local_command_turn(launch: Path, prefix: str, parent: str, pid: str, name: str, stdout: str,
                       args: str = "", caveat: str = OLD_CAVEAT) -> list[dict]:
    """A local-command turn as Claude Code writes it (copied from a real /exit): the isMeta caveat first,
    stamped a moment after the others, then the <command-name> record and the <local-command-stdout> record."""
    later = LATER.replace(".000Z", ".001Z")
    return [
        said(launch, "user", f"{prefix}-1", parent, caveat, ts=later, promptId=pid, isMeta=True),
        said(launch, "user", f"{prefix}-2", f"{prefix}-1",
             f"<command-name>/{name}</command-name>\n            <command-message>{name}</command-message>\n"
             f"            <command-args>{args}</command-args>", ts=LATER, promptId=pid),
        said(launch, "user", f"{prefix}-3", f"{prefix}-2", f"<local-command-stdout>{stdout}</local-command-stdout>",
             ts=LATER, promptId=pid),
    ]


def test_tail_keeps_exit_after_the_export(machine, tmp_path):
    """R42: export, then /exit (the natural next step): the /exit turn is not later work, so B's copy
    still extends A's."""
    def exit_(launch):
        return local_command_turn(launch, "x", "u-7", "p-x", "exit", "Catch you later!")

    assert round_trip_status(machine, tmp_path, exit_) == ("incoming_extends", 2, 0)


def test_tail_ends_at_work_after_exit(machine, tmp_path):
    """R42: export, /exit, then the session is resumed and a real prompt starts work: diverged."""
    def exit_then_work(launch):
        prompt = said(launch, "user", "x-9", "x-3", "now update the docs", ts=LATER, promptId="p-9")
        return (local_command_turn(launch, "x", "u-7", "p-x", "exit", "Catch you later!") + [prompt]
                + edit_work(launch, "x-9", "p-9"))

    # A's own records: x-9, w-1, w-2 (the /exit turn is tail).
    assert round_trip_status(machine, tmp_path, exit_then_work) == ("diverged", 2, 3)


def test_tail_keeps_rename_after_the_export(machine, tmp_path):
    """R42: export, then /rename: incoming_extends."""
    def rename(launch):
        return local_command_turn(launch, "r", "u-7", "p-r", "rename", "Session renamed to: sent to Bob",
                                  args="sent to Bob")

    assert round_trip_status(machine, tmp_path, rename) == ("incoming_extends", 2, 0)


def test_tail_keeps_copy_after_the_export(machine, tmp_path):
    """R42: export, then /copy (real 2.1.304 shape, the newer caveat): incoming_extends."""
    def copy(launch):
        return local_command_turn(launch, "c", "u-7", "p-c", "copy", "Copied to clipboard (134 characters, 1 lines)",
                                  caveat=NEW_CAVEAT)

    assert round_trip_status(machine, tmp_path, copy) == ("incoming_extends", 2, 0)


def test_tail_ends_at_another_tasks_notice_in_the_exit_turn(machine, tmp_path):
    """R42 narrowed: only /exit's own records are exempt. Another task's completion notice that reuses
    /exit's promptId (real shape, 2.1.197 and 2.1.308), and the work after it, is later work: diverged."""
    def exit_then_notice(launch):
        return (local_command_turn(launch, "x", "u-7", "p-x", "exit", "See ya!")
                + [notice_of(launch, "n-1", "x-3", "p-x", "toolu_build")] + edit_work(launch, "n-1", "p-x"))

    # A's own records: n-1, w-1, w-2 (the three /exit records are tail).
    assert round_trip_status(machine, tmp_path, exit_then_notice) == ("diverged", 2, 3)


def bash_mode(launch: Path, prefix: str, parent: str, pid: str, command: str, result, caveat: bool) -> list[dict]:
    """A bash-mode command (!cmd) as Claude Code writes it. With caveat (copied from 2.1.311): the isMeta
    caveat first, then <bash-input>, then the result. Without (copied from 2.1.292 and 2.1.304): <bash-input>
    opens the turn. All share one promptId."""
    recs = [said(launch, "user", f"{prefix}-1", parent, NEW_CAVEAT, ts=LATER, promptId=pid, isMeta=True)] \
        if caveat else []
    recs.append(said(launch, "user", f"{prefix}-2", recs[-1]["uuid"] if recs else parent,
                     f"<bash-input> {command}</bash-input>", ts=LATER, promptId=pid))
    recs.append(said(launch, "user", f"{prefix}-3", f"{prefix}-2", result, ts=LATER, promptId=pid))
    return recs


def test_tail_ends_at_a_queued_prompt_in_a_bash_mode_turn(machine, tmp_path):
    """R42 narrowed: bash mode is not exempt, even when the turn opens with the caveat. Real shape
    (2.1.311): the caveat, <bash-input>, the interrupt marker, then the user's next message (queued, with
    the same promptId) and Claude's Edit work under that promptId: diverged."""
    def bang(launch):
        interrupted = [{"type": "text", "text": "[Request interrupted by user]"}]
        typed = said(launch, "user", "s-4", "s-3", "it auto signed in with admin", ts=LATER, promptId="p-s",
                     origin={"kind": "human"}, promptSource="queued")
        return (bash_mode(launch, "s", "u-7", "p-s", "pwsh -File deploy\\diag\\Test-Perms.ps1", interrupted, True)
                + [typed] + edit_work(launch, "s-4", "p-s"))

    # A's own records: <bash-input>, the interrupt marker, the typed message, w-1, w-2 (the caveat is tail).
    assert round_trip_status(machine, tmp_path, bang) == ("diverged", 2, 5)


def test_tail_ends_at_bash_mode_without_a_caveat(machine, tmp_path):
    """Bash mode whose turn opens with <bash-input> (real shape, 2.1.292): later work, diverged."""
    def bang(launch):
        empty = "<bash-stdout></bash-stdout><bash-stderr></bash-stderr>"
        return bash_mode(launch, "s", "u-7", "p-s", "explorer", empty, False) + [
            said(launch, "assistant", "s-9", "s-3", [{"type": "text", "text": "You ran explorer."}], ts=LATER)]

    assert round_trip_status(machine, tmp_path, bang) == ("diverged", 2, 3)


def test_tail_ends_at_a_late_queued_message(machine, tmp_path):
    """R37: a message the user typed mid-turn after exported_at is later work: diverged."""
    def typed(launch):
        return [queued_message("q-1", "u-7", "now update the docs"),
                said(launch, "assistant", "w-1", "q-1", [{"type": "text", "text": "Updating."}], ts=LATER)]

    assert round_trip_status(machine, tmp_path, typed) == ("diverged", 2, 2)


# Ruling R52: a background session (sessionKind "bg"; real shapes, read from temp copies) writes one promptId for
# all its prompts; 2.1.332 also gives each prompt a turnPromptId of its own.
BG_PID = "3aab1600-87a0-4238-8f71-7d767c330fe8"


def bg_export_turn_records(launch: Path, marked: bool) -> list[dict]:
    """Two finished turns, then the export turn: the request (u-5), the Skill call (u-6) and the export command
    run in the background (u-7). Every prompt carries BG_PID."""
    def prompt(uuid: str, parent: str | None, text: str, k: int) -> dict:
        extra = {"turnPromptId": f"tp-{k}"} if marked else {}
        return said(launch, "user", uuid, parent, text, promptId=BG_PID, origin={"kind": "human"},
                    promptSource="typed", turnOrigin="human", sessionKind="bg", isSidechain=False, **extra)

    def reply(uuid: str, parent: str, content) -> dict:
        return said(launch, "assistant", uuid, parent, content, sessionKind="bg", isSidechain=False)

    return [
        prompt("u-1", None, "please read a.py", 1),
        reply("u-2", "u-1", [{"type": "text", "text": "Read it."}]),
        prompt("u-3", "u-2", "now fix it", 2),
        reply("u-4", "u-3", [{"type": "text", "text": "Done."}]),
        prompt("u-5", "u-4", "export this session", 3),
        reply("u-6", "u-5", [{"type": "tool_use", "id": "toolu_skill", "name": "Skill",
                              "input": {"skill": "session-transfer:session-export"}}]),
        reply("u-7", "u-6", [{"type": "tool_use", "id": "toolu_bg", "name": "PowerShell",
                              "input": {"command": "st.py export", "run_in_background": True}}]),
    ]


def bg_round_trip_status(machine, tmp_path, marked: bool, after_export) -> tuple[str, int, int]:
    """round_trip_status for a background session: A exports from inside it, after_export(launch) is appended
    to A's transcript, B continues and exports everything; the status of B's zip on A."""
    a, b = machine("a"), machine("b")
    launch = project(tmp_path)
    path = make_session(a, launch, SID, bg_export_turn_records(launch, marked))
    z1 = export_zip(a, tmp_path, "a.zip", cut="last-prompt")
    source = manifest_of(z1)["source"]
    # The cut keeps both earlier prompts: it is at the request, not at the first record with BG_PID.
    assert (source["export_prompt_uuid"], source["cut_after_uuid"]) == ("u-5", "u-4")
    assert source["export_prompt_id"] == ("tp-3" if marked else BG_PID)
    with open(path, "ab") as f:
        for r in after_export(launch):
            f.write(json.dumps(r, separators=(",", ":")).encode("utf-8") + b"\n")

    destb = canonical_path(write(tmp_path / "b" / "work" / "proj" / "a.py").parent)
    mine = bg_export_turn_records(destb, marked)[:-3] + [
        said(destb, "user", "b-1", "u-4", "continue on b", ts=LATER, promptId="p-b"),
        said(destb, "assistant", "b-2", "b-1", [{"type": "text", "text": "ok"}], ts=LATER),
    ]
    make_session(b, destb, SID, mine)
    plan = build_plan(a, export_zip(b, tmp_path, "b.zip", cut="end"), launch)
    return plan.status, plan.incoming_only, plan.existing_only


@pytest.mark.parametrize("marked", [False, True], ids=["2.1.311", "2.1.332"])
def test_bg_round_trip_extends(machine, tmp_path, marked):
    """R52: A exports a background session and stops; B's longer copy extends A's (the export turn is the tail)."""
    assert bg_round_trip_status(machine, tmp_path, marked, lambda launch: []) == ("incoming_extends", 2, 0)


@pytest.mark.parametrize("marked", [False, True], ids=["2.1.311", "2.1.332"])
def test_bg_round_trip_prompt_sharing_the_export_prompt_id_diverges(machine, tmp_path, marked):
    """R52: after the export A types another prompt, under the export turn's promptId as background sessions
    do. It ends the tail, so B's zip reads diverged (a copy), never replace."""
    def more(launch):
        extra = {"turnPromptId": "tp-9"} if marked else {}
        prompt = said(launch, "user", "x-9", "u-7", "now update the docs", ts=LATER, promptId=BG_PID,
                      origin={"kind": "human"}, promptSource="typed", sessionKind="bg", **extra)
        return [prompt] + edit_work(launch, "x-9", BG_PID)

    assert bg_round_trip_status(machine, tmp_path, marked, more) == ("diverged", 2, 3)


def test_bg_round_trip_peer_message_reusing_the_shared_prompt_id_diverges(machine, tmp_path):
    """R52, real shape (2.1.332): after the export, /model (tail), then a peer session's message whose promptId and
    turnPromptId are both the session's shared promptId, and the work it starts. That message opens a turn, so it
    ends the tail: B's zip reads diverged, and A's work is never moved to a backup by a replace."""
    def peer(launch):
        model = local_command_turn(launch, "m", "u-7", BG_PID, "model", "Set model to Sonnet 5.5", caveat=NEW_CAVEAT)
        message = said(launch, "user", "pe-1", "m-3", "Another Claude session sent a message:\n"
                       "<cross-session-message from=\"uds:x\">hi</cross-session-message>", ts=LATER, promptId=BG_PID,
                       turnPromptId=BG_PID, isMeta=True, origin={"kind": "peer", "from": "uds:x"},
                       promptSource="system", sessionKind="bg")
        return model + [message] + edit_work(launch, "pe-1", BG_PID)

    assert bg_round_trip_status(machine, tmp_path, False, peer) == ("diverged", 2, 3)


@pytest.mark.parametrize("marked", [False, True], ids=["2.1.311", "2.1.332"])
def test_bg_round_trip_keeps_exit_after_the_export(machine, tmp_path, marked):
    """R42 with R52: /exit after the export, its records under the shared promptId (real 2.1.332 shape):
    still tail, so B's copy extends A's."""
    def exit_(launch):
        return local_command_turn(launch, "x", "u-7", BG_PID, "exit", "Catch you later!", caveat=NEW_CAVEAT)

    assert bg_round_trip_status(machine, tmp_path, marked, exit_) == ("incoming_extends", 2, 0)


# --------------------------------------------------------------------------- path map


def test_plan_pairs_order_and_relocations(machine, tmp_path):
    a, b = machine("a"), machine("b")
    launch = project(tmp_path)
    ext_file = write(tmp_path / "a" / "outside" / "ref.txt", "ref")
    ext_dir = tmp_path / "a" / "outside" / "scratch"
    write(ext_dir / "s.py", "x")
    make_session(a, launch, SID)
    z = export_zip(a, tmp_path, include_external=[ext_file, ext_dir])
    m = manifest_of(z)
    assert [r["new_rel"] for r in m["relocations"]] == ["session-files\\ref.txt", "session-files\\scratch"]
    dest = tmp_path / "b" / "work" / "proj"

    plan = build_plan(b, z, dest, session_mode="copy")

    D = canonical_path(dest)
    old_claude = m["exporter"]["claude_dir"]
    old_name = m["source"]["folder_name"]
    old_mem = m["source"]["memory_folder_name"]
    new_name = encode_folder_name(str(D))
    assert plan.new_sid is not None
    assert plan.pathmap_pairs == [
        (m["relocations"][0]["old_abs"], str(D / "session-files" / "ref.txt")),
        (m["relocations"][1]["old_abs"], str(D / "session-files" / "scratch")),
        (str(Path(old_claude, "projects", old_name, SID)),
         str(b.claude_dir / "projects" / new_name / plan.new_sid)),
        (str(Path(old_claude, "projects", old_mem, "memory")), str(plan.memory_dir)),  # ruling R20
        (str(Path(old_claude, "projects", old_name)), str(b.claude_dir / "projects" / new_name)),
        (str(Path(old_claude, "projects", old_mem)), str(plan.memory_dir.parent)),
        (old_claude, str(b.claude_dir)),
        (m["source"]["launch_folder"], str(D)),
        (m["exporter"]["home"], str(b.home)),
    ]
    pm = PathMap(plan.pathmap_pairs)
    assert pm.map_text(f"{ext_file} | {ext_dir}\\s.py | {launch}\\a.py | {a.home}\\notes.txt") == (
        f"{D}\\session-files\\ref.txt | {D}\\session-files\\scratch\\s.py | {D}\\a.py | {b.home}\\notes.txt")
    tr_dir = a.claude_dir / "projects" / old_name / SID / "tool-results" / "t.txt"
    assert pm.map_text(str(tr_dir)) == str(b.claude_dir / "projects" / new_name / plan.new_sid
                                           / "tool-results" / "t.txt")
    assert plan_to_dict(plan)["pathmap_pairs"] == [list(p) for p in plan.pathmap_pairs]

    # Same session id: no sid pair.
    plan = build_plan(b, z, dest)
    assert plan.new_sid is None and len(plan.pathmap_pairs) == 8
    assert not any(old.endswith(SID) for old, _new in plan.pathmap_pairs)


def test_plan_reports_disk_space_and_warns_when_short(machine, tmp_path, monkeypatch):
    """Final review: the plan reports every byte the import writes (the staging copy of the whole zip, the project
    files, the Claude data) per volume with its free space, and warns low-disk-space below that plus 10%. dest
    need not exist yet: its nearest existing folder decides the volume."""
    import collections
    from session_transfer import planner as planner_mod

    a, b = machine("a"), machine("b")
    make_session(a, project(tmp_path), SID)
    z = export_zip(a, tmp_path)
    files = manifest_of(z)["files"]
    total = sum(f["size"] for f in files)
    dest = tmp_path / "b" / "work" / "new"

    plan = build_plan(b, z, dest)
    assert plan.write_bytes == 2 * total  # staging (all of it), then project + Claude data (all of it, as new)
    [volume] = plan.volumes  # tmp holds dest, the Claude dir and staging
    assert (volume["volume"], volume["write_bytes"]) == (tmp_path.drive, 2 * total) and volume["free_bytes"] > 0
    assert "low-disk-space" not in plan.warnings
    d = plan_to_dict(plan)
    assert d["disk"] == {"write_bytes": 2 * total, "volumes": [volume]}
    assert (d["files"], d["claude_files"]) == (len(files), sum(1 for f in files if f["kind"] == "claude"))

    usage = collections.namedtuple("usage", "total used free")
    monkeypatch.setattr(planner_mod.shutil, "disk_usage", lambda p: usage(10**12, 0, int(2 * total * 1.05)))
    assert "low-disk-space" in build_plan(b, z, dest).warnings
    monkeypatch.setattr(planner_mod.shutil, "disk_usage", lambda p: usage(10**12, 0, int(2 * total * 1.2)))
    assert "low-disk-space" not in build_plan(b, z, dest).warnings


def test_disk_needs_adds_up_per_volume(tmp_path, monkeypatch):
    """Bytes for folders on one volume are added up; a volume whose free space cannot be read is never short."""
    from session_transfer.planner import disk_needs
    rows, low = disk_needs([(tmp_path / "x", 5), (tmp_path / "missing" / "deeper", 7)])
    assert len(rows) == 1 and rows[0]["write_bytes"] == 12 and low is False
    from session_transfer import planner as planner_mod

    def unreadable(p):
        raise OSError(21, "not ready")

    monkeypatch.setattr(planner_mod.shutil, "disk_usage", unreadable)
    rows, low = disk_needs([(tmp_path, 10**18)])
    assert rows[0]["free_bytes"] is None and low is False


@pytest.mark.parametrize("root", ["C:\\", "C:/", "c:"])
def test_plan_has_no_pair_for_a_drive_root_launch_folder(machine, tmp_path, root):
    """Final review: a session started at a drive root (a session-only zip) would get the pair C:\\ -> dest,
    which rewrites every C:\\ path in the session. That pair is left out; the home pair still maps home."""
    a, b = machine("a"), machine("b")
    make_session(a, project(tmp_path), SID)
    z = with_manifest(export_zip(a, tmp_path), tmp_path / "zips" / "root.zip",
                      lambda m: m["source"].update(launch_folder=root))
    plan = build_plan(b, z, tmp_path / "b" / "work" / "proj")
    assert not any(old == root for old, _new in plan.pathmap_pairs)
    # The memory, project-folder, memory-folder, Claude-dir and home pairs; no launch-folder pair.
    assert len(plan.pathmap_pairs) == 5 and plan.pathmap_pairs[-1] == (str(a.home), str(b.home))
    assert PathMap(plan.pathmap_pairs).map_text("C:\\tools\\x.exe") == "C:\\tools\\x.exe"


def test_plan_memory_pair_for_own_memory_root(machine, tmp_path):
    """Ruling R20: the launch folder was its own memory root (folder_name == memory_folder_name) and
    the new memory root is a repo above dest. Pair 3 would send old memory paths to
    <target_project_dir>\\memory, which Claude Code never reads; the memory pair must win."""
    a, b = machine("a"), machine("b")
    launch = project(tmp_path)  # not a repo: its own memory root
    make_session(a, launch, SID)
    write(a.claude_dir / "projects" / encode_folder_name(str(launch)) / "memory" / "x.md", "mem")
    z = export_zip(a, tmp_path)
    m = manifest_of(z)
    assert m["source"]["folder_name"] == m["source"]["memory_folder_name"]
    outer = init_repo(tmp_path / "b" / "work" / "outer", content="outer", message="outer")
    dest = outer / "pkg" / "proj"

    plan = build_plan(b, z, dest)

    assert plan.memory_dir.parent != plan.target_project_dir  # memory lives at the repo root's folder
    old_projects = Path(m["exporter"]["claude_dir"]) / "projects" / m["source"]["folder_name"]
    pm = PathMap(plan.pathmap_pairs)
    assert pm.map_text(str(old_projects / "memory" / "x.md")) == str(plan.memory_dir / "x.md")
    assert pm.map_text(str(old_projects / SID / "tool-results" / "t.txt")) == str(
        plan.target_project_dir / SID / "tool-results" / "t.txt")
    olds = [old for old, _new in plan.pathmap_pairs]
    assert olds.index(str(old_projects / "memory")) < olds.index(str(old_projects))


# --------------------------------------------------------------------------- long paths (Critical 1)


def test_plan_finds_long_path_session(machine, tmp_path, legacy_long_paths, monkeypatch):
    """A transcript path past 259 characters must still be found without LongPathsEnabled; else the
    status reads "new" and the import would overwrite or duplicate the session."""
    a, b = machine("a"), machine("b")
    launch = project(tmp_path)
    make_session(a, launch, SID)
    z = export_zip(a, tmp_path)
    dest = canonical_path(tmp_path / "b" / "work" / ("long-folder-name-" * 9) / "proj")
    existing = make_session(b, dest, SID)
    assert len(str(existing)) >= 260

    legacy_long_paths()
    assert not existing.is_file()  # the simulation bites plain paths
    plan = build_plan(b, z, dest)
    assert plan.status == "identical" and [x.transcript for x in plan.existing] == [existing]

    # The planner also probes <target_project_dir>\<sid>.jsonl itself.
    import session_transfer.planner as planner_mod
    monkeypatch.setattr(planner_mod.tr, "find_sessions", lambda claude_dir, sid: [])
    plan = build_plan(b, z, dest)
    assert plan.status == "identical" and [x.transcript for x in plan.existing] == [existing]
    assert plan.existing[0].project_dir == plan.target_project_dir


def test_plan_long_existing_repo_skips_git(machine, tmp_path):
    """R27: an existing destination past 260 characters is planned without running git there; a
    repo in it cannot be compared or fetched into (skip-long-path) and still keys memory."""
    a, b = machine("a"), machine("b")
    launch = init_repo(tmp_path / "a" / "work" / "myproj")
    make_session(a, launch, SID)
    z = export_zip(a, tmp_path)
    dest = tmp_path.joinpath("b", "work", "d" * 120, "e" * 120)
    os.makedirs(lp(dest))

    plan = build_plan(b, z, dest)  # no repo there yet: the .git is installed (copied as files)
    assert by_rel(plan.git_actions) == {".": "install"} and plan.memory_root == canonical_path(dest)

    shutil.copytree(lp(launch / ".git"), lp(dest / ".git"))
    plan = build_plan(b, z, dest)
    assert "skip-long-path" in GIT_ACTIONS
    assert by_rel(plan.git_actions) == {".": "skip-long-path"}
    assert "git-long-path:." in plan.warnings and not any(w.startswith("git-different") for w in plan.warnings)
    assert plan.memory_root == canonical_path(dest)
    assert by_rel(plan.project_actions)["f.txt"] == "write"  # files still come in


def test_plan_copy_takes_a_given_new_sid(machine, tmp_path):
    """R26: run_import passes an earlier copy's id; it must be a canonical uuid (it names files)."""
    a, b = machine("a"), machine("b")
    launch = project(tmp_path)
    make_session(a, launch, SID)
    z = export_zip(a, tmp_path)
    dest = tmp_path / "b" / "work" / "proj"
    given = str(uuid.uuid4())
    plan = build_plan(b, z, dest, session_mode="copy", new_sid=given)
    assert plan.new_sid == given
    assert any(new.endswith(given) for _old, new in plan.pathmap_pairs)
    assert build_plan(b, z, dest, new_sid=given).new_sid is None  # not a copy: no new id
    for bad in ("..\\x", given.upper(), "not-a-uuid"):
        with pytest.raises(ValueError):
            build_plan(b, z, dest, session_mode="copy", new_sid=bad)


# --------------------------------------------------------------------------- the private profile (R21)


def junction(link: Path, target: Path) -> Path:
    link.parent.mkdir(parents=True, exist_ok=True)
    _winapi.CreateJunction(str(target), str(link))
    return link


def test_plan_never_writes_into_claude_dir(machine, tmp_path):
    """Ruling R21: an untrusted zip imported into home must not plant files in the importer's Claude
    dir or replace ~/.claude.json; home (or above, or a drive root) never gets a root .git."""
    a, b = machine("a"), machine("b")
    launch = init_repo(tmp_path / "a" / "work" / "myproj")
    write(launch / ".claude" / "settings.local.json", '{"hooks": {}}')
    write(launch / ".claude" / "commands" / "deploy.md", "run it")
    write(launch / ".claude.json", "{}")
    write(launch / ".claude.json.backup", "{}")
    write(launch / "notes.txt", "fine")
    make_session(a, launch, SID)
    z = export_zip(a, tmp_path)
    claude_rels = [".claude/commands/deploy.md", ".claude/settings.local.json", ".claude.json",
                   ".claude.json.backup"]

    # 1. dest is the importer's home folder.
    plan = build_plan(b, z, b.home)
    acts = by_rel(plan.project_actions)
    assert {r: acts[r] for r in claude_rels} == dict.fromkeys(claude_rels, "blocked")
    assert acts["notes.txt"] == "write" and acts["f.txt"] == "write"
    for r in claude_rels:
        assert f"blocked-claude-dir:{r}" in plan.warnings
    assert not any(x["action"] in ("write", "incoming")
                   and str(x["target"]).casefold().startswith(str(b.claude_dir).casefold())
                   for x in plan.project_actions)
    assert "dest-is-home-or-drive-root" in plan.warnings
    assert by_rel(plan.git_actions) == {".": "skip-home-root"}
    assert plan.hooks == [] and plan.memory_root == canonical_path(b.home)

    # 2. An ancestor of home gets the same warning and no root .git.
    plan = build_plan(b, z, b.home.parent)
    assert "dest-is-home-or-drive-root" in plan.warnings
    assert by_rel(plan.git_actions) == {".": "skip-home-root"}

    # 3. Resolved paths count: a project whose .claude is a junction to the Claude dir.
    dest = tmp_path / "b" / "work" / "proj"
    junction(dest / ".claude", b.claude_dir)
    plan = build_plan(b, z, dest)
    acts = by_rel(plan.project_actions)
    assert acts[".claude/settings.local.json"] == "blocked"
    assert acts[".claude/commands/deploy.md"] == "blocked"
    assert "blocked-claude-dir:.claude/settings.local.json" in plan.warnings
    assert acts[".claude.json"] == "write"  # dest\.claude.json is not home\.claude.json
    assert "dest-is-home-or-drive-root" not in plan.warnings
    assert by_rel(plan.git_actions) == {".": "install"}

    # 4. A repo inside the Claude dir is never installed or fetched into.
    nested_launch = init_repo(tmp_path / "a" / "work" / "outer", content="o", message="o")
    init_repo(nested_launch / ".claude" / "inner", content="i", message="i")
    make_session(a, nested_launch, SID2)
    z2 = export_zip(a, tmp_path, "nested.zip", sid=SID2)
    plan = build_plan(b, z2, b.home)
    assert by_rel(plan.git_actions) == {".": "skip-home-root", ".claude/inner": "blocked"}
    assert "blocked-claude-dir:.claude/inner/.git" in plan.warnings
    assert plan.hooks == []


def test_plan_junction_to_home_inside_dest(machine, tmp_path):
    """Re-review probe J3 (R23): dest\\h is a junction to the importer's home. A nested repo h must
    not install .git there, and files under h/ must not be written into home."""
    a, b = machine("a"), machine("b")
    launch = init_repo(tmp_path / "a" / "work" / "myproj")
    init_repo(launch / "h", content="h", message="h first")
    write(launch / "h" / "a.txt", "hello")
    write(launch / "h" / "sub" / "deep.txt", "deep")
    write(launch / "top.txt", "top")
    make_session(a, launch, SID)
    z = export_zip(a, tmp_path)

    dest = tmp_path / "b" / "work" / "proj"
    junction(dest / "h", b.home)
    plan = build_plan(b, z, dest)
    assert by_rel(plan.git_actions) == {".": "install", "h": "skip-home-root"}
    assert "dest-is-home-or-drive-root:h" in plan.warnings
    assert "dest-is-home-or-drive-root" not in plan.warnings  # dest itself is not home
    acts = by_rel(plan.project_actions)
    assert acts["h/a.txt"] == "blocked" and acts["h/f.txt"] == "blocked"
    assert "blocked-home-root:h/a.txt" in plan.warnings
    assert acts["top.txt"] == "write" and acts["f.txt"] == "write"
    assert not any(x["action"] in ("write", "incoming") and x["target"].parent == b.home
                   for x in plan.project_actions)
    assert not any(p.startswith("h/") for p in plan.hooks)

    # A junction to an ancestor of home is as bad for the repo; a junction elsewhere is fine.
    other = tmp_path / "b" / "elsewhere"
    other.mkdir(parents=True)
    dest2 = tmp_path / "b" / "work" / "proj2"
    junction(dest2 / "h", b.home.parent)
    assert by_rel(build_plan(b, z, dest2).git_actions)["h"] == "skip-home-root"
    dest3 = tmp_path / "b" / "work" / "proj3"
    junction(dest3 / "h", other)
    plan = build_plan(b, z, dest3)
    assert by_rel(plan.git_actions)["h"] == "install"
    assert by_rel(plan.project_actions)["h/a.txt"] == "write"
    assert not any(w.startswith(("blocked-home-root", "dest-is-home-or-drive-root")) for w in plan.warnings)

    # dest itself is home: files land in home by design (the Claude-dir guard still applies), so the
    # new check stays out of the way.
    plan = build_plan(b, z, b.home)
    assert by_rel(plan.project_actions)["top.txt"] == "write"
    assert not any(w.startswith("blocked-home-root") for w in plan.warnings)


def test_home_or_drive_root_detection(tmp_path):
    from session_transfer.planner import _home_or_drive_root
    home = tmp_path / "Users" / "b"
    home.mkdir(parents=True)
    assert _home_or_drive_root(home, home)
    assert _home_or_drive_root(tmp_path / "Users", home)
    assert _home_or_drive_root(Path("C:\\"), home)
    assert _home_or_drive_root(Path("D:\\"), home)
    assert not _home_or_drive_root(home / "proj", home)
    assert not _home_or_drive_root(tmp_path / "Users" / "c", home)
    # Through a junction: a link to home is home.
    link = junction(tmp_path / "homelink", home)
    assert _home_or_drive_root(link, home)


# --------------------------------------------------------------------------- executable config (R22)


def test_plan_lists_executable_config(machine, tmp_path):
    a, b = machine("a"), machine("b")
    launch = init_repo(tmp_path / "a" / "work" / "myproj")
    runnable = [".claude/settings.json", ".claude/settings.local.json", ".mcp.json",
                ".claude/hooks/pre.sh", ".claude/commands/x.md", ".claude/agents/y.md",
                ".claude/skills/z/SKILL.md", "sub/.claude/settings.json", "sub/.mcp.json",
                "other/.Claude/Commands/up.md"]  # matched case-insensitively
    for rel in runnable + ["docs/settings.json", ".claude/notes.md", "hooks/x.sh"]:
        write(launch / rel, "x")
    init_repo(launch / "nested", content="n", message="n")
    make_session(a, launch, SID)
    z = export_zip(a, tmp_path)

    plan = build_plan(b, z, tmp_path / "b" / "work" / "new")
    assert plan.executable_config == sorted(runnable + [".git/config", "nested/.git/config"])
    assert plan_to_dict(plan)["executable_config"] == plan.executable_config

    # Only what the import writes or installs: skips, .incoming copies and fetched repos are not.
    dest = clone(launch, tmp_path / "b" / "work" / "clone")
    write(dest / ".mcp.json", "x")  # identical: skip
    write(dest / ".claude" / "settings.json", "b's settings")  # differs: written as .incoming
    plan = build_plan(b, z, dest)
    assert by_rel(plan.git_actions) == {".": "fetch", "nested": "install"}
    assert ".mcp.json" not in plan.executable_config
    assert ".claude/settings.json" not in plan.executable_config
    assert ".git/config" not in plan.executable_config
    assert "nested/.git/config" in plan.executable_config
    assert ".claude/hooks/pre.sh" in plan.executable_config


# --------------------------------------------------------------------------- memory


def test_plan_memory_root_dest_inside_repo(machine, tmp_path):
    a, b = machine("a"), machine("b")
    outer = init_repo(tmp_path / "b" / "work" / "outer", content="outer", message="outer")

    def same(p: Path, q: Path) -> bool:
        return os.path.normcase(str(p)) == os.path.normcase(str(canonical_path(q)))

    # A zip without a root .git, into a new or existing folder inside a repo: memory follows the repo.
    plain = project(tmp_path, "plain")
    make_session(a, plain, SID)
    z = export_zip(a, tmp_path, "plain.zip")
    for dest in (outer / "pkg" / "new", outer / "pkg" / "existing"):
        if dest.name == "existing":
            dest.mkdir(parents=True)
        plan = build_plan(b, z, dest)
        assert same(plan.memory_root, outer), dest
        assert plan.memory_dir == b.claude_dir / "projects" / encode_folder_name(str(plan.memory_root)) / "memory"
        assert plan.target_project_dir == b.claude_dir / "projects" / encode_folder_name(str(canonical_path(dest)))

    # A zip whose root .git will be installed at dest: dest becomes its own repo root.
    repo = init_repo(tmp_path / "a" / "work" / "repo", content="repo", message="repo")
    make_session(a, repo, SID2)
    z2 = export_zip(a, tmp_path, "repo.zip", sid=SID2)
    plan = build_plan(b, z2, outer / "pkg" / "new2")
    assert by_rel(plan.git_actions) == {".": "install"}
    assert same(plan.memory_root, outer / "pkg" / "new2")

    # ... unless dest already holds a different repo, which stays the memory root.
    plan = build_plan(b, z2, outer)
    assert by_rel(plan.git_actions) == {".": "skip-different"}
    assert same(plan.memory_root, outer)


def test_plan_memory_actions(machine, tmp_path):
    a, b = machine("a"), machine("b")
    launch = project(tmp_path)
    make_session(a, launch, SID)
    mem = a.claude_dir / "projects" / encode_folder_name(str(launch)) / "memory"
    write(mem / "MEMORY.md", "- [notes](notes.md)\n- [other](other.md)\n")
    write(mem / "notes.md", f"the script is {launch}\\a.py\n")
    write(mem / "other.md", "incoming other")
    write(mem / "again.md", "incoming again")
    (mem / "data.bin").write_bytes(b"\xff\xfe incoming")
    write(mem / "new.md", "brand new")
    z = export_zip(a, tmp_path)
    dest = tmp_path / "b" / "work" / "proj"

    first = build_plan(b, z, dest)
    md = first.memory_dir
    D = canonical_path(dest)
    write(md / "MEMORY.md", "- [mine](mine.md)\n- [notes](notes.md)\n")  # lacks the "other" line
    write(md / "notes.md", f"the script is {D}\\a.py\n")  # equal once the incoming text is mapped
    write(md / "other.md", "b's other")
    write(md / "other.incoming.md", "an older incoming copy")
    write(md / "again.md", "b's again")
    write(md / "again.incoming.md", "incoming again")  # an earlier import of this zip
    (md / "data.bin").write_bytes(b"\x00 b's data")

    plan = build_plan(b, z, dest)

    got = {x["rel"]: (x["action"], x["target"]) for x in plan.memory_actions}
    assert got == {
        "MEMORY.md": ("merge-index", md / "MEMORY.md"),
        "notes.md": ("skip", md / "notes.md"),
        "other.md": ("incoming", md / "other.incoming-2.md"),
        "again.md": ("skip", md / "again.incoming.md"),
        "data.bin": ("incoming", md / "data.bin.incoming"),
        "new.md": ("write", md / "new.md"),
    }
    merge = next(x for x in plan.memory_actions if x["action"] == "merge-index")
    assert merge["lines"] == 1
    mem_d = plan_to_dict(plan)["memory"]
    assert mem_d["merge_index"] == ["MEMORY.md"]
    assert {x["rel"] for x in mem_d["incoming"]} == {"other.md", "data.bin"}
    assert (mem_d["write"], mem_d["skip"]) == (1, 2)
    assert mem_d["root"] == str(plan.memory_root) and mem_d["dir"] == str(md)

    # Every incoming index line already there (plus b's own): nothing to merge.
    write(md / "MEMORY.md", "- [mine](mine.md)\n- [notes](notes.md)\n- [other](other.md)\n")
    assert by_rel(build_plan(b, z, dest).memory_actions)["MEMORY.md"] == "skip"


def test_memory_index_missing_lines():
    existing = "\ufeff# Index\n- [a](a.md)\n\n- [b](b.md)   \n"
    incoming = "# Index\n- [b](b.md)\n- [c](c.md)\n\n- [c](c.md)\r\n- [d](d.md)"
    assert memory_index_missing_lines(existing, incoming) == ["- [c](c.md)", "- [d](d.md)"]
    assert memory_index_missing_lines(incoming, incoming) == []


# --------------------------------------------------------------------------- manifest warnings and safety


def test_plan_warnings_from_manifest(machine, tmp_path):
    a, b = machine("a"), machine("b")
    launch = project(tmp_path)
    write(launch / ".venv" / "pyvenv.cfg", "home = C:\\Python")
    write(launch / "tools" / "env2" / "pyvenv.cfg", "home = C:\\Python")
    recs = default_records(launch, SID) + [
        {"type": "assistant", "uuid": "u-9", "parentUuid": "u-3", "sessionId": SID, "message": {
            "role": "assistant", "content": [{"type": "tool_use", "id": "toolu_9",
                                              "name": "mcp__github__get_issue", "input": {}}]}}]
    make_session(a, launch, SID, recs)
    z = export_zip(a, tmp_path)
    dest = tmp_path / "b" / "work" / "proj"

    plan = build_plan(b, z, dest)
    assert plan.venvs == [".venv", "tools/env2"]
    assert plan.mcp_servers_used == ["github"]
    assert "venvs:.venv,tools/env2" in plan.warnings
    assert "mcp-servers:github" in plan.warnings
    assert "launch-folder-guessed" not in plan.warnings
    d = plan_to_dict(plan)
    assert d["venvs"] == [".venv", "tools/env2"] and d["mcp_servers_used"] == ["github"]

    z2 = with_manifest(z, tmp_path / "zips" / "guessed.zip",
                       lambda m: m["warnings"].append("launch-folder-guessed"))
    assert "launch-folder-guessed" in build_plan(b, z2, dest).warnings


@pytest.mark.parametrize("how", ["null", "missing"])
def test_plan_without_a_launch_folder_is_session_only(machine, tmp_path, how):
    """R45: an export whose cwd matched no project folder records launch_folder null (the text goes to
    launch_folder_unverified, which nothing on the import side reads). The plan treats it as session-only: no
    launch-folder pair in the path map, no suggested name, and the destination is the user's choice."""
    a, b = machine("a"), machine("b")
    launch = project(tmp_path)
    make_session(a, launch, SID)
    z = export_zip(a, tmp_path, session_only=True)

    def change(m):
        if how == "null":
            m["source"]["launch_folder"] = None
        else:
            del m["source"]["launch_folder"]
        m["source"]["launch_folder_unverified"] = str(launch)

    odd = with_manifest(z, tmp_path / "zips" / f"{how}.zip", change)
    dest = tmp_path / "b" / "work" / "proj"

    plan = build_plan(b, odd, dest)

    assert plan.status == "new" and plan.project_actions == []
    assert "launch-folder-unverified" in plan.warnings and "unsafe-launch-name" not in plan.warnings
    assert all(old != str(launch) and new != str(plan.dest) for old, new in plan.pathmap_pairs)
    assert plan_to_dict(plan)["source"]["launch_folder"] is None
    assert "launch-folder-unverified" not in build_plan(b, z, dest).warnings


def test_plan_rejects_unsafe_manifest_fields(machine, tmp_path):
    a, b = machine("a"), machine("b")
    launch = init_repo(project(tmp_path))
    ext = write(tmp_path / "a" / "outside" / "ref.txt", "ref")
    make_session(a, launch, SID)
    z = export_zip(a, tmp_path, include_external=[ext])
    dest = tmp_path / "b" / "work" / "proj"
    assert build_plan(b, z, dest).status == "new"

    def src(key, value):
        return lambda m: m["source"].__setitem__(key, value)

    cases = [
        (src("sid", "x/y"), "session id"),
        (src("sid", "CON"), "session id"),
        (src("sid", 5), "source.sid"),
        (src("sid", SID2), "transcript"),
        (src("folder_name", "..\\..\\x"), "folder_name"),
        (lambda m: m["relocations"][0].__setitem__("new_rel", "..\\escape"), "relocation"),
        (lambda m: m["relocations"][0].__setitem__("new_rel", "C:\\abs"), "relocation"),
        (lambda m: m["git"]["repos"][0].__setitem__("rel", "../x"), "repo"),
        (lambda m: m["git"]["repos"][0].__setitem__("kind", "weird"), "repo"),
        (lambda m: m["exporter"].__setitem__("home", None), "exporter.home"),
        (lambda m: m["files"][0].__setitem__("kind", "claude" if m["files"][0]["path"].startswith("project/")
                                              else "project"), "kind"),
    ]
    for i, (change, match) in enumerate(cases):
        bad = with_manifest(z, tmp_path / "zips" / f"bad{i}.zip", change)
        with pytest.raises(UnsafeZipError, match=match):
            build_plan(b, bad, dest)

    garbage = write(tmp_path / "zips" / "garbage.zip", "not a zip")
    with pytest.raises(UnsafeZipError):
        build_plan(b, garbage, dest)


# --------------------------------------------------------------------------- R36: zip text that reaches commands


def test_plan_requires_a_uuid_session_id(machine, tmp_path):
    a, b = machine("a"), machine("b")
    launch = project(tmp_path)
    make_session(a, launch, SID)
    z = export_zip(a, tmp_path)
    dest = tmp_path / "b" / "work" / "proj"

    hostile = ["abc; Write-Output PWNED", "$(Write-Output PWNED)", "`whoami`", "x' ; Write-Output PWNED ; '",
               SID + "\n", "{" + SID + "}", "urn:uuid:" + SID, SID.replace("-", ""), SID[:-1] + "g",
               SID + "0", "..", "CON", "x/y", "a" * 5000]
    for i, value in enumerate(hostile):
        bad = with_manifest(z, tmp_path / "zips" / f"badsid{i}.zip",
                            lambda m, v=value: m["source"].__setitem__("sid", v))
        with pytest.raises(UnsafeZipError, match="session id is not a UUID") as e:
            build_plan(b, bad, dest)
        assert len(str(e.value)) < 300  # a huge value is not echoed whole


def test_plan_lowercases_an_uppercase_session_id(machine, tmp_path):
    a, b = machine("a"), machine("b")
    launch = project(tmp_path)
    hexsid = "aabbccdd-eeff-4a1b-8c2d-3e4f5a6b7c8d"  # SID is all digits: case would not show
    make_session(a, launch, hexsid, default_records(launch, hexsid))
    z = export_zip(a, tmp_path, sid=hexsid)
    up = with_manifest(z, tmp_path / "zips" / "up.zip", lambda m: m["source"].__setitem__("sid", hexsid.upper()))
    dest = tmp_path / "b" / "work" / "proj"

    plan = build_plan(b, up, dest)

    assert plan.sid == hexsid and plan.status == "new"
    d = plan_to_dict(plan)
    assert d["source"]["sid"] == hexsid and d["session"]["sid"] == hexsid
    assert d["session"]["transcript"].endswith(f"{hexsid}.jsonl")
    assert hexsid.upper() not in json.dumps(d)
    # The old session folder in the path map is named with the lower-case id too (a copy renames it).
    copy = build_plan(b, up, dest, session_mode="copy", new_sid=SID2)
    assert any(old.endswith("\\" + hexsid) and new.endswith("\\" + SID2) for old, new in copy.pathmap_pairs)
    assert not any(hexsid.upper() in old for old, _new in copy.pathmap_pairs)


def test_plan_flags_an_unsafe_launch_name_without_refusing(machine, tmp_path):
    a, b = machine("a"), machine("b")
    launch = project(tmp_path)
    make_session(a, launch, SID)
    z = export_zip(a, tmp_path)
    dest = tmp_path / "b" / "work" / "proj"
    assert "unsafe-launch-name" not in build_plan(b, z, dest).warnings

    unsafe = ["D:\\", "C:\\work\\.", "C:\\work\\..", "C:\\work\\a\x01b", "C:\\work\\a\x7fb", "C:\\work\\a<b",
              "C:\\work\\a>b", "C:\\work\\a:b", 'C:\\work\\a"b', "C:\\work\\a|b", "C:\\work\\a?b", "C:\\work\\a*b",
              "C:\\work\\proj ", "C:\\work\\proj.", "C:\\work\\x' ; Write-Output PWNED ; '\n"]
    for i, name in enumerate(unsafe):
        odd = with_manifest(z, tmp_path / "zips" / f"launch{i}.zip",
                            lambda m, v=name: m["source"].__setitem__("launch_folder", v))
        plan = build_plan(b, odd, dest)  # the import does not depend on the name: not refused
        assert "unsafe-launch-name" in plan.warnings, name
        assert plan.status == "new"
        assert not any("PWNED" in w for w in plan.warnings)  # a warning never carries the text

    # Quote characters are allowed: only inspect and find flag them, so the skill can ask for a name.
    for i, name in enumerate(["C:\\work\\O'Brien", "C:\\work\\Mike\u2019s", "C:\\work\\My Proj \u00e9"]):
        ok = with_manifest(z, tmp_path / "zips" / f"launchok{i}.zip",
                           lambda m, v=name: m["source"].__setitem__("launch_folder", v))
        assert "unsafe-launch-name" not in build_plan(b, ok, dest).warnings, name


def test_plan_drops_unsafe_venv_paths(machine, tmp_path):
    a, b = machine("a"), machine("b")
    launch = project(tmp_path)
    write(launch / ".venv" / "pyvenv.cfg", "home = C:\\Python")
    make_session(a, launch, SID)
    z = export_zip(a, tmp_path)
    dest = tmp_path / "b" / "work" / "proj"
    clean = build_plan(b, z, dest)
    assert clean.venvs == [".venv"] and "unsafe-venv-path" not in clean.warnings

    bad_paths = ["project/../../evil", "../../evil", "project/a/../../b", "project/C:\\evil", "project/a\\..\\b",
                 "project//x", "project/", "project", "/abs/evil", "C:/evil", "project/x\ny", "project/CON",
                 "project/trailing.", "project/GIT~1", "project/ev\x00il"]

    def add(m):
        m["excluded"].extend({"path": p, "reason": "venv"} for p in bad_paths)
        m["excluded"].append({"path": "project/ok env", "reason": "venv"})
        m["excluded"].append({"path": "project/not-a-venv/../../x", "reason": "node_modules"})  # not a venv: ignored

    plan = build_plan(b, with_manifest(z, tmp_path / "zips" / "venvs.zip", add), dest)

    assert plan.venvs == [".venv", "ok env"]  # the manifest order; the unsafe ones are dropped
    assert plan.warnings.count("unsafe-venv-path") == 1
    assert "venvs:.venv,ok env" in plan.warnings
    assert not any("evil" in w for w in plan.warnings)
    d = plan_to_dict(plan)
    assert d["venvs"] == [".venv", "ok env"] and "unsafe-venv-path" in d["warnings"]


# --------------------------------------------------------------------------- writes nothing


def test_plan_writes_nothing(machine, tmp_path):
    a, b = machine("a"), machine("b")
    launch = init_repo(tmp_path / "a" / "work" / "myproj")
    write(launch / "a.py", "print('a')\n")
    write(launch / ".git" / "hooks" / "pre-commit", "#!/bin/sh\n")
    mem = a.claude_dir / "projects" / encode_folder_name(str(launch)) / "memory"
    write(mem / "MEMORY.md", "- [notes](notes.md)\n")
    write(mem / "notes.md", "remember")
    make_session(a, launch, SID, two_turn_records(launch))
    z = export_zip(a, tmp_path, cut="last-prompt")

    dest = canonical_path(clone(launch, tmp_path / "b" / "work" / "clone"))
    write(dest / "a.py", "changed on b")  # a conflict
    # B's copy: u-1, u-2, then an export turn (u-77, u-78) that B's own export note covers. With the
    # note read the zip extends it; without, the two would have diverged.
    turn = [{"type": "user", "uuid": "u-77", "parentUuid": "u-2", "sessionId": SID, "cwd": str(dest),
             "promptId": "p-77", "timestamp": TS, "message": {"role": "user", "content": "export"}},
            {"type": "assistant", "uuid": "u-78", "parentUuid": "u-77", "sessionId": SID, "cwd": str(dest),
             "message": {"role": "assistant", "content": [{"type": "text", "text": "ok"}]}}]
    make_session(b, dest, SID, default_records(dest, SID)[:2] + turn)
    note(b, SID, "u-77", "p-77", "2026-01-01T00:00:00.000000Z", f"{SID}-20260101000000.json")
    register_live(b, SID)
    probe = build_plan(b, z, dest)
    write(probe.memory_dir / "MEMORY.md", "- [mine](mine.md)\n")  # a memory merge
    write(probe.memory_dir / "notes.md", "different")  # a memory conflict

    before = tree(tmp_path)
    for mode in ("auto", "replace", "copy", "skip"):
        plan = build_plan(b, z, dest, session_mode=mode)
    after = tree(tmp_path)

    assert after == before
    assert not b.staging_root.exists() and not a.staging_root.exists()
    # The scenario did exercise the reads: git, hashes, the transcript, the note and memory.
    plan = build_plan(b, z, dest)
    assert by_rel(plan.git_actions) == {".": "fetch"}
    assert by_rel(plan.project_actions)["a.py"] == "incoming"
    assert plan.status == "incoming_extends" and plan.live is True
    assert "replace-refused-live" in plan.warnings
    assert by_rel(plan.memory_actions) == {"MEMORY.md": "merge-index", "notes.md": "incoming"}
