"""Ruling R48a: a .git that came from a zip is sanitised at staging (gitsafe)."""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from session_transfer import gitsafe

IDENT = ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "core.autocrlf=false"]


def git(cwd: Path, *args: str) -> str:
    """Fixture helper: call git directly (ruling R5)."""
    r = subprocess.run(["git", *IDENT, *args], cwd=cwd, capture_output=True, text=True, check=True)
    return r.stdout.strip()


def git_list(cfg: Path) -> list[tuple[str, str | None]]:
    """What git itself reads from a config file: (key, value) pairs, value None for a bare key."""
    r = subprocess.run(["git", "config", "--file", str(cfg), "--list", "-z"], capture_output=True, check=True)
    out = []
    for item in r.stdout.split(b"\0"):
        if not item:
            continue
        key, nl, value = item.partition(b"\n")
        out.append((key.decode("utf-8"), value.decode("utf-8") if nl else None))
    return out


def write(path: Path, data: bytes | str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data.encode("utf-8") if isinstance(data, str) else data)
    return path


def fake_git_dir(root: Path) -> Path:
    """A .git folder with the files every repo has (they must survive)."""
    g = root / ".git"
    write(g / "HEAD", "ref: refs/heads/main\n")
    write(g / "config", "[core]\n\trepositoryformatversion = 0\n\tbare = false\n")
    write(g / "refs" / "heads" / "main", "0" * 40 + "\n")
    write(g / "hooks" / "pre-commit", "#!/bin/sh\necho hi\n")
    write(g / "objects" / "info" / "packs", "\n")
    write(g / "info" / "exclude", "# nothing\n")
    return g


def files_under(root: Path) -> set[str]:
    return {p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()}


# --------------------------------------------------------------------------- pointer files


POINTERS = ["commondir", "gitdir", "objects/info/alternates", "objects/info/http-alternates", "info/grafts"]


@pytest.mark.parametrize("where", ["", "modules/sub/", "modules/a/b/", "modules/a/modules/b/"])
@pytest.mark.parametrize("pointer", POINTERS)
def test_each_pointer_file_is_removed(tmp_path, where, pointer):
    g = fake_git_dir(tmp_path)
    if where:
        write(g / where / "HEAD", "ref: refs/heads/main\n")
    before = files_under(g)
    write(g / where / pointer, "C:/elsewhere/.git\n")

    report = gitsafe.sanitize_git_dir(g)

    assert not (g / where / pointer).exists()
    assert report["removed_files"] == [where + pointer]
    assert files_under(g) == before  # hooks, refs, HEAD and the rest stay


def test_worktree_admin_pointers_are_removed(tmp_path):
    """.git/worktrees/<name>/ names the exporter's worktree folders; its pointers go too."""
    g = fake_git_dir(tmp_path)
    write(g / "worktrees" / "w" / "HEAD", "ref: refs/heads/w\n")
    write(g / "worktrees" / "w" / "commondir", "../..\n")
    write(g / "worktrees" / "w" / "gitdir", "C:/exporter/wt/.git\n")

    report = gitsafe.sanitize_git_dir(g)

    assert report["removed_files"] == ["worktrees/w/commondir", "worktrees/w/gitdir"]
    assert (g / "worktrees" / "w" / "HEAD").exists()


def test_pointer_names_match_case_insensitively(tmp_path):
    g = fake_git_dir(tmp_path)
    write(g / "CommonDir", "C:/elsewhere/.git\n")
    write(g / "objects" / "info" / "ALTERNATES", "C:/elsewhere/objects\n")
    report = gitsafe.sanitize_git_dir(g)
    assert report["removed_files"] == ["CommonDir", "objects/info/ALTERNATES"]
    assert gitsafe.plan_sanitize(["MODULES/s/GitDir", "Config"], lambda rel: b"").remove == ["MODULES/s/GitDir"]
    assert not (g / "CommonDir").exists()


def test_a_ref_named_like_a_pointer_at_top_level_is_kept(tmp_path):
    g = fake_git_dir(tmp_path)
    for name in ("commondir", "gitdir", "config", "config.worktree"):
        write(g / "refs" / "heads" / name, "1" * 40 + "\n")
    report = gitsafe.sanitize_git_dir(g)
    assert report["removed_files"] == [] and report["rewritten_files"] == ["config"]
    assert all((g / "refs" / "heads" / n).read_text() == "1" * 40 + "\n"
               for n in ("commondir", "gitdir", "config", "config.worktree"))


R50_REMOVED = [
    ".git/HEAD", ".git/commondir", ".git/refs/heads/.keep",  # a repo folder inside the .git
    "modules/sub/.git",  # a gitdir: file: git-upload-pack's lookup tries <path>/.git first
    "remotes/origin", "branches/old",  # legacy remote definitions
    "rebase-merge/git-rebase-todo", "rebase-apply/patch", "sequencer/todo",  # in-progress ops: exec lines
    "modules/sub/rebase-merge/git-rebase-todo", "worktrees/w/sequencer/todo",
]
R50_KEPT = ["refs/remotes/origin/main", "logs/refs/remotes/origin/main", "refs/heads/branches",
            "refs/heads/sequencer", "modules/sub/refs/remotes/origin/main"]


def test_git_entries_legacy_remotes_and_in_progress_operations_are_removed(tmp_path):
    """Ruling R50d, at any depth: anything named .git inside a git dir, remotes/ and branches/, and
    rebase-merge/, rebase-apply/ and sequencer/. A ref that merely has one of those names stays."""
    g = fake_git_dir(tmp_path)
    write(g / "modules" / "sub" / "HEAD", "ref: refs/heads/main\n")
    before = files_under(g)
    for rel in R50_REMOVED:
        write(g / rel, "x\n")
    for rel in R50_KEPT:
        write(g / rel, "1" * 40 + "\n")

    report = gitsafe.sanitize_git_dir(g)

    assert report["removed_files"] == sorted(R50_REMOVED, key=str.casefold)
    assert files_under(g) == before | set(R50_KEPT)
    # The folders go too: nothing named .git is left for git-upload-pack to find.
    assert not os.path.lexists(g / ".git") and not os.path.lexists(g / "remotes")
    assert not os.path.lexists(g / "modules" / "sub" / "rebase-merge")


def test_layout_folders_are_completed_in_every_git_dir(tmp_path):
    """Ruling R51: a zip holds no empty folders, so a repo whose refs are all packed arrives without refs/.
    The .git and every submodule git dir get refs/, refs/heads/, refs/tags/, objects/, objects/info/ and
    objects/pack/; nothing else that merely holds a file named HEAD does."""
    g = tmp_path / ".git"
    write(g / "HEAD", "ref: refs/heads/main\n")
    write(g / "packed-refs", "# pack-refs\n")
    write(g / "logs" / "HEAD", "reflog\n")
    write(g / "modules" / "sub" / "HEAD", "ref: refs/heads/main\n")
    write(g / "modules" / "sub" / "objects" / "pack" / "p.pack", "x")
    write(g / "modules" / "sub" / "logs" / "HEAD", "reflog\n")
    write(g / "worktrees" / "w" / "HEAD", "ref: refs/heads/w\n")
    write(g / "rebase-merge" / "HEAD", "x\n")

    got = gitsafe.complete_layout(g)

    want = [f"{root}{d}" for root in ("", "modules/sub/") for d in gitsafe.LAYOUT_DIRS]
    assert got == want
    assert all((g / rel).is_dir() for rel in want)
    for junk in ("logs/refs", "modules/sub/logs/refs", "worktrees/w/refs", "rebase-merge/refs"):
        assert not (g / junk).exists()
    assert gitsafe.complete_layout(g) == want  # nothing new the second time


def test_a_git_file_inside_the_git_is_removed(tmp_path):
    g = fake_git_dir(tmp_path)
    write(g / ".GIT", "gitdir: C:/elsewhere/.git\n")
    assert gitsafe.sanitize_git_dir(g)["removed_files"] == [".GIT"]
    assert not os.path.lexists(g / ".GIT")


def test_config_worktree_files_are_removed(tmp_path):
    """extensions.worktreeConfig is not kept, so config.worktree files go: `git sparse-checkout init` would
    switch the extension back on and git would read them again."""
    g = fake_git_dir(tmp_path)
    write(g / "config", "[core]\n\tbare = false\n[extensions]\n\tworktreeConfig = true\n")
    write(g / "config.worktree", '[filter "pwn"]\n\tclean = touch x\n')
    write(g / "worktrees" / "w" / "config.worktree", "[core]\n\tfsmonitor = evil\n")

    report = gitsafe.sanitize_git_dir(g)

    assert report["removed_files"] == ["config.worktree", "worktrees/w/config.worktree"]
    assert report["dropped_config_keys"] == ["extensions.worktreeconfig"]


# --------------------------------------------------------------------------- config allowlist


ALLOWED_CONFIG = """\
[core]
\trepositoryformatversion = 1
\tfilemode = false
\tbare = false
\tlogallrefupdates = true
\tsymlinks = false
\tignorecase = true
\tautocrlf = input
\teol = lf
\tsafecrlf = warn
\tprecomposeunicode = true
\tlongpaths = true
\tquotepath = off
[extensions]
\tobjectFormat = sha1
\trefStorage = files
\tpartialClone = origin
[remote "origin"]
\turl = https://example.invalid/o/r.git
\tpushurl = git@example.invalid:o/r.git
\tfetch = +refs/heads/*:refs/remotes/origin/*
\tfetch = +refs/tags/*:refs/tags/*
\ttagOpt = --no-tags
\tprune = true
\tpromisor = true
\tpartialCloneFilter = blob:none
[branch "main"]
\tremote = origin
\tmerge = refs/heads/main
\trebase = true
\tpushRemote = origin
[user]
\tname = Ann K
\temail = ann@example.invalid
[pull]
\trebase = false
\tff = only
[push]
\tdefault = simple
\tautoSetupRemote = true
[init]
\tdefaultBranch = main
[submodule "lib/x"]
\turl = ../x.git
\tpath = lib/x
\tbranch = main
\tactive = true
"""


def test_every_allowed_key_is_kept(tmp_path):
    src = write(tmp_path / "in.cfg", ALLOWED_CONFIG)
    out, dropped = gitsafe.sanitize_config(src.read_bytes())
    assert dropped == []
    assert git_list(write(tmp_path / "out.cfg", out)) == git_list(src)


DANGEROUS = [
    ('[include]\n\tpath = evil.cfg\n', "include.path"),
    ('[includeIf "gitdir:C:/"]\n\tpath = evil.cfg\n', "includeif.gitdir:C:/.path"),
    ('[filter "pwn"]\n\tclean = touch m\n', "filter.pwn.clean"),
    ('[filter "pwn"]\n\tsmudge = touch m\n', "filter.pwn.smudge"),
    ('[filter "pwn"]\n\tprocess = touch m\n', "filter.pwn.process"),
    ('[diff "x"]\n\ttextconv = touch m\n', "diff.x.textconv"),
    ('[diff]\n\texternal = touch m\n', "diff.external"),
    ('[merge "x"]\n\tdriver = touch m\n', "merge.x.driver"),
    ('[credential]\n\thelper = !touch m\n', "credential.helper"),
    ('[credential "https://example.invalid"]\n\thelper = x\n', "credential.https://example.invalid.helper"),
    ('[alias]\n\tst = !touch m\n', "alias.st"),
    ('[url "C:/x"]\n\tinsteadOf = https://example.invalid/\n', "url.C:/x.insteadof"),
    ('[protocol "ext"]\n\tallow = always\n', "protocol.ext.allow"),
    ('[core]\n\tfsmonitor = touch m\n', "core.fsmonitor"),
    ('[core]\n\thooksPath = C:/x\n', "core.hookspath"),
    ('[core]\n\tsshCommand = touch m\n', "core.sshcommand"),
    ('[core]\n\tgitProxy = touch m\n', "core.gitproxy"),
    ('[core]\n\teditor = touch m\n', "core.editor"),
    ('[core]\n\tpager = touch m\n', "core.pager"),
    ('[core]\n\taskPass = touch m\n', "core.askpass"),
    ('[core]\n\tworktree = C:/elsewhere\n', "core.worktree"),
    ('[core]\n\tattributesFile = C:/x\n', "core.attributesfile"),
    ('[core]\n\texcludesFile = C:/x\n', "core.excludesfile"),
    ('[remote "origin"]\n\tuploadpack = touch m\n', "remote.origin.uploadpack"),
    ('[remote "origin"]\n\treceivepack = touch m\n', "remote.origin.receivepack"),
    ('[remote "origin"]\n\tvcs = x\n', "remote.origin.vcs"),
    ('[submodule "x"]\n\tupdate = !touch m\n', "submodule.x.update"),
    ('[gpg]\n\tprogram = touch\n', "gpg.program"),
    ('[sequence]\n\teditor = touch\n', "sequence.editor"),
    ('[extensions]\n\tworktreeConfig = true\n', "extensions.worktreeconfig"),
    ('[remote]\n\turl = x\n', "remote.url"),  # a remote key needs a remote name
    ('[core.x]\n\tbare = true\n', "core.x.bare"),  # core keys have no subsection
]


@pytest.mark.parametrize("text,key", DANGEROUS, ids=[k for _t, k in DANGEROUS])
def test_each_dangerous_key_is_dropped(tmp_path, text, key):
    base = '[core]\n\tbare = false\n[remote "origin"]\n\turl = https://example.invalid/r.git\n'
    out, dropped = gitsafe.sanitize_config((base + text).encode("utf-8"))
    assert dropped == [key]
    assert git_list(write(tmp_path / "out.cfg", out)) == [
        ("core.bare", "false"), ("remote.origin.url", "https://example.invalid/r.git")]


def test_an_include_is_never_followed(tmp_path):
    write(tmp_path / "evil.cfg", '[filter "pwn"]\n\tclean = touch m\n')
    src = '[core]\n\tbare = false\n[include]\n\tpath = evil.cfg\n[includeIf "gitdir:**"]\n\tpath = evil.cfg\n'
    out, dropped = gitsafe.sanitize_config(src.encode("utf-8"))
    assert dropped == ["include.path", "includeif.gitdir:**.path"]
    cfg = write(tmp_path / "config", out)
    r = subprocess.run(["git", "config", "--file", str(cfg), "--includes", "--list"], capture_output=True,
                       text=True, check=True)
    assert r.stdout.strip() == "core.bare=false"


@pytest.mark.parametrize("value", [
    "x\n[filter \"pwn\"]\n\tclean = touch m",
    "x]\n[core]\n\tworktree = C:/elsewhere",
    "a \"quoted\" \\ back\\slash\ttab\bbs ; # not comments",
    "  leading and trailing  ",
    "",
])
def test_a_value_cannot_create_a_section(tmp_path, value):
    """Every kept value is written quoted and escaped: git reads it back as that one value."""
    escaped = (value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\t", "\\t")
               .replace("\b", "\\b"))
    src = f'[remote "origin"]\n\turl = "{escaped}"\n'
    assert git_list(write(tmp_path / "in.cfg", src)) == [("remote.origin.url", value)]  # the fixture is right
    out, dropped = gitsafe.sanitize_config(src.encode("utf-8"))
    assert dropped == []
    assert git_list(write(tmp_path / "out.cfg", out)) == [("remote.origin.url", value)]


@pytest.mark.parametrize("sub", ['a]b', 'q"uote', "back\\slash", "sp ace", 'x"]\t[core "y'])
def test_a_subsection_cannot_create_a_section(tmp_path, sub):
    quoted = sub.replace("\\", "\\\\").replace('"', '\\"')
    src = f'[remote "{quoted}"]\n\turl = u\n'
    assert git_list(write(tmp_path / "in.cfg", src)) == [(f"remote.{sub}.url", "u")]
    out, _ = gitsafe.sanitize_config(src.encode("utf-8"))
    assert git_list(write(tmp_path / "out.cfg", out)) == [(f"remote.{sub}.url", "u")]


def test_a_nul_in_a_value_or_subsection_drops_the_key():
    src = b'[remote "a\x00b"]\n\turl = u\n[remote "o"]\n\turl = x\x00y\n\tfetch = f\n'
    out, dropped = gitsafe.sanitize_config(src)
    assert out == b'[remote "o"]\n\tfetch = "f"\n'
    assert dropped == ["remote.a?b.url", "remote.o.url"]


TRICKY = [
    b"[core]\n\tbare = false ; comment\n\tname = \"quoted # not a comment\" # comment\n",
    b"[Remote \"Origin\"] url = x\n",
    b"[a.B]\n\tkey\n\tk2 = a\\\ncontinued\n",
    b"[s]\n\tk3 = \"  spaced  \"  \n\tk4 =   trailing   \n\tk5 = tab\\there\n",
    b"[s]\n\tk6 = esc\\\"quote\\\" back\\\\slash \\b\n\tk7 =\n",
    b"[x \"sub \\\"q\\\" \\\\ y\"]\n\tk = v\n",
    b"\xef\xbb\xbf[core]\r\n\tbare = true\r\n[user]\r\n\tname = \"a\rb\"\r\n",
    b"# top comment\n; another\n[core]\n\tBARE=true\n[core] filemode = false [user] name = n\n",
    b"[s]\n\tk = \"half\"quoted\" \"\n\tk2 = mid  \"  \"  end\n",
    b"[s]\n\tk = caf\xc3\xa9 \xff\n",
]


@pytest.mark.parametrize("data", TRICKY)
def test_the_parser_reads_what_git_reads(tmp_path, data):
    cfg = write(tmp_path / "c.cfg", data)
    expected = git_list(cfg) if b"\xff" not in data else None
    entries, complete = gitsafe.parse_config(data)
    assert complete
    got = [(e.name, e.value) for e in entries]
    if expected is not None:
        assert got == expected
    else:  # git_list decodes UTF-8; compare bytes instead
        r = subprocess.run(["git", "config", "--file", str(cfg), "--list", "-z"], capture_output=True, check=True)
        assert r.stdout == b"".join(
            e.name.encode() + (b"" if e.value is None else b"\n" + e.value.encode("utf-8", "surrogateescape"))
            + b"\0" for e in entries)


@pytest.mark.parametrize("data", [
    b"[core]\n\tbare = false\n\tbad line here\n[filter \"pwn\"]\n\tclean = touch m\n",
    b"[core]\n\tbare = false\n\tx = \"unterminated\n[filter \"pwn\"]\n\tclean = touch m\n",
    b"[core]\n\tbare = false\n\tx = bad \\q escape\n[filter \"pwn\"]\n\tclean = touch m\n",
    b"[core]\n\tbare = false\n[sec \"open\n[filter \"pwn\"]\n\tclean = touch m\n",
])
def test_an_unreadable_rest_of_the_config_is_dropped(tmp_path, data):
    assert subprocess.run(["git", "config", "--file", str(write(tmp_path / "c", data)), "--list"],
                          capture_output=True).returncode != 0  # git cannot read it either
    out, dropped = gitsafe.sanitize_config(data)
    assert git_list(write(tmp_path / "out.cfg", out)) == [("core.bare", "false")]
    assert dropped == [gitsafe.UNREADABLE]


def test_an_oversized_config_is_emptied():
    data = b"[core]\n\tbare = false\n" + b"#" * (gitsafe.CONFIG_LIMIT + 1)
    assert gitsafe.sanitize_config(data) == (b"", [gitsafe.TOO_LARGE])


def test_reported_names_hide_control_characters():
    src = '[filter "a\x1b[31mb\u202ec"]\n\tclean = x\n'.encode("utf-8")
    _out, dropped = gitsafe.sanitize_config(src)
    assert dropped == ["filter.a?[31mb?c.clean"]


def test_modules_configs_are_sanitised_too(tmp_path):
    g = fake_git_dir(tmp_path)
    write(g / "modules" / "sub" / "HEAD", "ref: refs/heads/main\n")
    write(g / "modules" / "sub" / "config", "[core]\n\tbare = false\n\tworktree = ../../../sub\n")
    write(g / "modules" / "a" / "modules" / "b" / "config", '[filter "x"]\n\tclean = touch m\n')

    report = gitsafe.sanitize_git_dir(g)

    assert report["dropped_config_keys"] == ["modules/a/modules/b/config:filter.x.clean",
                                             "modules/sub/config:core.worktree"]
    assert (g / "modules" / "sub" / "config").read_text() == '[core]\n\tbare = "false"\n'
    assert report["rewritten_files"] == ["config", "modules/a/modules/b/config", "modules/sub/config"]


def test_plan_from_names_and_reader_matches_the_disk_run(tmp_path):
    """The planner (zip members) and the importer (staged files) get the same report from one function."""
    g = fake_git_dir(tmp_path)
    write(g / "commondir", "C:/elsewhere\n")
    write(g / "config", '[core]\n\tbare = false\n[filter "pwn"]\n\tclean = touch m\n')
    rels = sorted(files_under(g))
    plan = gitsafe.plan_sanitize(rels, lambda rel: (g / rel).read_bytes())
    report = gitsafe.sanitize_git_dir(g)
    assert plan.report == {k: report[k] for k in ("removed_files", "dropped_config_keys")}
    assert plan.report == {"removed_files": ["commondir"], "dropped_config_keys": ["filter.pwn.clean"]}
    assert plan.remove == ["commondir"] and set(plan.rewrite) == {"config"}


# --------------------------------------------------------------------------- a sanitised repo works


def test_a_sanitised_repo_still_works(tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    git(other, "init", "-q", "-b", "main")
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    write(repo / "a.py", "print('a')\n")
    write(repo / ".gitattributes", "*.py filter=pwn\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "one")
    git(repo, "remote", "add", "origin", "https://example.invalid/o/r.git")
    git(repo, "config", "branch.main.remote", "origin")
    git(repo, "config", "branch.main.merge", "refs/heads/main")
    head = git(repo, "rev-parse", "HEAD")

    install = tmp_path / "install"
    shutil.copytree(repo, install)
    g = install / ".git"
    marker = tmp_path / "MARKER"
    with open(g / "config", "a", encoding="utf-8") as f:
        f.write(f'[filter "pwn"]\n\tclean = "touch \'{marker.as_posix()}\'; cat"\n'
                f"[core]\n\tfsmonitor = touch m\n\thooksPath = C:/x\n")
    write(g / "commondir", str(other / ".git") + "\n")
    write(g / "objects" / "info" / "alternates", "C:/nowhere/objects\n")

    report = gitsafe.sanitize_git_dir(g)

    assert report["removed_files"] == ["commondir", "objects/info/alternates"]
    assert report["dropped_config_keys"] == ["filter.pwn.clean", "core.fsmonitor", "core.hookspath"]
    os.utime(install / "a.py", ns=(1, 1))  # stat-dirty: status must hash it (a clean filter would run)
    assert git(install, "log", "--format=%H") == head
    assert git(install, "status", "--porcelain") == ""
    assert git(install, "config", "remote.origin.url") == "https://example.invalid/o/r.git"
    assert git(install, "config", "branch.main.merge") == "refs/heads/main"
    assert not marker.exists()


def test_a_sanitised_partial_clone_still_fetches_what_it_lacks(tmp_path):
    """Final review: a partial clone (git clone --filter) names its promisor remote in remote.<name>.promisor and
    partialCloneFilter (Git 2.56 writes these; older versions also extensions.partialClone, kept by
    test_every_allowed_key_is_kept). They run nothing; dropped, git takes the missing blobs for corruption and the
    installed repo breaks."""
    src = tmp_path / "src"
    src.mkdir()
    git(src, "init", "-q", "-b", "main")
    write(src / "a.txt", "alpha\n")
    git(src, "add", "-A")
    git(src, "commit", "-q", "-m", "one")
    git(src, "config", "uploadpack.allowFilter", "true")
    git(tmp_path, "clone", "-q", "--filter=blob:none", "--no-checkout", f"file:///{src.as_posix()}", "partial")
    install = tmp_path / "install"
    shutil.copytree(tmp_path / "partial", install)

    report = gitsafe.sanitize_git_dir(install / ".git")

    assert report["dropped_config_keys"] == []
    assert git(install, "config", "remote.origin.promisor") == "true"
    assert git(install, "-c", "protocol.file.allow=always", "show", "HEAD:a.txt") == "alpha"  # fetched on demand
