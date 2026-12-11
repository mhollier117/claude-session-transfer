"""Path map: rewrite Windows paths in text from one machine's folders to another's (spec 6.4).

A path may appear in four forms: backslash, doubled backslash (JSON held inside a string),
forward slash, and Git Bash (/c/...). One compiled regex matches all four for every pair
in a single pass, so a replacement is never mapped a second time.
"""

from __future__ import annotations

import re

_DRIVE = re.compile(r"^([A-Za-z]):$")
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


def _norm(path: str) -> str:
    return path.replace("/", "\\").casefold()


def _components(path: str) -> list[str]:
    return [c for c in re.split(r"[\\/]+", path) if c]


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
        self._regex = self._build() if self._pairs else None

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
            return sep.join(parts)
        # Git Bash form: /<drive>/<components>
        drive_text = m.group(f"d{i}")
        dm = _DRIVE.match(parts[0]) if parts else None
        if not dm:
            return "/".join(parts)
        letter = dm.group(1)
        letter = letter.upper() if drive_text.isupper() else letter.lower()
        return "/" + "/".join([letter, *parts[1:]])

    def map_text(self, text: str) -> str:
        if self._regex is None or not text:
            return text

        def repl(m: re.Match[str]) -> str:
            name = m.lastgroup or ""
            # lastgroup is the outermost group that closed last: p<i> or g<i>.
            i = int(name[1:])
            if self._identity[i]:
                return m.group(0)  # an identity pair: keep the matched text exactly as written
            return self._render(i, m)

        return self._regex.sub(repl, text)
