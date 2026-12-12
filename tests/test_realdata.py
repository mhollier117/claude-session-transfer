"""Real-data harness (Task 14): this machine's own Claude Code sessions, round-tripped through fake machines.

Opt-in: set ST_REAL_SESSIONS=1. Up to eight sessions are picked from %USERPROFILE%\\.claude\\projects, which is
only ever read. Each is copied into machine A (same project folder names), exported session-only, and imported
into machine B at tmp/b/work/<name>. A's home is the real home string, so the old paths in the real transcripts
map; A's claude dir, staging folder, zip and temp folder all live under tmp, as does everything of B's.

What is checked, per session (the zip's transcript and session-folder .jsonl files are the source):
- the import's own verification passes;
- every installed string outside skipped blocks equals PathMap(plan pairs).map_text(the source string); skipped
  blocks and signatures are verbatim; a line the map leaves alone is written byte for byte;
- an independent re-scan of B's Claude data (fresh regex, the four path forms, PathMap's boundaries) finds no
  old home and no old launch folder outside skipped blocks, except where the text is a path under B's folder
  (tmp\\b): tmp sits under the real home, so every new path starts with the old home;
- thinking blocks and signatures are as many as in the source.

A table of per-session results is printed at the end and saved as realdata-results.json in pytest's basetemp
("copy s" is copying into A plus the export). The harness's own checks are tested at the bottom of this file on
made-up strings; those tests always run.
"""

from __future__ import annotations

import atexit
import dataclasses
import hashlib
import itertools
import json
import ntpath
import os
import re
import shutil
import sys
import tempfile
import time
import zipfile
from pathlib import Path
from typing import Iterable, Iterator

import pytest

from session_transfer import gitops
from session_transfer import transcript as tr
from session_transfer.env import encode_folder_name, lp
from session_transfer.exporter import ExportOptions, run_export
from session_transfer.importer import run_import
from session_transfer.jsonl import DROP_TYPES, is_skipped_block
from session_transfer.pathmap import PathMap
from session_transfer.planner import build_plan
from session_transfer.safetext import is_safe_local_path

ENABLED = os.environ.get("ST_REAL_SESSIONS") == "1"
REAL_HOME = Path(os.environ.get("USERPROFILE") or Path.home())
REAL_CLAUDE = REAL_HOME / ".claude"
REAL_PROJECTS = REAL_CLAUDE / "projects"

MAX_PICKS = 8
LARGE = 50 * 1024**2  # "over 50 MB"; marker scans read only files up to this size
_CHUNK = 8 * 1024**2
_MAX_PROBLEMS = 40
_TEXT_EXTS = (".json", ".md", ".txt")  # importer._TEXT_EXTS: side files path-mapped as text

needs_real_sessions = pytest.mark.skipif(not ENABLED, reason="set ST_REAL_SESSIONS=1 to run on this machine's real sessions")


def _parse(raw: bytes) -> tuple[bool, object]:
    try:
        return True, json.loads(raw)
    except (ValueError, RecursionError):
        return False, None


# --------------------------------------------------------------------------- picking (read only)


@dataclasses.dataclass(frozen=True)
class Pick:
    label: str
    folder: str  # the project folder name under projects\
    sid: str
    size: int

    def __str__(self) -> str:
        return f"{self.label}:{self.folder}/{self.sid[:8]}"


@dataclasses.dataclass(frozen=True)
class _Info:
    folder: str
    sid: str
    size: int
    mtime: float

    @property
    def path(self) -> Path:
        return REAL_PROJECTS / self.folder / f"{self.sid}.jsonl"


_MARKERS = {
    "thinking": b'"type":"thinking"',
    "tool_use": b'"type":"tool_use"',
    "fh-delta": b'"type":"file-history-delta"',
    "compact": b'"isCompactSummary":true',
    "cwd": b'"cwd"',
}


def _transcripts(projects: Path) -> list[_Info]:
    out: list[_Info] = []
    try:
        with os.scandir(lp(projects)) as it:
            folders = sorted(e.name for e in it if e.is_dir())
    except OSError:
        return out
    for folder in folders:
        try:
            with os.scandir(lp(projects / folder)) as it:
                for e in it:
                    if e.name.endswith(".jsonl") and e.is_file():
                        st = e.stat()
                        out.append(_Info(folder, e.name[: -len(".jsonl")], st.st_size, st.st_mtime))
        except OSError:
            continue
    return out


# A transcript written to in the last ten minutes may belong to a running session (the controller's own, for one):
# it is never read where it lies, only copied (briefly opened) to a snapshot that the picker then reads.
_RECENT_SECONDS = 600
_snapshot_root: Path | None = None
_snapshots: dict[tuple[str, str], Path] = {}


def _readable(info: _Info) -> Path:
    """The path to read info's transcript from: the real one, or for a recent one a snapshot copy in a temp
    folder that is removed when the process exits."""
    global _snapshot_root
    if time.time() - info.mtime >= _RECENT_SECONDS:
        return info.path
    key = (info.folder, info.sid)
    if key not in _snapshots:
        if _snapshot_root is None:
            _snapshot_root = Path(tempfile.mkdtemp(prefix="st-realdata-snapshots-"))
            atexit.register(shutil.rmtree, str(_snapshot_root), True)
        copy = _snapshot_root / info.folder / f"{info.sid}.jsonl"
        os.makedirs(lp(copy.parent), exist_ok=True)
        try:
            shutil.copyfile(lp(info.path), lp(copy))
        except OSError:
            Path(lp(copy)).unlink(missing_ok=True)
            return copy  # unreadable: reading the missing copy finds nothing
        _snapshots[key] = copy
    return _snapshots[key]


def _markers(info: _Info) -> set[str]:
    """Which _MARKERS the transcript's bytes hold (chunked, with an overlap so none is split)."""
    found: set[str] = set()
    keep = max(len(m) for m in _MARKERS.values()) - 1
    tail = b""
    try:
        with open(lp(_readable(info)), "rb") as f:
            while len(found) < len(_MARKERS):
                chunk = f.read(_CHUNK)
                if not chunk:
                    break
                data = tail + chunk
                found.update(k for k, m in _MARKERS.items() if k not in found and m in data)
                tail = data[-keep:]
    except OSError:
        return set()
    return found


def _cwd(info: _Info) -> str | None:
    """The first cwd the transcript records (None: no launch folder, so not exportable). Stops there."""
    try:
        with open(lp(_readable(info)), "rb") as f:
            for raw in f:
                if b'"cwd"' in raw:
                    obj = _parse(raw)[1]
                    cwd = obj.get("cwd") if isinstance(obj, dict) else None
                    if isinstance(cwd, str) and cwd:
                        return cwd
    except OSError:
        pass
    return None


def _has_subagents(info: _Info) -> bool:
    try:
        with os.scandir(lp(REAL_PROJECTS / info.folder / info.sid / "subagents")) as it:
            return any(e.name.endswith(".jsonl") for e in it)
    except OSError:
        return False


def pick_sessions(projects: Path) -> list[Pick]:
    """Task 14's picks, each a different session, at most MAX_PICKS. Reads only, and a recently written
    transcript only through a snapshot copy (_readable)."""
    infos = sorted(_transcripts(projects), key=lambda i: (i.size, i.folder, i.sid))
    by_flag: dict[str, list[_Info]] = {"thinking": [], "fh-delta": [], "compact": []}
    enough = 4  # each kind is picked after at most three others, so four candidates always leave a new one
    for info in infos:  # smallest first
        if info.size > LARGE or all(len(v) >= enough for v in by_flag.values()):
            break
        m = _markers(info)
        if "cwd" not in m:
            continue  # no launch folder recorded: not exportable
        if {"thinking", "tool_use"} <= m:
            by_flag["thinking"].append(info)
        for flag in ("fh-delta", "compact"):
            if flag in m:
                by_flag[flag].append(info)

    picks: list[Pick] = []
    taken: set[tuple[str, str]] = set()

    def take(label: str, candidates: Iterable[_Info], check=None) -> None:
        for info in candidates:
            if (info.folder, info.sid) in taken or (check is not None and not check(info)):
                continue
            if _cwd(info) is None:
                continue
            taken.add((info.folder, info.sid))
            picks.append(Pick(label, info.folder, info.sid, info.size))
            return

    take("thinking", by_flag["thinking"])
    take("subagents", infos, _has_subagents)
    take("fh-delta", by_flag["fh-delta"])
    take("compact", by_flag["compact"])
    take("over-50mb", (i for i in infos if i.size > LARGE))
    # OneDrive first (its launch folder lies under the home folder, so the launch and home pairs overlap),
    # else a launch folder with a space; a session that used tools, so paths under it appear in it.
    onedrive = (i for i in infos if "onedrive" in i.folder.casefold())
    spaced = (i for i in infos if " " in (_cwd(i) or ""))
    take("onedrive-space", itertools.chain(onedrive, spaced), lambda i: "tool_use" in _markers(i))
    newest = sorted(infos, key=lambda i: i.mtime, reverse=True)
    take("newest-1", newest)
    take("newest-2", newest)
    return picks[:MAX_PICKS]


PICKS: list[Pick] = pick_sessions(REAL_PROJECTS) if ENABLED else []


# --------------------------------------------------------------------------- copying into machine A


def _copy_file(src: Path, dst: Path) -> None:
    os.makedirs(lp(dst.parent), exist_ok=True)
    shutil.copy2(lp(src), lp(dst))


def _copy_tree(src: Path, dst: Path) -> int:
    """Copy a folder (a live session may add or remove files meanwhile: a vanished file is skipped)."""
    if not os.path.isdir(lp(src)):
        return 0
    n = 0
    base = lp(src)
    for dirpath, _dirs, names in os.walk(base):
        rel = os.path.relpath(dirpath, base)
        for name in names:
            try:
                _copy_file(Path(dirpath) / name, dst / rel / name)
                n += 1
            except FileNotFoundError:
                continue
    return n


def copy_session(pick: Pick, claude: Path, scratch: Path) -> Path:
    """Copy one real session's Claude data into the fake claude dir, keeping folder names. Returns the
    copied transcript. The transcript is copied first: the newest sessions are live and being appended.
    Every real file is only copied; what is read (the transcript's cwd, history.jsonl) is read from the copy.
    scratch (under tmp) holds the copy of history.jsonl, which every running session appends to."""
    src_folder = REAL_PROJECTS / pick.folder
    dst_folder = claude / "projects" / pick.folder
    transcript = dst_folder / f"{pick.sid}.jsonl"
    _copy_file(src_folder / f"{pick.sid}.jsonl", transcript)
    _copy_tree(src_folder / pick.sid, dst_folder / pick.sid)
    _copy_tree(REAL_CLAUDE / "file-history" / pick.sid, claude / "file-history" / pick.sid)
    _copy_tree(REAL_CLAUDE / "tasks" / pick.sid, claude / "tasks" / pick.sid)
    try:
        with os.scandir(lp(REAL_CLAUDE / "todos")) as it:
            todos = [e.name for e in it if e.name.startswith(f"{pick.sid}-") and e.is_file()]
    except OSError:
        todos = []
    for name in todos:
        _copy_file(REAL_CLAUDE / "todos" / name, claude / "todos" / name)

    # Memory, where the exporter looks for it: under the repo root's folder name and the launch folder's
    # for a trusted launch folder, else the session's own project folder (R45).
    names = {pick.folder}
    cwd, matched = tr.launch_cwd(transcript, pick.folder)
    if cwd and matched and is_safe_local_path(cwd):
        names.add(encode_folder_name(cwd))
        if os.path.isdir(lp(cwd)):
            names.add(encode_folder_name(str(gitops.memory_root(Path(cwd)))))
    for name in sorted(names):
        _copy_tree(REAL_PROJECTS / name / "memory", claude / "projects" / name / "memory")

    # This session's history.jsonl lines, and the paste-cache files they name (from a copy: it is live).
    needle = pick.sid.encode("ascii")
    hashes: set[str] = set()
    history = scratch / "history.jsonl"
    try:
        _copy_file(REAL_CLAUDE / "history.jsonl", history)
        with open(lp(history), "rb") as fin, open(lp(claude / "history.jsonl"), "ab") as fout:
            for raw in fin:
                if needle not in raw or not raw.endswith(b"\n"):
                    continue
                obj = _parse(raw)[1]
                if not isinstance(obj, dict) or obj.get("sessionId") != pick.sid:
                    continue
                fout.write(raw)
                pasted = obj.get("pastedContents")
                for v in (pasted.values() if isinstance(pasted, dict) else ()):
                    h = v.get("contentHash") if isinstance(v, dict) else None
                    if isinstance(h, str) and re.fullmatch(r"[0-9a-f]{1,64}", h):
                        hashes.add(h)
    except FileNotFoundError:
        pass
    for h in sorted(hashes):
        for p in (REAL_CLAUDE / "paste-cache").glob(f"{h}.*"):
            _copy_file(p, claude / "paste-cache" / p.name)
    return transcript


# --------------------------------------------------------------------------- the independent re-scan

# PathMap's boundaries, written again: a path must not start inside a word or another path (a JSON escape
# \n \r \t \b \f just before it is a boundary; a drive form may follow "/", as in file:///C:/), and must end
# at the end of the text, a character that cannot continue a name, or a "." that starts no name part.
_LEFT_DRIVE = r"(?:(?<![A-Za-z0-9_.\-])|(?<=\\[nrtbf]))"
_LEFT_GIT = r"(?:(?<![A-Za-z0-9_.\-/])|(?<=\\[nrtbf]))"
_RIGHT = r"(?=\Z|[^A-Za-z0-9_.\-]|\.(?![A-Za-z0-9_]))"


def path_regex(prefixes: Iterable[str]) -> re.Pattern[str] | None:
    """Any of the prefixes in the four forms (\\, doubled \\, /, Git Bash /c/...), case-insensitive."""
    alts: list[str] = []
    for prefix in prefixes:
        parts = [c for c in re.split(r"[\\/]+", prefix) if c]
        if not parts:
            continue
        for sep in (r"\\\\", r"\\", "/"):
            alts.append(_LEFT_DRIVE + sep.join(re.escape(c) for c in parts) + _RIGHT)
        drive = re.fullmatch(r"([A-Za-z]):", parts[0])
        if drive:
            alts.append(_LEFT_GIT + "/" + drive.group(1) + "".join("/" + re.escape(c) for c in parts[1:]) + _RIGHT)
    return re.compile("|".join(alts), re.IGNORECASE) if alts else None


class Rescan:
    """Old home / old launch folder left in B's data, ignoring text that is a path under B's own folder (tmp\\b:
    every new path is one, and it sits under the old home). A machine-A path under tmp\\a is still a hit."""

    # Characters re.IGNORECASE matches to ASCII letters (U+0130, U+0131, U+017F, U+212A): a string holding one
    # skips the needle shortcut below.
    _FOLDS = re.compile("[\u0130\u0131\u017f\u212a]")

    def __init__(self, old: list[str], new_root: Path):
        self.old_re = path_regex(old)
        self.new_re = path_regex([str(new_root)])
        # Every match holds each prefix's last component, so a string without any of them cannot match.
        # (A bare drive's Git Bash form /c has no colon: its needle is "", which every string holds.)
        lasts = [[c for c in re.split(r"[\\/]+", p) if c][-1].lower() for p in old]
        self.needles = ["" if re.fullmatch(r"[a-z]:", c) else c for c in lasts]
        self.hits: list[str] = []
        self.excluded_lines = 0  # installed lines that are not JSON (copied as written by design)

    def text(self, s: str, where: str) -> None:
        if self.old_re is None:
            return
        low = s.lower()
        if not any(n in low for n in self.needles) and not self._FOLDS.search(s):
            return
        for m in self.old_re.finditer(s):
            if self.new_re.match(s, m.start()):
                continue
            if len(self.hits) < _MAX_PROBLEMS:
                lo = max(0, m.start() - 60)
                self.hits.append(f"{where}: ...{s[lo:m.end() + 60]!r}...")
            else:
                self.hits.append("")  # counted, not shown

    def value(self, v, where: str) -> None:
        """Every string (keys too) outside skipped blocks and signature values."""
        if isinstance(v, str):
            self.text(v, where)
        elif isinstance(v, list):
            for x in v:
                self.value(x, where)
        elif isinstance(v, dict):
            if is_skipped_block(v):
                return
            for k, x in v.items():
                self.text(k, where)
                if k != "signature":
                    self.value(x, where)

    def jsonl(self, path: Path, label: str) -> None:
        with open(lp(path), "rb") as f:
            for n, raw in enumerate(f, 1):
                if not raw.strip():
                    continue
                ok, obj = _parse(raw)
                if not ok:
                    self.excluded_lines += 1
                    continue
                self.value(obj, f"{label}:{n}")

    def tree(self, claude: Path) -> int:
        """B's Claude data, except what the import copies byte for byte by design (file-history, paste-cache,
        side files that are not .jsonl/.json/.md/.txt) and its own bookkeeping (session-transfer\\)."""
        scanned = 0
        base = lp(claude)
        skip = {"file-history", "paste-cache", "session-transfer"}
        for dirpath, dirs, names in os.walk(base):
            if os.path.normcase(dirpath) == os.path.normcase(base):
                dirs[:] = [d for d in dirs if d not in skip]
            for name in names:
                path = Path(dirpath) / name
                label = os.path.relpath(str(path), base)
                if name.endswith(".jsonl"):
                    self.jsonl(path, label)
                elif name.lower().endswith(_TEXT_EXTS):
                    try:
                        self.text(Path(path).read_bytes().decode("utf-8"), label)
                    except UnicodeDecodeError:
                        continue  # copied as bytes
                else:
                    continue
                scanned += 1
        return scanned


# --------------------------------------------------------------------------- the equality walk


def _problem(problems: list[str], msg: str) -> None:
    problems.append(msg if len(problems) < _MAX_PROBLEMS else "")


def _short(v) -> str:
    s = repr(v)
    return s if len(s) <= 160 else s[:160] + "..."


def walk_pair(s, d, pm: PathMap, where: str, problems: list[str]) -> bool:
    """d must be s with every string outside skipped blocks (keys too) mapped by pm, skipped blocks and
    signature values verbatim. Returns whether the map changes anything in s."""
    if isinstance(s, str):
        want = pm.map_text(s)
        if d != want:
            _problem(problems, f"{where}: installed {_short(d)}, expected {_short(want)}")
        return want != s
    if isinstance(s, list):
        if not isinstance(d, list) or len(d) != len(s):
            _problem(problems, f"{where}: list shape changed")
            return True
        changed = False
        for i, (sv, dv) in enumerate(zip(s, d)):
            changed |= walk_pair(sv, dv, pm, f"{where}[{i}]", problems)
        return changed
    if isinstance(s, dict):
        if is_skipped_block(s):
            if d != s:
                _problem(problems, f"{where}: skipped block {s.get('type')!r} changed")
            return False
        if not isinstance(d, dict) or len(d) != len(s):
            _problem(problems, f"{where}: object shape changed")
            return True
        changed = False
        for (sk, sv), (dk, dv) in zip(s.items(), d.items()):
            want = pm.map_text(sk)
            if dk != want:
                _problem(problems, f"{where}: key {_short(dk)}, expected {_short(want)}")
            changed |= want != sk
            if sk == "signature":
                if dv != sv:
                    _problem(problems, f"{where}.signature changed")
            else:
                changed |= walk_pair(sv, dv, pm, f"{where}.{sk[:40]}", problems)
        return changed
    if type(d) is not type(s) or d != s:
        _problem(problems, f"{where}: {_short(d)} != {_short(s)}")
    return False


def protected_counts(v) -> tuple[int, int]:
    """(thinking and redacted_thinking blocks, signature keys) anywhere in v."""
    thinking = signatures = 0
    stack = [v]
    while stack:
        x = stack.pop()
        if isinstance(x, dict):
            if x.get("type") in ("thinking", "redacted_thinking"):
                thinking += 1
            signatures += "signature" in x
            stack.extend(x.values())
        elif isinstance(x, list):
            stack.extend(x)
    return thinking, signatures


def _dropped(obj) -> bool:
    return isinstance(obj, dict) and isinstance(obj.get("type"), str) and obj["type"] in DROP_TYPES


def check_jsonl(src_lines: Iterable[bytes], dst: Path, pm: PathMap, label: str, problems: list[str]) -> dict:
    """Pair the source's kept lines with the installed file's lines and check each (see walk_pair)."""
    c = {"lines": 0, "dropped": 0, "invalid": 0, "changed": 0,
         "thinking": [0, 0], "signatures": [0, 0]}  # [source, installed]
    with open(lp(dst), "rb") as fd:
        installed: Iterator[bytes] = iter(fd)
        for n, sraw in enumerate(src_lines, 1):
            c["lines"] += 1
            ok, sobj = _parse(sraw) if sraw.strip() else (False, None)
            if ok and _dropped(sobj):
                c["dropped"] += 1
                continue
            draw = next(installed, None)
            if draw is None:
                _problem(problems, f"{label}:{n}: the installed file ends early")
                return c
            if not ok:
                c["invalid"] += bool(sraw.strip())
                if draw != sraw:
                    _problem(problems, f"{label}:{n}: a line that is not JSON was changed")
                continue
            dok, dobj = _parse(draw)
            if not dok:
                _problem(problems, f"{label}:{n}: the installed line is not JSON")
                continue
            changed = walk_pair(sobj, dobj, pm, f"{label}:{n}", problems)
            if changed:
                c["changed"] += 1
            elif draw != sraw:
                _problem(problems, f"{label}:{n}: an unchanged line was not written byte for byte")
            for i, obj in enumerate((sobj, dobj)):
                t, s = protected_counts(obj)
                c["thinking"][i] += t
                c["signatures"][i] += s
        extra = sum(1 for _ in installed)
        if extra:
            _problem(problems, f"{label}: the installed file has {extra} lines too many")
    if c["thinking"][0] != c["thinking"][1] or c["signatures"][0] != c["signatures"][1]:
        _problem(problems, f"{label}: thinking {c['thinking']}, signatures {c['signatures']} (source, installed)")
    return c


def _complete_lines_sha(path: Path) -> str:
    """sha256 of the file up to its last newline (the cut drops a half-written last line)."""
    h = hashlib.sha256()
    with open(lp(path), "rb") as f:
        for raw in f:
            if raw.endswith(b"\n"):
                h.update(raw)
    return h.hexdigest()


def _dest_name(manifest: dict, sid: str) -> str:
    src = manifest["source"]
    launch = src.get("launch_folder") or src.get("launch_folder_unverified") or ""
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", ntpath.basename(launch.rstrip("\\/")))[:40].strip(" .")
    return name or sid[:8]


# --------------------------------------------------------------------------- the test

_RESULTS: list[dict] = []


@pytest.fixture(scope="module", autouse=True)
def _summary(request, tmp_path_factory):
    yield
    if not _RESULTS:
        return
    out = tmp_path_factory.getbasetemp() / "realdata-results.json"
    out.write_text(json.dumps(_RESULTS, indent=2), encoding="utf-8")
    rep = request.config.pluginmanager.get_plugin("terminalreporter")
    if rep is None:
        return
    rep.write_line("")
    rep.write_line(f"{'session':<70} {'MB':>8} {'lines':>8} {'changed':>8} {'side':>4} {'ok':>3} "
                   f"{'copy s':>6} {'imp s':>6} {'chk s':>6}")
    for r in _RESULTS:
        rep.write_line(f"{r['session'][:70]:<70} {r['mb']:>8.1f} {r['lines']:>8} {r['changed']:>8} "
                       f"{r['side_jsonl']:>4} {'yes' if r['ok'] else 'NO':>3} {r['copy_export_s']:>6.1f} "
                       f"{r['import_s']:>6.1f} {r['check_s']:>6.1f}")
    rep.write_line(f"results: {out}")


@pytest.mark.realdata
@needs_real_sessions
@pytest.mark.parametrize("pick", PICKS, ids=[p.label for p in PICKS])
def test_real_session_round_trip(pick: Pick, machine, tmp_path, monkeypatch):
    temp = tmp_path / "temp"
    temp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(temp))  # the exporter's scratch folder stays under tmp
    a = dataclasses.replace(machine("a"), home=REAL_HOME)  # real home string; claude dir and staging in tmp
    b = machine("b")
    assert not str(a.claude_dir).casefold().startswith(str(REAL_CLAUDE).casefold() + "\\")

    t0 = time.perf_counter()
    copied = copy_session(pick, a.claude_dir, tmp_path / "snapshots")
    exp = run_export(a, ExportOptions(session_id=pick.sid, out=tmp_path / "zips" / "session.zip",
                                      session_only=True, cut="end"))
    t1 = time.perf_counter()
    zip_path = Path(exp["zip"])
    zf = zipfile.ZipFile(lp(zip_path))
    manifest = json.loads(zf.read("manifest.json"))
    dest = tmp_path / "b" / "work" / _dest_name(manifest, pick.sid)
    plan = build_plan(b, zip_path, dest)  # writes nothing; run_import builds the same pairs
    report = run_import(b, zip_path, dest)
    t2 = time.perf_counter()

    problems: list[str] = []
    assert report["status"] == "new" and report["session_action"] == "install", report
    pm = PathMap(plan.pathmap_pairs)
    target = plan.target_project_dir

    # The zip's transcript is the copied transcript's complete lines (cut "end").
    arc = f"claude/transcript/{pick.sid}.jsonl"
    if hashlib.sha256(zf.read(arc)).hexdigest() != _complete_lines_sha(copied):
        _problem(problems, "the zip's transcript is not the copied transcript's complete lines")

    with zf.open(arc) as f:
        main = check_jsonl(f, target / f"{pick.sid}.jsonl", pm, "transcript", problems)
    side_prefix = f"claude/session/{pick.sid}/"
    side_jsonl = text_files = 0
    for entry in manifest["files"]:
        path = entry["path"]
        if path.startswith(side_prefix):
            installed = target / pick.sid / Path(*path[len(side_prefix):].split("/"))
        elif path.startswith("claude/todos/"):
            installed = b.claude_dir / "todos" / path[len("claude/todos/"):]
        elif path.startswith(f"claude/tasks/{pick.sid}/"):
            installed = b.claude_dir / "tasks" / pick.sid / Path(*path.split("/")[3:])
        elif path.startswith("claude/memory/"):
            installed = plan.memory_dir / Path(*path.split("/")[2:])
        else:
            continue
        if path.endswith(".jsonl"):
            with zf.open(path) as f:
                check_jsonl(f, installed, pm, path, problems)
            side_jsonl += 1
        elif path.lower().endswith(_TEXT_EXTS) or path.startswith(("claude/todos/", "claude/memory/")):
            data = zf.read(path)
            try:
                want = pm.map_text(data.decode("utf-8")).encode("utf-8")
            except UnicodeDecodeError:
                want = data
            with open(lp(installed), "rb") as f:
                if f.read() != want:
                    _problem(problems, f"{path}: installed text is not map_text(source)")
            text_files += 1
    zf.close()

    src = manifest["source"]
    old = [manifest["exporter"]["home"]] + ([src["launch_folder"]] if src.get("launch_folder") else [])
    rescan = Rescan(old, tmp_path / "b")  # every new path is under B's folder
    scanned = rescan.tree(b.claude_dir)
    for hit in rescan.hits:
        _problem(problems, f"old path left: {hit}" if hit else "")
    t3 = time.perf_counter()

    _RESULTS.append({
        "session": str(pick), "mb": os.path.getsize(lp(copied)) / 1024**2,
        "lines": report["transcript"]["lines_in"], "changed": report["transcript"]["changed"],
        "dropped": report["transcript"]["dropped"], "invalid": report["transcript"]["invalid"],
        "side_jsonl": side_jsonl, "text_files": text_files, "rescanned_files": scanned,
        "rescan_excluded_lines": rescan.excluded_lines, "old_prefixes": old,
        "thinking": main["thinking"][1], "signatures": main["signatures"][1],
        "ok": report["verification"]["ok"] and not problems,
        "verification_errors": report["verification"]["errors"][:10], "problems": [p for p in problems if p][:10],
        "export_warnings": exp["warnings"], "import_warnings": report["warnings"],
        "copy_export_s": t1 - t0, "import_s": t2 - t1, "check_s": t3 - t2,
    })

    assert report["verification"]["ok"], report["verification"]["errors"]
    shown = [p for p in problems if p]
    hidden = len(problems) - len(shown)
    assert not problems, "\n".join(shown + ([f"... and {hidden} more"] if hidden else []))


# --------------------------------------------------------------------------- the export cut on real transcripts (R52)
# What a human prompt and an export invocation are, written again here (not the engine's code), so the engine's
# cut is checked against an independent reading of the same records.

_NOT_TYPED = ("<task-notification>", "[request interrupted by user", "<local-command-stdout>",
              "<local-command-stderr>", "<bash-stdout>", "<bash-stderr>")
_EXPORT_TAG = re.compile(r"<command-name>/?[\w:.-]*session-export</command-name>", re.IGNORECASE)
_BG = b'"sessionKind":"bg"'
_EXPORT_MARK = b"session-export"


def _first_text(o: dict) -> tuple[str, bool]:
    """(the string content or first text block, whether the content is a prompt's: text and no tool result)."""
    m = o.get("message")
    c = m.get("content") if isinstance(m, dict) else None
    if isinstance(c, str):
        return c, True
    if isinstance(c, list):
        types = [b.get("type") for b in c if isinstance(b, dict)]
        if "tool_result" in types or "text" not in types:
            return "", False
        return next(b.get("text", "") for b in c if isinstance(b, dict) and b.get("type") == "text"), True
    return "", False


def human_prompt(o: dict) -> bool:
    """A typed prompt, a slash command, or a message typed into the running turn (a human queued_command)."""
    if o.get("isSidechain") is True:
        return False
    if o.get("type") == "attachment":
        a = o.get("attachment")
        if not isinstance(a, dict) or a.get("type") != "queued_command" or a.get("isMeta") is True:
            return False
        origin = a.get("origin") if isinstance(a.get("origin"), dict) else o.get("origin")
        if isinstance(origin, dict) and isinstance(origin.get("kind"), str):
            return origin["kind"] == "human"
        return a.get("humanTurn") is True or o.get("humanTurn") is True
    if o.get("type") != "user" or any(o.get(k) is True for k in ("isMeta", "isCompactSummary", "isVisibleInTranscriptOnly")):
        return False
    origin = o.get("origin")
    if isinstance(origin, dict) and isinstance(origin.get("kind"), str) and origin["kind"] != "human":
        return False
    text, ok = _first_text(o)
    return ok and bool(text) and not text.lstrip().lower().startswith(_NOT_TYPED)


def export_invocation(o: dict) -> bool:
    """An assistant Skill call of the export skill, or the export slash command typed by a human."""
    if o.get("isSidechain") is True:
        return False
    content = o["message"].get("content") if isinstance(o.get("message"), dict) else None
    if o.get("type") == "user":
        texts = [content] if isinstance(content, str) else [
            b.get("text") for b in content or [] if isinstance(b, dict) and isinstance(b.get("text"), str)]
        return human_prompt(o) and any(_EXPORT_TAG.search(t) for t in texts)
    if o.get("type") != "assistant":
        return False
    for b in content if isinstance(content, list) else []:
        if isinstance(b, dict) and b.get("type") == "tool_use" and b.get("name") == "Skill":
            skill = (b.get("input") or {}).get("skill")
            if isinstance(skill, str) and skill.lower().endswith("session-export"):
                return True
    return False


@dataclasses.dataclass
class _Reading:
    ends: list[int]  # byte offset after each complete line
    prompts: list[int]  # lines of human prompts
    anchors: list[int]  # those with a uuid (one can be the export prompt)
    invocation: int | None  # the last export invocation's line


def read_transcript(path: Path) -> _Reading:
    ends: list[int] = []
    prompts: list[int] = []
    anchors: list[int] = []
    invocation = None
    off = 0
    with open(lp(path), "rb") as f:
        for n, raw in enumerate(f):
            if not raw.endswith(b"\n"):
                break
            off += len(raw)
            ends.append(off)
            ok, o = _parse(raw)
            if not ok or not isinstance(o, dict):
                continue
            if human_prompt(o):
                prompts.append(n)
                if isinstance(o.get("uuid"), str) and o["uuid"]:
                    anchors.append(n)
            if export_invocation(o):
                invocation = n
    return _Reading(ends, prompts, anchors, invocation)


def cut_problems(path: Path, reading: _Reading, label: str) -> list[str]:
    """The engine's last-prompt cut against the reading: every human prompt before the export prompt is kept;
    the export prompt is the last human prompt at or before the invocation (or, without one, the last human
    prompt), unless the invocation's turn opened later; the invocation itself is never kept; and the summary
    counts the prompts after the export prompt."""
    try:
        cut = tr.find_cut(path, "last-prompt")
    except ValueError as e:
        return [f"{label}: find_cut failed: {e}"]
    inv = reading.invocation
    before = [p for p in reading.anchors if inv is None or p <= inv]
    last = before[-1] if before else None
    out: list[str] = []
    if last is not None:
        if cut.keep_lines < last:
            dropped = sum(1 for p in reading.prompts if last > p >= cut.keep_lines)
            out.append(f"{label}: cut at line {cut.keep_lines}, before the export prompt at line {last} "
                       f"({dropped} earlier prompts left out)")
        elif inv is None and cut.keep_lines != last:
            out.append(f"{label}: no invocation, cut at line {cut.keep_lines}, not at the last prompt (line {last})")
    if inv is not None and cut.keep_lines > inv:
        out.append(f"{label}: cut at line {cut.keep_lines}, after the invocation at line {inv}")
    total = getattr(cut, "total_lines", None)  # getattr: the same checks also run against an older engine
    if total != len(reading.ends):
        out.append(f"{label}: total_lines {total}, expected {len(reading.ends)}")
    after = sum(1 for p in reading.prompts if p > cut.keep_lines)
    if getattr(cut, "human_prompts_after_cut", None) != after:
        out.append(f"{label}: human_prompts_after_cut {getattr(cut, 'human_prompts_after_cut', None)}, expected {after}")
    return out


def _synthetic_skill_call() -> bytes:
    """An export Skill call, shaped like a real one, appended to a prefix: the anchor path on real records."""
    rec = {"parentUuid": None, "isSidechain": False, "type": "assistant", "uuid": "st-synthetic-skill-call",
           "timestamp": "2099-01-01T00:00:00.000Z",
           "message": {"role": "assistant", "content": [{"type": "tool_use", "id": "toolu_st_synthetic",
                                                        "name": "Skill",
                                                        "input": {"skill": "session-transfer:session-export"}}]}}
    return json.dumps(rec, separators=(",", ":")).encode("utf-8") + b"\n"


def prefix_problems(copy: Path, reading: _Reading, scratch: Path, samples: int, label: str) -> tuple[int, list[str]]:
    """As if the export had been asked for at an earlier prompt: the copy cut right after a sampled human prompt
    (hand-run: no invocation), and again with an export Skill call after it. Either way the cut must be at that
    prompt, keeping every earlier one. Returns (prefixes checked, problems)."""
    if not reading.anchors:
        return 0, []
    k = len(reading.anchors)
    picks = sorted({reading.anchors[round(i * (k - 1) / max(1, samples - 1))] for i in range(samples)})
    checked = 0
    problems: list[str] = []
    prefix = scratch / "prefix.jsonl"
    with open(lp(copy), "rb") as src:
        for p in picks:
            src.seek(0)
            body = src.read(reading.ends[p])
            for synthetic in (False, True):
                with open(lp(prefix), "wb") as out:
                    out.write(body)
                    if synthetic:
                        out.write(_synthetic_skill_call())
                checked += 1
                try:
                    cut = tr.find_cut(prefix, "last-prompt")
                except ValueError as e:
                    problems.append(f"{label}@{p}{'+skill' if synthetic else ''}: find_cut failed: {e}")
                    continue
                if cut.keep_lines != p:
                    dropped = sum(1 for q in reading.prompts if p > q >= cut.keep_lines)
                    problems.append(f"{label}@{p}{'+skill' if synthetic else ''}: cut at line {cut.keep_lines}, "
                                    f"not at the prompt (line {p}); {dropped} earlier prompts left out")
    return checked, problems


_index: dict[bytes, list[_Info]] | None = None


def transcripts_with(marker: bytes) -> list[_Info]:
    """Real transcripts whose bytes hold marker (one scan for both markers, cached). Read only; a recent one only
    through a snapshot copy (_readable)."""
    global _index
    if _index is None:
        _index = {_BG: [], _EXPORT_MARK: []}
        keep = max(len(m) for m in _index) - 1
        for info in _transcripts(REAL_PROJECTS):
            found: set[bytes] = set()
            tail = b""
            try:
                with open(lp(_readable(info)), "rb") as f:
                    while len(found) < len(_index):
                        chunk = f.read(_CHUNK)
                        if not chunk:
                            break
                        data = tail + chunk
                        found.update(m for m in _index if m in data)
                        tail = data[-keep:]
            except OSError:
                continue
            for m in found:
                _index[m].append(info)
    return list(_index[marker])


def _copy_out(info: _Info, folder: Path) -> Path:
    """The transcript copied into folder; everything after this reads the copy only."""
    copy = folder / info.folder / f"{info.sid}.jsonl"
    os.makedirs(lp(copy.parent), exist_ok=True)
    shutil.copyfile(lp(_readable(info)), lp(copy))
    return copy


@pytest.mark.realdata
@needs_real_sessions
def test_cut_keeps_every_prompt_in_background_sessions(tmp_path):
    """R52 on every local background session (sessionKind "bg"), copied to tmp first: the cut keeps every human
    prompt before the export prompt. No real one holds an export invocation, so each is checked whole (the last
    prompt) and at sampled earlier prompts, by hand and with an export Skill call after the prompt."""
    infos = transcripts_with(_BG)
    if not infos:
        pytest.skip("no background session on this machine")
    problems: list[str] = []
    rows: list[str] = []
    for info in infos:
        copy = _copy_out(info, tmp_path / "copies")
        reading = read_transcript(copy)
        label = f"{info.folder}/{info.sid[:8]}"
        problems += cut_problems(copy, reading, label)
        samples = 3 if info.size > 100 * 1024**2 else 12
        checked, found = prefix_problems(copy, reading, tmp_path, samples, label)
        problems += found
        rows.append(f"{label}: {len(reading.ends)} lines, {len(reading.prompts)} prompts, {checked} prefixes")
        copy.unlink()
    print("\n".join(rows))
    assert not problems, "\n".join(problems[:_MAX_PROBLEMS])


@pytest.mark.realdata
@needs_real_sessions
def test_cut_real_transcripts_that_name_the_export_skill(tmp_path):
    """The general check (it replaces one hard-coded transcript): every local transcript that names the export
    skill, copied to tmp first. The cut is at the export prompt of its last invocation, or without one at the
    last human prompt, and keeps every prompt before it; the cut copy holds no export prompt."""
    infos = transcripts_with(_EXPORT_MARK)
    if not infos:
        pytest.skip("no transcript names the export skill on this machine")
    problems: list[str] = []
    for info in infos:
        copy = _copy_out(info, tmp_path / "copies")
        label = f"{info.folder}/{info.sid[:8]}"
        problems += cut_problems(copy, read_transcript(copy), label)
        try:
            cut = tr.find_cut(copy, "last-prompt")
        except ValueError:
            continue
        dst = tmp_path / "cut.jsonl"
        tr.write_cut_copy(copy, dst, cut)
        if cut.export_prompt_uuid in tr.message_uuids(dst):
            problems.append(f"{label}: the cut copy holds the export prompt {cut.export_prompt_uuid}")
    assert not problems, "\n".join(problems[:_MAX_PROBLEMS])


# --------------------------------------------------------------------------- the harness's own checks
# These run in every suite (no real data): a check that cannot fail would make the real-data run meaningless.

_OLD_HOME = r"C:\Users\mhollier"
_OLD_LAUNCH = r"C:\work\my proj"
_TMP = Path(r"C:\Users\mhollier\AppData\Local\Temp\pytest-of-mhollier\pytest-7\test_x0")
_NEW = str(_TMP / "b" / "Users" / "b")


def _hits(text: str) -> list[str]:
    r = Rescan([_OLD_HOME, _OLD_LAUNCH], _TMP / "b")
    r.text(text, "t")
    return r.hits


def test_rescan_finds_a_leftover_old_path_in_every_form():
    for s in (r"C:\Users\mhollier\Documents\a.txt", "C:/Users/mhollier/a", r"C:\\Users\\mhollier\\a",
              "/c/Users/mhollier/a", r"see c:\USERS\MHOLLIER.", r"line\nC:\Users\mhollier", "file:///C:/Users/mhollier",
              r"C:\work\my proj\a.py", "C:/work/my proj", "/c/work/my proj/x",
              "C:\\Users\\mholl\u0131er\\a",  # dotless i: re.IGNORECASE matches it, str.lower() does not
              str(_TMP / "a" / "Users" / "a" / ".claude") + r"\x"):  # machine A's folder is not a new path
        assert _hits(s), s


def test_rescan_ignores_new_paths_and_other_names():
    new_forms = (_NEW + r"\a.txt", _NEW.replace("\\", "/") + "/a", _NEW.replace("\\", "\\\\") + "\\\\a",
                 "/c" + _NEW[2:].replace("\\", "/") + "/a", str(_TMP / "b" / "work" / "my proj") + r"\x")
    for s in new_forms + (r"C:\Users\mhollier2\a", r"C:\Users\mhollier.old", r"xC:\Users\mhollier",
                          "/mnt/c/Users/mhollier", r"C:\work\my project", "nothing here"):
        assert not _hits(s), s
    assert _hits(_NEW + r"\a and C:\Users\mhollier\b")  # a leftover beside a new path still counts


def test_rescan_skips_skipped_blocks_and_signatures_but_not_keys():
    r = Rescan([_OLD_HOME], _TMP / "b")
    r.value({"content": [{"type": "thinking", "thinking": r"C:\Users\mhollier\a", "signature": "s"},
                         {"type": "image", "source": r"C:\Users\mhollier\b"},
                         {"type": "x", "encrypted_content": "e", "text": r"C:\Users\mhollier\c"}],
             "signature": r"C:\Users\mhollier\d"}, "t")
    assert r.hits == []
    r.value({r"C:\Users\mhollier\key.py": 1}, "t")
    assert len(r.hits) == 1


def test_walk_pair_flags_every_kind_of_wrong_output():
    pm = PathMap([(_OLD_HOME, _NEW)])
    src = {"cwd": r"C:\Users\mhollier\p", r"C:\Users\mhollier\k": [1, "plain"],
           "content": [{"type": "thinking", "thinking": r"C:\Users\mhollier\t", "signature": r"C:\Users\mhollier"}]}
    good = json.loads(json.dumps(src).replace(r"C:\\Users\\mhollier", _NEW.replace("\\", "\\\\"), 2))
    problems: list[str] = []
    assert walk_pair(src, good, pm, "t", problems) is True and problems == []
    assert walk_pair({"a": "plain", "n": 1}, {"a": "plain", "n": 1}, pm, "t", problems) is False

    bad_value = dict(good, cwd=src["cwd"])  # not mapped
    bad_key = {k if k == "cwd" or k == "content" else r"C:\Users\mhollier\k": v for k, v in good.items()}
    bad_block = json.loads(json.dumps(good))
    bad_block["content"][0]["thinking"] = _NEW + r"\t"  # a thinking block must stay as it was
    bad_type = json.loads(json.dumps(good).replace("[1,", "[1.0,"))
    for bad in (bad_value, bad_key, bad_block, bad_type):
        problems = []
        walk_pair(src, bad, pm, "t", problems)
        assert problems, bad


def test_a_recent_transcript_is_read_from_a_snapshot(tmp_path, monkeypatch):
    mod = sys.modules[__name__]
    projects = tmp_path / "projects"
    monkeypatch.setattr(mod, "REAL_PROJECTS", projects)
    monkeypatch.setattr(mod, "_snapshot_root", tmp_path / "snapshots")
    monkeypatch.setattr(mod, "_snapshots", {})
    for sid in ("old", "live"):
        (projects / "P").mkdir(parents=True, exist_ok=True)
        (projects / "P" / f"{sid}.jsonl").write_bytes(b'{"cwd":"C:\\\\w"}\n')
    old = _Info("P", "old", 15, time.time() - 3600)
    live = _Info("P", "live", 15, time.time())
    assert _readable(old) == old.path
    snap = _readable(live)
    assert snap != live.path and snap.is_relative_to(tmp_path / "snapshots")
    assert snap.read_bytes() == live.path.read_bytes() and _readable(live) == snap  # copied once
    live.path.write_bytes(b"appended later\n")
    assert _cwd(live) == "C:\\w" and "cwd" in _markers(live)  # both read the snapshot


def _shared_prompt_id_transcript(path: Path) -> None:
    """Four prompts under one promptId (a background session's shape), each answered."""
    recs = [{"type": "assistant", "uuid": "a0", "message": {"role": "assistant", "content": [{"type": "text", "text": "x"}]}}]
    for k in range(1, 5):
        recs.append({"type": "user", "uuid": f"p{k}", "promptId": "shared", "origin": {"kind": "human"},
                     "isSidechain": False, "message": {"role": "user", "content": f"prompt {k}"}})
        recs.append({"type": "assistant", "uuid": f"a{k}", "message": {"role": "assistant",
                                                                        "content": [{"type": "text", "text": "ok"}]}})
    path.write_bytes(b"".join(json.dumps(r).encode() + b"\n" for r in recs))


def test_cut_checks_catch_a_cut_at_the_first_shared_prompt_id(tmp_path, monkeypatch):
    """The R52 real-data checks must fail on the old behaviour (a cut at the first record carrying the export
    turn's promptId) and pass on the engine's."""
    path = tmp_path / "t.jsonl"
    _shared_prompt_id_transcript(path)
    reading = read_transcript(path)
    assert (reading.prompts, reading.anchors, reading.invocation) == ([1, 3, 5, 7], [1, 3, 5, 7], None)
    assert cut_problems(path, reading, "t") == []
    assert prefix_problems(path, reading, tmp_path, 4, "t") == (8, [])

    real = tr.find_cut

    def old_cut(p, mode, **kw):
        cut = real(p, mode, **kw)
        return tr.CutPoint(1, "a0", "p1", "shared", cut.total_lines, None, cut.human_prompts_after_cut)

    monkeypatch.setattr(tr, "find_cut", old_cut)
    assert cut_problems(path, reading, "t")  # cut at line 1, before the export prompt at line 7
    checked, problems = prefix_problems(path, reading, tmp_path, 4, "t")
    assert checked == 8 and len(problems) == 6  # every prefix but the two at the first prompt


def test_check_jsonl_flags_a_reformatted_unchanged_line_and_skips_dropped(tmp_path):
    pm = PathMap([(_OLD_HOME, _NEW)])
    src = [b'{"type":"user","text":"no path"}\n', b'{"type":"api-request","x":1}\n', b'not json\n']
    dst = tmp_path / "out.jsonl"
    dst.write_bytes(b'{"type":"user","text":"no path"}\n' + b"not json\n")
    problems: list[str] = []
    c = check_jsonl(src, dst, pm, "t", problems)
    assert problems == [] and (c["dropped"], c["invalid"]) == (1, 1)
    dst.write_bytes(b'{"type": "user", "text": "no path"}\n' + b"not json\n")  # same object, other bytes
    check_jsonl(src, dst, pm, "t", problems)
    assert any("byte for byte" in p for p in problems)
