# Session Transfer: design

Date: 2026-12-09. Status: draft for approval.

## 1. Intent

Hand a Claude Code session to a coworker, and get it back later, by passing one zip file on a USB stick.
The coworker resumes the conversation on their own Windows machine with everything the session needs:
the conversation, its side files, the project's memory, and the project folder itself.
The tool is for internal use at Bastionpoint, so nothing is redacted.

Two commands, run inside Claude Code:

- **Export** packs the current session (or one named) and its project folder into a zip.
- **Import** asks where the zip is and where to restore it: the folder the importing Claude session runs in, or
  another folder. It fixes every path for the new machine and user, and ends with the exact command that resumes it.

## 2. Goals, non-goals, anti-goals

Goals

- One zip holds the session and the whole project folder, including secrets, `.git` and `node_modules`.
- After import, `claude --resume <id>` in the destination folder loads the full conversation and continues it.
- Every path in the session that pointed at the old project folder or the old user's home now points at the new ones.
- A round trip works: A exports, B imports and continues, B exports, A imports the longer version.
- Import never overwrites anything silently. Everything it replaces is backed up, and every import is logged and can
  be undone.
- Correctness is proven by tests on copies of real sessions and by real `claude --resume` runs.

Non-goals

- macOS or Linux. Windows only.
- Merging two conversations that diverged. They stay two sessions.
- Moving the user's global setup: global `CLAUDE.md`, rules, skills, plugins, MCP servers, `settings.json`,
  `~/.claude.json`. The manifest lists the MCP servers the session used, so the importer knows what they lack.
- Redacting secrets or scanning for them (user decision: internal use, secrets included).
- Rewriting the contents of project files.

Anti-goals (would make it a failure even if it "works")

- A session that no longer resumes, or resumes with a damaged history.
- Editing Claude's signed reasoning blocks. The API rejects altered ones.
- Overwriting a coworker's project files, memory or session without a backup.
- Corrupting a git repository by overlaying one `.git` onto another.
- Writing to `~/.claude.json`. Claude Code rewrites it constantly, so this would race.

## 3. Constraints and verified facts

Verified on this machine (Claude Code 2.1.332) during design:

1. **Session folder name.** `projects/<name>`, where `name` is the absolute launch path with every character
   outside `[A-Za-z0-9]` replaced by `-`. When that is longer than 200 characters, it becomes the first 200
   characters, then `-`, then `Math.abs(h).toString(36)`, where `h` is the Java-style 32-bit string hash of the
   original path (`h = (h<<5) - h + charCode | 0` over UTF-16 code units). This is read from the binary.
2. **Transcript records** are one JSON object per line. They carry `sessionId` and `cwd` (absolute path), plus
   `uuid`/`parentUuid` chains. Assistant content can include `thinking`/`redacted_thinking` blocks with a
   `signature`.
3. **Resuming as another user works.** A copy of a real session was resumed with `claude -p --resume`. The copy
   had a new session ID, `cwd` rewritten to a new folder, a different account ID in `session-owner` and
   `bridge-session` removed. It loaded the full history, and the environment section showed the new folder.
4. **Recorded system prompt.** Since `--system-prompt-snapshot on` became the default, `api-request-shape`
   records store Claude Code's built-in prompt and tool list. They do not store CLAUDE.md, the email or the
   working directory. Resume reuses them. Removing all `api-request`, `api-request-shape` and `api-request-blob`
   records still resumes, and Claude Code records fresh ones for the new user.
5. **`session-owner`.** Claude Code handles sessions restored with no owner by assigning the current account.
   It writes a new `session-owner` on resume or fork.
6. **Forking keeps message IDs.** `--fork-session` copies every message `uuid` unchanged and changes only
   `sessionId`. So a copy that has only a new session ID is a state Claude Code itself produces.
7. **`/rewind` backups.** `file-history/<sid>/<name>@v<n>` holds file contents. The backup name is
   `sha256(absolute path)[:16]`. `/rewind` reads `backupFileName` from the `file-history-snapshot` and
   `file-history-delta` records, looked up by tracked path. So moving needs the path keys (`trackedFileBackups`
   keys, `trackingPath`, `realParentDir`) rewritten. Backup files are not renamed.
8. **The current session ID** is in the environment of tool shells as `CLAUDE_CODE_SESSION_ID`.
9. **Live sessions** are registered in `~/.claude/sessions/<pid>.json` (`pid`, `sessionId`, `cwd`).
10. **Per-session data locations**:
    - `projects/<name>/<sid>.jsonl`, the transcript.
    - `projects/<name>/<sid>/`: `subagents/*.jsonl` + `*.meta.json`, `tool-results/*.txt`, `custom-title.json`.
    - `projects/<name>/memory/`, the project memory, shared by all sessions in that folder.
    - `file-history/<sid>/`.
    - `todos/<sid>-agent-*.json`.
    - `tasks/<sid>/`.
    - `plans/*.md`, plan files named in the transcript.
    - `history.jsonl` lines whose `sessionId` is the session (prompt history; `project` field holds the path).
    - `paste-cache/` entries those lines reference.
    - Machine-local, never moved: `session-env/`, `shell-snapshots/`, `sessions/`, `.credentials.json`.
11. Transcripts can exceed 1.5 GB. Everything streams.
12. Git for Windows is present wherever Claude Code runs on Windows, since Claude Code requires it.
13. The removal guard on this machine blocks deleting top-level `C:\` folders. Tests use temp folders below the
    user profile.

## 4. Approaches considered

- **A. Python engine (stdlib only) + two thin skills, packaged as a plugin. Chosen by the user.**
  Reuses the proven ideas from `reorg` (encoding, streaming rewrite, verification). Python checks every
  transcript line properly. Cost: Python must be installed. The skill offers a one-command install if missing.
- B. PowerShell only. Nothing to install, but all logic rewritten from scratch, weak JSON tooling on PowerShell
  5.1, encoding traps, and no proper per-line check afterwards.
- C. PowerShell wrapper compiling a C# engine at run time. Nothing to install and fast, but the most code on old
  tooling. Not worth it.

## 5. Decisions made with the user

- Whole project folder goes in the zip, secrets included.
- `.git` included.
  - Destination has no repo: restore it exactly.
  - Destination has a clone of the same repo: bring branches in through git as `import-<label>/<branch>`,
    never touching its internals.
  - Destination has a different repo: skip `.git` and warn.
- `node_modules` included. Export shows its size so it can be left out.
- `.venv` (any folder holding `pyvenv.cfg`) excluded: it stores absolute paths and breaks when moved. Import says
  how to recreate it.
- Project-file conflicts: never overwrite. A differing incoming file is written beside the original and listed.
- Transfer is by USB, so export warns when the zip passes 4 GB (the FAT32 file limit).
- Windows only. Python engine.
- Distributed as a plugin in a private GitHub repo under the personal account (mhollier117). It can also be
  installed from a folder on the USB stick.

## 6. Design

### 6.1 Packaging

A Claude Code plugin named `session-transfer`. The repo is also its own marketplace.

```
.claude-plugin/plugin.json
.claude-plugin/marketplace.json
skills/session-export/SKILL.md
skills/session-import/SKILL.md
scripts/session_transfer/        Python package (the engine)
scripts/st.py                    entry point: python -I st.py <command> ...
tests/                           pytest
docs/                            this design, plan, user guide
```

Install:

- `/plugin marketplace add mhollier117/claude-session-transfer`, then `/plugin install session-transfer`.
- Or, from a copied folder, `/plugin marketplace add <folder>`.

The engine runs with `python -I` (isolated) from the plugin folder. It never runs from inside an extracted zip.

**Python preflight (in both skills).**

- Try `py -3 --version`, then `python --version`.
- Ignore the Microsoft Store stub (`...\WindowsApps\python.exe`, exit code 9009). Require 3.10 or newer.
- If missing, ask, then run `winget install -e --id Python.Python.3.13`.

### 6.2 Engine commands

Every command prints one JSON object to stdout, for the skill to read, and exits non-zero on failure with a
JSON `error`. `--claude-dir` and `--home` overrides exist for tests. Defaults: `CLAUDE_CONFIG_DIR` or
`%USERPROFILE%\.claude`, and `%USERPROFILE%`.

| Command | Purpose |
|---|---|
| `sessions --project <dir>` | List sessions for a folder: id, title, last activity, size. For picking a session other than the current one. |
| `export --session <sid> --out <zip> [--no-node-modules] [--no-git] [--dry-run]` | Dry run: sizes and warnings. Otherwise writes the zip and verifies it. |
| `find` | List candidate zips: removable drives (root and one level down), Downloads, Desktop. Only zips with a valid manifest. |
| `inspect --zip <zip>` | Validate the zip (safety rules below) and summarise it. |
| `plan --zip <zip> --dest <dir>` | Dry run of an import: every action it would take, conflicts, session-ID status, git action. |
| `import --zip <zip> --dest <dir> --session-mode <auto\|replace\|copy\|skip> [--label <name>]` | Perform the import. Writes a log and backups, then verifies. |
| `apply-incoming --import <id> [--files ...]` | Replace originals with the incoming copies written beside them, after backing the originals up. |
| `undo --import <id>` | Reverse an import from its log. |

### 6.3 Export

1. **Resolve the session.**
   - Default: `CLAUDE_CODE_SESSION_ID`. The skill can pass another id from `sessions`.
   - Find `projects/*/<sid>.jsonl`.
   - The project root is the `cwd` of the first transcript record that has one. Check that its encoded name (rule
     3.1) equals the folder name. If it doesn't, stop and report.
2. **Snapshot the transcript.** It is still being appended when exporting the running session. Copy bytes up to
   the last complete line (ending in `\n`) into a temp file, and export that copy.
3. **Collect Claude data** (3.10): transcript, session folder, project memory, `file-history/<sid>`,
   `todos/<sid>-*`, `tasks/<sid>`, plan files whose paths appear in the transcript, matching `history.jsonl`
   lines, and the paste-cache entries they reference.
4. **Collect the project folder.**
   - Walk the project root without following junctions or symlinks; reparse points are listed as skipped.
   - Exclude any folder containing `pyvenv.cfg`, the output zip itself, and the folders the options turn off.
   - Unreadable or locked files are listed. Export stops if any exist, unless the skill re-runs with
     `--skip-unreadable` after the user agrees.
   - Use `\\?\` paths so `node_modules` paths past 260 characters work.
5. **Write the zip.**
   - Format: zip64, DEFLATE level 6. Already-compressed types (`.zip .gz .7z .png .jpg .jpeg .gif .webp .mp4
     .pdf .docx .xlsx .pptx .whl .jar`) are STORED.
   - Every file is streamed and hashed (sha256) as it's written.
   - Entry names use `/` and are UTF-8 (the zip's UTF-8 flag is set).
6. **Write the manifest** as the last entry (`manifest.json`):
   - `format: "claude-session-transfer"`, `format_version: 1`, `tool_version`, `created_at`.
   - `exporter`: Windows username, computer name, home, Claude dir.
   - `source`: project root, encoded folder, session id, title, Claude Code version from the transcript.
   - `options`.
   - `files[]`: `path`, `size`, `sha256`, `mtime_ns`, `kind` (`claude` or `project`), and for `.git`, `git: true`.
   - `excluded[]` with reasons, plus `external_paths` (paths outside the project root the session touched; info only).
   - `mcp_servers_used` (from `mcp__<server>__` tool names) and `git` (HEAD branch, origin URL, root commit,
     whether the tree had uncommitted changes).
7. **Verify** by reopening the zip: every manifest entry is present with matching size and CRC.
   - Report the zip path, its size and the 4 GB warning.
   - Report what was excluded and the external paths.

Zip layout:

```
manifest.json
claude/transcript/<sid>.jsonl
claude/session/<sid>/...            subagents, tool-results, custom-title.json
claude/memory/...
claude/file-history/<sid>/...
claude/todos/<file>
claude/tasks/<sid>/...
claude/plans/<file>.md
claude/history.jsonl                only this session's lines
claude/paste-cache/<file>
project/...                         relative to the project root, .git included
```

### 6.4 Import

**Inspect (zip safety).** The zip is untrusted. Before anything is written:

- Reject entries that are absolute, contain `..`, a drive letter, `:` (alternate streams), a reserved device name
  (`CON`, `NUL`, `COM1`...), or a symlink attribute.
- Reject duplicate names when compared case-insensitively.
- Every entry must be in the manifest, and the manifest must not list a missing entry.
- Uncompressed sizes must match the manifest, and total size must stay under a sanity limit (300 GB).
- On extraction each file's sha256 must match, or the import stops before installing anything.
- Extraction goes to a fresh staging folder (`%LOCALAPPDATA%\claude-session-transfer\staging\<id>`), never into
  the destination. Nothing from the zip is executed.

**Destination.**

- "Here" is the cwd of the Claude session running the import skill (the skill passes it explicitly).
- "Elsewhere" is a path the user gives; it is created if missing.
- New root = destination.
- New home = `%USERPROFILE%`, and the new Claude dir as resolved above.

**Path map.** An ordered list of prefix pairs. Longest old prefix wins, applied in one pass so nothing is mapped
twice:

1. `<old claude>\projects\<old name>\<old sid>` → `<new claude>\projects\<new name>\<new sid>` (only when the
   session ID changes)
2. `<old claude>\projects\<old name>` → `<new claude>\projects\<new name>`
3. `<old claude>` → `<new claude>`
4. `<old project root>` → `<new project root>`
5. `<old home>` → `<new home>`

Pairs whose old and new are equal are dropped. Each Windows prefix is matched in four forms, and the replacement
keeps the form it found:

- backslash (`C:\a\b`)
- doubled backslash, found inside JSON text held in a string (`C:\\a\\b`)
- forward slash (`C:/a/b`)
- Git Bash (`/c/a/b`)

Matching ignores case. A match must sit on a path boundary:

- Before it: not a letter, digit, `_`, `.`, `-` or `/`.
- After it: the end, the same separator, or a character that can't continue a file name. A `.` counts as a
  boundary only when no name character follows it, so `importexport.` at the end of a sentence maps but
  `importexport.zip` doesn't.

**What is rewritten.** The JSON walk visits every string value and every object key, except:

- content blocks whose `type` is `thinking`, `redacted_thinking`, `image` or `document`, which are skipped whole;
- any key named `signature`.

That applies to:

- the transcript and subagent transcripts;
- `history.jsonl` lines, `todos`, `tasks` and `*.meta.json` files;
- text in memory `.md` files, plan files and `tool-results/*.txt` (UTF-8 text files only; other files are
  copied as they are).

Never rewritten: `file-history` backups (they are file contents `/rewind` restores) and project files.

**Dropped records.** On import these record types are dropped from every transcript, because they belong to the
exporting machine or account:

- `api-request`, `api-request-shape`, `api-request-blob`;
- `session-owner`, `bridge-session`;
- `dev-mods` (it names a local mods folder).

Claude Code writes fresh ones on resume (facts 3.3 to 3.5).

**Transcript writing.**

- Stream line by line.
- A line the transform doesn't change is written back byte for byte.
- A changed line is re-serialised compactly (`separators=(",", ":")`, `ensure_ascii=False`, falling back to
  `ensure_ascii=True` for a line holding lone surrogates).
- A line that isn't valid JSON is copied unchanged and counted in the report.

**Session-ID status** (from `plan`). Look for `<sid>.jsonl` anywhere under the importer's `projects/`, and
compare message `uuid` sets:

| Status | Meaning | Default (`auto`) |
|---|---|---|
| `new` | Not present | Install with the same ID |
| `identical` | Same uuids | Skip the session; still offer project files |
| `incoming_extends` | Existing ⊂ incoming (the round-trip case) | Replace: back up the existing transcript and its side data, install the incoming one |
| `existing_extends` | Incoming ⊂ existing | Skip; offer `copy` |
| `diverged` | Neither contains the other | `copy`: install under a new session ID, the same way `--fork-session` does |

- `replace` is refused while that session ID is live: a `sessions/*.json` entry has it, and its `pid` is running
  and started at the recorded `procStart`.
- `copy` gives a new UUID. It rewrites top-level `sessionId` fields, applies path pair 1, and renames the
  session's folder, `file-history`, `todos` and `tasks` entries.

**Project files.** For each incoming `project/` file outside `.git`:

| Target state | Action |
|---|---|
| Missing | Write it, restoring `mtime` from the manifest |
| Same sha256 | Skip |
| Different | Write the incoming copy as `<name>.incoming` (then `.incoming-2`, ...) beside the original, and list it |

The `.incoming` suffix keeps copies inert: a test runner, build glob or module loader won't pick them up. The
skill shows the list and offers `apply-incoming`, which backs up the originals and moves the incoming copies in.

**Git.**

- Destination has no `.git`: install the exported `.git` as it is.
- Destination has a `.git` sharing the root commit or origin URL:
  - Extract the incoming `.git` to staging.
  - Run `git -C <dest> fetch --no-tags <staging repo> "+refs/heads/*:refs/remotes/import-<label>/*"`, where
    `label` defaults to the exporter's username.
  - Report the branches, and the exporter's HEAD branch and whether it had uncommitted changes (those changes are
    already in the project files).
- Destination holds a different repo: skip `.git` and warn.
- Git operations use `-c core.hooksPath=NUL` so no hook from either repo runs.

**Memory.** For files in `memory/`:

- A missing file is added.
- An identical file is skipped.
- `MEMORY.md` is merged by appending incoming lines it lacks.
- Any other differing file is written as `<name>.incoming.md` and listed. Claude ignores it until someone merges it.

**Other Claude data.**

- `file-history`, `todos`, `tasks` and plans are added when missing. A same-name file that differs is backed up,
  then replaced: it belongs to this session.
- `history.jsonl` lines are appended (mapped), skipping lines already present for that session and timestamp.

**Install order and atomicity.**

1. Extract and verify everything in staging.
2. Write the project files.
3. Write the Claude side data.
4. Write the transcript last, via a temp file and an atomic rename, so the session never appears half installed.

Every created file and every backup goes into the import log (`<claude>\session-transfer\imports\<id>\log.json`,
with backups beside it). `undo` uses the log:

- It deletes files created by the import if they are unchanged since (hash check), and lists the ones that
  changed.
- It restores backups.
- It deletes the `import-<label>/*` refs.

**Verification after import.**

- Every installed transcript parses line by line, and its line count equals the incoming count minus the dropped
  records.
- `uuid`/`parentUuid` sets are unchanged.
- Every thinking block and signature is equal to the source's.
- No `cwd` still holds an old prefix.
- Each line equals the transform applied to the source line.
- Every project file written has the manifest hash.

The report ends with `cd "<dest>"; claude --resume <sid>`. The skill offers to open that in a new terminal window.

### 6.5 The skills

Both skills are written as conversations a coworker can follow. They use AskUserQuestion for every choice and
print plain summaries. Neither skill needs Plannotator or any other plugin.

`/session-export`:

1. Preflight Python.
2. Confirm which session: the current one by title, or pick another via `sessions`.
3. Run the dry run and show it: project root, file count and size, `.git` / `node_modules` sizes, the
   excluded `.venv`, warnings.
4. Ask where to save. Removable drives are listed first. The default filename is
   `claude-session-<project>-<title or sid8>-<yyyymmdd-HHMM>.zip`.
5. Export, then report the zip path, its size and any warnings.

`/session-import`:

1. Preflight Python.
2. Ask for the zip. Offer what `find` turns up, plus "Other" for a typed path. Run `inspect` and show who
   exported it, when, the project, the session title and the size.
3. Ask where to import: "Here (<cwd>)" or "Somewhere else". For somewhere else, suggest
   `<parent of cwd>\<original project folder name>`.
4. Run `plan` and show it:
   - session-ID status, asking when it isn't `new`;
   - conflicts;
   - git action;
   - memory merges.
5. Confirm, then import, then report:
   - `.incoming` files, with the offer to apply them;
   - MCP servers the session used;
   - `.venv` to recreate;
   - the resume command, with the offer to open it in a new window.

Importing "here" never takes over the running session. The imported session is resumed in a new window or after
exit.

## 7. Testing

- **Unit:**
  - folder-name encoding, including the >200 rule with the hash (cross-checked against a real folder Claude Code
    creates for a deep path);
  - path matching (forms, case, boundaries, longest-first, sentence-final `.`);
  - JSON walk exclusions (thinking, signature, images);
  - dict-key mapping and collisions;
  - lone surrogates, invalid lines;
  - zip safety rules (crafted malicious zips);
  - session-ID status logic;
  - memory merge;
  - `.incoming` naming.
- **Integration** (temp "machines": separate fake home and Claude dirs per user):
  - export, then import into a new folder;
  - import "here" with conflicts;
  - identical files;
  - git restore, fetch into an existing clone, different repo;
  - `incoming_extends` replace with backup;
  - `diverged` copy;
  - live-session refusal;
  - `undo`;
  - `apply-incoming`;
  - long paths;
  - a 2 GB synthetic transcript (streaming and memory ceiling).
- **Real-data:** copies of real sessions from this machine (small, large, with subagents, file-history and
  compaction) go through export → import under a fake home. All the checks in 6.4 must pass.
- **End to end with the real CLI:** import a real session into a temp folder under the real Claude dir, then run
  `claude -p --resume <sid>` and confirm it recalls the conversation and reports the new folder. Do the same for
  a `copy` import and a round-trip `replace`. Clean up afterwards.
- **Review:** the finished code and tests go to a Fable agent for an independent review before it's called ready.

## 8. Left to the builder

Internal module layout, exact JSON field names in command output, the sanity limits' exact numbers, log format
details, and wording of skill prompts, within the behaviour above.
