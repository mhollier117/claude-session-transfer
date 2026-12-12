from __future__ import annotations

import hashlib
import json
import os
import struct
import subprocess
import time
import zipfile
import zlib
from pathlib import Path

import pytest

from session_transfer import FORMAT, FORMAT_VERSION
from session_transfer.archive import (
    STORED_EXTS,
    FileEntry,
    UnsafeZipError,
    ZipBuilder,
    extract_verified,
    open_member,
    read_manifest,
    validate_zip,
)
from session_transfer.env import lp


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def base_manifest(files: list[dict]) -> dict:
    return {"format": FORMAT, "format_version": FORMAT_VERSION, "files": files}


def mf(path: str, data: bytes, kind: str = "project", mtime_ns: int = 1_700_000_000_000_000_000) -> dict:
    return {"path": path, "size": len(data), "sha256": sha(data), "mtime_ns": mtime_ns, "kind": kind}


def craft(
    zip_path: Path,
    entries: list[tuple[str, bytes]],
    *,
    files: list[dict] | None = None,
    manifest: dict | None = None,
    infos: list[tuple[zipfile.ZipInfo, bytes]] | None = None,
) -> Path:
    """Build a (possibly malicious) zip with raw ZipFile.writestr. By default the manifest is consistent
    with the entries, so a test that breaks exactly one rule fails on exactly that rule."""
    if files is None:
        files = [mf(n, d) for n, d in entries]
    if manifest is None:
        manifest = base_manifest(files)
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries:
            zf.writestr(name, data)
        for zi, data in infos or []:
            zf.writestr(zi, data)
        zf.writestr("manifest.json", json.dumps(manifest))
    return zip_path


def build_good(tmp_path: Path) -> tuple[Path, dict, dict[str, bytes]]:
    src = tmp_path / "src"
    src.mkdir()
    (src / "a.py").write_bytes(b"print('hi')\n" * 50)
    (src / "pic.png").write_bytes(os.urandom(300))
    data = {"project/a.py": (src / "a.py").read_bytes(), "project/pic.png": (src / "pic.png").read_bytes()}
    zp = tmp_path / "out.zip"
    with ZipBuilder(zp) as zb:
        zb.add_file(src / "a.py", "project/a.py", "project")
        zb.add_file(src / "pic.png", "project/pic.png", "project")
        zb.add_bytes(b'{"x":1}\n', "claude/transcript/s.jsonl", "claude")
        data["claude/transcript/s.jsonl"] = b'{"x":1}\n'
        zb.finish({"format": FORMAT, "format_version": FORMAT_VERSION, "tool_version": "t"})
    return zp, read_manifest(zp), data


# ---------------------------------------------------------------- writer


def test_roundtrip_with_manifest_last(tmp_path):
    zp, manifest, data = build_good(tmp_path)
    assert zp.exists() and not zp.with_suffix(".partial").exists()
    with zipfile.ZipFile(zp) as zf:
        names = [i.filename for i in zf.infolist()]
    assert names[-1] == "manifest.json" and names.count("manifest.json") == 1
    assert sorted(names[:-1]) == sorted(data)
    assert manifest["format"] == FORMAT and manifest["tool_version"] == "t"
    by_path = {f["path"]: f for f in manifest["files"]}
    assert set(by_path) == set(data) and "manifest.json" not in by_path
    for p, d in data.items():
        e = by_path[p]
        assert (e["size"], e["sha256"]) == (len(d), sha(d))
        assert e["kind"] == ("claude" if p.startswith("claude/") else "project")
        assert isinstance(e["mtime_ns"], int)
    assert validate_zip(zp) == manifest

    staging = tmp_path / "staging"
    extract_verified(zp, manifest, staging)
    for p, d in data.items():
        assert (staging / Path(*p.split("/"))).read_bytes() == d


def test_stored_for_png_deflate_for_py(tmp_path):
    zp, _, _ = build_good(tmp_path)
    with zipfile.ZipFile(zp) as zf:
        assert zf.getinfo("project/pic.png").compress_type == zipfile.ZIP_STORED
        assert zf.getinfo("project/a.py").compress_type == zipfile.ZIP_DEFLATED
        assert zf.getinfo("manifest.json").compress_type == zipfile.ZIP_DEFLATED
    assert {".zip", ".gz", ".7z", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".mp4", ".pdf",
            ".docx", ".xlsx", ".pptx", ".whl", ".jar"} == STORED_EXTS


def test_stored_ext_is_case_insensitive(tmp_path):
    zp = tmp_path / "o.zip"
    with ZipBuilder(zp) as zb:
        zb.add_bytes(os.urandom(64), "project/Photo.JPG", "project")
        zb.finish(base_manifest([]))
    with zipfile.ZipFile(zp) as zf:
        assert zf.getinfo("project/Photo.JPG").compress_type == zipfile.ZIP_STORED


def test_deflate_level_6_and_zip64_local_header(tmp_path):
    payload = (b"def f(x):\n    return x * 2  # some text to compress\n" * 400)
    zp = tmp_path / "o.zip"
    with ZipBuilder(zp) as zb:
        zb.add_bytes(payload, "project/a.py", "project")
        zb.finish(base_manifest([]))
    co = zlib.compressobj(6, zlib.DEFLATED, -15)
    expected = len(co.compress(payload) + co.flush())
    with zipfile.ZipFile(zp) as zf:
        zi = zf.getinfo("project/a.py")
        assert zi.compress_size == expected  # zlib default == level 6
    raw = zp.read_bytes()
    assert raw[:4] == b"PK"
    # force_zip64: the local header carries a zip64 extra field even for a tiny entry
    name_len, extra_len = struct.unpack("<HH", raw[26:30])
    assert extra_len >= 4 and struct.unpack("<H", raw[30 + name_len : 32 + name_len])[0] == 1


def test_non_ascii_name_sets_utf8_flag(tmp_path):
    name = "project/é 😀.txt"
    zp = tmp_path / "o.zip"
    with ZipBuilder(zp) as zb:
        zb.add_bytes(b"hi", name, "project")
        zb.finish(base_manifest([]))
    with zipfile.ZipFile(zp) as zf:
        assert zf.getinfo(name).flag_bits & 0x800
    raw = zp.read_bytes()
    assert struct.unpack("<H", raw[6:8])[0] & 0x800  # local header too
    manifest = read_manifest(zp)
    assert manifest["files"][0]["path"] == name
    st = tmp_path / "st"
    extract_verified(zp, manifest, st)
    assert (st / "project" / "é 😀.txt").read_bytes() == b"hi"


def test_unicode_and_space_names(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    names = ["project/my file (1).txt", "project/caf\u00e9 \u65e5\u672c/it's.py", "project/emoji \U0001f600.md"]
    data = {}
    for n in names:
        p = src / n.replace("/", "_")
        p.write_bytes(n.encode("utf-8"))
        data[n] = p
    zp = tmp_path / "o.zip"
    with ZipBuilder(zp) as zb:
        for n, p in data.items():
            zb.add_file(p, n, "project")
        zb.finish(base_manifest([]))
    manifest = validate_zip(zp)
    assert {f["path"] for f in manifest["files"]} == set(names)
    staging = tmp_path / "st"
    extract_verified(zp, manifest, staging)
    for n in names:
        assert (staging / Path(*n.split("/"))).read_bytes() == n.encode("utf-8")


def test_mtime_roundtrip_and_zip_date(tmp_path):
    src = tmp_path / "f.txt"
    src.write_bytes(b"x")
    ns = 1_700_000_000_123_456_700
    os.utime(src, ns=(ns, ns))
    zp = tmp_path / "o.zip"
    with ZipBuilder(zp) as zb:
        e = zb.add_file(src, "project/f.txt", "project")
        zb.finish(base_manifest([]))
    assert e.mtime_ns == os.stat(src).st_mtime_ns
    manifest = read_manifest(zp)
    with zipfile.ZipFile(zp) as zf:
        assert zf.getinfo("project/f.txt").date_time[:3] == time.localtime(ns / 1e9)[:3]
    st = tmp_path / "st"
    extract_verified(zp, manifest, st)
    assert (st / "project" / "f.txt").stat().st_mtime_ns == e.mtime_ns


def test_mtime_before_1980_is_clamped(tmp_path):
    src = tmp_path / "old.txt"
    src.write_bytes(b"old")
    os.utime(src, ns=(315_532_800_000_000_000 - 10**15, 315_532_800_000_000_000 - 10**15))  # ~1948
    zp = tmp_path / "o.zip"
    with ZipBuilder(zp) as zb:
        zb.add_file(src, "project/old.txt", "project")
        zb.finish(base_manifest([]))
    with zipfile.ZipFile(zp) as zf:
        assert zf.getinfo("project/old.txt").date_time == (1980, 1, 1, 0, 0, 0)
    assert read_manifest(zp)["files"][0]["mtime_ns"] == os.stat(src).st_mtime_ns  # exact value is in the manifest


def test_builder_returns_file_entry(tmp_path):
    src = tmp_path / "f.bin"
    src.write_bytes(b"abc" * 1000)
    with ZipBuilder(tmp_path / "o.zip") as zb:
        e = zb.add_file(src, "project/f.bin", "project")
        e2 = zb.add_bytes(b"hello", "claude/x.txt", "claude")
        zb.finish(base_manifest([]))
    assert isinstance(e, FileEntry)
    assert (e.path, e.size, e.sha256, e.kind) == ("project/f.bin", 3000, sha(b"abc" * 1000), "project")
    assert (e2.size, e2.sha256, e2.kind) == (5, sha(b"hello"), "claude")


def test_builder_rejects_unsafe_and_duplicate_arcnames(tmp_path):
    with ZipBuilder(tmp_path / "o.zip") as zb:
        zb.add_bytes(b"1", "project/A.txt", "project")
        with pytest.raises(UnsafeZipError):
            zb.add_bytes(b"2", "project/a.txt", "project")  # case duplicate
        with pytest.raises(UnsafeZipError):
            zb.add_bytes(b"3", "project/../x", "project")
        with pytest.raises(UnsafeZipError):
            zb.add_bytes(b"4", "manifest.json", "project")


def test_abort_leaves_no_partial(tmp_path):
    zp = tmp_path / "o.zip"
    zb = ZipBuilder(zp)
    zb.add_bytes(b"x", "project/x", "project")
    assert zp.with_suffix(".partial").exists()
    zb.abort()
    assert not zp.with_suffix(".partial").exists() and not zp.exists()


def test_exception_in_with_aborts(tmp_path):
    zp = tmp_path / "o.zip"
    with pytest.raises(RuntimeError):
        with ZipBuilder(zp) as zb:
            zb.add_bytes(b"x", "project/x", "project")
            raise RuntimeError("boom")
    assert not zp.exists() and not zp.with_suffix(".partial").exists()


def test_leaving_with_without_finish_aborts(tmp_path):
    zp = tmp_path / "o.zip"
    with ZipBuilder(zp) as zb:
        zb.add_bytes(b"x", "project/x", "project")
    assert not zp.exists() and not zp.with_suffix(".partial").exists()


def test_finish_renames_with_retry(tmp_path, monkeypatch):
    from session_transfer import archive

    calls = []

    def fake(src, dst):
        calls.append((Path(src), Path(dst)))
        os.replace(src, dst)

    monkeypatch.setattr(archive, "replace_with_retry", fake)
    zp = tmp_path / "o.zip"
    with ZipBuilder(zp) as zb:
        zb.finish(base_manifest([]))
    # I6: through lp(), so an output path past 259 characters renames too.
    assert calls == [(Path(lp(zp.with_suffix(".partial"))), Path(lp(zp)))]


def test_finish_at_a_long_output_path(tmp_path, legacy_long_paths):
    """I6: without LongPathsEnabled a plain rename of a long .partial fails; finish goes through lp()."""
    deep = tmp_path
    for _ in range(14):
        deep = deep / ("o" * 20)
    os.makedirs(lp(deep))
    zp = deep / "out.zip"
    assert len(str(zp)) > 260
    legacy_long_paths()
    with ZipBuilder(zp) as zb:
        zb.add_bytes(b"x", "project/x", "project")
        zb.finish(base_manifest([]))
    assert os.path.isfile(lp(zp)) and not os.path.lexists(lp(zp.with_suffix(".partial")))


def test_abort_never_masks_the_original_error(tmp_path, monkeypatch):
    """I6: a .partial that cannot be deleted (Defender or the indexer holding it) is retried for about 3 seconds
    with R12's backoff, then left: the error that made the builder abort is the one raised."""
    from session_transfer import archive

    tries: list[str] = []
    waits: list[float] = []

    def held(path):
        tries.append(path)
        raise PermissionError(13, "The process cannot access the file", path, 32)

    monkeypatch.setattr(archive.os, "unlink", held)
    monkeypatch.setattr(archive.time, "sleep", waits.append)
    zp = tmp_path / "o.zip"
    with pytest.raises(RuntimeError, match="the real error"):
        with ZipBuilder(zp) as zb:
            zb.add_bytes(b"x", "project/x", "project")
            raise RuntimeError("the real error")
    assert len(tries) > 3 and 3.0 <= sum(waits) < 7.0
    monkeypatch.undo()
    os.unlink(lp(zp.with_suffix(".partial")))  # what the held file left behind
    # Another kind of failure is not retried, and is not raised either.
    calls: list[str] = []
    monkeypatch.setattr(archive.os, "unlink", lambda p: (calls.append(p), (_ for _ in ()).throw(OSError(22, "bad"))))
    zb = ZipBuilder(zp)
    zb.abort()
    assert len(calls) == 1


def test_add_file_reads_through_long_path_prefix(tmp_path):
    deep = tmp_path
    for _ in range(14):
        deep = deep / ("d" * 20)
    os.makedirs(lp(deep))
    f = deep / "f.txt"
    with open(lp(f), "wb") as fh:
        fh.write(b"deep")
    assert len(str(f)) > 260
    zp = tmp_path / "o.zip"
    with ZipBuilder(zp) as zb:
        e = zb.add_file(f, "project/deep/f.txt", "project")
        zb.finish(base_manifest([]))
    assert e.size == 4


@pytest.mark.slow
@pytest.mark.skipif(os.environ.get("ST_SLOW") != "1", reason="slow: set ST_SLOW=1")
def test_zip64_large_file(tmp_path):
    big = tmp_path / "big.bin"
    big.write_bytes(b"")
    subprocess.run(["fsutil", "sparse", "setflag", str(big)], capture_output=True)
    size = int(4.1 * 1024**3)
    with open(big, "r+b") as f:
        f.seek(size - 1)
        f.write(b"\x00")
    zp = tmp_path / "big.zip"
    try:
        with ZipBuilder(zp) as zb:
            e = zb.add_file(big, "project/big.bin", "project")
            zb.finish(base_manifest([]))
        assert e.size == size
        manifest = validate_zip(zp)
        assert manifest["files"][0]["size"] == size
        with zipfile.ZipFile(zp) as zf:
            assert zf.getinfo("project/big.bin").file_size == size
    finally:
        big.unlink(missing_ok=True)
        zp.unlink(missing_ok=True)


# ---------------------------------------------------------------- reader: manifest


def test_read_manifest_missing(tmp_path):
    zp = tmp_path / "o.zip"
    with zipfile.ZipFile(zp, "w") as zf:
        zf.writestr("project/a", b"x")
    with pytest.raises(UnsafeZipError, match="manifest"):
        read_manifest(zp)


def test_read_manifest_wrong_format_and_version(tmp_path):
    for i, man in enumerate(
        [
            {"format": "something-else", "format_version": 1, "files": []},
            {"format": FORMAT, "format_version": 2, "files": []},
            {"format": FORMAT, "format_version": "1", "files": []},
            {"format": FORMAT, "files": []},
        ]
    ):
        zp = craft(tmp_path / f"o{i}.zip", [], manifest=man)
        with pytest.raises(UnsafeZipError, match="format"):
            read_manifest(zp)


def test_read_manifest_not_json_or_not_a_zip(tmp_path):
    zp = tmp_path / "o.zip"
    with zipfile.ZipFile(zp, "w") as zf:
        zf.writestr("manifest.json", b"{not json")
    with pytest.raises(UnsafeZipError, match="manifest"):
        read_manifest(zp)
    junk = tmp_path / "junk.zip"
    junk.write_bytes(b"this is not a zip file at all")
    with pytest.raises(UnsafeZipError, match="zip"):
        read_manifest(junk)


# ---------------------------------------------------------------- reader: name rules


def _only_entry(tmp_path, name: str) -> Path:
    """A zip whose single entry has a bad name but is listed correctly in the manifest."""
    return craft(tmp_path / "evil.zip", [(name, b"data")])


def test_reject_dotdot(tmp_path):
    with pytest.raises(UnsafeZipError, match=r"\.\."):
        validate_zip(_only_entry(tmp_path, "project/../../evil.txt"))


def test_reject_absolute(tmp_path):
    with pytest.raises(UnsafeZipError, match="absolute"):
        validate_zip(_only_entry(tmp_path, "/etc/evil.txt"))


def test_reject_drive(tmp_path):
    with pytest.raises(UnsafeZipError, match="drive"):
        validate_zip(_only_entry(tmp_path, "C:/Windows/evil.txt"))
    with pytest.raises(UnsafeZipError, match="drive"):
        validate_zip(_only_entry(tmp_path, "c:evil.txt"))


def test_reject_ads_colon(tmp_path):
    with pytest.raises(UnsafeZipError, match="alternate"):
        validate_zip(_only_entry(tmp_path, "project/a.txt:hidden"))


def test_reject_reserved_name(tmp_path):
    for name in ("project/NUL.txt", "project/sub/con", "project/Com1.log", "project/lpt9.tar.gz",
                 "project/aux .txt"):
        with pytest.raises(UnsafeZipError, match="reserved"):
            validate_zip(_only_entry(tmp_path, name))


def test_reserved_lookalikes_are_fine(tmp_path):
    zp = craft(tmp_path / "ok.zip", [("project/console.txt", b"1"), ("project/nullable.py", b"2"),
                                      ("project/com10.txt", b"3"), ("project/.nul", b"4")])
    assert len(validate_zip(zp)["files"]) == 4


def test_reject_trailing_dot_or_space(tmp_path):
    with pytest.raises(UnsafeZipError, match="trailing"):
        validate_zip(_only_entry(tmp_path, "project/file."))
    with pytest.raises(UnsafeZipError, match="trailing"):
        validate_zip(_only_entry(tmp_path, "project/dir /file.txt"))


def test_reject_empty_component(tmp_path):
    with pytest.raises(UnsafeZipError, match="empty"):
        validate_zip(_only_entry(tmp_path, "project//a.txt"))


def test_reject_backslash(tmp_path):
    with pytest.raises(UnsafeZipError, match="backslash"):
        validate_zip(_only_entry(tmp_path, "project\\a.txt"))


def test_reject_invalid_windows_characters(tmp_path):
    for name in ("project/a<b.txt", "project/a?.txt", "project/a\x01b"):
        with pytest.raises(UnsafeZipError, match="character"):
            validate_zip(_only_entry(tmp_path, name))


def test_reject_symlink_attr(tmp_path):
    zi = zipfile.ZipInfo("project/link")
    zi.external_attr = (0o120777 << 16)
    zp = craft(tmp_path / "evil.zip", [], files=[mf("project/link", b"target")], infos=[(zi, b"target")])
    with pytest.raises(UnsafeZipError, match="symlink"):
        validate_zip(zp)


def test_regular_file_mode_bits_are_not_a_symlink(tmp_path):
    zi = zipfile.ZipInfo("project/ok.sh")
    zi.external_attr = (0o100755 << 16)
    zp = craft(tmp_path / "ok.zip", [], files=[mf("project/ok.sh", b"echo")], infos=[(zi, b"echo")])
    assert validate_zip(zp)["files"][0]["path"] == "project/ok.sh"


def test_reject_directory_entry(tmp_path):
    zp = tmp_path / "evil.zip"
    with zipfile.ZipFile(zp, "w") as zf:
        zf.writestr("project/", b"")
        zf.writestr("project/a.txt", b"x")
        zf.writestr("manifest.json", json.dumps(base_manifest([mf("project/a.txt", b"x")])))
    with pytest.raises(UnsafeZipError, match="directory"):
        validate_zip(zp)


def test_reject_file_name_with_trailing_slash_listed_as_file(tmp_path):
    zp = craft(tmp_path / "evil.zip", [("project/a/", b"x")])
    with pytest.raises(UnsafeZipError, match="directory"):
        validate_zip(zp)


def test_reject_case_duplicates(tmp_path):
    zp = craft(tmp_path / "evil.zip", [("project/A.txt", b"1"), ("project/a.txt", b"2")])
    with pytest.raises(UnsafeZipError, match="case-insensitive"):
        validate_zip(zp)


def test_reject_file_and_directory_collision(tmp_path):
    zp = craft(tmp_path / "evil.zip", [("project/a", b"1"), ("project/a/b.txt", b"2")])
    with pytest.raises(UnsafeZipError, match="both a file and a folder"):
        validate_zip(zp)


def test_reject_encrypted_or_unknown_compression(tmp_path):
    zp = tmp_path / "evil.zip"
    with zipfile.ZipFile(zp, "w", zipfile.ZIP_BZIP2) as zf:
        zf.writestr("project/a.txt", b"x")
        zf.writestr("manifest.json", json.dumps(base_manifest([mf("project/a.txt", b"x")])))
    with pytest.raises(UnsafeZipError, match="compression"):
        validate_zip(zp)


# ---------------------------------------------------------------- reader: manifest agreement


def test_reject_unlisted_entry(tmp_path):
    zp = craft(tmp_path / "evil.zip", [("project/a.txt", b"1"), ("project/sneaky.txt", b"2")],
               files=[mf("project/a.txt", b"1")])
    with pytest.raises(UnsafeZipError, match="not listed"):
        validate_zip(zp)


def test_reject_missing_entry(tmp_path):
    zp = craft(tmp_path / "evil.zip", [("project/a.txt", b"1")],
               files=[mf("project/a.txt", b"1"), mf("project/ghost.txt", b"2")])
    with pytest.raises(UnsafeZipError, match="missing"):
        validate_zip(zp)


def test_manifest_listing_itself_is_rejected(tmp_path):
    zp = craft(tmp_path / "evil.zip", [("project/a.txt", b"1")],
               files=[mf("project/a.txt", b"1"), mf("manifest.json", b"{}")])
    with pytest.raises(UnsafeZipError, match="missing"):
        validate_zip(zp)


def test_listing_matches_case_insensitively(tmp_path):
    zp = craft(tmp_path / "ok.zip", [("project/Readme.MD", b"1")], files=[mf("project/readme.md", b"1")])
    assert validate_zip(zp)["files"][0]["path"] == "project/readme.md"


def test_reject_size_mismatch(tmp_path):
    entry = mf("project/a.txt", b"12345")
    entry["size"] = 4
    zp = craft(tmp_path / "evil.zip", [("project/a.txt", b"12345")], files=[entry])
    with pytest.raises(UnsafeZipError, match="size"):
        validate_zip(zp)


def test_reject_total_size_over_limit(tmp_path):
    zp = craft(tmp_path / "big.zip", [("project/a", b"x" * 600), ("project/b", b"y" * 600)])
    with pytest.raises(UnsafeZipError, match="total"):
        validate_zip(zp, max_total=1000)
    assert validate_zip(zp, max_total=1200)  # exactly at the limit is allowed


def test_reject_duplicate_manifest_paths(tmp_path):
    zp = craft(tmp_path / "evil.zip", [("project/a.txt", b"1")],
               files=[mf("project/a.txt", b"1"), mf("project/A.TXT", b"1")])
    with pytest.raises(UnsafeZipError, match="duplicate"):
        validate_zip(zp)


def test_reject_bad_manifest_entry_shape(tmp_path):
    for bad in (
        {"path": "project/a.txt", "size": "1", "sha256": sha(b"1"), "mtime_ns": 0, "kind": "project"},
        {"path": "project/a.txt", "size": 1, "sha256": "zz", "mtime_ns": 0, "kind": "project"},
        {"path": "project/a.txt", "size": 1, "sha256": sha(b"1"), "mtime_ns": 0, "kind": "weird"},
        {"path": "project/a.txt", "size": 1, "sha256": sha(b"1")},
    ):
        zp = craft(tmp_path / "evil.zip", [("project/a.txt", b"1")], files=[bad])
        with pytest.raises(UnsafeZipError, match="manifest"):
            validate_zip(zp)


def test_validate_accepts_empty_files_list(tmp_path):
    zp = craft(tmp_path / "ok.zip", [])
    assert validate_zip(zp)["files"] == []


# ---------------------------------------------------------------- extraction


def test_extract_hash_mismatch_cleans_staging(tmp_path):
    good, bad = mf("project/ok.txt", b"fine"), mf("project/a.txt", b"real")
    bad["sha256"] = sha(b"different")
    zp = craft(tmp_path / "evil.zip", [("project/ok.txt", b"fine"), ("project/a.txt", b"real")],
               files=[good, bad])
    manifest = validate_zip(zp)  # sizes and names are fine: only the hash lies
    staging = tmp_path / "staging"
    with pytest.raises(UnsafeZipError, match="sha256"):
        extract_verified(zp, manifest, staging)
    assert not staging.exists()


def test_extract_removes_read_only_files_on_failure(tmp_path, monkeypatch):
    import stat

    zp = craft(tmp_path / "evil.zip", [("project/.git/objects/ab/cd", b"obj"), ("project/z.txt", b"z")],
               files=[mf("project/.git/objects/ab/cd", b"obj"),
                      {**mf("project/z.txt", b"z"), "sha256": sha(b"nope")}])
    manifest = validate_zip(zp)
    staging = tmp_path / "staging"

    real_utime = os.utime

    def utime_then_readonly(path, *a, **k):
        real_utime(path, *a, **k)
        os.chmod(path, stat.S_IREAD)

    monkeypatch.setattr(os, "utime", utime_then_readonly)
    with pytest.raises(UnsafeZipError):
        extract_verified(zp, manifest, staging)
    assert not staging.exists()


def test_extract_size_mismatch_during_stream(tmp_path):
    # the central directory says 4 bytes (so validate_zip passes) but the manifest handed to extract lies
    zp = craft(tmp_path / "o.zip", [("project/a.txt", b"1234")])
    manifest = validate_zip(zp)
    manifest["files"][0]["size"] = 3
    staging = tmp_path / "staging"
    with pytest.raises(UnsafeZipError, match="size"):
        extract_verified(zp, manifest, staging)
    assert not staging.exists()


def test_extract_refuses_existing_staging_and_leaves_it(tmp_path):
    zp, manifest, _ = build_good(tmp_path)
    staging = tmp_path / "staging"
    staging.mkdir()
    (staging / "keep.txt").write_text("mine")
    with pytest.raises(FileExistsError):
        extract_verified(zp, manifest, staging)
    assert (staging / "keep.txt").read_text() == "mine"


def test_extract_rechecks_names(tmp_path):
    zp = craft(tmp_path / "o.zip", [("project/a.txt", b"1")])
    manifest = validate_zip(zp)
    manifest["files"][0]["path"] = "project/../../a.txt"
    staging = tmp_path / "staging"
    with pytest.raises(UnsafeZipError):
        extract_verified(zp, manifest, staging)
    assert not staging.exists() and not (tmp_path.parent / "a.txt").exists()


def test_extract_creates_missing_parents_for_staging(tmp_path):
    zp, manifest, data = build_good(tmp_path)
    staging = tmp_path / "deep" / "er" / "staging"
    extract_verified(zp, manifest, staging)
    assert (staging / "project" / "a.py").read_bytes() == data["project/a.py"]


def test_extract_empty_file(tmp_path):
    zp = craft(tmp_path / "o.zip", [("project/empty.txt", b"")])
    staging = tmp_path / "st"
    extract_verified(zp, validate_zip(zp), staging)
    assert (staging / "project" / "empty.txt").read_bytes() == b""


# ---------------------------------------------------------------- 8.3 aliases, corrupt input


@pytest.mark.parametrize(
    "name",
    ["GIT~1", "LONGFI~1.TXT", "AB12C3~1", "PROGRA~1", "GITIGN~1", "LONGDI~1", "git~12"],
)
def test_reject_8_3_short_names(tmp_path, name):
    with pytest.raises(UnsafeZipError, match="8.3"):
        validate_zip(_only_entry(tmp_path, f"project/{name}"))
    with pytest.raises(UnsafeZipError, match="8.3"):
        validate_zip(_only_entry(tmp_path, f"project/{name}/sub/x.txt"))


@pytest.mark.parametrize("name", ["foo.txt~", "a~b.txt", ".git", "notes~", "backup~old.txt", "tilde~1abc"])
def test_accept_names_that_only_resemble_short_names(tmp_path, name):
    zp = craft(tmp_path / "ok.zip", [(f"project/{name}", b"1")])
    assert validate_zip(zp)["files"][0]["path"] == f"project/{name}"


@pytest.mark.parametrize("name", ["project/.git.git/.git", "project/.GIT.Git/HEAD", "project/sub/.git.git",
                                  "project/a/.git.GIT/b/c.txt"])
def test_reject_a_git_git_component(tmp_path, name):
    """Ruling R50: <repo>/.git.git is where git-upload-pack's lookup goes when <repo>/.git is not a repo."""
    with pytest.raises(UnsafeZipError, match=r"\.git\.git"):
        validate_zip(_only_entry(tmp_path, name))
    with ZipBuilder(tmp_path / "o.zip") as zb:
        with pytest.raises(UnsafeZipError, match=r"\.git\.git"):
            zb.add_bytes(b"x", name, "project")


def test_reject_dir_alias_into_git_hooks(tmp_path):
    with pytest.raises(UnsafeZipError, match="8.3"):
        validate_zip(_only_entry(tmp_path, "project/GIT~1/hooks/post-checkout"))


def test_builder_rejects_short_name_alias(tmp_path):
    with ZipBuilder(tmp_path / "o.zip") as zb:
        with pytest.raises(UnsafeZipError, match="8.3"):
            zb.add_bytes(b"x", "project/LONGFI~1.TXT", "project")


def _corrupt_first_data_byte(zip_path: Path, entry: str) -> None:
    with zipfile.ZipFile(zip_path) as zf:
        zi = zf.getinfo(entry)
        off = zi.header_offset
    raw = bytearray(zip_path.read_bytes())
    nlen, elen = struct.unpack("<HH", raw[off + 26 : off + 30])
    raw[off + 30 + nlen + elen] = 0xFF  # BFINAL=1, BTYPE=3: an invalid DEFLATE block
    zip_path.write_bytes(bytes(raw))


def test_corrupt_deflate_entry_raises_unsafe(tmp_path):
    zp = craft(tmp_path / "o.zip", [("project/a.txt", b"hello world " * 200)])
    manifest = validate_zip(zp)
    _corrupt_first_data_byte(zp, "project/a.txt")
    staging = tmp_path / "st"
    with pytest.raises(UnsafeZipError, match="corrupt"):
        extract_verified(zp, manifest, staging)
    assert not staging.exists()


def test_corrupt_deflate_manifest_raises_unsafe(tmp_path):
    zp = craft(tmp_path / "o.zip", [("project/a.txt", b"hello world " * 200)])
    _corrupt_first_data_byte(zp, "manifest.json")
    with pytest.raises(UnsafeZipError, match="manifest"):
        read_manifest(zp)
    with pytest.raises(UnsafeZipError, match="manifest"):
        validate_zip(zp)


def test_non_utf8_name_with_utf8_flag_raises_unsafe(tmp_path):
    zp = craft(tmp_path / "o.zip", [("project/é.txt", b"x")])
    raw = zp.read_bytes()
    assert raw.count("é".encode()) == 2  # local + central header
    zp.write_bytes(raw.replace("é".encode(), b"\xff\xfe"))
    with pytest.raises(UnsafeZipError):
        validate_zip(zp)
    with pytest.raises(UnsafeZipError):
        read_manifest(zp)


def test_reject_name_over_255_utf16_units(tmp_path):
    with pytest.raises(UnsafeZipError, match="255"):
        validate_zip(_only_entry(tmp_path, "project/" + "\U0001f600" * 200))
    ok = "project/" + "a" * 255
    assert validate_zip(_only_entry(tmp_path, ok))["files"][0]["path"] == ok


# ---------------------------------------------------------------- open_member (ruling R3)


def test_open_member_streams_one_entry(tmp_path):
    zp, _manifest, data = build_good(tmp_path)
    with open_member(zp, "project/a.py") as f:
        chunks = []
        while chunk := f.read(7):
            chunks.append(chunk)
    assert b"".join(chunks) == data["project/a.py"]
    # Looked up case-insensitively, as validate_zip matches manifest paths to entries.
    with open_member(zp, "PROJECT/A.PY") as f:
        assert f.read() == data["project/a.py"]
    # The zip is closed afterwards: on Windows an open handle would block the delete.
    zp.unlink()
    assert not zp.exists()


def test_open_member_missing_or_unsafe_name(tmp_path):
    zp, _manifest, _data = build_good(tmp_path)
    with pytest.raises(UnsafeZipError, match="not in the zip"):
        with open_member(zp, "project/nope.py"):
            pass
    with pytest.raises(UnsafeZipError, match="unsafe entry name"):
        with open_member(zp, "project/../a.py"):
            pass
    garbage = tmp_path / "garbage.zip"
    garbage.write_bytes(b"this is not a zip file")
    with pytest.raises(UnsafeZipError, match="not a readable zip"):
        with open_member(garbage, "project/a.py"):
            pass


def test_open_member_corrupt_deflate_raises_unsafe_on_read(tmp_path):
    zp = craft(tmp_path / "o.zip", [("project/a.txt", b"hello world " * 200)])
    _corrupt_first_data_byte(zp, "project/a.txt")
    with pytest.raises(UnsafeZipError, match="corrupt"):
        with open_member(zp, "project/a.txt") as f:
            f.read()


def test_open_member_crc_mismatch_raises_unsafe(tmp_path):
    zi = zipfile.ZipInfo("project/a.bin", date_time=(2026, 1, 1, 0, 0, 0))
    zi.compress_type = zipfile.ZIP_STORED
    payload = b"0123456789" * 50
    zp = craft(tmp_path / "o.zip", [], files=[mf("project/a.bin", payload)], infos=[(zi, payload)])
    with zipfile.ZipFile(zp) as zf:
        info = zf.getinfo("project/a.bin")
    raw = bytearray(zp.read_bytes())
    nlen, elen = struct.unpack("<HH", raw[info.header_offset + 26 : info.header_offset + 30])
    raw[info.header_offset + 30 + nlen + elen] ^= 0x01  # still STORED, so only the CRC catches it
    zp.write_bytes(bytes(raw))
    with pytest.raises(UnsafeZipError, match="corrupt"):
        with open_member(zp, "project/a.bin") as f:
            while f.read(64):
                pass


def test_open_member_lets_caller_errors_through(tmp_path):
    zp, _manifest, _data = build_good(tmp_path)
    with pytest.raises(KeyError, match="caller"):
        with open_member(zp, "project/a.py") as f:
            f.read(1)
            raise KeyError("caller")
