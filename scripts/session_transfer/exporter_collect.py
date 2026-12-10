"""What goes into an export zip (spec 6.3 steps 3-5). Used by exporter.py.

The collector decides every zip entry before anything is written: it walks the project and the
Claude data, opens each file once to prove it is readable, and records what it leaves out and why.
The exporter then refuses to start a zip while anything is unreadable, so a locked file never
leaves a partial zip behind.
"""

from __future__ import annotations

import json
import ntpath
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from .archive import UnsafeZipError, check_entry_name
from .env import lp

SESSION_FILES = "session-files"

_REPARSE_POINT = 0x400  # FILE_ATTRIBUTE_REPARSE_POINT
_NAME_SURROGATE = 0x20000000  # reparse tags that point elsewhere (junction, symlink, WSL link)
_HASH_RE = re.compile(r"[0-9a-f]{8,64}")
_PLANS_HINT = re.compile(rb"(?i)plans")


@dataclass
class Item:
    src: str  # absolute path, plain form
    arc: str  # zip entry name
    kind: str  # "claude" | "project"
    size: int


@dataclass
class TreeStats:
    files: int = 0
    bytes: int = 0
    git_bytes: int = 0
    node_modules_bytes: int = 0
    venvs: list[str] = field(default_factory=list)
    reparse_points: list[str] = field(default_factory=list)
    unreadable: list[str] = field(default_factory=list)  # relative to the walked root
    git_dirs: set[str] = field(default_factory=set)  # folders whose .git folder is included ("." = root)


def is_under(child: str, parent: str) -> bool:
    """Both normcased absolute paths; compares on component boundaries."""
    parent = parent.rstrip("\\/")
    return child == parent or child.startswith(parent + "\\")


def _is_link(e: os.DirEntry) -> bool:
    """A junction, symlink or other name-surrogate reparse point.

    OneDrive placeholders are reparse points too, but not name surrogates: they are ordinary
    files to the user and must be zipped (reading them downloads them).
    """
    try:
        if e.is_symlink() or e.is_junction():
            return True
        st = e.stat(follow_symlinks=False)
    except OSError:
        return False
    attrs = getattr(st, "st_file_attributes", 0)
    return bool(attrs & _REPARSE_POINT and getattr(st, "st_reparse_tag", 0) & _NAME_SURROGATE)


def tree_size(root: str) -> int:
    total = 0
    stack = [root]
    while stack:
        d = stack.pop()
        try:
            with os.scandir(lp(d)) as it:
                for e in it:
                    if _is_link(e):
                        continue
                    try:
                        if e.is_dir(follow_symlinks=False):
                            stack.append(os.path.join(d, e.name))
                        elif e.is_file(follow_symlinks=False):
                            total += e.stat(follow_symlinks=False).st_size
                    except OSError:
                        pass
        except OSError:
            pass
    return total


def readable(path: str) -> bool:
    """Open and read one byte: catches share-mode locks and byte-range locks at the start."""
    try:
        with open(lp(path), "rb") as f:
            f.read(1)
        return True
    except OSError:
        return False


class Collector:
    def __init__(self, *, skip_paths: dict[str, str], no_git: bool, no_node_modules: bool, measure: bool):
        self.skip_paths = skip_paths  # normcased absolute path -> exclusion reason
        self.no_git = no_git
        self.no_node_modules = no_node_modules
        self.measure = measure  # size excluded .git / node_modules trees too (dry run)
        self.items: list[Item] = []
        self.excluded: list[dict] = []
        self.unreadable: list[Item] = []
        self.warnings: list[str] = []
        self.relocations: list[dict] = []
        self.claude_version: str | None = None
        self.seen: set[str] = set()  # casefolded entry names
        self.claude = TreeStats()
        self.project = TreeStats()
        self.external = TreeStats()

    # ------------------------------------------------------------------ basics

    def exclude(self, path: str, reason: str) -> None:
        self.excluded.append({"path": path, "reason": reason})

    def name_ok(self, arc: str) -> bool:
        try:
            check_entry_name(arc)
        except UnsafeZipError as e:
            self.exclude(arc, f"unsafe-name: {e}")
            return False
        return True

    def add_file(self, path: str, arc: str, kind: str, stats: TreeStats, rel: str, *,
                 size: int | None = None, in_git: bool = False, in_nm: bool = False) -> bool:
        if not self.name_ok(arc):
            return False
        folded = arc.casefold()
        if folded in self.seen:
            self.exclude(arc, "duplicate-name")
            return False
        if size is None:
            try:
                size = os.stat(lp(path)).st_size
            except OSError:
                size = 0
        if not readable(path):
            self.unreadable.append(Item(path, arc, kind, size))
            stats.unreadable.append(rel)
            return False
        self.seen.add(folded)
        self.items.append(Item(path, arc, kind, size))
        stats.files += 1
        stats.bytes += size
        if in_git:
            stats.git_bytes += size
        if in_nm:
            stats.node_modules_bytes += size
        return True

    # ------------------------------------------------------------------ walk

    def walk(self, root: str, arc_root: str, kind: str, stats: TreeStats, *, rules: bool) -> None:
        """Add every file below root. Never follows junctions or symlinks.

        With rules (the project and outside folders): folders holding pyvenv.cfg are left out,
        and .git / node_modules are measured and left out when their option says so.
        """
        stack: list[tuple[str, str, bool, bool]] = [(root, "", False, False)]
        while stack:
            dpath, drel, in_git, in_nm = stack.pop()
            darc = f"{arc_root}/{drel}" if drel else arc_root
            try:
                with os.scandir(lp(dpath)) as it:
                    entries = sorted(it, key=lambda e: e.name)
            except OSError:
                self.unreadable.append(Item(dpath, darc, kind, 0))
                stats.unreadable.append(drel or ".")
                continue
            if rules and drel and any(e.name.casefold() == "pyvenv.cfg" for e in entries):
                stats.venvs.append(drel)
                self.exclude(darc, "venv")
                continue
            children: list[tuple[str, str, bool, bool]] = []
            for e in entries:
                path = os.path.join(dpath, e.name)
                rel = f"{drel}/{e.name}" if drel else e.name
                arc = f"{arc_root}/{rel}"
                reason = self.skip_paths.get(os.path.normcase(path))
                if reason:
                    self.exclude(arc, reason)
                    continue
                if _is_link(e):
                    stats.reparse_points.append(rel)
                    self.exclude(arc, "reparse-point")
                    continue
                try:
                    is_dir = e.is_dir(follow_symlinks=False)
                    is_file = not is_dir and e.is_file(follow_symlinks=False)
                    size = e.stat(follow_symlinks=False).st_size if is_file else 0
                except OSError:
                    self.unreadable.append(Item(path, arc, kind, 0))
                    stats.unreadable.append(rel)
                    continue
                if is_dir:
                    if not self.name_ok(arc):
                        continue
                    name = e.name.casefold()
                    is_git = rules and name == ".git"
                    is_nm = rules and name == "node_modules"
                    if (is_git and self.no_git) or (is_nm and self.no_node_modules):
                        self.exclude(arc, "no-git" if is_git else "no-node-modules")
                        if self.measure:
                            n = tree_size(path)
                            if is_git or in_git:
                                stats.git_bytes += n
                            if is_nm or in_nm:
                                stats.node_modules_bytes += n
                        continue
                    if is_git:
                        stats.git_dirs.add(drel or ".")
                    children.append((path, rel, in_git or is_git, in_nm or is_nm))
                elif is_file:
                    self.add_file(path, arc, kind, stats, rel, size=size, in_git=in_git, in_nm=in_nm)
            stack.extend(reversed(children))

    # ------------------------------------------------------------------ Claude data

    def claude_tree(self, root: Path, arc_root: str) -> None:
        if os.path.isdir(lp(root)):
            self.walk(str(root), arc_root, "claude", self.claude, rules=False)

    def claude_file(self, path: Path, arc: str) -> None:
        self.add_file(str(path), arc, "claude", self.claude, arc)

    def todos(self, claude_dir: Path, sid: str) -> None:
        folder = claude_dir / "todos"
        try:
            with os.scandir(lp(folder)) as it:
                found = sorted(e.name for e in it if e.name.startswith(f"{sid}-") and e.is_file())
        except OSError:
            return
        for name in found:
            self.claude_file(folder / name, f"claude/todos/{name}")

    def history(self, claude_dir: Path, sid: str, out: Path | None) -> None:
        """This session's history.jsonl lines (copied byte for byte), and the paste-cache files they name."""
        src = claude_dir / "history.jsonl"
        if not os.path.isfile(lp(src)):
            return
        needle = sid.encode("utf-8")
        hashes: list[str] = []
        size = 0
        sink = open(lp(out), "wb") if out is not None else None
        try:
            with open(lp(src), "rb") as f:
                for raw in f:
                    if needle not in raw or not raw.endswith(b"\n"):
                        continue
                    obj = _parse(raw)
                    if obj is None or obj.get("sessionId") != sid:
                        continue
                    size += len(raw)
                    if sink is not None:
                        sink.write(raw)
                    pasted = obj.get("pastedContents")
                    if not isinstance(pasted, dict):
                        continue
                    for key, v in pasted.items():
                        if not isinstance(v, dict) or "contentHash" not in v:
                            continue  # inline content needs no cache file
                        h = v.get("contentHash")
                        if isinstance(h, str) and _HASH_RE.fullmatch(h):
                            if h not in hashes:
                                hashes.append(h)
                        else:
                            self.warnings.append(f"paste-cache-unresolved:{key}")
        except OSError:
            self.unreadable.append(Item(str(src), "claude/history.jsonl", "claude", 0))
            self.claude.unreadable.append(str(src))
            return
        finally:
            if sink is not None:
                sink.close()
        if size:
            if out is not None:
                self.claude_file(out, "claude/history.jsonl")
            else:
                self.claude.files += 1
                self.claude.bytes += size
        for h in hashes:
            p = claude_dir / "paste-cache" / f"{h}.txt"
            if os.path.isfile(lp(p)):
                self.claude_file(p, f"claude/paste-cache/{h}.txt")
            else:
                self.warnings.append(f"paste-cache-missing:{h}")

    # ------------------------------------------------------------------ outside files

    def relocate(self, items: list[Path], launch: Path, claude_dir: Path, project_included: bool) -> None:
        """Put each outside item under project/<session-files dir>/<name> (spec 6.3 step 5)."""
        if not items:
            return
        base = SESSION_FILES
        n = 1
        while os.path.lexists(lp(launch / base)):
            n += 1
            base = f"{SESSION_FILES}-{n}"
        paths = [os.path.abspath(str(p)) for p in items]
        keys = [os.path.normcase(p) for p in paths]
        launch_key = os.path.normcase(os.path.abspath(str(launch)))
        claude_key = os.path.normcase(os.path.abspath(str(claude_dir)))
        used: set[str] = set()
        done: set[str] = set()
        for path, key in zip(paths, keys):
            if key in done:
                continue
            done.add(key)
            name = ntpath.basename(path.rstrip("\\/"))
            if project_included and is_under(key, launch_key):
                self.exclude(path, "inside-project")
                continue
            if is_under(key, claude_key):
                self.exclude(path, "claude-dir")
                continue
            if any(other != key and is_under(key, other) for other in keys):
                self.exclude(path, "inside-other-external")
                continue
            if not name:
                self.exclude(path, "not-a-file-or-folder")
                continue
            if not os.path.lexists(lp(path)):
                self.unreadable.append(Item(path, f"project/{base}/{name}", "project", 0))
                self.external.unreadable.append(path)
                continue
            is_dir = os.path.isdir(lp(path))
            name = _unique(name, is_dir, used)
            arc_root = f"project/{base}/{name}"
            if not self.name_ok(arc_root):
                continue
            if is_dir:
                self.walk(path, arc_root, "project", self.external, rules=True)
            elif not self.add_file(path, arc_root, "project", self.external, path):
                continue
            self.relocations.append({"old_abs": path, "new_rel": f"{base}\\{name}"})


def _unique(name: str, is_dir: bool, used: set[str]) -> str:
    stem, ext = (name, "") if is_dir else os.path.splitext(name)
    candidate = name
    n = 1
    while candidate.casefold() in used:
        n += 1
        candidate = f"{stem}-{n}{ext}"
    used.add(candidate.casefold())
    return candidate


def _parse(raw: bytes) -> dict | None:
    try:
        obj = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    return obj if isinstance(obj, dict) else None


def plan_files(claude_dir: Path) -> list[Path]:
    folder = claude_dir / "plans"
    try:
        with os.scandir(lp(folder)) as it:
            return sorted(folder / e.name for e in it if e.name.lower().endswith(".md") and e.is_file())
    except OSError:
        return []


def _path_forms(p: str) -> list[str]:
    """The ways a Windows path appears in raw transcript bytes, lower-cased."""
    p = p.lower()
    forms = [p, p.replace("\\", "\\\\"), p.replace("\\", "/")]
    if re.match(r"^[a-z]:\\", p):
        forms.append("/" + p[0] + "/" + p[3:].replace("\\", "/"))
    return forms


def scan_transcript(path: Path, keep_lines: int, plans: list[Path]) -> tuple[list[Path], str | None]:
    """One streaming pass over the kept lines: the plan files they name, and the Claude Code version.

    A plan counts when its absolute path (any case; plain, JSON-escaped, forward-slash or Git Bash
    form) appears in the transcript text. The version is the first record's top-level "version".
    """
    needles: dict[str, Path] = {}
    for p in plans:
        for form in _path_forms(str(p)):
            needles[form] = p
    rx = re.compile("|".join(re.escape(n) for n in sorted(needles, key=len, reverse=True))) if needles else None
    found: dict[Path, None] = {}
    version: str | None = None
    with open(lp(path), "rb") as f:
        for n, raw in enumerate(f):
            if n >= keep_lines:
                break
            if version is None and b'"version"' in raw:
                obj = _parse(raw)
                v = obj.get("version") if obj else None
                if isinstance(v, str) and v:
                    version = v
            if rx is not None and _PLANS_HINT.search(raw):
                for m in rx.finditer(raw.decode("utf-8", "replace").lower()):
                    found[needles[m.group(0)]] = None
    return sorted(found), version
