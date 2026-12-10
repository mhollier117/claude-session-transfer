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
