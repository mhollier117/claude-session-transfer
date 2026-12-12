"""Task 12: zip discovery (findzips) and the JSON command line (cli, scripts/st.py)."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from session_transfer import FORMAT, FORMAT_VERSION, __version__, cli, findzips
from session_transfer.env import Env, canonical_path, default_env
from session_transfer.exporter import ExportOptions
from session_transfer.findzips import find_zips, removable_roots

from conftest import make_session
from test_importer import (SID, diverged, export_zip, folder_of, full_records, init_repo, project, side_data,
                           two_turn_records, write)
from test_planner import with_manifest

ST = Path(__file__).resolve().parents[1] / "scripts" / "st.py"
ISO_UTC = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ")
OMEGA = "\u03a9"  # outside cp1252: a stdout that is not UTF-8 cannot print it


# --------------------------------------------------------------------------- helpers


def child_env(m: Env | None = None) -> dict[str, str]:
    """The environment of a child CLI: ours, minus the session variables, and the fake machine's identity."""
    out = {k: v for k, v in os.environ.items()
           if k.upper() not in ("CLAUDE_CODE_SESSION_ID", "CLAUDE_CONFIG_DIR", "ST_KEEP_STAGING")}
    if m is not None:
        out["USERNAME"], out["COMPUTERNAME"] = m.username, m.computer
    return out


def machine_flags(m: Env) -> list[str]:
    return ["--claude-dir", str(m.claude_dir), "--home", str(m.home), "--staging-root", str(m.staging_root)]


def run_st(args: list[str], cwd: Path, m: Env | None = None) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-I", str(ST), *args], cwd=cwd, env=child_env(m),
                          capture_output=True, encoding="utf-8")


def st(m: Env, cwd: Path, *args: str, ok: bool = True) -> dict:
    """Run one CLI command on fake machine m; check the contract and return the parsed JSON.

    The contract: stdout is exactly one JSON object, stderr is empty, and the exit code is 0 for
    ok:true and 1 for ok:false.
    """
    proc = run_st([*args, *machine_flags(m)], cwd, m)
    assert proc.stderr == "", proc.stderr
    out = json.loads(proc.stdout)  # fails on anything but one object
    assert isinstance(out, dict) and out["ok"] is ok, out
    assert proc.returncode == (0 if ok else 1)
    return out


def run_main(capsys, *args: str) -> tuple[int, dict]:
    code = cli.main(list(args))
    captured = capsys.readouterr()
    assert captured.err == ""
    return code, json.loads(captured.out)


def uid(n: int) -> str:
    """A canonical session id for a zip that only needs a manifest (find and inspect show it)."""
    return f"a0000000-0000-4000-8000-{n:012x}"


def session_zip(path: Path, *, sid: str = SID, title: str | None = "A session", launch: str = "C:\\work\\myproj",
                user: str = "alice", computer: str = "ALICE-PC", created_at: str = "2026-12-10T10:00:00.000000Z",
                mtime: float | None = None) -> Path:
    """A zip with a valid manifest and nothing else (find only reads the manifest)."""
    manifest = {"format": FORMAT, "format_version": FORMAT_VERSION, "created_at": created_at,
                "exporter": {"username": user, "computer": computer, "home": "C:\\Users\\alice"},
                "source": {"sid": sid, "title": title, "launch_folder": launch}}
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("manifest.json", json.dumps(manifest))
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


# --------------------------------------------------------------------------- --version


def test_cli_version(tmp_path):
    cwd = tmp_path / "elsewhere"  # not the repo: st.py must not depend on the current folder
    cwd.mkdir()
    for args in (["--version"], ["version"]):
        proc = run_st(args, cwd)
        assert proc.stderr == "" and proc.returncode == 0
        assert json.loads(proc.stdout) == {"ok": True, "version": "1.0.0"} == {"ok": True, "version": __version__}
        assert proc.stdout.count("\n") == 1


def test_cli_version_in_process(capsys):
    assert run_main(capsys, "--version") == (0, {"ok": True, "version": __version__})
    assert run_main(capsys, "version") == (0, {"ok": True, "version": __version__})


# --------------------------------------------------------------------------- the round trip, as the skills drive it


def test_cli_export_import_subprocess(machine, tmp_path):
    a, b = machine("a"), machine("b")
    work = tmp_path / "cwd"
    work.mkdir()
    launch = project(tmp_path)
    side_data(a, launch)
    make_session(a, launch, SID, full_records(a, launch))

    listing = st(a, work, "sessions", "--project", str(launch))
    assert [s["sid"] for s in listing["sessions"]] == [SID]
    assert listing["sessions"][0]["title"] == "My session" and listing["sessions"][0]["size"] > 0

    usb = tmp_path / f"usb {OMEGA}"
    zip_path = usb / f"{OMEGA} it's.zip"
    dry = st(a, work, "export", "--session", SID, "--dry-run", "--out", str(zip_path))
    assert dry["session"]["sid"] == SID and dry["project"]["included"] is True and dry["out"] == str(zip_path)
    assert not usb.exists() and not (a.claude_dir / "session-transfer").exists()  # a dry run writes nothing

    exported = st(a, work, "export", "--session", SID, "--out", str(zip_path))
    assert exported["zip"] == str(zip_path) and zip_path.is_file() and exported["cut_mode"] == "end"

    found = st(b, work, "find", "--root", str(usb))
    assert [z["path"] for z in found["zips"]] == [str(zip_path)]
    assert found["zips"][0]["sid"] == SID
    assert found["zips"][0]["exporter"] == {"username": "a", "computer": "A"}

    info = st(b, work, "inspect", "--zip", str(zip_path))
    assert (info["sid"], info["title"], info["project"]) == (SID, "My session", "myproj")
    assert info["exporter"] == {"username": "a", "computer": "A"} and info["launch_folder"] == str(launch)
    assert isinstance(info["files"], int) and info["files"] > 0 and "manifest" not in info

    dest = tmp_path / "b" / "work" / f"{OMEGA} proj"
    planned = st(b, work, "plan", "--zip", str(zip_path), "--dest", str(dest))
    assert planned["session"]["status"] == "new" and planned["session"]["action"] == "install"
    assert not dest.exists()

    done = st(b, work, "import", "--zip", str(zip_path), "--dest", str(dest), "--session-mode", "auto")
    D = canonical_path(dest)
    assert done["status"] == "new" and done["changed"] is True and done["import_id"]
    assert done["verification"] == {"ok": True, "errors": []}
    assert done["resume_command"] == f"Set-Location -LiteralPath '{D}'; claude --resume {SID}"
    assert (done["resume_folder"], done["resume_sid"]) == (str(D), SID)  # R43: raw fields beside the command
    assert (D / "a.py").read_bytes() == b"print('a')\n"
    transcript = folder_of(b, D) / f"{SID}.jsonl"
    assert transcript.is_file()

    again = st(b, work, "import", "--zip", str(zip_path), "--dest", str(dest))
    assert again["status"] == "identical" and again["changed"] is False and again["import_id"] is None
    assert (again["resume_folder"], again["resume_sid"]) == (str(D), SID)

    undone = st(b, work, "undo", "--import", done["import_id"])
    assert undone["complete"] is True and undone["import_id"] == done["import_id"]
    assert not (D / "a.py").exists() and not transcript.exists()

    twice = st(b, work, "undo", "--import", done["import_id"], ok=False)
    assert twice["error"].startswith("UndoError: ") and twice["details"]["reason"] == "already-undone"


def test_cli_apply_incoming_subprocess(machine, tmp_path):
    a, b = machine("a"), machine("b")
    work = tmp_path / "cwd"
    work.mkdir()
    launch = project(tmp_path)
    make_session(a, launch, SID)
    zip_path = export_zip(a, tmp_path)
    dest = tmp_path / "b" / "work" / "proj"
    write(dest / "a.py", "print('changed on b')\n")

    done = st(b, work, "import", "--zip", str(zip_path), "--dest", str(dest), "--label", "Alice")
    D = canonical_path(dest)
    assert done["incoming_files"] == ["a.py"] and (D / "a.py.incoming").is_file()

    applied = st(b, work, "apply-incoming", "--import", done["import_id"], "--files", "a.py")
    assert applied["applied"] == ["a.py"] and applied["failed"] == []
    assert (D / "a.py").read_bytes() == b"print('a')\n"


def test_cli_round_trip_options_subprocess(machine, tmp_path):
    """--cut, --session-only, --no-node-modules, --no-git, --skip-unreadable and --include-external parse and
    reach the engine (the engine's own tests cover what each one does)."""
    a = machine("a")
    work = tmp_path / "cwd"
    work.mkdir()
    launch = project(tmp_path)
    make_session(a, launch, SID, two_turn_records(launch))
    ext = write(tmp_path / "a" / "outside" / "ref.txt", "reference")

    out = st(a, work, "export", "--session", SID, "--out", str(tmp_path / "o.zip"), "--cut", "last-prompt",
             "--no-node-modules", "--no-git", "--skip-unreadable", "--include-external", str(ext))
    assert out["cut_mode"] == "last-prompt" and out["cut_after_uuid"] == "u-4" and out["export_note"]
    assert len(out["relocations"]) == 1

    only = st(a, work, "export", "--session", SID, "--out", str(tmp_path / "s.zip"), "--session-only")
    assert st(a, work, "inspect", "--zip", only["zip"])["project_included"] is False


# --------------------------------------------------------------------------- errors


def test_cli_error_json(machine, tmp_path):
    a = machine("a")
    work = tmp_path / "cwd"
    work.mkdir()
    junk = write(tmp_path / "junk.zip", "not a zip")

    r = st(a, work, "inspect", "--zip", str(junk), ok=False)
    assert r["error"].startswith("UnsafeZipError: ") and r["details"] is None
    assert set(r) == {"ok", "error", "details"}

    r = st(a, work, "inspect", "--zip", str(tmp_path / "missing.zip"), ok=False)
    assert r["error"].startswith("FileNotFoundError: ") and "missing.zip" in r["error"]
    assert "\\\\?\\" not in r["error"]

    r = st(a, work, "export", "--session", "no-such-session", ok=False)
    assert r["error"] == "ExportError: session not found" and r["details"] == ["no-such-session"]

    r = st(a, work, "undo", "--import", "20260101-000000-abcdef", ok=False)
    assert r["error"].startswith("UndoError: ") and r["details"]["reason"] == "not-found"

    r = st(a, work, "export", ok=False)  # no --session and no CLAUDE_CODE_SESSION_ID
    assert r["error"].startswith("UsageError: ") and "CLAUDE_CODE_SESSION_ID" in r["error"]

    # I6: --out on a drive that is not there, in plain words (it was a raw FileNotFoundError).
    launch = project(tmp_path)
    make_session(a, launch, SID)
    drive = next((f"{c}:" for c in "QRSTUVWXYZ" if not os.path.exists(f"{c}:\\")), None)
    if drive is not None:
        r = st(a, work, "export", "--session", SID, "--out", f"{drive}\\handoff\\s.zip", ok=False)
        assert r["error"] == "ExportError: cannot write the zip"
        assert r["details"] == [f"the drive {drive} is not there (removed, or never connected)"]


def test_cli_usage_errors_are_json(machine, tmp_path):
    """argparse would print usage to stderr and exit 2; the CLI answers in JSON and exits 1."""
    a = machine("a")
    work = tmp_path / "cwd"
    work.mkdir()
    for args in (["inspect"], ["frobnicate"], ["plan", "--zip", "x.zip", "--dest", "d", "--session-mode", "bogus"],
                 ["import", "--zip", "x.zip"], ["inspect", "--zip", "x.zip", "--bogus"],
                 ["export", "--session", "s", "--cut", "sideways"]):
        r = st(a, work, *args, ok=False)
        assert r["error"].startswith("UsageError: "), r
        assert "usage" in r["details"]
    proc = run_st([], work, a)  # no command at all
    assert proc.stderr == "" and proc.returncode == 1
    assert json.loads(proc.stdout)["error"].startswith("UsageError: ")


def test_cli_help_is_one_json_object(tmp_path):
    for args in (["--help"], ["export", "--help"]):
        proc = run_st(args, tmp_path)
        assert proc.stderr == "" and proc.returncode == 0
        out = json.loads(proc.stdout)
        assert out["ok"] is True and "usage" in out["help"]


def test_cli_debug_traceback_goes_to_stderr_only(machine, tmp_path):
    a = machine("a")
    junk = write(tmp_path / "junk.zip", "not a zip")
    proc = run_st(["inspect", "--zip", str(junk), "--debug", *machine_flags(a)], tmp_path, a)
    assert proc.returncode == 1
    assert json.loads(proc.stdout)["error"].startswith("UnsafeZipError: ")
    assert "Traceback" in proc.stderr and "UnsafeZipError" in proc.stderr


def test_cli_stdout_is_utf8_without_escapes(tmp_path):
    missing = tmp_path / f"{OMEGA}-missing.zip"
    raw = subprocess.run([sys.executable, "-I", str(ST), "inspect", "--zip", str(missing)], cwd=tmp_path,
                         env=child_env(), capture_output=True)
    assert raw.stderr == b"" and raw.returncode == 1
    assert OMEGA.encode("utf-8") in raw.stdout  # real UTF-8, not \u03a9
    assert json.loads(raw.stdout.decode("utf-8"))["error"].endswith(f"{OMEGA}-missing.zip")


def test_main_never_prints_a_traceback_to_stdout(monkeypatch, capsys):
    def boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(cli, "validate_zip", boom)
    code, out = run_main(capsys, "inspect", "--zip", __file__)
    assert code == 1 and out == {"ok": False, "error": "RuntimeError: boom", "details": None}


def test_main_survives_values_json_cannot_hold(monkeypatch, capsys, tmp_path):
    """A Path (or any object) in a result becomes a string; a failure to serialise is an error JSON."""
    monkeypatch.setattr(cli, "list_sessions", lambda claude_dir, project_root: [{"p": Path("C:/x"), "s": {1, 2}}])
    code, out = run_main(capsys, "sessions", "--project", str(tmp_path))
    assert code == 0 and out["sessions"] == [{"p": str(Path("C:/x")), "s": [1, 2]}]

    class Odd:
        def __repr__(self):
            raise ValueError("no repr")

        __str__ = __repr__

    monkeypatch.setattr(cli, "list_sessions", lambda claude_dir, project_root: [Odd()])
    code, out = run_main(capsys, "sessions", "--project", str(tmp_path))
    assert code == 1 and out["ok"] is False and out["error"].startswith("ValueError: ")


# --------------------------------------------------------------------------- how flags reach the engine


def test_env_flags_precedence(monkeypatch, tmp_path):
    """Flag > environment variable > default (spec 6.2)."""
    real = tmp_path / "real"
    monkeypatch.setenv("USERPROFILE", str(real))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))

    def env_for(*flags: str) -> Env:
        return cli.build_env(cli.build_parser().parse_args(["sessions", "--project", "x", *flags]))

    assert env_for() == default_env()
    assert env_for().claude_dir == real / ".claude"

    h, c, s = tmp_path / "h", tmp_path / "c", tmp_path / "s"
    only_home = env_for("--home", str(h))
    assert only_home.home == h and only_home.claude_dir == h / ".claude"
    assert only_home.staging_root == default_env().staging_root

    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(c))
    assert env_for().claude_dir == c
    assert env_for("--home", str(h)).claude_dir == c  # the variable beats the home-derived default
    assert env_for("--home", str(h), "--claude-dir", str(tmp_path / "d")).claude_dir == tmp_path / "d"
    assert env_for("--staging-root", str(s)).staging_root == s


def test_export_flags_reach_engine(monkeypatch, capsys, tmp_path):
    seen: list = []
    monkeypatch.setattr(cli, "run_export", lambda env, opts: seen.append((env, opts)) or {"zip": "z"})
    monkeypatch.setattr(cli, "export_dry_run", lambda env, opts: seen.append((env, opts, "dry")) or {"out": "o"})
    ext1, ext2 = tmp_path / "e1", tmp_path / "e2"
    m = Env(tmp_path / "c", tmp_path / "h", tmp_path / "s", "u", "pc")

    code, out = run_main(capsys, "export", "--session", SID, "--out", str(tmp_path / "x.zip"),
                         "--include-external", str(ext1), "--include-external", str(ext2), "--session-only",
                         "--no-node-modules", "--no-git", "--skip-unreadable", "--cut", "end", *machine_flags(m))
    assert (code, out) == (0, {"ok": True, "zip": "z"})
    env, opts = seen[0]
    assert (env.claude_dir, env.home, env.staging_root) == (m.claude_dir, m.home, m.staging_root)
    assert opts == ExportOptions(session_id=SID, out=tmp_path / "x.zip", include_external=[ext1, ext2],
                                 session_only=True, no_node_modules=True, no_git=True, skip_unreadable=True,
                                 cut="end")

    code, out = run_main(capsys, "export", "--session", SID, "--dry-run", *machine_flags(m))
    assert (code, out) == (0, {"ok": True, "out": "o"})
    assert seen[1][1] == ExportOptions(session_id=SID) and seen[1][2] == "dry"


def test_export_session_defaults_to_the_running_session(monkeypatch, capsys, tmp_path):
    seen: list = []
    monkeypatch.setattr(cli, "run_export", lambda env, opts: seen.append(opts) or {})
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", SID)
    assert run_main(capsys, "export", *machine_flags(machine_env(tmp_path)))[0] == 0
    assert seen[0].session_id == SID and seen[0].cut == "auto"


def machine_env(tmp_path: Path) -> Env:
    return Env(tmp_path / "c", tmp_path / "h", tmp_path / "s", "u", "pc")


def test_plan_and_import_flags_reach_engine(monkeypatch, capsys, tmp_path):
    calls: dict = {}
    monkeypatch.setattr(cli, "build_plan", lambda env, z, d, **kw: calls.setdefault("plan", (z, d, kw)) and "P")
    monkeypatch.setattr(cli, "plan_to_dict", lambda plan: {"plan": plan})
    monkeypatch.setattr(cli, "run_import", lambda env, z, d, **kw: calls.setdefault("import", (z, d, kw)) and {})
    flags = machine_flags(machine_env(tmp_path))
    z = tmp_path / "x.zip"
    z.write_bytes(b"")

    code, out = run_main(capsys, "plan", "--zip", str(z), "--dest", str(tmp_path / "d"),
                         "--session-mode", "copy", "--label", "Bob", *flags)
    assert (code, out) == (0, {"ok": True, "plan": "P"})
    assert calls["plan"] == (z, tmp_path / "d", {"session_mode": "copy", "label": "Bob"})

    code, out = run_main(capsys, "import", "--zip", str(z), "--dest", str(tmp_path / "d"), *flags)
    assert code == 0
    assert calls["import"] == (z, tmp_path / "d", {"session_mode": "auto", "move_existing": False, "label": None})
    calls.clear()
    run_main(capsys, "import", "--zip", str(z), "--dest", str(tmp_path / "d"), "--session-mode", "replace",
             "--move-existing", "--label", "Bob", *flags)
    assert calls["import"][2] == {"session_mode": "replace", "move_existing": True, "label": "Bob"}


def test_sessions_resolves_a_relative_project(monkeypatch, capsys, machine, tmp_path):
    a = machine("a")
    launch = project(tmp_path)
    make_session(a, launch, SID)
    monkeypatch.chdir(launch)
    code, out = run_main(capsys, "sessions", "--project", ".", *machine_flags(a))
    assert code == 0 and [s["sid"] for s in out["sessions"]] == [SID]
    code, out = run_main(capsys, "sessions", "--project", str(tmp_path / "nowhere"), *machine_flags(a))
    assert (code, out["sessions"]) == (0, [])


def test_inspect_summary_and_full(machine, capsys, tmp_path):
    a = machine("a")
    launch = init_repo(project(tmp_path))
    side_data(a, launch)
    make_session(a, launch, SID, full_records(a, launch))
    z = export_zip(a, tmp_path)
    with zipfile.ZipFile(z) as zf:
        manifest = json.loads(zf.read("manifest.json"))

    code, out = run_main(capsys, "inspect", "--zip", str(z))
    assert code == 0 and out["ok"] is True
    assert out["zip"] == str(z) and out["zip_bytes"] == z.stat().st_size
    assert out["files"] == len(manifest["files"]) and out["bytes"] == sum(f["size"] for f in manifest["files"])
    assert out["relocations"] == len(manifest["relocations"]) and out["excluded"] == len(manifest["excluded"])
    assert (out["sid"], out["title"], out["project"], out["launch_folder"]) == (
        SID, "My session", "myproj", str(launch))
    assert out["created_at"] == manifest["created_at"] and out["warnings"] == manifest["warnings"]
    assert out["mcp_servers_used"] == manifest["mcp_servers_used"] and out["project_included"] is True
    assert out["tool_version"] == __version__
    [repo] = out["git"]["repos"]
    assert repo == {"rel": ".", "kind": "dir", "head_branch": "main", "origin": None, "dirty": False,
                    "included": True}
    assert out["git"]["enclosing"] == manifest["git"]["enclosing"]
    assert "manifest" not in out and "files" in out and not isinstance(out["files"], list)

    code, full = run_main(capsys, "inspect", "--zip", str(z), "--full")
    assert code == 0 and full["manifest"] == manifest
    assert {k: v for k, v in full.items() if k != "manifest"} == out


def test_inspect_neutralises_text_that_reaches_commands(machine, capsys, tmp_path):
    """R36: the launch folder's name and the session id are checked where inspect first reads them."""
    a = machine("a")
    launch = project(tmp_path)
    hexsid = "aabbccdd-eeff-4a1b-8c2d-3e4f5a6b7c8d"
    make_session(a, launch, hexsid, full_records(a, launch, hexsid))
    z = export_zip(a, tmp_path, sid=hexsid)

    def inspect(name: str, **source) -> tuple[int, dict]:
        bad = with_manifest(z, tmp_path / "zips" / name, lambda m: m["source"].update(source))
        return run_main(capsys, "inspect", "--zip", str(bad))

    code, out = inspect("plain.zip")
    assert code == 0 and out["sid"] == hexsid
    assert (out["project"], out["launch_name"], out["launch_name_unsafe"], out["launch_name_has_quotes"]) == (
        "myproj", "myproj", False, False)

    # Quote characters are allowed in a folder name, but flagged: the skill asks for a name instead of suggesting one.
    for name in ("O'Brien", "Mike\u2019s", "a\u2018b", "a\u201bb"):
        code, out = inspect("quotes.zip", launch_folder=f"C:\\work\\{name}")
        assert code == 0
        assert (out["launch_name"], out["launch_name_unsafe"], out["launch_name_has_quotes"]) == (name, False, True)
        assert out["project"] == name

    # An unusable name is not reported at all; the import does not depend on it.
    for launch_folder in ("C:\\work\\a<b", "C:\\work\\proj.", "C:\\work\\a\x1b[31mb", "C:\\work\\..", "D:\\",
                          "C:\\work\\x' ; Write-Output PWNED ; '\n"):
        code, out = inspect("unsafe.zip", launch_folder=launch_folder)
        assert code == 0, launch_folder
        assert (out["project"], out["launch_name"], out["launch_name_unsafe"]) == (None, None, True), launch_folder
        assert out["launch_name_has_quotes"] is False

    code, out = inspect("upper.zip", sid=hexsid.upper())
    assert code == 0 and out["sid"] == hexsid

    for value in ("abc; Write-Output PWNED", "$(x)", hexsid + "\n", "{" + hexsid + "}"):
        code, out = inspect("badsid.zip", sid=value)
        assert code == 1 and out["ok"] is False and "session id is not a UUID" in out["error"], value


# --------------------------------------------------------------------------- find


def test_find_zips_in_roots(tmp_path):
    usb = tmp_path / "usb"
    new = session_zip(usb / "new.zip", sid=uid(0xa), title="Newest", mtime=2_000_000_000)
    upper = session_zip(usb / "UPPER.ZIP", sid=uid(0xb), mtime=1_900_000_000)
    old = session_zip(usb / "sub" / "old.zip", sid=uid(0xc), title=None, launch="D:\\",
                      mtime=1_800_000_000)
    deeper = session_zip(usb / "sub" / "deeper" / "x.zip", sid=uid(0xd), mtime=2_100_000_000)  # two levels down
    with zipfile.ZipFile(write(usb / "plain.zip", ""), "w") as zf:
        zf.writestr("hello.txt", "no manifest")
    write(usb / "junk.zip", "not a zip")
    with zipfile.ZipFile(usb / "other-format.zip", "w") as zf:
        zf.writestr("manifest.json", json.dumps({"format": "something-else", "format_version": 1}))
    with zipfile.ZipFile(usb / "future.zip", "w") as zf:
        zf.writestr("manifest.json", json.dumps({"format": FORMAT, "format_version": FORMAT_VERSION + 1}))
    write(usb / "notes.txt", "x")
    (usb / "folder.zip").mkdir()  # a folder named like a zip

    other = session_zip(tmp_path / "other" / "o.zip", sid=uid(0xe), mtime=1_950_000_000)
    found = find_zips(Env(tmp_path / "c", tmp_path / "h", tmp_path / "s", "u", "pc"),
                      roots=[usb, tmp_path / "no-such-drive", write(tmp_path / "a-file.txt"), other.parent])

    assert [z["sid"] for z in found] == [uid(0xa), uid(0xe), uid(0xb), uid(0xc)]  # newest first; deeper is not seen
    assert [Path(z["path"]) for z in found] == [new, other, upper, old]
    assert deeper.exists()
    first = found[0]
    assert set(first) == {"path", "bytes", "modified", "sid", "title", "project", "exporter", "created_at",
                          "launch_name", "launch_name_unsafe", "launch_name_has_quotes", "cloud_only"}
    assert not any(z["cloud_only"] for z in found)
    assert first["bytes"] == new.stat().st_size and first["title"] == "Newest"
    assert ISO_UTC.fullmatch(first["modified"]) and first["modified"] == "2033-05-18T03:33:20Z"
    assert first["project"] == "myproj" and first["created_at"] == "2026-12-10T10:00:00.000000Z"
    assert (first["launch_name"], first["launch_name_unsafe"], first["launch_name_has_quotes"]) == (
        "myproj", False, False)
    assert first["exporter"] == {"username": "alice", "computer": "ALICE-PC"}
    # A drive-root launch folder has no name to suggest as a folder: reported as unsafe, never as "D:\\".
    assert found[3]["title"] is None and found[3]["project"] is None and found[3]["launch_name"] is None
    assert found[3]["launch_name_unsafe"] is True
    assert not any(z["path"].startswith("\\\\?\\") for z in found)


def test_find_reports_launch_name_safety_and_neutralises_the_session_id(tmp_path):
    usb = tmp_path / "usb"
    cases = {  # launch folder -> (launch_name, launch_name_unsafe, launch_name_has_quotes)
        "C:\\work\\myproj": ("myproj", False, False),
        "C:\\work\\My Proj \u00e9": ("My Proj \u00e9", False, False),
        "C:\\work\\O'Brien": ("O'Brien", False, True),
        "C:\\work\\Mike\u2019s": ("Mike\u2019s", False, True),
        "C:\\work\\a|b": (None, True, False),
        "C:\\work\\a\x07b": (None, True, False),
        "C:\\work\\a\x7fb": (None, True, False),
        "C:\\work\\proj ": (None, True, False),
        "D:\\": (None, True, False),
    }
    for i, launch in enumerate(cases, 1):
        session_zip(usb / f"z{i}.zip", sid=uid(i), launch=launch)
    odd = {"abc; Write-Output PWNED": None, "": None, 5: None, uid(0xab).upper(): uid(0xab)}
    for i, sid in enumerate(odd, 100):
        session_zip(usb / f"z{i}.zip", sid=sid)

    rows = find_zips(Env(tmp_path / "c", tmp_path / "h", tmp_path / "s", "u", "pc"), roots=[usb])

    by_name = {Path(r["path"]).name: r for r in rows}
    for i, (launch, (name, unsafe, quotes)) in enumerate(cases.items(), 1):
        row = by_name[f"z{i}.zip"]
        assert row["sid"] == uid(i)
        assert (row["launch_name"], row["launch_name_unsafe"], row["launch_name_has_quotes"]) == (
            name, unsafe, quotes), launch
        assert row["project"] == name  # the older key, with the same safe value
    # A session id that is not a UUID is not reported; an upper-case one comes out lower-case.
    assert [by_name[f"z{i}.zip"]["sid"] for i in range(100, 104)] == list(odd.values())


def test_find_lists_cloud_only_zips_without_opening_them(tmp_path, cloud_only):
    """I7: reading a zip that is only in the cloud (OneDrive) downloads it. find takes the attributes from the
    folder listing, never opens such a zip, and lists it with cloud_only true and no manifest summary."""
    usb = tmp_path / "usb"
    local = session_zip(usb / "local.zip", sid=uid(0x1), mtime=1_800_000_000)
    cloud = session_zip(usb / "cloud.zip", sid=uid(0x2), mtime=1_900_000_000)
    other = write(usb / "sub" / "photos.zip", "not even a zip")  # not known to be a session zip either
    os.utime(other, (1_700_000_000, 1_700_000_000))
    spy = cloud_only(cloud, other)

    rows = find_zips(Env(tmp_path / "c", tmp_path / "h", tmp_path / "s", "u", "pc"), roots=[usb])

    assert spy.opened == []
    assert [Path(r["path"]).name for r in rows] == ["cloud.zip", "local.zip", "photos.zip"]  # newest first
    assert rows[0] == {"path": str(cloud), "bytes": cloud.stat().st_size, "modified": "2030-03-17T17:46:40Z",
                       "cloud_only": True}
    assert rows[2] == {"path": str(other), "bytes": len("not even a zip"), "modified": "2023-11-14T22:13:20Z",
                       "cloud_only": True}
    assert rows[1]["cloud_only"] is False and rows[1]["sid"] == uid(0x1) and Path(rows[1]["path"]) == local


def test_find_zips_default_roots_and_dedupe(machine, monkeypatch, tmp_path):
    env = machine("a")
    usb = tmp_path / "usb"
    monkeypatch.setattr(findzips, "removable_roots", lambda: [usb])
    a = session_zip(usb / "a.zip", sid=uid(0xa1), mtime=1_700_000_003)
    b = session_zip(env.home / "Downloads" / "b.zip", sid=uid(0xb2), mtime=1_700_000_002)
    c = session_zip(env.home / "Desktop" / "folder" / "c.zip", sid=uid(0xc3), mtime=1_700_000_001)
    session_zip(env.home / "Documents" / "d.zip", sid=uid(0xd4))  # not a default root

    assert [Path(z["path"]) for z in find_zips(env)] == [a, b, c]
    assert [z["sid"] for z in find_zips(env, roots=[usb, usb, usb / "."])] == [uid(0xa1)]  # the same file once
    assert find_zips(env, roots=[]) == []  # an explicit empty list is not "use the defaults"


def test_find_zips_nothing_found(machine, monkeypatch):
    monkeypatch.setattr(findzips, "removable_roots", lambda: [])
    assert find_zips(machine("a")) == []


def test_removable_roots_uses_drive_types(monkeypatch):
    class Kernel32:
        def GetLogicalDrives(self):
            return 0b1101  # A:, C:, D:

        def GetDriveTypeW(self, root):
            return {"A:\\": 2, "C:\\": 3, "D:\\": 2}[root]

    monkeypatch.setattr(findzips, "_k32", lambda: Kernel32())
    assert removable_roots() == [Path("A:\\"), Path("D:\\")]


def test_removable_roots_real_machine():
    roots = removable_roots()  # whatever is plugged in; only the shape is checked
    assert isinstance(roots, list)
    assert all(isinstance(r, Path) and re.fullmatch(r"[A-Z]:\\", str(r)) for r in roots)


def test_cli_find_uses_default_roots(machine, monkeypatch, capsys, tmp_path):
    env = machine("a")
    monkeypatch.setattr(findzips, "removable_roots", lambda: [])
    z = session_zip(env.home / "Downloads" / "s.zip", sid=uid(0xd6))
    code, out = run_main(capsys, "find", *machine_flags(env))
    assert code == 0 and [Path(x["path"]) for x in out["zips"]] == [z]
    code, out = run_main(capsys, "find", "--root", str(tmp_path / "empty"), *machine_flags(env))
    assert (code, out) == (0, {"ok": True, "zips": []})


def test_find_zips_default_roots_are_the_known_folders(machine, monkeypatch, tmp_path):
    """R32: Downloads and the Desktop are where Windows says (OneDrive moves them), not under the profile."""
    env = machine("a")
    desktop = tmp_path / "OneDrive - Bastionpoint Technology LLC" / "Desktop"
    downloads = tmp_path / "elsewhere" / "Downloads"
    asked = []

    def where(name, home):
        asked.append((name, home))
        return {"Desktop": desktop, "Downloads": downloads}[name]

    monkeypatch.setattr(findzips, "removable_roots", lambda: [])
    monkeypatch.setattr(findzips, "known_folder", where)
    on_desktop = session_zip(desktop / "d.zip", sid=uid(0xd5), mtime=1_700_000_002)
    in_downloads = session_zip(downloads / "dl.zip", sid=uid(0xd6), mtime=1_700_000_001)
    session_zip(env.home / "Desktop" / "old.zip", sid=uid(0xc))  # the profile's own folder is no longer a root

    assert [Path(z["path"]) for z in find_zips(env)] == [on_desktop, in_downloads]
    assert sorted(asked) == [("Desktop", env.home), ("Downloads", env.home)]


# --------------------------------------------------------------------------- plan agrees with import (R26)


def test_cli_plan_agrees_with_import_about_an_earlier_copy(machine, tmp_path):
    """After a diverged zip was imported as a copy, `plan` says what `import` will say: identical."""
    a, launch, z2, _ = diverged(machine, tmp_path)
    work = tmp_path / "cwd"
    work.mkdir()

    before = st(a, work, "plan", "--zip", str(z2), "--dest", str(launch))
    assert (before["session"]["status"], before["session"]["action"]) == ("diverged", "copy")
    assert before["session"]["new_sid"] and not any(w.startswith("already-imported-as:") for w in before["warnings"])

    first = st(a, work, "import", "--zip", str(z2), "--dest", str(launch))
    copy_sid = first["sid"]
    assert first["session_action"] == "copy" and copy_sid != SID

    planned = st(a, work, "plan", "--zip", str(z2), "--dest", str(launch))
    assert (planned["session"]["status"], planned["session"]["action"], planned["session"]["new_sid"]) == (
        "identical", "skip", None)
    assert f"already-imported-as:{copy_sid}" in planned["warnings"]
    assert planned["session"]["transcript"] == str(folder_of(a, launch) / f"{copy_sid}.jsonl")
    assert [x["transcript"] for x in planned["session"]["existing"]] == [planned["session"]["transcript"]]

    again = st(a, work, "import", "--zip", str(z2), "--dest", str(launch))
    assert (again["status"], again["session_action"], again["changed"], again["sid"]) == (
        planned["session"]["status"], planned["session"]["action"], False, copy_sid)
    assert f"already-imported-as:{copy_sid}" in again["warnings"]
