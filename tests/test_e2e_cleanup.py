"""The opt-in e2e script's cleanup (tests/e2e/run_e2e.py, Task 15 fix round 1) deletes only what its run made.

Everything runs against a fake Claude dir under tmp_path; `claude` is never called (claude=None).
"""

from __future__ import annotations

import importlib.util
import json
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

_SCRIPT = Path(__file__).resolve().parent / "e2e" / "run_e2e.py"
STAMP = "20261212-101010-abcd"


@pytest.fixture(scope="module")
def e2e():
    spec = importlib.util.spec_from_file_location("run_e2e_under_test", _SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def machine(tmp_path):
    m = SimpleNamespace(claude_dir=tmp_path / "home" / ".claude", home=tmp_path / "home", temp_root=tmp_path / "Temp",
                        staging=tmp_path / "staging", temp_claude=tmp_path / "tmpclaude", tmp=tmp_path)
    for d in (m.claude_dir, m.temp_root, m.staging, m.temp_claude):
        d.mkdir(parents=True)
    return m


def touch(p: Path, text: str = "x") -> Path:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return p


def sid() -> str:
    return str(uuid.uuid4())


def make_state(m, *, sids=(), preexisting=(), parent=None, folders=None, stamp=STAMP, claude_dir=None) -> dict:
    root = m.temp_root / f"st-e2e-{stamp}"
    root.mkdir(parents=True, exist_ok=True)
    return {
        "stamp": stamp, "root": str(root), "temp_root": str(m.temp_root), "pid": None, "proc_start": None,
        "claude_dir": str(claude_dir or m.claude_dir), "home": str(m.home), "staging_root": str(m.staging),
        "temp_claude": str(m.temp_claude),
        "folders": folders or {n: str(root / n) for n in ("projA", "projB", "projC", "outside")},
        "sids": list(sids), "import_ids": [], "parent_sid": parent, "preexisting_sids": list(preexisting),
        "preexisting": {"session-transfer": True, "imports": True, "exports": True},
    }


def session_data(claude_dir: Path, s: str) -> list[Path]:
    return [touch(claude_dir / "session-env" / s / "a"), touch(claude_dir / "file-history" / s / "a"),
            touch(claude_dir / "tasks" / s / "a"), touch(claude_dir / "todos" / f"{s}-agent-{s}.json"),
            touch(claude_dir / "session-transfer" / "exports" / f"{s}-20261212.json")]


def run_transcript(e2e, m, state, key: str, s: str) -> Path:
    return touch(e2e.project_dir(m.claude_dir, state["folders"][key]) / f"{s}.jsonl", "{}\n")


# --------------------------------------------------------------------------- per-session data (Critical)


def test_the_runs_own_session_data_is_removed(e2e, machine):
    run_sid = sid()
    state = make_state(machine, sids=[run_sid])
    run_transcript(e2e, machine, state, "projA", run_sid)
    data = session_data(machine.claude_dir, run_sid)
    e2e.cleanup(state, None)
    assert not any(p.exists() for p in data)
    assert not e2e.project_dir(machine.claude_dir, state["folders"]["projA"]).exists()


def test_a_session_id_the_machine_had_before_the_run_loses_nothing(e2e, machine):
    foreign = sid()
    state = make_state(machine, sids=[foreign], preexisting=[foreign])
    data = session_data(machine.claude_dir, foreign)
    removed, problems = e2e.cleanup(state, None)
    assert all(p.exists() for p in data)
    assert any(foreign in p and "before the run" in p for p in problems)


def test_the_parent_session_is_never_deleted(e2e, machine):
    parent = sid()
    state = make_state(machine, sids=[parent], parent=parent)
    data = session_data(machine.claude_dir, parent)
    e2e.cleanup(state, None)
    assert all(p.exists() for p in data)


def test_the_session_running_the_cleanup_is_never_deleted(e2e, machine, monkeypatch):
    current = sid()
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", current.upper())
    state = make_state(machine, sids=[current])
    data = session_data(machine.claude_dir, current)
    e2e.cleanup(state, None)
    assert all(p.exists() for p in data)


def test_a_live_session_is_never_deleted(e2e, machine):
    live = sid()
    touch(machine.claude_dir / "sessions" / "4242.json", json.dumps({"pid": 4242, "sessionId": live}))
    state = make_state(machine, sids=[live])
    data = session_data(machine.claude_dir, live)
    e2e.cleanup(state, None)
    assert all(p.exists() for p in data)


def test_a_session_with_a_transcript_in_another_project_folder_is_never_deleted(e2e, machine):
    other = sid()
    state = make_state(machine, sids=[other])
    run_transcript(e2e, machine, state, "projB", other)  # the run's copy goes, the one elsewhere stays
    kept = touch(machine.claude_dir / "projects" / "C--work-real" / f"{other}.jsonl", "{}\n")
    data = session_data(machine.claude_dir, other)
    removed, problems = e2e.cleanup(state, None)
    assert kept.exists() and all(p.exists() for p in data)
    assert not e2e.project_dir(machine.claude_dir, state["folders"]["projB"]).exists()
    assert any(other in p and "C--work-real" in p for p in problems)


def test_note_sid_records_only_new_ids(e2e, machine, monkeypatch):
    parent, before, live, current, fresh = sid(), sid(), sid(), sid(), sid()
    touch(machine.claude_dir / "sessions" / "7.json", json.dumps({"pid": 7, "sessionId": live}))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", current)
    state = make_state(machine, parent=parent, preexisting=[before])
    assert [e2e.note_sid(state, s) for s in (parent, before, live, current, "not-a-uuid", None)] == [False] * 6
    assert e2e.note_sid(state, fresh.upper()) is True
    assert state["sids"] == [fresh]


def test_machine_sids_reads_every_place_a_session_id_lives(e2e, machine):
    c = machine.claude_dir
    ids = [sid() for _ in range(6)]
    touch(c / "projects" / "C--some-project" / f"{ids[0]}.jsonl")
    touch(c / "sessions" / "11.json", json.dumps({"pid": 11, "sessionId": ids[1]}))
    touch(c / "file-history" / ids[2] / "a")
    touch(c / "session-env" / ids[3] / "a")
    touch(c / "tasks" / ids[4] / "a")
    touch(c / "todos" / f"{ids[5]}-agent-{sid()}.json")
    touch(c / "file-history" / "not-a-session" / "a")
    assert e2e.machine_sids(c) >= set(ids)
    assert "not-a-session" not in e2e.machine_sids(c)


# --------------------------------------------------------------------------- run folders and stale runs (Important)


def test_a_run_folder_outside_the_work_folder_is_refused(e2e, machine):
    # Its encoded name holds st-e2e-<stamp>: encode_folder_name turns "_" into "-" too.
    outside = str(machine.tmp / "work" / f"st_e2e_{STAMP.replace('-', '_')}" / "client")
    pd = e2e.project_dir(machine.claude_dir, outside)
    assert f"st-e2e-{STAMP}" in pd.name
    user = sid()
    transcript = touch(pd / f"{user}.jsonl", "{}\n")
    data = session_data(machine.claude_dir, user)
    temp = touch(machine.temp_claude / e2e.encode_folder_name(outside) / "t")
    state = make_state(machine, sids=[user], folders={"projA": outside, "projB": "", "projC": ".",
                                                      "outside": ""})
    removed, problems = e2e.cleanup(state, None)
    assert transcript.exists() and temp.exists() and all(p.exists() for p in data)
    assert any("not inside the work folder" in p for p in problems)


def _dead_run(e2e, m, stamp: str, **kw) -> tuple[dict, Path]:
    state = make_state(m, stamp=stamp, **kw)
    pd = e2e.project_dir(m.claude_dir, state["folders"]["projA"])
    touch(pd / f"{sid()}.jsonl", "{}\n")
    e2e.save_state(state)
    return state, pd


def test_sweep_stale_uses_only_state_files_naming_this_claude_dir(e2e, machine):
    state, pd = _dead_run(e2e, machine, "20261212-111111-1111")
    e2e.sweep_stale(machine.temp_root, None, machine.tmp / "another" / ".claude")
    assert pd.exists() and Path(state["root"]).exists()
    e2e.sweep_stale(machine.temp_root, None, Path(str(machine.claude_dir).upper()))  # case does not matter
    assert not pd.exists() and not Path(state["root"]).exists()


def test_sweep_stale_refuses_a_state_naming_another_temp_root(e2e, machine):
    state, pd = _dead_run(e2e, machine, "20261212-121212-1212")
    state["temp_root"] = str(machine.tmp / "elsewhere")
    e2e.save_state(state)
    e2e.sweep_stale(machine.temp_root, None, machine.claude_dir)
    assert pd.exists()


def test_one_malformed_state_file_does_not_stop_the_sweep(e2e, machine):
    bad = make_state(machine, stamp="20261212-000000-0000")
    bad["folders"] = 5
    e2e.save_state(bad)
    good, pd = _dead_run(e2e, machine, "20261212-111111-1111")
    e2e.sweep_stale(machine.temp_root, None, machine.claude_dir)
    assert not pd.exists() and not Path(good["root"]).exists()
    assert Path(bad["root"]).exists()
