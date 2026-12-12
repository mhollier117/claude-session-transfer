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
from .env import is_cloud_only, lp
from .safetext import is_safe_local_path
from .transcript import HOME_CREDENTIAL_DIRS, HOME_CREDENTIAL_FILES, UNSAFE_PATH

# Paths are compared by path_key() and checked in both their written and resolved forms
# (forms()); see PrivateGuard.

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
    node_modules_files: int = 0  # I2: a large node_modules (over 10,000 files) is best left out and rebuilt
    venvs: list[str] = field(default_factory=list)
    reparse_points: list[str] = field(default_factory=list)
    unreadable: list[str] = field(default_factory=list)  # relative to the walked root
    git_dirs: set[str] = field(default_factory=set)  # folders whose .git folder is included ("." = root)
    # Ruling I7 (dry run only): files in OneDrive that are not downloaded. Included, but never opened by the
    # dry run, which would download them; the export reads (downloads) them.
    cloud_only: int = 0
    cloud_only_bytes: int = 0


def is_under(child: str, parent: str) -> bool:
    """Both normcased absolute paths; compares on component boundaries."""
    parent = parent.rstrip("\\/")
    return child == parent or child.startswith(parent + "\\")


def _plain(s: str) -> str:
    if s.startswith("\\\\?\\UNC\\"):
        return "\\\\" + s[8:]
    if s.startswith("\\\\?\\"):
        return s[4:]
    return s


def resolve(p: Path | str) -> str:
    """Absolute path with junctions and symlinks resolved, without the \\\\?\\ prefix."""
    return os.path.normpath(_plain(os.path.realpath(_plain(os.path.abspath(str(p))))))


def path_key(p: Path | str) -> str:
    """Comparison key: absolute, normalised, case-folded, no trailing separator."""
    return os.path.normcase(os.path.normpath(_plain(os.path.abspath(str(p))))).rstrip("\\/")


def forms(p: Path | str) -> set[str]:
    """Keys of the path as written and as resolved (through junctions and symlinks)."""
    return {path_key(p), path_key(resolve(p))}


def within(a: set[str], b: set[str]) -> bool:
    """Some form of a (forms()) is some form of b or lies inside it."""
    return any(is_under(x, y) for x in a for y in b)


def identity(p: Path | str) -> tuple[int, int] | None:
    """(volume serial, file id) of what p names, through links and share aliases; None if unknown."""
    try:
        st = os.stat(lp(p))
    except (OSError, ValueError):
        return None
    return (st.st_dev, st.st_ino) if st.st_ino else None


def _lineage(p: Path | str) -> list[str]:
    """p and each of its ancestors, nearest first."""
    out = [str(p)]
    while True:
        parent = os.path.dirname(out[-1])
        if not parent or parent == out[-1]:
            return out
        out.append(parent)


# Never zipped (spec 3.11; rulings R16, R17). Files and AppData roots are refused themselves;
# the folders are refused with everything inside them.
_HOME_FILES = (".claude.json", ".claude.json.backup",
               "AppData", "AppData\\Local", "AppData\\Roaming", "AppData\\LocalLow")
_CLAUDE_FILES = (".claude.json", ".credentials.json")
_CLAUDE_TREES = ("sessions", "session-env", "shell-snapshots")


class PrivateGuard:
    """The user's private profile, which never goes into a zip (spec 3.11, rulings R14-R17).

    Private:
    - a drive root; home, the Claude dir, or any ancestor of either;
    - ~/.claude.json, ~/.claude.json.backup, the AppData roots, <claude>/.claude.json and
      <claude>/.credentials.json;
    - <claude>/sessions, session-env and shell-snapshots, and everything inside them.

    Every path is held as written and as resolved (a junction or symlink cannot smuggle one in),
    and by file identity (volume serial + file id), which also sees through \\\\localhost\\C$ share
    aliases and hard links. Paths that do not exist are left out of the identity sets.

    credentials() is a second, narrower question (ruling R46): the credential stores under home
    (~/.ssh, .aws, .azure, .gnupg, .kube, .docker with everything in them; ~/.git-credentials, .netrc,
    _netrc), matched the same ways. It is asked of outside items and candidates only: a project's own
    folder named .ssh is zipped with the project.
    """

    def __init__(self, home: Path, claude_dir: Path):
        homes = (str(home), resolve(home))
        claudes = (str(claude_dir), resolve(claude_dir))
        files = [os.path.join(b, n) for b in homes for n in _HOME_FILES]
        files += [os.path.join(b, n) for b in claudes for n in _CLAUDE_FILES]
        trees = [os.path.join(b, n) for b in claudes for n in _CLAUDE_TREES]
        self.homes = forms(home)
        self.claudes = forms(claude_dir)
        self.files = {k for p in files for k in forms(p)}
        self.trees = {k for p in trees for k in forms(p)}
        self.id_lineage = {i for b in homes + claudes for a in _lineage(b) if (i := identity(a))}
        self.id_files = {i for p in files if (i := identity(p))}
        self.id_trees = {i for p in trees if (i := identity(p))}
        self.id_claude = {i for p in claudes if (i := identity(p))}
        cred_files = [os.path.join(b, n) for b in homes for n in HOME_CREDENTIAL_FILES]
        cred_trees = [os.path.join(b, n) for b in homes for n in HOME_CREDENTIAL_DIRS]
        self.cred_files = {k for p in cred_files for k in forms(p)}
        self.cred_trees = {k for p in cred_trees for k in forms(p)}
        self.id_cred_files = {i for p in cred_files if (i := identity(p))}
        self.id_cred_trees = {i for p in cred_trees if (i := identity(p))}

    def skip_keys(self) -> dict[str, str]:
        """Path keys a walk must never enter or add."""
        out = {k: "private-profile" for k in self.files | self.trees}
        out.update({k: "claude-dir" for k in self.claudes})
        return out

    def private(self, path: Path | str) -> bool:
        keys = forms(path)
        for k in keys:
            if k == "" or re.fullmatch(r"[a-z]:", k):
                return True
            if k in self.files or any(is_under(k, t) for t in self.trees):
                return True
            if any(is_under(h, k) for h in self.homes | self.claudes):
                return True
        ident = identity(path)
        if ident is not None and ident in self.id_lineage | self.id_files:
            return True
        # Inside sessions/, session-env/ or shell-snapshots/ under another name.
        return bool(self.id_trees) and any(identity(a) in self.id_trees for a in _lineage(path))

    def credentials(self, path: Path | str) -> bool:
        """Ruling R46: path is, or lies inside, one of the credential stores under home."""
        if any(k in self.cred_files or any(is_under(k, t) for t in self.cred_trees) for k in forms(path)):
            return True
        ident = identity(path)
        if ident is not None and ident in self.id_cred_files:
            return True
        return bool(self.id_cred_trees) and any(identity(a) in self.id_cred_trees for a in _lineage(path))

    def outside_private(self, path: Path | str) -> bool:
        """What an outside item or a candidate may never be: private() or credentials()."""
        return self.private(path) or self.credentials(path)

    def in_claude_dir(self, path: Path | str) -> bool:
        if any(is_under(k, c) for k in forms(path) for c in self.claudes):
            return True
        return bool(self.id_claude) and any(identity(a) in self.id_claude for a in _lineage(path))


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


def tree_size(root: str) -> tuple[int, int]:
    """(bytes, files) below root, from the directory listing only (nothing is opened)."""
    total = files = 0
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
                            files += 1
                    except OSError:
                        pass
        except OSError:
            pass
    return total, files


def readable(path: str) -> bool:
    """Open and read one byte: catches share-mode locks and byte-range locks at the start."""
    try:
        with open(lp(path), "rb") as f:
            f.read(1)
        return True
    except OSError:
        return False


class Collector:
    def __init__(self, *, guard: PrivateGuard, skip_paths: dict[str, str], no_git: bool,
                 no_node_modules: bool, measure: bool):
        self.guard = guard
        # path_key -> exclusion reason. Walks run below resolved roots and never enter links, so
        # a walked path is compared in its resolved form; the keys hold both forms.
        self.skip_paths = {**skip_paths, **guard.skip_keys()}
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
                 st: os.stat_result | None = None, in_git: bool = False, in_nm: bool = False) -> bool:
        """st: the walk's directory-listing stat (os.DirEntry.stat, which opens nothing), when it has one."""
        if not self.name_ok(arc):
            return False
        folded = arc.casefold()
        if folded in self.seen:
            self.exclude(arc, "duplicate-name")
            return False
        if st is None:
            try:
                # The dry run never opens a cloud-only file (I7): lstat opens the placeholder, not its data.
                st = os.lstat(lp(path)) if self.measure else os.stat(lp(path))
            except OSError:
                st = None
        size = st.st_size if st is not None else 0
        if self.measure and st is not None and is_cloud_only(st):
            # I7: in OneDrive and not downloaded. Proving it readable would download it, so the dry run counts
            # it instead; the export reads it, as the user chose to include it.
            stats.cloud_only += 1
            stats.cloud_only_bytes += size
        elif not readable(path):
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
            stats.node_modules_files += 1
        return True

    # ------------------------------------------------------------------ walk

    def _folder_rule(self, path: str, name: str, arc: str, stats: TreeStats,
                     in_git: bool, in_nm: bool) -> tuple[bool, bool] | None:
        """The .git / node_modules options for one folder: None if it is left out, else the
        (in_git, in_nm) flags for what lies below it."""
        name = name.casefold()
        is_git, is_nm = name == ".git", name == "node_modules"
        if (is_git and self.no_git) or (is_nm and self.no_node_modules):
            self.exclude(arc, "no-git" if is_git else "no-node-modules")
            if self.measure:
                n, count = tree_size(path)
                if is_git or in_git:
                    stats.git_bytes += n
                if is_nm or in_nm:
                    stats.node_modules_bytes += n
                    stats.node_modules_files += count
            return None
        return in_git or is_git, in_nm or is_nm

    def walk(self, root: str, arc_root: str, kind: str, stats: TreeStats, *, rules: bool,
             root_rules: bool = False) -> bool:
        """Add every file below root; return False if the root itself was left out.

        The root is resolved first (it may be a junction or symlink the user picked) and refused
        if the target is or holds the private profile. Below it, junctions and symlinks are never
        followed.

        With rules (the project and outside folders): folders holding pyvenv.cfg are left out,
        and .git / node_modules are measured and left out when their option says so. root_rules
        applies the same to the root (an outside folder is walked like the project's folders).
        """
        if self.guard.private(root):
            self.exclude(arc_root, "private-profile")
            return False
        real = resolve(root)
        in_git = in_nm = False
        if root_rules:
            if os.path.lexists(lp(os.path.join(real, "pyvenv.cfg"))):
                stats.venvs.append(arc_root)
                self.exclude(arc_root, "venv")
                return False
            flags = self._folder_rule(real, ntpath.basename(str(root).rstrip("\\/")), arc_root, stats,
                                      False, False)
            if flags is None:
                return False
            in_git, in_nm = flags
        stack: list[tuple[str, str, bool, bool]] = [(real, "", in_git, in_nm)]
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
                    st = e.stat(follow_symlinks=False) if is_file else None  # from the listing: opens nothing
                except OSError:
                    self.unreadable.append(Item(path, arc, kind, 0))
                    stats.unreadable.append(rel)
                    continue
                if is_dir:
                    if not self.name_ok(arc):
                        continue
                    if not rules:
                        children.append((path, rel, in_git, in_nm))
                        continue
                    flags = self._folder_rule(path, e.name, arc, stats, in_git, in_nm)
                    if flags is None:
                        continue
                    if e.name.casefold() == ".git":
                        stats.git_dirs.add(drel or ".")
                    children.append((path, rel, *flags))
                elif is_file:
                    self.add_file(path, arc, kind, stats, rel, st=st, in_git=in_git, in_nm=in_nm)
            stack.extend(reversed(children))
        return True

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

    def relocate(self, items: list[Path], launch: Path | None, project_included: bool) -> None:
        """Put each outside item under project/<session-files dir>/<name> (spec 6.3 step 5).

        Ruling R45: an item's absolute form must pass safetext.is_safe_local_path before anything
        looks at it. One that does not (a UNC, \\\\?\\ or device path, a reserved name, a stream) is
        excluded as "unsafe-path" and never touched. launch is None when the transcript's launch
        folder is not trusted: nothing is compared with it or looked up there.

        Every other check runs on the item as written and as resolved (through junctions and
        symlinks): the private profile and the credential stores under home (R46) are refused, as are
        items inside the Claude dir, the project root or a folder holding it ("contains-project",
        ruling R34: the project would be packed twice; also with session-only), items inside the
        zipped project, and items inside another outside item. A picked junction to an ordinary
        folder is walked.
        """
        if not items:
            return
        paths: list[str] = []
        refused: set[str] = set()
        for p in items:
            path = os.path.abspath(str(p))
            if is_safe_local_path(path):
                paths.append(path)
            elif os.path.normcase(path) not in refused:
                refused.add(os.path.normcase(path))
                self.exclude(path, UNSAFE_PATH)
        if not paths:
            return
        base = SESSION_FILES
        n = 1
        while launch is not None and os.path.lexists(lp(launch / base)):
            n += 1
            base = f"{SESSION_FILES}-{n}"
        keys = [forms(p) for p in paths]
        launch_keys = forms(launch) if launch is not None else set()
        # Refused, so they hold no other item: a pick beside the project inside a refused parent stays.
        holds_project = [within(launch_keys, ks) for ks in keys]

        used: set[str] = set()
        done: set[str] = set()
        for i, (path, ks) in enumerate(zip(paths, keys)):
            if path_key(path) in done:
                continue
            done.add(path_key(path))
            name = ntpath.basename(path.rstrip("\\/"))
            if self.guard.outside_private(path):
                self.exclude(path, "private-profile")
                continue
            if self.guard.in_claude_dir(path):
                self.exclude(path, "claude-dir")
                continue
            if holds_project[i]:
                self.exclude(path, "contains-project")
                continue
            if project_included and within(ks, launch_keys):
                self.exclude(path, "inside-project")
                continue
            # Inside another item; of two that resolve to the same place, the first is kept.
            if any(j != i and not holds_project[j] and within(ks, other) and (j < i or not within(other, ks))
                   for j, other in enumerate(keys)):
                self.exclude(path, "inside-other-external")
                continue
            if not name:
                self.exclude(path, "not-a-file-or-folder")
                continue
            if not os.path.exists(lp(path)):
                self.unreadable.append(Item(path, f"project/{base}/{name}", "project", 0))
                self.external.unreadable.append(path)
                continue
            is_dir = os.path.isdir(lp(path))
            name = _unique(name, is_dir, used)
            arc_root = f"project/{base}/{name}"
            if not self.name_ok(arc_root):
                continue
            if is_dir:
                if not self.walk(path, arc_root, "project", self.external, rules=True, root_rules=True):
                    continue
            elif not self.add_file(resolve(path), arc_root, "project", self.external, path):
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
