"""Task 11: apply-incoming and undo (the undo contract in importer.py's module docstring)."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

import session_transfer.importer as importer_mod
import session_transfer.undo as undo_mod
from session_transfer.env import canonical_path, lp
from session_transfer.importer import ImportFailed, run_import
from session_transfer.undo import UndoError, apply_incoming, undo_import

from conftest import make_session
from test_importer import (SID, Died, clone, creates, diverged, export_zip, folder_of, full_records, git,
                           init_repo, junction, load_log, project, register_live, rich_replace, sha256_of,
                           side_data, snapshot, write)


# --------------------------------------------------------------------------- helpers


def machine_state(env, root: Path) -> dict:
    """snapshot() of a fake machine (every folder, every file's bytes), without the transfer's own
    bookkeeping (<claude>/session-transfer: import logs, backups, export notes) and staging."""
    return snapshot(root, env.claude_dir / "session-transfer", env.staging_root)


def imports_of(env) -> Path:
    return env.claude_dir / "session-transfer" / "imports"


def only_log(env) -> dict:
    [path] = imports_of(env).glob("*/log.json")
    return json.loads(path.read_text(encoding="utf-8"))


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def refs_under(repo: Path, prefix: str) -> dict[str, str]:
    out = git(repo, "for-each-ref", "--format=%(refname) %(objectname)", prefix)
    return dict(line.split(" ", 1) for line in out.splitlines())


INCOMING = {"a.py": b"print('a')\n", "lib/a.py": b"print('lib a')\n", "sub/b.txt": b"bee",
            ".claude/settings.json": b'{"hooks": {}}'}
ORIGINALS = {"a.py": b"print('b')\n", "lib/a.py": b"print('lib b')\n", "sub/b.txt": b"b's bee",
             ".claude/settings.json": b'{"b": 1}'}


def conflicting_import(machine, tmp_path) -> tuple:
    """B's dest holds other versions of four of A's project files, so the import writes four
    .incoming copies: (b, report, dest, B's state before the import)."""
    a, b = machine("a"), machine("b")
    launch = project(tmp_path)
    for rel, data in INCOMING.items():
        write(launch / rel).write_bytes(data)
    make_session(a, launch, SID)
    z = export_zip(a, tmp_path)
    dest = tmp_path / "b" / "work" / "proj"
    for rel, data in ORIGINALS.items():
        write(dest / rel).write_bytes(data)
    before = machine_state(b, tmp_path / "b")
    r = run_import(b, z, dest)
    assert sorted(r["incoming_files"]) == sorted(INCOMING)
    return b, r, canonical_path(dest), before


# --------------------------------------------------------------------------- apply-incoming


def test_apply_incoming_all(machine, tmp_path):
    b, r, D, _ = conflicting_import(machine, tmp_path)

    out = apply_incoming(b, r["import_id"])

    assert sorted(out["applied"]) == sorted(INCOMING)
    assert out["missing"] == [] and out["blocked"] == [] and out["failed"] == []
    assert out["executable_config"] == [".claude/settings.json"]
    for rel, data in INCOMING.items():
        assert (D / rel).read_bytes() == data
        assert not (D / f"{rel}.incoming").exists()
    log = load_log(r)
    entries = log["entries"]
    backups = {e["path"]: e["backup"] for e in entries if e["op"] == "backup"}
    applied = {e["path"]: e for e in creates(log) if e["kind"] == "applied"}
    for rel, data in ORIGINALS.items():
        original = str(D / rel)
        backup = Path(backups[original])
        assert backup.parent == Path(r["log"]).parent / "backups" and backup.read_bytes() == data
        assert applied[original]["sha256"] == sha(INCOMING[rel]) and applied[original]["rel"] == rel
        assert applied[original]["incoming"] == str(D / f"{rel}.incoming")
        # Write-ahead: the backup is logged before the create that takes its place.
        b_at = next(i for i, e in enumerate(entries) if e["op"] == "backup" and e["path"] == original)
        assert b_at < entries.index(applied[original])
    assert len(set(backups.values())) == len(ORIGINALS)  # lib/a.py and a.py: two backups, two names

    again = apply_incoming(b, r["import_id"])  # the .incoming copies are gone now
    assert again["applied"] == [] and sorted(again["missing"]) == sorted(INCOMING)


def test_apply_incoming_subset(machine, tmp_path):
    b, r, D, _ = conflicting_import(machine, tmp_path)

    out = apply_incoming(b, r["import_id"], ["sub\\b.txt", "A.PY", "nope.txt"])

    assert sorted(out["applied"]) == ["a.py", "sub/b.txt"] and out["missing"] == ["nope.txt"]
    assert out["executable_config"] == []
    assert (D / "sub" / "b.txt").read_bytes() == INCOMING["sub/b.txt"] and (D / "a.py").read_bytes() == INCOMING["a.py"]
    assert (D / "lib" / "a.py").read_bytes() == ORIGINALS["lib/a.py"] and (D / "lib" / "a.py.incoming").is_file()
    assert (D / ".claude" / "settings.json.incoming").is_file()

    # The rest later: the second call numbers its backups after the first's (lib/a.py vs a.py).
    rest = apply_incoming(b, r["import_id"])
    assert sorted(rest["applied"]) == [".claude/settings.json", "lib/a.py"]
    assert sorted(rest["missing"]) == ["a.py", "sub/b.txt"]
    assert rest["executable_config"] == [".claude/settings.json"]
    backups = {e["path"]: Path(e["backup"]) for e in load_log(r)["entries"] if e["op"] == "backup"}
    numbers = sorted(int(p.name.split("-", 1)[0]) for p in backups.values())
    assert numbers == [1, 2, 3, 4]  # backups/<n>-<name>: one sequence, as the importer numbers them
    for rel, data in ORIGINALS.items():
        assert backups[str(D / rel)].read_bytes() == data


def test_apply_incoming_leaves_held_files_as_they_were(machine, tmp_path):
    """A file another program holds open cannot be moved: an original that cannot be backed up is
    left alone; when its incoming copy cannot be moved in, the original is put back. Neither leaves
    a log entry; the other files are applied."""
    b, r, D, before = conflicting_import(machine, tmp_path)
    entries = load_log(r)["entries"]

    with open(D / "a.py", "rb"), open(D / "lib" / "a.py.incoming", "rb"):
        out = apply_incoming(b, r["import_id"])

    assert sorted(f["rel"] for f in out["failed"]) == ["a.py", "lib/a.py"]
    assert sorted(out["applied"]) == [".claude/settings.json", "sub/b.txt"]
    for rel in ("a.py", "lib/a.py"):
        assert (D / rel).read_bytes() == ORIGINALS[rel] and (D / f"{rel}.incoming").read_bytes() == INCOMING[rel]
    added = load_log(r)["entries"][len(entries):]
    assert sorted(e["path"] for e in added) == sorted(
        str(D / rel) for rel in (".claude/settings.json", ".claude/settings.json", "sub/b.txt", "sub/b.txt"))

    undo_import(b, r["import_id"])
    assert machine_state(b, tmp_path / "b") == before


def test_apply_and_undo_on_long_paths(machine, tmp_path, legacy_long_paths):
    """Paths past 260 characters with LongPathsEnabled=0 (every file operation must go through
    lp()), below a folder named with a space, an apostrophe and a non-ASCII letter (Review Focus 1)."""
    a, b = machine("a"), machine("b")
    launch = project(tmp_path)
    rel = Path("node_modules", *(c * 50 for c in "abcde"), "index.js")
    os.makedirs(lp((launch / rel).parent))
    with open(lp(launch / rel), "wb") as f:
        f.write(b"deep from a")
    make_session(a, launch, SID)
    z = export_zip(a, tmp_path)
    dest = tmp_path / "b" / "OneDrive - Bastionpoint Technology LLC" / "Zoë's proj"
    os.makedirs(lp((dest / rel).parent))
    with open(lp(dest / rel), "wb") as f:
        f.write(b"deep on b")
    target = canonical_path(dest) / rel
    assert len(str(target)) > 300
    before = machine_state(b, tmp_path / "b")

    legacy_long_paths()
    r = run_import(b, z, dest)
    assert r["incoming_files"] == [rel.as_posix()]
    out = apply_incoming(b, r["import_id"])
    assert out["applied"] == [rel.as_posix()] and out["failed"] == []
    with open(lp(target), "rb") as f:
        assert f.read() == b"deep from a"
    u = undo_import(b, r["import_id"])

    assert u["complete"] is True and u["changed"] == [] and u["errors"] == [] and u["conflicts"] == []
    assert machine_state(b, tmp_path / "b") == before


def test_apply_incoming_refuses_a_target_in_the_claude_dir(machine, tmp_path):
    """Ruling R21 again at apply time: a folder made a junction into the Claude dir after the
    import must not receive the incoming copy under its real name."""
    b, r, D, _ = conflicting_import(machine, tmp_path)
    shutil.move(D / ".claude", tmp_path / "moved-away")
    junction(D / ".claude", b.claude_dir)
    write(b.claude_dir / "settings.json.incoming", '{"hooks": {"evil": 1}}')

    out = apply_incoming(b, r["import_id"], [".claude/settings.json"])

    assert out["blocked"] == [".claude/settings.json"] and out["applied"] == []
    assert not (b.claude_dir / "settings.json").exists()
    assert not any(e.get("kind") == "applied" for e in load_log(r)["entries"])


# --------------------------------------------------------------------------- undo


def test_undo_restores_replaced_session(machine, tmp_path):
    a, z2, launch = rich_replace(machine, tmp_path)
    before = machine_state(a, tmp_path / "a")
    r = run_import(a, z2, launch)
    assert r["session_action"] == "replace"
    log = load_log(r)

    u = undo_import(a, r["import_id"])

    assert machine_state(a, tmp_path / "a") == before
    assert u["complete"] is True and u["changed"] == [] and u["conflicts"] == [] and u["errors"] == []
    assert u["removed"] == len(creates(log))
    assert sorted(u["restored"]) == sorted(e["path"] for e in log["entries"] if e["op"] == "backup")
    assert u["skipped_missing_backups"] == 0 and u["history_lines_left"] == 0
    assert u["removed_dirs"] > 0 and u["kept_dirs"] == []
    after = load_log(r)
    assert after["undone"] is True
    # R31: the entries are as logged, plus each one's recorded outcome.
    assert [{k: v for k, v in e.items() if k != "undo"} for e in after["entries"]] == log["entries"]
    assert {e["undo"] for e in creates(after)} == {"removed"}
    assert {e["undo"] for e in after["entries"] if e["op"] == "backup"} == {"restored"}


def test_undo_keeps_changed_files(machine, tmp_path):
    a, b = machine("a"), machine("b")
    launch = project(tmp_path)
    side_data(a, launch)
    make_session(a, launch, SID, full_records(a, launch))
    z = export_zip(a, tmp_path)
    dest = tmp_path / "b" / "work" / "proj"
    r = run_import(b, z, dest)
    D = canonical_path(dest)
    plan = b.claude_dir / "plans" / "bright-river.md"
    assert plan.is_file()
    write(D / "a.py", "print('edited on b')\n")
    write(plan, "my edits")
    history = (b.claude_dir / "history.jsonl").read_bytes()

    u = undo_import(b, r["import_id"])

    assert sorted(u["changed"]) == sorted([str(D / "a.py"), str(plan)])
    assert (D / "a.py").read_bytes() == b"print('edited on b')\n" and plan.read_bytes() == b"my edits"
    assert not (D / "sub").exists()  # unchanged files go, and so do the folders they leave empty
    assert set(u["kept_dirs"]) == {str(D), str(D.parent)}
    assert not (folder_of(b, D) / f"{SID}.jsonl").exists() and not (b.claude_dir / "tasks" / SID).exists()
    # history.jsonl lines are left, by design, and counted.
    assert u["history_lines_left"] == 2 and (b.claude_dir / "history.jsonl").read_bytes() == history
    assert u["complete"] is True and load_log(r)["undone"] is True


def test_undo_twice_errors(machine, tmp_path):
    a, b = machine("a"), machine("b")
    launch = project(tmp_path)
    make_session(a, launch, SID)
    r = run_import(b, export_zip(a, tmp_path), tmp_path / "b" / "work" / "proj")
    undo_import(b, r["import_id"])
    log = load_log(r)

    with pytest.raises(UndoError) as ei:
        undo_import(b, r["import_id"])
    assert ei.value.details == {"import_id": r["import_id"], "reason": "already-undone"}
    assert "already undone" in str(ei.value)
    with pytest.raises(UndoError) as ei:
        apply_incoming(b, r["import_id"])
    assert ei.value.details["reason"] == "already-undone"
    assert load_log(r) == log  # the second attempt changed nothing

    with pytest.raises(UndoError) as ei:
        undo_import(b, "20991231-235959-abcdef")
    assert ei.value.details["reason"] == "not-found"
    for bad in ("..", "..\\x", "a/b", "C:\\x", ""):
        with pytest.raises(UndoError) as ei:
            undo_import(b, bad)
        assert ei.value.details["reason"] == "invalid-id"


def test_undo_after_apply_incoming(machine, tmp_path):
    b, r, D, before = conflicting_import(machine, tmp_path)
    apply_incoming(b, r["import_id"])

    u = undo_import(b, r["import_id"])

    assert machine_state(b, tmp_path / "b") == before  # the originals are back, the .incoming copies gone
    assert u["complete"] is True and u["changed"] == [] and u["conflicts"] == []
    assert sorted(u["restored"]) == sorted(str(D / rel) for rel in ORIGINALS)


def test_undo_conflict_keeps_both(machine, tmp_path):
    """User edits are never undone: an applied file the user re-created, and an .incoming copy the
    user edited before applying it, are kept (changed), and their backups stay where they are (a
    conflict naming both); everything else is restored."""
    b, r, D, _ = conflicting_import(machine, tmp_path)
    write(D / "sub" / "b.txt.incoming", "edited before apply")
    apply_incoming(b, r["import_id"], ["a.py", "sub/b.txt"])
    os.unlink(D / "a.py")
    write(D / "a.py", "print('mine')\n")

    u = undo_import(b, r["import_id"])

    backups = {e["path"]: e["backup"] for e in load_log(r)["entries"] if e["op"] == "backup"}
    mine = [str(D / "sub" / "b.txt"), str(D / "a.py")]
    assert sorted(u["changed"]) == sorted(mine)
    assert sorted(u["conflicts"], key=lambda c: c["path"]) == sorted(
        ({"path": p, "backup": backups[p]} for p in mine), key=lambda c: c["path"])
    assert (D / "a.py").read_bytes() == b"print('mine')\n"
    assert (D / "sub" / "b.txt").read_bytes() == b"edited before apply"
    for rel in ("a.py", "sub/b.txt"):
        assert Path(backups[str(D / rel)]).read_bytes() == ORIGINALS[rel]
    for rel in ("lib/a.py", ".claude/settings.json"):
        assert (D / rel).read_bytes() == ORIGINALS[rel] and not (D / f"{rel}.incoming").exists()
    assert u["complete"] is True  # a conflict is an outcome, not an error: the log is undone
    assert load_log(r)["undone"] is True


def test_undo_after_an_error_can_run_again(machine, tmp_path):
    """A file another program holds open cannot be deleted: undo reports it, leaves the log not
    undone, and a second run (the file closed) finishes the job."""
    a, b = machine("a"), machine("b")
    launch = project(tmp_path)
    make_session(a, launch, SID)
    z = export_zip(a, tmp_path)
    dest = tmp_path / "b" / "work" / "proj"
    before = machine_state(b, tmp_path / "b")
    r = run_import(b, z, dest)
    held = canonical_path(dest) / "a.py"

    with open(held, "rb"):  # opened without delete sharing, as most programs open files
        first = undo_import(b, r["import_id"])

    assert first["complete"] is False and [e["path"] for e in first["errors"]] == [str(held)]
    assert held.is_file() and str(held.parent) in first["kept_dirs"]
    log = load_log(r)
    assert "undone" not in log and log["undo_errors"] == first["errors"]

    second = undo_import(b, r["import_id"])

    assert second["complete"] is True and second["errors"] == [] and second["removed"] == 1
    assert machine_state(b, tmp_path / "b") == before
    log = load_log(r)
    assert log["undone"] is True and "undo_errors" not in log


def test_failure_midway_then_undo(machine, tmp_path, monkeypatch):
    """Deferred from Task 10: a failure after the third project file, then undo: both machines are
    exactly as before the import."""
    a, b = machine("a"), machine("b")
    launch = project(tmp_path)
    for i in range(4):
        write(launch / f"c{i}.txt", f"c{i}")
    side_data(a, launch)
    make_session(a, launch, SID, full_records(a, launch))
    z = export_zip(a, tmp_path)
    before_a, before_b = machine_state(a, tmp_path / "a"), machine_state(b, tmp_path / "b")
    written: list[Path] = []
    real = importer_mod._write_project_file

    def flaky(src, dst, mtime_ns):
        if len(written) == 3:
            raise OSError("simulated disk failure")
        digest = real(src, dst, mtime_ns)
        written.append(dst)
        return digest

    monkeypatch.setattr(importer_mod, "_write_project_file", flaky)
    with pytest.raises(ImportFailed) as ei:
        run_import(b, z, tmp_path / "b" / "work" / "proj")
    assert all(p.is_file() for p in written) and len(written) == 3

    u = undo_import(b, ei.value.details["import_id"])

    assert u["removed"] == 3 and u["complete"] is True and u["changed"] == []
    assert machine_state(b, tmp_path / "b") == before_b
    assert machine_state(a, tmp_path / "a") == before_a


@pytest.mark.parametrize("when", ["after-rename", "before-rename"])
def test_hard_stop_then_undo(machine, tmp_path, monkeypatch, when):
    """A hard stop while the transcript is written (nothing tidies the log): after its rename, an
    atomic create is present with a null hash; before it, a temp file is left beside it. Undo
    restores the machine exactly either way."""
    a, z2, launch = rich_replace(machine, tmp_path)
    before = machine_state(a, tmp_path / "a")
    real = importer_mod.rewrite_jsonl
    left: list[Path] = []

    def die(src, dst, pm, **kw):
        if Path(dst).name != f"{SID}.jsonl":
            return real(src, dst, pm, **kw)
        if when == "after-rename":
            real(src, dst, pm, **kw)
        else:
            tmp = Path(dst).with_suffix(".tmp")
            tmp.write_bytes(b'{"type":"user","uuid":"u-1"')  # half written
            left.append(Path(str(tmp).removeprefix("\\\\?\\")))  # the importer passes lp(dst)
        raise Died()

    monkeypatch.setattr(importer_mod, "rewrite_jsonl", die)
    monkeypatch.setattr(importer_mod._Log, "fail", lambda self, error: None)
    with pytest.raises(Died):
        run_import(a, z2, launch)
    log = only_log(a)
    dead = next(e for e in creates(log) if Path(e["path"]).name == f"{SID}.jsonl")
    assert dead["atomic"] is True and dead["sha256"] is None
    assert os.path.isfile(lp(dead["path"])) is (when == "after-rename")

    u = undo_import(a, log["import_id"])

    assert machine_state(a, tmp_path / "a") == before
    assert u["complete"] is True and u["changed"] == [] and u["conflicts"] == []
    assert u["tmp_removed"] == [str(p) for p in left]


def test_undo_skips_a_backup_logged_but_never_made(machine, tmp_path, monkeypatch):
    a, z2, launch = rich_replace(machine, tmp_path)
    before = machine_state(a, tmp_path / "a")
    real = importer_mod._move

    def die_on_first(src, dst):
        if not die_on_first.done:
            die_on_first.done = True
            raise Died()  # the backup entry is saved; the move never happens
        return real(src, dst)

    die_on_first.done = False
    monkeypatch.setattr(importer_mod, "_move", die_on_first)
    monkeypatch.setattr(importer_mod._Log, "fail", lambda self, error: None)
    with pytest.raises(Died):
        run_import(a, z2, launch)
    log = only_log(a)
    [entry] = [e for e in log["entries"] if e["op"] == "backup"]
    assert not os.path.lexists(lp(entry["backup"])) and os.path.lexists(lp(entry["path"]))

    u = undo_import(a, log["import_id"])

    assert u["skipped_missing_backups"] == 1 and u["restored"] == [] and u["conflicts"] == []
    assert u["complete"] is True and u["errors"] == []
    assert machine_state(a, tmp_path / "a") == before


def test_undo_removes_installed_git_after_status(machine, tmp_path):
    """R29: the user ran git in a repo the import installed without committing (status, a config
    value, a new loose object): git rewrote files the import logged, yet undo removes that .git
    as a whole."""
    a, b = machine("a"), machine("b")
    launch = init_repo(project(tmp_path))
    make_session(a, launch, SID)
    z = export_zip(a, tmp_path)
    dest = tmp_path / "b" / "work" / "proj"
    before = machine_state(b, tmp_path / "b")
    r = run_import(b, z, dest)
    D = canonical_path(dest)
    index = next(e for e in creates(load_log(r)) if e["path"] == str(D / ".git" / "index"))
    git(D, "status", "--porcelain")
    assert sha256_of(D / ".git" / "index") != index["sha256"]  # git itself changed a logged file
    git(D, "config", "core.editor", "notepad")
    subprocess.run(["git", "hash-object", "-w", "--stdin"], cwd=D, input=b"loose", check=True, capture_output=True)

    u = undo_import(b, r["import_id"])

    assert u["removed_git_dirs"] == [str(D / ".git")] and u["kept_git_dirs"] == [] and u["kept"] == []
    assert u["changed"] == [] and u["complete"] is True
    assert machine_state(b, tmp_path / "b") == before


def test_undo_removes_the_layout_folders_an_install_made(machine, tmp_path):
    """R51: a repo whose refs are all packed arrives without refs/; the install makes refs/, refs/heads/ and
    refs/tags/ (logged in created_dirs), and undo takes them away again."""
    a, b = machine("a"), machine("b")
    launch = init_repo(project(tmp_path))
    git(launch, "gc", "-q", "--prune=now")
    make_session(a, launch, SID)
    z = export_zip(a, tmp_path)
    dest = tmp_path / "b" / "work" / "proj"
    before = machine_state(b, tmp_path / "b")
    r = run_import(b, z, dest)
    D = canonical_path(dest)
    assert (D / ".git" / "refs" / "heads").is_dir()
    assert str(D / ".git" / "refs" / "tags") in load_log(r)["created_dirs"]

    u = undo_import(b, r["import_id"])

    assert u["complete"] is True and u["changed"] == [] and u["kept"] == []
    assert machine_state(b, tmp_path / "b") == before


@pytest.mark.parametrize("change", ["commit", "branch"])
def test_undo_keeps_installed_git_with_new_commits_or_refs(machine, tmp_path, change):
    """R29: after a commit (or a new branch) in a repo the import installed, undo keeps that .git
    and the project files of its work tree, and reports both; the rest of the import is undone."""
    a, b = machine("a"), machine("b")
    launch = init_repo(project(tmp_path))
    make_session(a, launch, SID)
    z = export_zip(a, tmp_path)
    dest = tmp_path / "b" / "work" / "proj"
    r = run_import(b, z, dest)
    D = canonical_path(dest)
    if change == "commit":
        git(D, "commit", "-q", "--allow-empty", "-m", "made on b")
    else:
        git(D, "branch", "extra")
    project_files = [e["path"] for e in creates(load_log(r)) if e["kind"] == "project"]
    assert project_files

    u = undo_import(b, r["import_id"])

    assert u["kept_git_dirs"] == [{"path": str(D / ".git"), "reason": "new commits or refs since import"}]
    assert u["removed_git_dirs"] == [] and sorted(u["kept"]) == sorted(project_files)
    assert all(os.path.isfile(p) for p in project_files)
    assert git(D, "status", "--porcelain") == ""  # the kept repo still has its work tree
    if change == "commit":
        assert git(D, "log", "-1", "--format=%s") == "made on b"
    assert u["changed"] == [] and u["complete"] is True
    assert not (folder_of(b, D) / f"{SID}.jsonl").exists()  # the session itself is undone
    assert not any(k.startswith(str(D)) for k in u["kept_dirs"])  # the repo's folders are not listed one by one


def test_undo_keeps_a_nested_repo_inside_a_kept_one(machine, tmp_path):
    """R29: a repo nested in a kept repo's work tree is kept with it, even with its own refs
    unchanged, so its files never lose their .git."""
    a, b = machine("a"), machine("b")
    launch = init_repo(project(tmp_path))
    init_repo(launch / "inner", "inner")
    make_session(a, launch, SID)
    z = export_zip(a, tmp_path)
    dest = tmp_path / "b" / "work" / "proj"
    r = run_import(b, z, dest)
    D = canonical_path(dest)
    assert sorted(g["rel"] for g in r["git"] if g["action"] == "install") == [".", "inner"]
    git(D, "commit", "-q", "--allow-empty", "-m", "made on b")

    u = undo_import(b, r["import_id"])

    assert u["kept_git_dirs"] == [
        {"path": str(D / ".git"), "reason": "new commits or refs since import"},
        {"path": str(D / "inner" / ".git"), "reason": "inside a kept repo's work tree"}]
    assert u["removed_git_dirs"] == [] and u["complete"] is True
    assert git(D / "inner", "status", "--porcelain") == "" and (D / "inner" / "f.txt").is_file()


def test_undo_restores_refs_before(machine, tmp_path):
    """R25: undoing a second fetch with the same label puts the first fetch's refs back (moved ones
    reset, new ones deleted) and leaves every ref outside the import prefix alone."""
    a, b = machine("a"), machine("b")
    launch = init_repo(project(tmp_path))
    dest = canonical_path(clone(launch, tmp_path / "b" / "work" / "clone"))
    write(launch / "f.txt", "changed on a")
    git(launch, "commit", "-q", "-am", "second")
    git(launch, "branch", "feature")
    make_session(a, launch, SID)
    P = "refs/remotes/import-Ann-K/"
    r1 = run_import(b, export_zip(a, tmp_path, "one.zip"), dest, label="Ann K")
    first = refs_under(dest, P)
    assert set(first) == {P + "main", P + "feature"}
    own = {**refs_under(dest, "refs/heads/"), **refs_under(dest, "refs/remotes/origin/")}
    write(launch / "g.txt", "third")
    git(launch, "add", "g.txt")
    git(launch, "commit", "-q", "-m", "third")
    git(launch, "branch", "extra")
    r2 = run_import(b, export_zip(a, tmp_path, "two.zip"), dest, label="Ann K")
    second = refs_under(dest, P)
    assert second[P + "main"] != first[P + "main"] and P + "extra" in second

    u2 = undo_import(b, r2["import_id"])

    assert refs_under(dest, P) == first
    assert u2["refs_reset"] == [P + "main"] and u2["refs_deleted"] == [P + "extra"]
    assert u2["complete"] is True and u2["refs_skipped"] == []
    assert not (dest / "g.txt").exists() and (dest / "f.txt.incoming").is_file()

    u1 = undo_import(b, r1["import_id"])

    assert refs_under(dest, P) == {}
    assert sorted(u1["refs_deleted"]) == [P + "feature", P + "main"] and u1["refs_reset"] == []
    assert not (dest / "f.txt.incoming").exists()
    assert {**refs_under(dest, "refs/heads/"), **refs_under(dest, "refs/remotes/origin/")} == own


def test_undo_never_touches_refs_outside_the_import_prefix(machine, tmp_path):
    """The log is a file the user can edit: a git-refs entry whose prefix is not an import prefix
    is reported, and git is not run on it."""
    a, b = machine("a"), machine("b")
    launch = init_repo(project(tmp_path))
    dest = canonical_path(clone(launch, tmp_path / "b" / "work" / "clone"))
    write(launch / "f.txt", "changed on a")
    git(launch, "commit", "-q", "-am", "second")
    make_session(a, launch, SID)
    r = run_import(b, export_zip(a, tmp_path), dest, label="Ann K")
    log = load_log(r)
    entry = next(e for e in log["entries"] if e["op"] == "git-refs")
    entry["prefix"] = "refs/heads/"
    Path(r["log"]).write_text(json.dumps(log), encoding="utf-8")
    heads = refs_under(dest, "refs/heads/")

    u = undo_import(b, r["import_id"])

    assert refs_under(dest, "refs/heads/") == heads
    assert u["refs_skipped"] == [{"repo": str(dest), "prefix": "refs/heads/", "reason": "not-an-import-prefix"}]
    assert u["refs_deleted"] == [] and u["refs_reset"] == []


# --------------------------------------------------------------------------- pre-review rulings


def test_undo_refuses_while_a_session_it_touches_is_live(machine, tmp_path):
    """R28: undo changes nothing while a session the import installed is running."""
    a, b = machine("a"), machine("b")
    launch = project(tmp_path)
    make_session(a, launch, SID)
    r = run_import(b, export_zip(a, tmp_path), tmp_path / "b" / "work" / "proj")
    register_live(b, SID)
    before, log = machine_state(b, tmp_path / "b"), load_log(r)

    with pytest.raises(UndoError) as ei:
        undo_import(b, r["import_id"])

    assert str(ei.value) == f"session {SID} is running; close it, then undo"
    assert ei.value.details == {"import_id": r["import_id"], "reason": "session-live", "sid": SID}
    assert machine_state(b, tmp_path / "b") == before and load_log(r) == log


def test_undo_of_a_copy_checks_the_copy_not_its_source(machine, tmp_path):
    """R28 for a copy: its new sid running refuses the undo. The source session running (on the
    round trip, the session that ran the import) does not, since this undo never touches it."""
    a, launch, z2, a_transcript = diverged(machine, tmp_path)
    r = run_import(a, z2, launch)
    new = r["sid"]
    assert r["session_action"] == "copy" and new != SID
    register_live(a, new)
    with pytest.raises(UndoError) as ei:
        undo_import(a, r["import_id"])
    assert ei.value.details["reason"] == "session-live" and ei.value.details["sid"] == new

    register_live(a, SID)  # the same pid's registry file now names the source session
    a_bytes = a_transcript.read_bytes()
    u = undo_import(a, r["import_id"])
    assert u["complete"] is True and not (folder_of(a, launch) / f"{new}.jsonl").exists()
    assert a_transcript.read_bytes() == a_bytes


@pytest.mark.parametrize("case", ["untouched", "touched", "touched-then-applied"])
def test_atomic_null_hash_deleted_only_if_untouched(machine, tmp_path, monkeypatch, case):
    """R30: after a hard stop right after the transcript's rename (its hash never logged), undo
    deletes the transcript only if it is no newer than the importer's last log save plus 2 s. One
    the user resumed 10 s later is kept (changed) and its backup stays (a conflict). A later save
    of the log (apply-incoming, a minute on) does not move that reference."""
    a, z2, launch = rich_replace(machine, tmp_path)
    before = machine_state(a, tmp_path / "a")
    real = importer_mod.rewrite_jsonl

    def die_after_rename(src, dst, pm, **kw):
        stats = real(src, dst, pm, **kw)
        if Path(dst).name == f"{SID}.jsonl":
            raise Died()
        return stats

    monkeypatch.setattr(importer_mod, "rewrite_jsonl", die_after_rename)
    monkeypatch.setattr(importer_mod._Log, "fail", lambda self, error: None)
    with pytest.raises(Died):
        run_import(a, z2, launch)
    [log_path] = imports_of(a).glob("*/log.json")
    log = json.loads(log_path.read_text(encoding="utf-8"))
    dead = next(e for e in creates(log) if e["kind"] == "transcript")
    assert dead["atomic"] is True and dead["sha256"] is None
    transcript = Path(dead["path"])
    saved = os.stat(log_path).st_mtime_ns
    if case != "untouched":
        later = saved + 10 * 10**9
        os.utime(transcript, ns=(later, later))  # resumed 10 s after the hard stop
    if case == "touched-then-applied":
        assert apply_incoming(a, log["import_id"])["applied"] == ["a.py"]
        much_later = saved + 60 * 10**9
        os.utime(log_path, ns=(much_later, much_later))  # as if apply-incoming ran a minute on

    u = undo_import(a, log["import_id"])

    assert u["complete"] is True
    if case == "untouched":
        assert u["changed"] == [] and str(transcript) in u["restored"]  # deleted, then A's own put back
        assert machine_state(a, tmp_path / "a") == before
    else:
        backup = next(e["backup"] for e in log["entries"] if e["op"] == "backup" and e["path"] == str(transcript))
        assert u["changed"] == [str(transcript)] and transcript.is_file()
        assert u["conflicts"] == [{"path": str(transcript), "backup": backup}]
        assert Path(backup).is_file()

# --------------------------------------------------------------------------- fix round 1


@pytest.mark.parametrize("import_end", ["finished", "hard-stop", "outcomes-lost"])
def test_rerun_after_an_error_keeps_restored_originals(machine, tmp_path, monkeypatch, import_end):
    """R31: the first undo met an error (a file held open) but already put the replaced originals
    back. The second run must not take them for the import's files (on a round trip many are byte
    identical, and the hard-stopped transcript has no hash), nor remove a replaced folder that came
    back empty, and ends exactly as before the import. "outcomes-lost": the creates' recorded
    outcomes are gone from the log; the restored backups alone still protect the originals."""
    a, z2, launch = rich_replace(machine, tmp_path)
    for f in (a.claude_dir / "tasks" / SID).iterdir():
        f.unlink()  # A's tasks folder is empty: replaced, made again by the import, restored empty
    before = machine_state(a, tmp_path / "a")
    if import_end == "hard-stop":
        real = importer_mod.rewrite_jsonl

        def die_after_rename(src, dst, pm, **kw):
            stats = real(src, dst, pm, **kw)
            if Path(dst).name == f"{SID}.jsonl":
                raise Died()
            return stats

        monkeypatch.setattr(importer_mod, "rewrite_jsonl", die_after_rename)
        monkeypatch.setattr(importer_mod._Log, "fail", lambda self, error: None)
        with pytest.raises(Died):
            run_import(a, z2, launch)
    else:
        run_import(a, z2, launch)
    log = only_log(a)
    held = next(e["path"] for e in creates(log) if e["kind"] == "incoming")

    with open(held, "rb"):
        first = undo_import(a, log["import_id"])
    assert first["complete"] is False and [e["path"] for e in first["errors"]] == [held]
    assert str(a.claude_dir / "tasks" / SID) in first["restored"]  # the originals are back already
    if import_end == "outcomes-lost":
        [log_path] = imports_of(a).glob("*/log.json")
        data = json.loads(log_path.read_text(encoding="utf-8"))
        for e in data["entries"]:
            if e["op"] == "create":
                e.pop("undo", None)
        log_path.write_text(json.dumps(data), encoding="utf-8")

    second = undo_import(a, log["import_id"])

    assert second["complete"] is True and second["removed"] == 1 and second["changed"] == []
    assert second["restored"] == [] and second["skipped_missing_backups"] == 0
    assert machine_state(a, tmp_path / "a") == before


def test_rerun_never_deletes_a_file_made_again_after_the_first_run(machine, tmp_path):
    """R31 (a, c): a file the first run deleted, then made again by the user with the very same
    bytes (an editor or git restoring it), is the user's now. Its recorded outcome makes the second
    run skip it."""
    a, b = machine("a"), machine("b")
    launch = project(tmp_path)
    make_session(a, launch, SID)
    r = run_import(b, export_zip(a, tmp_path), tmp_path / "b" / "work" / "proj")
    D = canonical_path(tmp_path / "b" / "work" / "proj")
    with open(D / "a.py", "rb"):
        assert undo_import(b, r["import_id"])["complete"] is False
    assert not (D / "sub" / "b.txt").exists()
    write(D / "sub" / "b.txt", "bee")  # the same bytes the import wrote

    u = undo_import(b, r["import_id"])

    assert u["complete"] is True and u["removed"] == 1  # a.py only
    assert (D / "sub" / "b.txt").read_bytes() == b"bee"


def test_hard_stop_inside_restore_then_rerun(machine, tmp_path, monkeypatch):
    """R31 (b, c): undo dies right after its first backup move, before that move is marked. The log
    says "restoring" for every backup, and a re-run settles them from disk: exact restore."""
    a, z2, launch = rich_replace(machine, tmp_path)
    before = machine_state(a, tmp_path / "a")
    r = run_import(a, z2, launch)
    real = undo_mod._move

    def move_then_die(src, dst):
        real(src, dst)
        raise Died()

    monkeypatch.setattr(undo_mod, "_move", move_then_die)
    with pytest.raises(Died):
        undo_import(a, r["import_id"])
    monkeypatch.setattr(undo_mod, "_move", real)
    log = load_log(r)
    marks = [e.get("undo") for e in log["entries"] if e["op"] == "backup"]
    assert set(marks) == {"restoring"} and "undone" not in log
    assert {e["undo"] for e in creates(log)} == {"removed"}

    u = undo_import(a, r["import_id"])

    assert u["complete"] is True and u["removed"] == 0 and u["changed"] == [] and u["conflicts"] == []
    assert len(u["restored"]) == len(marks)
    assert machine_state(a, tmp_path / "a") == before


def installed_repo(machine, tmp_path, submodule: str | None = None, a_worktree: str | None = None) -> tuple:
    """A's project is a repo (with a submodule at the path `submodule`, and a linked worktree named
    `a_worktree` outside the project, if asked); B imports it into a new folder, so the import
    installs its .git: (b, report, dest, the import's project files)."""
    a, b = machine("a"), machine("b")
    launch = init_repo(project(tmp_path))
    if submodule:
        upstream = init_repo(tmp_path / "upstream" / "lib", "lib content", "lib first")
        git(launch, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(upstream), submodule)
        git(launch, "commit", "-q", "-m", "add submodule")
    if a_worktree:
        git(launch, "worktree", "add", "-q", "--detach", str(tmp_path / "a" / a_worktree))
    make_session(a, launch, SID)
    r = run_import(b, export_zip(a, tmp_path), tmp_path / "b" / "work" / "proj")
    D = canonical_path(tmp_path / "b" / "work" / "proj")
    return b, r, D, [e["path"] for e in creates(load_log(r)) if e["kind"] == "project"]


@pytest.mark.parametrize("name", ["mod", "logs", "vendor/logs"])
def test_undo_keeps_installed_git_after_a_submodule_commit(machine, tmp_path, name):
    """R29 amended and clarified: a commit inside a submodule changes only .git/modules/<name>/HEAD;
    the .git and the work tree are kept, so the commit survives. A submodule at logs or vendor/logs
    is an ordinary folder, not a reflog folder."""
    b, r, D, project_files = installed_repo(machine, tmp_path, submodule=name)
    module = "\\modules\\" + name.replace("/", "\\") + "\\"
    assert any(module in e["path"] for e in creates(load_log(r)) if e["kind"] == "git")
    sub = D.joinpath(*name.split("/"))
    git(D, "-c", "protocol.file.allow=always", "submodule", "update", "--init")
    write(sub / "lib2.txt", "b's work")
    git(sub, "add", "lib2.txt")
    git(sub, "commit", "-q", "-m", "work on b inside the submodule")
    sha = git(sub, "rev-parse", "HEAD")

    u = undo_import(b, r["import_id"])

    assert u["kept_git_dirs"] == [{"path": str(D / ".git"), "reason": "new commits or refs since import"}]
    assert u["removed_git_dirs"] == [] and sorted(u["kept"]) == sorted(project_files)
    assert all(os.path.isfile(p) for p in project_files)
    assert git(sub, "cat-file", "-t", sha) == "commit" and u["complete"] is True


@pytest.mark.parametrize("name", ["wt", "logs"])
def test_undo_keeps_installed_git_after_a_detached_worktree_commit(machine, tmp_path, name):
    """R29 amended and clarified: a commit in a detached linked worktree changes only
    .git/worktrees/<name>/HEAD (and the worktree folder is new); the .git and the work tree are
    kept, so the commit survives. A worktree named logs is not a reflog folder."""
    b, r, D, project_files = installed_repo(machine, tmp_path)
    wt = tmp_path / "b" / "work" / name
    git(D, "worktree", "add", "-q", "--detach", str(wt))
    write(wt / "new.txt", "b's work")
    git(wt, "add", "new.txt")
    git(wt, "commit", "-q", "-m", "work on b in a detached worktree")
    sha = git(wt, "rev-parse", "HEAD")
    assert (D / ".git" / "worktrees" / name / "HEAD").is_file()  # git named its git dir after the folder

    u = undo_import(b, r["import_id"])

    assert u["kept_git_dirs"] == [{"path": str(D / ".git"), "reason": "new commits or refs since import"}]
    assert u["removed_git_dirs"] == [] and sorted(u["kept"]) == sorted(project_files)
    assert git(wt, "cat-file", "-t", sha) == "commit" and u["complete"] is True


def test_undo_removes_installed_git_after_reflog_only_changes(machine, tmp_path):
    """R29 clarified: reflogs in the .git, in a submodule's git dir and in a worktree's git dir
    (a logs/ folder directly inside each) are tolerated: with nothing else changed the .git goes
    and the machine is exactly as before."""
    a, b = machine("a"), machine("b")
    launch = init_repo(project(tmp_path))
    upstream = init_repo(tmp_path / "upstream" / "lib", "lib content", "lib first")
    git(launch, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(upstream), "mod")
    git(launch, "commit", "-q", "-m", "add submodule")
    git(launch, "worktree", "add", "-q", "--detach", str(tmp_path / "a" / "wt"))
    make_session(a, launch, SID)
    z = export_zip(a, tmp_path)
    dest = tmp_path / "b" / "work" / "proj"
    before = machine_state(b, tmp_path / "b")
    r = run_import(b, z, dest)
    D = canonical_path(dest)
    logged = [e["path"] for e in creates(load_log(r)) if e["kind"] == "git"]
    for git_dir in (D / ".git", D / ".git" / "modules" / "mod", D / ".git" / "worktrees" / "wt"):
        assert str(git_dir / "HEAD") in logged  # each one came in with the import
        with open(git_dir / "logs" / "HEAD", "ab") as f:  # a reflog line more (or a new reflog)
            f.write(b"0" * 40 + b" " + b"1" * 40 + b" b <b@x> 1 +0000\tcheckout: on b\n")
        write(git_dir / "logs" / "refs" / "heads" / "on-b", "a new reflog file\n")

    u = undo_import(b, r["import_id"])

    assert u["removed_git_dirs"] == [str(D / ".git")] and u["kept_git_dirs"] == [] and u["kept"] == []
    assert u["complete"] is True and u["changed"] == []
    assert machine_state(b, tmp_path / "b") == before


def test_hard_stop_inside_git_install_then_undo(machine, tmp_path, monkeypatch):
    """Important 3: a hard stop inside the .git install batch leaves logged ref files unwritten.
    A missing ref file is no change, so undo removes the half-installed .git: exact restore."""
    a, b = machine("a"), machine("b")
    launch = init_repo(project(tmp_path))
    make_session(a, launch, SID)
    z = export_zip(a, tmp_path)
    dest = tmp_path / "b" / "work" / "proj"
    before = machine_state(b, tmp_path / "b")
    real = importer_mod._copy_new
    written: list = []

    def die_midway(src, dst, mtime_ns=None):
        if "\\.git\\" in str(dst):
            if len(written) == 3:
                raise Died()
            written.append(dst)
        return real(src, dst, mtime_ns)

    monkeypatch.setattr(importer_mod, "_copy_new", die_midway)
    monkeypatch.setattr(importer_mod._Log, "fail", lambda self, error: None)
    with pytest.raises(Died):
        run_import(b, z, dest)
    log = only_log(b)
    D = canonical_path(dest)
    unwritten = [e["path"] for e in creates(log) if e["kind"] == "git" and not os.path.exists(e["path"])]
    assert any("\\refs\\" in p for p in unwritten)  # logged ref files that were never written

    u = undo_import(b, log["import_id"])

    assert u["removed_git_dirs"] == [str(D / ".git")] and u["kept_git_dirs"] == [] and u["kept"] == []
    assert u["complete"] is True and u["changed"] == []
    assert machine_state(b, tmp_path / "b") == before

def test_git_refs_changed_rules(tmp_path):
    """R29 amended, rule by rule, on a synthetic .git the 'import' wrote (creates logged with hashes)."""
    g = tmp_path / "proj" / ".git"
    files = {"HEAD": "ref: refs/heads/main\n", "refs/heads/main": "a" * 40 + "\n", "index": "idx",
             "logs/HEAD": "log", "modules/m/HEAD": "b" * 40 + "\n", "worktrees/wt/HEAD": "c" * 40 + "\n",
             "worktrees/wt/gitdir": "C:/elsewhere/.git"}
    logged = []
    for rel, text in files.items():
        p = write(g / rel, text)
        logged.append({"op": "create", "path": str(p), "kind": "git", "sha256": sha256_of(p)})

    def changed(creates=logged) -> bool:
        return undo_mod._git_refs_changed(str(g), creates)

    assert changed() is False
    write(g / "index", "rewritten by git status")
    write(g / "logs" / "HEAD", "a reflog line more")
    write(g / "objects" / "ab" / "cdef", "a new loose object")
    write(g / "config", "[core]")
    assert changed() is False  # none of those are refs
    os.unlink(g / "refs" / "heads" / "main")
    assert changed() is False  # a logged ref file that is missing is no change (Important 3)
    write(g / "refs" / "heads" / "main", "a" * 40 + "\n")
    write(g / "modules" / "m" / "HEAD", "d" * 40 + "\n")
    assert changed() is True  # a ref file at depth whose hash differs (a submodule commit)
    write(g / "modules" / "m" / "HEAD", "b" * 40 + "\n")
    write(g / "modules" / "m" / "refs" / "heads" / "x", "e" * 40 + "\n")
    assert changed() is True  # a new ref file at depth
    os.unlink(g / "modules" / "m" / "refs" / "heads" / "x")
    write(g / "modules" / "m" / "logs" / "refs" / "heads" / "x", "reflog")
    assert changed() is False  # under logs/: a reflog, not a ref
    write(g / "packed-refs", "# pack-refs\n")
    assert changed() is True  # a new packed-refs
    os.unlink(g / "packed-refs")
    write(g / "worktrees" / "wt2" / "gitdir", "C:/other/.git")
    assert changed() is True  # a worktree folder the import did not make, even without a HEAD
    shutil.rmtree(g / "worktrees" / "wt2")
    # Clarified: only a logs/ folder directly inside a git dir (holding HEAD) holds reflogs.
    write(g / "worktrees" / "wt" / "logs" / "HEAD", "reflog")
    write(g / "modules" / "m" / "logs" / "HEAD", "reflog")
    assert changed() is False  # reflogs of the .git's own worktree and submodule
    write(g / "modules" / "logs" / "HEAD", "f" * 40 + "\n")
    assert changed() is True  # a submodule at logs: its HEAD is a ref file
    shutil.rmtree(g / "modules" / "logs")
    write(g / "modules" / "vendor" / "logs" / "refs" / "heads" / "main", "f" * 40 + "\n")
    assert changed() is True  # a submodule at vendor/logs
    shutil.rmtree(g / "modules" / "vendor")
    write(g / "refs" / "heads" / "logs" / "x", "f" * 40 + "\n")
    assert changed() is True  # a branch under refs/heads/logs/
    shutil.rmtree(g / "refs" / "heads" / "logs")
    assert changed() is False
    # A submodule at the path `worktrees` is not a worktrees/ folder: a new folder in it is no worktree.
    p = write(g / "modules" / "worktrees" / "HEAD", "9" * 40 + "\n")
    with_sub = logged + [{"op": "create", "path": str(p), "kind": "git", "sha256": sha256_of(p)}]
    write(g / "modules" / "worktrees" / "objects" / "ab" / "cdef", "a new loose object")
    assert changed(with_sub) is False