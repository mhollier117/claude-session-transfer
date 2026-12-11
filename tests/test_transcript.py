from __future__ import annotations

import json
import os
import re
import shutil
from datetime import UTC, datetime
from pathlib import Path

import pytest

from session_transfer.env import encode_folder_name, lp
from session_transfer.transcript import (
    CutPoint,
    external_candidates,
    export_tail_uuids,
    find_cut,
    find_sessions,
    is_human_queued_command,
    is_real_user_prompt,
    iter_records,
    launch_cwd,
    list_sessions,
    mcp_servers_used,
    message_uuids,
    session_title,
    write_cut_copy,
)
import session_transfer.transcript as transcript_mod

from conftest import make_session

TS = "2026-12-10T10:00:00.000Z"


def user(uuid, pid, content="hello", parent=None, **extra):
    rec = {"type": "user", "uuid": uuid, "parentUuid": parent, "timestamp": TS,
           "message": {"role": "user", "content": content}}
    if pid is not None:
        rec["promptId"] = pid
    rec.update(extra)
    return rec


def tool_result(uuid, pid, tool_id="t1"):
    return user(uuid, pid, [{"type": "tool_result", "tool_use_id": tool_id, "content": "ok"}])


def assistant(uuid, blocks=None, parent=None):
    return {"type": "assistant", "uuid": uuid, "parentUuid": parent, "timestamp": TS,
            "message": {"role": "assistant",
                        "content": blocks if blocks is not None else [{"type": "text", "text": "hi"}]}}


def tool_use(name, tool_id="t1", **inp):
    return {"type": "tool_use", "id": tool_id, "name": name, "input": inp}


def raw_lines(path: Path) -> list[bytes]:
    return path.read_bytes().splitlines(keepends=True)


# A background-task completion notice, as Claude Code records it (copied from a real transcript).
def notice_text(tool_use_id: str = "toolu_015dy") -> str:
    return (f"<task-notification>\n<task-id>a19ffd30662199308</task-id>\n<tool-use-id>{tool_use_id}</tool-use-id>\n"
            "<status>completed</status>\n<summary>Agent \"Builder check\" finished</summary>\n</task-notification>")


NOTICE = notice_text()
EXPORT_COMMAND = ("<command-message>session-transfer:session-export</command-message>\n"
                  "<command-name>/session-transfer:session-export</command-name>\n<command-args></command-args>")


def notice(uuid, pid, parent=None, tool_use_id="toolu_015dy", **extra):
    """A task-notification user record: it starts a turn (its own promptId) like a typed prompt. It names
    the tool_use that started the background task."""
    return user(uuid, pid, notice_text(tool_use_id), parent, promptSource="system",
                origin={"kind": "task-notification", "producer": "session-task"}, **extra)


def queued(uuid, text="export this", parent=None, ts=TS, human=True):
    """A message the user typed while Claude was working (copied from a real transcript): an attachment
    with no promptId, stamped when it was typed. Without human, a hook's queued task notification."""
    att = {"type": "queued_command", "prompt": text, "source_uuid": f"src-{uuid}", "delivery_id": f"d-{uuid}",
           "timestamp": ts}
    if human:
        att.update(commandMode="prompt", origin={"kind": "human"}, humanTurn=True)
    else:
        att.update(commandMode="task-notification", rowSource="hook", isMeta=True)
    return {"type": "attachment", "uuid": uuid, "parentUuid": parent, "isSidechain": False, "timestamp": ts,
            "attachment": att}


def queued_notice(uuid, tool_use_id, parent=None, ts=TS):
    """A completion notice delivered into the running turn: a queued_command of origin task-notification."""
    att = {"type": "queued_command", "prompt": notice_text(tool_use_id), "commandMode": "task-notification",
           "origin": {"kind": "task-notification"}, "timestamp": ts}
    return {"type": "attachment", "uuid": uuid, "parentUuid": parent, "isSidechain": False, "timestamp": ts,
            "attachment": att}


def inbox_reply(uuid, pid, parent=None, ts=TS):
    """A reply the user sent through the Plannotator Inbox: a plugin-origin user record with its own turn."""
    return user(uuid, pid, "This is a user reply from Plannotator Inbox: go with option B.", parent,
                origin={"kind": "plugin", "name": "plannotator"}, promptSource="system", timestamp=ts)


def skill_call(uuid, skill="session-transfer:session-export", parent=None):
    return assistant(uuid, [{"type": "text", "text": "Using session-export."},
                            tool_use("Skill", tool_id=f"toolu_{uuid}", skill=skill)], parent=parent)


def sess(machine, tmp_path, records, sid="s1"):
    env = machine("alice")
    return env, make_session(env, tmp_path / "proj", sid, records)


# ---------------------------------------------------------------- sessions / records


def test_find_sessions_multiple_folders(machine, tmp_path):
    env = machine("alice")
    a = make_session(env, tmp_path / "one", "sid-1", [user("u1", "p1")])
    b = make_session(env, tmp_path / "two", "sid-1", [user("u1", "p1")])
    make_session(env, tmp_path / "two", "other", [user("u1", "p1")])
    found = find_sessions(env.claude_dir, "sid-1")
    assert sorted(s.transcript for s in found) == sorted([a, b])
    for s in found:
        assert s.sid == "sid-1"
        assert s.project_dir == s.transcript.parent
        assert s.session_dir == s.project_dir / "sid-1"
    assert find_sessions(env.claude_dir, "missing") == []
    assert find_sessions(env.claude_dir, "..\\x") == []


def test_iter_records_numbers_bytes_and_bad_lines(tmp_path):
    p = tmp_path / "t.jsonl"
    p.write_bytes(b'{"a":1}\nnot json\n[1,2]\n\n{"b":2}\n{"half":')
    out = list(iter_records(p))
    assert [n for n, _, _ in out] == [0, 1, 2, 3, 4, 5]
    assert out[0][1] == b'{"a":1}\n' and out[0][2] == {"a": 1}
    assert out[1][2] is None and out[2][2] is None and out[3][2] is None
    assert out[4][2] == {"b": 2}
    assert out[5][1] == b'{"half":' and out[5][2] is None


def test_launch_cwd_prefers_matching_folder(tmp_path):
    here = tmp_path / "here"
    other = tmp_path / "elsewhere"
    p = tmp_path / "t.jsonl"
    recs = [{"type": "x"}, {"cwd": str(other)}, {"cwd": str(here)}, {"cwd": str(other)}]
    p.write_text("\n".join(json.dumps(r) for r in recs) + "\n", encoding="utf-8")
    assert launch_cwd(p, encode_folder_name(str(here))) == (str(here), True)
    assert launch_cwd(p, "no-match") == (str(other), False)
    empty = tmp_path / "e.jsonl"
    empty.write_text('{"type":"x"}\n', encoding="utf-8")
    assert launch_cwd(empty, "x") == (None, False)


def test_is_real_user_prompt():
    assert is_real_user_prompt(user("u", "p", "hi"))
    assert is_real_user_prompt(user("u", "p", [{"type": "text", "text": "hi"}]))
    assert is_real_user_prompt(user("u", "p", [{"type": "image"}, {"type": "text", "text": "hi"}]))
    assert not is_real_user_prompt(user("u", "p", ""))
    assert not is_real_user_prompt(user("u", "p", []))
    assert not is_real_user_prompt(user("u", "p", [{"type": "image"}]))
    assert not is_real_user_prompt(tool_result("u", "p"))
    assert not is_real_user_prompt(user("u", "p", [{"type": "text", "text": "x"},
                                                   {"type": "tool_result", "tool_use_id": "t"}]))
    for flag in ("isMeta", "isCompactSummary", "isVisibleInTranscriptOnly", "isSidechain"):
        assert not is_real_user_prompt(user("u", "p", "hi", **{flag: True}))
    assert not is_real_user_prompt(assistant("a"))
    assert not is_real_user_prompt({"type": "user", "message": "nope"})
    # R33: a background-task completion notice is not a human prompt, as a string or a first text block.
    assert not is_real_user_prompt(notice("u", "p"))
    assert not is_real_user_prompt(user("u", "p", NOTICE))
    assert not is_real_user_prompt(user("u", "p", [{"type": "text", "text": NOTICE}]))
    assert not is_real_user_prompt(user("u", "p", [{"type": "text", "text": NOTICE},
                                                   {"type": "text", "text": "more"}]))
    # Real notices also carry origin.kind "task-notification"; that alone is enough.
    assert not is_real_user_prompt(user("u", "p", "done", origin={"kind": "task-notification"}))
    assert is_real_user_prompt(user("u", "p", "hi", origin={"kind": "human"}, promptSource="typed"))
    # R40: an origin other than "human" (a plugin ran /reload-plugins) is not a human prompt; no origin is.
    assert not is_real_user_prompt(user("u", "p", "<command-name>/reload-plugins</command-name>",
                                        origin={"kind": "plugin", "name": "plannotator"}))
    assert is_real_user_prompt(user("u", "p", "hi", origin={}))
    assert is_real_user_prompt(user("u", "p", "hi"))
    # A typed prompt that only mentions the tag is still one.
    assert is_real_user_prompt(user("u", "p", "what does <task-notification> mean?"))
    assert is_real_user_prompt(user("u", "p", [{"type": "text", "text": "hi"}, {"type": "text", "text": NOTICE}]))


# ---------------------------------------------------------------- cut


def test_cut_before_last_prompt(machine, tmp_path):
    _, p = sess(machine, tmp_path, [
        user("p1", "A", "first"),
        assistant("a1", parent="p1"),
        user("p2", "B", "export please", parent="a1"),
        assistant("a2", [tool_use("Bash", command="x")], parent="p2"),
    ])
    cut = find_cut(p, "last-prompt")
    assert cut == CutPoint(keep_lines=2, cut_after_uuid="a1", export_prompt_uuid="p2", export_prompt_id="B")


def test_cut_turn_with_skill_body_and_tool_results(machine, tmp_path):
    _, p = sess(machine, tmp_path, [
        {"type": "file-history-snapshot", "messageId": "p1", "snapshot": {"trackedFileBackups": {}}},
        user("p1", "A", "first"),
        assistant("a1", parent="p1"),
        user("p2", "B", "export please", parent="a1"),
        assistant("a2", [tool_use("Skill", skill="x")], parent="p2"),
        user("m1", "B", "skill body", parent="a2", isMeta=True),
        tool_result("r1", "B"),
        {"type": "queue-operation", "operation": "enqueue", "content": "also do y"},
        {"type": "attachment", "uuid": "att1", "attachment": {"type": "queued_command"}},
        assistant("a3", parent="r1"),
    ])
    cut = find_cut(p, "last-prompt")
    assert cut.keep_lines == 3
    assert cut.export_prompt_uuid == "p2"
    assert cut.export_prompt_id == "B"
    assert cut.cut_after_uuid == "a1"


def test_cut_fallback_without_promptId(machine, tmp_path):
    _, p = sess(machine, tmp_path, [
        user("p1", None, "first"),
        assistant("a1", [tool_use("Read", file_path="x")], parent="p1"),
        user("r1", None, [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}], parent="a1"),
        assistant("a2", parent="r1"),
        user("p2", None, "second", parent="a2"),
        assistant("a3", parent="p2"),
        user("m1", None, "meta", parent="a3", isMeta=True),
    ])
    cut = find_cut(p, "last-prompt")
    assert cut == CutPoint(keep_lines=4, cut_after_uuid="a2", export_prompt_uuid="p2", export_prompt_id=None)


def test_cut_nothing(machine, tmp_path):
    _, p = sess(machine, tmp_path, [user("p1", "A"), assistant("a1", parent="p1")])
    with pytest.raises(ValueError, match="nothing to export"):
        find_cut(p, "last-prompt")
    _, empty = sess(machine, tmp_path, [], sid="empty")
    with pytest.raises(ValueError, match="nothing to export"):
        find_cut(empty, "end")


def test_cut_nothing_when_only_non_conversation_records_precede(machine, tmp_path):
    _, p = sess(machine, tmp_path, [
        {"type": "file-history-snapshot", "messageId": "p1", "snapshot": {"trackedFileBackups": {}}},
        user("p1", "A"),
        assistant("a1", parent="p1"),
    ])
    with pytest.raises(ValueError, match="nothing to export"):
        find_cut(p, "last-prompt")


def test_cut_end_and_half_written_line(machine, tmp_path):
    _, p = sess(machine, tmp_path, [user("p1", "A"), assistant("a1", parent="p1")])
    with open(p, "ab") as f:
        f.write(b'{"type":"assistant","uuid":"a2","mess')
    cut = find_cut(p, "end")
    assert cut.keep_lines == 2
    assert cut.cut_after_uuid == "a1"
    assert cut.export_prompt_uuid is None and cut.export_prompt_id is None
    dst = tmp_path / "cut.jsonl"
    assert write_cut_copy(p, dst, cut) == 2
    data = dst.read_bytes()
    assert data.endswith(b"\n") and b"a2" not in data
    # half line also ignored when it would be the last prompt
    with open(p, "ab") as f:
        f.write(b'age":{}}')  # now complete JSON-ish but no trailing newline
    assert find_cut(p, "end").keep_lines == 2


def test_cut_half_written_line(machine, tmp_path):
    _, p = sess(machine, tmp_path, [
        user("p1", "A"), assistant("a1", parent="p1"), user("p2", "B", parent="a1"),
    ])
    with open(p, "ab") as f:
        f.write(b'{"type":"user","uuid":"p3","promptId":"C","mess')
    cut = find_cut(p, "last-prompt")
    assert cut.export_prompt_uuid == "p2" and cut.keep_lines == 2


def test_cut_unknown_mode(machine, tmp_path):
    _, p = sess(machine, tmp_path, [user("p1", "A")])
    with pytest.raises(ValueError):
        find_cut(p, "bogus")


# R33: the cut is anchored to the turn that invoked the export skill.
B_TURN_START = CutPoint(keep_lines=2, cut_after_uuid="a1", export_prompt_uuid="p2", export_prompt_id="B")


@pytest.mark.parametrize("skill", ["session-transfer:session-export", "session-export",
                                   "Session-Transfer:SESSION-EXPORT"])
def test_cut_anchored_to_export_skill_tool_use(machine, tmp_path, skill):
    _, p = sess(machine, tmp_path, [
        user("p1", "A", "fix the bug"),
        assistant("a1", parent="p1"),
        user("p2", "B", "export this session for Bob", parent="a1"),
        skill_call("a2", skill, parent="p2"),
        user("m1", "B", "skill body", parent="a2", isMeta=True),
        tool_result("r1", "B", tool_id="toolu_a2"),
        assistant("a3", [tool_use("PowerShell", tool_id="t3", command="st.py export --dry-run")], parent="r1"),
        tool_result("r2", "B", tool_id="t3"),
        assistant("a4", parent="r2"),
        notice("n1", "C", parent="a4"),  # a background task finishes: a new turn
        assistant("a5", parent="n1"),
        assistant("a6", [tool_use("PowerShell", tool_id="t6", command="st.py export")], parent="a5"),
    ])
    assert find_cut(p, "last-prompt") == B_TURN_START


def test_cut_anchored_to_command_tag(machine, tmp_path):
    _, p = sess(machine, tmp_path, [
        user("p1", "A", "fix the bug"),
        assistant("a1", parent="p1"),
        user("p2", "B", EXPORT_COMMAND, parent="a1"),
        user("m1", "B", "skill body", parent="p2", isMeta=True),
        assistant("a2", [tool_use("PowerShell", tool_id="t2", command="st.py export --dry-run")], parent="m1"),
        tool_result("r1", "B", tool_id="t2"),
        assistant("a3", [{"type": "text", "text": "Which folder?"}], parent="r1"),
        user("p3", "C", "the Desktop", parent="a3"),
        assistant("a4", parent="p3"),
    ])
    assert find_cut(p, "last-prompt") == B_TURN_START
    # The tag inside text blocks, without the slash, in another case.
    _, p = sess(machine, tmp_path, [
        user("p1", "A", "fix the bug"),
        assistant("a1", parent="p1"),
        user("p2", "B", [{"type": "text", "text": "<COMMAND-NAME>session-export</COMMAND-NAME>"}], parent="a1"),
        assistant("a2", parent="p2"),
        notice("n1", "C", parent="a2"),
        assistant("a3", parent="n1"),
    ], sid="s2")
    assert find_cut(p, "last-prompt") == B_TURN_START


def test_cut_survives_chat_reply_during_export(machine, tmp_path):
    _, p = sess(machine, tmp_path, [
        user("p1", "A", "fix the bug"),
        assistant("a1", parent="p1"),
        user("p2", "B", "export this session", parent="a1"),
        skill_call("a2", parent="p2"),
        user("m1", "B", "skill body", parent="a2", isMeta=True),
        assistant("a3", [{"type": "text", "text": "Leave out node_modules?"}], parent="m1"),
        user("p3", "D", "yes, leave it out", parent="a3"),  # answered in the chat: a new turn
        assistant("a4", [tool_use("PowerShell", tool_id="t4", command="st.py export --no-node-modules")],
                  parent="p3"),
        tool_result("r1", "D", tool_id="t4"),
        assistant("a5", parent="r1"),
    ])
    assert find_cut(p, "last-prompt") == B_TURN_START


def test_cut_fallback_ignores_task_notification(machine, tmp_path):
    _, p = sess(machine, tmp_path, [
        user("p1", "A", "fix the bug"),
        assistant("a1", parent="p1"),
        user("p2", "B", "now export it", parent="a1"),
        assistant("a2", [tool_use("PowerShell", tool_id="t2", command="st.py export")], parent="p2"),
        tool_result("r1", "B", tool_id="t2"),
        assistant("a3", parent="r1"),
        notice("n1", "C", parent="a3"),
        assistant("a4", parent="n1"),
    ])
    assert find_cut(p, "last-prompt") == B_TURN_START
    # Without promptIds the notice is passed over the same way.
    _, p = sess(machine, tmp_path, [
        user("p1", None, "fix the bug"),
        assistant("a1", parent="p1"),
        user("p2", None, "now export it", parent="a1"),
        assistant("a2", parent="p2"),
        user("n1", None, NOTICE, parent="a2"),
        assistant("a3", parent="n1"),
    ], sid="s2")
    assert find_cut(p, "last-prompt") == CutPoint(2, "a1", "p2", None)


def test_cut_last_export_invocation_wins(machine, tmp_path):
    """An earlier export, more work, then a second export: the cut is at the second one."""
    _, p = sess(machine, tmp_path, [
        user("p1", "A", EXPORT_COMMAND),
        assistant("a1", parent="p1"),
        user("p2", "B", "more work", parent="a1"),
        assistant("a2", parent="p2"),
        user("p3", "C", "export again", parent="a2"),
        skill_call("a3", parent="p3"),
        user("p4", "D", "yes", parent="a3"),
        assistant("a4", parent="p4"),
    ])
    assert find_cut(p, "last-prompt") == CutPoint(4, "a2", "p3", "C")


def test_cut_ignores_tag_quoted_by_notice_or_meta(machine, tmp_path):
    """A notice or a skill body that quotes the command tag (a subagent's report, the skill text) is not
    an export invocation; nor is another skill, or a sidechain record."""
    _, p = sess(machine, tmp_path, [
        user("p1", "A", "fix the bug"),
        assistant("a1", parent="p1"),
        user("p2", "B", "review the export skill", parent="a1"),
        assistant("a2", [tool_use("Skill", tool_id="t2", skill="session-export-helper")], parent="p2"),
        user("m1", "B", f"skill body quoting {EXPORT_COMMAND}", parent="a2", isMeta=True),
        assistant("a3", parent="m1"),
        user("n1", "C", f"{NOTICE}\nThe report says: {EXPORT_COMMAND}", parent="a3"),
        assistant("a4", parent="n1"),
        user("s1", "C", EXPORT_COMMAND, parent="a4", isSidechain=True),
        {**skill_call("s2", parent="s1"), "isSidechain": True},
    ])
    assert find_cut(p, "last-prompt") == B_TURN_START  # the fallback: the last human prompt


def test_cut_skill_call_without_prompt_ids(machine, tmp_path):
    """Older transcripts carry no promptId: the export turn starts at the last human prompt before the call."""
    _, p = sess(machine, tmp_path, [
        user("p1", None, "fix the bug"),
        assistant("a1", parent="p1"),
        user("p2", None, "export this", parent="a1"),
        skill_call("a2", parent="p2"),
        tool_result("r1", None, tool_id="toolu_a2"),
        assistant("a3", [{"type": "text", "text": "Leave out node_modules?"}], parent="r1"),
        user("p3", None, "yes", parent="a3"),
        assistant("a4", parent="p3"),
    ])
    assert find_cut(p, "last-prompt") == CutPoint(2, "a1", "p2", None)


def test_is_human_queued_command():
    assert is_human_queued_command(queued("q"))
    assert not is_human_queued_command(queued("q", human=False))  # a hook's queued task notification
    only_flag = queued("q")
    del only_flag["attachment"]["origin"]
    assert is_human_queued_command(only_flag)  # humanTurn alone
    plugin = queued("q")
    plugin["attachment"]["origin"] = {"kind": "plugin"}
    assert not is_human_queued_command(plugin)
    assert not is_human_queued_command({**queued("q"), "isSidechain": True})
    assert not is_human_queued_command({"type": "attachment", "attachment": {"type": "queued_command"}})
    assert not is_human_queued_command(user("u", "p", "hi"))


def mid_turn_records() -> list[dict]:
    """Turn B does real work; mid-turn the user types "export this" (a queued_command attachment), and
    the assistant then calls the export skill within the same turn."""
    return [
        user("p1", "A", "fix the bug"),
        assistant("a1", parent="p1"),
        user("p2", "B", "refactor the parser", parent="a1"),
        assistant("a2", [tool_use("Edit", tool_id="t2", file_path="x")], parent="p2"),
        tool_result("r1", "B", tool_id="t2"),
        queued("h0", "a hook's notice", parent="r1", human=False),
        assistant("a3", [tool_use("Edit", tool_id="t3", file_path="y")], parent="h0"),
        tool_result("r2", "B", tool_id="t3"),
        queued("q1", "also keep the old API", parent="r2"),
        assistant("a4", parent="q1"),
        queued("q2", "export this for Bob", parent="a4"),
        skill_call("a5", parent="q2"),
        user("m1", "B", "skill body", parent="a5", isMeta=True),
        assistant("a6", parent="m1"),
    ]


def test_cut_at_queued_export_request_mid_turn(machine, tmp_path):
    """R38: the cut is at the last human queued message before the Skill call, so the turn's work stays."""
    _, p = sess(machine, tmp_path, mid_turn_records())
    assert find_cut(p, "last-prompt") == CutPoint(keep_lines=10, cut_after_uuid="a4", export_prompt_uuid="q2",
                                                  export_prompt_id="B")
    # The tail starts at the attachment.
    assert export_tail_uuids(p, "q2", "2026-12-10T10:30:00Z") == {"q2", "a5", "m1", "a6"}
    assert export_tail_uuids(p, "q2", None, export_prompt_id="B") == {"q2", "a5", "m1", "a6"}


def test_cut_ignores_queued_messages_of_other_turns(machine, tmp_path):
    recs = [
        user("p1", "A", "fix the bug"),
        assistant("a1", parent="p1"),
        queued("q1", "and the docs", parent="a1"),  # in turn A
        assistant("a2", parent="q1"),
        user("p2", "B", "export this", parent="a2"),
        skill_call("a3", parent="p2"),
    ]
    _, p = sess(machine, tmp_path, recs)
    assert find_cut(p, "last-prompt") == CutPoint(4, "a2", "p2", "B")
    # Without promptIds the turn starts at the human prompt, the same way.
    for r in recs:
        r.pop("promptId", None)
    _, p = sess(machine, tmp_path, recs, sid="s2")
    assert find_cut(p, "last-prompt") == CutPoint(4, "a2", "p2", None)
    recs.insert(5, queued("q2", "export this", parent="p2"))
    _, p = sess(machine, tmp_path, recs, sid="s3")
    assert find_cut(p, "last-prompt") == CutPoint(5, "p2", "q2", None)


def utc(minute: int) -> datetime:
    return datetime(2026, 12, 10, 10, minute, tzinfo=UTC)


def second_export_records() -> list[dict]:
    """A skill export at 10:05 (finished; its note says 10:10), then later work and a second export
    requested without a new Skill call."""
    return [
        user("p1", "A", "fix the bug", timestamp=at(0)),
        assistant("a1", parent="p1"),
        user("p2", "B", "export this", parent="a1", timestamp=at(5)),
        {**skill_call("a2", parent="p2"), "timestamp": at(5)},
        user("p3", "C", "now fix the other bug", parent="a2", timestamp=at(20)),
        {**assistant("a3", [tool_use("Edit", tool_id="t3", file_path="x")], parent="p3"), "timestamp": at(21)},
        user("p4", "D", "export it again", parent="a3", timestamp=at(30)),
        {**assistant("a4", [tool_use("PowerShell", tool_id="t4", command="st.py export")], parent="p4"),
         "timestamp": at(31)},
    ]


def test_cut_ignores_finished_export_invocations(machine, tmp_path):
    """R39: an invocation stamped at or before the newest export note belongs to an export that already
    ran; the second export falls back to the last human prompt and keeps the work in between."""
    _, p = sess(machine, tmp_path, second_export_records())
    assert find_cut(p, "last-prompt") == CutPoint(2, "a1", "p2", "B")  # no note: the skill call anchors
    assert find_cut(p, "last-prompt", ignore_before=utc(10)) == CutPoint(6, "a3", "p4", "D")
    assert find_cut(p, "last-prompt", ignore_before=utc(5)) == CutPoint(6, "a3", "p4", "D")  # at: ignored
    assert find_cut(p, "last-prompt", ignore_before=utc(4)) == CutPoint(2, "a1", "p2", "B")
    # A new invocation after the note anchors as usual (a chat reply after it does not move the cut);
    # so does the slash command.
    recs = second_export_records() + [{**skill_call("a5", parent="a4"), "timestamp": at(32)},
                                      user("p5", "E", "yes", parent="a5", timestamp=at(33))]
    _, p = sess(machine, tmp_path, recs, sid="s2")
    assert find_cut(p, "last-prompt", ignore_before=utc(10)) == CutPoint(6, "a3", "p4", "D")
    recs = second_export_records()
    recs[2] = user("p2", "B", EXPORT_COMMAND, parent="a1", timestamp=at(5))
    del recs[3]
    _, p = sess(machine, tmp_path, recs, sid="s3")
    assert find_cut(p, "last-prompt") == CutPoint(2, "a1", "p2", "B")
    assert find_cut(p, "last-prompt", ignore_before=utc(10)) == CutPoint(5, "a3", "p4", "D")
    # An invocation without a time cannot be shown to be new: with a note, it is passed over.
    recs = second_export_records()
    del recs[3]["timestamp"]
    _, p = sess(machine, tmp_path, recs, sid="s4")
    assert find_cut(p, "last-prompt", ignore_before=utc(10)) == CutPoint(6, "a3", "p4", "D")
    assert find_cut(p, "last-prompt") == CutPoint(2, "a1", "p2", "B")


def test_write_cut_copy_keeps_title(machine, tmp_path):
    records = [
        user("p1", "A"),
        assistant("a1", parent="p1"),
        user("p2", "B", parent="a1"),
        assistant("a2", parent="p2"),
        {"type": "custom-title", "customTitle": "Old", "sessionId": "s1"},
        {"type": "custom-title", "customTitle": "Newest", "sessionId": "s1"},
        {"type": "ai-title", "aiTitle": "AI"},
        {"type": "agent-name", "agentName": "bob"},
        {"type": "tag", "tag": "t"},
        {"type": "mode", "mode": "x"},
    ]
    _, p = sess(machine, tmp_path, records)
    cut = find_cut(p, "last-prompt")
    dst = tmp_path / "out" / "cut.jsonl"
    dst.parent.mkdir()
    n = write_cut_copy(p, dst, cut)
    src_lines = raw_lines(p)
    out = raw_lines(dst)
    assert n == len(out) == 2 + 4
    assert out[:2] == src_lines[:2]  # byte for byte
    assert out[2] == src_lines[5]    # last custom-title, not the older one
    assert out[3] == src_lines[6]
    assert out[4] == src_lines[7]
    assert out[5] == src_lines[8]
    assert b"Old" not in dst.read_bytes()


def test_write_cut_copy_drops_dangling_last_prompt(machine, tmp_path):
    records = [
        user("p1", "A"),
        assistant("a1", parent="p1"),
        {"type": "last-prompt", "lastPrompt": "x", "leafUuid": "a1"},
        {"type": "last-prompt", "lastPrompt": "y", "leafUuid": "a2"},
        user("p2", "B", parent="a1"),
        assistant("a2", parent="p2"),
    ]
    _, p = sess(machine, tmp_path, records)
    cut = find_cut(p, "last-prompt")
    assert cut.keep_lines == 4
    dst = tmp_path / "cut.jsonl"
    n = write_cut_copy(p, dst, cut)
    kinds = [json.loads(line) for line in raw_lines(dst)]
    assert n == len(kinds) == 3
    assert [k["type"] for k in kinds] == ["user", "assistant", "last-prompt"]
    assert kinds[2]["leafUuid"] == "a1"


def test_write_cut_copy_keeps_foreign_summary(machine, tmp_path):
    records = [
        {"type": "summary", "summary": "from an older session", "leafUuid": "elsewhere"},
        user("p1", "A"),
        assistant("a1", parent="p1"),
        user("p2", "B", parent="a1"),
        assistant("a2", parent="p2"),
        {"type": "summary", "summary": "into the tail", "leafUuid": "a2"},
    ]
    _, p = sess(machine, tmp_path, records)
    cut = find_cut(p, "last-prompt")
    dst = tmp_path / "cut.jsonl"
    write_cut_copy(p, dst, cut)
    out = raw_lines(dst)
    assert out == raw_lines(p)[:3]
    assert json.loads(out[0])["leafUuid"] == "elsewhere"


# ---------------------------------------------------------------- uuids, tail, title, mcp


def test_message_uuids(machine, tmp_path):
    _, p = sess(machine, tmp_path, [user("p1", "A"), {"type": "queue-operation"}, assistant("a1")])
    assert message_uuids(p) == {"p1", "a1"}


def test_export_tail(machine, tmp_path):
    _, p = sess(machine, tmp_path, [
        user("p1", "A"),
        assistant("a1", parent="p1"),
        user("p2", "B", parent="a1"),
        assistant("a2", [tool_use("Bash", command="x")], parent="p2"),
        tool_result("r1", "B"),
        {"type": "queue-operation", "content": "x"},
        {"type": "attachment", "uuid": "att1"},
        assistant("a3", parent="r1"),
        user("p3", "C", parent="a3"),
        assistant("a4", parent="p3"),
    ])
    # A note without exported_at (older): the tail is the export prompt's promptId turn.
    assert export_tail_uuids(p, "p2", None, export_prompt_id="B") == {"p2", "a2", "r1", "att1", "a3"}
    assert export_tail_uuids(p, "nope", None, export_prompt_id="B") == set()
    # last turn runs to the end
    assert export_tail_uuids(p, "p3", None, export_prompt_id="C") == {"p3", "a4"}
    # An exported_at that is not a timestamp counts as none.
    assert export_tail_uuids(p, "p2", "yesterday", export_prompt_id="B") == {"p2", "a2", "r1", "att1", "a3"}


def test_export_tail_without_promptid(machine, tmp_path):
    _, p = sess(machine, tmp_path, [
        user("p1", None), assistant("a1", parent="p1"),
        user("p2", None, parent="a1"),
        assistant("a2", [tool_use("Bash", command="x")], parent="p2"),
        user("r1", None, [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}], parent="a2"),
        user("p3", None, parent="r1"),
    ])
    assert export_tail_uuids(p, "p2", None) == {"p2", "a2", "r1"}


def at(minute: int, second: int = 0) -> str:
    return f"2026-12-10T10:{minute:02d}:{second:02d}.000Z"


EXPORTED_AT = "2026-12-10T10:08:00.000000Z"


def dialogue_records() -> list[dict]:
    """Turn A; the export turn B; a notice (C) and a chat reply (D) during the export dialogue; the
    export's own completion notice (E, stamped after exported_at); then the next human prompt (F)."""
    return [
        user("p1", "A", "fix the bug", timestamp=at(0)),
        assistant("a1", parent="p1"),
        user("p2", "B", "export this session", parent="a1", timestamp=at(5)),
        skill_call("a2", parent="p2"),
        user("m1", "B", "skill body", parent="a2", isMeta=True, timestamp=at(5)),
        tool_result("r1", "B", tool_id="toolu_a2"),
        notice("n1", "C", parent="r1", timestamp=at(6)),
        assistant("a3", [{"type": "text", "text": "Leave out node_modules?"}], parent="n1"),
        user("d1", "D", "yes, leave it out", parent="a3", timestamp=at(7)),
        assistant("a4", [tool_use("PowerShell", tool_id="t4", command="st.py export")], parent="d1"),
        tool_result("r2", "D", tool_id="t4"),
        {"type": "queue-operation", "operation": "enqueue", "content": "x"},
        assistant("a5", parent="r2"),
        notice("n2", "E", parent="a5", tool_use_id="t4", timestamp=at(9)),  # the export command's own notice
        assistant("a6", parent="n2"),
        user("p5", "F", "next: the docs", parent="a6", timestamp=at(10)),
        assistant("a7", parent="p5"),
    ]


EXPORT_DIALOGUE = {"p2", "a2", "m1", "r1", "n1", "a3", "d1", "a4", "r2", "a5", "n2", "a6"}


def test_tail_includes_dialogue_until_post_export_prompt(machine, tmp_path):
    _, p = sess(machine, tmp_path, dialogue_records())
    assert export_tail_uuids(p, "p2", EXPORTED_AT) == EXPORT_DIALOGUE
    assert export_tail_uuids(p, "p2", EXPORTED_AT, export_prompt_id="B") == EXPORT_DIALOGUE
    # Any ISO 8601 form of the same moment; a naive one is UTC.
    for same in ("2026-12-10T10:08:00+00:00", "2026-12-10T05:08:00-05:00", "2026-12-10T10:08:00"):
        assert export_tail_uuids(p, "p2", same) == EXPORT_DIALOGUE
    # A prompt stamped exactly at exported_at is still part of the dialogue; one a moment later is not.
    assert export_tail_uuids(p, "p2", "2026-12-10T10:07:00.000Z") == EXPORT_DIALOGUE
    assert export_tail_uuids(p, "p2", "2026-12-10T10:06:59.999Z") == {"p2", "a2", "m1", "r1", "n1", "a3"}
    # Time decides, not promptId: a prompt stamped before exported_at belongs to the tail.
    assert export_tail_uuids(p, "p2", "2026-12-10T10:30:00Z") == EXPORT_DIALOGUE | {"p5", "a7"}
    # Without exported_at, the old promptId rule.
    assert export_tail_uuids(p, "p2", None, export_prompt_id="B") == {"p2", "a2", "m1", "r1"}
    assert export_tail_uuids(p, "p2", None) == {"p2", "a2", "m1", "r1", "n1", "a3"}


def test_tail_ends_at_work_after_the_export(machine, tmp_path):
    """R37, R41: after exported_at the tail ends at any user record that starts a turn (whatever its
    origin) or any queued_command, except a notice for a task the tail itself started. Anything stamped
    at or before exported_at is tail."""
    head = dialogue_records()[:-4]  # up to a5, the export finished at 10:08
    own = notice("n2", "E", parent="a5", tool_use_id="t4", timestamp=at(9))
    late = [own, {**assistant("a6", parent="n2"), "timestamp": at(9)}]
    tail = EXPORT_DIALOGUE

    def tail_of(after: list[dict], sid: str) -> set[str]:
        _, p = sess(machine, tmp_path, head + after, sid=sid)
        return export_tail_uuids(p, "p2", EXPORTED_AT)

    work = [{**assistant("w1", [tool_use("Edit", tool_id="tw", file_path="x")]), "timestamp": at(12)},
            user("w2", "G", [{"type": "tool_result", "tool_use_id": "tw", "content": "ok"}], timestamp=at(12))]
    # Another task's notice after the export: later work.
    assert tail_of(late + [notice("n3", "F", tool_use_id="toolu_other", timestamp=at(11))] + work, "s1") == tail
    # A notice naming no tool_use at all.
    bare = user("n3", "F", "<task-notification>\n<task-id>x</task-id>\n</task-notification>", timestamp=at(11))
    assert tail_of(late + [bare] + work, "s2") == tail
    # A message typed while Claude was working, after the export.
    assert tail_of(late + [queued("q1", "now the docs", ts=at(11))] + work, "s3") == tail
    # ... but one typed during the export (stamped earlier, delivered later) is export dialogue.
    early = queued("q1", "thanks", ts=at(7))
    assert tail_of(late + [early] + work, "s4") == tail | {"q1", "w1", "w2"}
    # R41: origin does not matter. A Plannotator Inbox reply, a plugin's command and an automated turn
    # all start later work; so does a hook's queued notice.
    assert tail_of(late + [inbox_reply("ib", "H", ts=at(11))] + work, "s5") == tail
    plugin = user("pl", "H", "<command-name>/reload-plugins</command-name>", origin={"kind": "plugin"},
                  timestamp=at(11))
    assert tail_of(late + [plugin] + work, "s7") == tail
    assert tail_of(late + [queued("h1", human=False, ts=at(11))] + work, "s8") == tail
    # A notice delivered mid-turn ends it for another task, not for the export's own background command.
    assert tail_of(late + [queued_notice("qn", "toolu_other", ts=at(11))] + work, "s9") == tail
    assert tail_of(late + [queued_notice("qn", "t4", ts=at(11))] + work, "s10") == tail | {"qn", "w1", "w2"}
    # Meta records, tool results and assistant records never end it.
    meta = user("mt", "G", "<system-reminder>x</system-reminder>", isMeta=True, timestamp=at(11))
    assert tail_of(late + [meta] + work, "s11") == tail | {"mt", "w1", "w2"}
    assert tail_of(late + work, "s6") == tail | {"w1", "w2"}


def test_tail_ends_at_turn_start_without_prompt_ids(machine, tmp_path):
    """Older transcripts carry no promptId: a text prompt after exported_at still starts later work."""
    recs = [
        user("p1", None, "fix the bug", timestamp=at(0)),
        assistant("a1", parent="p1"),
        user("p2", None, "export this", parent="a1", timestamp=at(5)),
        assistant("a2", [tool_use("PowerShell", tool_id="t2", command="st.py export")], parent="p2"),
        user("r1", None, [{"type": "tool_result", "tool_use_id": "t2", "content": "ok"}], timestamp=at(12)),
        user("p3", None, "next", parent="r1", timestamp=at(12)),
        assistant("a3", parent="p3"),
    ]
    _, p = sess(machine, tmp_path, recs)
    assert export_tail_uuids(p, "p2", EXPORTED_AT) == {"p2", "a2", "r1"}


def test_cut_fallback_passes_over_inbox_replies(machine, tmp_path):
    """R40 still applies to the cut fallback: a plugin-origin reply is not the last human prompt."""
    _, p = sess(machine, tmp_path, [
        user("p1", "A", "fix the bug"),
        assistant("a1", parent="p1"),
        user("p2", "B", "export it", parent="a1"),
        assistant("a2", parent="p2"),
        inbox_reply("ib", "C", parent="a2"),
        assistant("a3", parent="ib"),
    ])
    assert find_cut(p, "last-prompt") == B_TURN_START


def test_tail_ends_at_undated_human_prompt(machine, tmp_path):
    """A human prompt whose time is unknown might be later work: the tail stops there (a smaller tail
    can only make the import copy rather than replace)."""
    recs = dialogue_records()
    for r in recs:
        if r.get("uuid") == "d1":
            del r["timestamp"]
    _, p = sess(machine, tmp_path, recs)
    assert export_tail_uuids(p, "p2", EXPORTED_AT) == {"p2", "a2", "m1", "r1", "n1", "a3"}
    for r in recs:
        if r.get("uuid") == "d1":
            r["timestamp"] = "not a time"
    _, p = sess(machine, tmp_path, recs, sid="s2")
    assert export_tail_uuids(p, "p2", EXPORTED_AT) == {"p2", "a2", "m1", "r1", "n1", "a3"}


def test_session_title(machine, tmp_path):
    env = machine("alice")
    sdir = tmp_path / "sdir"
    sdir.mkdir()
    p = make_session(env, tmp_path / "proj", "s1", [
        user("p1", "A"),
        {"type": "ai-title", "aiTitle": "AI one"},
        {"type": "custom-title", "customTitle": "Custom one"},
        {"type": "ai-title", "aiTitle": "AI two"},
        {"type": "custom-title", "customTitle": "Custom two"},
    ])
    assert session_title(p, sdir) == "Custom two"
    p2 = make_session(env, tmp_path / "proj", "s2", [
        user("p1", "A"), {"type": "ai-title", "aiTitle": "AI one"}, {"type": "ai-title", "aiTitle": "AI two"},
    ])
    assert session_title(p2, sdir) == "AI two"
    p3 = make_session(env, tmp_path / "proj", "s3", [user("p1", "A")])
    assert session_title(p3, sdir) is None
    (sdir / "custom-title.json").write_text(json.dumps({"customTitle": "From json"}), encoding="utf-8")
    assert session_title(p3, sdir) == "From json"
    assert session_title(p3, tmp_path / "nonexistent") is None


def test_mcp_servers_used(machine, tmp_path):
    _, p = sess(machine, tmp_path, [
        user("p1", "A"),
        assistant("a1", [
            tool_use("mcp__zeta__do_it"),
            tool_use("mcp__alpha__x__y", tool_id="t2"),
            tool_use("mcp__plugin_bifrost-agent_bifrost__go", tool_id="t3"),
            tool_use("Read", tool_id="t4", file_path="x"),
            {"type": "text", "text": "mcp__notatool__x"},
        ]),
        assistant("a2", [tool_use("mcp__zeta__again", tool_id="t5")]),
    ])
    assert mcp_servers_used(p) == ["alpha", "plugin_bifrost-agent_bifrost", "zeta"]


# ---------------------------------------------------------------- candidates


def test_candidates(machine, tmp_path):
    env = machine("alice")
    root = tmp_path / "proj"
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "out.txt").write_bytes(b"12345")
    datadir = tmp_path / "datadir"
    datadir.mkdir()
    (datadir / "a.bin").write_bytes(b"123")
    (datadir / "b.bin").write_bytes(b"1234")
    tracked = outside / "tracked.py"
    tracked.write_bytes(b"x" * 7)
    inside = root / "a.py"
    in_claude = env.claude_dir / "projects" / "x" / "y.jsonl"
    records = [
        user("p1", "A"),
        assistant("a1", [
            tool_use("Write", tool_id="t1", file_path=str(outside / "out.txt")),
            tool_use("Read", tool_id="t2", file_path=str(inside)),
            tool_use("Read", tool_id="t3", file_path=str(in_claude)),
            tool_use("Read", tool_id="t4", file_path=str(root).upper() + "\\sub\\b.py"),
            tool_use("Read", tool_id="t5", file_path=str(outside / "OUT.TXT")),
            tool_use("Bash", tool_id="t6", command='type "D:\\data\\in.csv" && echo hi'),
            tool_use("Glob", tool_id="t7", path=str(datadir), pattern="*.bin"),
            tool_use("Read", tool_id="t8", file_path="C:\\Windows\\System32\\x.dll"),
            tool_use("Read", tool_id="t9", file_path="C:\\Program Files\\App\\a.txt"),
            tool_use("PowerShell", tool_id="t10", command="Get-Content /c/zzz-nope/Dir/f.txt; ls relative\\x"),
            tool_use("Edit", tool_id="t11", file_path="relative\\only.txt"),
            tool_use("Bash", tool_id="t12", command="curl https://example.com/a/b/c.txt"),
        ]),
        {"type": "file-history-snapshot", "messageId": "p1",
         "snapshot": {"trackedFileBackups": {str(tracked): {"backupFileName": "x@v1"},
                                             str(inside): {"backupFileName": "y@v1"}}}},
        {"type": "file-history-delta", "trackingPath": "C:\\zzz-nope\\delta.txt",
         "backup": {"realParentDir": "C:\\zzz-nope"}},
    ]
    p = make_session(env, root, "s1", records)
    cands = {c.path.lower(): c for c in external_candidates(p, root, env.claude_dir)}

    out = cands[str(outside / "out.txt").lower()]
    assert (out.kind, out.size, out.written) == ("file", 5, True)
    assert out.path == str(outside / "out.txt")  # first-seen casing, Windows form
    assert "Write" in out.sources and "Read" in out.sources

    d = cands["d:\\data\\in.csv"]
    assert (d.kind, d.size, d.written) == ("missing", 0, False)
    assert d.path == "D:\\data\\in.csv"
    assert "Bash" in d.sources

    dd = cands[str(datadir).lower()]
    assert (dd.kind, dd.size, dd.written) == ("dir", 7, False)

    tr = cands[str(tracked).lower()]
    assert (tr.kind, tr.size, tr.written) == ("file", 7, True)
    assert "file-history" in tr.sources

    g = cands["c:\\zzz-nope\\dir\\f.txt"]
    assert g.path == "C:\\zzz-nope\\Dir\\f.txt" and g.kind == "missing" and not g.written
    assert cands["c:\\zzz-nope\\delta.txt"].written

    joined = " ".join(cands)
    assert str(inside).lower() not in cands
    assert str(root).lower() not in joined
    assert "projects" not in joined          # claude dir
    assert "windows" not in joined and "program files" not in joined
    assert "relative" not in joined
    assert "example.com" not in joined and "u:\\" not in joined


def test_candidates_quoted_path_with_spaces_and_trailing_punctuation(machine, tmp_path):
    env = machine("alice")
    root = tmp_path / "proj"
    p = make_session(env, root, "s1", [
        assistant("a1", [
            tool_use("Bash", tool_id="t1", command='copy "E:\\My Docs\\Plan 1.txt" F:\\out\\x.txt, then (G:\\y\\z.log).'),
        ]),
    ])
    paths = {c.path for c in external_candidates(p, root, env.claude_dir)}
    assert paths == {"E:\\My Docs\\Plan 1.txt", "F:\\out\\x.txt", "G:\\y\\z.log"}


def test_candidates_never_offer_the_project_or_its_ancestors(machine, tmp_path):
    """R34: an ancestor of the project root (or the root) would pack the project twice."""
    env = machine("alice")
    root = tmp_path / "work" / "proj"
    sibling = tmp_path / "work" / "notes.txt"
    p = make_session(env, root, "s1", [
        assistant("a1", [
            tool_use("Glob", tool_id="t1", path=str(root.parent), pattern="*"),
            tool_use("Glob", tool_id="t2", path=str(root.parent).upper() + "\\", pattern="*"),
            tool_use("Glob", tool_id="t3", path=str(tmp_path), pattern="*"),
            tool_use("Glob", tool_id="t4", path=str(root), pattern="*"),
            tool_use("Glob", tool_id="t5", path=root.drive + "\\", pattern="*"),
            tool_use("Glob", tool_id="t6", pattern="*",
                     path="/" + root.drive[0].lower() + "/" + str(root.parent)[3:].replace("\\", "/")),
            tool_use("Read", tool_id="t7", file_path=str(sibling)),
            tool_use("Glob", tool_id="t8", path=str(tmp_path / "work" / "proj-old"), pattern="*"),
        ]),
    ])
    paths = {c.path.lower() for c in external_candidates(p, root, env.claude_dir)}
    assert paths == {str(sibling).lower(), str(tmp_path / "work" / "proj-old").lower()}


def test_candidates_skip_home_ancestors_and_claude_json(machine, tmp_path):
    """Rulings R15-R17: with home given, never offer ~/.claude.json, ~/.claude.json.backup, home
    itself, an ancestor of home, or the AppData roots (their subfolders are fine)."""
    env = machine("alice")
    root = tmp_path / "proj"
    home = env.home
    docs = home / "Documents"
    docs.mkdir()
    (docs / "keep.txt").write_bytes(b"k")
    (home / ".claude.json").write_bytes(b"{}")
    roaming_x = home / "AppData" / "Roaming" / "x"
    roaming_x.mkdir(parents=True)
    records = [
        user("p1", "A"),
        assistant("a1", [
            tool_use("Edit", tool_id="t1", file_path=str(home / ".claude.json")),
            tool_use("Read", tool_id="t2", file_path=str(home / ".CLAUDE.JSON")),
            tool_use("Glob", tool_id="t3", path=str(home), pattern="*"),
            tool_use("Glob", tool_id="t4", path=str(home.parent).upper(), pattern="*"),
            tool_use("Read", tool_id="t5", file_path=str(home / ".claude.json.backup")),
            tool_use("Glob", tool_id="t7", path=str(home / "AppData"), pattern="*"),
            tool_use("Glob", tool_id="t8", path=str(home / "AppData" / "Local"), pattern="*"),
            tool_use("Glob", tool_id="t9", path=str(home / "appdata" / "roaming"), pattern="*"),
            tool_use("Glob", tool_id="t10", path=str(home / "AppData" / "LocalLow"), pattern="*"),
            tool_use("Glob", tool_id="t11", path=str(roaming_x), pattern="*"),
            tool_use("Read", tool_id="t6", file_path=str(docs / "keep.txt")),
        ]),
    ]
    p = make_session(env, root, "s1", records)

    paths = {c.path.lower() for c in external_candidates(p, root, env.claude_dir, home=home)}
    assert paths == {str(docs / "keep.txt").lower(), str(roaming_x).lower()}

    # Without home the earlier behaviour is unchanged.
    old = {c.path.lower() for c in external_candidates(p, root, env.claude_dir)}
    assert str(home / ".claude.json").lower() in old and str(home).lower() in old


def test_candidates_dir_size_cap(machine, tmp_path, monkeypatch):
    env = machine("alice")
    root = tmp_path / "proj"
    big = tmp_path / "big"
    big.mkdir()
    for i in range(5):
        (big / f"f{i}").write_bytes(b"ab")
    p = make_session(env, root, "s1", [assistant("a1", [tool_use("Glob", path=str(big), pattern="*")])])
    monkeypatch.setattr(transcript_mod, "DIR_FILE_CAP", 3)
    (c,) = external_candidates(p, root, env.claude_dir)
    assert c.kind == "dir" and "capped" in c.sources and 0 < c.size <= 10


# ---------------------------------------------------------------- list_sessions


def test_list_sessions_order(machine, tmp_path):
    env = machine("alice")
    root = tmp_path / "proj"

    def rec(ts):
        return {**user("p1", "A"), "timestamp": ts}

    make_session(env, root, "old", [rec("2026-01-01T00:00:00.000Z"), {"type": "ai-title", "aiTitle": "Old one"}])
    make_session(env, root, "new", [rec("2026-03-01T00:00:00.000Z"),
                                    {**assistant("a1"), "timestamp": "2026-03-02T00:00:00.000Z"},
                                    {"type": "custom-title", "customTitle": "New one"}])
    make_session(env, root, "mid", [rec("2026-02-01T00:00:00.000Z")])
    make_session(env, tmp_path / "unrelated", "zzz", [rec("2027-01-01T00:00:00.000Z")])
    out = list_sessions(env.claude_dir, root)
    assert [s["sid"] for s in out] == ["new", "mid", "old"]
    assert out[0]["title"] == "New one"
    assert out[0]["last_activity"] == "2026-03-02T00:00:00.000Z"
    assert out[1]["title"] is None
    assert out[2]["title"] == "Old one"
    folder = env.claude_dir / "projects" / encode_folder_name(str(root))
    assert out[0]["size"] == (folder / "new.jsonl").stat().st_size
    assert list_sessions(env.claude_dir, tmp_path / "nothing") == []


# ---------------------------------------------------------------- long paths (fix round 1, Critical 1)


def test_long_transcript_paths_go_through_lp(machine, tmp_path, legacy_long_paths):
    """A transcript path is often past 259 characters (a 200-character folder name). Without
    LongPathsEnabled (the Windows default) a plain path is silently "not found", so a session
    would look absent. Every transcript function must use \\\\?\\ paths."""
    env = machine("alice")
    launch = tmp_path / "w" / ("long-folder-name-" * 9) / "proj"
    outside = tmp_path / ("outside-long-name-" * 9) / "ref.txt"
    outside.parent.mkdir(parents=True)
    outside.write_bytes(b"reference")
    L = str(launch)
    p = make_session(env, launch, "s1", [
        user("p1", "A", cwd=L),
        assistant("a1", [tool_use("mcp__zeta__do_it"), tool_use("Read", tool_id="t2", file_path=str(outside))],
                  parent="p1"),
        {"type": "custom-title", "customTitle": "Long one"},
        user("p2", "B", parent="a1", cwd=L),
        assistant("a2", parent="p2"),
    ])
    p2 = make_session(env, launch, "s2", [user("q1", "A", cwd=L)])
    sdir2 = p2.parent / "s2"
    sdir2.mkdir()
    (sdir2 / "custom-title.json").write_text(json.dumps({"customTitle": "From json"}), encoding="utf-8")
    assert len(str(p)) >= 260 and len(str(outside)) >= 260

    legacy_long_paths()
    assert not p.is_file() and not os.path.isfile(p)  # the simulation bites plain paths...
    assert os.path.isfile(lp(p))  # ...and lets \\?\ paths through

    assert [s.transcript for s in find_sessions(env.claude_dir, "s1")] == [p]
    assert len(list(iter_records(p))) == 5
    assert message_uuids(p) == {"p1", "a1", "p2", "a2"}
    assert export_tail_uuids(p, "p2", TS) == {"p2", "a2"}
    assert export_tail_uuids(p, "p2", None, export_prompt_id="B") == {"p2", "a2"}
    assert launch_cwd(p, p.parent.name) == (L, True)
    assert session_title(p, p.parent / "s1") == "Long one"
    assert session_title(p2, sdir2) == "From json"
    assert mcp_servers_used(p) == ["zeta"]
    cut = find_cut(p, "last-prompt")
    out = outside.parent / "s1.cut.jsonl"  # long, and outside the projects folder
    assert write_cut_copy(p, out, cut) == 3
    assert os.path.isfile(lp(out))
    cands = {c.path: c for c in external_candidates(p, launch, env.claude_dir, home=env.home)}
    assert cands[str(outside)].kind == "file" and cands[str(outside)].size == len(b"reference")
    listed = list_sessions(env.claude_dir, launch)
    assert {s["sid"]: s["title"] for s in listed} == {"s1": "Long one", "s2": "From json"}


# ---------------------------------------------------------------- real data (opt-in)


@pytest.mark.realdata
@pytest.mark.skipif(os.environ.get("ST_REAL_SESSIONS") != "1", reason="set ST_REAL_SESSIONS=1 to run")
def test_cut_real_transcript(tmp_path):
    home = Path(os.environ["USERPROFILE"])
    real = (home / ".claude" / "projects" / "C--claude-code-cc-claude-improvements-importexport"
            / "0ec0c3b5-cc1f-4c77-8e23-7255942848ce.jsonl")
    if not real.is_file():
        pytest.skip("real transcript not on this machine")
    copy = tmp_path / "copy.jsonl"
    shutil.copyfile(real, copy)  # read-only on the real file; everything below uses the copy
    cut = find_cut(copy, "last-prompt")

    records: dict[int, dict] = {}
    for n, raw, obj in iter_records(copy):
        if not raw.endswith(b"\n"):
            break
        if obj is not None:
            records[n] = obj

    def text(o: dict) -> str:
        c = o["message"].get("content") if isinstance(o.get("message"), dict) else None
        if isinstance(c, str):
            return c
        if isinstance(c, list):
            return "\n".join(b.get("text", "") for b in c if isinstance(b, dict) and b.get("type") == "text")
        return ""

    def is_notice(o: dict) -> bool:
        return o.get("type") == "user" and text(o).lstrip().startswith("<task-notification>")

    # The export turn, worked out here: the turn of the last session-export invocation (a Skill call,
    # or the slash command typed by the user), else the turn of the last human prompt. A Skill call's
    # turn starts at the last message the user typed into it mid-turn, if any (R38).
    tag = re.compile(r"<command-name>/?[\w:.-]*session-export</command-name>", re.IGNORECASE)
    first_of: dict[str, int] = {}
    last_pid = None
    start: tuple[str | None, int | None] | None = None  # (promptId, line)
    queued_at: tuple[int, int] | None = None  # (first line of its turn, its line)
    for n, o in records.items():
        if o.get("isSidechain") is True:
            continue
        if is_human_queued_command(o) and last_pid is not None:
            queued_at = (first_of[last_pid], n)
        pid = o.get("promptId") if o.get("type") == "user" else None
        if pid:
            first_of.setdefault(pid, n)
            last_pid = pid
            if is_real_user_prompt(o) and tag.search(text(o)):
                start = (pid, first_of[pid])
        if o.get("type") == "assistant" and last_pid is not None:
            content = o["message"].get("content") if isinstance(o.get("message"), dict) else None
            for b in content if isinstance(content, list) else []:
                if not isinstance(b, dict) or b.get("type") != "tool_use" or b.get("name") != "Skill":
                    continue
                skill = (b.get("input") or {}).get("skill")
                if isinstance(skill, str) and skill.lower().endswith("session-export"):
                    mid = queued_at is not None and queued_at[0] == first_of[last_pid]
                    start = (last_pid, queued_at[1] if mid else first_of[last_pid])
    if start is None:
        human = [n for n, o in records.items() if is_real_user_prompt(o)]
        assert human, "no human prompt in the transcript"
        pid = records[human[-1]].get("promptId")
        start = (pid, first_of.get(pid))
    turn, line = start
    assert turn is not None, "the export turn has no promptId"

    assert cut.export_prompt_id == turn
    assert cut.keep_lines == line
    first = records[cut.keep_lines]
    assert first["uuid"] == cut.export_prompt_uuid
    assert not is_notice(first)
    if first.get("type") == "attachment":
        assert is_human_queued_command(first)  # the export was asked for mid-turn
    else:
        # The turn is a human's: its first user record that is not meta (a caveat or system reminder may
        # come first) is a human prompt, not a task notification.
        assert first["type"] == "user"
        own = [o for n, o in records.items() if n >= cut.keep_lines and o.get("type") == "user"
               and o.get("promptId") == turn and not o.get("isMeta")]
        assert own and is_real_user_prompt(own[0]) and not is_notice(own[0])
    dst = tmp_path / "cut.jsonl"
    n = write_cut_copy(copy, dst, cut)
    assert n >= cut.keep_lines - 1
    assert cut.export_prompt_uuid not in message_uuids(dst)
