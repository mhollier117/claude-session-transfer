"""Ruling R36: text taken from an untrusted zip is checked or neutralised where it first enters."""

from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from session_transfer.safetext import (
    canonical_sid,
    has_quote_chars,
    is_safe_folder_name,
    is_safe_local_folder,
    is_safe_local_path,
    launch_name_info,
    resume_command,
)

SID = "11111111-2222-3333-4444-555555555555"
HEX = "aabbccdd-eeff-4a1b-8c2d-3e4f5a6b7c8d"


# --------------------------------------------------------------------------- session id


def test_canonical_sid_accepts_uuids_and_lowercases_them():
    assert canonical_sid(SID) == SID
    assert canonical_sid(HEX.upper()) == HEX
    assert canonical_sid("AbCdEf01-2345-6789-aBcD-eF0123456789") == "abcdef01-2345-6789-abcd-ef0123456789"


@pytest.mark.parametrize("bad", [
    "abc; Write-Output PWNED",
    "$(Write-Output PWNED)",
    "",
    SID + "\n",  # "$" in a regex would let this through
    "\n" + SID,
    " " + SID,
    SID + " ",
    "{" + SID + "}",
    "urn:uuid:" + SID,
    SID.replace("-", ""),
    SID[:-1] + "g",
    SID[:-1],
    SID + "0",
    SID.replace("1", "\uff11"),  # full-width digits
    "x/" + SID,
    5,
    None,
    SID.encode("ascii"),
])
def test_canonical_sid_refuses_everything_else(bad):
    assert canonical_sid(bad) is None


# --------------------------------------------------------------------------- folder names


@pytest.mark.parametrize("name", ["myproj", "My Proj \u00e9", "a b", " lead", "dots.in.name", "x'y", "x\u2019y",
                                  "OneDrive - Bastionpoint Technology LLC", "a(1)", "a&b", "a$b", "a`b", "a;b",
                                  "a[b]", "a{b}", "a,b", "a=b", "a%b", "a!b", "a#b", "a@b", "a^b", "a+b", "a~b"])
def test_safe_folder_names(name):
    assert is_safe_folder_name(name) is True


@pytest.mark.parametrize("name", [
    "", ".", "..",
    "a\x00b", "a\x01b", "a\x09b", "a\x0ab", "a\x0db", "a\x1fb", "\x7f", "a\x7fb",
    "a<b", "a>b", "a:b", 'a"b', "a/b", "a\\b", "a|b", "a?b", "a*b",
    "proj ", "proj.", "proj. ", "proj  ",
])
def test_unsafe_folder_names(name):
    assert is_safe_folder_name(name) is False


@pytest.mark.parametrize("name", ["O'Brien", "Mike\u2018s", "Mike\u2019s", "a\u201ab", "a\u201bb", "'", "\u2019"])
def test_quote_characters_are_found(name):
    assert has_quote_chars(name) is True
    assert is_safe_folder_name(name) is True  # allowed: Office users make such names


@pytest.mark.parametrize("name", ["myproj", 'say "hi"', "a\u201cb", "a\u201db", "a\u2032b", "a`b"])
def test_other_characters_are_not_quote_characters(name):
    assert has_quote_chars(name) is False


def test_launch_name_info_plain_names():
    assert launch_name_info("C:\\work\\myproj") == ("myproj", False, False)
    assert launch_name_info("C:\\work\\myproj\\") == ("myproj", False, False)
    assert launch_name_info("C:/work/myproj/") == ("myproj", False, False)
    assert launch_name_info("\\\\server\\share\\proj") == ("proj", False, False)
    assert launch_name_info("C:\\Users\\mike\\OneDrive - Bastionpoint Technology LLC\\Proj") == (
        "Proj", False, False)


def test_launch_name_info_quotes_are_allowed_and_flagged():
    assert launch_name_info("C:\\work\\O'Brien") == ("O'Brien", False, True)
    assert launch_name_info("C:\\work\\Mike\u2019s") == ("Mike\u2019s", False, True)
    for ch in "\u2018\u2019\u201a\u201b'":
        assert launch_name_info(f"C:\\work\\a{ch}b") == (f"a{ch}b", False, True)


@pytest.mark.parametrize("launch", [
    "D:\\",  # a drive root has no name
    "D:",
    "C:\\work\\.",
    "C:\\work\\..",
    "C:\\work\\a\x01b",
    "C:\\work\\a\x7fb",
    "C:\\work\\a\nb",
    "C:\\work\\a<b",
    "C:\\work\\a>b",
    "C:\\work\\a:b",
    'C:\\work\\a"b',
    "C:\\work\\a|b",
    "C:\\work\\a?b",
    "C:\\work\\a*b",
    "C:\\work\\proj ",
    "C:\\work\\proj.",
    "C:\\work\\proj. .",
    "C:\\work\\x' ; Write-Output PWNED ; '\x00",
])
def test_launch_name_info_unsafe(launch):
    assert launch_name_info(launch) == (None, True, False)


@pytest.mark.parametrize("launch", [None, "", 5, ["C:\\x"]])
def test_launch_name_info_nothing_to_judge(launch):
    assert launch_name_info(launch) == (None, False, False)


# --------------------------------------------------------------------------- a folder named by the zip (R44)


def test_safe_local_folder_accepts_an_existing_drive_letter_folder(tmp_path):
    assert is_safe_local_folder(str(tmp_path)) is True
    odd = tmp_path / "it's O\u2019Brien $(x) `t; ok"  # names that need quoting, not refusing
    odd.mkdir()
    assert is_safe_local_folder(str(odd)) is True
    assert is_safe_local_folder("C:\\") is True  # a drive root exists and is a local folder


@pytest.mark.parametrize("path", [
    "\\\\attacker.invalid\\share\\PWNED",  # UNC: Set-Location would open an SMB connection
    "\\\\attacker.invalid",
    "\\\\?\\UNC\\attacker.invalid\\share\\PWNED",
    "\\\\?\\C:\\Windows",  # not the drive-letter form
    "\\\\.\\pipe\\x",  # a device path
    "\\\\.\\C:\\",
    "//attacker.invalid/share/PWNED",
    "C:/Windows",  # drive letter, but not X:\
    "C:Windows",  # drive-relative
    "C:",
    "C:x",
    "Windows",  # relative
    "work\\proj",
    ".\\proj",
    "..\\proj",
    "\\Windows",  # rooted on the current drive, no letter
    "",
    "C:\\x\ny",  # a newline
    "C:\\x' ; Write-Output PWNED ; '$(Write-Output PWNED2)\n`n",  # the review's crafted cwd
    "C:\\x\x00y",
    "C:\\x\x1by",
    "C:\\x\x7fy",
    "C:\\x\x85y",  # a C1 control
    "C:\\x\x9fy",
    "C:\\Windows\r",
])
def test_unsafe_local_folder_is_refused_before_the_disk_is_touched(path, monkeypatch):
    """The form is checked first: nothing is looked up (no SMB connection, no device open) for these."""
    def boom(p):
        raise AssertionError(f"os.path.isdir({p!r}) was called")

    monkeypatch.setattr(os.path, "isdir", boom)
    assert is_safe_local_folder(path) is False


@pytest.mark.parametrize("bad", [None, 5, b"C:\\Windows", ["C:\\Windows"]])
def test_unsafe_local_folder_needs_a_string(bad):
    assert is_safe_local_folder(bad) is False


@pytest.mark.parametrize("path", [
    # R44b: the form passed, but the lookup (lp(abspath(path))) would name something else.
    "C:\\Windows\\..\\Users",  # ".." is resolved by the lookup, not by the check
    "C:\\work\\x\\..\\y",  # the review's case: "x -- y" and "x\\..\\y" have the same folder name
    "C:\\work\\.\\y",
    "C:\\work/y",  # a "/" separator ("work/y" and "work\\y" encode alike)
    "C:\\work\\\\y",  # a doubled separator
    "C:\\work\\y\\",  # a trailing separator
    "C:\\Windows.",  # Windows strips a trailing dot or space: this is C:\\Windows
    "C:\\Windows ",
    "C:\\work\\y. \\z",
    "C:\\work\\...",
    "C:\\Windows::$INDEX_ALLOCATION",  # a stream name: the folder itself
    "C:\\work\\y:z",
    "C:\\work\\y\\D:\\z",
    "C:\\NUL",  # looked up as \\\\?\\UNC\\.\\NUL
    "C:\\work\\nul",
    "C:\\work\\CON.txt",
    "C:\\work\\aux .log",
    "C:\\work\\Com1",
    "C:\\work\\LPT9\\x",
    "C:\\work\\COM\u00b9",
    "C:\\work\\CONIN$",
    "C:\\work\\conout$",
    "C:\\work\\PRN",
])
def test_paths_the_lookup_would_rewrite_are_refused_before_the_disk_is_touched(path, monkeypatch):
    def boom(*a, **k):
        raise AssertionError(f"the disk was touched for {path!r}")

    for name in ("isdir", "isfile", "exists", "lexists", "realpath"):
        monkeypatch.setattr(os.path, name, boom)
    for name in ("stat", "lstat", "scandir"):
        monkeypatch.setattr(os, name, boom)
    assert is_safe_local_path(path) is False
    assert is_safe_local_folder(path) is False


@pytest.mark.parametrize("path", ["C:\\", "C:\\Windows", "c:\\work\\proj", "D:\\x\\v1.2\\it's here",
                                  "C:\\work\\NULL", "C:\\work\\console", "C:\\work\\com10", "C:\\work\\my.nul",
                                  "C:\\work\\.git", "C:\\work\\a..b", "C:\\Users\\Bob\\OneDrive - Bastionpoint "
                                  "Technology LLC\\Docs \u00e9"])
def test_safe_local_path_is_a_form_check_only(path, monkeypatch):
    """is_safe_local_path judges the text alone: it holds for a well-formed drive path that need not exist."""
    def boom(*a, **k):
        raise AssertionError("the disk was touched")

    for name in ("isdir", "isfile", "exists", "lexists", "realpath"):
        monkeypatch.setattr(os.path, name, boom)
    for name in ("stat", "lstat", "scandir"):
        monkeypatch.setattr(os, name, boom)
    assert is_safe_local_path(path) is True


@pytest.mark.parametrize("path", ["\\\\attacker.invalid\\share\\x", "\\\\?\\UNC\\attacker.invalid\\share",
                                  "\\\\?\\C:\\Windows", "\\\\.\\pipe\\x", "C:x", "x\\y", "", None, 5, "C:\\x\ny"])
def test_safe_local_path_refuses_what_safe_local_folder_refuses(path):
    assert is_safe_local_path(path) is False


def test_safe_local_folder_still_accepts_names_with_dots_inside(tmp_path):
    for name in ("v1.2", "a..b", ".hidden", "NULL", "com10", "my.nul"):
        (tmp_path / name).mkdir()
        assert is_safe_local_folder(str(tmp_path / name)) is True, name


def test_missing_folders_and_files_are_not_local_folders(tmp_path):
    assert is_safe_local_folder(str(tmp_path / "missing")) is False
    assert is_safe_local_folder("C:\\x' ; Write-Output PWNED ; '$(Write-Output PWNED2)") is False  # form fine, not there
    (tmp_path / "f.txt").write_text("x")
    assert is_safe_local_folder(str(tmp_path / "f.txt")) is False  # a file


# --------------------------------------------------------------------------- resume command


def test_resume_command_format():
    assert resume_command(Path("C:\\Users\\Bob\\proj"), SID) == (
        f"Set-Location -LiteralPath 'C:\\Users\\Bob\\proj'; claude --resume {SID}")
    assert resume_command("C:\\Users\\Bob\\proj", HEX.upper()) == (  # a string folder; the id comes out lower-case
        f"Set-Location -LiteralPath 'C:\\Users\\Bob\\proj'; claude --resume {HEX}")
    assert '"' not in resume_command("C:\\a b\\proj", SID)  # double quotes expand $() and backticks


def test_resume_command_doubles_every_single_quote_character():
    assert resume_command("C:\\work\\it's", SID).startswith("Set-Location -LiteralPath 'C:\\work\\it''s'; ")
    for ch in "\u2018\u2019\u201a\u201b":
        cmd = resume_command(f"C:\\work\\a{ch}b", SID)
        assert cmd.startswith(f"Set-Location -LiteralPath 'C:\\work\\a{ch}{ch}b'; "), repr(ch)
    # Characters that mean nothing inside single quotes are left alone.
    assert resume_command("C:\\work\\$(x)`;", SID).startswith("Set-Location -LiteralPath 'C:\\work\\$(x)`;'; ")


@pytest.mark.parametrize("bad", ["abc; Write-Output PWNED", "", SID + "\n", "{" + SID + "}", None, 5])
def test_resume_command_refuses_a_session_id_that_is_not_a_uuid(bad):
    with pytest.raises(ValueError, match="session id is not a UUID"):
        resume_command("C:\\work\\proj", bad)


POWERSHELL = shutil.which("powershell")

_PARSE_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
$tokens = $null; $errors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseInput($env:ST_CMD, [ref]$tokens, [ref]$errors)
$cmds = @($ast.FindAll({ param($n) $n -is [System.Management.Automation.Language.CommandAst] }, $true))
$names = @($cmds | ForEach-Object { $_.GetCommandName() })
$lit = $null
$set = $cmds | Where-Object { $_.GetCommandName() -eq 'Set-Location' } | Select-Object -First 1
if ($set) {
    $els = @($set.CommandElements)
    for ($i = 0; $i -lt $els.Count - 1; $i++) {
        if ($els[$i] -is [System.Management.Automation.Language.CommandParameterAst] -and $els[$i].ParameterName -eq 'LiteralPath') {
            $v = $els[$i + 1]
            if ($v -is [System.Management.Automation.Language.StringConstantExpressionAst]) { $lit = $v.Value }
        }
    }
}
$resume = $null
$claude = $cmds | Where-Object { $_.GetCommandName() -eq 'claude' } | Select-Object -First 1
if ($claude) { $resume = @($claude.CommandElements | ForEach-Object { $_.Extent.Text }) }
$out = [ordered]@{
    errors = @($errors).Count
    statements = @($ast.EndBlock.Statements).Count
    names = $names
    literal_equals_dest = (($null -ne $lit) -and ($lit -ceq $env:ST_DEST))
    literal_b64 = $(if ($null -ne $lit) { [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($lit)) } else { $null })
    claude_args = $resume
}
$out | ConvertTo-Json -Compress
"""


def parse_in_powershell(command: str, dest: str) -> dict:
    """What PowerShell's own parser makes of command; ASCII-only output, the destination read back as base64."""
    encoded = base64.b64encode(_PARSE_SCRIPT.encode("utf-16-le")).decode("ascii")
    env = {**os.environ, "ST_CMD": command, "ST_DEST": dest}
    proc = subprocess.run([POWERSHELL, "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
                          env=env, capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    if out["literal_b64"] is not None:
        out["literal"] = base64.b64decode(out["literal_b64"]).decode("utf-8")
    return out


HOSTILE_DESTS = [
    "C:\\Users\\Bob\\proj",
    "C:\\work\\it's",
    "C:\\work\\O\u2019Brien",
    "C:\\work\\a\u2018b\u201ac\u201bd",
    "C:\\work\\$(Write-Output PWNED)",
    "C:\\work\\back`tick",
    "C:\\work\\semi;colon & pipe | $env:USERNAME",
    "C:\\work\\it's \u2019 $(x) ` ; end",
    "C:\\x' ; Write-Output PWNED ; '",
    "C:\\x\u2019 ; Write-Output PWNED ; \u2018",
    "C:\\OneDrive - Bastionpoint Technology LLC\\My Proj \u00e9'x",
]


@pytest.mark.skipif(POWERSHELL is None, reason="powershell is not available")
@pytest.mark.parametrize("dest", HOSTILE_DESTS)
def test_resume_command_parses_as_exactly_two_commands(dest):
    cmd = resume_command(dest, SID)
    parsed = parse_in_powershell(cmd, dest)
    assert parsed["errors"] == 0
    assert parsed["statements"] == 2
    assert parsed["names"] == ["Set-Location", "claude"]  # nested commands (a $() inside a string) would show up
    assert parsed["literal_equals_dest"] is True and parsed["literal"] == dest
    assert parsed["claude_args"] == ["claude", "--resume", SID]
