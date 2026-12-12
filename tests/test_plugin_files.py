"""Task 13: the plugin and marketplace manifests, the two skills, the Python preflight and the docs.

The skills are instructions for Claude, so what can be checked mechanically is checked here: every
engine call a SKILL.md names must exist in the real parser with those exact flags, and the
preflight script must find a Python 3.12+ under both PowerShell editions.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from session_transfer import __version__, cli

ROOT = Path(__file__).resolve().parents[1]
PLUGIN_JSON = ROOT / ".claude-plugin" / "plugin.json"
MARKETPLACE_JSON = ROOT / ".claude-plugin" / "marketplace.json"
SKILLS = {name: ROOT / "skills" / name / "SKILL.md" for name in ("session-export", "session-import")}
FIND_PYTHON = ROOT / "scripts" / "find-python.ps1"
README = ROOT / "README.md"
USER_GUIDE = ROOT / "docs" / "user-guide.md"
NEW_FILES = [PLUGIN_JSON, MARKETPLACE_JSON, *SKILLS.values(), FIND_PYTHON, README, USER_GUIDE]

# The engine commands each skill must call (a regex that finds nothing must not pass).
REQUIRED_COMMANDS = {
    "session-export": {"sessions", "export"},
    "session-import": {"find", "inspect", "plan", "import", "apply-incoming", "undo"},
}

SYSTEM32 = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32"
WINDOWS_POWERSHELL = SYSTEM32 / "WindowsPowerShell" / "v1.0" / "powershell.exe"

# An engine call in a skill: `& $py -I $st <command> <flags...>` on one line.
ENGINE_CALL = re.compile(r"&\s+\$py\s+-I\s+\$st\s+([A-Za-z][\w-]*)(.*)")
ANY_ST_WORD = re.compile(r"\$st\s+([A-Za-z][\w-]*)")
FLAG = re.compile(r"(?<![\w-])--[a-z][a-z-]*")
INLINE_CODE = re.compile(r"`([^`\n]+)`")


# --------------------------------------------------------------------------- helpers


def subparsers() -> dict[str, argparse.ArgumentParser]:
    parser = cli.build_parser()
    action = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
    return dict(action.choices)


def frontmatter(path: Path) -> dict[str, str]:
    """The `key: value` lines between the opening and closing `---` (single-line values only)."""
    text = path.read_text(encoding="utf-8").replace("\r\n", "\n")
    assert text.startswith("---\n"), f"{path} has no frontmatter"
    end = text.index("\n---\n", 4)
    out: dict[str, str] = {}
    for line in text[4:end].splitlines():
        key, sep, value = line.partition(":")
        assert sep and key.strip() and not key.startswith(" "), f"unexpected frontmatter line: {line!r}"
        out[key.strip()] = value.strip()
    return out


def engine_mentions(text: str) -> list[tuple[str, list[str], str, bool]]:
    """(command, flags, source text, is a full call) for every engine command a skill names:

    - each `& $py -I $st <command> ...` line (a full call);
    - each inline code span that starts with a parser command followed by a flag, as in
      `undo --import <id>` in prose (a mention).
    """
    known = subparsers()
    out = []
    for line in text.splitlines():
        for m in ENGINE_CALL.finditer(line):
            out.append((m.group(1), FLAG.findall(m.group(2)), line.strip(), True))
    for span in INLINE_CODE.findall(text):
        m = re.match(r"\s*([a-z][a-z-]*)\s+(--.*)", span)
        if m and m.group(1) in known:
            out.append((m.group(1), FLAG.findall(m.group(2)), span, False))
    return out


def run_find_python(shell: str | Path, env: dict[str, str] | None = None,
                    search_root: Path | None = None) -> tuple[dict, subprocess.CompletedProcess]:
    """Run the preflight the way the skills do; it must print exactly one ASCII JSON line.

    search_root replaces the standard install folders (Windows resets %ProgramFiles% in every new
    process, so a test cannot hide C:\\Program Files any other way)."""
    extra = ["-SearchRoot", str(search_root)] if search_root is not None else []
    proc = subprocess.run([str(shell), "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(FIND_PYTHON),
                           *extra], capture_output=True, env=env, timeout=180)
    stdout = proc.stdout.decode("ascii")  # non-ASCII would be mangled by a non-UTF-8 console
    lines = [line for line in stdout.splitlines() if line.strip()]
    assert len(lines) == 1, (stdout, proc.stderr.decode("utf-8", "replace"))
    data = json.loads(lines[0])
    assert isinstance(data, dict) and isinstance(data.get("found"), bool), data
    return data, proc


def shells() -> list:
    found = [pytest.param(WINDOWS_POWERSHELL, id="powershell")]
    pwsh = shutil.which("pwsh")
    found.append(pytest.param(pwsh, id="pwsh", marks=pytest.mark.skipif(pwsh is None, reason="pwsh not installed")))
    return found


def bare_env(path_dirs: list[Path]) -> dict[str, str]:
    """This environment with PATH reduced to path_dirs + System32 (no py, no python)."""
    env = {k: v for k, v in os.environ.items() if k.upper() != "PATH"}
    env["PATH"] = os.pathsep.join([*map(str, path_dirs), str(SYSTEM32)])
    return env


def empty_dir(tmp_path: Path) -> Path:
    d = tmp_path / "no-pythons-here"
    d.mkdir(exist_ok=True)
    return d


def fake_python(folder: Path, name: str, body: str) -> None:
    """A .cmd that stands in for python/py: it prints what a probe would see."""
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{name}.cmd").write_text(f"@echo off\r\n{body}\r\n", encoding="ascii")


def probe_line(path: str, version: str) -> str:
    return "echo " + json.dumps({"path": path, "version": version})


def version_tuple(text: str) -> tuple[int, ...]:
    return tuple(int(x) for x in text.split("."))


def installed_pythons(root: Path) -> list[Path]:
    """python.exe of every Python 3.12+ folder directly in root (Python312, Python313-32, ...)."""
    out = []
    try:
        entries = list(root.iterdir())
    except OSError:
        return out
    for d in entries:
        m = re.fullmatch(r"Python3(\d+)(?:-\w+)?", d.name, re.IGNORECASE)
        if m and int(m.group(1)) >= 12 and (d / "python.exe").is_file():
            out.append(d / "python.exe")
    return out


# --------------------------------------------------------------------------- manifests


def test_manifests_parse_and_names_match():
    plugin = json.loads(PLUGIN_JSON.read_text(encoding="utf-8"))
    market = json.loads(MARKETPLACE_JSON.read_text(encoding="utf-8"))

    assert plugin["name"] == "session-transfer"
    assert plugin["version"] == __version__
    assert plugin["author"]["name"] == "Mike Hollier"
    assert isinstance(plugin["description"], str) and plugin["description"].strip()

    assert market["name"] == plugin["name"]
    assert market["owner"]["name"] == "Mike Hollier"
    [entry] = market["plugins"]
    assert entry["name"] == plugin["name"]
    assert entry["source"] == "./"
    assert isinstance(entry["description"], str) and entry["description"].strip()


# --------------------------------------------------------------------------- skills


@pytest.mark.parametrize("name", sorted(SKILLS))
def test_skill_frontmatter(name):
    fm = frontmatter(SKILLS[name])
    assert fm.get("name") == name  # the folder name; invoked as /session-transfer:<name>
    description = fm.get("description", "")
    assert description and len(description) <= 1024
    # No YAML parser checks this file before Claude Code does: keep the plain scalar valid.
    assert ": " not in description and not description.startswith(("'", '"', "[", "{", ">", "|"))
    lowered = description.lower()
    if name == "session-export":
        for word in ("export", "hand off", "share", "coworker"):
            assert word in lowered, word
    else:
        for word in ("import", "zip", "restore", "coworker", "undo"):
            assert word in lowered, word


@pytest.mark.parametrize("name", sorted(SKILLS))
def test_skill_engine_calls_exist_in_the_parser(name):
    text = SKILLS[name].read_text(encoding="utf-8")
    known = subparsers()
    mentions = engine_mentions(text)

    # Every `$st <word>` is a full call with -I (never `python st.py` without isolation).
    full_calls = {m[2] for m in mentions if m[3]}
    for line in text.splitlines():
        if ANY_ST_WORD.search(line):
            assert line.strip() in full_calls, f"engine call not in the form `& $py -I $st <command>`: {line!r}"

    called = {cmd for cmd, _flags, _src, full in mentions if full}
    assert REQUIRED_COMMANDS[name] <= called, REQUIRED_COMMANDS[name] - called

    for cmd, flags, src, full in mentions:
        assert cmd in known, f"{cmd!r} is not an st.py command: {src}"
        options = known[cmd]._option_string_actions
        for flag in flags:
            assert flag in options, f"{cmd} has no {flag}: {src}"
        for flag, value in re.findall(r"(--session-mode|--cut)\s+([a-z][a-z-]*)", src):
            assert value in options[flag].choices, f"{flag} {value!r} is not a choice: {src}"
        if full:
            for action in known[cmd]._actions:
                if action.required and action.option_strings:
                    assert any(o in flags for o in action.option_strings), f"{cmd} needs {action.option_strings}: {src}"


@pytest.mark.parametrize("name", sorted(SKILLS))
def test_skill_names_the_engine_and_preflight_relative_to_skill_dir(name):
    text = SKILLS[name].read_text(encoding="utf-8")
    skill_dir = SKILLS[name].parent
    for rel in (r"\..\..\scripts\st.py", r"\..\..\scripts\find-python.ps1"):
        assert "<SKILL_DIR>" + rel in text, rel
        assert (skill_dir / rel.lstrip("\\")).resolve().is_file(), rel
    assert "AskUserQuestion" in text
    assert "primary working directory" in text.lower()


def test_import_skill_offers_the_resume_window():
    text = SKILLS["session-import"].read_text(encoding="utf-8")
    assert "claude --resume" in text
    assert "Start-Process powershell" in text
    assert "Set-Location -LiteralPath" in text
    # R35: the new-window command quotes the session id and builds the folder from resume_folder.
    assert "claude --resume ''' + $sid + ''''" in text
    assert "claude --resume ' + $sid" not in text
    assert "resume_folder" in text and "resume_sid" in text


QUOTE_RULE_REPLACE = """-replace "(['‘-‛])", '$1$1'"""


@pytest.mark.parametrize("name", sorted(SKILLS))
def test_skill_states_the_full_quoting_rule(name):
    """R35: inside single quotes PowerShell reads ' and U+2018-U+201B as quote marks; all five are doubled."""
    text = SKILLS[name].read_text(encoding="utf-8")
    for code in ("U+2018", "U+2019", "U+201A", "U+201B"):
        assert code in text, code
    for ch in ("‘", "’", "‚", "‛"):
        assert ch in text, hex(ord(ch))
    assert QUOTE_RULE_REPLACE in text
    assert "[guid]::TryParse(" in text  # R35: a session id is checked before any command uses it


@pytest.mark.parametrize("name", sorted(SKILLS))
def test_skill_drops_the_raw_resume_command_and_the_old_cut_advice(name):
    """R35/R43: the resume line is built from resume_folder and resume_sid, never shown or parsed from
    resume_command. R33/R37-R42: the export cut no longer moves, so there is no "Start over" offer."""
    text = SKILLS[name].read_text(encoding="utf-8")
    assert "resume_command" not in text
    assert "Start over" not in text
    assert "Completion notices move the cut" not in text


@pytest.mark.parametrize("name", sorted(SKILLS))
def test_skill_session_id_check_is_case_sensitive_and_anchored(name):
    """Final review: -match ignores case and $ lets a trailing newline through; the check uses -cmatch and \\z."""
    text = SKILLS[name].read_text(encoding="utf-8")
    assert "-cmatch '^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}\\z'" in text
    assert "-match '^[0-9a-f]" not in text and "{12}$'" not in text


def test_export_skill_shows_the_cut_and_handles_time_and_onedrive():
    """R52 visibility, I1 (invoke the skill again for a retry), I2 (time by file count), I7 and the minors."""
    text = SKILLS["session-export"].read_text(encoding="utf-8")
    for field in ("kept_lines", "total_lines", "last_kept_prompt_time", "human_prompts_after_cut"):
        assert field in text, field
    assert "later prompts are not included" in text
    assert "invoke it again with the Skill tool" in text  # I1
    assert "30 files a second" in text and "node_modules_files" in text and "npm ci" in text  # I2
    assert "run_in_background: true" in text
    assert "cloud_only" in text and "OneDrive uploads a zip saved here" in text  # I7, OneDrive Desktop
    assert "`missing` ones" in text  # "Nothing proposed" leaves out missing items
    assert "start a new conversation in the project folder, then import" in text  # I3


def test_import_skill_covers_the_final_review_items():
    text = SKILLS["session-import"].read_text(encoding="utf-8")
    assert "tail_records" in text and "ignored when comparing" in text  # R52
    assert "CLAUDE_CODE_SESSION_ID" in text and "Start a new conversation in the project folder" in text  # I3
    assert "start Claude Code in another folder" not in text
    assert "cloud_only" in text and "not downloaded yet" in text  # I7
    assert "--root 'E:\\'" not in text  # the OneDrive Desktop workaround is gone: find skips cloud-only files
    assert "30 files a second" in text and "If the import was stopped" in text  # I2
    for code in ("low-disk-space", "todo-other-session:", "launch-folder-unsafe", "launch-folder-unverified",
                 "home-or-drive-root", "enclosing-repo-unpushed:", "paste-cache-missing:", "unreadable-skipped:"):
        assert f"`{code}" in text, code
    assert "ask me to undo it" in text  # undo is something to ask for, not an engine command to type
    assert "To reverse this import: `undo" not in text


# --------------------------------------------------------------------------- preflight


def test_find_python_is_ascii():
    """Windows PowerShell 5.1 reads a script without a BOM in the ANSI code page."""
    FIND_PYTHON.read_bytes().decode("ascii")


@pytest.mark.parametrize("shell", shells())
def test_find_python_finds_python_on_this_machine(shell):
    data, proc = run_find_python(shell)
    assert data["found"] is True, data
    assert proc.returncode == 0
    assert Path(data["path"]).is_file()
    assert "\\windowsapps\\" not in data["path"].lower()
    assert version_tuple(data["version"]) >= (3, 12)


def test_find_python_skips_old_stub_and_store_candidates(tmp_path):
    """py -3 reports 3.11, the first python is a Store-like stub that exits 9009, the next python
    sits in a WindowsApps folder: all are passed over for the following python on PATH."""
    me, version = sys.executable, "%d.%d.%d" % sys.version_info[:3]
    old, store, good = tmp_path / "old", tmp_path / "WindowsApps", tmp_path / "good"
    fake_python(old, "py", probe_line(r"C:\old\python.exe", "3.11.9"))
    fake_python(old, "python", "echo Python was not found; run without arguments to install from the Store.\r\n"
                                "exit /b 9009")
    fake_python(store, "python", probe_line(me, version))
    fake_python(good, "python", probe_line(me, version))

    data, proc = run_find_python(WINDOWS_POWERSHELL, bare_env([old, store, good]), empty_dir(tmp_path))
    assert data["found"] is True, data
    assert os.path.normcase(data["path"]) == os.path.normcase(me)
    assert data["version"] == version


@pytest.mark.parametrize("shell", shells())
def test_find_python_reports_none_found(shell, tmp_path):
    old = tmp_path / "old"
    fake_python(old, "python", probe_line(r"C:\old\python.exe", "3.9.13"))
    data, proc = run_find_python(shell, bare_env([old]), empty_dir(tmp_path))
    assert data["found"] is False, data
    assert proc.returncode == 1
    assert "3.12" in data["reason"] and "3.9.13" in data["reason"]


PER_USER = Path(os.environ["LOCALAPPDATA"]) / "Programs" / "Python"
ALL_USERS = Path(os.environ["ProgramFiles"])


@pytest.mark.parametrize("root", [PER_USER, ALL_USERS], ids=["per-user", "all-users"])
def test_find_python_looks_in_an_install_folder(root):
    """A Python winget just installed is not on this shell's PATH: the preflight looks in the
    install folders itself."""
    if not installed_pythons(root):
        pytest.skip(f"no Python 3.12+ under {root}")
    data, _ = run_find_python(WINDOWS_POWERSHELL, bare_env([]), root)
    assert data["found"] is True, data
    assert Path(data["path"]).resolve().is_relative_to(root.resolve())


def test_find_python_default_install_folders_newest_first():
    """Without -SearchRoot and with nothing on PATH, both standard folders are searched and the
    newest qualifying Python wins."""
    installed = installed_pythons(PER_USER) + installed_pythons(ALL_USERS)
    if not installed:
        pytest.skip("no Python 3.12+ in the standard install folders")
    data, _ = run_find_python(WINDOWS_POWERSHELL, bare_env([]))
    assert data["found"] is True, data
    versions = {os.path.normcase(str(p)): subprocess.run(
        [str(p), "-I", "-c", "import sys;print('%d.%d.%d'%sys.version_info[:3])"],
        capture_output=True, text=True).stdout.strip() for p in installed}
    assert os.path.normcase(data["path"]) in versions
    assert version_tuple(data["version"]) == max(version_tuple(v) for v in versions.values())


# --------------------------------------------------------------------------- docs and spelling


def test_readme_covers_install_prerequisites_and_limits():
    text = README.read_text(encoding="utf-8")
    assert "/plugin marketplace add mhollier117/claude-session-transfer" in text
    assert "/plugin install session-transfer@session-transfer" in text
    assert "3.12" in text
    for topic in ("4 GB", "240", "Windows"):
        assert topic in text, topic


def test_user_guide_walks_through_both_commands():
    text = USER_GUIDE.read_text(encoding="utf-8")
    for command in ("/session-transfer:session-export", "/session-transfer:session-import"):
        assert command in text
    assert "undo" in text.lower()


@pytest.mark.parametrize("path", NEW_FILES, ids=lambda p: p.name)
def test_company_name_spelling(path):
    text = path.read_text(encoding="utf-8")
    for wrong in ("BastionPoint", "Bastion Point", "Bastion point"):
        assert wrong not in text
