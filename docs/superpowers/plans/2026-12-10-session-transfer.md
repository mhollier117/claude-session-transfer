# Session Transfer Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A Claude Code plugin whose two skills export a session (conversation, side data, memory, project folder,
session-critical outside files) to one zip, and import that zip on another Windows machine so
`claude --resume <sid>` works at the destination.

**Architecture:** A stdlib-only Python package (`scripts/session_transfer/`) does all file work behind a JSON CLI
(`scripts/st.py`). Two skills (`session-export`, `session-import`) hold the conversation and call the CLI. Export
streams files into a zip64 archive with a manifest. Import validates the zip, stages it, builds a plan, then
installs in a fixed order with backups, a log and verification.

**Tech Stack:** Python 3.12+ stdlib (`zipfile`, `json`, `hashlib`, `subprocess`, `ctypes`), git CLI, pytest
(dev only), Claude Code plugin format.

**Spec:** `docs/superpowers/specs/2026-12-09-session-transfer-design.md`. Read it first. Section numbers below
(e.g. "spec 6.4") point into it.

## Global Constraints

- Windows only. Python floor **3.12**; no 3.13+ only APIs. Tests pass on `py -3.12` and `py -3.14`.
- Stdlib only at runtime. pytest is the only dev dependency.
- Every engine command prints exactly one JSON object to stdout; on failure it prints `{"ok": false, "error": ...}`
  and exits 1. Diagnostics go to stderr.
- The engine never writes to `~/.claude.json`, `sessions/`, `session-env/`, `shell-snapshots/` or
  `.credentials.json`.
- Tests never write under the real `%USERPROFILE%\.claude`, except the opt-in e2e task (Task 15), which cleans up.
- Every git call goes through `gitops.git()`, which adds `-c core.hooksPath=NUL`.
- Run extracted content never; Python is always invoked with `-I`.
- Unchanged transcript lines are written byte for byte. These are never altered:
  - blocks of type `thinking`, `redacted_thinking`, `image`, `document`, `server_tool_use`, `mcp_tool_use`,
    `mcp_tool_result`, `advisor_tool_result`, or any type ending in `_tool_result` other than plain `tool_result`;
  - any dict holding an `encrypted_content` key;
  - every `signature` value.

  This list comes from a scan of all 4,702 real transcripts on 2026-12-10. `advisor_tool_result` carries an
  `encrypted_content` the API verifies.
- Dropped record types on import (spec 6.4): `api-request`, `api-request-shape`, `api-request-blob`,
  `session-owner`, `bridge-session`, `dev-mods`, `history-suppression`. The last is a Remote Control flag tied to
  the exporter's account (`cause: restored_owner_mismatch`); it suppresses the remote history view.
- Zip: zip64 always, DEFLATE level 6, STORED for `.zip .gz .7z .png .jpg .jpeg .gif .webp .mp4 .pdf .docx .xlsx
  .pptx .whl .jar`; UTF-8 names with `/`; `manifest.json` is the last entry.
- Manifest: `format: "claude-session-transfer"`, `format_version: 1`.
- Folder names: spec 3.1 (200-character limit, Java hash, base 36).
- Size warning at 4 GB (`4 * 1024**3` bytes). Import sanity limit 300 GB total uncompressed.
- Brand: "Bastionpoint" (one word, capital B) in any user-facing text.
- No GitHub Actions workflow. Tests run locally.

## Review Focus

1. **Paths with spaces, apostrophes, non-ASCII or OneDrive names** (`C:\Users\mhollier\OneDrive - Bastionpoint
   Technology LLC\...`). Encoding, path mapping and zip names must keep them intact. Test in Tasks 1, 2 and 8.
2. **A launch folder still open in another program while exporting** (locked files, e.g. an open `.xlsx` or a
   running SQLite db). Export lists them and stops unless `--skip-unreadable`, and never writes a partial zip.
   Test in Task 8.
3. **Importing "here" into the folder of the very session running the import.** Live-session check must not
   refuse a `new` import, and must refuse `replace` of the running sid. Test in Task 10.
4. **A transcript whose last line is half-written** (export of the running session, or a crash). The cut copy
   and the importer must not choke on it. Test in Tasks 4 and 3.
5. **Running export or import twice in a row** (double click, retry after an error). The second export makes a
   new zip name; a second import of the same zip reports `identical` and changes nothing. Test in Tasks 8 and 10.

---

## File Structure

```
.claude-plugin/plugin.json            plugin manifest (Task 13)
.claude-plugin/marketplace.json       repo as its own marketplace (Task 13)
skills/session-export/SKILL.md        export conversation (Task 13)
skills/session-import/SKILL.md        import conversation (Task 13)
scripts/find-python.ps1               Python preflight (Task 13)
scripts/st.py                         entry point -> session_transfer.cli.main (Task 12)
scripts/session_transfer/__init__.py  __version__, FORMAT, FORMAT_VERSION (Task 1)
scripts/session_transfer/env.py       Env, folder-name encoding, long paths (Task 1)
scripts/session_transfer/pathmap.py   PathMap (Task 2)
scripts/session_transfer/jsonl.py     record transform, streaming rewrite, verify (Task 3)
scripts/session_transfer/transcript.py  session discovery and transcript analysis (Task 4)
scripts/session_transfer/gitops.py    git helpers (Task 5)
scripts/session_transfer/liveness.py  live-session check (Task 6)
scripts/session_transfer/archive.py   zip writer, manifest, safe reader, staged extraction (Task 7)
scripts/session_transfer/exporter.py  export dry run and export (Task 8)
scripts/session_transfer/planner.py   import plan (Task 9)
scripts/session_transfer/importer.py  import execution, log, verification (Task 10)
scripts/session_transfer/undo.py      apply-incoming, undo (Task 11)
scripts/session_transfer/findzips.py  candidate zip discovery (Task 12)
scripts/session_transfer/cli.py       argparse subcommands, JSON output (Task 12)
tests/conftest.py                     fake machines, session builder (Task 1, grows)
tests/test_*.py                       one file per module
tests/test_realdata.py                opt-in real-session harness (Task 14)
tests/e2e/run_e2e.py                  opt-in real-CLI end to end (Task 15)
pyproject.toml                        pytest config only (Task 1)
README.md, docs/user-guide.md         (Task 13)
plan.md, .claude-project              session continuity (Task 1)
```

---

### Task 1: Package skeleton, environment and folder-name encoding

**Files:**
- Create: `pyproject.toml` (`[tool.pytest.ini_options] testpaths=["tests"]`, `pythonpath=["scripts"]`,
  markers `realdata`, `e2e`), `scripts/session_transfer/__init__.py`, `scripts/session_transfer/env.py`,
  `tests/conftest.py`, `tests/test_env.py`, `plan.md`, `.claude-project`.

**Interfaces:**
- Produces:
  - `__version__ = "1.0.0"`, `FORMAT = "claude-session-transfer"`, `FORMAT_VERSION = 1`.
  - `@dataclass(frozen=True) class Env: claude_dir: Path; home: Path; staging_root: Path; username: str; computer: str`
  - `default_env() -> Env`: `claude_dir` = `CLAUDE_CONFIG_DIR` or `home/.claude`. `home` = `USERPROFILE`.
    `staging_root` = `LOCALAPPDATA\claude-session-transfer\staging`. `username` = `USERNAME`.
    `computer` = `COMPUTERNAME`.
  - `java_hash(s: str) -> int` (signed 32-bit, over UTF-16 code units).
  - `encode_folder_name(path: str) -> str`. JS semantics: every UTF-16 code unit outside `[A-Za-z0-9]` becomes
    `-`, so a character above U+FFFF becomes `--`. Over 200 units, it is the first 200, then `-`, then
    `base36(abs(java_hash(path)))`.
  - `canonical_path(path: Path) -> Path`: absolute and resolved, with every existing component in its on-disk
    casing (via `os.path.realpath`/`GetFinalPathNameByHandleW`, with the `\\?\` prefix stripped). Import uses it
    for the destination string in `cwd`, folder names and the resume command.
  - `lp(path) -> str`: an absolute path with the `\\?\` prefix (UNC becomes `\\?\UNC\`). Idempotent.
  - `is_home_or_drive_root(path: Path, home: Path) -> bool` (case-insensitive, normalised).
  - `tests/conftest.py` fixture `machine(name)` → `Env` rooted in `tmp_path/<name>/` with
    `Users/<name>/.claude/{projects,file-history,todos,tasks,plans,paste-cache}` created and
    `staging_root=tmp_path/<name>/staging`.

- [ ] **Step 1: Write failing tests** in `tests/test_env.py`:
  - `test_encode_short`: `encode_folder_name(r"C:\claude-code\cc\claude_improvements\importexport") ==
    "C--claude-code-cc-claude-improvements-importexport"`.
  - `test_encode_onedrive_spaces`:
    `encode_folder_name(r"C:\Users\mhollier\OneDrive - Bastionpoint Technology LLC\Documents") ==
    "C--Users-mhollier-OneDrive---Bastionpoint-Technology-LLC-Documents"`.
  - `test_java_hash_vectors`: `java_hash("") == 0`, `java_hash("a") == 97`, `java_hash("hello") == 99162322`,
    and `java_hash("😀") == 1772899` (two UTF-16 units: `55357*31 + 56832`).
  - `test_encode_astral_is_two_dashes`: `encode_folder_name("C:\\😀x") == "C----x"`. JS replaces each UTF-16
    code unit, so an emoji becomes two dashes.
  - `test_encode_long`: for `p = "C:\\" + "x" * 250`, the result is `encode(p)[:200] + "-" +
    base36(abs(java_hash(p)))` and its length is 201 plus the hash length. Use a local base36 helper in the test.
  - `test_encode_matches_real_cli` (verified 2026-12-10 against a folder Claude Code created):
    `encode_folder_name(r"C:\Users\mhollier\AppData\Local\Temp\st-long" + "\\😀-" + "padding_" * 20)` ends with
    `"-padding--bn80uh"` and is 207 characters long.
  - `test_lp_idempotent` and `test_lp_unc`.
  - `test_home_or_drive_root`: `C:\` → True; `home` and its differently cased spelling → True; `home\sub` → False.
  - `test_canonical_path_casing`: a folder created as `tmp/MixedCase` and passed as `tmp/mixedcase` comes back as
    `MixedCase`.
- [ ] **Step 2:** Run `py -3.14 -m pytest tests/test_env.py -q`. Expected: FAIL (module missing).
- [ ] **Step 3:** Implement `env.py` per Interfaces. Write `plan.md` (current task, next task, decisions) and
  `.claude-project` (`repo`, `lastCommit`, `lastSynced`). The repo is `mhollier117/claude-session-transfer`.
- [ ] **Step 4:** Run `py -3.14 -m pytest -q` and `py -3.12 -m pytest -q`. Expected: PASS. If 3.12 lacks pytest,
  run `uv run --python 3.12 --with pytest pytest -q`.
- [ ] **Step 5:** Commit: `git commit -m "Add package skeleton and folder-name encoding"`.

### Task 2: PathMap

**Files:** Create `scripts/session_transfer/pathmap.py`, `tests/test_pathmap.py`.

**Interfaces:**
- Consumes: nothing.
- Produces: `class PathMap` with:
  - `__init__(self, pairs: list[tuple[str, str]])`. Pairs are Windows absolute paths.
    - Drop pairs where old equals new, compared case-insensitively.
    - Keep the first pair for any duplicate old prefix (case-insensitive).
    - Trailing separators are stripped.
  - `pairs -> list[tuple[str, str]]`: the effective pairs, longest old first.
  - `map_text(self, text: str) -> str`.
  - `__bool__`.

Algorithm (not determined by tests alone):

- Build one compiled regex: an alternation over all pairs, longest old first, matched with `re.IGNORECASE`.
- For each pair, the old path's components are joined by a separator group. It matches one of `\\\\` (two
  backslashes), `\\` (one), or `/`, and must stay the same through the match (use a backreference).
- A Git Bash alternative, `/<drive lower or upper>/<components joined by />`, is added per pair.
- Left boundary lookbehind: `(?<![A-Za-z0-9_.\-/])`.
- Right boundary lookahead: end, the same separator, or a character not in `[A-Za-z0-9_\-.]`, or a `.` not
  followed by `[A-Za-z0-9_]`.
- The replacement function finds which pair matched (named groups `p0`, `p1`, ...) and renders that pair's new
  path in the same form: the same separator, or Git Bash.

- [ ] **Step 1: Failing tests:**
  - `test_backslash`: `C:\a\proj\x.py` → `D:\w\proj2\x.py` for the pair `(r"C:\a\proj", r"D:\w\proj2")`.
  - `test_forward_slash`: `C:/a/proj/x` → `D:/w/proj2/x`.
  - `test_double_backslash`: `C:\\a\\proj\\x` → `D:\\w\\proj2\\x`.
  - `test_git_bash`: `/c/a/proj/x` → `/d/w/proj2/x`.
  - `test_case_insensitive`: `c:\A\PROJ\x` → `D:\w\proj2\x`.
  - `test_boundary_sibling`: `C:\a\proj2\x` and `C:\a\projects` are unchanged.
  - `test_sentence_period`: `see C:\a\proj.` → `see D:\w\proj2.`, while `C:\a\proj.zip` is unchanged.
  - `test_longest_first`: pairs `[(home, newhome), (home+r"\work\proj", dest)]`.
    `home\work\proj\f` → `dest\f`, and `home\other` → `newhome\other`.
  - `test_single_pass`: when `new` of one pair lies under the `old` of another, nothing is mapped twice.
  - `test_first_wins_same_old`: `[(X, A), (X, B)]` maps to `A`.
  - `test_spaces_onedrive`: a OneDrive path with spaces and ` - ` maps correctly.
  - `test_file_level_pair`: the pair `(r"C:\t\s\make_copy.py", r"D:\p\session-files\make_copy.py")` maps that
    file in all forms.
  - `test_identity_dropped`: `bool(PathMap([(r"C:\a", r"c:\A")])) is False`.
  - `test_mid_word_not_mapped`: `xC:\a\proj` and `/mnt/c/a/proj` are unchanged.
- [ ] **Step 2:** Run `pytest tests/test_pathmap.py -q`. Expected: FAIL.
- [ ] **Step 3:** Implement `PathMap` as above.
- [ ] **Step 4:** Run. Expected: PASS.
- [ ] **Step 5:** Commit `"Add PathMap"`.

### Task 3: Record transform, streaming JSONL rewrite and verification

**Files:** Create `scripts/session_transfer/jsonl.py`, `tests/test_jsonl.py`; extend `tests/conftest.py` with
`make_session(env, launch: Path, sid: str, records: list[dict] | None = None) -> Path`. It writes a realistic
transcript and returns its path. Default records:

- user prompt;
- assistant with a `thinking` block (with `signature`), `text` and a `tool_use` `Read{file_path: <launch>\a.py}`;
- user `tool_result` whose content names `<launch>\a.py`;
- `file-history-snapshot` with a `trackedFileBackups` key `<launch>\a.py` and `realParentDir`;
- `session-owner`, `bridge-session`, `api-request-shape`, `custom-title`, `last-prompt`.

All carry `cwd = str(launch)` and `sessionId`.

**Interfaces:**
- Consumes: `PathMap`.
- Produces:
  - `DROP_TYPES: frozenset[str]` and `SKIP_BLOCK_TYPES` (both exactly as in Global Constraints).
  - `is_skipped_block(d: dict) -> bool` returns True when any of these holds:
    - `d["type"]` is a `str` in `SKIP_BLOCK_TYPES`;
    - `d["type"]` is a `str` ending in `_tool_result` and is not `tool_result`;
    - `"encrypted_content"` is in `d`.
  - `class KeyCollisionError(ValueError)`.
  - `transform_value(value, pm: PathMap)`. Recursively rebuilds dicts and lists and maps `str` values and dict
    keys. It leaves untouched any dict for which `is_skipped_block` is true, and any value under the key
    `"signature"`. Real transcripts hold dicts whose `type` is itself a dict (JSON schemas), so check it with
    `isinstance`.
  - `PathMap.needles() -> list[bytes]` (added to Task 2's class): the lower-cased last component of every old
    prefix, as UTF-8 bytes. `rewrite_jsonl` skips parsing a line when its lower-cased bytes contain none of them
    and `new_sid`/`drop_types` can't apply. Dropped records are found by a `"type":"` byte check before
    parsing. This prefilter is what keeps a 1.7 GB transcript fast.
  - `transform_record(obj: dict, pm: PathMap, new_sid: str | None) -> dict`. If `new_sid` is set and `obj` has a
    top-level `"sessionId"`, it is replaced; then `transform_value` runs.
  - `dumps_compact(obj) -> bytes`. Uses `json.dumps(obj, ensure_ascii=False, separators=(",", ":"))`, encoded
    UTF-8; on `UnicodeEncodeError` it uses `ensure_ascii=True`. It adds the trailing `b"\n"`.
  - `@dataclass class RewriteStats: lines_in: int; lines_out: int; changed: int; dropped: int; invalid: int`.
  - `rewrite_jsonl(src: Path, dst: Path, pm: PathMap, *, new_sid: str | None = None, drop_types: frozenset =
    DROP_TYPES) -> RewriteStats`.
    - Streams the file.
    - A line whose transformed object equals the parsed object is written as the original bytes.
    - An unparseable line is written as-is and counted as `invalid`.
    - A final line with no newline that doesn't parse is still copied as-is.
    - Writes to `dst` via `dst.with_suffix(".tmp")`, then `os.replace`.
  - `verify_jsonl(src: Path, dst: Path, pm: PathMap, *, new_sid=None, drop_types=DROP_TYPES) -> list[str]`.
    It returns error strings, and an empty list means pass. Checks (spec 6.4 "Verification after import"):
    - the line count is the source count minus dropped records;
    - the `uuid`/`parentUuid` multisets are equal;
    - every thinking block and `signature` equals the source's;
    - each output line equals `transform_record(source line)`;
    - every `cwd` equals `pm.map_text(source cwd)`. It compares against the expected mapping and does not test
      that the old prefix is absent: a new folder can legitimately sit under an old one, e.g. `C:\claude-code`
      → `C:\claude-code\x`.
  - `rewrite_text_file(src: Path, dst: Path, pm: PathMap) -> bool`. If the file decodes as strict UTF-8, it
    writes `pm.map_text(text)` (keeping a BOM if present) and returns True. Otherwise it copies the bytes and
    returns False.

- [ ] **Step 1: Failing tests:**
  - `test_thinking_untouched`: thinking text that contains the old root is unchanged; `signature` is unchanged.
  - `test_server_blocks_untouched`: these blocks containing the old root are unchanged:
    - `advisor_tool_result` with `encrypted_content`;
    - `server_tool_use`;
    - `web_search_tool_result`;
    - `mcp_tool_result`.
  - `test_tool_use_and_result_mapped`.
  - `test_trackedFileBackups_key_mapped` (and `realParentDir`).
  - `test_key_collision`: a dict holding both `old\a` and `new\a` as keys raises `KeyCollisionError`.
  - `test_non_string_type_key`: `{"type": {"type": "string"}, "path": old}` is walked without error, and `path`
    is mapped.
  - `test_prefilter_skips_unrelated_lines`: a line without any needle isn't parsed (patch `json.loads` to
    count calls) and is still byte-identical.
  - `test_new_sid_top_level_only`: a nested `"sessionId"` inside `message` content is untouched.
  - `test_dropped_types`: none of the `DROP_TYPES` records remain; `stats.dropped == 3` for the default session
    (`session-owner`, `bridge-session`, `api-request-shape`).
  - `test_unchanged_lines_byte_identical`: `custom-title` lines are byte-identical.
  - `test_invalid_line_copied`: a line `{"broken` survives; `stats.invalid == 1`.
  - `test_truncated_final_line` (Review Focus 4): a final line without a newline is copied, not raised.
  - `test_lone_surrogate_line`: a line holding `"\ud800"` in a mapped string round-trips with `\ud800` escaped.
  - `test_verify_passes` and `test_verify_detects_tamper`: flipping one character in an output thinking block
    yields an error.
  - `test_text_file_mapped` and `test_binary_file_copied`.
- [ ] **Step 2:** Run → FAIL. **Step 3:** Implement. **Step 4:** Run → PASS. **Step 5:** Commit
  `"Add record transform and streaming JSONL rewrite"`.

### Task 4: Transcript analysis

**Files:** Create `scripts/session_transfer/transcript.py`, `tests/test_transcript.py`.

**Interfaces:**
- Consumes: `encode_folder_name`, `iter` helpers in `jsonl.py` (none needed beyond json).
- Produces:
  - `@dataclass class SessionLocation: sid: str; transcript: Path; project_dir: Path; session_dir: Path`.
  - `find_sessions(claude_dir: Path, sid: str) -> list[SessionLocation]`: every `projects/*/<sid>.jsonl`.
  - `iter_records(path: Path) -> Iterator[tuple[int, bytes, dict | None]]`: line number, raw bytes, parsed
    object or None.
  - `launch_cwd(path: Path, folder_name: str) -> tuple[str | None, bool]`. Returns the first `cwd` whose
    `encode_folder_name` equals `folder_name`, and True. If none does, it returns the first `cwd` and False; the
    exporter then adds warning `"launch-folder-guessed"` and does not stop. Verified 2026-12-10: 2 of 594 real
    transcripts start with a `cwd` from another folder (for example, one copied from another user's machine). In
    both, a later `cwd` matches.
  - `is_real_user_prompt(obj: dict) -> bool`. True when `type == "user"` and `isMeta`, `isCompactSummary` and
    `isVisibleInTranscriptOnly` are not true. `message.content` must be a non-empty `str`, or a list with at
    least one `text` block and no `tool_result` block.
  - `@dataclass class CutPoint: keep_lines: int; cut_after_uuid: str | None; export_prompt_uuid: str | None;
    export_prompt_id: str | None`.
  - `find_cut(path: Path, mode: str) -> CutPoint`.
    - `mode="last-prompt"` works by **turn**, using `promptId`. Verified 2026-12-10 on this session's transcript:
      - Every `user` record in a turn carries the `promptId` of the prompt that started it. That includes tool
        results, injected skill bodies and `isMeta` reminders.
      - Mid-turn interjections arrive as `queue-operation`/attachment records, not as new `promptId`s.
      - A background task notification starts a new turn with its own `promptId`.
    - The export turn is the last `promptId` seen on a `user` record. `keep_lines` is the line index of the first
      record with that `promptId`, and `export_prompt_uuid` is that record's `uuid`.
    - Fallback, for older transcripts without `promptId`: the last `is_real_user_prompt` record.
    - `mode="end"`: all complete lines.
    - `cut_after_uuid` is the last kept record with a `uuid`.
    - Raises `ValueError("nothing to export")` when `keep_lines == 0`.
  - `write_cut_copy(src: Path, dst: Path, cut: CutPoint) -> int`. It writes lines `< keep_lines`. From the
    dropped tail it re-appends the last `custom-title`, `ai-title`, `agent-name` and `tag` records. It drops kept
    `last-prompt`/`summary` records whose `leafUuid` is not a kept uuid. It returns the number of lines written.
  - `message_uuids(path: Path) -> set[str]`: every `uuid` value.
  - `export_tail_uuids(path: Path, export_prompt_uuid: str, export_prompt_id: str | None) -> set[str]`: the uuids
    from the record with `export_prompt_uuid` up to, but not including, the first later `user` record whose
    `promptId` differs from `export_prompt_id`. Without `promptId`, it stops at the next real user prompt. Empty
    if the record is not found.
  - `session_title(path: Path, session_dir: Path) -> str | None`: the last `custom-title`, else the last
    `ai-title`, else `session_dir/custom-title.json`.
  - `mcp_servers_used(path: Path) -> list[str]`: sorted names `X` from `tool_use` names `mcp__X__...`.
  - `@dataclass class Candidate: path: str; kind: str  # "file"|"dir"|"missing"; size: int; written: bool;
    sources: list[str]`.
  - `external_candidates(path: Path, project_root: Path, claude_dir: Path) -> list[Candidate]` (spec 6.3 step 4).
    - Shell regex for paths: ``[A-Za-z]:\\[^\s"'`|<>*?\r\n]+`` and ``/[a-z]/[^\s"'`|<>*?\r\n]+``. Trailing
      `.,;:)` are trimmed.
    - `written` is True for paths from Write, Edit, MultiEdit and NotebookEdit, and from file-history.
    - Directory sizes are capped at a 20,000-file walk (`size` is then a lower bound, `sources` gets `"capped"`).
    - Excludes `C:\Windows`, `C:\Program Files`, `C:\Program Files (x86)`, `C:\ProgramData` and the Claude dir.
  - `list_sessions(claude_dir: Path, project_root: Path) -> list[dict]`. Each dict has `sid`, `title`,
    `last_activity` (the last `timestamp`) and `size`, newest first.

- [ ] **Step 1: Failing tests:**
  - `test_cut_before_last_prompt`. A transcript has prompt P1 (`promptId` A), an assistant reply, then prompt P2
    (`promptId` B) followed by an assistant `tool_use` with no result. `find_cut(..., "last-prompt")` keeps the P1
    turn, and `export_prompt_uuid == P2.uuid`.
  - `test_cut_turn_with_skill_body_and_tool_results`: the turn B also holds an `isMeta` skill body, tool results
    and a `queue-operation` interjection, all with `promptId` B. The cut is still at P2.
  - `test_cut_fallback_without_promptId`.
  - `test_cut_real_transcript` (marker `realdata`): on a copy of
    `projects\C--claude-code-cc-claude-improvements-importexport\0ec0c3b5-cc1f-4c77-8e23-7255942848ce.jsonl`, the
    cut is the first record of the transcript's last `promptId`, and that record is a `user` record.
  - `test_cut_nothing`: a transcript with only P1 under `last-prompt` raises `ValueError`.
  - `test_write_cut_copy_keeps_title`: a `custom-title` written after the cut is re-appended.
  - `test_write_cut_copy_drops_dangling_last_prompt`.
  - `test_cut_half_written_line` (Review Focus 4): a trailing partial line is excluded under `"end"`.
  - `test_export_tail`: the tail includes the export turn's assistant, `tool_result` and attachment uuids, and
    stops at the first `user` record with a different `promptId`.
  - `test_candidates`:
    - a `Write` to `C:\tmp\out.txt` outside the root gives `written=True`;
    - a `Read` inside the root is excluded;
    - a Bash command `type "D:\data\in.csv"` yields `D:\data\in.csv`;
    - a path under the Claude dir is excluded;
    - a file-history tracked path outside the root is included.
  - `test_mcp_servers_used`, `test_list_sessions_order`, `test_find_sessions_multiple_folders`.
- [ ] **Steps 2–5:** run → FAIL, implement, run → PASS, commit `"Add transcript analysis"`.

### Task 5: Git helpers

**Files:** Create `scripts/session_transfer/gitops.py`, `tests/test_gitops.py`. Tests build real repos with
`git init` in `tmp_path`, using `-c user.name=t -c user.email=t@example.invalid`.

**Interfaces:**
- Produces:
  - `git(*args: str, cwd: Path, check: bool = True) -> subprocess.CompletedProcess[str]`. Always prepends
    `-c core.hooksPath=NUL`. Uses `text=True`, `encoding="utf-8"` and `errors="replace"`. Never raises on a
    missing git; it returns returncode 127 with stderr `"git not found"`.
  - `repo_root(path: Path) -> Path | None`: `rev-parse --show-toplevel`.
  - `memory_root(launch: Path) -> Path`. For a worktree, the parent of `--git-common-dir` (absolute); else the
    toplevel; else `launch`.
  - `@dataclass class RepoInfo: rel: str; kind: str  # "dir"|"link"; head_branch: str | None; origin: str | None;
    root_commits: list[str]; dirty: bool`.
  - `find_repos(root: Path) -> list[RepoInfo]`. Every `.git` (folder or file) at or below `root`, not descending
    into `.git` folders or `node_modules`. `rel` is the repo folder relative to `root` with `/`, or `"."` for the
    root itself.
  - `enclosing_repo(launch: Path) -> dict | None`. When `launch` is inside a repo whose root is above it, returns
    `{root, rel_launch, origin, head_branch, head_commit, unpushed}`. `unpushed` is the count from
    `rev-list --count HEAD --not --remotes`, or `null` when there's no remote.
  - `same_repo(info: RepoInfo | dict, repo_dir: Path) -> bool`: shares any root commit, or the same origin URL
    (compared case-insensitively, trailing `.git` stripped).
  - `fetch_into(repo_dir: Path, source_repo_dir: Path, label: str) -> list[str]`. Runs `fetch --no-tags
    <source> +refs/heads/*:refs/remotes/import-<label>/*` and returns the refs created.
  - `delete_refs(repo_dir: Path, prefix: str) -> int`.

- [ ] **Step 1: Failing tests:** `test_find_repos_root_and_nested`, `test_find_repos_worktree_link` (made with
  `git worktree add` inside the tree), `test_enclosing_repo_subfolder_unpushed`, `test_memory_root_subfolder`,
  `test_memory_root_worktree`, `test_same_repo_by_root_commit`, `test_fetch_into_creates_import_refs`,
  `test_hooks_never_run` (a `pre-commit` hook that writes a marker file is absent after `git commit` via `git()`).
- [ ] **Steps 2–5:** FAIL → implement → PASS → commit `"Add git helpers"`.

### Task 6: Live-session check

**Files:** Create `scripts/session_transfer/liveness.py`, `tests/test_liveness.py`.

**Interfaces:**
- Produces:
  - `process_start_filetime(pid: int) -> int | None`. Uses ctypes `OpenProcess(0x1000)` and `GetProcessTimes`
    to get the creation FILETIME as an int; None if the process is not found.
  - `live_session_ids(claude_dir: Path, start_of=process_start_filetime) -> set[str]`. Reads
    `sessions/*.json`, skipping unreadable files. A session is live when `start_of(pid)` is not None and equals
    `int(procStart)`. If `procStart` is missing, an existing pid counts as live.
  - `is_live(claude_dir: Path, sid: str, start_of=process_start_filetime) -> bool`.
- [ ] **Step 1: Failing tests:** `test_live_matching_start`, `test_dead_pid`, `test_reused_pid_different_start`,
  `test_corrupt_registry_ignored`, `test_real_current_process` (the own pid with its real start → live).
- [ ] **Steps 2–5:** FAIL → implement → PASS → commit `"Add live-session check"`.

### Task 7: Archive writer, manifest and safe reader

**Files:** Create `scripts/session_transfer/archive.py`, `tests/test_archive.py`.

**Interfaces:**
- Produces:
  - `STORED_EXTS: frozenset[str]` (Global Constraints).
  - `@dataclass class FileEntry: path: str; size: int; sha256: str; mtime_ns: int; kind: str`.
  - `class ZipBuilder` (context manager):
    - `__init__(self, zip_path: Path)`: writes to `zip_path.with_suffix(".partial")`.
    - `add_file(self, src: Path, arcname: str, kind: str) -> FileEntry`: streams the file, hashing as it goes,
      reading through `lp()`.
    - `add_bytes(self, data: bytes, arcname: str, kind: str) -> FileEntry`.
    - `finish(self, manifest: dict) -> Path`: sets `manifest["files"]` from the entries, writes `manifest.json`
      last, closes, and renames `.partial` to the final name.
    - `abort(self)`: closes and deletes `.partial`. On an exception, `__exit__` calls `abort()`.
  - `class UnsafeZipError(Exception)`.
  - `read_manifest(zip_path: Path) -> dict`: raises `UnsafeZipError` if the manifest is missing, has the wrong
    format, or a `format_version` above 1.
  - `validate_zip(zip_path: Path, max_total: int = 300 * 1024**3) -> dict`. Returns the manifest or raises
    `UnsafeZipError`, enforcing every rule in spec 6.4 "Inspect".
  - `extract_verified(zip_path: Path, manifest: dict, staging: Path) -> None`. Extracts into `staging` (which
    must not exist yet), checks each file's sha256 and size, and sets mtimes. On any mismatch it raises
    `UnsafeZipError` and removes `staging`.
- [ ] **Step 1: Failing tests:**
  - `test_roundtrip_with_manifest_last`.
  - `test_stored_for_png_deflate_for_py`.
  - `test_unicode_and_space_names`.
  - `test_zip64_large_file`: a 4.1 GB sparse file. This test is marked `slow`, skipped unless `ST_SLOW=1`.
  - `test_abort_leaves_no_partial`.
  - Each of these raises:
    - `test_reject_dotdot`, `test_reject_absolute`, `test_reject_drive`, `test_reject_ads_colon`;
    - `test_reject_reserved_name` (`project/NUL.txt`);
    - `test_reject_symlink_attr`;
    - `test_reject_case_duplicates`;
    - `test_reject_unlisted_entry`, `test_reject_missing_entry`;
    - `test_reject_size_mismatch`;
    - `test_extract_hash_mismatch_cleans_staging`.
  - The malicious zips are built with raw `zipfile.ZipFile.writestr`.
- [ ] **Steps 2–5:** FAIL → implement → PASS → commit `"Add archive writer and safe reader"`.

### Task 8: Export

**Files:** Create `scripts/session_transfer/exporter.py`, `tests/test_exporter.py`.

**Interfaces:**
- Consumes: Tasks 1–7.
- Produces:
  - `@dataclass class ExportOptions: session_id: str; out: Path | None = None; include_external: list[Path] =
    field(default_factory=list); session_only: bool = False; no_node_modules: bool = False; no_git: bool =
    False; skip_unreadable: bool = False; cut: str = "auto"`. `"auto"` means `"last-prompt"` when `session_id`
    equals `os.environ.get("CLAUDE_CODE_SESSION_ID")`, else `"end"`.
  - `export_dry_run(env: Env, opts: ExportOptions) -> dict` with keys:
    - `session` (`sid`, `title`, `transcript`, `launch_folder`, `memory_folder`);
    - `project`: `{included: bool, reason, files, bytes, git_bytes, node_modules_bytes, venvs: [rel],
      reparse_points: [rel], unreadable: [rel]}`;
    - `repos` (RepoInfo dicts), `enclosing_repo`, `candidates` (Candidate dicts), `warnings: [str]`;
    - `suggested_name`: `claude-session-<project>-<title or sid8>-<yyyymmdd-HHMM>.zip`, slugified, max 120 chars.
  - `run_export(env: Env, opts: ExportOptions) -> dict` with keys `zip`, `bytes`, `files`, `warnings`,
    `relocations`, `excluded`, `cut_after_uuid`, `export_note`.
  - `class ExportError(Exception)` with a `details` attribute (a list).
  - `WARN_BYTES = 4 * 1024**3`. A zip larger than this adds warning `"over-4gb"`.
  - Behaviour (spec 6.3):
    - The home folder or a drive root forces session-only with warning `"home-or-drive-root"`.
    - An enclosing repo with unpushed commits gives warning `"enclosing-repo-unpushed:<n>"`.
    - Unreadable files without `skip_unreadable` raise `ExportError("unreadable files", list)`, and no `.zip` or
      `.partial` remains (Review Focus 2).
    - The output zip is excluded from the walk.
    - When the zip exists, `-2`, `-3` is appended (Review Focus 5).
    - Relocations put each `include_external` item at `session-files/<name>` (`-2` on a clash, or
      `session-files-2` if the project already has `session-files`). Directories are walked like the project.
    - The export note is written to `<claude>/session-transfer/exports/<sid>-<yyyymmddHHMMSS>.json` as
      `{sid, cut_after_uuid, export_prompt_uuid, exported_at, zip_name}`. It's written only when the cut mode was
      `last-prompt`.
    - The manifest holds every field in spec 6.3 step 7.
- [ ] **Step 1: Failing tests** (using `machine("a")`, `make_session`, a launch folder in `tmp_path`):
  - `test_dry_run_counts`;
  - `test_export_contains_layout`: the entries match spec 6.3's zip layout;
  - `test_venv_excluded_node_modules_included`;
  - `test_no_node_modules_option`;
  - `test_git_included`;
  - `test_home_root_forces_session_only`;
  - `test_enclosing_repo_warning`;
  - `test_external_file_and_dir_relocated`;
  - `test_session_files_name_clash`;
  - `test_locked_file_stops_export`: lock a file by opening it with `msvcrt.locking` or an exclusive share mode
    via `ctypes CreateFileW` with share 0. No zip remains.
  - `test_skip_unreadable_proceeds`;
  - `test_cut_mode_auto_uses_env`: monkeypatch `CLAUDE_CODE_SESSION_ID`;
  - `test_export_note_written`;
  - `test_second_export_new_name`;
  - `test_size_warning`: monkeypatch `WARN_BYTES = 10`, and the result has `"over-4gb"`;
  - `test_onedrive_style_launch_folder` (spaces, ` - `, apostrophe);
  - `test_memory_from_repo_root`: the launch folder is a subfolder of a repo, and memory is taken from the repo
    root's folder.
- [ ] **Steps 2–5:** FAIL → implement → PASS → commit `"Add export"`.

### Task 9: Import plan

**Files:** Create `scripts/session_transfer/planner.py`, `tests/test_planner.py`.

**Interfaces:**
- Consumes: Tasks 1–8.
- Produces:
  - `session_status(existing: set[str] | None, incoming: set[str], tail: set[str]) -> str`. The values are the
    spec 6.4 statuses (`new`, `identical`, `incoming_extends`, `existing_extends`, `diverged`). `existing` is
    None when the session is absent. `tail` is removed from `existing` before comparing.
  - `@dataclass class ImportPlan`:
    - `manifest: dict; dest: Path; staging: Path; label: str`;
    - `status: str; existing: list[SessionLocation]; live: bool`;
    - `sid: str; new_sid: str | None; target_project_dir: Path; memory_dir: Path`;
    - `pathmap_pairs: list[tuple[str, str]]`;
    - `project_actions: list[dict]`, each `{rel, action: "write"|"skip"|"incoming", target}`;
    - `git_actions: list[dict]`, each `{rel, action: "install"|"fetch"|"skip-different"|"skip-link"}`;
    - `memory_actions: list[dict]`;
    - `warnings: list[str]`.
  - `build_plan(env: Env, zip_path: Path, dest: Path, *, session_mode: str = "auto", label: str | None = None)
    -> ImportPlan`. It validates the zip and computes everything **without extracting**:
    - project-file actions compare manifest sha256 values with hashes of the destination files;
    - incoming message uuids are read by streaming the transcript entry straight from the zip;
    - repo identity comes from the manifest's `git` data.

    It writes nothing. `staging` is only the path `run_import` will use.
  - `ImportPlan.hooks: list[str]`: the hook files (`<repo rel>/.git/hooks/*`, not ending in `.sample`) that a
    restored `.git` will bring. They are shown in the plan so the user knows they'll run for git commands later.
    - The export tail comes from export notes in `env.claude_dir/session-transfer/exports/` with a matching `sid`,
      using the newest note.
    - `new_sid` is set when the mode resolves to `copy`.
    - The path map pairs are built in spec 6.4 order. The new memory root is
      `gitops.memory_root(dest)`, computed after a hypothetical install. If the zip will install a root
      `.git` at `dest`, the memory root is `dest`.
  - `plan_to_dict(plan: ImportPlan) -> dict` (for the CLI).
- [ ] **Step 1: Failing tests:**
  - `test_status_table`: every row of the spec table, plus the tail case.
  - `test_plan_new_into_empty_dest`.
  - `test_plan_conflicts_marked_incoming`.
  - `test_plan_identical_files_skipped`.
  - `test_plan_git_install_fetch_skip`: an empty dest, a clone of the same repo, a different repo, a nested repo,
    and a `.git` link file.
  - `test_plan_existing_other_folder_reported`.
  - `test_plan_live_flag`.
  - `test_plan_pairs_order_and_relocations`.
  - `test_plan_memory_root_dest_inside_repo`.
  - `test_plan_writes_nothing`: snapshot both machine trees and the staging root before and after; they are
    identical.
  - `test_plan_lists_restored_hooks`.
- [ ] **Steps 2–5:** FAIL → implement → PASS → commit `"Add import planning"`.

### Task 10: Import execution, log and verification

**Files:** Create `scripts/session_transfer/importer.py`, `tests/test_importer.py`.

**Interfaces:**
- Consumes: `build_plan`, `rewrite_jsonl`, `verify_jsonl`, `rewrite_text_file`, `gitops`, `is_live`.
- Produces:
  - `class ImportFailed(Exception)` with a `details` attribute.
  - `run_import(env: Env, zip_path: Path, dest: Path, *, session_mode: str = "auto", move_existing: bool = False,
    label: str | None = None) -> dict`. Keys:
    - `import_id`, `status`, `sid`, `resume_command` (`cd "<dest>"; claude --resume <sid>`);
    - `incoming_files: [rel]`, `memory_incoming: [rel]`, `git: [...]`;
    - `mcp_servers_used`, `venvs`;
    - `verification: {ok: bool, errors: [str]}`;
    - `log`.
  - Import log at `env.claude_dir/session-transfer/imports/<import_id>/log.json`:
    `{import_id, zip, dest, sid, new_sid, entries: [{op: "create"|"backup"|"git-refs"|"history-append",
    path, sha256?, backup?, repo?, prefix?}]}`. Backups go in `.../<import_id>/backups/<n>-<name>`.
  - **Write-ahead log.** Each entry is appended to `log.json` (rewritten atomically) *before* its action runs. A
    `create` entry is written with `sha256: null` first and its hash filled in after. `undo` treats a `create`
    whose file is missing as already undone, and one with a null hash as created by this import (deleted only if
    the file's hash equals the manifest's).
  - The destination is `canonical_path(dest)` (Task 1), created first if missing. That exact string is used for
    `cwd`, the folder name and the resume command.
  - Behaviour, in spec 6.4 "Install order":
    1. Refuse `replace` while `is_live` (raise before writing anything).
    2. Install project files, then git, then Claude side data, then memory. History lines are appended last.
    3. The transcript is written last, via temp file and `os.replace`.
    4. `replace` and `move_existing` move the old transcript and session dir into backups.
    5. Verification runs over every installed transcript (main and subagents) with `verify_jsonl`, and checks
       every written project file's hash. It sets `verification.ok`.
    6. Staging is removed at the end unless `ST_KEEP_STAGING=1`.
    7. `identical` with no project changes returns `status: "identical"` and creates nothing (Review Focus 5).
- [ ] **Step 1: Failing tests** (two machines: `a` exports, `b` imports):
  - `test_import_new_session_resumable_layout`: the transcript sits at `projects/<encode(dest)>/<sid>.jsonl`;
    every `cwd` equals `str(dest)`; file-history, todos, tasks, plans and history lines are present.
  - `test_import_rewrites_home_and_relocations`.
  - `test_import_drops_machine_records`.
  - `test_import_conflicts_write_incoming`.
  - `test_import_mtime_restored`.
  - `test_import_git_install_then_status_clean`.
  - `test_import_git_fetch_into_clone`.
  - `test_round_trip_incoming_extends`:
    1. A exports with `cut=last-prompt`, then A's transcript gets an export-turn tail.
    2. B imports, and B's transcript gains a new turn.
    3. B exports.
    4. A imports: status is `incoming_extends`, A's old copy is in backups, and the transcript equals B's mapped
       back.
  - `test_round_trip_diverged_copy`: A adds a real prompt after exporting. The status is `diverged`, and `copy`
    installs a new sid with the session dir, file-history and todos renamed.
  - `test_replace_refused_when_live` (Review Focus 3).
  - `test_import_here_new_while_live_ok` (Review Focus 3): the running sid is a different session.
  - `test_reimport_identical_noop` (Review Focus 5).
  - `test_move_existing_from_other_folder`.
  - `test_memory_merge_index_and_incoming`.
  - `test_long_node_modules_path`: an entry path over 300 characters installs.
  - `test_verification_reports_ok`.
  - `test_failure_midway_then_undo`: monkeypatch the project-file writer to raise after the third file. The
    import raises `ImportFailed` with `import_id` in `details`. `undo_import` (Task 11) then leaves both machine
    trees identical to their pre-import snapshot. Task 11 adds this test to `tests/test_undo.py` once `undo`
    exists; Task 10 only asserts the raise and that the log lists exactly the files present.
  - `test_dest_casing_canonical`: `dest` passed in lower case for an existing `MixedCase` folder gives `cwd` and
    a folder name in `MixedCase`.
- [ ] **Steps 2–5:** FAIL → implement → PASS → commit `"Add import execution"`.

### Task 11: apply-incoming and undo

**Files:** Create `scripts/session_transfer/undo.py`, `tests/test_undo.py`.

**Interfaces:**
- Consumes: the import log format (Task 10).
- Produces:
  - `apply_incoming(env: Env, import_id: str, files: list[str] | None = None) -> dict`. For each `.incoming`
    project file in the log (or the listed subset), it backs up the original, then moves the incoming copy into
    place, appending `backup` and `create` entries to the log. Returns `{applied: [rel], missing: [rel]}`.
  - `undo_import(env: Env, import_id: str) -> dict`. It walks the log in reverse:
    - `create`: delete the file if its sha256 still matches, else keep it and report it as `changed`;
    - `backup`: restore it;
    - `git-refs`: `delete_refs`.
    - `history-append` lines are left (reported as such).
    - It then marks the log `undone: true`.
    - Returns `{removed, restored, changed, refs_deleted}`. A second undo is a no-op error.
- [ ] **Step 1: Failing tests:** `test_apply_incoming_all`, `test_apply_incoming_subset`,
  `test_undo_restores_replaced_session`, `test_undo_keeps_changed_files`, `test_undo_twice_errors`,
  `test_undo_after_apply_incoming`.
- [ ] **Steps 2–5:** FAIL → implement → PASS → commit `"Add apply-incoming and undo"`.

### Task 12: Zip discovery and CLI

**Files:** Create `scripts/session_transfer/findzips.py`, `scripts/session_transfer/cli.py`, `scripts/st.py`,
`tests/test_cli.py`.

**Interfaces:**
- Produces:
  - `removable_roots() -> list[Path]` (ctypes `GetLogicalDrives`, `GetDriveTypeW == 2`).
  - `find_zips(env: Env, roots: list[Path] | None = None) -> list[dict]`. Defaults to removable roots plus
    `home/Downloads` and `home/Desktop`. It searches each root and one level down. A hit must be a `*.zip` whose
    `read_manifest` succeeds. Each result is `{path, bytes, modified, sid, title, project, exporter, created_at}`,
    newest first.
  - `cli.main(argv: list[str] | None = None) -> int`. Its subcommands and flags are exactly those in spec 6.2.
    Common flags are `--claude-dir`, `--home` and `--staging-root`, which override `default_env()`. Each command
    prints `json.dumps({"ok": True, ...result})`. Any exception prints `{"ok": false, "error": "<Type>: <msg>",
    "details": ...}` and returns 1.
  - `scripts/st.py`: puts its own folder on `sys.path[0]` and calls `sys.exit(cli.main())`. Running `python -I
    st.py --version` prints `{"ok": true, "version": "1.0.0"}`.
- [ ] **Step 1: Failing tests:** `test_cli_version`; `test_cli_export_import_subprocess` runs `python -I
  scripts/st.py` via `subprocess` for `export` → `inspect` → `plan` → `import` → `undo` across two machines and
  parses each stdout as one JSON object; `test_cli_error_json`; `test_find_zips_in_roots`.
- [ ] **Steps 2–5:** FAIL → implement → PASS → commit `"Add CLI and zip discovery"`.

### Task 13: Skills, plugin manifests, preflight and docs

**Files:** Create `.claude-plugin/plugin.json`, `.claude-plugin/marketplace.json`,
`skills/session-export/SKILL.md`, `skills/session-import/SKILL.md`, `scripts/find-python.ps1`, `README.md`,
`docs/user-guide.md`, `tests/test_plugin_files.py`.

**Interfaces:**
- `plugin.json`: `{"name": "session-transfer", "version": "1.0.0", "description": ..., "author": {"name": "Mike
  Hollier"}}`.
- `marketplace.json`: `{"name": "session-transfer", "owner": {"name": "Mike Hollier"}, "plugins": [{"name":
  "session-transfer", "source": "./", "description": ...}]}`.
- `find-python.ps1` prints one JSON line:
  - `{"found": true, "path": "...", "version": "3.x.y"}`, or `{"found": false, "reason": "..."}`.
  - It tries `py -3`, then `python`, rejects the `WindowsApps` stub and anything below 3.12, and works on Windows
    PowerShell 5.1 and pwsh 7.
- Each SKILL.md:
  - Frontmatter `name` plus a trigger-rich `description`: export triggers "export/hand off/share/give this
    session to a coworker"; import triggers "import a session zip / restore a session from a coworker".
  - Body:
    - `SKILL_DIR` (the base directory shown when the skill loads) and the engine path
      `SKILL_DIR\..\..\scripts\st.py`;
    - the preflight;
    - the conversation flow from spec 6.5, step by step, with the exact CLI calls and how to read their JSON;
    - "ask the export in its own message";
    - **"Here" is the session's primary working directory** from its environment section, not `$PWD` of the
      tool shell, which drifts after `Set-Location`. The import skill passes it to `plan`/`import` as `--dest`.
    - the session-critical files step: how Claude judges candidates against the conversation, adds files it
      knows matter, and shows the list with sizes for the user to confirm;
    - AskUserQuestion for every choice;
    - the final resume command, and the offer to open it with `Start-Process powershell -ArgumentList
      '-NoExit','-Command','Set-Location -LiteralPath ''<dest>''; claude --resume <sid>'`.
- [ ] **Step 1: Failing tests** in `tests/test_plugin_files.py`:
  - both JSON manifests parse and their names match;
  - both SKILL.md files have frontmatter with `name` and `description`;
  - every `st.py` subcommand named in a SKILL.md exists in `cli.main`'s parser;
  - `find-python.ps1` run with `powershell -NoProfile -File` and `pwsh -NoProfile -File` returns `found: true`
    on this machine.
- [ ] **Step 2:** FAIL. **Step 3:** Write the files. README covers install (marketplace and folder), usage and
  limits. The user guide is a plain walkthrough of the export and import flow for coworkers. **Step 4:** PASS.
  **Step 5:** Commit `"Add skills, plugin manifests and docs"`.

### Task 14: Real-data harness and large-transcript test

**Files:** Create `tests/test_realdata.py`, `tests/test_large.py`.

- `test_realdata.py` (marker `realdata`; skipped unless `ST_REAL_SESSIONS=1`):
  - **Pick.** Selects up to 8 real sessions from `%USERPROFILE%\.claude\projects`, reading only:
    - the smallest with `thinking` and `tool_use`;
    - one with `subagents`;
    - one with `file-history-delta`;
    - one with `isCompactSummary`;
    - one over 50 MB if any;
    - one whose folder name has OneDrive or spaces;
    - the newest two.
  - **Copy.** Copies each session's Claude data into `machine("a")`, keeping folder names. A's `home` string is
    the real home, but every write goes to `tmp`.
  - **Export.** Runs `run_export(session_only=True)` (real launch folders aren't zipped).
  - **Import.** Runs `run_import` into `machine("b")` at `tmp/b/work/<name>`.
  - **Asserts:**
    - `verification.ok`;
    - every installed transcript string outside skipped blocks equals `PathMap(plan pairs).map_text(source
      string)`. Absence of old prefixes isn't checked: B's `tmp_path` sits under A's real home, so a new path can
      legitimately start with an old prefix;
    - for B's paths outside `tmp`, an independent re-scan with a fresh regex finds no remaining old launch
      folder or old home (any form) that isn't inside a skipped block, apart from strings under the new paths;
    - thinking/signature counts are equal to the source's.
- `test_large.py` (marker `slow`, `ST_SLOW=1`): a synthetic 2 GB transcript is rewritten with peak RSS under
  300 MB, measured with `ctypes GetProcessMemoryInfo`. The synthetic transcript is 90% lines without any needle.
  The rewrite must finish in under 120 seconds on this machine.
- [ ] **Step 1:** Write both tests. **Step 2:** Run `ST_REAL_SESSIONS=1 pytest -m realdata -q` and
  `ST_SLOW=1 pytest -m slow -q`. Expected: PASS. Fix the engine for any failure (with a unit test reproducing it
  in the owning module's test file). **Step 3:** Commit `"Add real-data and large-transcript tests"`.

### Task 15: End to end with the real Claude CLI

**Files:** Create `tests/e2e/run_e2e.py` (opt-in; run manually: `py -3.14 -I tests/e2e/run_e2e.py`).

Steps the script performs, each asserting and printing PASS/FAIL. All folders live under
`%LOCALAPPDATA%\Temp\st-e2e-<stamp>\`, and their `projects\` entries are removed at the end, even on failure:

1. Create `projA` and `outside\notes.txt` (content `"e2e-marker-<stamp>"`). Run `claude -p` in `projA`:
   *"Read the file <outside\notes.txt>, then create hello.py in the current folder that prints the marker you
   read. Reply DONE."* Its sid is found by scanning `projects/<encode(projA)>/`. Child env: drop
   `CLAUDECODE`, `CLAUDE_CODE_SESSION_ID` and `CLAUDE_CODE_BRIDGE_SESSION_ID`.
2. Export with `cut=end` and `--include-external outside`.
3. Move the original transcript out of the way (to the e2e folder), so the import sees status `new`.
4. Import into `projB`.
5. Run `claude -p --resume <sid> --max-turns 2` in `projB`: *"Without tools: what marker did the outside file
   contain, what is your working directory, and where is that outside file now?"* Assert the reply has the
   marker, `projB` and `projB\session-files\outside\notes.txt`.
6. Round trip:
   1. Run one more `claude -p --resume` turn in `projB`.
   2. Export from `projB` with `cut=end`.
   3. Restore the original transcript to `projA`.
   4. Import the new zip with `dest=projA`.
   5. Assert status `incoming_extends`.
   6. Resume in `projA`, and assert the reply mentions the projB turn and `projA` as the working directory.
7. Import the first zip into `projC` with `--session-mode copy`. Resume the new sid and assert it recalls the
   marker.
8. Clean up: remove the `projects\` entries for `projA`, `projB` and `projC`, any `session-env\<sid>`, the import
   logs created, and the e2e folder.

- [ ] **Step 1:** Write the script. **Step 2:** Run it. Expected: all PASS. **Step 3:** Commit
  `"Add real-CLI end-to-end test"`. Record its output in `docs/e2e-results.md`.

### Task 16: Independent review and release

- [ ] **Step 1:** Run the full suite on 3.12 and 3.14, including `realdata`, `slow` and the e2e script. All
  must pass.
- [ ] **Step 2:** Dispatch a Fable agent (`Agent` with `model: "fable"`). It reviews the spec, plan, code and
  tests for correctness, data-safety and Windows edge cases, and returns ranked findings. Subagents never push.
- [ ] **Step 3:** Fix every confirmed finding with a test first. Re-run everything.
- [ ] **Step 4:** Push to `mhollier117/claude-session-transfer` (created 2026-12-10, private, workflow token
  read-only). Update `.claude-project` and `plan.md`. Push at each milestone before this one too: after Tasks 7,
  10, 13 and 15.
- [ ] **Step 5:** Install the plugin locally from the folder (`/plugin marketplace add <repo folder>`). Run
  `/session-transfer:session-export` on a throwaway session and `/session-transfer:session-import` into a temp
  folder.
