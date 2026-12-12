"""Ruling R48a: a .git that came out of a zip may never steer or run anything.

A zip's ``project/.git`` (and each nested repo's ``.git``) is sanitised in staging, before the importer
installs it or fetches from it:

- **Pointer files** are removed: ``commondir``, ``gitdir``, ``objects/info/alternates``,
  ``objects/info/http-alternates`` and ``info/grafts`` in the .git itself, and every file of those
  names under ``modules/`` (submodule git dirs, at any depth) and ``worktrees/`` (worktree admin
  folders, which name the exporter's folders). Each one can send git to another repository, a network
  share included.
- **Ruling R50d**, at any depth: anything named ``.git`` inside the .git (a ``gitdir:`` file or a whole
  repository folder: git-upload-pack's lookup tries ``<path>/.git`` before the path itself), and each git
  dir's ``remotes/`` and ``branches/`` (legacy remote definitions) and ``rebase-merge/``,
  ``rebase-apply/`` and ``sequencer/`` (in-progress operations, whose todo files hold ``exec`` lines).
  Under ``refs/``, ``logs/`` and ``objects/`` those names are refs' own and stay (``refs/remotes/``).
- **config.worktree** files are removed (the .git's own, and any under ``modules/`` or ``worktrees/``),
  whether or not ``extensions.worktreeConfig`` is set: that key is not kept, and ``git sparse-checkout
  init`` would switch it back on and make git read them.
- **config** (the .git's own and every ``modules/**/config``) is parsed here, never by git (git would
  follow its include directives), and written again holding only the keys in ``ALLOWED`` /
  ``ALLOWED_SUB``. Everything else goes: includes, filters, diff and merge drivers, credential helpers,
  aliases, url rewrites, protocol settings, core.fsmonitor / hooksPath / sshCommand / worktree and the
  rest. Each value is written quoted and escaped, so no value can start a section of its own.
- **Hooks** are kept (the user's "same state" choice); the planner lists them for the user to confirm, those
  of submodule git dirs under ``modules/`` included (hook_files, ruling I5).

``plan_sanitize`` decides all of it from a list of names and a reader, so the planner (zip members,
read in place) and the importer (staged files, ``sanitize_git_dir``) get the same report:
``{removed_files: [...], dropped_config_keys: [...]}``. Names in the report are relative to the .git,
"/"-separated; a key from a config other than the .git's own is reported as ``<config rel>:<key>``.
"""

from __future__ import annotations

import os
import shutil
import stat
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, NamedTuple

from .env import lp

POINTER_FILES = ("commondir", "gitdir", "objects/info/alternates", "objects/info/http-alternates",
                 "info/grafts")
_POINTER_NAMES = frozenset({"commondir", "gitdir"})
_POINTER_TAILS = tuple("/" + p for p in POINTER_FILES if "/" in p)
_NESTED = ("modules/", "worktrees/")

ALLOWED: dict[str, frozenset[str]] = {
    "core": frozenset({"repositoryformatversion", "filemode", "bare", "logallrefupdates", "symlinks",
                       "ignorecase", "autocrlf", "eol", "safecrlf", "precomposeunicode", "longpaths",
                       "quotepath"}),
    # partialclone (final review): a partial clone names its promisor remote here; without it git takes the
    # missing blobs for corruption. It runs nothing.
    "extensions": frozenset({"objectformat", "refstorage", "partialclone"}),
    "user": frozenset({"name", "email"}),
    "pull": frozenset({"rebase", "ff"}),
    "push": frozenset({"default", "autosetupremote"}),
    "init": frozenset({"defaultbranch"}),
}
"""Keys kept from a section without a subsection (names lower-cased, as git compares them)."""

ALLOWED_SUB: dict[str, frozenset[str]] = {
    # promisor, partialclonefilter (final review): how a partial clone fetches the blobs it lacks; data only.
    "remote": frozenset({"url", "pushurl", "fetch", "tagopt", "prune", "promisor", "partialclonefilter"}),
    "branch": frozenset({"remote", "merge", "rebase", "pushremote"}),
    "submodule": frozenset({"url", "path", "branch", "active"}),
}
"""Keys kept from a section with a (non-empty) subsection: remote.<name>.url and so on."""

CONFIG_LIMIT = 1024 * 1024
"""A config larger than this (no real one comes close) is replaced by an empty one."""

UNREADABLE = "(the rest of the file: git cannot read it)"
TOO_LARGE = "(the whole file: too large)"
_SHOWN_MAX = 120


# --------------------------------------------------------------------------- the config parser


class ConfigEntry(NamedTuple):
    section: str  # lower-cased
    subsection: str | None  # as written for [s "sub"], lower-cased for the old [s.sub] form
    key: str  # lower-cased
    value: str | None  # None for a bare key ("key" alone on its line: boolean true)

    @property
    def name(self) -> str:
        """The key as git names it (``git config --list``): section[.subsection].key."""
        return ".".join(p for p in (self.section, self.subsection, self.key) if p is not None)


_SPACE = " \t\n\r"  # git's isspace()


def _iskeychar(c: str) -> bool:
    return c.isascii() and (c.isalnum() or c == "-")


class _Reader:
    """git's get_next_char(): CRLF reads as LF, and the end of the text reads as LF (with eof set)."""

    def __init__(self, text: str) -> None:
        self.s, self.i, self.eof = text, 0, False

    def next(self) -> str:
        if self.i >= len(self.s):
            self.eof = True
            return "\n"
        c = self.s[self.i]
        self.i += 1
        if c == "\r" and self.i < len(self.s) and self.s[self.i] == "\n":
            self.i += 1
            return "\n"
        return c


def _base_var(r: _Reader) -> str | None:
    """git's get_base_var(), after "[": "section" or "section.subsection"; None on a syntax error."""
    name: list[str] = []
    while True:
        c = r.next()
        if r.eof:
            return None
        if c == "]":
            return "".join(name)
        if c in _SPACE:
            return _extended_base_var(r, name, c)
        if not (_iskeychar(c) or c == "."):
            return None
        name.append(c.lower())


def _extended_base_var(r: _Reader, name: list[str], c: str) -> str | None:
    """git's get_extended_base_var(): [section "subsection"], with \\" and \\\\ (other escapes drop the \\)."""
    while True:
        if c == "\n":
            return None
        c = r.next()
        if c not in _SPACE:
            break
    if c != '"':
        return None
    name.append(".")
    while True:
        c = r.next()
        if c == "\n":
            return None
        if c == '"':
            break
        if c == "\\":
            c = r.next()
            if c == "\n":
                return None
        name.append(c)
    if r.next() != "]":
        return None
    return "".join(name)


def _parse_value(r: _Reader) -> str | None:
    """git's parse_value(): quotes, escapes, comments, trimming, line continuation; None on an error."""
    quote = comment = False
    trim = 0
    v: list[str] = []
    while True:
        c = r.next()
        if c == "\n":
            if quote:
                return None
            if trim:
                del v[trim:]
            return "".join(v)
        if comment:
            continue
        if c in _SPACE and not quote:
            if not trim:
                trim = len(v)
            if v:
                v.append(c)
            continue
        if not quote and c in ";#":
            comment = True
            continue
        trim = 0
        if c == "\\":
            c = r.next()
            if c == "\n":
                continue
            c = {"t": "\t", "b": "\b", "n": "\n", "\\": "\\", '"': '"'}.get(c)
            if c is None:
                return None
            v.append(c)
            continue
        if c == '"':
            quote = not quote
            continue
        v.append(c)


def parse_config(data: bytes) -> tuple[list[ConfigEntry], bool]:
    """Read a git config file the way git does (config.c's git_parse_source), without following includes.

    Returns (entries in file order, complete). complete is False when the text has a syntax error git
    would refuse; the entries before it are returned. Bytes that are not UTF-8 survive as surrogates
    (decoded with surrogateescape), so values and subsections round-trip exactly.
    """
    text = data.decode("utf-8", "surrogateescape")
    if text.startswith("\ufeff"):
        text = text[1:]
    r = _Reader(text)
    out: list[ConfigEntry] = []
    base = ""
    comment = False
    while True:
        c = r.next()
        if c == "\n":
            if r.eof:
                return out, True
            comment = False
            continue
        if comment or c in _SPACE:
            continue
        if c in "#;":
            comment = True
            continue
        if c == "[":
            b = _base_var(r)
            if not b:
                return out, False
            base = b
            continue
        if not (c.isascii() and c.isalpha()):
            return out, False
        key = [c.lower()]
        while True:
            c = r.next()
            if r.eof or not _iskeychar(c):
                break
            key.append(c.lower())
        while c in " \t":
            c = r.next()
        value = None
        if c != "\n":
            if c != "=":
                return out, False
            value = _parse_value(r)
            if value is None:
                return out, False
        section, dot, sub = base.partition(".")
        out.append(ConfigEntry(section, sub if dot else None, "".join(key), value))


def allowed(e: ConfigEntry) -> bool:
    """True for a key ALLOWED / ALLOWED_SUB keeps."""
    if e.subsection is None:
        return e.key in ALLOWED.get(e.section, ())
    return bool(e.subsection) and e.key in ALLOWED_SUB.get(e.section, ())


def _escape_sub(s: str) -> str:
    """Inside [section "..."] git knows only \\\\ and \\" (a newline is refused before this is called)."""
    return s.replace("\\", "\\\\").replace('"', '\\"')


def _escape_value(v: str) -> str:
    """Inside a quoted value: \\\\, \\", and newline, tab and backspace as \\n, \\t and \\b. A lone CR
    stays (git reads one that is not followed by LF as itself), so nothing can end the line early."""
    return _escape_sub(v).replace("\n", "\\n").replace("\t", "\\t").replace("\b", "\\b")


def _render(entries: list[ConfigEntry]) -> bytes:
    """Entries in git's config format: a header whenever the section changes, every value quoted."""
    lines: list[str] = []
    current: tuple[str, str | None] | None = None
    for e in entries:
        if (e.section, e.subsection) != current:
            current = (e.section, e.subsection)
            lines.append(f"[{e.section}]" if e.subsection is None else f'[{e.section} "{_escape_sub(e.subsection)}"]')
        lines.append(f"\t{e.key}" if e.value is None else f'\t{e.key} = "{_escape_value(e.value)}"')
    return ("\n".join(lines) + "\n").encode("utf-8", "surrogateescape") if lines else b""


def shown(text: str) -> str:
    """Text from the zip as the report shows it: control and format characters (and undecodable bytes)
    become "?", and it is cut to 120 characters."""
    out = "".join("?" if unicodedata.category(c) in ("Cc", "Cf", "Cs") else c for c in text)
    return out if len(out) <= _SHOWN_MAX else out[:_SHOWN_MAX] + "..."


def sanitize_config(data: bytes) -> tuple[bytes, list[str]]:
    """(the config holding only allowed keys, the names of the keys dropped), see the module docstring.

    A key whose value or subsection holds a NUL is dropped too (git would cut the value there). The
    names are shown(), each once, in file order; UNREADABLE ends the list when the file has a syntax
    error (nothing after it is kept), and a file over CONFIG_LIMIT gives (b"", [TOO_LARGE]).
    """
    if len(data) > CONFIG_LIMIT:
        return b"", [TOO_LARGE]
    entries, complete = parse_config(data)
    kept: list[ConfigEntry] = []
    dropped: list[str] = []
    for e in entries:
        nul = "\0" in (e.value or "") or "\0" in (e.subsection or "")
        if allowed(e) and not nul:
            kept.append(e)
        elif (name := shown(e.name)) not in dropped:
            dropped.append(name)
    if not complete:
        dropped.append(UNREADABLE)
    return _render(kept), dropped


# --------------------------------------------------------------------------- a whole .git


def _is_pointer(folded: str) -> bool:
    if folded in POINTER_FILES:
        return True
    if not folded.startswith(_NESTED):
        return False
    return folded.rsplit("/", 1)[-1] in _POINTER_NAMES or folded.endswith(_POINTER_TAILS)


_LEGACY_DIRS = frozenset({"remotes", "branches", "rebase-merge", "rebase-apply", "sequencer"})
_NAME_TREES = frozenset({"refs", "logs", "objects"})  # below these, a folder name is a ref or object name


def _removed_folder(parts: list[str]) -> int | None:
    """Ruling R50d: the index of the component that takes this file (folded parts) out of the .git, at any
    depth: anything named .git (a gitdir: file or a repository folder, which git-upload-pack's lookup would
    enter), or the remotes/, branches/ (legacy remote definitions), rebase-merge/, rebase-apply/ and
    sequencer/ (in-progress operations, whose todo files hold exec lines) folders of a git dir. Under
    refs/, logs/ or objects/ such a name is only a ref's, so it stays (refs/remotes/ is where remotes live).
    None when the file stays."""
    for i, p in enumerate(parts):
        if p == ".git":
            return i
        if p in _NAME_TREES:
            return next((j for j in range(i + 1, len(parts)) if parts[j] == ".git"), None)
        if p in _LEGACY_DIRS and i < len(parts) - 1:
            return i
    return None


def _is_config(folded: str) -> bool:
    return folded == "config" or (folded.startswith("modules/") and folded.endswith("/config"))


def _is_worktree_config(folded: str) -> bool:
    """The .git's own config.worktree, or one in a worktree admin folder or submodule git dir (not a ref
    that happens to have the name)."""
    return folded == "config.worktree" or (
        folded.startswith(_NESTED) and folded.rsplit("/", 1)[-1] == "config.worktree")


@dataclass
class SanitizePlan:
    remove: list[str] = field(default_factory=list)  # names (as given) to delete
    remove_dirs: list[str] = field(default_factory=list)  # folders (R50d) to delete once emptied of them
    rewrite: dict[str, bytes] = field(default_factory=dict)  # name -> the config to write instead
    report: dict = field(default_factory=dict)  # {removed_files, dropped_config_keys}


def plan_sanitize(rels: Iterable[str], read: Callable[[str], bytes]) -> SanitizePlan:
    """Decide the sanitising of one .git from its file names ("/"-separated, relative to the .git) and
    a reader of a name's bytes (only configs are read, at most CONFIG_LIMIT + 1 bytes are needed).

    Names compare case-insensitively (git opens .git\\Config on NTFS). Configs are handled in name
    order, so the report does not depend on the order of rels.
    """
    plan = SanitizePlan()
    dropped: list[str] = []
    for rel in sorted(rels, key=lambda r: (r.casefold(), r)):
        folded = rel.casefold()
        cut = _removed_folder(folded.split("/"))
        if cut is not None:
            plan.remove.append(rel)
            folder = "/".join(rel.split("/")[:cut + 1])
            if cut < folded.count("/") and folder.casefold() not in {d.casefold() for d in plan.remove_dirs}:
                plan.remove_dirs.append(folder)
        elif _is_pointer(folded) or _is_worktree_config(folded):
            plan.remove.append(rel)
        elif _is_config(folded):
            new, keys = sanitize_config(read(rel))
            plan.rewrite[rel] = new
            prefix = "" if folded == "config" else shown(rel) + ":"
            dropped += [prefix + k for k in keys]
    plan.report = {"removed_files": [shown(r) for r in plan.remove], "dropped_config_keys": dropped}
    return plan


def _read_capped(path: str) -> bytes:
    with open(path, "rb") as f:
        return f.read(CONFIG_LIMIT + 1)


def _writable(path: str) -> None:
    try:
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
    except OSError:
        pass


def sanitize_git_dir(path: Path) -> dict:
    """Sanitise the .git folder at path in place (a staged copy). Returns the report, plus
    ``rewritten_files``: the configs written again (their bytes now differ from the zip's)."""
    root = lp(path)
    rels: list[str] = []
    for dirpath, _dirs, names in os.walk(root):
        for name in names:
            rels.append(os.path.relpath(os.path.join(dirpath, name), root).replace(os.sep, "/"))
    plan = plan_sanitize(rels, lambda rel: _read_capped(os.path.join(root, *rel.split("/"))))
    for rel in plan.remove:
        p = os.path.join(root, *rel.split("/"))
        _writable(p)
        os.unlink(p)
    for rel in plan.remove_dirs:  # emptied of files above; empty sub-folders may remain
        p = os.path.join(root, *rel.split("/"))
        if os.path.lexists(p):
            shutil.rmtree(p, onexc=lambda f, q, e: (_writable(q), f(q)))
    for rel, data in plan.rewrite.items():
        p = os.path.join(root, *rel.split("/"))
        _writable(p)
        with open(p, "wb") as f:
            f.write(data)
    return {**plan.report, "rewritten_files": sorted(plan.rewrite, key=lambda r: (r.casefold(), r))}


LAYOUT_DIRS = ("refs", "refs/heads", "refs/tags", "objects", "objects/info", "objects/pack")
"""Ruling R51: the folders every git dir has. A zip holds no empty folders, so a repo whose refs are all
packed (common after `git gc`) arrives without refs/, and git does not take such a folder as a repository."""


def _git_dir_roots(root: str) -> list[str]:
    """The .git itself ("") and each submodule git dir under modules/ ("modules/<name>/"): a folder holding a
    regular file HEAD that is not inside refs/, logs/ or objects/ (logs/HEAD is a reflog), not named .git
    and not one of the folders R50d removes. Worktree admin folders are not repositories of their own."""
    roots = [""]
    modules = os.path.join(root, "modules")
    for dirpath, dirs, names in os.walk(modules):
        dirs.sort()
        parts = os.path.relpath(dirpath, root).replace(os.sep, "/").casefold().split("/")
        if any(p in _NAME_TREES or p == ".git" for p in parts[1:]):
            dirs[:] = []
            continue
        if any(n.casefold() == "head" for n in names) and _removed_folder(parts + ["head"]) is None:
            roots.append(os.path.relpath(dirpath, root).replace(os.sep, "/") + "/")
    return roots


def complete_layout(path: Path) -> list[str]:
    """Ruling R51: make each LAYOUT_DIRS folder that is missing in the staged .git at path and in each of
    its submodule git dirs. Runs after extraction, before sanitising. Returns every layout folder ("/"
    names relative to the .git, made now or already there), for the importer to make in the install too."""
    root = lp(path)
    out: list[str] = []
    for prefix in _git_dir_roots(root):
        for d in LAYOUT_DIRS:
            os.makedirs(os.path.join(root, *(prefix + d).split("/")), exist_ok=True)
            out.append(prefix + d)
    return out


def hook_files(rels: Iterable[str]) -> list[str]:
    """Ruling I5: the hook files a .git brings when it is installed, from its file names ("/"-separated, relative
    to the .git): every file under hooks/ of the .git itself and of each submodule git dir under modules/ (a
    folder holding HEAD, not inside refs/, logs/ or objects/, as _git_dir_roots finds them), except *.sample
    files and files sanitising removes. Sorted case-insensitively, as given."""
    names = list(rels)
    folded = {r.casefold() for r in names}
    out: list[str] = []
    for rel in names:
        parts = rel.casefold().split("/")
        if parts[-1].endswith(".sample") or _removed_folder(parts) is not None:
            continue
        for i, part in enumerate(parts[:-1]):
            if part != "hooks":
                continue
            git_dir = parts[:i]
            if not git_dir or (git_dir[0] == "modules" and len(git_dir) > 1
                               and not any(p in _NAME_TREES for p in git_dir[1:])
                               and "/".join(git_dir + ["head"]) in folded):
                out.append(rel)
                break
    return sorted(out, key=lambda r: (r.casefold(), r))


def zip_report(zip_path: Path, arcs: dict[str, str]) -> dict:
    """The report sanitize_git_dir will give for a .git in the zip, read in place (the planner writes
    nothing). arcs maps each name relative to the .git to its zip entry name."""
    from .archive import open_member

    def read(rel: str) -> bytes:
        with open_member(zip_path, arcs[rel]) as f:
            return f.read(CONFIG_LIMIT + 1)

    return plan_sanitize(arcs, read).report
