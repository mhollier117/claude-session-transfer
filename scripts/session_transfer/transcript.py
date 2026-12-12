"""Transcript analysis (spec 6.3).

Claude Code transcripts are JSONL, sometimes over 1.5 GB, so every function here streams the
file line by line and never loads it whole. A line that does not end in a newline is a
half-written tail (the running session, or a crash) and is never treated as a record to keep.

Line numbers are 0-based: ``keep_lines`` is both the count of lines kept and the index of the
first line dropped.
"""

from __future__ import annotations

import json
import ntpath
import os
import re
import stat
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Iterator

from .env import encode_folder_name, lp
from .safetext import is_safe_local_path

DIR_FILE_CAP = 20_000
"""A directory candidate's size is summed over at most this many files."""

_TITLE_TYPES = ("custom-title", "ai-title", "agent-name", "tag")
_WRITE_TOOLS = frozenset({"Write", "Edit", "MultiEdit", "NotebookEdit"})
_FILE_TOOLS = frozenset({"Read", "Write", "Edit", "MultiEdit", "NotebookEdit", "Glob", "Grep"})
_SHELL_TOOLS = frozenset({"Bash", "PowerShell"})
_PATH_KEYS = ("file_path", "path", "notebook_path")

_SYSTEM_DIRS = (
    "C:\\Windows",
    "C:\\Program Files",
    "C:\\Program Files (x86)",
    "C:\\ProgramData",
)
# Under home, never offered as outside files (rulings R15-R17): Claude Code's account file and its
# backup, and the AppData roots that hold browser cookies and credential stores.
_HOME_PRIVATE = (
    ".claude.json",
    ".claude.json.backup",
    "AppData",
    "AppData\\Local",
    "AppData\\Roaming",
    "AppData\\LocalLow",
)
# Ruling R46: well-known credential stores under home. Never offered as candidates nor taken as outside
# items (exporter_collect.PrivateGuard.credentials), the folders with everything in them. A project's own
# folder of the same name is not one of these: it is zipped with the project.
HOME_CREDENTIAL_DIRS = (".ssh", ".aws", ".azure", ".gnupg", ".kube", ".docker")
HOME_CREDENTIAL_FILES = (".git-credentials", ".netrc", "_netrc")
UNSAFE_PATH = "unsafe-path"
"""Candidate kind (and exclusion reason) of a path that is never looked up (ruling R45): a UNC, \\\\?\\ or
device path, or a drive path safetext.is_safe_local_path refuses."""

_STOP = r"\s\"'`|<>*?\r\n"
# A drive path or a Git Bash /c/x path. Not preceded by a word character, dot, slash or colon,
# so "https://host/a/b" and "xC:\" do not match.
_WIN_RE = re.compile(rf"(?<![A-Za-z0-9])[A-Za-z]:[\\/][^{_STOP}]+")
_GIT_RE = re.compile(rf"(?<![\w./:\\-])/[a-z]/[^{_STOP}]+")
# A quoted path may hold spaces; it is lifted out before the unquoted scan.
_QUOTED_RES = (
    re.compile(r'"((?:[A-Za-z]:[\\/]|/[a-z]/)[^"\r\n]*)"'),
    re.compile(r"'((?:[A-Za-z]:[\\/]|/[a-z]/)[^'\r\n]*)'"),
)
_GIT_PATH = re.compile(r"^/([A-Za-z])(?:/(.*))?$", re.DOTALL)
_DRIVE_PATH = re.compile(r"^[A-Za-z]:[\\/]")
_TRIM = ".,;:)"

# Ruling R33: how the export skill shows up in a transcript, and the background-task completion notice
# that starts a turn of its own without a human sending anything.
_NOTICE = "<task-notification>"
_CAVEAT = "<local-command-caveat>"  # opens a local-command turn (/exit, /rename, ...), ruling R42
_COMMAND_NAME = "<command-name>"  # a local command's own record starts with it; a skill's starts <command-message>
_COMMAND_OUTPUT = ("<local-command-stdout>", "<local-command-stderr>")
_EXPORT_SKILL = "session-export"  # Skill input "session-transfer:session-export" or "session-export"
_EXPORT_COMMAND = re.compile(r"<command-name>/?[\w:.-]*session-export</command-name>", re.IGNORECASE)
_NOTICE_TOOL_USE = re.compile(r"<tool-use-id>\s*([^<\s]+)\s*</tool-use-id>")

_Line = tuple[int, str | None, str | None]  # (line number, its uuid, the last uuid before it)


@dataclass
class SessionLocation:
    sid: str
    transcript: Path
    project_dir: Path
    session_dir: Path


@dataclass
class CutPoint:
    keep_lines: int
    cut_after_uuid: str | None
    export_prompt_uuid: str | None
    export_prompt_id: str | None


@dataclass
class Candidate:
    path: str
    kind: str  # "file" | "dir" | "missing" | "unsafe-path" (R45: reported, never looked up)
    size: int
    written: bool
    sources: list[str] = field(default_factory=list)


# --------------------------------------------------------------------------- basics


def find_sessions(claude_dir: Path, sid: str) -> list[SessionLocation]:
    """Every projects/*/<sid>.jsonl.

    Probed through lp(): a transcript path is often past 259 characters (a 200-character folder
    name), and without LongPathsEnabled a plain probe silently says "no such file".
    """
    if not sid or any(c in sid for c in "/\\") or sid in (".", ".."):
        return []
    projects = Path(claude_dir) / "projects"
    out: list[SessionLocation] = []
    try:
        with os.scandir(lp(projects)) as it:
            names = sorted((e.name for e in it if e.is_dir()), key=str.lower)
    except OSError:
        return []
    for name in names:
        folder = projects / name
        transcript = folder / f"{sid}.jsonl"
        if os.path.isfile(lp(transcript)):
            out.append(SessionLocation(sid, transcript, folder, folder / sid))
    return out


def _parse(raw: bytes) -> dict | None:
    try:
        obj = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    return obj if isinstance(obj, dict) else None


def iter_records(path: Path) -> Iterator[tuple[int, bytes, dict | None]]:
    """Yield (0-based line number, raw line bytes incl. newline, parsed object or None)."""
    with open(lp(path), "rb") as f:
        for n, raw in enumerate(f):
            yield n, raw, _parse(raw)


def _uuid(obj: dict) -> str | None:
    u = obj.get("uuid")
    return u if isinstance(u, str) and u else None


def launch_cwd(path: Path, folder_name: str) -> tuple[str | None, bool]:
    """First cwd whose encoded name is folder_name -> (cwd, True); else (first cwd, False)."""
    first: str | None = None
    encoded: dict[str, str] = {}
    with open(lp(path), "rb") as f:
        for raw in f:
            if b'"cwd"' not in raw:
                continue
            obj = _parse(raw)
            cwd = obj.get("cwd") if obj else None
            if not isinstance(cwd, str) or not cwd:
                continue
            if first is None:
                first = cwd
            name = encoded.get(cwd)
            if name is None:
                name = encoded[cwd] = encode_folder_name(cwd)
            if name == folder_name:
                return cwd, True
    return first, False


def _texts(obj: dict) -> list[str]:
    """The message text: the string content, or the text of each text block."""
    msg = obj.get("message")
    content = msg.get("content") if isinstance(msg, dict) else None
    if isinstance(content, str):
        return [content]
    if isinstance(content, list):
        return [b["text"] for b in content
                if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str)]
    return []


def is_task_notification(obj: dict) -> bool:
    """A background task's completion notice (ruling R33): a user record Claude Code writes itself.

    Its string content, or first text block, starts with <task-notification>; recent versions also
    mark it origin.kind "task-notification".
    """
    if obj.get("type") != "user":
        return False
    if _origin_kind(obj) == "task-notification":
        return True
    texts = _texts(obj)
    return bool(texts) and texts[0].lstrip().startswith(_NOTICE)


def _origin_kind(d: dict) -> str | None:
    origin = d.get("origin")
    kind = origin.get("kind") if isinstance(origin, dict) else None
    return kind if isinstance(kind, str) else None


def _queued_command(obj: dict) -> dict | None:
    """The attachment of a queued_command record (a message delivered into the running turn), else None."""
    if obj.get("type") != "attachment" or obj.get("isSidechain") is True:
        return None
    att = obj.get("attachment")
    return att if isinstance(att, dict) and att.get("type") == "queued_command" else None


def is_human_queued_command(obj: dict) -> bool:
    """A message the user typed while Claude was working (ruling R38): an ``attachment`` record of type
    ``queued_command`` delivered inside the running turn. It carries no promptId and is stamped when it
    was typed. Human ones have origin.kind "human" or humanTurn true (inside ``attachment``); a notice
    delivered mid-turn, or a hook's queued notice, has neither.
    """
    att = _queued_command(obj)
    if att is None or att.get("isMeta") is True:
        return False
    kind = _origin_kind(att) or _origin_kind(obj)
    if kind is not None:
        return kind == "human"
    return att.get("humanTurn") is True or obj.get("humanTurn") is True


def is_real_user_prompt(obj: dict) -> bool:
    """A prompt a human sent (typed, or a slash command), which starts a turn.

    Not: meta records, compact summaries, sidechain (subagent) records, tool results, background-task
    completion notices (R33, even though a notice also starts a turn with its own promptId), or a record
    whose origin.kind is anything but "human", such as a plugin running /reload-plugins (R40). A record
    without an origin counts, as older versions write none.
    """
    if obj.get("type") != "user":
        return False
    if obj.get("isMeta") is True or obj.get("isCompactSummary") is True:
        return False
    if obj.get("isVisibleInTranscriptOnly") is True or obj.get("isSidechain") is True:
        return False
    kind = _origin_kind(obj)
    if kind is not None and kind != "human":
        return False
    msg = obj.get("message")
    if not isinstance(msg, dict):
        return False
    content = msg.get("content")
    if isinstance(content, str):
        if content == "":
            return False
    elif isinstance(content, list):
        types = [b.get("type") for b in content if isinstance(b, dict)]
        if "text" not in types or "tool_result" in types:
            return False
    else:
        return False
    return not is_task_notification(obj)


def _calls_export_skill(obj: dict) -> bool:
    """An assistant record whose Skill tool call loads the export skill."""
    if obj.get("type") != "assistant" or obj.get("isSidechain") is True:
        return False
    for b in _blocks(obj):
        if b.get("type") == "tool_use" and b.get("name") == "Skill":
            inp = b.get("input")
            skill = inp.get("skill") if isinstance(inp, dict) else None
            if isinstance(skill, str) and skill.lower().endswith(_EXPORT_SKILL):
                return True
    return False


def _runs_export_command(obj: dict) -> bool:
    """A human prompt that is the export slash command. A notice, meta record or summary that only
    quotes the command tag (a subagent's report, the skill's own text) is not one."""
    return is_real_user_prompt(obj) and any(_EXPORT_COMMAND.search(t) for t in _texts(obj))


# --------------------------------------------------------------------------- cut


def find_cut(path: Path, mode: str, *, ignore_before: datetime | None = None) -> CutPoint:
    """Where to cut the transcript for export (spec 6.3 step 2, rulings R33, R38, R39).

    "end" keeps every complete line. "last-prompt" cuts before the message that asked for the export, so
    the zip holds the conversation up to that message and none of the export conversation:

    - The export turn is the turn of the last record that invoked the export skill: an assistant Skill
      call (the turn of the last user record with a promptId before it), or the user's export slash
      command (that record's turn). Completion notices and replies typed into the chat during the
      export start turns of their own, but they come after the invocation and do not move the cut.
    - R38: when the user typed messages into the running turn before the Skill call (human
      queued_command attachments), the export was asked for mid-turn: the cut is at the last of them,
      so the turn's earlier work stays. export_prompt_uuid is then the attachment's uuid and
      export_prompt_id the turn's promptId.
    - R39: ignore_before is the newest export note's exported_at for this session. An invocation stamped
      at or before it (or not stamped) belongs to an export that already finished and is passed over.
    - Without an invocation (tests, a hand-run CLI, a second export without a new Skill call): the turn
      of the last human prompt, which is not a completion notice.

    The cut is otherwise the first line carrying the export turn's promptId; without promptIds (older
    transcripts), the human prompt itself.
    """
    if mode not in ("last-prompt", "end"):
        raise ValueError(f"unknown cut mode: {mode!r}")
    complete = 0
    last_uuid: str | None = None
    first_of: dict[str, _Line] = {}
    last_pid: str | None = None  # of the last user record carrying one
    human: tuple[str | None, _Line] | None = None  # the turn of the last human prompt: (promptId, its start)
    anchor: tuple[str | None, _Line] | None = None  # the turn of the last export invocation
    queued: tuple[int, _Line] | None = None  # the last human queued message: (its turn's start line, itself)

    def turn() -> tuple[str | None, _Line] | None:
        """The running turn: of the last promptId, or (no promptIds) of the last human prompt."""
        return (last_pid, first_of[last_pid]) if last_pid is not None else human

    def finished(obj: dict) -> bool:
        if ignore_before is None:
            return False
        at = parse_timestamp(obj.get("timestamp"))
        return at is None or at <= ignore_before

    for n, raw, obj in iter_records(path):
        if not raw.endswith(b"\n"):
            break  # half-written tail
        complete = n + 1
        if obj is None:
            continue
        u = _uuid(obj)
        if obj.get("isSidechain") is not True:
            if obj.get("type") == "user":
                pid = obj.get("promptId")
                pid = pid if isinstance(pid, str) and pid else None
                if pid is not None:
                    first_of.setdefault(pid, (n, u, last_uuid))
                    last_pid = pid
                if is_real_user_prompt(obj):
                    human = (pid, first_of[pid]) if pid is not None else (None, (n, u, last_uuid))
                    if _runs_export_command(obj) and not finished(obj):
                        anchor = human
            elif is_human_queued_command(obj):
                current = turn()
                if current is not None and u:
                    queued = (current[1][0], (n, u, last_uuid))
            elif _calls_export_skill(obj) and not finished(obj):
                current = turn()
                if current is not None and queued is not None and queued[0] == current[1][0]:
                    anchor = (current[0], queued[1])
                else:
                    anchor = current
        if u:
            last_uuid = u

    if mode == "end":
        cut = CutPoint(complete, last_uuid, None, None)
    else:
        start = anchor or human
        if start is None:
            raise ValueError("nothing to export")
        pid, (idx, uuid, before) = start
        cut = CutPoint(idx, before, uuid, pid)
    # Nothing kept, or nothing kept that is a conversation record: no session to resume.
    if cut.keep_lines == 0 or cut.cut_after_uuid is None:
        raise ValueError("nothing to export")
    return cut


def write_cut_copy(src: Path, dst: Path, cut: CutPoint) -> int:
    """Write lines < keep_lines of src to dst; return the number of lines written.

    Kept lines are copied byte for byte, except last-prompt/summary records whose leafUuid is a
    uuid of the dropped tail (the cut made them dangle). A leafUuid found nowhere in the file,
    as in the summaries a resumed transcript carries from older sessions, is kept. The last custom-title, ai-title, agent-name and tag records of the dropped
    tail are appended so a rename done in the export turn survives.
    """
    tail_uuids: set[str] = set()
    tail_last: dict[str, tuple[int, bytes]] = {}
    for n, raw, obj in iter_records(src):
        if not raw.endswith(b"\n"):
            break
        if obj is None:
            continue
        if n >= cut.keep_lines:
            u = _uuid(obj)
            if u:
                tail_uuids.add(u)
            if obj.get("type") in _TITLE_TYPES:
                tail_last[obj["type"]] = (n, raw)

    written = 0
    with open(lp(dst), "wb") as out:
        for n, raw in enumerate(_lines(src)):
            if n >= cut.keep_lines or not raw.endswith(b"\n"):
                break
            if b'"leafUuid"' in raw:
                obj = _parse(raw)
                if obj and obj.get("type") in ("last-prompt", "summary"):
                    leaf = obj.get("leafUuid")
                    if isinstance(leaf, str) and leaf and leaf in tail_uuids:
                        continue
            out.write(raw)
            written += 1
        for _, raw in sorted(tail_last.values()):
            out.write(raw)
            written += 1
    return written


# --------------------------------------------------------------------------- uuids and tail


def message_uuids(path: Path) -> set[str]:
    out: set[str] = set()
    for _, raw, obj in iter_records(path):
        if obj is not None:
            u = _uuid(obj)
            if u:
                out.add(u)
    return out


def parse_timestamp(value: object) -> datetime | None:
    """An ISO 8601 time as an aware datetime ("Z" and a time without an offset are UTC); else None."""
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def _starts_turn(obj: dict) -> bool:
    """A user record that starts a turn, whoever sent it (ruling R41): not meta, not sidechain, not a tool
    result, and carrying a promptId; in transcripts without promptIds, any text prompt."""
    if obj.get("type") != "user" or obj.get("isMeta") is True or obj.get("isSidechain") is True:
        return False
    msg = obj.get("message")
    content = msg.get("content") if isinstance(msg, dict) else None
    if isinstance(content, list) and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
        return False
    pid = obj.get("promptId")
    return (isinstance(pid, str) and pid != "") or any(t.strip() for t in _texts(obj))


def _local_command_part(obj: dict) -> str | None:
    """Which record of a local command (/exit, /copy, /rename, ...) a user record is (R42), judged by how its
    string content, or first text block, starts:

    - "caveat": the isMeta <local-command-caveat> record written before the command;
    - "command": the <command-name> record (with <command-message> and <command-args>);
    - "output": a <local-command-stdout> or <local-command-stderr> record.

    None for anything else, bash mode's <bash-input> and <bash-stdout> records included.
    """
    if obj.get("type") != "user" or obj.get("isSidechain") is True:
        return None
    texts = _texts(obj)
    text = texts[0].lstrip() if texts else ""
    if obj.get("isMeta") is True:
        return "caveat" if text.startswith(_CAVEAT) else None
    if text.startswith(_COMMAND_NAME):
        return "command"
    return "output" if text.startswith(_COMMAND_OUTPUT) else None


def _own_notice(obj: dict, tool_uses: set[str]) -> bool:
    """A completion notice (a user record, or one delivered mid-turn as a queued_command) whose
    <tool-use-id> names a tool call of the tail: the export's own background command finishing."""
    att = _queued_command(obj)
    if att is not None:
        prompt = att.get("prompt")
        texts = [prompt] if isinstance(prompt, str) else []
        notice = (_origin_kind(att) == "task-notification" or att.get("commandMode") == "task-notification"
                  or any(t.lstrip().startswith(_NOTICE) for t in texts))
    else:
        texts = _texts(obj)
        notice = is_task_notification(obj)
    if not notice:
        return False
    for text in texts:
        m = _NOTICE_TOOL_USE.search(text)
        if m:
            return m.group(1) in tool_uses
    return False


def _ends_tail(obj: dict, tool_uses: set[str]) -> bool:
    """After exported_at, the start of later work (rulings R37, R41), whatever its origin: a user record
    that starts a turn (a typed prompt, a Plannotator Inbox reply, a plugin's or another task's turn) or
    any queued_command (a message or notice delivered mid-turn). Except a notice for the export's own
    background command."""
    if not (_starts_turn(obj) or _queued_command(obj) is not None):
        return False
    return not _own_notice(obj, tool_uses)


def export_tail_uuids(path: Path, export_prompt_uuid: str, exported_at: str | None, *,
                      export_prompt_id: str | None = None) -> set[str]:
    """Uuids of the export dialogue in the exporter's own transcript (rulings R33, R37, R41).

    The tail starts at the export prompt's record (a user record, or with R38 a queued message). Every
    record stamped at or before exported_at (the export note's time) belongs to it: completion notices,
    tool results, meta records, and messages typed into the chat or into the running turn during the
    export. After exported_at it ends, not included, at the first record that starts later work, whatever
    its origin (R41):
    - a user record that starts a turn: not meta, not sidechain, not a tool result, with a promptId (a
      typed prompt, a Plannotator Inbox reply, a plugin's command, another task's notice);
    - any queued_command attachment (a message typed, or a notice delivered, while Claude worked).
    Except a completion notice, of either kind, whose <tool-use-id> names a tool_use of the tail so far:
    the export's own notice, from an export command the tail ran in the background, stays.
    A record without a readable time counts as after exported_at: an unstamped prompt may be later work,
    and a smaller tail can only make the import copy rather than replace.

    A local command after the export (R42: /exit, /copy, /rename, a plugin's /reload-plugins) is not later
    work. In a local-command turn, one whose first record is the isMeta <local-command-caveat> record, the
    command's own records are tail and never end it: the caveat, the <command-name> record that directly
    follows a caveat of that turn, and <local-command-stdout> / <local-command-stderr> records. Nothing else
    is exempt, even with the turn's promptId, because Claude Code reuses that promptId for what comes next:
    the user's next message (typed or queued), another task's completion notice, and the work that
    follows. Those are judged as above, and so are a bash-mode command (<bash-input>, <bash-stdout>, an
    interrupt marker), a /compact summary and a skill command queued behind the local command.

    Without a readable exported_at (an older note), the tail is the export prompt's turn: up to the
    next user record with another promptId, or, without export_prompt_id, the next human prompt.
    """
    after = parse_timestamp(exported_at)
    needle = export_prompt_uuid.encode("utf-8")
    out: set[str] = set()
    tool_uses: set[str] = set()  # ids of the tail's tool calls
    turns: set[str] = set()  # every promptId seen so far
    local_turns: set[str] = set()  # those whose first record is a local-command caveat (R42)
    announced: str | None = None  # the promptId of the caveat, when the last user record was one
    started = False
    for _, raw, obj in iter_records(path):
        if not raw.endswith(b"\n"):
            break
        if obj is None:
            continue
        pid = obj.get("promptId") if obj.get("type") == "user" else None
        pid = pid if isinstance(pid, str) and pid else None
        part = _local_command_part(obj)
        if pid is not None and pid not in turns:
            turns.add(pid)
            if part == "caveat":
                local_turns.add(pid)
        # R42: a local command's own record. The caveat is a meta record, which never ends the tail.
        own = pid in local_turns and (part == "output" or (part == "command" and announced == pid))
        if obj.get("type") == "user" and obj.get("isSidechain") is not True:
            announced = pid if part == "caveat" else None
        if not started:
            if needle not in raw or _uuid(obj) != export_prompt_uuid:
                continue
            started = True
        elif after is not None:
            at = parse_timestamp(obj.get("timestamp"))
            if (at is None or at > after) and not own and _ends_tail(obj, tool_uses):
                break
        elif obj.get("type") == "user":
            if export_prompt_id is not None:
                if pid is not None and pid != export_prompt_id:
                    break
            elif is_real_user_prompt(obj):
                break
        u = _uuid(obj)
        if u:
            out.add(u)
        for b in _blocks(obj):
            if b.get("type") == "tool_use" and isinstance(b.get("id"), str):
                tool_uses.add(b["id"])
    return out


EXPORT_NOTES = ("session-transfer", "exports")  # under the Claude dir; written by exporter._write_note
_MAX_NOTE_BYTES = 1024 * 1024


def newest_export_note(claude_dir: Path, sid: str) -> dict | None:
    """This machine's newest export note for sid (largest exported_at, then file name); None if none.

    The planner reads it for the export tail (R33, R37); the exporter for the time before which export
    invocations already ran (R39).
    """
    folder = Path(claude_dir).joinpath(*EXPORT_NOTES)
    try:
        with os.scandir(lp(folder)) as it:
            entries = [(e.name, e.path) for e in it
                       if e.name.lower().endswith(".json") and e.is_file(follow_symlinks=False)]
    except OSError:
        return None
    best: tuple[tuple[str, str], dict] | None = None
    for name, path in entries:
        try:
            if os.stat(path).st_size > _MAX_NOTE_BYTES:
                continue
            with open(path, "rb") as f:
                data = json.loads(f.read())
        except (OSError, ValueError, RecursionError):
            continue
        if not isinstance(data, dict) or data.get("sid") != sid:
            continue
        at = data.get("exported_at")
        key = (at if isinstance(at, str) else "", name)
        if best is None or key > best[0]:
            best = (key, data)
    return best[1] if best else None


# --------------------------------------------------------------------------- title, MCP


def session_title(path: Path, session_dir: Path) -> str | None:
    custom: str | None = None
    ai: str | None = None
    with open(lp(path), "rb") as f:
        for raw in f:
            if b'-title"' not in raw:
                continue
            obj = _parse(raw)
            if not obj:
                continue
            if obj.get("type") == "custom-title":
                v = obj.get("customTitle")
                if isinstance(v, str) and v:
                    custom = v
            elif obj.get("type") == "ai-title":
                v = obj.get("aiTitle")
                if isinstance(v, str) and v:
                    ai = v
    if custom:
        return custom
    if ai:
        return ai
    try:
        with open(lp(Path(session_dir) / "custom-title.json"), "rb") as f:
            data = json.loads(f.read())
    except (OSError, ValueError):
        return None
    if isinstance(data, dict):
        v = data.get("customTitle")
        if isinstance(v, str) and v:
            return v
    return None


def _blocks(obj: dict) -> Iterator[dict]:
    msg = obj.get("message")
    content = msg.get("content") if isinstance(msg, dict) else None
    if isinstance(content, list):
        for b in content:
            if isinstance(b, dict):
                yield b


def mcp_servers_used(path: Path) -> list[str]:
    servers: set[str] = set()
    for raw in _lines(path):
        if b"mcp__" not in raw and b"mcp_tool_use" not in raw:
            continue
        obj = _parse(raw)
        if not obj:
            continue
        for b in _blocks(obj):
            t = b.get("type")
            name = b.get("name")
            if t == "tool_use" and isinstance(name, str) and name.startswith("mcp__"):
                parts = name.split("__", 2)
                if len(parts) >= 2 and parts[1]:
                    servers.add(parts[1])
            elif t == "mcp_tool_use" and isinstance(b.get("server_name"), str) and b["server_name"]:
                servers.add(b["server_name"])
    return sorted(servers)


def _lines(path: Path) -> Iterator[bytes]:
    with open(lp(path), "rb") as f:
        yield from f


# --------------------------------------------------------------------------- outside files


def _normalise(p: str) -> str | None:
    """Windows form of an absolute path (drive or Git Bash /c/x), else None."""
    m = _GIT_PATH.match(p)
    if m:
        p = f"{m.group(1).upper()}:\\" + (m.group(2) or "")
    elif not _DRIVE_PATH.match(p):
        return None
    try:
        p = ntpath.normpath(p)
    except (ValueError, TypeError):
        return None
    if len(p) > 3:
        p = p.rstrip("\\")
    return p if _DRIVE_PATH.match(p) else None


def _remote_form(p: str) -> str | None:
    """A UNC, \\\\?\\ or device path (two leading slashes or backslashes), as written; else None. It is only
    reported (R45): normalising or resolving it could already reach the network."""
    return p if len(p) > 2 and p[0] in "\\/" and p[1] in "\\/" else None


def _key(p: str) -> str:
    return p.lower()


def _is_under(child: str, parent: str) -> bool:
    """Both are lower-cased normalised paths; compare on component boundaries."""
    parent = parent.rstrip("\\")
    return child == parent or child.startswith(parent + "\\")


def _shell_paths(command: str) -> Iterator[str]:
    def lift(rx: re.Pattern[str], text: str, found: list[str]) -> str:
        def sub(m: re.Match[str]) -> str:
            found.append(m.group(1).rstrip())
            return " "

        return rx.sub(sub, text)

    quoted: list[str] = []
    for rx in _QUOTED_RES:
        command = lift(rx, command, quoted)
    yield from quoted
    for rx in (_WIN_RE, _GIT_RE):
        for m in rx.finditer(command):
            yield m.group(0).rstrip(_TRIM)


def _measure(path: str) -> tuple[str, int, bool]:
    """(kind, size, capped). Any path this machine cannot resolve is "missing"."""
    try:
        path = lp(path)
        st = os.stat(path)
    except (OSError, ValueError):
        return "missing", 0, False
    if not stat.S_ISDIR(st.st_mode):
        return "file", st.st_size, False
    total = 0
    count = 0
    try:
        for dirpath, _dirs, files in os.walk(path, followlinks=False):
            for name in files:
                if count >= DIR_FILE_CAP:
                    return "dir", total, True
                count += 1
                try:
                    total += os.lstat(os.path.join(dirpath, name)).st_size
                except (OSError, ValueError):
                    pass
    except (OSError, ValueError):
        pass
    return "dir", total, False


def external_candidates(path: Path, project_root: Path, claude_dir: Path, *,
                        home: Path | None = None) -> list[Candidate]:
    """Absolute paths outside the project root that the session used (spec 6.3 step 4).

    The project root, anything inside it and any folder holding it (ruling R34: it would pack the
    project twice) are never offered.

    With home given (rulings R15-R17), the user's private profile is never offered: home itself,
    any ancestor of home (a drive root included), ~/.claude.json, ~/.claude.json.backup, and the
    AppData, AppData\\Local, AppData\\Roaming and AppData\\LocalLow roots (not their subfolders).
    Nor (R46) the credential files HOME_CREDENTIAL_FILES and folders HOME_CREDENTIAL_DIRS under home,
    with everything inside those folders.

    Ruling R45: the transcript may come from a crafted zip, so these paths are attacker text. A UNC,
    \\\\?\\ or device path from a file tool or file history, and a drive path that
    safetext.is_safe_local_path refuses (a reserved name, a stream, a trailing dot), is reported with
    kind "unsafe-path" and size 0: it is never measured, so no stat reaches the network or a device.
    """
    root_key = _key(ntpath.normpath(str(project_root)))
    excluded = [_key(ntpath.normpath(str(claude_dir)))] + [_key(d) for d in _SYSTEM_DIRS]
    home_key = _key(ntpath.normpath(str(home))).rstrip("\\") if home is not None else None
    home_private = set()
    home_trees: list[str] = []
    if home_key is not None:
        home_private = {f"{home_key}\\{_key(n)}" for n in _HOME_PRIVATE + HOME_CREDENTIAL_FILES}
        home_trees = [f"{home_key}\\{_key(n)}" for n in HOME_CREDENTIAL_DIRS]

    found: dict[str, Candidate] = {}

    def private(k: str) -> bool:
        if home_key is None:
            return False
        return k in home_private or _is_under(home_key, k) or any(_is_under(k, t) for t in home_trees)

    def add(raw_path: str, source: str, written: bool) -> None:
        norm = _normalise(raw_path) or _remote_form(raw_path)
        if norm is None:
            return
        k = _key(norm)
        if _is_under(k, root_key) or _is_under(root_key, k):
            return
        if any(_is_under(k, e) for e in excluded) or private(k):
            return
        c = found.get(k)
        if c is None:
            c = found[k] = Candidate(norm, "missing", 0, False, [])
        c.written = c.written or written
        if source not in c.sources:
            c.sources.append(source)

    for raw in _lines(path):
        if b"tool_use" in raw:
            obj = _parse(raw)
            if obj:
                for b in _blocks(obj):
                    if b.get("type") != "tool_use":
                        continue
                    name = b.get("name")
                    inp = b.get("input")
                    if not isinstance(name, str) or not isinstance(inp, dict):
                        continue
                    if name in _FILE_TOOLS:
                        for key in _PATH_KEYS:
                            v = inp.get(key)
                            if isinstance(v, str) and v:
                                add(v, name, name in _WRITE_TOOLS)
                    elif name in _SHELL_TOOLS:
                        cmd = inp.get("command")
                        if isinstance(cmd, str):
                            for p in _shell_paths(cmd):
                                add(p, name, False)
        if b"file-history" in raw:
            obj = _parse(raw)
            if not obj:
                continue
            if obj.get("type") == "file-history-snapshot":
                snap = obj.get("snapshot")
                backups = snap.get("trackedFileBackups") if isinstance(snap, dict) else None
                if isinstance(backups, dict):
                    for p in backups:
                        if isinstance(p, str):
                            add(p, "file-history", True)
            elif obj.get("type") == "file-history-delta":
                p = obj.get("trackingPath")
                if isinstance(p, str):
                    add(p, "file-history", True)

    out = list(found.values())
    for c in out:
        if not is_safe_local_path(c.path):
            c.kind = UNSAFE_PATH  # R45: never looked up
            continue
        kind, size, capped = _measure(c.path)
        c.kind, c.size = kind, size
        if capped:
            c.sources.append("capped")
    return out


# --------------------------------------------------------------------------- listing


def _last_timestamp(path: Path) -> str | None:
    """Timestamp of the last record that has one, reading from the end of the file."""
    size = os.stat(lp(path)).st_size
    chunk = 64 * 1024
    with open(lp(path), "rb") as f:
        while True:
            start = max(0, size - chunk)
            f.seek(start)
            lines = f.read(size - start).split(b"\n")
            if start > 0:
                lines = lines[1:]  # first line may be cut off
            for raw in reversed(lines):
                if b'"timestamp"' not in raw:
                    continue
                obj = _parse(raw)
                ts = obj.get("timestamp") if obj else None
                if isinstance(ts, str) and ts:
                    return ts
            if start == 0:
                return None
            chunk *= 4


def list_sessions(claude_dir: Path, project_root: Path) -> list[dict]:
    """Sessions launched in project_root: sid, title, last_activity, size; newest first."""
    folder = Path(claude_dir) / "projects" / encode_folder_name(str(project_root))
    try:
        with os.scandir(lp(folder)) as it:
            names = [e.name for e in it if e.name.lower().endswith(".jsonl") and e.is_file()]
    except OSError:
        return []
    files = [folder / n for n in names]
    rows: list[tuple[str, float, dict]] = []
    for p in files:
        st = os.stat(lp(p))
        last = _last_timestamp(p)
        rows.append((last or "", st.st_mtime, {
            "sid": p.stem,
            "title": session_title(p, folder / p.stem),
            "last_activity": last,
            "size": st.st_size,
        }))
    rows.sort(key=lambda r: (r[0], r[1]), reverse=True)
    return [r[2] for r in rows]
