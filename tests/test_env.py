from __future__ import annotations

from pathlib import Path

from session_transfer import FORMAT, FORMAT_VERSION, __version__
from session_transfer.env import (
    Env,
    canonical_path,
    default_env,
    encode_folder_name,
    is_home_or_drive_root,
    java_hash,
    lp,
)


def _base36(n: int) -> str:
    digits = "0123456789abcdefghijklmnopqrstuvwxyz"
    if n == 0:
        return "0"
    out = ""
    while n:
        n, r = divmod(n, 36)
        out = digits[r] + out
    return out


def test_constants():
    assert __version__ == "1.0.0"
    assert FORMAT == "claude-session-transfer"
    assert FORMAT_VERSION == 1


def test_encode_short():
    assert (
        encode_folder_name(r"C:\claude-code\cc\claude_improvements\importexport")
        == "C--claude-code-cc-claude-improvements-importexport"
    )


def test_encode_onedrive_spaces():
    assert (
        encode_folder_name(r"C:\Users\mhollier\OneDrive - Bastionpoint Technology LLC\Documents")
        == "C--Users-mhollier-OneDrive---Bastionpoint-Technology-LLC-Documents"
    )


def test_java_hash_vectors():
    assert java_hash("") == 0
    assert java_hash("a") == 97
    assert java_hash("hello") == 99162322
    assert java_hash("\U0001F600") == 1772899


def test_java_hash_signed_32bit():
    assert java_hash("polygenelubricants") == -2147483648


def test_encode_astral_is_two_dashes():
    assert encode_folder_name("C:\\\U0001F600x") == "C----x"


def test_encode_long():
    p = "C:\\" + "x" * 250
    out = encode_folder_name(p)
    h = _base36(abs(java_hash(p)))
    assert out == ("C--" + "x" * 250)[:200] + "-" + h
    assert len(out) == 201 + len(h)


def test_encode_exactly_200_not_hashed():
    p = "C:\\" + "x" * 197  # encodes to 200 units
    assert encode_folder_name(p) == "C--" + "x" * 197
    assert len(encode_folder_name(p)) == 200


def test_encode_matches_real_cli():
    p = r"C:\Users\mhollier\AppData\Local\Temp\st-long" + "\\\U0001F600-" + "padding_" * 20
    out = encode_folder_name(p)
    assert out.endswith("-padding--bn80uh")
    assert len(out) == 207


def test_lp_idempotent():
    once = lp(r"C:\some\dir")
    assert once.startswith("\\\\?\\C:\\")
    assert lp(once) == once


def test_lp_unc():
    out = lp(r"\\server\share\dir")
    assert out == "\\\\?\\UNC\\server\\share\\dir"
    assert lp(out) == out


def test_home_or_drive_root():
    home = Path(r"C:\Users\Bob")
    assert is_home_or_drive_root(Path("C:\\"), home)
    assert is_home_or_drive_root(home, home)
    assert is_home_or_drive_root(Path(r"c:\users\BOB"), home)
    assert not is_home_or_drive_root(Path(r"C:\Users\Bob\sub"), home)


def test_canonical_path_casing(tmp_path):
    (tmp_path / "MixedCase").mkdir()
    out = canonical_path(tmp_path / "mixedcase")
    assert out.name == "MixedCase"


def test_canonical_path_missing_tail(tmp_path):
    (tmp_path / "MixedCase").mkdir()
    out = canonical_path(tmp_path / "mixedcase" / "NewDir" / "sub")
    assert out.parts[-3:] == ("MixedCase", "NewDir", "sub")


def _mklink_j(link: Path, target: Path) -> None:
    import subprocess

    link.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], check=True, capture_output=True)


def test_canonical_path_keeps_junction(tmp_path):
    target = tmp_path / "RealTarget"
    (target / "Sub").mkdir(parents=True)
    _mklink_j(tmp_path / "LinkDir", target)
    out = canonical_path(tmp_path / "linkdir" / "SUB")
    assert out.parts[-2:] == ("LinkDir", "Sub")  # on-disk casing, junction not followed
    assert "RealTarget" not in str(out)
    assert str(out) == str(tmp_path / "LinkDir" / "Sub")  # str compare: Path equality ignores case


def test_canonical_path_drive_letter_and_prefix(tmp_path):
    (tmp_path / "MixedCase").mkdir()
    s = str(tmp_path / "mixedcase")
    out = canonical_path(Path("\\\\?\\" + s[0].lower() + s[1:]))
    assert not str(out).startswith("\\\\?\\")
    assert str(out)[0].isupper() and out.name == "MixedCase"


def test_canonical_path_prefers_exact_case_match(tmp_path):
    import os

    (tmp_path / "Dup").mkdir()
    try:
        os.mkdir(lp(tmp_path / "dup"))  # only possible when case-sensitive dirs are enabled
    except OSError:
        return
    assert canonical_path(tmp_path / "dup").name == "dup"
    assert canonical_path(tmp_path / "Dup").name == "Dup"


def test_canonical_path_long(tmp_path, legacy_long_paths):
    import os

    deep = tmp_path
    for i in range(6):
        deep = deep / ("LongFolderName" + str(i) + "x" * 40)
    os.makedirs(lp(deep))
    assert len(str(deep)) > 260
    legacy_long_paths()
    low = Path(str(deep).replace("LongFolderName3", "longfoldername3"))
    out = canonical_path(low / "newtail")
    assert str(out) == str(deep / "newtail")  # str compare: Path equality ignores case


def test_default_env(monkeypatch, tmp_path):
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    monkeypatch.setenv("USERNAME", "alice")
    monkeypatch.setenv("COMPUTERNAME", "BOX1")
    env = default_env()
    assert isinstance(env, Env)
    assert env.home == tmp_path / "home"
    assert env.claude_dir == tmp_path / "home" / ".claude"
    assert env.staging_root == tmp_path / "local" / "claude-session-transfer" / "staging"
    assert (env.username, env.computer) == ("alice", "BOX1")


def test_default_env_config_dir(monkeypatch, tmp_path):
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "cfg"))
    assert default_env().claude_dir == tmp_path / "cfg"


def test_machine_fixture(machine):
    env = machine("alice")
    assert env.claude_dir.name == ".claude"
    for sub in ("projects", "file-history", "todos", "tasks", "plans", "paste-cache"):
        assert (env.claude_dir / sub).is_dir()
    assert env.staging_root.name == "staging"
    assert env.username == "alice"


def test_replace_with_retry_succeeds_after_transient_failures(monkeypatch, tmp_path):
    import os

    from session_transfer import env as env_mod

    src, dst = tmp_path / "a.txt", tmp_path / "b.txt"
    src.write_text("x")
    real = os.replace
    calls = {"n": 0}

    def flaky(s, d):
        calls["n"] += 1
        if calls["n"] <= 2:
            raise PermissionError(13, "held by Defender")
        return real(s, d)

    sleeps: list[float] = []
    monkeypatch.setattr(env_mod.os, "replace", flaky)
    monkeypatch.setattr(env_mod.time, "sleep", sleeps.append)
    env_mod.replace_with_retry(src, dst)
    assert calls["n"] == 3
    assert dst.read_text() == "x" and not src.exists()
    assert sleeps == [0.05, 0.1]  # starts at 50 ms and doubles


def test_replace_with_retry_gives_up_and_reraises(monkeypatch, tmp_path):
    import pytest

    from session_transfer import env as env_mod

    calls = {"n": 0}

    def always(s, d):
        calls["n"] += 1
        e = OSError(32, "sharing violation")
        e.winerror = 32
        raise e

    sleeps: list[float] = []
    monkeypatch.setattr(env_mod.os, "replace", always)
    monkeypatch.setattr(env_mod.time, "sleep", sleeps.append)
    with pytest.raises(OSError) as ei:
        env_mod.replace_with_retry(tmp_path / "a", tmp_path / "b")
    assert ei.value.winerror == 32
    assert calls["n"] > 2
    assert 2.5 <= sum(sleeps) <= 4.5  # about 3 seconds in total


def test_replace_with_retry_does_not_retry_other_errors(monkeypatch, tmp_path):
    import pytest

    from session_transfer import env as env_mod

    calls = {"n": 0}

    def missing(s, d):
        calls["n"] += 1
        raise FileNotFoundError(2, "gone")

    monkeypatch.setattr(env_mod.os, "replace", missing)
    monkeypatch.setattr(env_mod.time, "sleep", lambda s: None)
    with pytest.raises(FileNotFoundError):
        env_mod.replace_with_retry(tmp_path / "a", tmp_path / "b")
    assert calls["n"] == 1


# --------------------------------------------------------------------------- known_folder (ruling R32)


def _powershell(command: str) -> str:
    import subprocess

    out = subprocess.run(
        ["powershell", "-NoProfile", "-Command", "[Console]::OutputEncoding=[Text.Encoding]::UTF8; " + command],
        capture_output=True, check=True, timeout=120,
    ).stdout
    return out.decode("utf-8").strip()


def test_known_folder_real_profile_matches_windows():
    import os

    from session_transfer.env import known_folder

    profile = Path(os.environ["USERPROFILE"])
    assert known_folder("Desktop", profile) == Path(_powershell("[Environment]::GetFolderPath('Desktop')"))
    downloads = _powershell("(New-Object -ComObject Shell.Application).NameSpace('shell:Downloads').Self.Path")
    assert known_folder("Downloads", profile) == Path(downloads)
    # The home is compared the way Windows compares paths: case and a trailing slash do not matter.
    assert known_folder("Desktop", Path(str(profile).upper() + "\\")) == known_folder("Desktop", profile)


def test_known_folder_fake_home_never_asks_windows(monkeypatch, tmp_path):
    import session_transfer.env as env_mod

    def boom(folder_id):
        raise AssertionError("a fake home must not use the real Known Folder")

    monkeypatch.setattr(env_mod, "_shell_known_folder", boom)
    home = tmp_path / "Users" / "bob"
    assert env_mod.known_folder("Desktop", home) == home / "Desktop"
    assert env_mod.known_folder("Downloads", home) == home / "Downloads"


def test_known_folder_follows_a_redirect_only_for_the_real_profile(monkeypatch, tmp_path):
    import session_transfer.env as env_mod

    profile = tmp_path / "Users" / "mhollier"
    monkeypatch.setenv("USERPROFILE", str(profile))
    asked = []
    redirected = r"C:\Users\mhollier\OneDrive - Bastionpoint Technology LLC\Desktop"
    monkeypatch.setattr(env_mod, "_shell_known_folder", lambda fid: asked.append(fid) or redirected)
    assert env_mod.known_folder("Desktop", profile) == Path(redirected)
    assert asked == ["B4BFCC3A-DB2C-424C-B029-7FE99A87C641"]
    assert env_mod.known_folder("Desktop", tmp_path / "Users" / "someone-else") == (
        tmp_path / "Users" / "someone-else" / "Desktop")
    assert len(asked) == 1  # the other home never reached Windows


def test_known_folder_falls_back_when_windows_cannot_answer(monkeypatch, tmp_path):
    import session_transfer.env as env_mod

    profile = tmp_path / "Users" / "mhollier"
    monkeypatch.setenv("USERPROFILE", str(profile))
    for answer in (None, ""):
        monkeypatch.setattr(env_mod, "_shell_known_folder", lambda fid, a=answer: a)
        assert env_mod.known_folder("Downloads", profile) == profile / "Downloads"

    def fails(fid):
        raise OSError("no shell")

    monkeypatch.setattr(env_mod, "_shell_known_folder", fails)
    assert env_mod.known_folder("Downloads", profile) == profile / "Downloads"
    monkeypatch.delenv("USERPROFILE")
    assert env_mod.known_folder("Desktop", profile) == profile / "Desktop"


def test_known_folder_rejects_other_names(tmp_path):
    import pytest

    from session_transfer.env import known_folder

    with pytest.raises(ValueError, match="Documents"):
        known_folder("Documents", tmp_path)
