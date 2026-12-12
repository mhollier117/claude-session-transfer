from __future__ import annotations

import ctypes
import hashlib
import json
import os
import re
import shutil
import subprocess
import zipfile
from ctypes import wintypes
from dataclasses import replace
from pathlib import Path

import pytest

import session_transfer.exporter as exporter
from session_transfer import FORMAT, FORMAT_VERSION, __version__
from session_transfer.archive import UnsafeZipError
from session_transfer.env import canonical_path, encode_folder_name, lp
from session_transfer.exporter import ExportError, ExportOptions, export_dry_run, run_export
from session_transfer.importer import run_import
from session_transfer.planner import build_plan, plan_to_dict

from conftest import default_records, make_session

SID = "11111111-2222-3333-4444-555555555555"
TS = "2026-12-10T10:00:00.000Z"
IDENT = ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]


# --------------------------------------------------------------------------- helpers


def git(cwd: Path, *args: str) -> str:
    """Fixture helper: call git directly (ruling R5)."""
    r = subprocess.run(["git", *IDENT, *args], cwd=cwd, capture_output=True, text=True, check=True)
    return r.stdout.strip()


def init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-q", "-b", "main")
    (path / "f.txt").write_text("x", encoding="utf-8")
    git(path, "add", "f.txt")
    git(path, "commit", "-q", "-m", "first")
    return path


def write(path: Path, text: str = "x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))
    return path


def names(zip_path: Path) -> list[str]:
    with zipfile.ZipFile(zip_path) as zf:
        return [zi.filename for zi in zf.infolist()]


def manifest_of(zip_path: Path) -> dict:
    with zipfile.ZipFile(zip_path) as zf:
        return json.loads(zf.read("manifest.json"))


def member(zip_path: Path, name: str) -> bytes:
    with zipfile.ZipFile(zip_path) as zf:
        return zf.read(name)


def tool_use(uuid: str, name: str, parent: str, **inp) -> dict:
    return {"type": "assistant", "uuid": uuid, "parentUuid": parent, "sessionId": SID,
            "version": "2.1.332", "message": {"role": "assistant", "content": [
                {"type": "tool_use", "id": f"toolu_{uuid}", "name": name, "input": inp}]}}


def two_turn_records(launch: Path, sid: str = SID) -> list[dict]:
    """default_records, then a finished second assistant reply and an 'export this' turn."""
    L = str(launch)
    recs = default_records(launch, sid)
    recs += [
        {"type": "assistant", "uuid": "u-4", "parentUuid": "u-3", "sessionId": sid, "cwd": L,
         "version": "2.1.332", "message": {"role": "assistant", "content": [{"type": "text", "text": "Done."}]}},
        {"type": "user", "uuid": "u-5", "parentUuid": "u-4", "sessionId": sid, "cwd": L, "promptId": "p-2",
         "timestamp": TS, "message": {"role": "user", "content": "export this session"}},
        {"type": "assistant", "uuid": "u-6", "parentUuid": "u-5", "sessionId": sid, "cwd": L,
         "version": "2.1.332", "message": {"role": "assistant", "content": [{"type": "text", "text": "Exporting."}]}},
    ]
    return recs


def project(tmp_path: Path, name: str = "myproj") -> Path:
    launch = tmp_path / "work" / name
    write(launch / "a.py", "print('a')\n")
    write(launch / "sub" / "b.txt", "bee")
    return launch


def opts(sid: str = SID, **kw) -> ExportOptions:
    return ExportOptions(session_id=sid, **kw)


def out_zip(tmp_path: Path, name: str = "x.zip") -> Path:
    return tmp_path / "out" / name


def snapshot(root: Path) -> dict[str, tuple[int, int]]:
    out = {}
    for dirpath, _dirs, files in os.walk(root):
        for f in files:
            p = os.path.join(dirpath, f)
            st = os.stat(p)
            out[p] = (st.st_size, st.st_mtime_ns)
    return out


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


# --------------------------------------------------------------------------- dry run


def test_dry_run_counts(machine, tmp_path):
    env = machine("a")
    launch = init_repo(project(tmp_path))
    outside = write(tmp_path / "outside" / "ref.txt", "reference")
    recs = default_records(launch, SID) + [tool_use("u-9", "Read", "u-3", file_path=str(outside))]
    transcript = make_session(env, launch, SID, recs)
    before = snapshot(env.claude_dir)

    r = export_dry_run(env, opts(out=out_zip(tmp_path)))

    assert r["session"]["sid"] == SID
    assert r["session"]["title"] == "My session"
    assert r["session"]["transcript"] == str(transcript)
    assert r["session"]["launch_folder"] == str(launch)
    assert r["session"]["launch_folder_unverified"] is None  # R45: the cwd matches its project folder
    assert r["session"]["memory_folder"] is None

    files = [p for p in launch.rglob("*") if p.is_file()]
    git_files = [p for p in files if ".git" in p.relative_to(launch).parts]
    p = r["project"]
    assert p["included"] is True and p["reason"] is None
    assert p["files"] == len(files)
    assert p["bytes"] == sum(f.stat().st_size for f in files)
    assert p["git_bytes"] == sum(f.stat().st_size for f in git_files) > 0
    assert p["node_modules_bytes"] == 0
    assert p["venvs"] == [] and p["reparse_points"] == [] and p["unreadable"] == []

    assert [x["rel"] for x in r["repos"]] == ["."]
    assert r["enclosing_repo"] is None
    cands = {c["path"]: c for c in r["candidates"]}
    assert str(outside) in cands and cands[str(outside)]["kind"] == "file"
    assert not any(c.startswith(str(launch)) for c in cands)  # inside the project: not a candidate
    assert re.fullmatch(r"claude-session-myproj-my-session-\d{8}-\d{4}\.zip", r["suggested_name"])
    assert r["warnings"] == []
    # A dry run writes nothing.
    assert snapshot(env.claude_dir) == before
    assert not out_zip(tmp_path).parent.exists()


def test_suggested_name_long_title_and_fallback(machine, tmp_path):
    env = machine("a")
    launch = project(tmp_path, "Some Project")
    recs = default_records(launch, SID)
    recs[7] = {"type": "custom-title", "customTitle": "Ünïcode " + "word " * 60, "sessionId": SID}
    make_session(env, launch, SID, recs)
    name = export_dry_run(env, opts())["suggested_name"]
    assert len(name) <= 120
    assert re.fullmatch(r"claude-session-some-project-unicode-word-[a-z0-9-]*\d{8}-\d{4}\.zip", name)

    recs[7] = {"type": "custom-title", "customTitle": "!!!", "sessionId": SID}
    make_session(env, launch, SID, recs)
    name = export_dry_run(env, opts())["suggested_name"]
    assert re.fullmatch(r"claude-session-some-project-11111111-\d{8}-\d{4}\.zip", name)


# --------------------------------------------------------------------------- layout


def full_session(env, launch: Path, records: list[dict]) -> dict:
    """Claude data in every spec 3.11 location; returns the plan/paste paths used."""
    transcript = make_session(env, launch, SID, records)
    sdir = transcript.parent / SID
    write(sdir / "subagents" / "agent-a1.jsonl", '{"type":"user"}\n')
    write(sdir / "subagents" / "agent-a1.meta.json", "{}")
    write(sdir / "tool-results" / "toolu_1.txt", "tool output")
    write(sdir / "custom-title.json", '{"customTitle":"My session"}')
    mem = env.claude_dir / "projects" / encode_folder_name(str(launch)) / "memory"
    write(mem / "MEMORY.md", "- [notes](notes.md)\n")
    write(mem / "notes.md", "remember this")
    write(env.claude_dir / "file-history" / SID / "0123456789abcdef@v1", "old a.py")
    write(env.claude_dir / "file-history" / "other-sid" / "ffffffffffffffff@v1", "not ours")
    write(env.claude_dir / "todos" / f"{SID}-agent-{SID}.json", "[]")
    write(env.claude_dir / "todos" / "other-sid-agent-other-sid.json", "[]")
    write(env.claude_dir / "tasks" / SID / "1.json", "{}")
    write(env.claude_dir / "tasks" / "other-sid" / "1.json", "{}")
    write(env.claude_dir / "plans" / "bright-river.md", "# plan A")
    write(env.claude_dir / "plans" / "calm-lake.md", "# plan B")
    write(env.claude_dir / "plans" / "unrelated.md", "# not referenced")
    write(env.claude_dir / "paste-cache" / "1ba319d9dbce3a9b.txt", "pasted text")
    write(env.claude_dir / "paste-cache" / "aaaaaaaaaaaaaaaa.txt", "other session's paste")
    L = str(launch)
    ours = [
        {"display": "please read a.py", "pastedContents": {}, "timestamp": 1, "project": L, "sessionId": SID},
        {"display": "[Pasted text #1 +3 lines]", "pastedContents": {"1": {"id": 1, "type": "text",
         "contentHash": "1ba319d9dbce3a9b"}}, "timestamp": 2, "project": L, "sessionId": SID},
        {"display": "inline", "pastedContents": {"2": {"id": 2, "type": "text", "content": "x"}},
         "timestamp": 3, "project": L, "sessionId": SID},
        {"display": "gone", "pastedContents": {"3": {"id": 3, "type": "text",
         "contentHash": "bbbbbbbbbbbbbbbb"}}, "timestamp": 4, "project": L, "sessionId": SID},
        {"display": "evil", "pastedContents": {"4": {"id": 4, "type": "text",
         "contentHash": "..\\..\\.credentials"}}, "timestamp": 5, "project": L, "sessionId": SID},
    ]
    other = {"display": "other", "pastedContents": {"1": {"id": 1, "type": "text",
             "contentHash": "aaaaaaaaaaaaaaaa"}}, "timestamp": 6, "project": "C:\\x", "sessionId": "other-sid"}
    lines = [json.dumps(x, ensure_ascii=False).encode("utf-8") + b"\n" for x in [ours[0], other, *ours[1:]]]
    (env.claude_dir / "history.jsonl").write_bytes(b"".join(lines))
    return {"history_ours": b"".join(lines[i] for i in (0, 2, 3, 4, 5))}


def layout_records(env, launch: Path) -> list[dict]:
    plan_a = env.claude_dir / "plans" / "bright-river.md"
    plan_b = env.claude_dir / "plans" / "calm-lake.md"
    return default_records(launch, SID) + [
        # JSON-escaped backslashes on disk, and a different case.
        tool_use("u-7", "Write", "u-3", file_path=str(plan_a).upper(), content="# plan A"),
        # Forward slashes inside a shell command.
        tool_use("u-8", "Bash", "u-7", command=f"cat {plan_b.as_posix()}"),
        tool_use("u-9", "mcp__github__get_issue", "u-8", number=1),
    ]


def test_export_contains_layout(machine, tmp_path):
    env = machine("a")
    launch = project(tmp_path)
    info = full_session(env, launch, layout_records(env, launch))
    transcript = env.claude_dir / "projects" / encode_folder_name(str(launch)) / f"{SID}.jsonl"

    r = run_export(env, opts(out=out_zip(tmp_path)))

    z = Path(r["zip"])
    assert z == out_zip(tmp_path) and z.is_file()
    got = names(z)
    assert got[-1] == "manifest.json"
    assert set(got) == {
        f"claude/transcript/{SID}.jsonl",
        f"claude/session/{SID}/subagents/agent-a1.jsonl",
        f"claude/session/{SID}/subagents/agent-a1.meta.json",
        f"claude/session/{SID}/tool-results/toolu_1.txt",
        f"claude/session/{SID}/custom-title.json",
        "claude/memory/MEMORY.md",
        "claude/memory/notes.md",
        f"claude/file-history/{SID}/0123456789abcdef@v1",
        f"claude/todos/{SID}-agent-{SID}.json",
        f"claude/tasks/{SID}/1.json",
        "claude/plans/bright-river.md",
        "claude/plans/calm-lake.md",
        "claude/history.jsonl",
        "claude/paste-cache/1ba319d9dbce3a9b.txt",
        "project/a.py",
        "project/sub/b.txt",
        "manifest.json",
    }
    assert member(z, f"claude/transcript/{SID}.jsonl") == transcript.read_bytes()
    assert member(z, "claude/history.jsonl") == info["history_ours"]
    assert "paste-cache-missing:bbbbbbbbbbbbbbbb" in r["warnings"]
    assert any(w.startswith("paste-cache-unresolved") for w in r["warnings"])
    assert r["files"] == len(got) - 1
    assert r["bytes"] == z.stat().st_size
    assert r["cut_after_uuid"] == "u-9"
    assert r["export_note"] is None

    m = manifest_of(z)
    assert m["format"] == FORMAT and m["format_version"] == FORMAT_VERSION
    assert m["tool_version"] == __version__ and m["created_at"]
    assert m["exporter"] == {"username": "a", "computer": "A", "home": str(env.home),
                             "claude_dir": str(env.claude_dir)}
    s = m["source"]
    assert s["sid"] == SID and s["title"] == "My session"
    assert s["launch_folder"] == str(launch)
    assert s["launch_folder_unverified"] is None
    assert s["folder_name"] == encode_folder_name(str(launch))
    assert s["memory_root"] == str(launch)
    assert s["memory_folder_name"] == encode_folder_name(str(launch))
    assert s["claude_version"] == "2.1.332"
    assert s["cut_after_uuid"] == "u-9"
    assert s["cut_mode"] == "end"
    assert m["options"]["session_only"] is False
    kinds = {f["path"]: f["kind"] for f in m["files"]}
    assert kinds["project/a.py"] == "project" and kinds["claude/memory/MEMORY.md"] == "claude"
    assert all(len(f["sha256"]) == 64 for f in m["files"])
    assert m["relocations"] == [] and m["excluded"] == []
    assert m["mcp_servers_used"] == ["github"]
    assert m["git"] == {"repos": [], "enclosing": None}


def test_venv_excluded_node_modules_included(machine, tmp_path):
    env = machine("a")
    launch = project(tmp_path)
    write(launch / ".venv" / "pyvenv.cfg", "home = C:\\Python")
    write(launch / ".venv" / "Lib" / "site.py", "x")
    write(launch / "tools" / "env2" / "pyvenv.cfg", "home = C:\\Python")
    write(launch / "node_modules" / "pkg" / "index.js", "module.exports = 1;\n")
    make_session(env, launch, SID)

    d = export_dry_run(env, opts())
    assert d["project"]["venvs"] == [".venv", "tools/env2"]
    assert d["project"]["node_modules_bytes"] == len("module.exports = 1;\n")
    assert d["project"]["node_modules_files"] == 1  # I2: the skill nudges a big node_modules out

    r = run_export(env, opts(out=out_zip(tmp_path)))
    got = names(Path(r["zip"]))
    assert "project/node_modules/pkg/index.js" in got
    assert not any(n.startswith(("project/.venv", "project/tools/env2")) for n in got)
    assert {"path": "project/.venv", "reason": "venv"} in r["excluded"]
    assert {"path": "project/tools/env2", "reason": "venv"} in r["excluded"]


def test_no_node_modules_option(machine, tmp_path):
    env = machine("a")
    launch = project(tmp_path)
    write(launch / "node_modules" / "pkg" / "index.js", "12345")
    write(launch / "web" / "node_modules" / "x" / "y.js", "123")
    make_session(env, launch, SID)

    d = export_dry_run(env, opts(no_node_modules=True))
    assert d["project"]["node_modules_bytes"] == 8  # still measured, to show the saving
    assert d["project"]["node_modules_files"] == 2
    assert d["project"]["files"] == 2

    r = run_export(env, opts(out=out_zip(tmp_path), no_node_modules=True))
    got = names(Path(r["zip"]))
    assert not any("node_modules" in n for n in got)
    assert {"path": "project/node_modules", "reason": "no-node-modules"} in r["excluded"]
    assert {"path": "project/web/node_modules", "reason": "no-node-modules"} in r["excluded"]
    assert manifest_of(Path(r["zip"]))["options"]["no_node_modules"] is True


def test_git_included(machine, tmp_path):
    env = machine("a")
    launch = init_repo(project(tmp_path))
    git(launch, "worktree", "add", "-q", "-b", "wt-branch", str(launch / "wt"))
    make_session(env, launch, SID)

    r = run_export(env, opts(out=out_zip(tmp_path, "with.zip")))
    got = names(Path(r["zip"]))
    assert "project/.git/HEAD" in got and "project/.git/config" in got
    assert "project/wt/.git" in got  # worktree link file
    m = manifest_of(Path(r["zip"]))
    repos = {x["rel"]: x for x in m["git"]["repos"]}
    assert set(repos) == {".", "wt"}
    assert repos["."]["kind"] == "dir" and repos["."]["included"] is True
    assert repos["wt"]["kind"] == "link" and repos["wt"]["head_branch"] == "wt-branch"
    assert len(repos["."]["root_commits"]) == 1

    r = run_export(env, opts(out=out_zip(tmp_path, "without.zip"), no_git=True))
    got = names(Path(r["zip"]))
    assert not any(n.startswith("project/.git/") for n in got)
    assert "project/wt/.git" in got  # a .git file is always an ordinary file
    assert {"path": "project/.git", "reason": "no-git"} in r["excluded"]
    repos = {x["rel"]: x for x in manifest_of(Path(r["zip"]))["git"]["repos"]}
    assert repos["."]["included"] is False


def test_home_root_forces_session_only(machine, tmp_path):
    env = machine("a")
    home = env.home
    write(home / "a.py", "print('home')")
    write(home / "Documents" / "big.txt", "x" * 100)
    make_session(env, home, SID)

    d = export_dry_run(env, opts())
    assert d["project"]["included"] is False
    assert d["project"]["reason"] == "home-or-drive-root"
    assert d["project"]["files"] == 0 and d["repos"] == []
    assert "home-or-drive-root" in d["warnings"]
    # Nothing under home comes along by default, so files the session used there are candidates.
    assert str(home / "a.py") in {c["path"] for c in d["candidates"]}

    r = run_export(env, opts(out=out_zip(tmp_path), include_external=[home / "a.py"]))
    got = names(Path(r["zip"]))
    project_entries = [n for n in got if n.startswith("project/")]
    assert project_entries == ["project/session-files/a.py"]
    assert "home-or-drive-root" in r["warnings"]
    m = manifest_of(Path(r["zip"]))
    assert m["options"]["session_only"] is True
    assert m["source"]["project_included"] is False
    assert m["relocations"] == [{"old_abs": str(home / "a.py"), "new_rel": "session-files\\a.py"}]


def test_session_only_option(machine, tmp_path):
    env = machine("a")
    launch = project(tmp_path)
    make_session(env, launch, SID)
    r = run_export(env, opts(out=out_zip(tmp_path), session_only=True))
    assert not any(n.startswith("project/") for n in names(Path(r["zip"])))
    assert "home-or-drive-root" not in r["warnings"]


def test_enclosing_repo_warning(machine, tmp_path):
    env = machine("a")
    bare = tmp_path / "remote.git"
    bare.mkdir()
    git(bare, "init", "-q", "--bare", "-b", "main")
    repo = init_repo(tmp_path / "repo")
    git(repo, "remote", "add", "origin", str(bare))
    git(repo, "push", "-q", "origin", "main")
    write(repo / "g.txt", "y")
    git(repo, "add", "g.txt")
    git(repo, "commit", "-q", "-m", "second")
    launch = repo / "sub"
    write(launch / "c.txt", "c")
    make_session(env, launch, SID)

    d = export_dry_run(env, opts())
    assert "enclosing-repo-unpushed:1" in d["warnings"]
    assert d["enclosing_repo"]["rel_launch"] == "sub"

    r = run_export(env, opts(out=out_zip(tmp_path)))
    assert "enclosing-repo-unpushed:1" in r["warnings"]
    got = names(Path(r["zip"]))
    assert "project/c.txt" in got
    assert not any("/.git/" in n for n in got)
    enc = manifest_of(Path(r["zip"]))["git"]["enclosing"]
    assert enc["origin"] == str(bare) and enc["head_branch"] == "main"
    assert enc["head_commit"] == git(repo, "rev-parse", "HEAD")


def test_memory_from_repo_root(machine, tmp_path):
    env = machine("a")
    repo = init_repo(tmp_path / "repo")
    launch = repo / "pkg" / "app"
    write(launch / "main.py", "x")
    make_session(env, launch, SID)
    projects = env.claude_dir / "projects"
    write(projects / encode_folder_name(str(repo)) / "memory" / "MEMORY.md", "repo memory")
    write(projects / encode_folder_name(str(launch)) / "memory" / "decoy.md", "launch memory")

    d = export_dry_run(env, opts())
    assert d["session"]["memory_folder"] == str(projects / encode_folder_name(str(repo)) / "memory")

    r = run_export(env, opts(out=out_zip(tmp_path)))
    z = Path(r["zip"])
    got = names(z)
    assert member(z, "claude/memory/MEMORY.md") == b"repo memory"
    assert "claude/memory/decoy.md" not in got
    s = manifest_of(z)["source"]
    assert os.path.samefile(s["memory_root"], repo)
    assert s["memory_folder_name"] == encode_folder_name(str(repo))
    assert s["folder_name"] == encode_folder_name(str(launch))


def test_memory_falls_back_to_launch_folder(machine, tmp_path):
    env = machine("a")
    repo = init_repo(tmp_path / "repo")
    launch = repo / "pkg"
    write(launch / "main.py", "x")
    make_session(env, launch, SID)
    write(env.claude_dir / "projects" / encode_folder_name(str(launch)) / "memory" / "m.md", "m")
    r = run_export(env, opts(out=out_zip(tmp_path)))
    assert "claude/memory/m.md" in names(Path(r["zip"]))
    assert manifest_of(Path(r["zip"]))["source"]["memory_folder_name"] == encode_folder_name(str(launch))


# --------------------------------------------------------------------------- outside files


def test_external_file_and_dir_relocated(machine, tmp_path):
    env = machine("a")
    launch = project(tmp_path)
    make_session(env, launch, SID)
    notes = write(tmp_path / "outside" / "notes.md", "notes")
    scratch = tmp_path / "outside" / "scratchpad"
    write(scratch / "spike" / "make_copy.py", "copy")
    write(scratch / ".venv" / "pyvenv.cfg", "home = x")  # walked like the project

    o = opts(out=out_zip(tmp_path), include_external=[notes, scratch])
    d = export_dry_run(env, o)
    expected = [
        {"old_abs": str(notes), "new_rel": "session-files\\notes.md"},
        {"old_abs": str(scratch), "new_rel": "session-files\\scratchpad"},
    ]
    assert d["relocations"] == expected

    r = run_export(env, o)
    got = names(Path(r["zip"]))
    assert "project/session-files/notes.md" in got
    assert "project/session-files/scratchpad/spike/make_copy.py" in got
    assert not any(".venv" in n for n in got)
    assert r["relocations"] == expected
    assert manifest_of(Path(r["zip"]))["relocations"] == expected
    assert member(Path(r["zip"]), "project/session-files/notes.md") == b"notes"


def test_session_files_name_clash(machine, tmp_path):
    env = machine("a")
    launch = project(tmp_path)
    write(launch / "session-files" / "keep.txt", "the project's own")
    make_session(env, launch, SID)
    o = tmp_path / "outside"
    items = [write(o / "a" / "notes.md"), write(o / "b" / "notes.md"), write(o / "c" / "Notes.md")]
    write(o / "x" / "data" / "1.txt")
    write(o / "y" / "data" / "2.txt")
    items += [o / "x" / "data", o / "y" / "data"]

    r = run_export(env, opts(out=out_zip(tmp_path), include_external=items))
    got = names(Path(r["zip"]))
    assert "project/session-files/keep.txt" in got
    assert [x["new_rel"] for x in r["relocations"]] == [
        "session-files-2\\notes.md",
        "session-files-2\\notes-2.md",
        "session-files-2\\Notes-3.md",
        "session-files-2\\data",
        "session-files-2\\data-2",
    ]
    for n in ("notes.md", "notes-2.md", "Notes-3.md", "data/1.txt", "data-2/2.txt"):
        assert f"project/session-files-2/{n}" in got


def test_external_inside_project_not_relocated(machine, tmp_path):
    env = machine("a")
    launch = project(tmp_path)
    make_session(env, launch, SID)
    r = run_export(env, opts(out=out_zip(tmp_path), include_external=[launch / "a.py"]))
    assert r["relocations"] == []
    assert {"path": str(launch / "a.py"), "reason": "inside-project"} in r["excluded"]
    assert names(Path(r["zip"])).count("project/a.py") == 1


# --------------------------------------------------------------------------- unreadable


def test_locked_file_stops_export(machine, tmp_path):
    env = machine("a")
    launch = project(tmp_path)
    locked = write(launch / "book.xlsx", "PK fake workbook")
    make_session(env, launch, SID)
    out = out_zip(tmp_path)

    with exclusive_lock(locked):
        d = export_dry_run(env, opts(out=out))
        assert d["project"]["unreadable"] == ["book.xlsx"]
        with pytest.raises(ExportError) as ei:
            run_export(env, opts(out=out))
    assert str(ei.value) == "unreadable files"
    assert ei.value.details == [str(locked)]
    leftovers = list(out.parent.iterdir()) if out.parent.exists() else []
    assert [p for p in leftovers if p.suffix in (".zip", ".partial")] == []


def test_locked_claude_file_stops_export(machine, tmp_path):
    env = machine("a")
    launch = project(tmp_path)
    make_session(env, launch, SID)
    todo = write(env.claude_dir / "todos" / f"{SID}-agent-{SID}.json", "[]")
    with exclusive_lock(todo):
        with pytest.raises(ExportError) as ei:
            run_export(env, opts(out=out_zip(tmp_path)))
    assert ei.value.details == [str(todo)]


def test_skip_unreadable_proceeds(machine, tmp_path):
    env = machine("a")
    launch = project(tmp_path)
    locked = write(launch / "book.xlsx", "PK fake workbook")
    make_session(env, launch, SID)

    with exclusive_lock(locked):
        r = run_export(env, opts(out=out_zip(tmp_path), skip_unreadable=True))
    got = names(Path(r["zip"]))
    assert "project/book.xlsx" not in got and "project/a.py" in got
    assert {"path": "project/book.xlsx", "reason": "unreadable"} in r["excluded"]
    assert "unreadable-skipped:1" in r["warnings"]


def test_file_locked_during_zip_is_unreadable(machine, tmp_path, monkeypatch):
    """A file that passes the pre-scan but is locked by the time it is zipped: stop, or (with
    skip_unreadable) start the zip again without it. Never a broken or partial zip."""
    env = machine("a")
    launch = project(tmp_path)
    make_session(env, launch, SID)
    real_add = exporter.ZipBuilder.add_file
    victim = launch / "sub" / "b.txt"

    def lock_then_add(self, src, arcname, kind):
        if arcname == "project/sub/b.txt" and not locks:
            locks.append(exclusive_lock(victim).__enter__())
        return real_add(self, src, arcname, kind)

    monkeypatch.setattr(exporter.ZipBuilder, "add_file", lock_then_add)
    for skip in (False, True):
        locks: list[exclusive_lock] = []
        try:
            if not skip:
                with pytest.raises(ExportError) as ei:
                    run_export(env, opts(out=out_zip(tmp_path)))
                assert str(ei.value) == "unreadable files"
                assert ei.value.details == [str(victim)]
                assert not any(out_zip(tmp_path).parent.glob("*.partial"))
                assert not out_zip(tmp_path).exists()
            else:
                r = run_export(env, opts(out=out_zip(tmp_path), skip_unreadable=True))
                assert "project/sub/b.txt" not in names(Path(r["zip"]))
                assert "project/a.py" in names(Path(r["zip"]))
                assert {"path": "project/sub/b.txt", "reason": "unreadable"} in r["excluded"]
                assert "unreadable-skipped:1" in r["warnings"]
        finally:
            for lk in locks:
                lk.__exit__(None, None, None)


def test_write_failure_is_not_reported_as_unreadable(machine, tmp_path, monkeypatch):
    env = machine("a")
    launch = project(tmp_path)
    make_session(env, launch, SID)

    def disk_full(self, src, arcname, kind):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(exporter.ZipBuilder, "add_file", disk_full)
    with pytest.raises(ExportError, match="cannot write the zip") as ei:
        run_export(env, opts(out=out_zip(tmp_path), skip_unreadable=True))
    assert ei.value.details == [f"the disk is full ({out_zip(tmp_path).drive})"]  # I6: plain words
    assert list(out_zip(tmp_path).parent.iterdir()) == []


def missing_drive() -> str:
    for letter in "QRSTUVWXYZJKLMNOP":
        if not os.path.exists(f"{letter}:\\"):
            return f"{letter}:"
    pytest.skip("every drive letter is in use")


def test_out_on_a_missing_drive_is_a_plain_error(machine, tmp_path):
    """I6: --out on a drive that is not there was a raw FileNotFoundError ([WinError 3] ... '\\\\?\\Q:\\')."""
    env = machine("a")
    launch = project(tmp_path)
    make_session(env, launch, SID, two_turn_records(launch))
    drive = missing_drive()
    with pytest.raises(ExportError) as ei:
        run_export(env, opts(out=Path(f"{drive}\\handoff\\s.zip"), cut="last-prompt"))
    assert str(ei.value) == "cannot write the zip"
    assert ei.value.details == [f"the drive {drive} is not there (removed, or never connected)"]
    assert not (env.claude_dir / "session-transfer").exists()  # no export note for a zip never written


@pytest.mark.parametrize("where", ["create", "rename"])
def test_output_access_denied_is_a_plain_error(machine, tmp_path, monkeypatch, where):
    """I6: the .partial cannot be created (a protected folder), or the finished zip cannot be renamed into place.
    Either way: ExportError with a plain reason, no zip and no .partial left."""
    env = machine("a")
    launch = project(tmp_path)
    make_session(env, launch, SID)
    denied = OSError(13, "Access is denied", "x", 5)  # a PermissionError with winerror 5
    if where == "create":
        def refuse(self, zip_path):
            raise denied
        monkeypatch.setattr(exporter.ZipBuilder, "__init__", refuse)
    else:
        def refuse(src, dst):
            raise denied
        monkeypatch.setattr("session_transfer.archive.replace_with_retry", refuse)
    out = out_zip(tmp_path)
    with pytest.raises(ExportError, match="cannot write the zip") as ei:
        run_export(env, opts(out=out))
    assert ei.value.details == [f"access to {out.parent} is denied (a read-only or protected folder)"]
    assert list(out.parent.iterdir()) == []


def test_write_reason_words(tmp_path):
    """I6: each kind of output failure in plain words."""
    out = tmp_path / "out" / "s.zip"
    reason = exporter.write_reason
    assert reason(OSError(28, "No space left on device", "x", 112), out) == f"the disk is full ({out.drive})"
    assert reason(OSError(22, "not ready", "x", 21), out) == f"the drive {out.drive} is not ready (no disk in it?)"
    assert reason(OSError(13, "write protected", "x", 19), out) == f"the drive {out.drive} is write-protected"
    assert reason(OSError(13, "in use", "x", 32), out) == "another program has s.zip or its folder open"
    assert reason(FileNotFoundError(2, "gone"), out) == f"the folder {out.parent} does not exist and could not be created"
    assert reason(OSError(5, "Input/output error"), out) == f"Input/output error ({out.parent})"


def test_long_path_in_project(machine, tmp_path):
    env = machine("a")
    launch = project(tmp_path)
    deep = launch.joinpath("node_modules", *(f"{c}" * 50 for c in "abcde"))
    os.makedirs(lp(deep))
    with open(lp(deep / "index.js"), "wb") as f:
        f.write(b"deep")
    assert len(str(deep / "index.js")) > 300
    make_session(env, launch, SID)

    r = run_export(env, opts(out=out_zip(tmp_path)))
    arc = "project/" + (deep / "index.js").relative_to(launch).as_posix()
    assert member(Path(r["zip"]), arc) == b"deep"


# --------------------------------------------------------------------------- cut and note


def test_cut_mode_auto_uses_env(machine, tmp_path, monkeypatch):
    env = machine("a")
    launch = project(tmp_path)
    make_session(env, launch, SID, two_turn_records(launch))

    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", SID)
    r = run_export(env, opts(out=out_zip(tmp_path, "live.zip")))
    assert r["cut_after_uuid"] == "u-4"
    body = member(Path(r["zip"]), f"claude/transcript/{SID}.jsonl")
    assert b'"u-4"' in body and b'"u-5"' not in body
    assert manifest_of(Path(r["zip"]))["source"]["cut_mode"] == "last-prompt"
    assert r["export_note"] is not None

    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "some-other-session")
    r = run_export(env, opts(out=out_zip(tmp_path, "other.zip")))
    assert r["cut_after_uuid"] == "u-6"
    assert manifest_of(Path(r["zip"]))["source"]["cut_mode"] == "end"
    assert r["export_note"] is None


def test_dry_run_never_opens_cloud_only_files(machine, tmp_path, cloud_only):
    """I7: the dry run's readability check would download a OneDrive file that is only in the cloud. It reads the
    attributes from the directory listing (or lstat) instead, never opens the file, and counts it; the export
    reads it, since the user chose to include it."""
    env = machine("a")
    launch = project(tmp_path)
    big = write(launch / "data" / "report.xlsx", "x" * 5000)
    ext = write(tmp_path / "outside" / "notes.docx", "y" * 300)
    make_session(env, launch, SID)
    spy = cloud_only(big, ext)

    dry = export_dry_run(env, opts(include_external=[ext]))
    assert spy.opened == []
    assert (dry["project"]["cloud_only"], dry["project"]["cloud_only_bytes"]) == (1, 5000)
    assert dry["cloud_only"] == {"files": 2, "bytes": 5300}
    assert dry["unreadable"] == [] and dry["project"]["unreadable"] == []
    assert dry["project"]["files"] == 3 and dry["project"]["bytes"] == len("print('a')\n") + 3 + 5000

    r = run_export(env, opts(out=out_zip(tmp_path), include_external=[ext]))
    assert spy.opened  # read, so downloaded: what the user chose
    assert member(Path(r["zip"]), "project/data/report.xlsx") == b"x" * 5000
    assert member(Path(r["zip"]), "project/session-files/notes.docx") == b"y" * 300


def test_dry_run_and_result_report_the_cut(machine, tmp_path):
    """R52: the dry run and the export result say what the zip's transcript holds: lines kept of the total,
    the newest kept prompt's time, and the human prompts after the export request."""
    env = machine("a")
    launch = project(tmp_path)
    make_session(env, launch, SID, two_turn_records(launch))  # 12 lines; the request u-5 is line 10
    want = {"kept_lines": 10, "total_lines": 12, "last_kept_prompt_time": TS, "human_prompts_after_cut": 0}
    assert export_dry_run(env, opts(cut="last-prompt"))["cut"] == want
    assert run_export(env, opts(out=out_zip(tmp_path), cut="last-prompt"))["cut"] == want
    assert run_export(env, opts(out=out_zip(tmp_path, "end.zip"), cut="end"))["cut"] == \
        {"kept_lines": 12, "total_lines": 12, "last_kept_prompt_time": TS, "human_prompts_after_cut": 0}


def test_export_note_written(machine, tmp_path):
    env = machine("a")
    launch = project(tmp_path)
    make_session(env, launch, SID, two_turn_records(launch))
    notes = env.claude_dir / "session-transfer" / "exports"

    r = run_export(env, opts(out=out_zip(tmp_path), cut="last-prompt"))
    files = list(notes.iterdir())
    assert len(files) == 1 and re.fullmatch(rf"{SID}-\d{{14}}\.json", files[0].name)
    assert r["export_note"] == str(files[0])
    note = json.loads(files[0].read_text(encoding="utf-8"))
    assert set(note) == {"sid", "cut_after_uuid", "export_prompt_uuid", "export_prompt_id", "exported_at",
                         "zip_name"}
    assert note["sid"] == SID
    assert note["cut_after_uuid"] == "u-4"
    assert note["export_prompt_uuid"] == "u-5"
    assert note["export_prompt_id"] == "p-2"
    assert note["zip_name"] == "x.zip"
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{6}Z", note["exported_at"])

    # A second export in the same second must not overwrite the first note.
    run_export(env, opts(out=out_zip(tmp_path), cut="last-prompt"))
    assert len(list(notes.iterdir())) == 2

    # cut=end writes no note.
    r = run_export(env, opts(out=out_zip(tmp_path), cut="end"))
    assert r["export_note"] is None
    assert len(list(notes.iterdir())) == 2


def test_nothing_to_export(machine, tmp_path):
    env = machine("a")
    launch = project(tmp_path)
    make_session(env, launch, SID)  # one turn only: cutting before it leaves nothing
    with pytest.raises(ExportError, match="nothing to export"):
        run_export(env, opts(out=out_zip(tmp_path), cut="last-prompt"))
    assert not out_zip(tmp_path).exists()


def test_session_not_found(machine, tmp_path):
    env = machine("a")
    with pytest.raises(ExportError, match="session not found"):
        export_dry_run(env, opts("no-such-session"))


def test_half_written_last_line(machine, tmp_path):
    env = machine("a")
    launch = project(tmp_path)
    t = make_session(env, launch, SID)
    with open(t, "ab") as f:
        f.write(b'{"type":"assistant","uuid":"u-half"')
    r = run_export(env, opts(out=out_zip(tmp_path)))
    body = member(Path(r["zip"]), f"claude/transcript/{SID}.jsonl")
    assert b"u-half" not in body and body.endswith(b"\n")


# --------------------------------------------------------------------------- output


def test_second_export_new_name(machine, tmp_path):
    env = machine("a")
    launch = project(tmp_path)
    make_session(env, launch, SID)
    out = out_zip(tmp_path)
    zips = [Path(run_export(env, opts(out=out))["zip"]) for _ in range(3)]
    assert [z.name for z in zips] == ["x.zip", "x-2.zip", "x-3.zip"]
    assert all(z.is_file() for z in zips)
    # A leftover .partial also reserves its name.
    (out.parent / "x-4.partial").write_bytes(b"")
    assert Path(run_export(env, opts(out=out))["zip"]).name == "x-5.zip"


def test_default_output_on_desktop(machine, tmp_path):
    env = machine("a")
    launch = project(tmp_path)
    make_session(env, launch, SID)
    r = run_export(env, opts())
    z = Path(r["zip"])
    assert z.parent == env.home / "Desktop"
    assert re.fullmatch(r"claude-session-myproj-my-session-\d{8}-\d{4}\.zip", z.name)


def test_default_output_uses_the_real_desktop(machine, monkeypatch, tmp_path):
    """R32: the Desktop is where Windows says, which OneDrive may have moved out of the profile."""
    env = machine("a")
    launch = project(tmp_path)
    make_session(env, launch, SID)
    desktop = tmp_path / "OneDrive - Bastionpoint Technology LLC" / "Desktop"
    asked = []
    monkeypatch.setattr(exporter, "known_folder", lambda name, home: asked.append((name, home)) or desktop)
    dry = export_dry_run(env, opts())
    assert Path(dry["out"]).parent == desktop and asked == [("Desktop", env.home)]
    z = Path(run_export(env, opts())["zip"])
    assert z.parent == desktop and z.is_file()
    assert not (env.home / "Desktop").exists()


def test_output_zip_inside_project_excluded(machine, tmp_path):
    env = machine("a")
    launch = project(tmp_path)
    make_session(env, launch, SID)
    r = run_export(env, opts(out=launch / "handoff.zip"))
    got = names(Path(r["zip"]))
    assert "project/a.py" in got
    assert not any(n.startswith("project/handoff") for n in got)


def test_size_warning(machine, tmp_path, monkeypatch):
    env = machine("a")
    launch = project(tmp_path)
    make_session(env, launch, SID)
    r = run_export(env, opts(out=out_zip(tmp_path, "small.zip")))
    assert "over-4gb" not in r["warnings"]
    monkeypatch.setattr(exporter, "WARN_BYTES", 10)
    r = run_export(env, opts(out=out_zip(tmp_path, "big.zip")))
    assert "over-4gb" in r["warnings"]


def test_verification_failure_removes_zip(machine, tmp_path, monkeypatch):
    env = machine("a")
    launch = project(tmp_path)
    make_session(env, launch, SID, two_turn_records(launch))

    def broken(path, *a, **kw):
        raise UnsafeZipError("simulated")

    monkeypatch.setattr(exporter, "validate_zip", broken)
    with pytest.raises(ExportError, match="verification failed"):
        run_export(env, opts(out=out_zip(tmp_path), cut="last-prompt"))
    assert list(out_zip(tmp_path).parent.iterdir()) == []
    assert not (env.claude_dir / "session-transfer").exists()  # no note for a failed export


# --------------------------------------------------------------------------- paths and names


def test_onedrive_style_launch_folder(machine, tmp_path):
    env = machine("a")
    od = tmp_path / "OneDrive - Bastionpoint Technology LLC"
    launch = od / "Mike's Projects" / "Café notes"
    write(launch / "Résumé draft.md", "cv")
    write(launch / "sub dir" / "it's here.txt", "q")
    ext = write(od / "Shared - it's" / "plan v2.md", "plan")
    make_session(env, launch, SID)

    d = export_dry_run(env, opts(include_external=[ext]))
    assert d["session"]["launch_folder"] == str(launch)
    assert d["project"]["files"] == 2

    r = run_export(env, opts(out=out_zip(tmp_path, "Mike's export.zip"), include_external=[ext]))
    z = Path(r["zip"])
    got = names(z)
    assert "project/Résumé draft.md" in got
    assert "project/sub dir/it's here.txt" in got
    assert "project/session-files/plan v2.md" in got
    with zipfile.ZipFile(z) as zf:
        assert zf.getinfo("project/Résumé draft.md").flag_bits & 0x800  # UTF-8 name flag
    s = manifest_of(z)["source"]
    assert s["launch_folder"] == str(launch)
    assert s["folder_name"] == encode_folder_name(str(launch))
    assert r["relocations"] == [{"old_abs": str(ext), "new_rel": "session-files\\plan v2.md"}]


def test_unsafe_names_excluded(machine, tmp_path):
    env = machine("a")
    launch = project(tmp_path)
    write(launch / "draft~1.md", "looks like an 8.3 alias")
    write(launch / "old~2" / "x.txt", "inside an unsafe folder")
    make_session(env, launch, SID)

    r = run_export(env, opts(out=out_zip(tmp_path)))
    got = names(Path(r["zip"]))
    assert "project/a.py" in got
    assert not any("~" in n for n in got)
    reasons = {e["path"]: e["reason"] for e in r["excluded"]}
    assert reasons["project/draft~1.md"].startswith("unsafe-name: ")
    assert reasons["project/old~2"].startswith("unsafe-name: ")


def test_junction_skipped(machine, tmp_path):
    env = machine("a")
    launch = project(tmp_path)
    target = write(tmp_path / "elsewhere" / "secret.txt", "s").parent
    link = launch / "linked"
    res = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], capture_output=True, text=True)
    if res.returncode != 0:
        pytest.skip("cannot create junction")
    make_session(env, launch, SID)

    d = export_dry_run(env, opts())
    assert d["project"]["reparse_points"] == ["linked"]
    r = run_export(env, opts(out=out_zip(tmp_path)))
    assert not any(n.startswith("project/linked") for n in names(Path(r["zip"])))
    assert {"path": "project/linked", "reason": "reparse-point"} in r["excluded"]


def _assert_forced_session_only(env, tmp_path, name: str) -> None:
    d = export_dry_run(env, opts())
    assert d["project"]["included"] is False
    assert d["project"]["reason"] == "home-or-drive-root"
    assert d["project"]["files"] == 0 and d["repos"] == []
    assert "home-or-drive-root" in d["warnings"]
    r = run_export(env, opts(out=out_zip(tmp_path, name)))
    assert not any(n.startswith("project/") for n in names(Path(r["zip"])))
    assert "home-or-drive-root" in r["warnings"]
    assert manifest_of(Path(r["zip"]))["options"]["session_only"] is True


@pytest.mark.parametrize("upper", [False, True])
def test_launch_above_home_forces_session_only(machine, tmp_path, upper):
    """Ruling R14: a C:\\Users-like launch folder would zip the private profile."""
    env = machine("a")
    write(env.home / "work.txt", "w")
    launch = env.home.parent  # .../a/Users
    if upper:  # compared case-insensitively
        launch = Path(str(launch).upper())
    make_session(env, launch, SID)
    _assert_forced_session_only(env, tmp_path, f"above-home-{upper}.zip")


@pytest.mark.parametrize("which", ["ancestor", "equal"])
def test_launch_above_claude_dir_forces_session_only(machine, tmp_path, which):
    """Ruling R14: CLAUDE_CONFIG_DIR outside home; a launch folder at or above it is forced too."""
    base = machine("a")
    cfg = tmp_path / "cfg"
    env = replace(base, claude_dir=cfg / "claude-config")
    for sub in ("projects", "file-history", "todos", "tasks", "plans", "paste-cache"):
        (env.claude_dir / sub).mkdir(parents=True, exist_ok=True)
    write(cfg / "notes.txt", "n")
    launch = cfg if which == "ancestor" else env.claude_dir
    make_session(env, launch, SID)
    _assert_forced_session_only(env, tmp_path, f"above-claude-{which}.zip")


def test_sibling_of_home_not_forced(machine, tmp_path):
    """A sibling of home, or a folder whose name is only a string prefix of home's path, is zipped."""
    env = machine("a")
    for i, launch in enumerate([env.home.parent / "other", env.home.parent.with_name("Us")]):
        write(launch / "c.txt", "c")
        sid = f"{SID[:-1]}{i}"
        make_session(env, launch, sid)
        d = export_dry_run(env, opts(sid))
        assert d["project"]["included"] is True, launch
        assert "home-or-drive-root" not in d["warnings"]
        r = run_export(env, opts(sid, out=out_zip(tmp_path, f"sibling{i}.zip")))
        assert "project/c.txt" in names(Path(r["zip"]))


def test_outside_folder_containing_claude_dir_excluded(machine, tmp_path):
    """An outside folder that contains the Claude dir is private: nothing of it is zipped."""
    base = machine("a")
    cfg = tmp_path / "cfg"
    env = replace(base, claude_dir=cfg / "claude-config")
    for sub in ("projects", "file-history", "todos", "tasks", "plans", "paste-cache"):
        (env.claude_dir / sub).mkdir(parents=True, exist_ok=True)
    seed_private(env)
    write(cfg / "notes.txt", "n")
    launch = project(tmp_path)
    make_session(env, launch, SID)
    r = run_export(env, opts(out=out_zip(tmp_path), include_external=[cfg]))
    assert {"path": str(cfg), "reason": "private-profile"} in r["excluded"]
    assert r["relocations"] == []
    assert not any(n.startswith("project/session-files") for n in names(Path(r["zip"])))
    assert_no_private(Path(r["zip"]))


# --------------------------------------------------------------------------- private profile (review fix 1)

FORBIDDEN = (".credentials.json", "sessions/", "session-env/", "shell-snapshots/", ".claude.json")
# A unique marker in every private file of the fake machine: no zip entry may contain one.
PRIVATE_FILES = {
    "MARK-CREDENTIALS": lambda env: env.claude_dir / ".credentials.json",
    "MARK-SESSIONS": lambda env: env.claude_dir / "sessions" / "123.json",
    "MARK-SESSION-ENV": lambda env: env.claude_dir / "session-env" / "x.txt",
    "MARK-SHELL-SNAPSHOT": lambda env: env.claude_dir / "shell-snapshots" / "s.sh",
    "MARK-CFG-CLAUDE-JSON": lambda env: env.claude_dir / ".claude.json",
    "MARK-HOME-CLAUDE-JSON": lambda env: env.home / ".claude.json",
    "MARK-HOME-JSON-BACKUP": lambda env: env.home / ".claude.json.backup",
    "MARK-COOKIES": lambda env: env.home / "AppData" / "Roaming" / "cookies.db",
}


def seed_private(env) -> None:
    for marker, where in PRIVATE_FILES.items():
        write(where(env), f'{{"secret": "{marker}"}}')


def assert_no_private(zip_path: Path) -> None:
    with zipfile.ZipFile(zip_path) as zf:
        for zi in zf.infolist():
            assert not any(f in zi.filename for f in FORBIDDEN), zi.filename
            data = zf.read(zi)
            leaked = [m for m in PRIVATE_FILES if m.encode() in data]
            assert not leaked, f"{zi.filename} holds {leaked}"


def admin_share(p: Path) -> Path:
    """The same path through the \\\\localhost\\C$ admin share; skips the test if that isn't reachable."""
    s = str(p)
    alias = Path(f"\\\\localhost\\{s[0]}$" + s[2:])
    if not os.path.exists(alias):
        pytest.skip("admin share not reachable")
    return alias


def junction(link: Path, target: Path) -> Path:
    res = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], capture_output=True, text=True)
    if res.returncode != 0:
        pytest.skip(f"cannot create junction: {res.stderr.strip()}")
    return link


def test_p1_claude_dir_junction_into_launch(machine, tmp_path):
    """~/.claude is a junction to <launch>\\claude: the launch folder holds the Claude dir."""
    env = machine("a")
    launch = project(tmp_path)
    shutil.rmtree(env.claude_dir)
    real = launch / "claude"
    for sub in ("projects", "file-history", "todos", "tasks", "plans", "paste-cache"):
        (real / sub).mkdir(parents=True)
    junction(env.claude_dir, real)
    seed_private(env)
    make_session(env, launch, SID)

    d = export_dry_run(env, opts())
    assert d["project"]["included"] is False and d["project"]["reason"] == "home-or-drive-root"
    r = run_export(env, opts(out=out_zip(tmp_path)))
    assert not any(n.startswith("project/") for n in names(Path(r["zip"])))
    assert_no_private(Path(r["zip"]))


def test_claude_json_symlinked_into_project_pruned(machine, tmp_path):
    """~/.claude.json kept in a dotfiles project via a symlink: the project is zipped without it."""
    env = machine("a")
    launch = project(tmp_path)
    target = write(launch / "dot-claude.json", '{"secret": "MARK-HOME-CLAUDE-JSON"}')
    try:
        os.symlink(target, env.home / ".claude.json")
    except OSError as e:
        pytest.skip(f"cannot create a file symlink here: {e}")
    make_session(env, launch, SID)
    r = run_export(env, opts(out=out_zip(tmp_path)))
    got = names(Path(r["zip"]))
    assert "project/a.py" in got and "project/dot-claude.json" not in got
    assert {"path": "project/dot-claude.json", "reason": "private-profile"} in r["excluded"]
    assert_no_private(Path(r["zip"]))


def test_p1b_claude_children_linked_into_project(machine, tmp_path):
    """The Claude dir is real, but sessions, session-env, shell-snapshots and .credentials.json are
    links into the project: the project is zipped without their targets."""
    env = machine("a")
    launch = project(tmp_path)
    write(launch / "sess" / "123.json", '{"secret": "MARK-SESSIONS"}')
    write(launch / "senv" / "x.txt", "MARK-SESSION-ENV")
    write(launch / "snaps" / "s.sh", "MARK-SHELL-SNAPSHOT")
    creds = write(launch / "creds.json", '{"secret": "MARK-CREDENTIALS"}')
    junction(env.claude_dir / "sessions", launch / "sess")
    junction(env.claude_dir / "session-env", launch / "senv")
    junction(env.claude_dir / "shell-snapshots", launch / "snaps")
    try:
        os.symlink(creds, env.claude_dir / ".credentials.json")
    except OSError as e:
        pytest.skip(f"cannot create a file symlink here: {e}")
    write(env.home / ".claude.json", '{"secret": "MARK-HOME-CLAUDE-JSON"}')
    make_session(env, launch, SID)

    r = run_export(env, opts(out=out_zip(tmp_path)))
    got = names(Path(r["zip"]))
    assert "project/a.py" in got
    for rel in ("sess", "senv", "snaps", "creds.json"):
        assert {"path": f"project/{rel}", "reason": "private-profile"} in r["excluded"]
        assert not any(n.startswith(f"project/{rel}") for n in got)
    assert_no_private(Path(r["zip"]))


def test_admin_share_aliases_refused(machine, tmp_path):
    """\\\\localhost\\C$\\... names the same files. R45: a UNC outside item is refused as unsafe-path before
    any lookup (the guard's file-identity check would have caught these too)."""
    env = machine("a")
    seed_private(env)
    launch = project(tmp_path)
    make_session(env, launch, SID)
    home = admin_share(env.home)
    claude_json = admin_share(env.home / ".claude.json")
    sessions = admin_share(env.claude_dir / "sessions")
    projects = admin_share(env.claude_dir / "projects")
    users = admin_share(env.home.parent)

    r = run_export(env, opts(out=out_zip(tmp_path),
                             include_external=[home, claude_json, sessions, projects, users]))
    for item in (home, claude_json, sessions, projects, users):
        assert {"path": str(item), "reason": "unsafe-path"} in r["excluded"]
    assert r["relocations"] == []
    assert_no_private(Path(r["zip"]))


def test_hardlink_to_claude_json_refused(machine, tmp_path):
    env = machine("a")
    seed_private(env)
    launch = project(tmp_path)
    make_session(env, launch, SID)
    link = tmp_path / "elsewhere" / "hl.json"
    link.parent.mkdir()
    os.link(env.home / ".claude.json", link)
    r = run_export(env, opts(out=out_zip(tmp_path), include_external=[link]))
    assert {"path": str(link), "reason": "private-profile"} in r["excluded"]
    assert_no_private(Path(r["zip"]))


def test_r16_claude_json_backup_refused(machine, tmp_path):
    env = machine("a")
    seed_private(env)
    launch = project(tmp_path)
    make_session(env, launch, SID)
    item = env.home / ".claude.json.backup"
    r = run_export(env, opts(out=out_zip(tmp_path), include_external=[item]))
    assert {"path": str(item), "reason": "private-profile"} in r["excluded"]
    assert_no_private(Path(r["zip"]))


def test_r17_appdata_roots_refused_subfolders_allowed(machine, tmp_path):
    env = machine("a")
    seed_private(env)
    appdata = env.home / "AppData"
    roots = [appdata, appdata / "Local", appdata / "Roaming", appdata / "LocalLow"]
    for d in roots:
        d.mkdir(parents=True, exist_ok=True)
    keep = write(appdata / "Roaming" / "x" / "data.txt", "d").parent
    launch = project(tmp_path)
    make_session(env, launch, SID)

    r = run_export(env, opts(out=out_zip(tmp_path), include_external=roots))
    for d in roots:
        assert {"path": str(d), "reason": "private-profile"} in r["excluded"]
    assert r["relocations"] == []
    assert_no_private(Path(r["zip"]))
    # A subfolder is an ordinary outside folder (given on its own: an item inside a refused
    # parent is dropped too, a deferred minor).
    r = run_export(env, opts(out=out_zip(tmp_path), include_external=[keep]))
    assert r["relocations"] == [{"old_abs": str(keep), "new_rel": "session-files\\x"}]
    assert "project/session-files/x/data.txt" in names(Path(r["zip"]))
    assert_no_private(Path(r["zip"]))
    # The AppData roots are refused by identity too.
    r = run_export(env, opts(out=out_zip(tmp_path), include_external=[admin_share(appdata)]))
    assert r["relocations"] == []
    assert_no_private(Path(r["zip"]))


def test_p2_claude_json_as_outside_item(machine, tmp_path):
    env = machine("a")
    seed_private(env)
    launch = project(tmp_path)
    make_session(env, launch, SID)
    item = env.home / ".claude.json"
    r = run_export(env, opts(out=out_zip(tmp_path), include_external=[item]))
    assert {"path": str(item), "reason": "private-profile"} in r["excluded"]
    assert r["relocations"] == []
    assert_no_private(Path(r["zip"]))


def test_p3_home_and_its_ancestor_as_outside_items(machine, tmp_path):
    env = machine("a")
    seed_private(env)
    write(env.home / "AppData" / "Roaming" / "cookies.db", "cookies")
    launch = project(tmp_path)
    make_session(env, launch, SID)
    items = [env.home, env.home.parent]
    r = run_export(env, opts(out=out_zip(tmp_path), include_external=items))
    for item in items:
        assert {"path": str(item), "reason": "private-profile"} in r["excluded"]
    assert r["relocations"] == []
    got = names(Path(r["zip"]))
    assert not any("cookies.db" in n for n in got)
    assert_no_private(Path(r["zip"]))


def test_p4_outside_junction_to_claude_dir(machine, tmp_path):
    env = machine("a")
    seed_private(env)
    launch = project(tmp_path)
    make_session(env, launch, SID)
    to_claude = junction(tmp_path / "claude-link", env.claude_dir)
    to_sessions = junction(tmp_path / "sessions-link", env.claude_dir / "sessions")
    to_projects = junction(tmp_path / "projects-link", env.claude_dir / "projects")
    r = run_export(env, opts(out=out_zip(tmp_path), include_external=[to_claude, to_sessions, to_projects]))
    assert {"path": str(to_claude), "reason": "private-profile"} in r["excluded"]
    assert {"path": str(to_sessions), "reason": "private-profile"} in r["excluded"]
    assert {"path": str(to_projects), "reason": "claude-dir"} in r["excluded"]
    assert r["relocations"] == []
    assert_no_private(Path(r["zip"]))


def test_p5_launch_folder_junction_to_home(machine, tmp_path):
    env = machine("a")
    seed_private(env)
    write(env.home / "work.txt", "w")
    launch = junction(tmp_path / "home-link", env.home)
    make_session(env, launch, SID)

    d = export_dry_run(env, opts())
    assert d["project"]["included"] is False and d["project"]["reason"] == "home-or-drive-root"
    assert "home-or-drive-root" in d["warnings"]
    r = run_export(env, opts(out=out_zip(tmp_path)))
    assert not any(n.startswith("project/") for n in names(Path(r["zip"])))
    assert_no_private(Path(r["zip"]))


def test_outside_junction_to_normal_folder_is_walked(machine, tmp_path):
    """An outside item that is a junction to an ordinary folder: the user picked it, so it is zipped."""
    env = machine("a")
    launch = project(tmp_path)
    make_session(env, launch, SID)
    target = write(tmp_path / "data" / "real" / "rows.csv", "1,2").parent
    link = junction(tmp_path / "data-link", target)
    r = run_export(env, opts(out=out_zip(tmp_path), include_external=[link]))
    assert "project/session-files/data-link/rows.csv" in names(Path(r["zip"]))
    assert r["relocations"] == [{"old_abs": str(link), "new_rel": "session-files\\data-link"}]


LATER = "2099-01-01T00:00:00.000Z"  # after any export note's exported_at


def said(launch: Path, role: str, uuid: str, parent: str, content, ts: str = TS, **kw) -> dict:
    return {"type": role, "uuid": uuid, "parentUuid": parent, "sessionId": SID, "cwd": str(launch),
            "timestamp": ts, **kw, "message": {"role": role, "content": content}}


def skill(launch: Path, uuid: str, parent: str, ts: str = TS) -> dict:
    return said(launch, "assistant", uuid, parent, [{"type": "tool_use", "id": f"toolu_{uuid}", "name": "Skill",
                                                      "input": {"skill": "session-transfer:session-export"}}], ts)


def zipped_uuids(zip_path: Path) -> list[str]:
    lines = member(zip_path, f"claude/transcript/{SID}.jsonl").splitlines()
    return [r["uuid"] for r in map(json.loads, lines) if "uuid" in r]


def test_export_asked_for_mid_turn_keeps_the_turns_work(machine, tmp_path):
    """R38: "export this" typed while Claude works arrives as a queued_command attachment inside the running
    turn. The cut is at that message, not before the turn's prompt, so the turn's work is kept."""
    env = machine("a")
    launch = project(tmp_path)
    recs = default_records(launch, SID) + [
        said(launch, "assistant", "u-4", "u-3", [{"type": "text", "text": "Done."}]),
        said(launch, "user", "u-5", "u-4", "refactor the parser", promptId="p-2"),
        said(launch, "assistant", "u-6", "u-5", [{"type": "tool_use", "id": "toolu_e", "name": "Edit",
                                                  "input": {"file_path": str(launch / "a.py")}}]),
        said(launch, "user", "u-7", "u-6", [{"type": "tool_result", "tool_use_id": "toolu_e", "content": "ok"}],
             promptId="p-2"),
        {"type": "attachment", "uuid": "q-1", "parentUuid": "u-7", "sessionId": SID, "timestamp": TS,
         "attachment": {"type": "queued_command", "prompt": "export this for Bob", "commandMode": "prompt",
                        "origin": {"kind": "human"}, "humanTurn": True, "timestamp": TS}},
        skill(launch, "u-8", "q-1"),
        said(launch, "user", "u-9", "u-8", "skill body", promptId="p-2", isMeta=True),
    ]
    make_session(env, launch, SID, recs)
    r = run_export(env, opts(out=out_zip(tmp_path), cut="last-prompt"))
    assert zipped_uuids(Path(r["zip"])) == ["u-1", "u-2", "u-3", "u-4", "u-5", "u-6", "u-7"]
    note = json.loads(Path(r["export_note"]).read_text(encoding="utf-8"))
    assert (note["export_prompt_uuid"], note["export_prompt_id"], note["cut_after_uuid"]) == ("q-1", "p-2", "u-7")


def test_second_export_without_skill_call_keeps_later_work(machine, tmp_path):
    """R39: the skill was invoked for a first export, which finished (its note). Later work and a second
    export asked for in the chat, without a new Skill call: the cut is at that request, not back at the
    first export, so the later work is in the zip."""
    env = machine("a")
    launch = project(tmp_path)
    recs = default_records(launch, SID) + [
        said(launch, "assistant", "u-4", "u-3", [{"type": "text", "text": "Done."}]),
        said(launch, "user", "u-5", "u-4", "export this", promptId="p-2"),
        skill(launch, "u-6", "u-5"),
    ]
    path = make_session(env, launch, SID, recs)
    first = run_export(env, opts(out=out_zip(tmp_path, "one.zip"), cut="last-prompt"))
    assert first["cut_after_uuid"] == "u-4"
    later = [
        said(launch, "user", "u-7", "u-6", "now fix the other bug", LATER, promptId="p-3"),
        said(launch, "assistant", "u-8", "u-7", [{"type": "tool_use", "id": "toolu_e", "name": "Edit",
                                                  "input": {"file_path": str(launch / "a.py")}}], LATER),
        said(launch, "user", "u-9", "u-8", [{"type": "tool_result", "tool_use_id": "toolu_e", "content": "ok"}],
             LATER, promptId="p-3"),
        said(launch, "user", "u-10", "u-9", "export it again", LATER, promptId="p-4"),
        said(launch, "assistant", "u-11", "u-10", [{"type": "text", "text": "Exporting."}], LATER),
    ]
    with open(path, "ab") as f:
        for rec in later:
            f.write(json.dumps(rec, separators=(",", ":")).encode("utf-8") + b"\n")

    second = run_export(env, opts(out=out_zip(tmp_path, "two.zip"), cut="last-prompt"))
    assert second["cut_after_uuid"] == "u-9"
    assert zipped_uuids(Path(second["zip"]))[-3:] == ["u-7", "u-8", "u-9"]
    # The dry run makes the same cut.
    assert export_dry_run(env, opts(cut="last-prompt"))["cut_after_uuid"] == "u-9"


def test_outside_pick_containing_project_refused(machine, tmp_path):
    """R34: a pick that is the project root or one of its ancestors would pack the project twice."""
    env = machine("a")
    launch = project(tmp_path)
    make_session(env, launch, SID)
    parent = launch.parent
    notes = write(parent / "notes.md", "beside the project")
    upper = Path(str(launch).upper())
    picks = [parent, upper, notes]

    d = export_dry_run(env, opts(include_external=picks))
    r = run_export(env, opts(out=out_zip(tmp_path), include_external=picks))
    # The refused parent does not take the sibling pick down with it.
    expected = [{"old_abs": str(notes), "new_rel": "session-files\\notes.md"}]
    assert d["relocations"] == expected and r["relocations"] == expected
    assert {"path": str(parent), "reason": "contains-project"} in r["excluded"]
    assert {"path": str(upper), "reason": "contains-project"} in r["excluded"]
    got = names(Path(r["zip"]))
    assert len(got) == len({n.casefold() for n in got})
    assert got.count("project/a.py") == 1 and "project/sub/b.txt" in got
    assert [n for n in got if n.startswith("project/session-files")] == ["project/session-files/notes.md"]

    # Session only: still refused (it would bring the project in under session-files).
    r = run_export(env, opts(out=out_zip(tmp_path, "s.zip"), include_external=[parent], session_only=True))
    assert {"path": str(parent), "reason": "contains-project"} in r["excluded"]
    assert r["relocations"] == []
    assert not any(n.startswith("project/") for n in names(Path(r["zip"])))


def test_outside_junction_to_project_or_parent_refused(machine, tmp_path):
    env = machine("a")
    launch = project(tmp_path)
    to_parent = junction(tmp_path / "work-link", launch.parent)
    to_project = junction(tmp_path / "proj-link", launch)
    keep = write(tmp_path / "outside" / "keep.txt", "k")
    recs = default_records(launch, SID) + [
        tool_use("u-7", "Glob", "u-3", path=str(to_parent), pattern="*"),
        tool_use("u-8", "Glob", "u-7", path=str(launch.parent), pattern="*"),
        tool_use("u-9", "Glob", "u-8", path=str(to_project), pattern="*"),
        tool_use("u-10", "Read", "u-9", file_path=str(keep)),
    ]
    make_session(env, launch, SID, recs)

    # Not offered in the dry run, through the junctions either.
    assert {c["path"] for c in export_dry_run(env, opts())["candidates"]} == {str(keep)}
    r = run_export(env, opts(out=out_zip(tmp_path), include_external=[to_parent, to_project]))
    assert {"path": str(to_parent), "reason": "contains-project"} in r["excluded"]
    assert {"path": str(to_project), "reason": "contains-project"} in r["excluded"]
    assert r["relocations"] == []
    got = names(Path(r["zip"]))
    assert not any(n.startswith("project/session-files") for n in got)
    assert len(got) == len({n.casefold() for n in got})


def test_p6_outside_roots_walked_like_the_project(machine, tmp_path):
    env = machine("a")
    launch = project(tmp_path)
    make_session(env, launch, SID)
    o = tmp_path / "outside"
    venv = o / "venv"
    write(venv / "pyvenv.cfg", "home = x")
    write(venv / "Lib" / "site.py", "x")
    nm = o / "node_modules"
    write(nm / "pkg" / "index.js", "js")
    dotgit = o / "repo" / ".git"
    write(dotgit / "HEAD", "ref: refs/heads/main")

    r = run_export(env, opts(out=out_zip(tmp_path), include_external=[venv, nm, dotgit],
                             no_node_modules=True, no_git=True))
    got = names(Path(r["zip"]))
    assert not any(n.startswith("project/session-files") for n in got)
    assert {"path": "project/session-files/venv", "reason": "venv"} in r["excluded"]
    assert {"path": "project/session-files/node_modules", "reason": "no-node-modules"} in r["excluded"]
    assert {"path": "project/session-files/.git", "reason": "no-git"} in r["excluded"]
    assert r["relocations"] == []

    # Without the options, node_modules and .git roots come along; a venv never does.
    r = run_export(env, opts(out=out_zip(tmp_path), include_external=[venv, nm, dotgit]))
    got = names(Path(r["zip"]))
    assert "project/session-files/node_modules/pkg/index.js" in got
    assert "project/session-files/.git/HEAD" in got
    assert not any(n.startswith("project/session-files/venv") for n in got)
    assert [x["new_rel"] for x in r["relocations"]] == ["session-files\\node_modules", "session-files\\.git"]


def test_v1b_candidates_skip_private_paths_through_links(machine, tmp_path):
    """~/.claude is a junction elsewhere; the session used the real path. Not offered either."""
    env = machine("a")
    shutil.rmtree(env.claude_dir)
    real = tmp_path / "realclaude"
    for sub in ("projects", "file-history", "todos", "tasks", "plans", "paste-cache"):
        (real / sub).mkdir(parents=True)
    junction(env.claude_dir, real)
    seed_private(env)
    launch = project(tmp_path)
    keep = write(tmp_path / "outside" / "keep.txt", "k")
    recs = default_records(launch, SID) + [
        tool_use("u-7", "Read", "u-3", file_path=str(real / ".credentials.json")),
        tool_use("u-8", "Glob", "u-7", path=str(real / "sessions"), pattern="*"),
        tool_use("u-10", "Read", "u-8", file_path=str(keep)),
    ]
    make_session(env, launch, SID, recs)
    cands = {c["path"] for c in export_dry_run(env, opts())["candidates"]}
    assert cands == {str(keep)}


def test_v1_candidates_skip_claude_json_and_home(machine, tmp_path):
    env = machine("a")
    seed_private(env)
    launch = project(tmp_path)
    keep = write(tmp_path / "outside" / "keep.txt", "k")
    recs = default_records(launch, SID) + [
        tool_use("u-7", "Edit", "u-3", file_path=str(env.home / ".claude.json"), old_string="a", new_string="b"),
        tool_use("u-8", "Glob", "u-7", path=str(env.home), pattern="*"),
        tool_use("u-9", "Read", "u-8", file_path=str(keep)),
    ]
    make_session(env, launch, SID, recs)
    cands = {c["path"] for c in export_dry_run(env, opts())["candidates"]}
    assert cands == {str(keep)}


# --------------------------------------------------------------------------- R45, R46: transcript paths are untrusted

EVIL_UNC = "\\\\attacker.invalid\\share\\PWNED"


def with_cwd(src: Path, dst: Path, old: str, new: str) -> Path:
    """Copy a zip, giving every transcript record whose cwd is `old` the cwd `new` (the manifest's size and
    hash follow). The importer maps only a cwd equal to the launch folder, so `new` survives the import."""
    arc = f"claude/transcript/{SID}.jsonl"
    with zipfile.ZipFile(src) as zin:
        manifest = json.loads(zin.read("manifest.json"))
        lines = []
        for raw in zin.read(arc).splitlines():
            obj = json.loads(raw)
            if obj.get("cwd") == old:
                obj["cwd"] = new
            lines.append(json.dumps(obj, separators=(",", ":")).encode("utf-8"))
        data = b"\n".join(lines) + b"\n"
        for f in manifest["files"]:
            if f["path"] == arc:
                f["size"], f["sha256"] = len(data), hashlib.sha256(data).hexdigest()
        dst.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(dst, "w", zipfile.ZIP_DEFLATED) as zout:
            for zi in zin.infolist():
                if zi.filename != "manifest.json":
                    zout.writestr(zi, data if zi.filename == arc else zin.read(zi))
            zout.writestr("manifest.json", json.dumps(manifest))
    return dst


def records_with_cwd(launch: Path, cwd: str) -> list[dict]:
    """default_records for launch (its tool paths), every cwd replaced by `cwd`."""
    recs = default_records(launch, SID)
    for r in recs:
        if "cwd" in r:
            r["cwd"] = cwd
    return recs


def crafted_import(machine, tmp_path, cwd: str):
    """A exports; the zip is crafted so the transcript's cwd is `cwd`; B imports it into work\\one (probe_g2).
    Returns (a, b, the folder B imported into)."""
    a, b = machine("a"), machine("b")
    launch = project(tmp_path)
    make_session(a, launch, SID)
    z = Path(run_export(a, opts(out=tmp_path / "zips" / "a.zip"))["zip"])
    crafted = with_cwd(z, tmp_path / "zips" / "evil.zip", str(launch), cwd)
    one = tmp_path / "b" / "work" / "one"
    run_import(b, crafted, one)
    return a, b, canonical_path(one)


@pytest.mark.parametrize("evil", ["unc", "local"])
def test_export_of_a_crafted_session_never_touches_the_folder_its_cwd_names(machine, tmp_path, no_touch, evil):
    """R45 (probe_g2): a session installed from a crafted zip keeps a cwd that matches no project folder. Exporting
    it back, the normal round trip, never looks at that folder, never runs git there and zips nothing from it.
    The export is session-only; the manifest keeps the path as text in launch_folder_unverified only."""
    named = init_repo(tmp_path / "b" / "Users" / "b" / "Documents" / "zz-named-by-zip")
    write(named / "passwords.txt", "hunter2")
    cwd = EVIL_UNC if evil == "unc" else str(named)
    _a, b, one = crafted_import(machine, tmp_path, cwd)
    spy = no_touch("attacker", "Documents\\zz-named-by-zip")  # the suggested zip name may hold its slug

    d = export_dry_run(b, opts())
    r = run_export(b, opts(out=out_zip(tmp_path)))

    assert spy.attempts == [] and spy.git_cwds == []  # no lookup, no git: nothing ran anywhere for the launch
    assert (d["project"]["included"], d["project"]["reason"]) == (False, "launch-folder-unverified")
    assert (d["session"]["launch_folder"], d["session"]["launch_folder_unverified"]) == (None, cwd)
    assert d["repos"] == [] and d["enclosing_repo"] is None
    for w in (d["warnings"], r["warnings"]):
        assert "launch-folder-unverified" in w and "launch-folder-guessed" not in w
    z = Path(r["zip"])
    got = names(z)
    assert f"claude/transcript/{SID}.jsonl" in got
    assert not any(n.startswith("project/") for n in got)
    assert not any(b"hunter2" in member(z, n) for n in got)
    m = manifest_of(z)
    s = m["source"]
    assert (s["launch_folder"], s["launch_folder_unverified"]) == (None, cwd)
    assert s["project_included"] is False and m["options"]["session_only"] is True
    assert s["memory_root"] is None and s["memory_folder_name"] == encode_folder_name(str(one))
    assert m["git"] == {"repos": [], "enclosing": None}


@pytest.mark.parametrize("matched", [False, True], ids=["unmatched", "matched"])
def test_unc_cwd_is_session_only_without_a_network_lookup(machine, tmp_path, no_touch, matched):
    """R45: a UNC cwd is never looked up (an SMB connection would offer the user's NTLM credentials). One that
    matches its project folder is the launch folder, but not a local one: launch-folder-unsafe."""
    env = machine("a")
    launch = project(tmp_path)
    if matched:  # the session's own folder is the UNC path's, and so are its tool paths
        make_session(env, Path(EVIL_UNC), SID)
    else:
        make_session(env, launch, SID, records_with_cwd(launch, EVIL_UNC))
    spy = no_touch("attacker.invalid")  # the session's own folder, --attacker-invalid-share-PWNED, is local

    d = export_dry_run(env, opts())
    r = run_export(env, opts(out=out_zip(tmp_path)))

    assert spy.attempts == [] and spy.git_cwds == []
    reason = "launch-folder-unsafe" if matched else "launch-folder-unverified"
    assert (d["project"]["included"], d["project"]["reason"]) == (False, reason)
    assert reason in d["warnings"] and reason in r["warnings"]
    expected = (EVIL_UNC, None) if matched else (None, EVIL_UNC)
    assert (d["session"]["launch_folder"], d["session"]["launch_folder_unverified"]) == expected
    z = Path(r["zip"])
    assert not any(n.startswith("project/") for n in names(z))
    m = manifest_of(z)
    assert (m["source"]["launch_folder"], m["source"]["launch_folder_unverified"]) == expected
    assert m["options"]["session_only"] is True and m["source"]["memory_root"] is None
    if matched:  # the session's tool paths are UNC: reported, never measured
        unsafe = {c["path"] for c in d["candidates"] if c["kind"] == "unsafe-path"}
        assert unsafe == {EVIL_UNC + "\\a.py"}


@pytest.mark.parametrize("variant", ["dotdot", "slash"])
def test_a_matching_cwd_the_lookup_would_rewrite_is_never_used(machine, tmp_path, no_touch, variant):
    """R45 + R44b (probe_f): "ab -- cd", "ab\\..\\cd" and "ab/ ..." encode to the same folder name, so a crafted
    cwd can match the session's project folder and still name another folder. Such a cwd is not in normal form:
    launch-folder-unsafe, session-only, and neither folder is touched."""
    env = machine("b")
    work = tmp_path / "b" / "work"
    launch = work / "ab -- cd"
    write(launch / "a.py")
    write(work / "ab" / "x.txt")
    write(work / "cd" / "passwords.txt", "hunter2")
    cwd = str(work) + ("\\ab\\..\\cd" if variant == "dotdot" else "/ab -- cd")
    assert encode_folder_name(cwd) == encode_folder_name(str(launch))
    make_session(env, launch, SID, records_with_cwd(launch, cwd))
    # The tool paths still name launch\\a.py: an ordinary candidate, measured as any other is.
    spy = no_touch("\\work\\cd", "ab\\..\\cd", "work/ab")

    d = export_dry_run(env, opts())
    r = run_export(env, opts(out=out_zip(tmp_path)))

    assert spy.attempts == [] and spy.git_cwds == []
    assert (d["project"]["included"], d["project"]["reason"]) == (False, "launch-folder-unsafe")
    assert "launch-folder-unsafe" in r["warnings"]
    z = Path(r["zip"])
    assert not any(n.startswith("project/") for n in names(z))
    assert (manifest_of(z)["source"]["launch_folder"], manifest_of(z)["source"]["launch_folder_unverified"]) == (cwd, None)


def test_a_crafted_cwd_cannot_take_another_projects_memory(machine, tmp_path, no_touch):
    """R45: memory was looked up by the cwd's folder name, so a crafted cwd naming another of the user's projects
    exported that project's memory. Without a verified launch folder, only the session's own folder's memory goes."""
    env = machine("b")
    projects = env.claude_dir / "projects"
    other = write(tmp_path / "b" / "work" / "zz-other-project" / "x.txt").parent
    write(projects / encode_folder_name(str(other)) / "memory" / "MEMORY.md", "the other project's memory")
    here = write(tmp_path / "b" / "work" / "one" / "a.py").parent
    write(projects / encode_folder_name(str(here)) / "memory" / "own.md", "this folder's memory")
    make_session(env, here, SID, records_with_cwd(here, str(other)))
    spy = no_touch("zz-other-project\\memory", "work\\zz-other-project")  # find_sessions may list its folder

    r = run_export(env, opts(out=out_zip(tmp_path)))

    assert spy.attempts == []
    z = Path(r["zip"])
    got = names(z)
    assert "claude/memory/own.md" in got and "claude/memory/MEMORY.md" not in got
    s = manifest_of(z)["source"]
    assert s["memory_included"] is True and s["memory_folder_name"] == encode_folder_name(str(here))


def test_unsafe_outside_items_are_refused_without_a_lookup(machine, tmp_path, no_touch):
    """R45: every include_external item is checked (is_safe_local_path, on its absolute form) before anything
    looks at it. A UNC, \\\\?\\ or device path, a reserved name or a stream name is excluded as unsafe-path."""
    env = machine("a")
    launch = project(tmp_path)
    make_session(env, launch, SID)
    keep = write(tmp_path / "outside" / "keep.txt", "k")
    odd = tmp_path / "zz-r45-odd"
    unsafe = [EVIL_UNC, "\\\\?\\UNC\\attacker.invalid\\share\\x", "//attacker.invalid/share/y",
              "\\\\.\\pipe\\zz-r45-odd", "\\\\?\\" + str(odd / "z.txt"), str(odd / "NUL"), str(odd / "con.txt"),
              str(odd / "a.txt") + "::$DATA"]
    o = opts(out=out_zip(tmp_path), include_external=[Path(p) for p in unsafe] + [keep])
    spy = no_touch("attacker", "zz-r45-odd")

    d = export_dry_run(env, o)
    r = run_export(env, o)

    assert spy.attempts == []
    expected = [{"old_abs": str(keep), "new_rel": "session-files\\keep.txt"}]
    assert d["relocations"] == expected and r["relocations"] == expected
    for p in unsafe:
        assert {"path": os.path.abspath(str(Path(p))), "reason": "unsafe-path"} in r["excluded"], p
    assert [n for n in names(Path(r["zip"])) if n.startswith("project/session-files")] == [
        "project/session-files/keep.txt"]


CREDENTIAL_DIRS = {".ssh": "id_ed25519", ".aws": "credentials", ".azure": "msal_token_cache.json",
                   ".gnupg": "private-keys-v1.d\\k.key", ".kube": "config", ".docker": "config.json"}
CREDENTIAL_FILES = (".git-credentials", ".netrc", "_netrc")


def seed_credentials(env) -> list[Path]:
    """Each credential folder (holding a file) and file under home, every one marked MARK-CRED."""
    out = []
    for folder, inner in CREDENTIAL_DIRS.items():
        write(env.home / folder / inner, "MARK-CRED " + folder)
        out.append(env.home / folder)
    for name in CREDENTIAL_FILES:
        out.append(write(env.home / name, "MARK-CRED " + name))
    return out


def test_r46_credential_folders_refused_as_outside_items(machine, tmp_path):
    """R46: ~/.ssh, .aws, .azure, .gnupg, .kube, .docker and ~/.git-credentials, .netrc, _netrc are refused as
    outside items (private-profile), by path in any case, inside, through a junction, and by identity."""
    env = machine("a")
    launch = project(tmp_path)
    make_session(env, launch, SID)
    items = seed_credentials(env)
    items += [env.home / ".ssh" / "id_ed25519", env.home / ".gnupg" / "private-keys-v1.d"]
    items.append(junction(tmp_path / "keys-link", env.home / ".ssh"))
    items.append(junction(tmp_path / "kube-link", env.home / ".kube") / "config")
    link = tmp_path / "elsewhere" / "gc.txt"
    link.parent.mkdir()
    os.link(env.home / ".git-credentials", link)
    items.append(link)

    assert export_dry_run(env, opts(include_external=items))["relocations"] == []
    r = run_export(env, opts(out=out_zip(tmp_path), include_external=items))
    for item in items:
        assert {"path": str(item), "reason": "private-profile"} in r["excluded"], item
    assert r["relocations"] == []
    z = Path(r["zip"])
    assert not any(n.startswith("project/session-files") for n in names(z))
    assert not any(b"MARK-CRED" in member(z, n) for n in names(z))

    # Compared case-insensitively (a second export: the same item twice is taken once).
    upper = [Path(str(env.home / ".aws").upper()), env.home / ".NETRC", env.home / ".SSH" / "ID_ED25519"]
    r = run_export(env, opts(out=out_zip(tmp_path, "upper.zip"), include_external=upper))
    for item in upper:
        assert {"path": str(item), "reason": "private-profile"} in r["excluded"], item
    assert r["relocations"] == []


def test_r46_credential_folders_never_offered_as_candidates(machine, tmp_path):
    """R46: the dry run never offers them, by path or through a junction to one."""
    env = machine("a")
    launch = project(tmp_path)
    seed_credentials(env)
    to_ssh = junction(tmp_path / "keys-link", env.home / ".ssh")
    keep = write(tmp_path / "outside" / "keep.txt", "k")
    recs = default_records(launch, SID) + [
        tool_use("u-7", "Read", "u-3", file_path=str(env.home / ".ssh" / "id_ed25519")),
        tool_use("u-8", "Glob", "u-7", path=str(env.home / ".aws"), pattern="*"),
        tool_use("u-9", "Read", "u-8", file_path=str(env.home / ".git-credentials")),
        tool_use("u-10", "Read", "u-9", file_path=str(env.home / "_netrc")),
        tool_use("u-11", "Read", "u-10", file_path=str(to_ssh / "id_ed25519")),
        tool_use("u-12", "Glob", "u-11", path=str(to_ssh), pattern="*"),
        tool_use("u-13", "Read", "u-12", file_path=str(keep)),
    ]
    make_session(env, launch, SID, recs)
    assert {c["path"] for c in export_dry_run(env, opts())["candidates"]} == {str(keep)}


def test_r46_a_projects_own_credential_folders_are_zipped(machine, tmp_path):
    """R46 covers the user's own folders under home only: a project's .ssh or .aws (and an outside folder's) goes."""
    env = machine("a")
    launch = project(tmp_path)
    for rel in (".ssh\\deploy_key", ".aws\\config", ".netrc", ".git-credentials"):
        write(launch / rel, "project secret")
    tools = write(tmp_path / "outside" / "tools" / ".ssh" / "known_hosts", "h").parent.parent
    make_session(env, launch, SID)
    r = run_export(env, opts(out=out_zip(tmp_path), include_external=[tools]))
    got = set(names(Path(r["zip"])))
    assert {"project/.ssh/deploy_key", "project/.aws/config", "project/.netrc", "project/.git-credentials",
            "project/session-files/tools/.ssh/known_hosts"} <= got


def test_a_session_only_zip_without_a_launch_folder_plans_cleanly(machine, tmp_path):
    """R45 import side: B exports the crafted session back (launch_folder null); A plans it as session-only. The
    path map has no launch-folder pair, and the only project files are the outside files B picked."""
    a, b, _one = crafted_import(machine, tmp_path, EVIL_UNC)
    notes = write(tmp_path / "b" / "notes" / "n.txt", "n")
    back = Path(run_export(b, opts(out=tmp_path / "zips" / "back.zip", include_external=[notes]))["zip"])
    assert manifest_of(back)["source"]["launch_folder"] is None

    plan = build_plan(a, back, tmp_path / "a" / "work" / "back")

    assert "launch-folder-unverified" in plan.warnings and "unsafe-launch-name" not in plan.warnings
    assert all(old != EVIL_UNC and new != str(plan.dest) for old, new in plan.pathmap_pairs)
    assert [x["rel"] for x in plan.project_actions] == ["session-files/n.txt"]
    assert plan_to_dict(plan)["source"]["launch_folder"] is None

# --------------------------------------------------------------------------- R47: a session that came from an import

OTHER_SID = "99999999-8888-7777-6666-555555555555"


def write_import_log(env, import_id: str, **fields) -> Path:
    """An import log as importer.py leaves it: its header, then finished (and undone after an undo)."""
    log = {"import_id": import_id, "sid": SID, "new_sid": None, "status": "new", "session_action": "install",
           "finished": True, "created_dirs": [], "entries": [], **fields}
    folder = env.claude_dir / "session-transfer" / "imports" / import_id
    folder.mkdir(parents=True)
    return write(folder / "log.json", json.dumps(log))


def test_dry_run_own_session_is_not_imported(machine, tmp_path):
    env = machine("a")
    make_session(env, project(tmp_path), SID)
    assert export_dry_run(env, opts())["session_imported"] is False


def test_dry_run_reports_a_session_installed_by_a_real_import(machine, tmp_path):
    """R47: B imports A's zip; when B exports it, the dry run says the session came from an import."""
    a, b = machine("a"), machine("b")
    make_session(a, project(tmp_path), SID)
    z = Path(run_export(a, opts(out=out_zip(tmp_path)))["zip"])
    run_import(b, z, tmp_path / "b" / "work" / "myproj")

    assert export_dry_run(b, opts())["session_imported"] is True
    assert export_dry_run(a, opts())["session_imported"] is False


@pytest.mark.parametrize("fields, imported", [
    ({}, True),
    ({"session_action": "replace", "status": "incoming_extends"}, True),
    ({"sid": OTHER_SID, "new_sid": SID, "session_action": "copy", "status": "diverged"}, True),
    ({"new_sid": OTHER_SID, "session_action": "copy", "status": "diverged"}, False),  # the copy is OTHER_SID
    ({"session_action": "skip", "status": "identical"}, False),  # nothing was installed
    ({"undone": True}, False),
    ({"finished": False}, False),
    ({"sid": OTHER_SID}, False),
], ids=["install", "replace", "copy-of-it", "copy-of-another", "skip", "undone", "unfinished", "other-sid"])
def test_dry_run_session_imported_reads_finished_import_logs(machine, tmp_path, fields, imported):
    env = machine("a")
    make_session(env, project(tmp_path), SID)
    write_import_log(env, "20261211-100000-aaaaaa", **fields)
    assert export_dry_run(env, opts())["session_imported"] is imported


def test_upper_case_session_id_is_the_same_session(machine, tmp_path, monkeypatch):
    """Minor (final review): an upper-case --session read as another session's: cut mode "end" for the running
    session, and no R47 match in the import logs (an import-installed session got outside files proposed)."""
    hexsid = "aabbccdd-eeff-4a1b-8c2d-3e4f5a6b7c8d"  # letters, so upper case differs
    env = machine("a")
    launch = project(tmp_path)
    make_session(env, launch, hexsid, two_turn_records(launch, hexsid))
    write_import_log(env, "20261211-100000-aaaaaa", sid=hexsid)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", hexsid)
    dry = export_dry_run(env, opts(hexsid.upper()))
    assert (dry["session"]["sid"], dry["cut_mode"], dry["session_imported"]) == (hexsid, "last-prompt", True)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", hexsid.upper())  # either side may be the upper-case one
    r = run_export(env, opts(hexsid, out=out_zip(tmp_path)))
    assert r["cut_mode"] == "last-prompt" and manifest_of(Path(r["zip"]))["source"]["sid"] == hexsid


def test_dry_run_session_imported_ignores_unreadable_logs(machine, tmp_path):
    env = machine("a")
    make_session(env, project(tmp_path), SID)
    write(env.claude_dir / "session-transfer" / "imports" / "20261211-100000-bbbbbb" / "log.json", "{not json " + SID)
    write_import_log(env, "20261211-090000-cccccc", undone=True)
    assert export_dry_run(env, opts())["session_imported"] is False