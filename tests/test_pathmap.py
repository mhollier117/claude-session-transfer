from __future__ import annotations

import random
import time

from session_transfer.pathmap import PathMap

PAIR = (r"C:\a\proj", r"D:\w\proj2")


def pm() -> PathMap:
    return PathMap([PAIR])


def test_backslash():
    assert pm().map_text(r"C:\a\proj\x.py") == r"D:\w\proj2\x.py"


def test_forward_slash():
    assert pm().map_text("C:/a/proj/x") == "D:/w/proj2/x"


def test_double_backslash():
    assert pm().map_text(r"C:\\a\\proj\\x") == r"D:\\w\\proj2\\x"


def test_git_bash():
    assert pm().map_text("/c/a/proj/x") == "/d/w/proj2/x"


def test_case_insensitive():
    assert pm().map_text(r"c:\A\PROJ\x") == r"D:\w\proj2\x"


def test_boundary_sibling():
    m = pm()
    assert m.map_text(r"C:\a\proj2\x") == r"C:\a\proj2\x"
    assert m.map_text(r"C:\a\projects") == r"C:\a\projects"


def test_sentence_period():
    m = pm()
    assert m.map_text(r"see C:\a\proj.") == r"see D:\w\proj2."
    assert m.map_text(r"C:\a\proj.zip") == r"C:\a\proj.zip"


def test_longest_first():
    home = r"C:\Users\me"
    newhome = r"D:\Users\you"
    dest = r"E:\dest"
    m = PathMap([(home, newhome), (home + r"\work\proj", dest)])
    assert m.map_text(home + r"\work\proj\f") == dest + r"\f"
    assert m.map_text(home + r"\other") == newhome + r"\other"
    assert m.pairs[0][0] == home + r"\work\proj"


def test_single_pass():
    m = PathMap([(r"C:\a", r"C:\b"), (r"C:\b", r"C:\c")])
    assert m.map_text(r"C:\a\x and C:\b\y") == r"C:\b\x and C:\c\y"


def test_first_wins_same_old():
    m = PathMap([(r"C:\X", r"D:\A"), (r"c:\x", r"D:\B")])
    assert m.map_text(r"C:\X\f") == r"D:\A\f"
    assert len(m.pairs) == 1


def test_spaces_onedrive():
    old = r"C:\Users\mhollier\OneDrive - Bastionpoint Technology LLC\Documents\it's x"
    new = r"D:\Users\bob\OneDrive - Bastionpoint Technology LLC\Documents\it's x"
    m = PathMap([(old, new)])
    assert m.map_text(old + r"\f.txt") == new + r"\f.txt"
    assert m.map_text(old.replace("\\", "/") + "/f.txt") == new.replace("\\", "/") + "/f.txt"
    assert m.map_text(f'"{old}" and more'.replace("\\", "\\\\")) == f'"{new}" and more'.replace("\\", "\\\\")


def test_spaces_end_match():
    m = PathMap([(r"C:\a\proj", r"D:\w\proj2")])
    assert m.map_text(r"C:\a\proj x") == r"D:\w\proj2 x"


def test_file_level_pair():
    m = PathMap([(r"C:\t\s\make_copy.py", r"D:\p\session-files\make_copy.py")])
    assert m.map_text(r"C:\t\s\make_copy.py") == r"D:\p\session-files\make_copy.py"
    assert m.map_text("C:/t/s/make_copy.py") == "D:/p/session-files/make_copy.py"
    assert m.map_text(r"C:\\t\\s\\make_copy.py") == r"D:\\p\\session-files\\make_copy.py"
    assert m.map_text("/c/t/s/make_copy.py") == "/d/p/session-files/make_copy.py"
    assert m.map_text(r"C:\t\s\make_copy.pyc") == r"C:\t\s\make_copy.pyc"


def test_identity_dropped():
    assert bool(PathMap([(r"C:\a", r"c:\A")])) is False
    assert PathMap([(r"C:\a", r"c:\A")]).pairs == []
    assert PathMap([(r"C:\a", r"D:\a")])


def test_identity_pair_shadows_shorter_pair():
    mem = r"C:\c\projects\A\memory"
    m = PathMap([(mem, mem), (r"C:\c\projects\A", r"C:\c\projects\B")])
    assert m.map_text(mem + r"\x.md") == mem + r"\x.md"
    assert m.map_text(r"C:\c\projects\A\other.md") == r"C:\c\projects\B\other.md"
    # All four forms; the matched text is kept as written (casing and form).
    assert m.map_text(r"c:\C\Projects\a\MEMORY\x.md") == r"c:\C\Projects\a\MEMORY\x.md"
    assert m.map_text(r"C:\\c\\projects\\A\\memory\\x.md") == r"C:\\c\\projects\\A\\memory\\x.md"
    assert m.map_text("C:/c/projects/A/memory/x.md") == "C:/c/projects/A/memory/x.md"
    assert m.map_text("/c/c/projects/A/memory/x.md") == "/c/c/projects/A/memory/x.md"
    assert m.map_text("/c/c/projects/A/other") == "/c/c/projects/B/other"
    assert bool(m) is True
    assert m.pairs == [(r"C:\c\projects\A", r"C:\c\projects\B")]
    assert m.all_pairs == [(mem, mem), (r"C:\c\projects\A", r"C:\c\projects\B")]
    assert m.needles() == [b"a"]


def test_identity_first_wins_over_duplicate():
    m = PathMap([(r"C:\X", r"C:\x"), (r"c:\x", r"D:\B")])
    assert m.map_text(r"C:\X\f") == r"C:\X\f"
    assert bool(m) is False
    assert m.pairs == []
    assert m.all_pairs == [(r"C:\X", r"C:\x")]
    # ... and the other way round: the first (non-identity) pair wins.
    m = PathMap([(r"C:\X", r"D:\B"), (r"c:\x", r"c:\x")])
    assert m.map_text(r"C:\X\f") == r"D:\B\f"


def test_identity_only_map_is_falsy_but_leaves_text():
    m = PathMap([(r"C:\a", r"C:\a")])
    assert not m
    assert m.map_text(r"C:\a\x") == r"C:\a\x"
    assert m.needles() == []


def test_trailing_separator_stripped():
    m = PathMap([("C:\\a\\proj\\", "D:\\w\\proj2\\")])
    assert m.pairs == [(r"C:\a\proj", r"D:\w\proj2")]
    assert m.map_text(r"C:\a\proj\x") == r"D:\w\proj2\x"


def test_mid_word_not_mapped():
    m = pm()
    assert m.map_text(r"xC:\a\proj") == r"xC:\a\proj"
    assert m.map_text("/mnt/c/a/proj") == "/mnt/c/a/proj"


def test_mixed_text_and_empty_map():
    m = pm()
    assert m.map_text(r"cd C:\a\proj && ls /c/a/proj/src") == r"cd D:\w\proj2 && ls /d/w/proj2/src"
    assert PathMap([]).map_text(r"C:\a\proj") == r"C:\a\proj"


def test_json_escape_before_path():
    m = pm()
    for esc in ("n", "t", "r", "b", "f"):
        assert m.map_text("line1\\" + esc + r"C:\\a\\proj\\x") == "line1\\" + esc + r"D:\\w\\proj2\\x"
    assert m.map_text("a\\nC:\\a\\proj\\x") == "a\\nD:\\w\\proj2\\x"
    assert m.map_text("a\\n/c/a/proj/x") == "a\\n/d/w/proj2/x"


def test_file_uri():
    assert pm().map_text("file:///C:/a/proj/x") == "file:///D:/w/proj2/x"


def test_left_boundary_negatives():
    m = pm()
    for s in (r"xC:\a\proj", "/mnt/c/a/proj", r"\xC:\a\proj", r"\\xC:\\a\\proj"):
        assert m.map_text(s) == s


def test_needles():
    p = PathMap([(r"C:\a\Proj", r"D:\w\x"), (r"C:\a\Other\Sub", r"D:\w\y"), (r"E:\q\proj", r"F:\z")])
    assert p.needles() == [b"sub", b"proj"]


def test_needles_unicode_and_drive():
    assert PathMap([(r"C:\a\Ünï", r"D:\x")]).needles() == [b"n"]
    assert PathMap([(r"C:\a\ÜÜ", r"D:\x")]).needles() == [b""]
    assert PathMap([("C:\\", "D:\\")]).needles() == [b""]
    assert PathMap([]).needles() == []


# Task 14 (real data): a real import has about ten pairs, and real tool results are long strings. The regex
# was tried at every character (about 1 microsecond each), so a 100 KB string took 0.1 s and a real 61 MB
# session took minutes to import.
_REAL_LIKE = [
    (r"C:\Users\me\.claude\projects\C--work-proj\memory", r"D:\Users\you\.claude\projects\D--w-proj\memory"),
    (r"C:\Users\me\.claude\projects\C--work-proj", r"D:\Users\you\.claude\projects\D--w-proj"),
    (r"C:\Users\me\.claude", r"D:\Users\you\.claude"),
    (r"C:\work\proj", r"D:\w\proj"),
    (r"C:\Users\me", r"D:\Users\you"),
]


def test_long_text_is_mapped_fast():
    m = PathMap(_REAL_LIKE)
    # Prose with a path now and then, as in a long tool result (one ":" or "/" per hundred-odd characters).
    chunk = ("The quick brown fox reads the whole file again and reports back with forty two lines and no "
             "errors at all, then opens C:\\work\\proj\\src\\main.py and says the notes in /c/Users/me/notes "
             "changed since yesterday, which nobody expected because the build had been green all week long.\n")
    text = chunk * (4_000_000 // len(chunk))  # 4 MB
    assert m.map_text(text) == text.replace("C:\\work\\proj", "D:\\w\\proj").replace("/c/Users/me", "/d/Users/you")

    def timed(f) -> float:
        t = time.perf_counter()
        f(text)
        return time.perf_counter() - t

    # Against the regex tried at every position, in the same process, so a busy machine slows both: about
    # 0.07 s against 0.9 s here. Best of three for the fast one.
    fast = min(timed(m.map_text) for _ in range(3))
    every_position = timed(lambda s: m._regex.sub(m._repl, s))
    assert fast * 4 < every_position, f"map_text {fast:.2f} s, regex at every position {every_position:.2f} s"


_TOKENS = ["C:", "c:", "D:", "\\", "\\\\", "/", "/c/", "/C/", "work", "WORK", "proj", "Proj2", "proj.", ".zip",
           "Users", "me", "mE", ".claude", "projects", "C--work-proj", "memory", " ", "x", "_", "-", ".", ":",
           "\\n", "\n", '"', "file:///", "\u212a", "\u0130", "ı", "é"]


def test_map_text_equals_regex_sub():
    """The candidate scan finds exactly what the regex finds when it is tried at every position."""
    m = PathMap(_REAL_LIKE + [(r"E:\x\y", r"E:\x\y"), (r"E:\x", r"F:\z"), ("G:\\", "H:\\")])
    rng = random.Random(1414)
    for _ in range(20_000):
        s = "".join(rng.choice(_TOKENS) for _ in range(rng.randint(0, 24)))
        assert m.map_text(s) == m._regex.sub(m._repl, s), s


def test_unc_old_prefix_still_maps():
    """A pair whose old path does not start with a drive (e.g. a CLAUDE_CONFIG_DIR on a share) is mapped too."""
    m = PathMap([(r"\\srv\share\claude", r"D:\c"), (r"C:\a", r"D:\b")])
    text = r"see \\srv\share\claude\x and C:\a\y"
    assert m.map_text(text) == m._regex.sub(m._repl, text)
    assert r"D:\c\x" in m.map_text(text) and r"D:\b\y" in m.map_text(text)
