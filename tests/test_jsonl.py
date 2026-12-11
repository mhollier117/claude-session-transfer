from __future__ import annotations

import json

import pytest

import session_transfer.jsonl as jsonl
from session_transfer.jsonl import (
    DROP_TYPES,
    KeyCollisionError,
    dumps_compact,
    rewrite_jsonl,
    rewrite_text_file,
    transform_record,
    transform_value,
    verify_jsonl,
)
from session_transfer.pathmap import PathMap

from conftest import make_session

SID = "11111111-2222-3333-4444-555555555555"
NEW_SID = "99999999-8888-7777-6666-555555555555"


@pytest.fixture
def world(machine):
    a, b = machine("a"), machine("b")
    old = a.home / "oldproj"
    new = b.home / "newproj"
    return a, old, new, PathMap([(str(old), str(new))])


def read_lines(path):
    return [json.loads(x) for x in path.read_bytes().splitlines() if x]


def test_thinking_untouched(world):
    _a, old, _new, pm = world
    block = {"type": "thinking", "thinking": f"see {old}\\a.py", "signature": f"sig {old}"}
    msg = {"content": [block, {"type": "text", "text": f"in {old}"}]}
    out = transform_value(msg, pm)
    assert out["content"][0] == block
    assert out["content"][1]["text"] != f"in {old}"
    # signature under any other dict stays too
    assert transform_value({"signature": f"{old}", "x": f"{old}"}, pm)["signature"] == f"{old}"


def test_server_blocks_untouched(world):
    _a, old, _new, pm = world
    blocks = [
        {"type": "advisor_tool_result", "encrypted_content": f"{old}", "content": f"{old}"},
        {"type": "server_tool_use", "name": "web_search", "input": {"query": f"{old}"}},
        {"type": "web_search_tool_result", "content": [{"url": f"{old}"}]},
        {"type": "mcp_tool_result", "content": f"{old}"},
        {"type": "text", "encrypted_content": f"{old}"},
    ]
    assert transform_value(blocks, pm) == blocks


def test_tool_use_and_result_mapped(world):
    _a, old, new, pm = world
    rec = {
        "message": {"content": [
            {"type": "tool_use", "id": "t", "name": "Read", "input": {"file_path": f"{old}\\a.py"}},
            {"type": "tool_result", "tool_use_id": "t", "content": f"read {old}\\a.py"},
        ]}
    }
    out = transform_value(rec, pm)
    use, res = out["message"]["content"]
    assert use["input"]["file_path"] == f"{new}\\a.py"
    assert res["content"] == f"read {new}\\a.py"


def test_trackedFileBackups_key_mapped(world):
    _a, old, new, pm = world
    rec = {"snapshot": {"trackedFileBackups": {f"{old}\\a.py": {"realParentDir": str(old)}}}}
    out = transform_value(rec, pm)
    entry = out["snapshot"]["trackedFileBackups"]
    assert list(entry) == [f"{new}\\a.py"]
    assert entry[f"{new}\\a.py"]["realParentDir"] == str(new)


def test_key_collision(world):
    _a, old, new, pm = world
    with pytest.raises(KeyCollisionError):
        transform_value({f"{old}\\a": 1, f"{new}\\a": 2}, pm)


def test_non_string_type_key(world):
    _a, old, new, pm = world
    schema = {"type": {"type": "string"}, "path": str(old)}
    assert transform_value(schema, pm) == {"type": {"type": "string"}, "path": str(new)}


def test_prefilter_skips_unrelated_lines(world, monkeypatch, tmp_path):
    a, old, _new, pm = world
    src = tmp_path / "in.jsonl"
    unrelated = b'{"type":"user","uuid":"x","message":{"content":"nothing here"}}\n'
    related = json.dumps({"type": "user", "cwd": str(old)}).encode() + b"\n"
    src.write_bytes(unrelated + related)
    calls = []
    real = json.loads
    monkeypatch.setattr(jsonl.json, "loads", lambda s, *a, **k: calls.append(s) or real(s, *a, **k))
    dst = tmp_path / "out.jsonl"
    stats = rewrite_jsonl(src, dst, pm)
    assert len(calls) == 1  # only the related line was parsed
    out = dst.read_bytes().splitlines(keepends=True)
    assert out[0] == unrelated
    assert stats.lines_in == 2 and stats.lines_out == 2 and stats.changed == 1


def test_prefilter_does_not_hide_drop_or_sid(world, tmp_path):
    _a, _old, _new, pm = world
    src = tmp_path / "in.jsonl"
    src.write_bytes(
        b'{"type": "session-owner", "x": 1}\n'
        b'{"type":"user","sessionId":"old","message":{"content":"hi"}}\n'
    )
    dst = tmp_path / "out.jsonl"
    stats = rewrite_jsonl(src, dst, pm, new_sid="new")
    assert stats.dropped == 1 and stats.lines_out == 1
    assert read_lines(dst)[0]["sessionId"] == "new"


def test_new_sid_top_level_only(world, tmp_path):
    _a, _old, _new, pm = world
    rec = {"type": "user", "sessionId": SID,
           "message": {"content": [{"type": "text", "text": '{"sessionId":"inner"}'}]},
           "nested": {"sessionId": SID}}
    out = transform_record(rec, pm, NEW_SID)
    assert out["sessionId"] == NEW_SID
    assert out["nested"]["sessionId"] == SID
    assert out["message"]["content"][0]["text"] == '{"sessionId":"inner"}'
    assert transform_record(rec, pm, None)["sessionId"] == SID


def test_dropped_types(world):
    a, old, new, pm = world
    src = make_session(a, old, SID)
    dst = src.with_name("out.jsonl")
    stats = rewrite_jsonl(src, dst, pm)
    assert stats.dropped == 3
    assert stats.lines_in == 9 and stats.lines_out == 6
    assert not any(r["type"] in DROP_TYPES for r in read_lines(dst))


def test_unchanged_lines_byte_identical(world):
    a, old, new, pm = world
    src = make_session(a, old, SID)
    dst = src.with_name("out.jsonl")
    rewrite_jsonl(src, dst, pm)
    s = [x for x in src.read_bytes().splitlines(keepends=True) if b"custom-title" in x or b"last-prompt" in x]
    d = [x for x in dst.read_bytes().splitlines(keepends=True) if b"custom-title" in x or b"last-prompt" in x]
    assert s and s == d


def test_invalid_line_copied(world, tmp_path):
    _a, old, _new, pm = world
    src = tmp_path / "in.jsonl"
    src.write_bytes(b'{"broken\n{"type":"user","cwd":"' + str(old).replace("\\", "\\\\").encode() + b'"}\n')
    dst = tmp_path / "out.jsonl"
    stats = rewrite_jsonl(src, dst, pm)
    assert stats.invalid == 1
    assert dst.read_bytes().startswith(b'{"broken\n')


def test_truncated_final_line(world, tmp_path):
    _a, old, _new, pm = world
    src = tmp_path / "in.jsonl"
    cut = ('{"type":"user","cwd":"' + str(old).replace("\\", "\\\\") + '","message":{"con').encode()
    src.write_bytes(b'{"type":"user","uuid":"a"}\n' + cut)
    dst = tmp_path / "out.jsonl"
    stats = rewrite_jsonl(src, dst, pm)
    assert dst.read_bytes().endswith(cut)
    assert stats.invalid == 1 and stats.lines_out == 2


def test_lone_surrogate_line(world, tmp_path):
    _a, old, new, pm = world
    esc = str(old).replace("\\", "\\\\")
    src = tmp_path / "in.jsonl"
    src.write_bytes(('{"type":"user","cwd":"' + esc + '","text":"\\ud800"}\n').encode())
    dst = tmp_path / "out.jsonl"
    rewrite_jsonl(src, dst, pm)
    out = dst.read_bytes()
    assert b"\\ud800" in out
    assert json.loads(out)["cwd"] == str(new)


def test_crlf_and_blank_lines_kept(world, tmp_path):
    _a, old, _new, pm = world
    src = tmp_path / "in.jsonl"
    src.write_bytes(b'{"type":"user","uuid":"a"}\r\n\n')
    dst = tmp_path / "out.jsonl"
    stats = rewrite_jsonl(src, dst, pm)
    assert dst.read_bytes() == src.read_bytes()
    assert stats.invalid == 0


def test_non_ascii_old_path_not_skipped(machine, tmp_path):
    a = machine("a")
    old = a.home / "Ünï"
    pm = PathMap([(str(old), str(a.home / "new"))])
    src = tmp_path / "in.jsonl"
    src.write_bytes(json.dumps({"cwd": str(old).replace("Ünï", "ÜNÏ")}, ensure_ascii=False).encode() + b"\n")
    dst = tmp_path / "out.jsonl"
    stats = rewrite_jsonl(src, dst, pm)
    assert stats.changed == 1


def test_verify_passes(world):
    a, old, new, pm = world
    src = make_session(a, old, SID)
    dst = src.with_name("out.jsonl")
    rewrite_jsonl(src, dst, pm, new_sid=NEW_SID)
    assert verify_jsonl(src, dst, pm, new_sid=NEW_SID) == []


def test_verify_detects_tamper(world):
    a, old, new, pm = world
    src = make_session(a, old, SID)
    dst = src.with_name("out.jsonl")
    rewrite_jsonl(src, dst, pm)
    data = dst.read_bytes()
    assert b"I should open" in data
    dst.write_bytes(data.replace(b"I should open", b"I Should open", 1))
    errs = verify_jsonl(src, dst, pm)
    assert errs and any("thinking" in e for e in errs)


def test_verify_reports_count_and_garbage_without_raising(world, tmp_path):
    a, old, new, pm = world
    src = make_session(a, old, SID)
    dst = src.with_name("out.jsonl")
    rewrite_jsonl(src, dst, pm)
    lines = dst.read_bytes().splitlines(keepends=True)
    dst.write_bytes(b"".join(lines[:-1]) + b"{garbage\n")
    errs = verify_jsonl(src, dst, pm)
    assert errs
    dst.write_bytes(b"".join(lines[:2]))
    assert any("line count" in e for e in verify_jsonl(src, dst, pm))
    assert verify_jsonl(src, tmp_path / "missing.jsonl", pm)


def test_verify_non_json_lines_equal_only_if_bytes_equal(world, tmp_path):
    _a, _old, _new, pm = world
    src = tmp_path / "s.jsonl"
    dst = tmp_path / "d.jsonl"
    src.write_bytes(b"{oops\n")
    dst.write_bytes(b"{oops\n")
    assert verify_jsonl(src, dst, pm) == []
    dst.write_bytes(b"{oopsie\n")
    assert verify_jsonl(src, dst, pm)


def test_verify_cwd_under_old_prefix_ok(machine, tmp_path):
    a = machine("a")
    old = a.home / "proj"
    pm = PathMap([(str(old), str(old / "x"))])  # new folder sits under the old one
    src = make_session(a, old, SID)
    dst = src.with_name("out.jsonl")
    rewrite_jsonl(src, dst, pm)
    assert verify_jsonl(src, dst, pm) == []


def test_dumps_compact():
    assert dumps_compact({"a": "é", "b": [1, 2]}) == '{"a":"é","b":[1,2]}\n'.encode()
    assert dumps_compact({"a": "\ud800"}) == b'{"a":"\\ud800"}\n'


def test_text_file_mapped(world, tmp_path):
    _a, old, new, pm = world
    src = tmp_path / "t.md"
    dst = tmp_path / "t2.md"
    src.write_bytes(b"\xef\xbb\xbf" + f"dir {old}\r\n".encode())
    assert rewrite_text_file(src, dst, pm) is True
    assert dst.read_bytes() == b"\xef\xbb\xbf" + f"dir {new}\r\n".encode()


def test_binary_file_copied(world, tmp_path):
    _a, old, _new, pm = world
    src = tmp_path / "b.bin"
    dst = tmp_path / "b2.bin"
    src.write_bytes(b"\xff\xfe\x00" + str(old).encode())
    assert rewrite_text_file(src, dst, pm) is False
    assert dst.read_bytes() == src.read_bytes()


def _both(pm, data: bytes, tmp_path, new_sid=None):
    src = tmp_path / "in.jsonl"
    src.write_bytes(data)
    on, off = tmp_path / "on.jsonl", tmp_path / "off.jsonl"
    s_on = rewrite_jsonl(src, on, pm, new_sid=new_sid)
    s_off = rewrite_jsonl(src, off, pm, new_sid=new_sid, _prefilter=False)
    return on.read_bytes(), off.read_bytes(), s_on, s_off


def _esc(p) -> str:
    return str(p).replace("\\", "\\\\")


def test_prefilter_differential(machine, tmp_path):
    a = machine("a")
    new = a.home / "newproj"
    K, DOTI = "K", "İ"
    plain = b'{"type":"user","uuid":"x","message":{"content":"nothing"}}\n'
    ansi = b'{"type":"user","message":{"content":"\\u001b[0m done"}}\n'
    cases = []  # (old folder name, lines, new_sid)
    old = a.home / "oldproj"
    cases.append(("oldproj", [
        plain, ansi, b"\n", b'{"a":1}\r\n',
        ('{"cwd":"' + _esc(old).replace("oldproj", "old\u0070roj") + '"}\n').encode(),  # escaped letter
        b'{"type":"session\\u002downer","a":1}\n',  # escaped drop type
        b'{"session\\u0049d":"old","x":1}\n',  # escaped sessionId key
        b'{"a":{"b":1}',  # unterminated final line, no newline
    ], NEW_SID))
    low = a.home / "kit"
    cases.append(("kit", [
        plain, ('{"cwd":"' + _esc(low).replace("kit", K + "it") + '"}\n').encode("utf-8"),
    ], None))
    cases.append(("Kit", [
        plain, ('{"cwd":"' + _esc(a.home / "kit") + '"}\n').encode("utf-8"),
    ], None))
    cases.append((DOTI + "x", [
        plain, ('{"cwd":"' + _esc(a.home / "ix") + '"}\n').encode("utf-8"),
    ], None))
    cases.append(("proj", [plain, ('{"cwd":"' + _esc(a.home / "PROJ") + '"}\n').encode()], None))
    for name, lines, sid in cases:
        pm = PathMap([(str(a.home / name), str(new))])
        on, off, s_on, s_off = _both(pm, b"".join(lines), tmp_path, sid)
        assert on == off, name
        assert s_on == s_off, name


def test_identity_pair_shadows_in_rewrite(machine, tmp_path):
    a = machine("a")
    old = a.home / "projects" / "A"
    new = a.home / "projects" / "B"
    mem = old / "memory"
    pm = PathMap([(str(mem), str(mem)), (str(old), str(new))])
    assert pm and pm.pairs == [(str(old), str(new))]
    lines = [
        b'{"cwd":"' + _esc(old).encode() + b'","a":1}\n',
        b'{"file":"' + _esc(mem / "x.md").encode() + b'"}\n',
        b'{"text":"' + (str(mem) + "/x.md").replace("\\", "/").encode() + b'"}\n',
        b'{"text":"nothing here"}\n',
    ]
    on, off, s_on, s_off = _both(pm, b"".join(lines), tmp_path)
    assert on == off and s_on == s_off
    out = on.decode().splitlines()
    assert out[0] == '{"cwd":"' + _esc(new) + '","a":1}'
    assert out[1] == lines[1].decode().rstrip("\n")  # memory path untouched
    assert out[2] == lines[2].decode().rstrip("\n")
    assert out[3] == lines[3].decode().rstrip("\n")


def test_prefilter_invalid_counts_parsed_lines_only(world, tmp_path):
    _a, _old, _new, pm = world
    # an unterminated final line is always parsed, so it is counted
    _on, _off, s_on, _ = _both(pm, b'{"a":1}\n{"a":{"b":1}', tmp_path)
    assert s_on.invalid == 1
    # a broken mid-file line ending in "}\n" may be skipped: bytes stay identical, count may differ
    data = b'{"a":{"b":1}\n{"a":1}\n'
    on, off, _s_on, _s_off = _both(pm, data, tmp_path)
    assert on == off == data


def test_verify_detects_uuid_change(world):
    a, old, _new, pm = world
    src = make_session(a, old, SID)
    dst = src.with_name("out.jsonl")
    rewrite_jsonl(src, dst, pm)
    data = dst.read_bytes()
    assert b'"uuid":"u-2"' in data
    dst.write_bytes(data.replace(b'"uuid":"u-2"', b'"uuid":"u-9"', 1))
    assert any("uuid" in e for e in verify_jsonl(src, dst, pm))
