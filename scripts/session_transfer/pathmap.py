"""Path map: rewrite Windows paths in text from one machine's folders to another's (spec 6.4).

A path may appear in four forms: backslash, doubled backslash (JSON held inside a string),
forward slash, and Git Bash (/c/...). One compiled regex matches all four for every pair
in a single pass, so a replacement is never mapped a second time.

A UNC path (\\\\server\\share\\...) matches with its leading separator in the first three forms
(\\\\srv\\share, \\\\\\\\srv\\\\share, //srv/share); it has no Git Bash form. A replacement takes the
form of the text it replaces, so a UNC new path is written //nas/home in a forward-slash or Git Bash
match.
"""

from __future__ import annotations

import re

_DRIVE = re.compile(r"^([A-Za-z]):$")
# Where a drive path's match can start: one character before a ":", or at a "/" (map_text).
_CANDIDATE = re.compile(r"[:/]")
_SEP_CHARS = "\\/"
# Right boundary: end of text, a character that cannot continue a file name, or a '.' that
# does not start an extension / name part ("see C:\a\proj." ends the path, "proj.zip" does not).
_END = r"(?:\Z|[^A-Za-z0-9_\-.]|\.(?![A-Za-z0-9_]))"
# Left boundary: the path must not start in the middle of a word or of another path.
# Exception: a JSON escape (\n \r \t \b \f) directly before the path counts as a boundary.
_ESC = r"(?<=\\[nrtbf])"
_START_GIT = r"(?:(?<![A-Za-z0-9_.\-/])|" + _ESC + ")"
# Drive-letter forms also accept a preceding "/" (file:///C:/...).
_START_DRIVE = r"(?:(?<![A-Za-z0-9_.\-])|" + _ESC + ")"
# A UNC path starts with its own two separators: no third one (nor a word) directly before them.
_START_UNC = r"(?:(?<![A-Za-z0-9_.\-\\/])|" + _ESC + ")"
_UNC = re.compile(r"^[\\/]{2}(?![\\/])")


def _norm(path: str) -> str:
    return path.replace("/", "\\").casefold()


def _components(path: str) -> list[str]:
    return [c for c in re.split(r"[\\/]+", path) if c]


def _is_unc(path: str) -> bool:
    """\\\\server\\share... (or //server/share...): _components drops the two leading separators."""
    return bool(_UNC.match(path))


class PathMap:
    def __init__(self, pairs: list[tuple[str, str]]):
        seen: set[str] = set()
        kept: list[tuple[str, str]] = []
        for old, new in pairs:
            old = old.rstrip(_SEP_CHARS)
            new = new.rstrip(_SEP_CHARS)
            key = _norm(old)
            if not old or key in seen:
                continue
            seen.add(key)  # first pair wins, identity or not
            kept.append((old, new))
        # Longest old first; the sort is stable, so ties keep their input order. Identity pairs
        # stay: they shadow shorter pairs (an identity pair's text is left as written).
        kept.sort(key=lambda p: len(p[0]), reverse=True)
        self._all = kept
        self._identity = [_norm(old) == _norm(new) for old, new in kept]
        self._pairs = [p for p, same in zip(kept, self._identity) if not same]
        self._new_parts = [_components(new) for _, new in kept]
        self._new_unc = [_is_unc(new) for _, new in kept]
        self._regex = self._build() if self._pairs else None
        # Every match of a drive path's alternatives starts at "<letter>:" or at "/" (Git Bash form), so
        # map_text need only try the regex there. An old path that does not start with a drive (a share)
        # can match elsewhere: then the regex is tried at every position.
        self._drive_only = all(_DRIVE.match(_components(old)[0]) for old, _ in kept)

    @property
    def pairs(self) -> list[tuple[str, str]]:
        """The effective non-identity old -> new pairs, longest old first."""
        return list(self._pairs)

    @property
    def all_pairs(self) -> list[tuple[str, str]]:
        """Every kept pair including identities (which only shadow shorter pairs), longest old first."""
        return list(self._all)

    def __bool__(self) -> bool:
        return bool(self._pairs)

    def needles(self) -> list[bytes]:
        """Byte strings for a cheap prefilter (ruling R1): a line whose lower-cased bytes hold
        none of them cannot contain an old path written in plain ASCII or UTF-8.

        One needle per effective (non-identity) old prefix: its last component, lower-cased. A non-ASCII
        component yields its longest ASCII run (taken from the original-case name, then lower-cased
        as bytes), and a component with none, or a bare drive (its Git Bash form has no colon),
        yields b"", which matches every line. This alone is not enough for exactness: the path
        regex also folds U+0130, U+0131, U+017F and U+212A to ASCII letters and a line can write a
        letter as a JSON escape. The caller (jsonl.rewrite_jsonl) guards both.
        """
        out: list[bytes] = []
        for old, _new in self._pairs:
            parts = _components(old)
            comp = parts[-1] if parts else ""
            if _DRIVE.match(comp):
                needle = b""
            elif comp.isascii():
                needle = comp.lower().encode("ascii")
            else:
                runs = re.findall(r"[\x00-\x7f]+", comp)
                needle = max(runs, key=len).lower().encode("ascii") if runs else b""
            if needle not in out:
                out.append(needle)
        return out

    def _build(self) -> re.Pattern[str]:
        alts: list[str] = []
        for i, (old, _new) in enumerate(self._all):
            parts = _components(old)
            esc = [re.escape(p) for p in parts]
            if _is_unc(old):
                # The separator is captured once (two backslashes, one, or '/'), doubled in front, and repeats.
                sep = f"s{i}"
                body = rf"(?P<{sep}>\\\\|\\|/)(?P={sep})" + f"(?P={sep})".join(esc)
                alts.append(f"{_START_UNC}(?P<p{i}>{body}(?=(?P={sep})|{_END}))")
                continue  # no Git Bash form
            if len(esc) > 1:
                sep = f"s{i}"
                # The separator is captured once (two backslashes, one, or '/') and must repeat.
                body = esc[0] + rf"(?P<{sep}>\\\\|\\|/)" + esc[1] + "".join(
                    f"(?P={sep}){c}" for c in esc[2:]
                )
                alts.append(f"{_START_DRIVE}(?P<p{i}>{body}(?=(?P={sep})|{_END}))")
            else:
                alts.append(f"{_START_DRIVE}(?P<p{i}>{esc[0]}(?={_END}))")
            m = _DRIVE.match(parts[0]) if parts else None
            if m:
                drive = f"(?P<d{i}>{re.escape(m.group(1))})"
                tail = "/".join(esc[1:])
                body = f"/{drive}" + (f"/{tail}" if tail else "")
                alts.append(f"{_START_GIT}(?P<g{i}>{body}(?=/|{_END}))")
        return re.compile("|".join(alts), re.IGNORECASE)

    def _render(self, i: int, m: re.Match[str]) -> str:
        parts = self._new_parts[i]
        if m.group(f"p{i}") is not None:
            sep = m.groupdict().get(f"s{i}") or "\\"
            return (sep * 2 if self._new_unc[i] else "") + sep.join(parts)
        # Git Bash form: /<drive>/<components>, or //<server>/<share>/... for a UNC new path
        if self._new_unc[i]:
            return "//" + "/".join(parts)
        drive_text = m.group(f"d{i}")
        dm = _DRIVE.match(parts[0]) if parts else None
        if not dm:
            return "/".join(parts)
        letter = dm.group(1)
        letter = letter.upper() if drive_text.isupper() else letter.lower()
        return "/" + "/".join([letter, *parts[1:]])

    def _repl(self, m: re.Match[str]) -> str:
        name = m.lastgroup or ""
        # lastgroup is the outermost group that closed last: p<i> or g<i>.
        i = int(name[1:])
        if self._identity[i]:
            return m.group(0)  # an identity pair: keep the matched text exactly as written
        return self._render(i, m)

    def map_text(self, text: str) -> str:
        """The same result as self._regex.sub(self._repl, text), found faster.

        The regex starts with lookbehinds and is case-insensitive, so re cannot skip ahead: tried at every
        character it costs about a quarter of a microsecond each, which on real transcripts (long tool
        results, about ten pairs) made the rewrite the bottleneck of an import (Task 14). With drive paths
        only, a match can start only at the letter before a ":" or at a "/"; those are found with a fast
        scan and the regex is tried there alone (match at a position sees the text before it, so the
        lookbehinds work as in sub). Matches never overlap, as with sub: a candidate inside the last match
        is skipped.
        """
        if self._regex is None or not text:
            return text
        if not self._drive_only:
            return self._regex.sub(self._repl, text)
        if ":" not in text and "/" not in text:  # most keys and plain text: no candidate at all
            return text
        match = self._regex.match
        out: list[str] = []
        last = 0
        for c in _CANDIDATE.finditer(text):
            i = c.start()
            pos = i - 1 if text[i] == ":" else i
            if pos < last:
                continue
            m = match(text, pos)
            if m is None:
                continue
            out.append(text[last:pos])
            out.append(self._repl(m))
            last = m.end()
        if not out:
            return text
        out.append(text[last:])
        return "".join(out)
