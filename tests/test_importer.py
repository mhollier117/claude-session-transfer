from __future__ import annotations

import _winapi
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

import session_transfer.importer as importer_mod
from session_transfer.archive import UnsafeZipError
from session_transfer.env import canonical_path, encode_folder_name, lp
from session_transfer.exporter import ExportOptions, run_export
from session_transfer.importer import ImportFailed, run_import
from session_transfer.jsonl import DROP_TYPES, rewrite_jsonl
from session_transfer.liveness import process_start_filetime
from session_transfer.pathmap import PathMap
from session_transfer.planner import build_plan, plan_to_dict

from conftest import default_records, make_session
from test_planner import with_manifest

SID = "11111111-2222-3333-4444-555555555555"
SID2 = "22222222-3333-4444-5555-666666666666"
TS = "2026-12-10T10:00:00.000Z"
# A prompt typed after an export: later than any export note's exported_at (R33 tail rule).
LATER = "2099-01-01T00:00:00.000Z"
# autocrlf off: Git for Windows' system config turns it on, and a clone would then differ in bytes.
IDENT = ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "core.autocrlf=false"]
OLD_MTIME = 1_600_000_000_123_456_700  # 2020-09-13, a multiple of NTFS's 100 ns


# --------------------------------------------------------------------------- helpers


def git(cwd: Path, *args: str) -> str:
    """Fixture helper: call git directly (ruling R5)."""
    r = subprocess.run(["git", *IDENT, *args], cwd=cwd, capture_output=True, text=True, check=True)
    return r.stdout.strip()


def init_repo(path: Path, content: str = "x", message: str = "first") -> Path:
    """A repo whose every file is committed (a clean tree)."""
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-q", "-b", "main")
    (path / "f.txt").write_text(content, encoding="utf-8")
    git(path, "add", "-A")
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
    return canonical_path(launch)


def tool_use(uuid: str, name: str, parent: str, sid: str = SID, **inp) -> dict:
    return {"type": "assistant", "uuid": uuid, "parentUuid": parent, "sessionId": sid,
            "message": {"role": "assistant", "content": [
                {"type": "tool_use", "id": f"toolu_{uuid}", "name": name, "input": inp}]}}


def turn(launch: Path, user_uuid: str, reply_uuid: str, parent: str, prompt_id: str, text: str,
         sid: str = SID, ts: str = TS) -> list[dict]:
    """A real user prompt and the assistant's reply."""
    L = str(launch)
    return [
        {"type": "user", "uuid": user_uuid, "parentUuid": parent, "sessionId": sid, "cwd": L,
         "promptId": prompt_id, "timestamp": ts, "message": {"role": "user", "content": text}},
        {"type": "assistant", "uuid": reply_uuid, "parentUuid": user_uuid, "sessionId": sid, "cwd": L,
         "message": {"role": "assistant", "content": [{"type": "text", "text": "ok"}]}},
    ]


def two_turn_records(launch: Path, sid: str = SID) -> list[dict]:
    """default_records, a finished second reply (u-4), then the 'export this' turn (u-5, u-6)."""
    L = str(launch)
    return default_records(launch, sid) + [
        {"type": "assistant", "uuid": "u-4", "parentUuid": "u-3", "sessionId": sid, "cwd": L,
         "message": {"role": "assistant", "content": [{"type": "text", "text": "Done."}]}},
    ] + turn(launch, "u-5", "u-6", "u-4", "p-2", "export this session", sid)


def append_records(path: Path, records: list[dict]) -> None:
    with open(lp(path), "ab") as f:
        for r in records:
            f.write(json.dumps(r, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n")


def side_data(env, launch: Path, sid: str = SID) -> None:
    """Claude data in every spec 3.11 location besides the transcript."""
    L = str(launch)
    folder = env.claude_dir / "projects" / encode_folder_name(L)
    sdir = folder / sid
    sub = {"type": "user", "uuid": "s-1", "parentUuid": None, "sessionId": sid, "cwd": L, "isSidechain": True,
           "message": {"role": "user", "content": f"look at {L}\\a.py"}}
    write(sdir / "subagents" / "agent-a1.jsonl", json.dumps(sub) + "\n")
    write(sdir / "subagents" / "agent-a1.meta.json", json.dumps({"agentType": "general", "cwd": L}))
    write(sdir / "tool-results" / "toolu_1.txt", f"output mentions {L}\\a.py")
    write(sdir / "custom-title.json", '{"customTitle":"My session"}')
    write(env.claude_dir / "file-history" / sid / "0123456789abcdef@v1", f"old a.py, once at {L}")
    write(env.claude_dir / "todos" / f"{sid}-agent-{sid}.json",
          json.dumps([{"content": f"edit {L}\\a.py", "status": "pending"}]))
    write(env.claude_dir / "tasks" / sid / "1.json", json.dumps({"subject": "t", "description": f"see {L}"}))
    write(env.claude_dir / "plans" / "bright-river.md", f"# plan\n- change {L}\\a.py\n")
    write(env.claude_dir / "paste-cache" / "1ba319d9dbce3a9b.txt", "pasted text")
    lines = [
        {"display": "please read a.py", "pastedContents": {}, "timestamp": 1, "project": L, "sessionId": sid},
        {"display": "[Pasted text #1]", "pastedContents": {"1": {"id": 1, "type": "text",
         "contentHash": "1ba319d9dbce3a9b"}}, "timestamp": 2, "project": L, "sessionId": sid},
    ]
    with open(env.claude_dir / "history.jsonl", "ab") as f:
        for x in lines:
            f.write(json.dumps(x).encode("utf-8") + b"\n")


def full_records(env, launch: Path, sid: str = SID) -> list[dict]:
    """default_records plus a tool call naming the plan file, so the export picks it up."""
    plan = env.claude_dir / "plans" / "bright-river.md"
    return default_records(launch, sid) + [tool_use("u-7", "Write", "u-3", sid, file_path=str(plan),
                                                    content="# plan")]


def export_zip(env, tmp_path: Path, name: str = "s.zip", sid: str = SID, **kw) -> Path:
    r = run_export(env, ExportOptions(session_id=sid, out=tmp_path / "zips" / name, **kw))
    return Path(r["zip"])


def member(zip_path: Path, name: str) -> bytes:
    with zipfile.ZipFile(zip_path) as zf:
        return zf.read(name)


def manifest_of(zip_path: Path) -> dict:
    return json.loads(member(zip_path, "manifest.json"))


def records(path: Path) -> list[dict]:
    with open(lp(path), "rb") as f:
        return [json.loads(line) for line in f if line.strip()]


def folder_of(env, dest: Path) -> Path:
    return env.claude_dir / "projects" / encode_folder_name(str(canonical_path(dest)))


def load_log(report: dict) -> dict:
    return json.loads(Path(report["log"]).read_text(encoding="utf-8"))


def creates(log: dict) -> list[dict]:
    return [e for e in log["entries"] if e["op"] == "create"]


def tree(root: Path) -> dict[str, tuple]:
    """Every folder and file below root, with sizes and modified times (long paths too)."""
    out: dict[str, tuple] = {}
    for dirpath, _dirs, files in os.walk(lp(root)):
        out[dirpath] = ("dir", os.stat(dirpath).st_mtime_ns)
        for f in files:
            p = os.path.join(dirpath, f)
            st = os.stat(p)
            out[p] = (st.st_size, st.st_mtime_ns)
    return out


def snapshot(root: Path, *exclude: Path) -> dict[str, object]:
    """Every folder, and every file's bytes, below root, except below the excluded folders."""
    ex = [os.path.normcase(lp(p)) for p in exclude]
    out: dict[str, object] = {}
    for dirpath, dirs, files in os.walk(lp(root)):
        k = os.path.normcase(dirpath)
        if any(k == e or k.startswith(e + "\\") for e in ex):
            dirs[:] = []
            continue
        out[dirpath] = "dir"
        for f in files:
            with open(os.path.join(dirpath, f), "rb") as fh:
                out[os.path.join(dirpath, f)] = fh.read()
    return out


def sha256_of(path) -> str:
    with open(lp(path), "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def phased_undo(log: dict) -> list[str]:
    """The undo the log promises (module docstring; Task 11 owns the real one): creates, then
    created_dirs, then backups. Returns the problems met; [] when it could undo everything."""
    problems = []
    for e in reversed(log["entries"]):
        if e["op"] != "create" or not os.path.lexists(lp(e["path"])):
            continue
        want = e["sha256"] or e.get("expected")
        if want is None and not e.get("atomic"):
            problems.append(f"no hash: {e['path']}")
        elif want is None or sha256_of(e["path"]) == want:
            os.unlink(lp(e["path"]))
        else:
            problems.append(f"changed: {e['path']}")
    for d in reversed(log["created_dirs"]):
        try:
            os.rmdir(lp(d))
        except OSError:
            pass
    for e in reversed(log["entries"]):
        if e["op"] != "backup":
            continue
        if not os.path.lexists(lp(e["backup"])):
            problems.append(f"backup missing: {e['backup']}")
        elif os.path.lexists(lp(e["path"])):
            problems.append(f"conflict: {e['path']}")
        else:
            os.replace(lp(e["backup"]), lp(e["path"]))
    return problems


def register_live(env, sid: str) -> None:
    pid = os.getpid()
    write(env.claude_dir / "sessions" / f"{pid}.json",
          json.dumps({"pid": pid, "sessionId": sid, "cwd": "C:\\x",
                      "procStart": str(process_start_filetime(pid))}))


_SINGLE_QUOTES = {ord(c): c * 2 for c in ("'", *map(chr, range(0x2018, 0x201C)))}  # PowerShell's single quotes


def resume(dest: Path, sid: str) -> str:
    """The command the import prints (R36), written out independently of the engine's helper."""
    return f"Set-Location -LiteralPath '{str(dest).translate(_SINGLE_QUOTES)}'; claude --resume {sid}"


def assert_resume(r: dict, folder: Path, sid: str) -> None:
    """R43: the raw fields beside resume_command (a skill builds its own commands from them), and the
    display command holds exactly those two values."""
    assert r["resume_folder"] == str(folder) and r["resume_sid"] == sid
    assert r["resume_command"] == resume(Path(r["resume_folder"]), r["resume_sid"]) == resume(folder, sid)


# --------------------------------------------------------------------------- a new session


def test_import_new_session_resumable_layout(machine, tmp_path):
    a, b = machine("a"), machine("b")
    launch = project(tmp_path)
    side_data(a, launch)
    make_session(a, launch, SID, full_records(a, launch))
    mem = folder_of(a, launch) / "memory"
    write(mem / "MEMORY.md", "- [notes](notes.md)\n")
    write(mem / "notes.md", f"the script is {launch}\\a.py\n")
    z = export_zip(a, tmp_path)
    dest = tmp_path / "b" / "work" / "My Proj é'x"  # spaces, an apostrophe, non-ASCII; not created yet

    r = run_import(b, z, dest)

    D = canonical_path(dest)
    folder = folder_of(b, D)
    assert r["status"] == "new" and r["session_action"] == "install" and r["sid"] == SID
    assert_resume(r, D, SID)  # a folder with an apostrophe: resume_folder is the raw path, the command doubles it
    assert "''" in r["resume_command"] and "'" in r["resume_folder"] and "''" not in r["resume_folder"]
    assert r["verification"] == {"ok": True, "errors": []}
    assert r["changed"] is True and r["dest"] == str(D)

    # The transcript, where `claude --resume` looks for it, with every cwd rewritten.
    t = folder / f"{SID}.jsonl"
    recs = records(t)
    assert {x["cwd"] for x in recs if "cwd" in x} == {str(D)}
    assert {x["sessionId"] for x in recs if "sessionId" in x} == {SID}

    # Project files and memory.
    assert (D / "a.py").read_bytes() == b"print('a')\n" and (D / "sub" / "b.txt").read_bytes() == b"bee"
    assert (folder / "memory" / "MEMORY.md").read_text(encoding="utf-8") == "- [notes](notes.md)\n"
    assert (folder / "memory" / "notes.md").read_text(encoding="utf-8") == f"the script is {D}\\a.py\n"

    # Claude side data, path-mapped where it is text.
    sdir = folder / SID
    sub = records(sdir / "subagents" / "agent-a1.jsonl")
    assert sub[0]["cwd"] == str(D) and sub[0]["message"]["content"] == f"look at {D}\\a.py"
    assert json.loads((sdir / "subagents" / "agent-a1.meta.json").read_text(encoding="utf-8"))["cwd"] == str(D)
    assert (sdir / "tool-results" / "toolu_1.txt").read_text(encoding="utf-8") == f"output mentions {D}\\a.py"
    assert (sdir / "custom-title.json").is_file()
    # file-history backups are file contents: never rewritten.
    fh = b.claude_dir / "file-history" / SID / "0123456789abcdef@v1"
    assert fh.read_bytes() == f"old a.py, once at {launch}".encode("utf-8")
    todo = json.loads((b.claude_dir / "todos" / f"{SID}-agent-{SID}.json").read_text(encoding="utf-8"))
    assert todo[0]["content"] == f"edit {D}\\a.py"
    task = json.loads((b.claude_dir / "tasks" / SID / "1.json").read_text(encoding="utf-8"))
    assert task["description"] == f"see {D}"
    assert (b.claude_dir / "plans" / "bright-river.md").read_text(encoding="utf-8") == f"# plan\n- change {D}\\a.py\n"
    assert (b.claude_dir / "paste-cache" / "1ba319d9dbce3a9b.txt").read_bytes() == b"pasted text"
    hist = records(b.claude_dir / "history.jsonl")
    assert [(h["sessionId"], h["timestamp"], h["project"]) for h in hist] == [(SID, 1, str(D)), (SID, 2, str(D))]

    # The log: R7's order, the transcript last, every create hashed, staging gone.
    log = load_log(r)
    assert Path(r["log"]) == b.claude_dir / "session-transfer" / "imports" / r["import_id"] / "log.json"
    assert (log["import_id"], log["dest"], log["sid"], log["new_sid"]) == (r["import_id"], str(D), SID, None)
    assert log["zip"] == str(z) and log["finished"] is True
    kinds = [e.get("kind") if e["op"] == "create" else e["op"] for e in log["entries"]]
    order = ["project", "session", "file-history", "todos", "tasks", "plans", "paste-cache", "memory",
             "history-append", "transcript"]
    assert [k for k in order if k in kinds] == order
    assert sorted(kinds, key=order.index) == kinds  # never out of order
    assert kinds[-1] == "transcript"
    for e in creates(log):
        assert e["sha256"] is not None and os.path.isfile(lp(e["path"]))
    assert str(D) in log["created_dirs"]
    assert not (b.staging_root / r["import_id"]).exists()


def test_import_rewrites_home_and_relocations(machine, tmp_path):
    a, b = machine("a"), machine("b")
    launch = project(tmp_path)
    ext = write(tmp_path / "a" / "outside" / "ref.txt", "reference")
    old_tool_result = folder_of(a, launch) / SID / "tool-results" / "toolu_1.txt"
    recs = default_records(launch, SID) + [
        tool_use("u-7", "Read", "u-3", file_path=str(a.home / "notes.txt")),
        tool_use("u-8", "Read", "u-7", file_path=str(ext)),
        tool_use("u-9", "Bash", "u-8", command=f"cat {ext.as_posix()} > {launch.as_posix()}/copy.txt"),
        tool_use("u-10", "Read", "u-9", file_path=str(old_tool_result)),
    ]
    make_session(a, launch, SID, recs)
    z = export_zip(a, tmp_path, include_external=[ext])
    dest = tmp_path / "b" / "work" / "proj"

    r = run_import(b, z, dest)

    D = canonical_path(dest)
    assert r["verification"]["ok"] is True
    assert (D / "session-files" / "ref.txt").read_bytes() == b"reference"
    got = {x["uuid"]: x for x in records(folder_of(b, D) / f"{SID}.jsonl") if "uuid" in x}

    def inp(u: str) -> dict:
        return got[u]["message"]["content"][0]["input"]

    assert inp("u-7")["file_path"] == str(b.home / "notes.txt")
    assert inp("u-8")["file_path"] == str(D / "session-files" / "ref.txt")
    assert inp("u-9")["command"] == f"cat {(D / 'session-files' / 'ref.txt').as_posix()} > {D.as_posix()}/copy.txt"
    assert inp("u-10")["file_path"] == str(folder_of(b, D) / SID / "tool-results" / "toolu_1.txt")
    # A thinking block is signed: it keeps the old path, byte for byte.
    thinking = got["u-2"]["message"]["content"][0]
    assert thinking == {"type": "thinking", "thinking": f"I should open {launch}\\a.py", "signature": "SIG-abc=="}


def with_extra_files(src: Path, dst: Path, extra: dict[str, bytes]) -> Path:
    """Copy a zip, adding claude/ entries the manifest lists (a crafted zip)."""
    with zipfile.ZipFile(src) as zin, zipfile.ZipFile(dst, "w", zipfile.ZIP_DEFLATED) as zout:
        manifest = json.loads(zin.read("manifest.json"))
        for zi in zin.infolist():
            if zi.filename != "manifest.json":
                zout.writestr(zi, zin.read(zi))
        for arc, data in extra.items():
            zout.writestr(arc, data)
            manifest["files"].append({"path": arc, "size": len(data), "sha256": hashlib.sha256(data).hexdigest(),
                                      "mtime_ns": 1_700_000_000 * 10**9, "kind": "claude"})
        zout.writestr("manifest.json", json.dumps(manifest))
    return dst


def test_import_skips_todo_files_of_other_sessions(machine, tmp_path):
    """Final review: claude/todos/<name> is installed only when the name starts with "<sid>-". A crafted zip could
    otherwise replace another session's todo file (a differing side file is backed up and replaced)."""
    a, b = machine("a"), machine("b")
    launch = project(tmp_path)
    make_session(a, launch, SID)
    write(a.claude_dir / "todos" / f"{SID}-agent-{SID}.json", "[]")
    z = export_zip(a, tmp_path)
    theirs = write(b.claude_dir / "todos" / f"{SID2}-agent-{SID2}.json", '[{"content": "b\'s own todo"}]')
    kept = theirs.read_bytes()
    crafted = with_extra_files(z, tmp_path / "zips" / "crafted.zip", {
        f"claude/todos/{SID2}-agent-{SID2}.json": b'[{"content": "replaced"}]',
        "claude/todos/notes.json": b"[]",
        f"claude/todos/{SID}-x/inner.json": b"[]",  # starts with the sid, but is no plain file name
    })

    r = run_import(b, crafted, tmp_path / "b" / "work" / "proj")

    assert r["verification"]["ok"] is True
    assert theirs.read_bytes() == kept
    assert sorted(p.name for p in (b.claude_dir / "todos").iterdir()) == sorted(
        [f"{SID}-agent-{SID}.json", f"{SID2}-agent-{SID2}.json"])
    assert sorted(w for w in r["warnings"] if w.startswith("todo-other-session:")) == [
        f"todo-other-session:{SID}-x/inner.json", f"todo-other-session:{SID2}-agent-{SID2}.json",
        "todo-other-session:notes.json"]


def test_import_drops_machine_records(machine, tmp_path):
    a, b = machine("a"), machine("b")
    launch = project(tmp_path)
    extra = [{"type": t, "sessionId": SID} for t in ("api-request", "api-request-blob", "dev-mods",
                                                     "history-suppression")]
    recs = default_records(launch, SID) + extra
    make_session(a, launch, SID, recs)
    z = export_zip(a, tmp_path)

    r = run_import(b, z, tmp_path / "b" / "work" / "proj")

    out = records(folder_of(b, tmp_path / "b" / "work" / "proj") / f"{SID}.jsonl")
    assert not any(x.get("type") in DROP_TYPES for x in out)
    assert len(out) == len(recs) - 7  # session-owner, bridge-session, api-request-shape and the four above
    assert {x["type"] for x in out} == {"user", "assistant", "file-history-snapshot", "custom-title",
                                        "last-prompt"}
    assert r["transcript"]["dropped"] == 7 and r["verification"]["ok"] is True


# --------------------------------------------------------------------------- project files


def test_import_conflicts_write_incoming(machine, tmp_path):
    a, b = machine("a"), machine("b")
    launch = project(tmp_path)
    make_session(a, launch, SID)
    z = export_zip(a, tmp_path)
    dest = tmp_path / "b" / "work" / "proj"
    write(dest / "a.py", "print('changed on b')\n")

    r = run_import(b, z, dest)

    D = canonical_path(dest)
    assert (D / "a.py").read_bytes() == b"print('changed on b')\n"  # never overwritten
    assert (D / "a.py.incoming").read_bytes() == b"print('a')\n"
    assert (D / "sub" / "b.txt").read_bytes() == b"bee"
    assert r["incoming_files"] == ["a.py"]
    entry = next(e for e in creates(load_log(r)) if e["path"] == str(D / "a.py.incoming"))
    assert entry["kind"] == "incoming" and entry["original"] == str(D / "a.py") and entry["rel"] == "a.py"
    assert not any(e["path"] == str(D / "a.py") for e in load_log(r)["entries"])
    assert r["verification"]["ok"] is True


def test_import_mtime_restored(machine, tmp_path):
    a, b = machine("a"), machine("b")
    launch = project(tmp_path)
    os.utime(launch / "a.py", ns=(OLD_MTIME, OLD_MTIME))
    make_session(a, launch, SID)
    z = export_zip(a, tmp_path)
    dest = tmp_path / "b" / "work" / "proj"
    write(dest / "sub" / "b.txt", "different")  # its incoming copy keeps the source's time too
    want = {f["path"]: f["mtime_ns"] for f in manifest_of(z)["files"]}

    run_import(b, z, dest)

    D = canonical_path(dest)
    assert os.stat(D / "a.py").st_mtime_ns == OLD_MTIME == want["project/a.py"]
    assert os.stat(D / "sub" / "b.txt.incoming").st_mtime_ns == want["project/sub/b.txt"]


# --------------------------------------------------------------------------- git


def test_import_git_install_then_status_clean(machine, tmp_path):
    a, b = machine("a"), machine("b")
    launch = init_repo(project(tmp_path))
    assert git(launch, "status", "--porcelain") == ""
    make_session(a, launch, SID)
    z = export_zip(a, tmp_path)
    dest = tmp_path / "b" / "work" / "proj"

    r = run_import(b, z, dest)

    D = canonical_path(dest)
    assert git(D, "status", "--porcelain") == ""
    assert git(D, "rev-parse", "HEAD") == git(launch, "rev-parse", "HEAD")
    assert [(g["rel"], g["action"]) for g in r["git"]] == [(".", "install")]
    git_files = [f for f in manifest_of(z)["files"] if f["path"].startswith("project/.git/")]
    logged = [e for e in creates(load_log(r)) if e["kind"] == "git"]
    assert len(logged) == len(git_files) > 0
    assert r["verification"]["ok"] is True


def test_import_git_fetch_into_clone(machine, tmp_path):
    a, b = machine("a"), machine("b")
    launch = init_repo(project(tmp_path))
    first = git(launch, "rev-parse", "HEAD")
    dest = canonical_path(clone(launch, tmp_path / "b" / "work" / "clone"))  # cloned before A's new work
    write(launch / "f.txt", "changed on a")
    git(launch, "commit", "-q", "-am", "second")
    git(launch, "branch", "feature")
    make_session(a, launch, SID)
    z = export_zip(a, tmp_path)

    r = run_import(b, z, dest, label="Ann K")

    g = r["git"][0]
    assert (g["rel"], g["action"], g["prefix"]) == (".", "fetch", "refs/remotes/import-Ann-K/")
    assert {"refs/remotes/import-Ann-K/main", "refs/remotes/import-Ann-K/feature"} <= set(g["refs"])
    assert git(dest, "rev-parse", "refs/remotes/import-Ann-K/main") == git(launch, "rev-parse", "main")
    assert git(dest, "rev-parse", "main") == first  # b's own branch is not touched
    log = load_log(r)
    assert {"op": "git-refs", "repo": str(dest), "prefix": "refs/remotes/import-Ann-K/",
            "refs_before": {}} in log["entries"]
    # The incoming .git is never written into the clone; a differing file comes in beside the original.
    assert not any(e["kind"] == "git" for e in creates(log))
    assert (dest / "f.txt").read_text(encoding="utf-8") == "x"
    assert (dest / "f.txt.incoming").read_text(encoding="utf-8") == "changed on a"
    assert r["incoming_files"] == ["f.txt"] and r["verification"]["ok"] is True

    # R25: a later fetch under the same prefix records what was there, so undo can put it back.
    old = {ref: git(dest, "rev-parse", ref) for ref in g["refs"]}
    write(launch / "g.txt", "third")
    git(launch, "add", "g.txt")
    git(launch, "commit", "-q", "-m", "third")
    r2 = run_import(b, export_zip(a, tmp_path, "second.zip"), dest, label="Ann K")
    entry = next(e for e in load_log(r2)["entries"] if e["op"] == "git-refs")
    assert entry["refs_before"] == old
    assert git(dest, "rev-parse", "refs/remotes/import-Ann-K/main") == git(launch, "rev-parse", "main")


# --------------------------------------------------------------------------- round trip


def full_session(env, launch: Path, recs: list[dict]) -> Path:
    side_data(env, launch)
    return make_session(env, launch, SID, recs)


def test_round_trip_incoming_extends(machine, tmp_path):
    a, b = machine("a"), machine("b")
    launch = project(tmp_path)
    a_transcript = full_session(a, launch, two_turn_records(launch))
    # 1. A exports from inside the session: cut before the export prompt (u-5); A keeps that turn.
    z1 = export_zip(a, tmp_path, "a.zip", cut="last-prompt")
    a_before = a_transcript.read_bytes()

    # 2. B imports and continues.
    destb = tmp_path / "b" / "work" / "proj"
    assert run_import(b, z1, destb)["status"] == "new"
    DB = canonical_path(destb)
    append_records(folder_of(b, DB) / f"{SID}.jsonl", turn(DB, "u-7", "u-8", "u-4", "p-3", "continue on b"))

    # 3. B exports everything.
    z2 = export_zip(b, tmp_path, "b.zip", cut="end")

    # 4. A imports B's longer copy over its own.
    plan = build_plan(a, z2, launch)
    assert plan.status == "incoming_extends"
    r = run_import(a, z2, launch)

    assert (r["status"], r["session_action"], r["sid"]) == ("incoming_extends", "replace", SID)
    assert r["verification"]["ok"] is True and r["resume_command"] == resume(launch, SID)
    log = load_log(r)
    backups = {e["path"]: e["backup"] for e in log["entries"] if e["op"] == "backup"}
    assert Path(backups[str(a_transcript)]).read_bytes() == a_before
    assert Path(backups[str(a_transcript.parent / SID)]).is_dir()  # the old session folder
    assert str(a.claude_dir / "file-history" / SID) in backups
    for e in log["entries"]:
        if e["op"] == "backup":
            assert Path(e["backup"]).parent == Path(r["log"]).parent / "backups"

    # The transcript is B's, mapped back to A's folders.
    src = tmp_path / "expected-src.jsonl"
    src.write_bytes(member(z2, f"claude/transcript/{SID}.jsonl"))
    expected = tmp_path / "expected.jsonl"
    rewrite_jsonl(src, expected, PathMap(plan.pathmap_pairs))
    assert a_transcript.read_bytes() == expected.read_bytes()
    uuids = [x["uuid"] for x in records(a_transcript) if "uuid" in x]
    assert uuids == ["u-1", "u-2", "u-3", "u-4", "u-7", "u-8"]
    assert {x["cwd"] for x in records(a_transcript) if "cwd" in x} == {str(launch)}
    assert (a_transcript.parent / SID / "subagents" / "agent-a1.jsonl").is_file()


def export_dialogue_records(launch: Path, sid: str = SID) -> list[dict]:
    """default_records and a finished reply (u-4); then the export turn (u-5, p-2) that invokes the export
    skill, a background task's completion notice (u-8, its own turn p-3) and a reply typed into the chat
    (u-10, p-4) during the export dialogue."""
    base = {"sessionId": sid, "cwd": str(launch)}

    def said(role: str, uuid: str, parent: str, content, **kw) -> dict:
        return {**base, "type": role, "uuid": uuid, "parentUuid": parent, **kw,
                "message": {"role": role, "content": content}}

    return default_records(launch, sid) + [
        said("assistant", "u-4", "u-3", [{"type": "text", "text": "Done."}]),
        said("user", "u-5", "u-4", "export this session for Bob", promptId="p-2", timestamp=TS),
        said("assistant", "u-6", "u-5", [{"type": "tool_use", "id": "toolu_u6", "name": "Skill",
                                          "input": {"skill": "session-transfer:session-export"}}]),
        said("user", "u-7", "u-6", "Base directory for this skill: ...", promptId="p-2", timestamp=TS, isMeta=True),
        said("user", "u-8", "u-7", "<task-notification>\n<task-id>b1</task-id>\n<status>completed</status>\n"
             "</task-notification>", promptId="p-3", timestamp=TS, promptSource="system",
             origin={"kind": "task-notification"}),
        said("assistant", "u-9", "u-8", [{"type": "text", "text": "Leave out node_modules?"}]),
        said("user", "u-10", "u-9", "yes, leave it out", promptId="p-4", timestamp=TS),
        said("assistant", "u-11", "u-10", [{"type": "text", "text": "Exporting."}]),
    ]


def test_round_trip_incoming_extends_after_export_dialogue(machine, tmp_path):
    """R33: a completion notice and a chat reply during the export stay out of the zip, and the round trip
    still finds that B's copy extends A's."""
    a, b = machine("a"), machine("b")
    launch = project(tmp_path)
    a_transcript = full_session(a, launch, export_dialogue_records(launch))
    z1 = export_zip(a, tmp_path, "a.zip", cut="last-prompt")
    s = manifest_of(z1)["source"]
    assert (s["export_prompt_uuid"], s["export_prompt_id"], s["cut_after_uuid"]) == ("u-5", "p-2", "u-4")
    zipped = write(tmp_path / "z1.jsonl", "")
    zipped.write_bytes(member(z1, f"claude/transcript/{SID}.jsonl"))
    assert [x["uuid"] for x in records(zipped) if "uuid" in x] == ["u-1", "u-2", "u-3", "u-4"]
    assert build_plan(a, z1, launch).status == "identical"  # A's export dialogue is its export tail

    destb = tmp_path / "b" / "work" / "proj"
    assert run_import(b, z1, destb)["status"] == "new"
    DB = canonical_path(destb)
    append_records(folder_of(b, DB) / f"{SID}.jsonl", turn(DB, "u-20", "u-21", "u-4", "p-9", "continue on b"))
    z2 = export_zip(b, tmp_path, "b.zip", cut="end")

    plan = build_plan(a, z2, launch)
    assert (plan.status, plan.session_action) == ("incoming_extends", "replace")
    assert (plan.incoming_only, plan.existing_only) == (2, 0)
    r = run_import(a, z2, launch)
    assert (r["status"], r["session_action"]) == ("incoming_extends", "replace")
    assert r["verification"]["ok"] is True
    uuids = [x["uuid"] for x in records(a_transcript) if "uuid" in x]
    assert uuids == ["u-1", "u-2", "u-3", "u-4", "u-20", "u-21"]


def diverged(machine, tmp_path) -> tuple:
    """A exports, then keeps working; B imports, continues and exports: (a, launch, z2, A's transcript)."""
    a, b = machine("a"), machine("b")
    launch = project(tmp_path)
    a_transcript = full_session(a, launch, two_turn_records(launch))
    z1 = export_zip(a, tmp_path, "a.zip", cut="last-prompt")
    # A keeps working after the export: a real prompt the zip never saw.
    append_records(a_transcript, turn(launch, "u-9", "u-10", "u-6", "p-4", "more work on a", ts=LATER))
    destb = tmp_path / "b" / "work" / "proj"
    run_import(b, z1, destb)
    DB = canonical_path(destb)
    append_records(folder_of(b, DB) / f"{SID}.jsonl", turn(DB, "u-7", "u-8", "u-4", "p-3", "continue on b"))
    z2 = export_zip(b, tmp_path, "b.zip", cut="end")
    return a, launch, z2, a_transcript


def test_round_trip_diverged_copy(machine, tmp_path):
    a, launch, z2, a_transcript = diverged(machine, tmp_path)
    a_before = a_transcript.read_bytes()

    r = run_import(a, z2, launch)

    new = r["sid"]
    assert (r["status"], r["session_action"]) == ("diverged", "copy") and new != SID
    assert r["verification"]["ok"] is True and r["resume_command"] == resume(launch, new)
    folder = folder_of(a, launch)
    recs = records(folder / f"{new}.jsonl")
    assert {x["sessionId"] for x in recs if "sessionId" in x} == {new}
    assert [x["uuid"] for x in recs if "uuid" in x] == ["u-1", "u-2", "u-3", "u-4", "u-7", "u-8"]
    sub = records(folder / new / "subagents" / "agent-a1.jsonl")
    assert sub[0]["sessionId"] == new
    assert (a.claude_dir / "file-history" / new / "0123456789abcdef@v1").is_file()
    assert (a.claude_dir / "todos" / f"{new}-agent-{new}.json").is_file()
    assert (a.claude_dir / "tasks" / new / "1.json").is_file()
    hist = [h for h in records(a.claude_dir / "history.jsonl") if h["sessionId"] == new]
    assert [h["timestamp"] for h in hist] == [1, 2]
    # A's own copy is untouched.
    assert a_transcript.read_bytes() == a_before
    assert (folder / SID / "subagents" / "agent-a1.jsonl").is_file()
    assert (a.claude_dir / "file-history" / SID / "0123456789abcdef@v1").is_file()
    assert not any(e["op"] == "backup" for e in load_log(r)["entries"])


def test_reimport_after_diverged_copy_noop(machine, tmp_path):
    """Review Focus 5 / R26: the same diverged zip again finds the copy it made; no second copy."""
    a, launch, z2, _ = diverged(machine, tmp_path)
    first = run_import(a, z2, launch)
    new = first["sid"]
    log = load_log(first)
    with zipfile.ZipFile(z2) as zf:
        assert log["zip_identity"] == hashlib.sha256(zf.read("manifest.json")).hexdigest()
    assert log["source_sid"] == SID and log["new_sid"] == new
    before = tree(tmp_path)

    r = run_import(a, z2, launch)

    assert (r["status"], r["session_action"], r["changed"], r["sid"]) == ("identical", "skip", False, new)
    assert r["import_id"] is None and r["log"] is None
    assert_resume(r, launch, new)  # the earlier copy, under its own id
    assert f"already-imported-as:{new}" in r["warnings"]
    assert tree(tmp_path) == before

    # Once that copy is gone, or its import was undone, a re-import makes a copy again.
    log["undone"] = True
    Path(first["log"]).write_text(json.dumps(log), encoding="utf-8")
    again = run_import(a, z2, launch)
    assert (again["session_action"], again["changed"]) == ("copy", True) and again["sid"] not in (SID, new)


def test_plan_after_diverged_copy_says_identical(machine, tmp_path):
    """R26: `plan` agrees with `import` about an earlier copy of the same zip (the planner finds it)."""
    a, launch, z2, _ = diverged(machine, tmp_path)
    ahead = build_plan(a, z2, launch)
    assert (ahead.status, ahead.session_action, ahead.prior) == ("diverged", "copy", None)  # no copy yet
    first = run_import(a, z2, launch)
    new = first["sid"]
    before = tree(tmp_path)

    plan = build_plan(a, z2, launch)

    assert (plan.status, plan.session_action, plan.new_sid) == ("identical", "skip", None)
    assert plan.prior is not None and (plan.prior.sid, plan.prior.import_id) == (new, first["import_id"])
    assert [x.transcript for x in plan.existing] == [folder_of(a, launch) / f"{new}.jsonl"]
    assert plan.compared is None and (plan.incoming_only, plan.existing_only) == (0, 0)
    assert f"already-imported-as:{new}" in plan.warnings
    with zipfile.ZipFile(z2) as zf:
        assert plan.zip_identity == hashlib.sha256(zf.read("manifest.json")).hexdigest()
    assert any(new_side == str(folder_of(a, launch) / new) for _old, new_side in plan.pathmap_pairs)
    d = plan_to_dict(plan)["session"]
    assert (d["status"], d["action"], d["new_sid"]) == ("identical", "skip", None)
    assert d["transcript"] == str(folder_of(a, launch) / f"{new}.jsonl")
    assert tree(tmp_path) == before  # a plan writes nothing

    # An explicit copy asks for the same, so it finds the same copy; replace and skip never make a copy.
    assert build_plan(a, z2, launch, session_mode="copy").prior.sid == new
    replace = build_plan(a, z2, launch, session_mode="replace")
    assert (replace.session_action, replace.prior, replace.new_sid) == ("replace", None, None)
    assert build_plan(a, z2, launch, session_mode="skip").prior is None
    # A caller that names the copy's id decides for itself.
    given = "99999999-8888-4777-8666-555555555555"
    named = build_plan(a, z2, launch, new_sid=given)
    assert (named.session_action, named.new_sid, named.prior) == ("copy", given, None)

    # The import goes through the same plan: nothing to do, the copy reported.
    r = run_import(a, z2, launch)
    assert (r["status"], r["session_action"], r["changed"], r["sid"]) == ("identical", "skip", False, new)

    # Once the copy's import is undone (or the copy is gone), the zip makes a copy again.
    log = load_log(first)
    log["undone"] = True
    Path(first["log"]).write_text(json.dumps(log), encoding="utf-8")
    after = build_plan(a, z2, launch)
    assert (after.status, after.session_action, after.prior) == ("diverged", "copy", None)
    assert after.new_sid not in (None, SID, new)


def test_prior_copy_lives_in_the_shared_module(machine, tmp_path):
    """The importer keeps no copy of the detection (one helper, used by the planner)."""
    assert not hasattr(importer_mod, "_prior_copy") and not hasattr(importer_mod, "_zip_identity")
    from session_transfer.priorcopy import IMPORTS, find_prior_copy, zip_identity

    a, launch, z2, _ = diverged(machine, tmp_path)
    assert IMPORTS == importer_mod._IMPORTS
    identity = zip_identity(z2)
    assert find_prior_copy(a, identity, SID) is None
    first = run_import(a, z2, launch)
    found = find_prior_copy(a, identity, SID)
    assert found is not None and found.sid == first["sid"]
    assert find_prior_copy(a, identity, None) is None and find_prior_copy(a, "0" * 64, SID) is None


def test_prior_copy_ignores_a_log_whose_new_sid_is_not_a_uuid(machine, tmp_path):
    """R36: a new_sid read from an earlier import log follows the session-id rule; junk means no prior copy."""
    from session_transfer.priorcopy import find_prior_copy, zip_identity

    a, launch, z2, _ = diverged(machine, tmp_path)
    identity = zip_identity(z2)
    first = run_import(a, z2, launch)
    new = first["sid"]
    log_path = Path(first["log"])
    original = log_path.read_text(encoding="utf-8")

    def tamper(value) -> None:
        log = json.loads(original)
        log["new_sid"] = value
        log_path.write_text(json.dumps(log), encoding="utf-8")

    for junk in ("x; Write-Output PWNED", "../../evil", new + "\n", "{" + new + "}", new.replace("-", ""), "", 5, None):
        tamper(junk)
        assert find_prior_copy(a, identity, SID) is None, junk
        assert build_plan(a, z2, launch).prior is None, junk

    tamper(new.upper())  # an upper-case id is the same id: accepted and lower-cased
    found = find_prior_copy(a, identity, SID)
    assert found is not None and found.sid == new


def test_import_uppercase_manifest_sid_is_lowercased_everywhere(machine, tmp_path):
    a, b = machine("a"), machine("b")
    launch = project(tmp_path)
    hexsid = "aabbccdd-eeff-4a1b-8c2d-3e4f5a6b7c8d"  # SID is all digits: case would not show
    side_data(a, launch, hexsid)
    make_session(a, launch, hexsid, full_records(a, launch, hexsid))
    z = export_zip(a, tmp_path, sid=hexsid)
    up = with_manifest(z, tmp_path / "zips" / "up.zip", lambda m: m["source"].__setitem__("sid", hexsid.upper()))
    dest = tmp_path / "b" / "work" / "proj"

    r = run_import(b, up, dest)

    D = canonical_path(dest)
    assert r["verification"]["ok"] is True and r["session_action"] == "install"
    assert (r["sid"], r["source_sid"]) == (hexsid, hexsid)
    assert_resume(r, D, hexsid)
    assert hexsid.upper() not in json.dumps(r)
    log = load_log(r)
    assert (log["sid"], log["source_sid"]) == (hexsid, hexsid)
    assert (folder_of(b, D) / f"{hexsid}.jsonl").is_file()
    assert (folder_of(b, D) / hexsid / "subagents" / "agent-a1.jsonl").is_file()
    assert (b.claude_dir / "file-history" / hexsid / "0123456789abcdef@v1").is_file()
    assert not any(hexsid.upper() in p.name for p in (b.claude_dir / "todos").iterdir())
    assert any(rec.get("sessionId") == hexsid for rec in records(folder_of(b, D) / f"{hexsid}.jsonl"))

    again = run_import(b, up, dest)  # the same zip again: nothing to do, and the same lower-case id
    assert (again["status"], again["changed"], again["sid"]) == ("identical", False, hexsid)


def test_resume_command_is_safe_for_a_hostile_destination(machine, tmp_path):
    """R36: whatever the destination's name holds, the printed command is one Set-Location and one claude."""
    from test_safetext import POWERSHELL, parse_in_powershell

    a, b = machine("a"), machine("b")
    launch = project(tmp_path)
    make_session(a, launch, SID)
    z = export_zip(a, tmp_path)
    dest = tmp_path / "b" / "work" / ("it's O" + chr(0x2019) + "Brien $(Write-Output PWNED) `tick; & x")

    r = run_import(b, z, dest)

    D = canonical_path(dest)
    assert_resume(r, D, SID)
    assert r["resume_command"].startswith("Set-Location -LiteralPath '") and '"' not in r["resume_command"]
    if POWERSHELL is not None:
        # R43: what PowerShell reads out of the command is exactly the two raw fields.
        parsed = parse_in_powershell(r["resume_command"], r["resume_folder"])
        assert parsed["errors"] == 0 and parsed["names"] == ["Set-Location", "claude"] and parsed["statements"] == 2
        assert parsed["literal_equals_dest"] is True and parsed["literal"] == r["resume_folder"] == str(D)
        assert parsed["claude_args"] == ["claude", "--resume", r["resume_sid"]]


def test_resume_fields_are_absent_values_when_the_session_is_nowhere(machine, tmp_path, monkeypatch):
    """R43: resume_folder and resume_sid sit beside resume_command and are None together with it."""
    a, b = machine("a"), machine("b")
    launch = project(tmp_path)
    make_session(a, launch, SID)
    z = export_zip(a, tmp_path)
    monkeypatch.setattr(importer_mod, "_resume_folder", lambda plan, moved: None)

    r = run_import(b, z, tmp_path / "b" / "work" / "proj")

    assert (r["resume_command"], r["resume_folder"], r["resume_sid"]) == (None, None, None)
    assert r["sid"] == SID


# --------------------------------------------------------------------------- R44: a folder the zip names


EVIL_UNC = "\\\\attacker.invalid\\share\\PWNED"
EVIL_TEXT = "C:\\x' ; Write-Output PWNED ; '$(Write-Output PWNED2)\n`n"


def with_cwd(src: Path, dst: Path, old: str, new: str) -> Path:
    """Copy a zip, giving every transcript record whose cwd is `old` the cwd `new` instead (the manifest's
    size and hash for the transcript follow). The importer's path map only moves a cwd equal to the
    launch folder, so `new` survives into the installed copy, as a crafted zip would arrange."""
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
        with zipfile.ZipFile(dst, "w", zipfile.ZIP_DEFLATED) as zout:
            for zi in zin.infolist():
                if zi.filename != "manifest.json":
                    zout.writestr(zi, data if zi.filename == arc else zin.read(zi))
            zout.writestr("manifest.json", json.dumps(manifest))
    return dst


def crafted_zip(machine, tmp_path: Path, evil_cwd: str):
    """(machine b, a zip whose transcript's cwd is evil_cwd instead of the launch folder)."""
    a, b = machine("a"), machine("b")
    launch = project(tmp_path)
    make_session(a, launch, SID)
    z = export_zip(a, tmp_path)
    return b, with_cwd(z, tmp_path / "zips" / "evil.zip", str(launch), evil_cwd)


@pytest.mark.parametrize("mode", ["auto", "skip"])
@pytest.mark.parametrize("evil", [EVIL_UNC, EVIL_TEXT], ids=["unc", "text"])
def test_resume_folder_is_never_a_cwd_the_zip_named(machine, tmp_path, evil, mode):
    """R44: the first import keeps the crafted cwd in the installed copy; importing the same zip into another
    folder then finds that copy elsewhere. Its cwd does not match its project folder, so it is not trusted."""
    b, z = crafted_zip(machine, tmp_path, evil)
    first = run_import(b, z, tmp_path / "b" / "work" / "one")
    assert_resume(first, canonical_path(tmp_path / "b" / "work" / "one"), SID)

    r = run_import(b, z, tmp_path / "b" / "work" / "two", session_mode=mode)

    assert (r["status"], r["session_action"], r["changed"]) == ("identical", "skip", True)  # the project files are new
    assert (r["resume_command"], r["resume_folder"], r["resume_sid"]) == (None, None, None)
    assert "resume-folder-unknown" in r["warnings"]
    shown = json.dumps(r)
    assert "PWNED" not in shown and "attacker" not in shown

    again = run_import(b, z, tmp_path / "b" / "work" / "two", session_mode=mode)  # nothing left to do
    assert again["changed"] is False
    assert (again["resume_command"], again["resume_folder"], again["resume_sid"]) == (None, None, None)
    assert "resume-folder-unknown" in again["warnings"]


def test_resume_folder_follows_a_matching_local_cwd(machine, tmp_path):
    """The same lookup still answers when the copy's own cwd matches its project folder and is a local folder."""
    a, b = machine("a"), machine("b")
    launch = project(tmp_path)
    make_session(a, launch, SID)
    z = export_zip(a, tmp_path)
    one = tmp_path / "b" / "work" / "one"
    run_import(b, z, one)

    r = run_import(b, z, tmp_path / "b" / "work" / "two")

    assert_resume(r, canonical_path(one), SID)  # the existing copy's folder, not this import's dest
    assert "resume-folder-unknown" not in r["warnings"]


def test_resume_folder_is_unknown_when_the_copys_folder_is_gone(machine, tmp_path):
    a, b = machine("a"), machine("b")
    launch = project(tmp_path)
    make_session(a, launch, SID)
    z = export_zip(a, tmp_path)
    one = tmp_path / "b" / "work" / "one"
    run_import(b, z, one)
    shutil.rmtree(one)  # the session is still saved, its folder is not

    r = run_import(b, z, tmp_path / "b" / "work" / "two")

    assert (r["resume_command"], r["resume_folder"], r["resume_sid"]) == (None, None, None)
    assert "resume-folder-unknown" in r["warnings"]


def test_resume_folder_of_an_earlier_copy_is_never_a_cwd_the_zip_named(machine, tmp_path):
    a, launch, z2, _ = diverged(machine, tmp_path)
    with zipfile.ZipFile(z2) as zf:
        old = json.loads(zf.read("manifest.json"))["source"]["launch_folder"]
    evil = with_cwd(z2, tmp_path / "zips" / "evil2.zip", old, EVIL_UNC)
    first = run_import(a, evil, launch)
    assert (first["status"], first["session_action"]) == ("diverged", "copy")
    assert_resume(first, launch, first["sid"])

    r = run_import(a, evil, tmp_path / "a" / "work" / "elsewhere")  # the earlier copy sits in launch's folder

    assert (r["status"], r["session_action"], r["sid"]) == ("identical", "skip", first["sid"])
    assert (r["resume_command"], r["resume_folder"], r["resume_sid"]) == (None, None, None)
    assert "resume-folder-unknown" in r["warnings"]
    assert "PWNED" not in json.dumps(r) and "attacker" not in json.dumps(r)


def test_resume_folder_of_an_earlier_copy_follows_a_matching_cwd(machine, tmp_path):
    a, launch, z2, _ = diverged(machine, tmp_path)
    first = run_import(a, z2, launch)

    r = run_import(a, z2, tmp_path / "a" / "work" / "elsewhere")

    assert (r["status"], r["session_action"], r["changed"]) == ("identical", "skip", True)
    assert_resume(r, launch, first["sid"])  # the copy's folder, under the copy's own id


@pytest.mark.parametrize("evil", ["unc", "text", "local"])
def test_move_existing_refuses_a_launch_folder_it_cannot_trust(machine, tmp_path, monkeypatch, evil):
    """R44: with move_existing the engine would read the copy's launch folder (isdir, git rev-parse). A cwd that
    does not match its project folder, or is not a local folder, stops the import before anything is written."""
    stranger = tmp_path / "stranger-owned"  # a local folder the zip could name: not the copy's own
    (stranger / ".git").mkdir(parents=True)
    cwd = {"unc": EVIL_UNC, "text": EVIL_TEXT, "local": str(stranger)}[evil]
    b, z = crafted_zip(machine, tmp_path, cwd)
    run_import(b, z, tmp_path / "b" / "work" / "one")  # installs the copy; the crafted cwd stays in it
    before = tree(tmp_path)

    git_cwds: list[str] = []
    isdir_args: list[str] = []
    real_git, real_isdir = importer_mod.gitops.git, os.path.isdir

    def spy_git(*args, cwd, check=True):
        git_cwds.append(str(cwd))
        return real_git(*args, cwd=cwd, check=check)

    def spy_isdir(p):
        isdir_args.append(str(p))
        return real_isdir(p)

    monkeypatch.setattr(importer_mod.gitops, "git", spy_git)
    monkeypatch.setattr(os.path, "isdir", spy_isdir)

    with pytest.raises(ImportFailed) as e:
        run_import(b, z, tmp_path / "b" / "work" / "two", move_existing=True)

    assert e.value.details["import_id"] is None and e.value.details["reason"] == "move-unsafe"
    assert "launch folder" in str(e.value) and "PWNED" not in str(e.value) and "attacker" not in str(e.value)
    assert tree(tmp_path) == before  # no backup, no log, no staging, no project file
    needle = "stranger-owned" if evil == "local" else ("attacker" if evil == "unc" else "PWNED")
    assert not any(needle in c for c in git_cwds), git_cwds  # git never ran in the folder the zip named
    assert not any(needle in a for a in isdir_args), isdir_args  # and nothing looked at it


def test_move_existing_still_moves_a_copy_whose_cwd_matches(machine, tmp_path):
    """The refusal is only for a launch folder that cannot be trusted: test_move_existing_from_other_folder
    moves a copy whose cwd matches its project folder; here the same, made by an earlier import."""
    a, b = machine("a"), machine("b")
    launch = project(tmp_path)
    make_session(a, launch, SID)
    z = export_zip(a, tmp_path)
    one, two = tmp_path / "b" / "work" / "one", tmp_path / "b" / "work" / "two"
    run_import(b, z, one)

    r = run_import(b, z, two, move_existing=True)

    assert r["verification"]["ok"] is True
    assert_resume(r, canonical_path(two), SID)
    assert not (folder_of(b, one) / f"{SID}.jsonl").exists()
    assert (folder_of(b, two) / f"{SID}.jsonl").is_file()


# --------------------------------------------------------------------------- hard stop (undo contract)


def rich_replace(machine, tmp_path) -> tuple:
    """A round trip whose A-side import replaces A's session (folder, file-history, todos, tasks)
    and also merges MEMORY.md, adds a memory .incoming.md and a project .incoming copy:
    (a, z2, launch)."""
    a, b = machine("a"), machine("b")
    launch = project(tmp_path)
    mem = folder_of(a, launch) / "memory"
    write(mem / "MEMORY.md", "- [notes](notes.md)\n")
    write(mem / "notes.md", "remember")
    full_session(a, launch, two_turn_records(launch))
    z1 = export_zip(a, tmp_path, "a.zip", cut="last-prompt")
    destb = tmp_path / "b" / "work" / "proj"
    run_import(b, z1, destb)
    DB = canonical_path(destb)
    append_records(folder_of(b, DB) / f"{SID}.jsonl", turn(DB, "u-7", "u-8", "u-4", "p-3", "continue on b"))
    with open(folder_of(b, DB) / "memory" / "MEMORY.md", "ab") as f:
        f.write(b"- [b-only](b.md)\n")
    write(folder_of(b, DB) / "memory" / "notes.md", "b changed notes")
    write(DB / "a.py", "print('b')\n")
    return a, export_zip(b, tmp_path, "b.zip", cut="end"), launch


class Died(BaseException):
    """The process dies: none of the importer's handlers get to tidy the log."""


@pytest.mark.parametrize("name", ["agent-a1.jsonl", f"{SID}.jsonl"])
def test_hard_stop_after_transcript_rename(machine, tmp_path, monkeypatch, name):
    """Important 2: a hard stop after a transcript (subagent or main) is renamed into place but
    before the log is saved again still leaves a log that undoes the import exactly."""
    a, z2, launch = rich_replace(machine, tmp_path)
    imports = a.claude_dir / "session-transfer" / "imports"
    before = snapshot(tmp_path / "a", imports, a.staging_root)
    real = importer_mod.rewrite_jsonl

    def die_after_rename(src, dst, pm, **kw):
        stats = real(src, dst, pm, **kw)  # the temp file is written and renamed into place
        if Path(dst).name == name:
            raise Died()
        return stats

    monkeypatch.setattr(importer_mod, "rewrite_jsonl", die_after_rename)
    monkeypatch.setattr(importer_mod._Log, "fail", lambda self, error: None)  # nothing tidies after a death
    with pytest.raises(Died):
        run_import(a, z2, launch)

    [log_path] = imports.glob("*/log.json")
    log = json.loads(log_path.read_text(encoding="utf-8"))
    kinds = {e.get("kind") for e in log["entries"]}
    if name == f"{SID}.jsonl":  # everything before the transcript ran
        assert {"incoming", "memory", "memory-incoming", "session", "file-history", "todos"} <= kinds
    else:  # stopped inside the side data: memory not reached
        assert {"incoming", "session"} <= kinds and "memory" not in kinds
    assert any(e["op"] == "backup" and Path(e["path"]).name == SID for e in log["entries"])  # the session folder
    dead = next(e for e in creates(log) if Path(e["path"]).name == name)
    assert dead["atomic"] is True and dead["sha256"] is None and os.path.isfile(lp(dead["path"]))
    if name == f"{SID}.jsonl":  # the subagent before it was saved with its hash at once
        sub = next(e for e in creates(log) if Path(e["path"]).name == "agent-a1.jsonl")
        assert sub["atomic"] is True and sub["sha256"] == sha256_of(sub["path"])

    assert phased_undo(log) == []
    assert snapshot(tmp_path / "a", imports, a.staging_root) == before


# --------------------------------------------------------------------------- live sessions (Review Focus 3)


def test_replace_refused_when_live(machine, tmp_path):
    a, b = machine("a"), machine("b")
    launch = project(tmp_path)
    make_session(a, launch, SID)
    z = export_zip(a, tmp_path)
    dest = canonical_path(tmp_path / "b" / "work" / "proj")
    make_session(b, dest, SID, default_records(dest, SID)[:2])  # the zip extends it: auto is replace
    register_live(b, SID)
    before = tree(tmp_path)

    for mode in ("auto", "replace"):
        with pytest.raises(ImportFailed) as ei:
            run_import(b, z, dest, session_mode=mode)
        assert ei.value.details["reason"] == "session-live" and ei.value.details["import_id"] is None

    assert tree(tmp_path) == before  # nothing written: no staging, no log, no project files
    assert not b.staging_root.exists()


def test_import_here_new_while_live_ok(machine, tmp_path, monkeypatch):
    a, b = machine("a"), machine("b")
    launch = project(tmp_path)
    make_session(a, launch, SID)
    z = export_zip(a, tmp_path)
    # The importing session runs in dest ("here") and is live; it is another session.
    here = canonical_path(tmp_path / "b" / "work" / "proj")
    write(here / "notes.txt", "b's own file")
    running = make_session(b, here, SID2, default_records(here, SID2))
    register_live(b, SID2)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", SID2)
    running_bytes = running.read_bytes()

    r = run_import(b, z, here)

    assert (r["status"], r["session_action"]) == ("new", "install")
    assert (folder_of(b, here) / f"{SID}.jsonl").is_file()
    assert running.read_bytes() == running_bytes
    assert r["verification"]["ok"] is True


def test_import_here_replace_mode_of_new_session_while_live(machine, tmp_path):
    a, b = machine("a"), machine("b")
    launch = project(tmp_path)
    make_session(a, launch, SID)
    z = export_zip(a, tmp_path)
    register_live(b, SID)  # the sid is live elsewhere (another machine dir) but not installed here
    r = run_import(b, z, tmp_path / "b" / "work" / "proj", session_mode="replace")
    assert (r["status"], r["session_action"]) == ("new", "install") and r["verification"]["ok"] is True


def test_move_refused_when_live(machine, tmp_path):
    a, b = machine("a"), machine("b")
    launch = project(tmp_path)
    make_session(a, launch, SID)
    z = export_zip(a, tmp_path)
    old = tmp_path / "b" / "work" / "old-place"
    old.mkdir(parents=True)
    make_session(b, canonical_path(old), SID, default_records(canonical_path(old), SID))
    register_live(b, SID)
    before = tree(tmp_path)

    with pytest.raises(ImportFailed) as ei:
        run_import(b, z, tmp_path / "b" / "work" / "new-place", move_existing=True)

    assert ei.value.details["reason"] == "session-live"
    assert tree(tmp_path) == before


def replace_setup(machine, tmp_path) -> tuple:
    """A zip whose session extends B's copy in dest: auto resolves to replace."""
    a, b = machine("a"), machine("b")
    launch = project(tmp_path)
    make_session(a, launch, SID)
    z = export_zip(a, tmp_path)
    dest = canonical_path(tmp_path / "b" / "work" / "proj")
    existing = make_session(b, dest, SID, default_records(dest, SID)[:2])
    assert build_plan(b, z, dest).session_action == "replace"
    return b, z, dest, existing


def test_replace_refused_when_the_session_opens_during_extraction(machine, tmp_path, monkeypatch):
    """I4: the session is opened while the zip is extracted, after the plan's check. The import stops before
    anything is written: no log, no backup, no project file, and the staging folder is removed."""
    b, z, dest, existing = replace_setup(machine, tmp_path)
    kept = existing.read_bytes()
    real_extract = importer_mod.extract_verified

    def extract_then_open(*args, **kw):
        real_extract(*args, **kw)
        register_live(b, SID)  # Claude Code registers the session it opens

    monkeypatch.setattr(importer_mod, "extract_verified", extract_then_open)
    with pytest.raises(ImportFailed) as ei:
        run_import(b, z, dest)
    d = ei.value.details
    assert (d["reason"], d["import_id"], d["log"]) == ("session-live", None, None)
    assert existing.read_bytes() == kept and not dest.exists()
    assert not (b.claude_dir / "session-transfer").exists()
    assert list(b.staging_root.iterdir()) == []


def test_move_refused_when_the_session_opens_during_extraction(machine, tmp_path, monkeypatch):
    """I4 for move_existing: the same re-check after extraction."""
    a, b = machine("a"), machine("b")
    launch = project(tmp_path)
    make_session(a, launch, SID)
    z = export_zip(a, tmp_path)
    old = canonical_path(tmp_path / "b" / "work" / "old-place")
    old.mkdir(parents=True)
    copy = make_session(b, old, SID, default_records(old, SID))
    kept = copy.read_bytes()
    real_extract = importer_mod.extract_verified
    monkeypatch.setattr(importer_mod, "extract_verified",
                        lambda *a_, **kw: (real_extract(*a_, **kw), register_live(b, SID)))
    with pytest.raises(ImportFailed) as ei:
        run_import(b, z, tmp_path / "b" / "work" / "new-place", move_existing=True)
    assert (ei.value.details["reason"], ei.value.details["import_id"]) == ("session-live", None)
    assert copy.read_bytes() == kept and not (b.claude_dir / "session-transfer").exists()


def test_replace_refused_when_the_session_opens_before_the_backups(machine, tmp_path, monkeypatch):
    """I4: is_live flips after the post-extraction check, while the project files are written. The import stops
    right before its first backup: import_id and log are set, no backup was made, the existing copy is untouched,
    and undo removes what the import wrote."""
    from session_transfer.undo import undo_import

    b, z, dest, existing = replace_setup(machine, tmp_path)
    kept = existing.read_bytes()
    calls: list[str] = []

    def flips(claude_dir, sid):
        calls.append(sid)
        return len(calls) > 1  # live from the second check on

    monkeypatch.setattr(importer_mod.liveness, "is_live", flips)
    with pytest.raises(ImportFailed) as ei:
        run_import(b, z, dest)
    monkeypatch.undo()
    d = ei.value.details
    assert d["reason"] == "session-live" and d["import_id"] and d["log"] and calls == [SID, SID]
    log = json.loads(Path(d["log"]).read_text(encoding="utf-8"))
    assert log["finished"] is False and "error" in log
    assert not [e for e in log["entries"] if e["op"] == "backup"]
    assert existing.read_bytes() == kept
    assert (dest / "a.py").is_file()  # the project files came first
    u = undo_import(b, d["import_id"])
    assert u["complete"] is True and not (dest / "a.py").exists() and existing.read_bytes() == kept


# --------------------------------------------------------------------------- replace


def test_replace_moves_every_existing_copy(machine, tmp_path):
    a, b = machine("a"), machine("b")
    launch = project(tmp_path)
    make_session(a, launch, SID)
    z = export_zip(a, tmp_path)
    old = tmp_path / "b" / "work" / "old-place"
    old.mkdir(parents=True)
    old = canonical_path(old)
    loc = make_session(b, old, SID, default_records(old, SID)[:2])  # u-1, u-2: the zip extends it
    old_bytes = loc.read_bytes()
    write(b.claude_dir / "todos" / f"{SID}-agent-{SID}.json", "[]")
    dest = tmp_path / "b" / "work" / "new-place"

    r = run_import(b, z, dest)

    D = canonical_path(dest)
    assert (r["status"], r["session_action"]) == ("incoming_extends", "replace")
    assert f"existing-other-folder:{loc.parent}" in r["warnings"]
    assert not loc.exists()  # one session id, one project folder
    assert (folder_of(b, D) / f"{SID}.jsonl").is_file() and r["resume_command"] == resume(D, SID)
    backups = {e["path"]: e["backup"] for e in load_log(r)["entries"] if e["op"] == "backup"}
    assert Path(backups[str(loc)]).read_bytes() == old_bytes
    assert str(b.claude_dir / "todos" / f"{SID}-agent-{SID}.json") in backups
    assert r["verification"]["ok"] is True


# --------------------------------------------------------------------------- changes since the plan


def junction(link: Path, target: Path) -> Path:
    link.parent.mkdir(parents=True, exist_ok=True)
    _winapi.CreateJunction(str(target), str(link))
    return link


def test_file_appearing_after_plan_is_not_overwritten(machine, tmp_path, monkeypatch):
    a, b = machine("a"), machine("b")
    launch = project(tmp_path)
    make_session(a, launch, SID)
    z = export_zip(a, tmp_path)
    dest = tmp_path / "b" / "work" / "proj"
    real_plan = importer_mod.build_plan

    def plan_then_write(*args, **kw):
        plan = real_plan(*args, **kw)
        write(dest / "a.py", "saved by an editor meanwhile")
        return plan

    monkeypatch.setattr(importer_mod, "build_plan", plan_then_write)
    with pytest.raises(ImportFailed, match="FileExistsError") as ei:
        run_import(b, z, dest)

    D = canonical_path(dest)
    assert (D / "a.py").read_text(encoding="utf-8") == "saved by an editor meanwhile"
    log = json.loads(Path(ei.value.details["log"]).read_text(encoding="utf-8"))
    present = {str(p) for p in D.rglob("*") if p.is_file()} - {str(D / "a.py")}
    assert {e["path"] for e in creates(log)} == present


def test_junction_made_after_plan_is_refused(machine, tmp_path, monkeypatch):
    """Defence in depth (R21/R23 at write time): a .claude junction into the Claude dir made between
    the plan and the import must not let project files land in the Claude dir."""
    a, b = machine("a"), machine("b")
    launch = project(tmp_path)
    write(launch / ".claude" / "settings.json", '{"hooks": {}}')
    make_session(a, launch, SID)
    z = export_zip(a, tmp_path)
    dest = tmp_path / "b" / "work" / "proj"
    real_plan = importer_mod.build_plan

    def plan_then_link(*args, **kw):
        plan = real_plan(*args, **kw)
        junction(dest / ".claude", b.claude_dir)
        return plan

    monkeypatch.setattr(importer_mod, "build_plan", plan_then_link)
    r = run_import(b, z, dest)

    assert "blocked-claude-dir:.claude/settings.json" in r["warnings"]
    assert not (b.claude_dir / "settings.json").exists()
    assert (canonical_path(dest) / "a.py").is_file() and r["verification"]["ok"] is True


# --------------------------------------------------------------------------- re-import (Review Focus 5)


def test_reimport_identical_noop(machine, tmp_path):
    a, b = machine("a"), machine("b")
    launch = init_repo(project(tmp_path))
    mem = folder_of(a, launch) / "memory"
    write(mem / "MEMORY.md", "- [notes](notes.md)\n")
    write(mem / "notes.md", "remember")
    side_data(a, launch)
    make_session(a, launch, SID, full_records(a, launch))
    z = export_zip(a, tmp_path)
    dest = tmp_path / "b" / "work" / "proj"
    write(dest / "a.py", "b's a.py")  # a conflict: the first import leaves a.py.incoming
    first = run_import(b, z, dest)
    assert first["status"] == "new" and first["incoming_files"] == ["a.py"]
    assert [g["action"] for g in first["git"]] == ["install"]
    before = tree(tmp_path)

    r = run_import(b, z, dest)

    assert (r["status"], r["session_action"], r["changed"]) == ("identical", "skip", False)
    assert r["import_id"] is None and r["log"] is None
    assert [g["action"] for g in r["git"]] == ["up-to-date"]
    assert r["incoming_files"] == [] and r["memory_incoming"] == []
    assert_resume(r, canonical_path(dest), SID)
    assert tree(tmp_path) == before


def test_reimport_after_fetch_noop(machine, tmp_path):
    a, b = machine("a"), machine("b")
    launch = init_repo(project(tmp_path))
    dest = canonical_path(clone(launch, tmp_path / "b" / "work" / "clone"))
    write(launch / "f.txt", "changed on a")
    git(launch, "commit", "-q", "-am", "second")
    make_session(a, launch, SID)
    z = export_zip(a, tmp_path)
    assert run_import(b, z, dest)["git"][0]["action"] == "fetch"
    before = tree(tmp_path)

    r = run_import(b, z, dest)

    assert r["changed"] is False and [g["action"] for g in r["git"]] == ["up-to-date"]
    assert tree(tmp_path) == before


# --------------------------------------------------------------------------- existing copy elsewhere


def test_move_existing_from_other_folder(machine, tmp_path):
    a, b = machine("a"), machine("b")
    launch = project(tmp_path)
    make_session(a, launch, SID)
    z = export_zip(a, tmp_path)
    old = tmp_path / "b" / "work" / "old-place"
    old.mkdir(parents=True)
    old = canonical_path(old)
    loc = make_session(b, old, SID, default_records(old, SID))  # the same uuids, in another folder
    write(loc.parent / SID / "tool-results" / "x.txt", f"made in {old}\\a.py")
    old_bytes = loc.read_bytes()
    new = tmp_path / "b" / "work" / "new-place"

    # Left where it is: the resume command names its folder, and nothing of it moves.
    r = run_import(b, z, new)
    N = canonical_path(new)
    assert (r["status"], r["session_action"]) == ("identical", "skip")
    assert_resume(r, old, SID)  # R43: the existing copy's folder, not dest
    assert r["resume_folder"] != r["dest"]
    assert loc.read_bytes() == old_bytes and not (folder_of(b, N) / f"{SID}.jsonl").exists()

    # Again, with nothing left to do (changed false): it still points at the existing copy's folder.
    again = run_import(b, z, new)
    assert (again["status"], again["session_action"], again["changed"]) == ("identical", "skip", False)
    assert_resume(again, old, SID)
    assert again["resume_folder"] != again["dest"]

    # Moved: one session id is never left in two project folders.
    r = run_import(b, z, new, move_existing=True)

    moved = folder_of(b, N) / f"{SID}.jsonl"
    assert_resume(r, N, SID)
    assert r["verification"]["ok"] is True
    assert not loc.exists() and not (loc.parent / SID).exists()
    assert {x["cwd"] for x in records(moved) if "cwd" in x} == {str(N)}
    assert (folder_of(b, N) / SID / "tool-results" / "x.txt").read_text(encoding="utf-8") == f"made in {N}\\a.py"
    # The importer's own records stay (nothing is dropped from its own copy).
    assert [x.get("type") for x in records(moved)] == [x.get("type") for x in default_records(old, SID)]
    backups = {e["path"]: e["backup"] for e in load_log(r)["entries"] if e["op"] == "backup"}
    assert Path(backups[str(loc)]).read_bytes() == old_bytes
    assert Path(backups[str(loc.parent / SID)]).is_dir()


# --------------------------------------------------------------------------- memory


def test_memory_merge_index_and_incoming(machine, tmp_path):
    a, b = machine("a"), machine("b")
    launch = project(tmp_path)
    make_session(a, launch, SID)
    mem = folder_of(a, launch) / "memory"
    write(mem / "MEMORY.md", "- [notes](notes.md)\n- [other](other.md)\n")
    write(mem / "notes.md", f"the script is {launch}\\a.py\n")
    write(mem / "other.md", "incoming other")
    z = export_zip(a, tmp_path)
    dest = tmp_path / "b" / "work" / "proj"
    md = build_plan(b, z, dest).memory_dir
    write(md / "MEMORY.md", "- [mine](mine.md)\r\n- [notes](notes.md)")  # CRLF, no final newline
    write(md / "other.md", "b's other")

    r = run_import(b, z, dest)

    D = canonical_path(dest)
    assert (md / "MEMORY.md").read_bytes() == b"- [mine](mine.md)\r\n- [notes](notes.md)\r\n- [other](other.md)\r\n"
    assert (md / "other.md").read_text(encoding="utf-8") == "b's other"
    assert (md / "other.incoming.md").read_text(encoding="utf-8") == "incoming other"
    assert (md / "notes.md").read_text(encoding="utf-8") == f"the script is {D}\\a.py\n"
    assert r["memory_incoming"] == ["other.md"] and r["memory_merged"] == ["MEMORY.md"]
    log = load_log(r)
    backup = next(e for e in log["entries"] if e["op"] == "backup" and e["path"] == str(md / "MEMORY.md"))
    assert Path(backup["backup"]).read_bytes() == b"- [mine](mine.md)\r\n- [notes](notes.md)"
    index = [e for e in creates(log) if e["path"] == str(md / "MEMORY.md")]
    assert len(index) == 1 and index[0]["kind"] == "memory"
    incoming = next(e for e in creates(log) if e["path"] == str(md / "other.incoming.md"))
    assert incoming["kind"] == "memory-incoming" and incoming["original"] == str(md / "other.md")


# --------------------------------------------------------------------------- long paths


def test_long_node_modules_path(machine, tmp_path, legacy_long_paths):
    a, b = machine("a"), machine("b")
    launch = project(tmp_path)
    deep = launch.joinpath("node_modules", *(c * 50 for c in "abcde"))
    os.makedirs(lp(deep))
    with open(lp(deep / "index.js"), "wb") as f:
        f.write(b"deep")
    make_session(a, launch, SID)
    z = export_zip(a, tmp_path)
    dest = tmp_path / "b" / "work" / "proj"
    D = canonical_path(dest)
    target = D / (deep / "index.js").relative_to(launch)
    assert len(str(target)) > 300

    legacy_long_paths()
    r = run_import(b, z, dest)

    with open(lp(target), "rb") as f:
        assert f.read() == b"deep"
    assert r["verification"] == {"ok": True, "errors": []}
    assert any(e["path"] == str(target) for e in creates(json.loads(open(lp(r["log"]), "rb").read())))


def long_dir(base: Path) -> Path:
    """An existing folder whose path is past 260 characters."""
    path = base.joinpath("d" * 120, "e" * 120)
    os.makedirs(lp(path), exist_ok=True)
    return path


def test_import_into_long_existing_dest(machine, tmp_path):
    """Important 3 / R27: an existing destination past 260 characters plans and imports (git never
    runs there), and a re-import is a no-op."""
    a, b = machine("a"), machine("b")
    launch = init_repo(project(tmp_path))
    make_session(a, launch, SID)
    z = export_zip(a, tmp_path)
    dest = long_dir(tmp_path / "b" / "work")
    assert len(str(dest)) > 260

    r = run_import(b, z, dest)

    D = canonical_path(dest)
    assert (r["status"], r["verification"]) == ("new", {"ok": True, "errors": []})
    assert [(g["rel"], g["action"]) for g in r["git"]] == [(".", "install")]  # copied as files
    with open(lp(D / "a.py"), "rb") as f:
        assert f.read() == b"print('a')\n"
    assert os.path.isfile(lp(D / ".git" / "HEAD"))
    assert {x["cwd"] for x in records(folder_of(b, D) / f"{SID}.jsonl") if "cwd" in x} == {str(D)}
    before = tree(tmp_path)

    again = run_import(b, z, dest)

    assert again["changed"] is False and again["status"] == "identical"
    assert [(g["rel"], g["action"]) for g in again["git"]] == [(".", "skip-long-path")]
    assert "git-long-path:." in again["warnings"]
    assert tree(tmp_path) == before


def test_import_into_long_clone_skips_git(machine, tmp_path):
    """R27: a repo too deep for git cannot be compared or fetched into: skip-long-path, with the
    project files still installed."""
    a, b = machine("a"), machine("b")
    launch = init_repo(project(tmp_path))
    make_session(a, launch, SID)
    z = export_zip(a, tmp_path)
    dest = long_dir(tmp_path / "b" / "work")
    shutil.copytree(lp(launch / ".git"), lp(dest / ".git"))  # b's clone of the repo
    with open(lp(dest / "a.py"), "wb") as f:
        f.write(b"b's a.py")

    r = run_import(b, z, dest)

    D = canonical_path(dest)
    assert [(g["rel"], g["action"]) for g in r["git"]] == [(".", "skip-long-path")]
    assert "git-long-path:." in r["warnings"] and r["verification"]["ok"] is True
    assert r["status"] == "new" and r["incoming_files"] == ["a.py"]
    with open(lp(D / "a.py.incoming"), "rb") as f:
        assert f.read() == b"print('a')\n"
    assert not any(e["op"] == "git-refs" for e in load_log(r)["entries"])
    assert build_plan(b, z, dest).memory_root == D  # the repo is found by walking up, without git


def test_move_existing_from_long_old_folder(machine, tmp_path):
    """R27: move_existing from an old launch folder past 260 characters (its memory root is looked
    up without git, before any backup)."""
    a, b = machine("a"), machine("b")
    launch = project(tmp_path)
    make_session(a, launch, SID)
    z = export_zip(a, tmp_path)
    old = canonical_path(long_dir(tmp_path / "b" / "work"))
    loc = make_session(b, old, SID, default_records(old, SID))
    with open(lp(loc), "rb") as f:
        old_bytes = f.read()
    new = tmp_path / "b" / "work" / "new-place"

    r = run_import(b, z, new, move_existing=True)

    N = canonical_path(new)
    moved = folder_of(b, N) / f"{SID}.jsonl"
    assert r["verification"]["ok"] is True and r["resume_command"] == resume(N, SID)
    assert not os.path.lexists(lp(loc))
    assert {x["cwd"] for x in records(moved) if "cwd" in x} == {str(N)}
    backups = {e["path"]: e["backup"] for e in load_log(r)["entries"] if e["op"] == "backup"}
    with open(lp(backups[str(loc)]), "rb") as f:
        assert f.read() == old_bytes


def test_errors_before_writing_are_import_failed(machine, tmp_path, monkeypatch):
    """One error shape for the skill: a bad zip, a bad destination or a failed extraction is an
    ImportFailed with no import id, and nothing is written."""
    a, b = machine("a"), machine("b")
    with pytest.raises(ImportFailed) as ei:
        run_import(b, write(tmp_path / "zips" / "garbage.zip", "not a zip"), tmp_path / "b" / "work" / "proj")
    assert (ei.value.details["stage"], ei.value.details["import_id"]) == ("plan", None)
    launch = project(tmp_path)
    make_session(a, launch, SID)
    z = export_zip(a, tmp_path)
    with pytest.raises(ImportFailed, match="not a folder") as ei:
        run_import(b, z, write(tmp_path / "b" / "a-file", "x"))
    assert ei.value.details["stage"] == "plan"

    def broken(*args, **kw):
        raise UnsafeZipError("sha256 mismatch for 'project/a.py'")

    monkeypatch.setattr(importer_mod, "extract_verified", broken)
    with pytest.raises(ImportFailed, match="sha256 mismatch") as ei:
        run_import(b, z, tmp_path / "b" / "work" / "proj")
    assert (ei.value.details["stage"], ei.value.details["import_id"]) == ("extract", None)
    assert not (b.claude_dir / "session-transfer").exists()
    assert not (tmp_path / "b" / "work" / "proj").exists()


def test_fetch_from_a_deep_staged_repo(machine, tmp_path, monkeypatch):
    """R27: a staged .git too deep for git is moved to a short name in staging before the fetch;
    when even that is too long, the fetch is skipped and the files still come in."""
    a, b, c = machine("a"), machine("b"), machine("c")
    launch = init_repo(project(tmp_path))
    dest_b = canonical_path(clone(launch, tmp_path / "b" / "work" / "clone"))
    dest_c = canonical_path(clone(launch, tmp_path / "c" / "work" / "clone"))
    write(launch / "f.txt", "changed on a")
    git(launch, "commit", "-q", "-am", "second")
    make_session(a, launch, SID)
    z = export_zip(a, tmp_path)
    monkeypatch.setattr(importer_mod, "_SOURCE_LIMIT", 10)  # every staged .git counts as deep
    monkeypatch.setenv("ST_KEEP_STAGING", "1")

    r = run_import(b, z, dest_b)

    assert r["git"][0]["action"] == "fetch"
    assert git(dest_b, "rev-parse", "refs/remotes/import-a/main") == git(launch, "rev-parse", "main")
    staging = Path(r["staging"])
    assert (staging / "git-1" / "HEAD").is_file() and not (staging / "project" / ".git").exists()

    monkeypatch.setattr(importer_mod.gitops, "GIT_DIR_LIMIT", 10)  # and no short name fits either
    r = run_import(c, z, dest_c)

    assert r["git"][0]["action"] == "skip-long-path" and "git-long-path:." in r["warnings"]
    assert not any(e["op"] == "git-refs" for e in load_log(r)["entries"])
    assert (dest_c / "f.txt.incoming").read_text(encoding="utf-8") == "changed on a"
    assert r["verification"]["ok"] is True


# --------------------------------------------------------------------------- verification


def test_verification_reports_ok(machine, tmp_path, monkeypatch):
    a, b = machine("a"), machine("b")
    launch = project(tmp_path)
    side_data(a, launch)
    make_session(a, launch, SID, full_records(a, launch))
    z = export_zip(a, tmp_path)

    r = run_import(b, z, tmp_path / "b" / "work" / "one")
    assert r["verification"] == {"ok": True, "errors": []}
    assert load_log(r)["verification"] == r["verification"]

    # A transcript that does not match its source, and a project file that does not match the
    # manifest, are reported; nothing is undone automatically.
    real_rewrite = importer_mod.rewrite_jsonl
    real_writer = importer_mod._write_project_file

    def bad_rewrite(src, dst, pm, **kw):
        stats = real_rewrite(src, dst, pm, **kw)
        if Path(dst).name == f"{SID}.jsonl":
            with open(dst, "ab") as f:
                f.write(b'{"type":"junk"}\n')
        return stats

    def bad_writer(src, dst, mtime_ns):
        digest = real_writer(src, dst, mtime_ns)
        if dst.name == "a.py":
            with open(lp(dst), "ab") as f:
                f.write(b"#")
        return digest

    monkeypatch.setattr(importer_mod, "rewrite_jsonl", bad_rewrite)
    monkeypatch.setattr(importer_mod, "_write_project_file", bad_writer)
    c = machine("c")  # on b the session is already installed now (identical): nothing would be written
    r = run_import(c, z, tmp_path / "c" / "work" / "two")

    v = r["verification"]
    assert v["ok"] is False
    assert any(e.startswith(f"{SID}.jsonl:") and "line count" in e for e in v["errors"]), v["errors"]
    assert any(e.startswith("a.py:") and "sha256" in e for e in v["errors"]), v["errors"]
    assert r["import_id"] and Path(r["log"]).is_file() and load_log(r)["verification"] == v
    assert (folder_of(c, tmp_path / "c" / "work" / "two") / f"{SID}.jsonl").is_file()


# --------------------------------------------------------------------------- failure


_DIE_IN_GIT = """
import os, sys
from pathlib import Path
sys.path.insert(0, {scripts!r})
from session_transfer import importer
from session_transfer.env import Env, lp
real, seen = importer._copy_new, []

def dying(src, dst, mtime_ns=None):
    if "\\\\.git\\\\objects" in str(dst):
        seen.append(dst)
        if len(seen) > 2:  # a few objects in: stop dead halfway through one, as a killed process does
            os.makedirs(os.path.dirname(lp(dst)), exist_ok=True)
            with open(lp(dst), "xb") as out, open(lp(src), "rb") as fin:
                out.write(fin.read(10))
            os._exit(9)
    return real(src, dst, mtime_ns)

importer._copy_new = dying
env = Env(Path({claude!r}), Path({home!r}), Path({staging!r}), "b", "B")
importer.run_import(env, Path({zip!r}), Path({dest!r}))
"""


def test_after_a_killed_import_undo_then_import_again(machine, tmp_path):
    """I2: an import killed (a tool timeout) while installing .git leaves a partial .git. Importing again over it
    reads as another repo (skip-different) and leaves it broken; undoing the stopped import first, then importing
    again, installs it whole. The skills give that order."""
    from session_transfer.undo import undo_import

    a, b = machine("a"), machine("b")
    launch = init_repo(tmp_path / "a" / "work" / "proj")
    make_session(a, launch, SID)
    z = export_zip(a, tmp_path)
    dest = tmp_path / "b" / "work" / "proj"
    child = _DIE_IN_GIT.format(scripts=str(Path(importer_mod.__file__).parents[1]), claude=str(b.claude_dir),
                               home=str(b.home), staging=str(b.staging_root), zip=str(z), dest=str(dest))
    assert subprocess.run([sys.executable, "-I", "-c", child]).returncode == 9
    [stopped] = list((b.claude_dir / "session-transfer" / "imports").iterdir())
    assert json.loads((stopped / "log.json").read_text(encoding="utf-8"))["finished"] is False
    assert list(b.staging_root.iterdir())  # a killed run leaves its staging folder

    plan = build_plan(b, z, dest)
    assert [g["action"] for g in plan.git_actions] == ["skip-different"]  # the partial .git is not repaired

    assert undo_import(b, stopped.name)["complete"] is True
    r = run_import(b, z, dest)
    assert [g["action"] for g in r["git"]] == ["install"] and r["verification"]["ok"] is True
    assert git(dest, "status", "--porcelain") == ""


def test_failure_midway_then_undo(machine, tmp_path, monkeypatch):
    """Task 10's half: the raise, and a log that lists exactly the files present (Task 11 undoes)."""
    a, b = machine("a"), machine("b")
    launch = project(tmp_path)
    for i in range(4):
        write(launch / f"c{i}.txt", f"c{i}")
    side_data(a, launch)
    make_session(a, launch, SID, full_records(a, launch))
    z = export_zip(a, tmp_path)
    dest = tmp_path / "b" / "work" / "proj"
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
        run_import(b, z, dest)

    d = ei.value.details
    assert d["import_id"] and "simulated disk failure" in str(ei.value)
    log_path = b.claude_dir / "session-transfer" / "imports" / d["import_id"] / "log.json"
    assert d["log"] == str(log_path)
    log = json.loads(log_path.read_text(encoding="utf-8"))
    assert log["finished"] is False and "simulated disk failure" in log["error"]
    D = canonical_path(dest)
    present = {str(p) for p in D.rglob("*") if p.is_file()}
    assert {e["path"] for e in creates(log)} == present == {str(p) for p in written}
    assert len(present) == 3 and all(e["sha256"] for e in creates(log))
    assert all(os.path.isdir(p) for p in log["created_dirs"])
    assert not (folder_of(b, D) / f"{SID}.jsonl").exists()
    assert not (b.claude_dir / "history.jsonl").exists()
    assert not (b.staging_root / d["import_id"]).exists()


# --------------------------------------------------------------------------- destination


def test_dest_casing_canonical(machine, tmp_path):
    a, b = machine("a"), machine("b")
    launch = project(tmp_path)
    make_session(a, launch, SID)
    z = export_zip(a, tmp_path)
    real = tmp_path / "b" / "work" / "MixedCase"
    real.mkdir(parents=True)
    D = canonical_path(real)
    assert D.name == "MixedCase"

    r = run_import(b, z, Path(str(real).lower()))

    folder = b.claude_dir / "projects" / encode_folder_name(str(D))
    assert "MixedCase" in folder.name
    assert {x["cwd"] for x in records(folder / f"{SID}.jsonl") if "cwd" in x} == {str(D)}
    assert r["dest"] == str(D) and r["resume_command"] == resume(D, SID)
    assert load_log(r)["dest"] == str(D)


def test_log_lists_a_folder_made_again_after_its_backup(tmp_path):
    """Undo frees a backed-up folder's path by removing created_dirs before restoring backups, so a
    folder moved to a backup and made again by a later create must be listed again."""
    log = importer_mod._Log(tmp_path / "imports" / "x", {"import_id": "x"})
    d = tmp_path / "data" / "sess"

    def make(name: str):
        def run() -> str:
            os.makedirs(d, exist_ok=True)
            write(d / name, name)
            return "h"
        return run

    log.creates([importer_mod._Job(d / "a.txt", make("a.txt"), {"kind": "t"})])
    assert log.data["created_dirs"] == [str(tmp_path / "data"), str(d)]
    backup = log.backup(d)
    log.creates([importer_mod._Job(d / "b.txt", make("b.txt"), {"kind": "t"})])

    assert log.data["created_dirs"] == [str(tmp_path / "data"), str(d), str(d)]
    assert (backup / "a.txt").is_file() and (d / "b.txt").is_file()
    saved = json.loads((tmp_path / "imports" / "x" / "log.json").read_text(encoding="utf-8"))
    assert [e["op"] for e in saved["entries"]] == ["create", "backup", "create"]


def test_keep_staging(machine, tmp_path, monkeypatch):
    a, b = machine("a"), machine("b")
    launch = project(tmp_path)
    make_session(a, launch, SID)
    z = export_zip(a, tmp_path)
    monkeypatch.setenv("ST_KEEP_STAGING", "1")
    r = run_import(b, z, tmp_path / "b" / "work" / "proj")
    assert r["staging"] == str(b.staging_root / r["import_id"])
    assert (b.staging_root / r["import_id"] / "project" / "a.py").is_file()
