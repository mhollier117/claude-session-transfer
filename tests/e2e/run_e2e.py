"""End to end with the real Claude CLI (Task 15). Opt-in: run it by hand from the repo root.

    py -3.14 -I tests\\e2e\\run_e2e.py [--log <file>] [--cleanup-only]

It drives the real ``claude`` binary and the engine CLI (``scripts\\st.py`` with no --claude-dir, --home
or --staging-root, so the real Claude dir and default environment) and checks, printing PASS/FAIL:

1. ``claude -p`` in projA reads ``outside\\notes.txt`` (a marker) and writes hello.py.
2. Export with ``--cut end --include-external <outside>``. The original outside folder is then renamed,
   as it would not exist on machine B.
3. The original transcript is moved into the work folder, so the import sees status ``new``.
4. ``plan`` and ``import`` into projB.
5. ``claude -p --resume`` in projB recalls the marker and names projB and the relocated file.
6. Round trip: one more projB turn (it reads the relocated file and gets a code word); export from
   projB; projB's copy is moved aside and A's original restored (this machine plays machine A, which
   has no projB copy: with both copies here the planner compares the larger one, projB's, and reports
   ``identical``); import into projA, status ``incoming_extends``; resume in projA, which recalls the
   code word and names projA.
7. Import the first zip into projC with ``--session-mode copy`` and resume the new session id.
8. Clean up, in a finally block: the ``projects`` folders of projA, projB and projC, and for every
   session id of the run (copies included) ``session-env``, ``file-history``, ``todos``, ``tasks``,
   export notes; the import logs and backups and any staging folder; ``%TEMP%\\claude\\<project>``;
   the ``~/.claude.json`` project entries (through ``claude purge``, after a dry run shows that it
   would delete only this run's items); the work folder. Every removal is printed. Lines the import
   appended to ``history.jsonl`` are left in place and counted. A final sweep lists anything under
   the Claude dir whose name still holds a session id or the run's stamp.

Work folders live in ``%LOCALAPPDATA%\\Temp\\st-e2e-<stamp>\\``. The run records what it creates in
``e2e-state.json`` there as it goes; a run that was killed leaves that file, and the next run (or
``--cleanup-only``) cleans that run up first. Child ``claude`` processes get os.environ without the
variables that tie them to the session running this script.

Deletion guards. Before step 1 the run snapshots every session id the machine has (transcripts, the live
registry, file-history, session-env, tasks, todos) and the id of the session running this script. It
never records, nor deletes the data of, one of those ids or a live one. It deletes per-session data only
once no transcript of that id is left in another project folder. Run folders count only when they are
strictly inside the work folder. A stale state file is used only when its root, temp root and Claude dir
are this machine's.
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import os
import platform
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import traceback
from datetime import datetime
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
ST_PY = REPO / "scripts" / "st.py"
sys.path.insert(0, str(REPO / "scripts"))  # -I keeps the scripts folder off sys.path

from session_transfer.env import canonical_path, default_env, encode_folder_name, lp  # noqa: E402
from session_transfer.jsonl import is_skipped_block  # noqa: E402
from session_transfer.liveness import START_UNKNOWN, process_start_filetime  # noqa: E402
from session_transfer.transcript import find_sessions  # noqa: E402

# Variables that tie a child `claude` to the session running this script (notes, Task 15).
CHILD_DROP = ("CLAUDECODE", "CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_BRIDGE_SESSION_ID", "CLAUDE_CODE_CHILD_SESSION",
              "CLAUDE_CODE_MESSAGING_SOCKET", "CLAUDE_CODE_MESSAGING_TOKEN", "CLAUDE_CODE_CHILD_NOTES_DIR",
              "ST_KEEP_STAGING")
PREFIX = "st-e2e-"
STATE_FILE = "e2e-state.json"
UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
IMPORT_ID_RE = re.compile(r"\d{8}-\d{6}-[0-9a-f]{6}")
STAMP_RE = re.compile(r"\d{8}-\d{6}-[0-9a-f]{4}")
NOISE_RE = re.compile(r"no-attrib:|sign(?:ed)?[- ]?in|expir|log ?in again", re.I)
PURGE_ITEM_RE = re.compile(r"^ {2}([a-z][a-z -]*):\s+(\S.*)$")
PURGE_COUNT_RE = re.compile(r"Dry run: (\d+) item")
CLAUDE_TIMEOUT = 600
ENGINE_TIMEOUT = 900

_log_file = None


# --------------------------------------------------------------------------- output


def say(text: str = "") -> None:
    print(text, flush=True)
    if _log_file is not None:
        _log_file.write(text + "\n")
        _log_file.flush()


def _utf8_stdout() -> None:
    reconfigure = getattr(sys.stdout, "reconfigure", None)
    if reconfigure is not None:
        try:
            reconfigure(encoding="utf-8", errors="backslashreplace")
        except (OSError, ValueError):
            pass


def _indent(text: str, pad: str = "          ") -> str:
    return text.replace("\r\n", "\n").replace("\n", "\n" + pad)


class Abort(Exception):
    """A required check failed: the later steps would prove nothing."""


class Checks:
    def __init__(self) -> None:
        self.items: list[tuple[str, bool]] = []

    def check(self, name: str, ok, detail: str = "", fatal: bool = False) -> bool:
        ok = bool(ok)
        self.items.append((name, ok))
        say(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  -- {detail}" if detail else ""))
        if not ok and fatal:
            raise Abort(name)
        return ok


# --------------------------------------------------------------------------- matching


def norm(text: str) -> str:
    """For comparing paths in model replies and transcripts: casefold, / -> \\, runs of \\ collapsed."""
    text = str(text).casefold().replace("`", "").replace("/", "\\")
    return re.sub(r"\\{2,}", r"\\", text)


def mentions(reply: str, path) -> bool:
    return norm(path) in norm(reply)


def mentions_exact(reply: str, path) -> bool:
    """The path itself, not only as the start of a longer path (projB, not just projB\\session-files\\...)."""
    return re.search(re.escape(norm(path)) + r"(?![\\][\w.-])", norm(reply)) is not None


# --------------------------------------------------------------------------- child processes


def child_env() -> dict[str, str]:
    env = dict(os.environ)
    for name in CHILD_DROP:
        env.pop(name, None)
    return env


def _split_stderr(text: str) -> tuple[list[str], list[str]]:
    lines = [ln for ln in text.splitlines() if ln.strip()]
    noise = [ln for ln in lines if NOISE_RE.search(ln)]
    return noise, [ln for ln in lines if not NOISE_RE.search(ln)]


def _result_json(stdout: str) -> dict:
    text = stdout.strip()
    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            return obj
    except ValueError:
        pass
    for line in reversed(text.splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if isinstance(obj, dict) and obj.get("type") == "result":
                return obj
    return {}


def run_claude(claude: str, label: str, prompt: str, cwd: Path, *, resume: str | None = None, max_turns: int = 2,
               tools: tuple[str, ...] = (), accept_edits: bool = False) -> dict:
    """`claude -p <prompt> --output-format json ...` in cwd; the parsed result object (empty when there is none)."""
    cmd = [claude, "-p", prompt, "--output-format", "json", "--max-turns", str(max_turns),
           "--permission-prompts", "none"]
    if resume:
        cmd += ["--resume", resume]
    if accept_edits:
        cmd += ["--permission-mode", "acceptEdits"]
    if tools:
        cmd += ["--allowedTools", ",".join(tools)]  # last: the option takes several values
    say(f"-- claude [{label}] in {cwd}" + (f"  --resume {resume}" if resume else "")
        + f"  --max-turns {max_turns}" + (f"  --allowedTools {','.join(tools)}" if tools else ""))
    say(f"   prompt: {prompt}")
    t0 = time.monotonic()
    try:
        proc = subprocess.run(cmd, cwd=str(cwd), env=child_env(), stdin=subprocess.DEVNULL, capture_output=True,
                              text=True, encoding="utf-8", errors="replace", timeout=CLAUDE_TIMEOUT)
    except subprocess.TimeoutExpired:
        say(f"   timed out after {CLAUDE_TIMEOUT}s")
        return {}
    result = _result_json(proc.stdout)
    noise, other = _split_stderr(proc.stderr)
    say(f"   exit {proc.returncode}, {time.monotonic() - t0:.0f}s, session_id {result.get('session_id')}, "
        f"subtype {result.get('subtype')}, is_error {result.get('is_error')}, turns {result.get('num_turns')}")
    for line in other:
        say(f"   stderr: {line}")
    if noise:
        say(f"   ({len(noise)} stderr noise line(s) filtered)")
    if not result:
        say("   no result JSON on stdout: " + _indent(proc.stdout[-2000:], "   "))
    say("   reply: " + _indent(str(result.get("result", ""))))
    return result


def st(*args) -> dict:
    """One engine command through the CLI, with the real default environment; its JSON object."""
    argv = [str(a) for a in args]
    say("-- st.py " + " ".join(f'"{a}"' if " " in a else a for a in argv))
    try:
        proc = subprocess.run([sys.executable, "-I", str(ST_PY), *argv], cwd=str(REPO), env=child_env(),
                              capture_output=True, text=True, encoding="utf-8", errors="replace",
                              timeout=ENGINE_TIMEOUT)
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"timed out after {ENGINE_TIMEOUT}s"}
    if proc.stderr.strip():
        say("   stderr: " + _indent(proc.stderr.strip(), "           "))
    try:
        out = json.loads(proc.stdout)
    except ValueError:
        out = {"ok": False, "error": f"no JSON on stdout (exit {proc.returncode})", "stdout": proc.stdout[-2000:]}
    return out if isinstance(out, dict) else {"ok": False, "error": "stdout is not a JSON object"}


def _show(out: dict, keys: tuple[str, ...]) -> None:
    if not out.get("ok"):
        say(f"   error: {out.get('error')}")
        say(f"   details: {json.dumps(out.get('details'), ensure_ascii=False)}")
        return
    for k in keys:
        if k in out:
            say(f"   {k}: {json.dumps(out[k], ensure_ascii=False)}")


EXPORT_KEYS = ("zip", "bytes", "files", "cut_mode", "relocations", "warnings")
IMPORT_KEYS = ("import_id", "status", "session_action", "changed", "sid", "source_sid", "resume_folder", "resume_sid",
               "verification", "counts", "transcript", "warnings", "log")


def _show_plan(out: dict) -> None:
    if not out.get("ok"):
        _show(out, ())
        return
    s = out.get("session") or {}
    for k in ("status", "action", "new_sid", "live", "compared", "incoming_only", "existing_only"):
        say(f"   session.{k}: {json.dumps(s.get(k), ensure_ascii=False)}")
    say(f"   session.existing: {len(s.get('existing') or [])}")
    say(f"   warnings: {json.dumps(out.get('warnings'), ensure_ascii=False)}")


# --------------------------------------------------------------------------- transcripts


def project_dir(claude_dir: Path, folder) -> Path:
    return claude_dir / "projects" / encode_folder_name(str(folder))


def transcript_sids(claude_dir: Path, folder) -> list[str]:
    try:
        with os.scandir(lp(project_dir(claude_dir, folder))) as it:
            return sorted(e.name[:-6] for e in it if e.is_file() and e.name.endswith(".jsonl")
                          and UUID_RE.fullmatch(e.name[:-6]))
    except OSError:
        return []


def read_records(path: Path) -> list[dict]:
    out = []
    try:
        with open(lp(path), "rb") as f:
            for raw in f:
                try:
                    obj = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(obj, dict):
                    out.append(obj)
    except OSError:
        pass
    return out


def strings_of(obj, *, protected_too: bool):
    """Every string (dict keys included); without protected_too, never inside a block the import leaves alone."""
    stack = [obj]
    while stack:
        v = stack.pop()
        if isinstance(v, str):
            yield v
        elif isinstance(v, list):
            stack.extend(v)
        elif isinstance(v, dict):
            if not protected_too and is_skipped_block(v):
                continue
            for k, x in v.items():
                yield k
                if k == "signature" and not protected_too:
                    continue
                stack.append(x)


def old_path_counts(records: list[dict], olds: list[Path]) -> tuple[int, int]:
    """(occurrences outside protected blocks, occurrences inside them) of any old path."""
    needles = [norm(p) for p in olds]
    every = sum(norm(s).count(n) for r in records for s in strings_of(r, protected_too=True) for n in needles)
    outside = sum(norm(s).count(n) for r in records for s in strings_of(r, protected_too=False) for n in needles)
    return outside, every - outside


def read_tool_paths(records: list[dict]) -> list[str]:
    paths = []
    for r in records:
        msg = r.get("message")
        content = msg.get("content") if isinstance(msg, dict) else None
        if r.get("type") != "assistant" or not isinstance(content, list):
            continue
        for b in content:
            if isinstance(b, dict) and b.get("type") == "tool_use" and b.get("name") == "Read":
                inp = b.get("input") if isinstance(b.get("input"), dict) else {}
                if isinstance(inp.get("file_path"), str):
                    paths.append(inp["file_path"])
    return paths


def move_session(claude_dir: Path, folder: Path, sid: str, to: Path) -> Path:
    """Move projects/<folder>/<sid>.jsonl (and its <sid> folder, if any) into the folder `to`."""
    os.makedirs(lp(to), exist_ok=True)
    src = project_dir(claude_dir, folder)
    os.replace(lp(src / f"{sid}.jsonl"), lp(to / f"{sid}.jsonl"))
    if os.path.isdir(lp(src / sid)):
        os.replace(lp(src / sid), lp(to / sid))
    return to


def restore_session(claude_dir: Path, saved: Path, folder: Path, sid: str) -> None:
    dst = project_dir(claude_dir, folder)
    os.makedirs(lp(dst), exist_ok=True)
    os.replace(lp(saved / f"{sid}.jsonl"), lp(dst / f"{sid}.jsonl"))
    if os.path.isdir(lp(saved / sid)):
        os.replace(lp(saved / sid), lp(dst / sid))


def _line_count(path: Path) -> int:
    try:
        with open(lp(path), "rb") as f:
            return sum(1 for _ in f)
    except OSError:
        return 0


# --------------------------------------------------------------------------- state


def save_state(state: dict) -> None:
    root = Path(state["root"])
    tmp = root / (STATE_FILE + ".tmp")
    with open(lp(tmp), "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)
    os.replace(lp(tmp), lp(root / STATE_FILE))


def _names(folder: Path) -> list[str]:
    try:
        with os.scandir(lp(folder)) as it:
            return [e.name for e in it]
    except OSError:
        return []


def _sid(value) -> str | None:
    """value as a lower-case session id, or None when it is not a UUID."""
    if isinstance(value, str) and UUID_RE.fullmatch(value.lower()):
        return value.lower()
    return None


def registry_sids(claude_dir: Path) -> set[str]:
    """Session ids in Claude Code's live-session registry (sessions\\*.json): the sessions running now."""
    out: set[str] = set()
    for name in _names(claude_dir / "sessions"):
        if not name.lower().endswith(".json"):
            continue
        try:
            with open(lp(claude_dir / "sessions" / name), "rb") as fh:
                data = json.loads(fh.read())
        except (OSError, ValueError, RecursionError):
            continue
        sid = _sid(data.get("sessionId")) if isinstance(data, dict) else None
        if sid:
            out.add(sid)
    return out


def machine_sids(claude_dir: Path) -> set[str]:
    """Every session id this machine has: transcript names in projects\\*\\, the live registry, and the entries of
    file-history, session-env, tasks and todos (<sid>-agent-<id>.json)."""
    found = set(registry_sids(claude_dir))
    projects = claude_dir / "projects"
    for folder in _names(projects):
        found.update(n[:-6] for n in _names(projects / folder) if n.lower().endswith(".jsonl"))
    for sub in ("file-history", "session-env", "tasks"):
        found.update(_names(claude_dir / sub))
    found.update(n[:36] for n in _names(claude_dir / "todos"))
    return {s for s in map(_sid, found) if s}


def protected_sids(state: dict) -> dict[str, str]:
    """Session ids whose data the run must never delete -> why: every id the machine had before the run
    (preexisting_sids), the session running this script (parent_sid, and CLAUDE_CODE_SESSION_ID now), and every
    session in the live registry."""
    out = {s: "it was on this machine before the run" for s in map(_sid, state.get("preexisting_sids") or []) if s}
    for s in registry_sids(Path(state["claude_dir"])):
        out[s] = "it is in the live-session registry"
    for value in (state.get("parent_sid"), os.environ.get("CLAUDE_CODE_SESSION_ID")):
        s = _sid(value)
        if s:
            out[s] = "it is the session running this script"
    return out


def note_sid(state: dict, sid) -> bool:
    """Record sid as one of the run's sessions (cleanup deletes its data); never a protected one."""
    s = _sid(sid)
    if s is None:
        return False
    why = protected_sids(state).get(s)
    if why:
        say(f"   NOT recording session {s} as the run's: {why}")
        return False
    if s not in state["sids"]:
        state["sids"].append(s)
        save_state(state)
    return True


def note_import(state: dict, out: dict) -> None:
    iid = out.get("import_id")
    if iid is None and isinstance(out.get("details"), dict):
        iid = out["details"].get("import_id")
    if isinstance(iid, str) and IMPORT_ID_RE.fullmatch(iid) and iid not in state["import_ids"]:
        state["import_ids"].append(iid)
        save_state(state)


def _alive(state: dict) -> bool:
    pid, start = state.get("pid"), state.get("proc_start")
    if not isinstance(pid, int):
        return False
    now = process_start_filetime(pid)
    return now is not None and (now == START_UNKNOWN or now == start)


# --------------------------------------------------------------------------- the steps


def run_steps(chk: Checks, state: dict, claude: str) -> None:
    claude_dir = Path(state["claude_dir"])
    stamp = state["stamp"]
    root = Path(state["root"])
    f = state["folders"]
    proj_a, proj_b, proj_c, outside = Path(f["projA"]), Path(f["projB"]), Path(f["projC"]), Path(f["outside"])
    marker = f"e2e-marker-{stamp}"
    code_word = f"bravo-{stamp}"
    moved = root / "moved"

    # 1 ------------------------------------------------------------------------------------------
    say("\n== 1. claude -p in projA: read the outside file, write hello.py")
    os.makedirs(lp(proj_a))
    os.makedirs(lp(outside))
    notes = outside / "notes.txt"
    with open(lp(notes), "w", encoding="utf-8") as fh:
        fh.write(marker)
    r1 = run_claude(claude, "1 projA", f"Read the file {notes}, then create hello.py in the current folder that "
                    "prints the marker you read. Reply DONE.", proj_a, max_turns=6, tools=("Read", "Write"),
                    accept_edits=True)
    sid = r1.get("session_id")
    found = transcript_sids(claude_dir, proj_a)
    chk.check("1. claude -p in projA succeeded", r1 and not r1.get("is_error") and "DONE" in str(r1.get("result")),
              f"subtype {r1.get('subtype')}", fatal=True)
    chk.check("1. the sid found by scanning projects/<encode(projA)>/ is the CLI's session id",
              found == [sid], f"scan {found}, CLI {sid}", fatal=True)
    why = protected_sids(state).get(str(sid).lower())
    chk.check("1. the session id is new (not this script's session, not on the machine before, not live)",
              why is None, why or "", fatal=True)
    note_sid(state, sid)  # only now: cleanup deletes the data of every recorded id
    hello = proj_a / "hello.py"
    hello_text = hello.read_text(encoding="utf-8", errors="replace") if hello.is_file() else ""
    chk.check("1. projA\\hello.py exists and holds the marker", marker in hello_text, fatal=True)
    t_a = project_dir(claude_dir, proj_a) / f"{sid}.jsonl"
    reads = read_tool_paths(read_records(t_a))
    chk.check("1. the transcript has a Read of the outside file", any(norm(p) == norm(notes) for p in reads),
              f"Read paths {reads}", fatal=True)

    # 2 ------------------------------------------------------------------------------------------
    say("\n== 2. export (cut end, outside folder included)")
    zip1 = root / "zip1.zip"
    e1 = st("export", "--session", sid, "--cut", "end", "--include-external", outside, "--out", zip1)
    _show(e1, EXPORT_KEYS)
    chk.check("2. export ok", e1.get("ok") and os.path.isfile(lp(zip1)), str(e1.get("error") or ""), fatal=True)
    rel = [r for r in e1.get("relocations") or [] if norm(r.get("old_abs", "")) == norm(outside)]
    chk.check("2. the outside folder is relocated", rel, json.dumps(e1.get("relocations")), fatal=True)
    new_rel = rel[0]["new_rel"]
    away = root / "outside-away"
    os.replace(lp(outside), lp(away))  # machine B has no such folder: the session must find the relocated copy
    say(f"   renamed {outside} -> {away}")

    # 3 ------------------------------------------------------------------------------------------
    say("\n== 3. move the original transcript out of the way")
    saved_a = move_session(claude_dir, proj_a, sid, moved / "A")
    chk.check("3. the original transcript is out of projA's folder",
              not os.path.exists(lp(t_a)) and os.path.isfile(lp(saved_a / f"{sid}.jsonl")), str(saved_a), fatal=True)

    # 4 ------------------------------------------------------------------------------------------
    say("\n== 4. import into projB")
    p1 = st("plan", "--zip", zip1, "--dest", proj_b)
    _show_plan(p1)
    ps1 = p1.get("session") or {}
    chk.check("4. plan: status new, action install", ps1.get("status") == "new" and ps1.get("action") == "install",
              f"{ps1.get('status')}/{ps1.get('action')}", fatal=True)
    i1 = st("import", "--zip", zip1, "--dest", proj_b)
    note_import(state, i1)
    _show(i1, IMPORT_KEYS)
    chk.check("4. import into projB ok and verified",
              i1.get("ok") and (i1.get("verification") or {}).get("ok"), str(i1.get("error") or ""), fatal=True)
    chk.check("4. import status new, action install",
              i1.get("status") == "new" and i1.get("session_action") == "install")
    chk.check("4. resume_folder is projB and resume_sid the sid",
              norm(i1.get("resume_folder") or "") == norm(proj_b) and i1.get("resume_sid") == sid,
              f"{i1.get('resume_folder')} {i1.get('resume_sid')}", fatal=True)
    relocated = proj_b / new_rel / "notes.txt"
    chk.check(f"4. projB\\{new_rel}\\notes.txt holds the marker",
              relocated.is_file() and marker in relocated.read_text(encoding="utf-8", errors="replace"))
    chk.check("4. projB\\hello.py was imported", (proj_b / "hello.py").is_file())
    t_b = project_dir(claude_dir, proj_b) / f"{sid}.jsonl"
    outside_n, protected_n = old_path_counts(read_records(t_b), [proj_a, outside])
    say(f"   old projA/outside paths in projB's transcript: {outside_n} outside protected blocks, "
        f"{protected_n} inside them (thinking etc., left as they are by design)")
    chk.check("4. no old projA/outside path left in projB's transcript outside protected blocks", outside_n == 0,
              str(outside_n))

    # 5 ------------------------------------------------------------------------------------------
    say("\n== 5. resume in projB")
    r5 = run_claude(claude, "5 projB", "Without tools: what marker did the outside file contain, what is your "
                    "working directory, and where is that outside file now? Give full absolute paths.",
                    Path(i1["resume_folder"]), resume=i1["resume_sid"], max_turns=2)
    reply5 = str(r5.get("result", ""))
    chk.check("5. the resumed session kept its id", r5.get("session_id") == sid, str(r5.get("session_id")), fatal=True)
    chk.check("5. the reply has the marker", marker in reply5)
    chk.check("5. the reply names projB as the working directory", mentions_exact(reply5, proj_b))
    chk.check(f"5. the reply names projB\\{new_rel}\\notes.txt", mentions(reply5, relocated))

    # 6 ------------------------------------------------------------------------------------------
    say("\n== 6.1 one more turn in projB")
    before = _line_count(t_b)
    r61 = run_claude(claude, "6.1 projB", "Use the Read tool to read the outside file at its current location and "
                     f"quote its content. Also remember this code word for later: {code_word}. Reply with the file "
                     "content and the code word.", proj_b, resume=sid, max_turns=3, tools=("Read",))
    chk.check("6.1 the resumed session kept its id", r61.get("session_id") == sid, str(r61.get("session_id")),
              fatal=True)
    reads_b = read_tool_paths(read_records(t_b)[before:])
    chk.check("6.1 the session read the outside file at its new path",
              any(norm(p) == norm(relocated) for p in reads_b), f"Read paths {reads_b}")
    reply61 = str(r61.get("result", ""))
    chk.check("6.1 the reply quotes the marker and the code word", marker in reply61 and code_word in reply61)

    say("\n== 6.2 export from projB")
    zip2 = root / "zip2.zip"
    e2 = st("export", "--session", sid, "--cut", "end", "--out", zip2)
    _show(e2, EXPORT_KEYS)
    chk.check("6.2 export from projB ok", e2.get("ok") and os.path.isfile(lp(zip2)), str(e2.get("error") or ""),
              fatal=True)

    say("\n== 6.3 machine A again: projB's copy moved aside, the original transcript restored to projA")
    saved_b = move_session(claude_dir, proj_b, sid, moved / "B")
    restore_session(claude_dir, saved_a, proj_a, sid)
    chk.check("6.3 only projA's original copy is in place",
              os.path.isfile(lp(t_a)) and not os.path.exists(lp(t_b)), str(saved_b), fatal=True)

    say("\n== 6.4 import the projB zip into projA")
    p2 = st("plan", "--zip", zip2, "--dest", proj_a)
    _show_plan(p2)
    ps2 = p2.get("session") or {}
    chk.check("6.4 plan: status incoming_extends, action replace",
              ps2.get("status") == "incoming_extends" and ps2.get("action") == "replace",
              f"{ps2.get('status')}/{ps2.get('action')}")
    i2 = st("import", "--zip", zip2, "--dest", proj_a)
    note_import(state, i2)
    _show(i2, IMPORT_KEYS)
    chk.check("6.4 import into projA ok and verified",
              i2.get("ok") and (i2.get("verification") or {}).get("ok"), str(i2.get("error") or ""), fatal=True)
    chk.check("6.5 import status incoming_extends, action replace",
              i2.get("status") == "incoming_extends" and i2.get("session_action") == "replace",
              f"{i2.get('status')}/{i2.get('session_action')}", fatal=True)
    chk.check("6.5 resume_folder is projA and resume_sid the sid",
              norm(i2.get("resume_folder") or "") == norm(proj_a) and i2.get("resume_sid") == sid,
              f"{i2.get('resume_folder')} {i2.get('resume_sid')}", fatal=True)
    outside_n, protected_n = old_path_counts(read_records(t_a), [proj_b])
    say(f"   old projB paths in projA's transcript: {outside_n} outside protected blocks, {protected_n} inside them")
    chk.check("6.5 no old projB path left in projA's transcript outside protected blocks", outside_n == 0,
              str(outside_n))

    say("\n== 6.6 resume in projA")
    r66 = run_claude(claude, "6.6 projA", "Without tools: what code word did I give you in my most recent earlier "
                     "message, and what is your working directory? Give the full absolute path.",
                     Path(i2["resume_folder"]), resume=i2["resume_sid"], max_turns=2)
    reply66 = str(r66.get("result", ""))
    chk.check("6.6 the resumed session kept its id", r66.get("session_id") == sid, str(r66.get("session_id")))
    chk.check("6.6 the reply has the projB turn's code word", code_word in reply66)
    chk.check("6.6 the reply names projA as the working directory", mentions_exact(reply66, proj_a))

    # 7 ------------------------------------------------------------------------------------------
    say("\n== 7. import the first zip into projC as a copy")
    p3 = st("plan", "--zip", zip1, "--dest", proj_c, "--session-mode", "copy")
    _show_plan(p3)
    ps3 = p3.get("session") or {}
    chk.check("7. plan: action copy", ps3.get("action") == "copy", f"{ps3.get('status')}/{ps3.get('action')}")
    i3 = st("import", "--zip", zip1, "--dest", proj_c, "--session-mode", "copy")
    note_import(state, i3)
    _show(i3, IMPORT_KEYS)
    new_sid = i3.get("sid")
    chk.check("7. copy import ok and verified, under a new session id",
              i3.get("ok") and (i3.get("verification") or {}).get("ok") and i3.get("session_action") == "copy"
              and isinstance(new_sid, str) and UUID_RE.fullmatch(new_sid) and new_sid != sid,
              str(i3.get("error") or new_sid), fatal=True)
    why = protected_sids(state).get(new_sid)
    chk.check("7. the copy's session id is new (not this script's session, not on the machine before, not live)",
              why is None, why or "", fatal=True)
    note_sid(state, new_sid)
    chk.check("7. resume_folder is projC and resume_sid the new id",
              norm(i3.get("resume_folder") or "") == norm(proj_c) and i3.get("resume_sid") == new_sid,
              f"{i3.get('resume_folder')} {i3.get('resume_sid')}", fatal=True)
    t_c = project_dir(claude_dir, proj_c) / f"{new_sid}.jsonl"
    old_ids = sum(1 for r in read_records(t_c) if r.get("sessionId") == sid)
    chk.check("7. the copy's transcript carries only the new session id", old_ids == 0, f"{old_ids} old")
    r7 = run_claude(claude, "7 projC", "Without tools: what marker did the outside file contain?",
                    Path(i3["resume_folder"]), resume=i3["resume_sid"], max_turns=2)
    chk.check("7. the resumed copy kept its new id", r7.get("session_id") == new_sid, str(r7.get("session_id")))
    chk.check("7. the reply recalls the marker", marker in str(r7.get("result", "")))


# --------------------------------------------------------------------------- cleanup


def _onexc(func, path, exc) -> None:
    try:
        os.chmod(path, stat.S_IWRITE)
        func(path)
    except OSError:
        raise exc


def _rm(path: Path, removed: list[str], problems: list[str]) -> None:
    p = lp(path)
    if not os.path.lexists(p):
        return
    err: OSError | None = None
    for delay in (0, 0.2, 0.5, 1.0, 2.0):
        time.sleep(delay)
        try:
            if os.path.isdir(p) and not os.path.islink(p) and not os.path.isjunction(p):
                shutil.rmtree(p, onexc=_onexc)
            elif os.path.isdir(p):
                os.rmdir(p)  # a link: only the link goes
            else:
                os.unlink(p)
            break
        except FileNotFoundError:
            break
        except OSError as e:
            err = e
    if os.path.lexists(p):
        problems.append(f"could not remove {path}: {err}")
        say(f"   NOT removed {path}: {err}")
        return
    removed.append(str(path))
    say(f"   removed {path}")


def _rmdir_if_empty(path: Path, removed: list[str]) -> None:
    try:
        os.rmdir(lp(path))
    except OSError:
        return
    removed.append(str(path))
    say(f"   removed empty {path}")


def _under(path: str, root: Path) -> bool:
    a, b = norm(os.path.abspath(path)), norm(root)
    return a == b or a.startswith(b.rstrip("\\") + "\\")


def _inside(path, root: Path) -> bool:
    """path is a non-empty text naming a folder strictly inside root (a run folder: projA, projB, projC)."""
    return isinstance(path, str) and bool(path) and _under(path, root) and norm(os.path.abspath(path)) != norm(root)


def _same_path(a, b) -> bool:
    return isinstance(a, (str, Path)) and isinstance(b, (str, Path)) and \
        norm(os.path.normpath(str(a))).rstrip("\\") == norm(os.path.normpath(str(b))).rstrip("\\")


def _run_imports(imports: Path, root: Path) -> set[str]:
    """Import ids whose log names a zip or destination in the work folder (also failed imports)."""
    ids = set()
    try:
        with os.scandir(lp(imports)) as it:
            names = [e.name for e in it if e.is_dir() and IMPORT_ID_RE.fullmatch(e.name)]
    except OSError:
        return ids
    for name in names:
        try:
            with open(lp(imports / name / "log.json"), "rb") as fh:
                log = json.loads(fh.read())
        except (OSError, ValueError):
            continue
        if isinstance(log, dict) and any(isinstance(log.get(k), str) and _under(log[k], root) for k in ("zip", "dest")):
            ids.add(name)
    return ids


def _purge_entries(claude: str | None, folders: list[str], root: Path, tag: str, sids: set[str],
                   problems: list[str]) -> None:
    """Remove what Claude Code itself keeps for each folder (its ~/.claude.json project entry): `claude purge`,
    only for a folder inside the work folder, and only when its dry run lists nothing but this run's items."""
    if not claude:
        problems.append("claude not on PATH: ~/.claude.json entries not purged")
        return
    for folder in folders:
        if not _inside(folder, root):
            problems.append(f"claude purge not run for {folder!r}: not inside the work folder")
            continue
        run = dict(cwd=tempfile.gettempdir(), env=child_env(), stdin=subprocess.DEVNULL, capture_output=True,
                   text=True, encoding="utf-8", errors="replace", timeout=120)
        try:
            dry = subprocess.run([claude, "purge", "--dry-run", folder], **run)
        except (OSError, subprocess.TimeoutExpired) as e:
            problems.append(f"claude purge --dry-run failed for {folder}: {e}")
            continue
        if "No Claude Code project data found" in dry.stdout + dry.stderr:
            say(f"   claude purge: nothing left for {folder}")
            continue
        items = [m.groups() for m in map(PURGE_ITEM_RE.match, dry.stdout.splitlines()) if m]
        count = PURGE_COUNT_RE.search(dry.stdout)
        if count is None:
            problems.append(f"claude purge --dry-run {folder}: unexpected output")
            say("   purge dry run, unexpected output: " + _indent(dry.stdout.strip() + dry.stderr.strip(), "   "))
            continue
        if int(count.group(1)) == 0:
            say(f"   claude purge: nothing left for {folder}")
            continue
        foreign = [v for _, v in items if tag not in v and not any(s in v for s in sids)]
        if len(items) != int(count.group(1)) or foreign:
            problems.append(f"claude purge {folder}: not run, its plan lists other items: {items}")
            say(f"   claude purge NOT run for {folder}: plan {items}")
            continue
        try:
            real = subprocess.run([claude, "purge", "-y", folder], **run)
        except (OSError, subprocess.TimeoutExpired) as e:
            problems.append(f"claude purge failed for {folder}: {e}")
            continue
        say(f"   claude purge -y {folder} (exit {real.returncode}), it removed: "
            + "; ".join(f"{k}: {v}" for k, v in items))
        if real.returncode != 0:
            problems.append(f"claude purge {folder} exited {real.returncode}: {real.stdout.strip()} {real.stderr.strip()}")


def cleanup(state: dict, claude: str | None) -> tuple[list[str], list[str]]:
    """Remove everything the run recorded in state created; print each removal. -> (removed, problems)."""
    removed: list[str] = []
    problems: list[str] = []
    stamp, root = state["stamp"], Path(state["root"])
    tag = PREFIX + stamp
    claude_dir, staging = Path(state["claude_dir"]), Path(state["staging_root"])
    temp_claude = Path(state["temp_claude"])
    folders = [state["folders"][k] for k in ("projA", "projB", "projC")]
    if not STAMP_RE.fullmatch(stamp) or tag not in root.name:
        problems.append(f"refusing to clean up: state does not look like an e2e run ({root})")
        return removed, problems
    sids = set(state["sids"])
    run_folders = [f for f in folders if _inside(f, root)]
    for f in folders:
        if f not in run_folders:
            problems.append(f"refusing to treat {f!r} as a run folder: not inside the work folder {root}")

    for folder in run_folders:  # projects\<encoded folder>: every transcript there is this run's
        pd = project_dir(claude_dir, folder)
        if tag not in pd.name:
            problems.append(f"refusing to remove {pd}")
            continue
        sids.update(transcript_sids(claude_dir, folder))
        _rm(pd, removed, problems)
    sids = {s for s in map(_sid, sids) if s}

    # Per-session data goes only for an id the run made: never one the machine had before the run, the session
    # running this script or a live one; and never while a transcript of it is left in another project folder
    # (checked now that the run's own folders are gone).
    protected = protected_sids(state)
    for sid in sorted(sids):
        elsewhere = find_sessions(claude_dir, sid)
        why = protected.get(sid) or (f"its transcript is in {elsewhere[0].project_dir}" if elsewhere else None)
        if why:
            problems.append(f"kept the per-session data of {sid}: {why}")
            say(f"   KEPT the per-session data of {sid}: {why}")
            continue
        for sub in ("session-env", "file-history", "tasks"):
            _rm(claude_dir / sub / sid, removed, problems)
        for sub, pattern in (("todos", f"{sid}-*"), (os.path.join("session-transfer", "exports"), f"{sid}-*.json")):
            folder = claude_dir / sub
            try:
                names = sorted(os.listdir(lp(folder)))
            except OSError:
                continue
            for name in names:
                if fnmatch.fnmatch(name, pattern):
                    _rm(folder / name, removed, problems)

    imports = claude_dir / "session-transfer" / "imports"
    for iid in sorted(set(state["import_ids"]) | _run_imports(imports, root)):
        if IMPORT_ID_RE.fullmatch(iid):
            _rm(imports / iid, removed, problems)
            _rm(staging / iid, removed, problems)
    pre = state["preexisting"]
    for key, path in (("imports", imports), ("exports", claude_dir / "session-transfer" / "exports"),
                      ("session-transfer", claude_dir / "session-transfer")):
        if not pre.get(key):
            _rmdir_if_empty(path, removed)

    for folder in run_folders:  # Claude Code's own temp folder per project
        t = temp_claude / encode_folder_name(folder)
        if tag in t.name:
            _rm(t, removed, problems)

    _purge_entries(claude, run_folders, root, tag, sids, problems)

    if root.parent == Path(state["temp_root"]) and tag in root.name:
        _rm(root, removed, problems)
    state["sids"] = sorted(sids)
    return removed, problems


def verify_clean(state: dict) -> tuple[list[str], int]:
    """What the run left: (leftovers, history.jsonl lines naming its sessions, which are left on purpose)."""
    claude_dir, tag = Path(state["claude_dir"]), PREFIX + state["stamp"]
    needles = [tag] + list(state["sids"])
    left: list[str] = []
    for dirpath, dirnames, filenames in os.walk(lp(claude_dir)):
        for name in dirnames + filenames:
            if any(n in name for n in needles):
                left.append(os.path.join(dirpath, name).replace("\\\\?\\", "", 1))
    for extra in (Path(state["temp_claude"]), Path(state["staging_root"])):
        try:
            left += [str(extra / n) for n in os.listdir(lp(extra)) if any(x in n for x in needles)]
        except OSError:
            pass
    if os.path.lexists(lp(state["root"])):
        left.append(state["root"])
    try:  # the live-session registry: Claude Code's own, read only
        for p in (claude_dir / "sessions").glob("*.json"):
            if any(s in p.read_text(encoding="utf-8", errors="replace") for s in state["sids"]):
                left.append(f"{p} (registry entry naming a run session)")
    except OSError:
        pass
    config = Path(state["home"]) / ".claude.json"
    try:
        data = json.loads(config.read_text(encoding="utf-8"))
        keys = [k for k in (data.get("projects") or {}) if tag in k]
        left += [f"{config}: projects[{k!r}]" for k in keys]
    except (OSError, ValueError, AttributeError):
        pass
    history = 0
    try:
        with open(lp(claude_dir / "history.jsonl"), "rb") as fh:
            sid_bytes = [s.encode() for s in state["sids"]] + [tag.encode()]
            history = sum(1 for line in fh if any(b in line for b in sid_bytes))
    except OSError:
        pass
    return left, history


def sweep_stale(temp_root: Path, claude: str | None, claude_dir: Path | None = None) -> None:
    """Clean up runs that were killed before their own cleanup (their state file is still there).

    A state file is trusted only as far as this machine confirms it: its root must be the folder it sits in, its
    temp_root the folder being swept, and its claude_dir this machine's Claude dir (claude_dir, default
    default_env().claude_dir; compared ignoring case). cleanup() itself only touches run folders inside that root
    and the data of session ids the machine did not have before the run. One bad state file never stops the
    others from being handled.
    """
    expected = Path(claude_dir) if claude_dir is not None else default_env().claude_dir
    for d in sorted(temp_root.glob(PREFIX + "*")):
        try:
            state_path = d / STATE_FILE
            if not state_path.is_file():
                say(f"stale work folder without {STATE_FILE}, left alone: {d}")
                continue
            try:
                state = json.loads(state_path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as e:
                say(f"unreadable {state_path}, left alone: {e}")
                continue
            if not isinstance(state, dict) or not _same_path(state.get("root"), d):
                say(f"{state_path} names another folder, left alone")
                continue
            if not _same_path(state.get("temp_root"), temp_root):
                say(f"{state_path} names another temp folder, left alone")
                continue
            if not _same_path(state.get("claude_dir"), expected):
                say(f"{state_path} names another Claude dir ({state.get('claude_dir')!r}, expected {expected}), "
                    "left alone")
                continue
            if _alive(state):
                say(f"run {d.name} is still running (pid {state.get('pid')}), left alone")
                continue
            say(f"== cleaning up the stale run {d.name}")
            _, problems = cleanup(state, claude)
            left, history = verify_clean(state)
            for item in problems + [f"LEFT: {x}" for x in left]:
                say(f"   {item}")
            say(f"   stale run {d.name}: {len(left)} left, {len(problems)} problem(s), {history} history.jsonl "
                "line(s)")
        except Exception as e:  # a malformed state file: report it and go on with the next folder
            say(f"stale run {d.name}: skipped after an error: {type(e).__name__}: {e}")


# --------------------------------------------------------------------------- main


def main(argv: list[str] | None = None) -> int:
    global _log_file
    _utf8_stdout()
    ap = argparse.ArgumentParser(description="End to end with the real Claude CLI (opt-in).")
    ap.add_argument("--log", help="also write the output to this file (default: <repo>\\.e2e\\e2e-<stamp>.log)")
    ap.add_argument("--cleanup-only", action="store_true", help="only clean up runs that were killed")
    args = ap.parse_args(argv)

    claude = shutil.which("claude")
    if not claude:
        print("claude is not on PATH: refusing to run", flush=True)
        return 2
    env = default_env()
    local = os.environ.get("LOCALAPPDATA") or str(env.home / "AppData" / "Local")
    temp_root = canonical_path(Path(local) / "Temp")
    stamp = f"{datetime.now():%Y%m%d-%H%M%S}-{secrets.token_hex(2)}"
    log_path = Path(args.log) if args.log else REPO / ".e2e" / f"e2e-{stamp}.log"
    os.makedirs(log_path.parent, exist_ok=True)
    _log_file = open(log_path, "a", encoding="utf-8")

    version = subprocess.run([claude, "--version"], env=child_env(), stdin=subprocess.DEVNULL, capture_output=True,
                             text=True, encoding="utf-8", errors="replace", timeout=60).stdout.strip()
    say(f"e2e run {stamp}  ({datetime.now():%Y-%m-%d %H:%M})")
    say(f"claude: {claude}  version {version}")
    say(f"python: {sys.executable}  {platform.python_version()}")
    say(f"engine: {st('--version').get('version')}")
    say(f"claude dir: {env.claude_dir}")
    say(f"log: {log_path}")
    sweep_stale(temp_root, claude, env.claude_dir)
    if args.cleanup_only:
        return 0
    parent_sid = _sid(os.environ.get("CLAUDE_CODE_SESSION_ID"))  # read here: child processes never see it
    preexisting = sorted(machine_sids(env.claude_dir))  # after the sweep; nothing of these is ever deleted

    root = temp_root / f"{PREFIX}{stamp}"
    os.makedirs(lp(root))
    root = canonical_path(root)
    session_transfer = env.claude_dir / "session-transfer"
    state = {
        "stamp": stamp, "root": str(root), "temp_root": str(temp_root), "pid": os.getpid(),
        "proc_start": process_start_filetime(os.getpid()), "claude_dir": str(env.claude_dir), "home": str(env.home),
        "staging_root": str(env.staging_root), "temp_claude": str(Path(tempfile.gettempdir()) / "claude"),
        "folders": {name: str(root / name) for name in ("projA", "projB", "projC", "outside")},
        "sids": [], "import_ids": [], "parent_sid": parent_sid, "preexisting_sids": preexisting,
        "preexisting": {"session-transfer": session_transfer.is_dir(), "imports": (session_transfer / "imports").is_dir(),
                        "exports": (session_transfer / "exports").is_dir()},
    }
    save_state(state)
    say(f"work folder: {root}")
    say(f"session ids already on this machine, never deleted: {len(preexisting)}; "
        f"this script's session: {parent_sid or 'none'}")

    chk = Checks()
    try:
        run_steps(chk, state, claude)
    except Abort as e:
        say(f"\nABORTED: a required check failed ({e}); skipping to cleanup")
    except Exception:
        say("\nUNEXPECTED ERROR:\n" + traceback.format_exc())
        chk.items.append(("no unexpected error", False))
    finally:
        say("\n== 8. cleanup")
        try:
            removed, problems = cleanup(state, claude)
            for p in problems:
                say(f"   problem: {p}")
            left, history = verify_clean(state)
            say(f"   run session ids: {', '.join(state['sids']) or 'none'}")
            say(f"   removed {len(removed)} item(s)")
            for item in left:
                say(f"   LEFT: {item}")
            say(f"   history.jsonl: {history} line(s) naming the run's sessions, left in place on purpose")
            chk.check("8. cleanup left nothing of the run behind (history.jsonl lines aside)",
                      not left and not problems, f"{len(left)} left, {len(problems)} problem(s)")
        except Exception:
            say("cleanup failed:\n" + traceback.format_exc())
            chk.items.append(("cleanup ran", False))

    passed = sum(1 for _, ok in chk.items if ok)
    say(f"\nSUMMARY: {passed}/{len(chk.items)} checks passed")
    for name, ok in chk.items:
        if not ok:
            say(f"  FAILED: {name}")
    _log_file.close()
    return 0 if passed == len(chk.items) else 1


if __name__ == "__main__":
    sys.exit(main())
