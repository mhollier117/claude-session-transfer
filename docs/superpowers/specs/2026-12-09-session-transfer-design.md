# Session Transfer: design

Date: 2026-12-09, revised 2026-12-10. Status: for approval.

## 1. Intent

Hand a Claude Code session to a coworker, and get it back later, by passing one zip file on a USB stick.
The coworker resumes the conversation on their own Windows machine with everything the session needs:

- the conversation and its side files;
- the project's memory;
- the project folder;
- any files outside that folder the session depends on.

The tool is for internal use at Bastionpoint, so nothing is redacted.

Two commands, run inside Claude Code:

- **Export** packs the current session (or one named) and its project folder into a zip.
- **Import** asks where the zip is and where to restore it: the folder the importing Claude session runs in, or
  another folder. It fixes every path for the new machine and user, and ends with the exact command that resumes it.

## 2. Goals, non-goals, anti-goals

Goals

- One zip holds the session, the project folder, and the session-critical files from outside it. Secrets, `.git`
  and `node_modules` are included.
- After import, `claude --resume <id>` in the destination folder loads the full conversation and continues it.
- Every path in the session that pointed at the old project folder, a relocated outside file, or the old user's
  home now points at the new location.
- A round trip works: A exports, B imports and continues, B exports, A imports the longer version, which replaces
  A's copy.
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
- Zipping the user's home folder or a drive root (credentials, all of `.claude`, AppData).

## 3. Constraints and verified facts

Verified on this machine (Claude Code 2.1.332) during design:

1. **Session folder name.** `projects/<name>`, where `name` is the absolute launch path with every character
   outside `[A-Za-z0-9]` replaced by `-`. When that is longer than 200 characters, it becomes the first 200
   characters, then `-`, then `Math.abs(h).toString(36)`, where `h` is the Java-style 32-bit string hash of the
   original path (`h = (h<<5) - h + charCode | 0` over UTF-16 code units). This is read from the binary.
2. **Memory follows the git repo root, not the launch folder.**
   - A session started in `importexport\docs\superpowers` uses `projects\C--...-importexport\memory\`.
   - Outside a repo it is `projects\<encoded launch folder>\memory\`.
   - Transcripts always live in the launch folder's `projects\<name>\`.
3. **Transcript records** are one JSON object per line. They carry `sessionId` and `cwd` (absolute path), plus
   `uuid`/`parentUuid` chains. Assistant content can include `thinking`/`redacted_thinking` blocks with a
   `signature`.
4. **Resuming as another user works.** A copy of a real session was resumed with `claude -p --resume`. The copy
   had a new session ID, `cwd` rewritten to a new folder, a different account ID in `session-owner` and
   `bridge-session` removed. It loaded the full history, and the environment section showed the new folder.
5. **Recorded system prompt.** Since `--system-prompt-snapshot on` became the default, `api-request-shape`
   records store Claude Code's built-in prompt and tool list. They do not store CLAUDE.md, the email or the
   working directory. Resume reuses them. Removing all `api-request`, `api-request-shape` and `api-request-blob`
   records still resumes, and Claude Code records fresh ones for the new user.
6. **`session-owner`.** Claude Code handles sessions restored with no owner by assigning the current account.
   It writes a new `session-owner` on resume or fork.
7. **Forking keeps message IDs.** `--fork-session` copies every message `uuid` unchanged and changes only
   `sessionId`. So an imported copy that has only a new session ID is a state Claude Code itself produces.
   The tool never calls `--fork-session`.
8. **`/rewind` backups.** `file-history/<sid>/<name>@v<n>` holds file contents. The backup name is
   `sha256(absolute path)[:16]`. `/rewind` reads `backupFileName` from the `file-history-snapshot` and
   `file-history-delta` records, looked up by tracked path. So moving needs the path keys (`trackedFileBackups`
   keys, `trackingPath`, `realParentDir`) rewritten. Backup files are not renamed.
9. **The current session ID** is in the environment of tool shells as `CLAUDE_CODE_SESSION_ID`.
10. **Live sessions** are registered in `~/.claude/sessions/<pid>.json` (`pid`, `sessionId`, `cwd`, `procStart`).
11. **Per-session data locations**:
    - `projects/<name>/<sid>.jsonl`, the transcript.
    - `projects/<name>/<sid>/`: `subagents/*.jsonl` + `*.meta.json`, `tool-results/*.txt`, `custom-title.json`.
    - `projects/<memory name>/memory/`, the project memory (fact 2).
    - `file-history/<sid>/`.
    - `todos/<sid>-agent-*.json`.
    - `tasks/<sid>/`.
    - `plans/*.md`, plan files named in the transcript.
    - `history.jsonl` lines whose `sessionId` is the session (prompt history; `project` field holds the path).
    - `paste-cache/` entries those lines reference.
    - Machine-local, never moved: `session-env/`, `shell-snapshots/`, `sessions/`, `.credentials.json`.
12. Transcripts can exceed 1.5 GB. Everything streams.
13. Git for Windows is present wherever Claude Code runs on Windows, since Claude Code requires it.
14. The removal guard on this machine blocks deleting top-level `C:\` folders. Tests use temp folders below the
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

- **Project folder by default.** The zip holds the folder the session was started in, secrets included.
- **Session-critical files from outside it.** The exporting session is asked which outside files it depends on.
  Those are copied into the zipped project folder, and import rewrites the conversation's paths to their new
  location.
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

Calls made by the designer (marked *[call]* where they appear below):

- The export cut point, and the round-trip rule that depends on it (6.3 step 2, 6.4).
- The home-folder / drive-root exception (6.3 step 1).
- The handling of a session started inside a larger repo (6.3 step 1).
- Nested repos and worktrees (6.4 Git).
- Where outside files go in the zip (6.3 step 5).
- Moving a session that already exists under another folder (6.4).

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
- Ignore the Microsoft Store stub (`...\WindowsApps\python.exe`, exit code 9009). Require 3.12 or newer (the
  engine uses `os.path.isjunction` and `datetime.UTC`; tests run on 3.12 and 3.14).
- If missing, ask, then run `winget install -e --id Python.Python.3.13`.

### 6.2 Engine commands

Every command prints one JSON object to stdout, for the skill to read, and exits non-zero on failure with a
JSON `error`. `--claude-dir` and `--home` overrides exist for tests. Defaults: `CLAUDE_CONFIG_DIR` or
`%USERPROFILE%\.claude`, and `%USERPROFILE%`.

| Command | Purpose |
|---|---|
| `sessions --project <dir>` | List sessions for a folder: id, title, last activity, size. For picking a session other than the current one. |
| `export --session <sid> --out <zip> [--include-external <path>]... [--session-only] [--no-node-modules] [--no-git] [--dry-run]` | Dry run: sizes, warnings, outside-file candidates. Otherwise writes the zip and verifies it. |
| `find` | List candidate zips: removable drives (root and one level down), Downloads, Desktop. Only zips with a valid manifest. |
| `inspect --zip <zip>` | Validate the zip (safety rules below) and summarise it. |
| `plan --zip <zip> --dest <dir>` | Dry run of an import: every action it would take, conflicts, session-ID status, git action. |
| `import --zip <zip> --dest <dir> --session-mode <auto\|replace\|copy\|skip> [--move-existing] [--label <name>]` | Perform the import. Writes a log and backups, then verifies. |
| `apply-incoming --import <id> [--files ...]` | Replace originals with the incoming copies written beside them, after backing the originals up. |
| `undo --import <id>` | Reverse an import from its log. |

### 6.3 Export

**Step 1: resolve the session and its folders.**

- The session is `CLAUDE_CODE_SESSION_ID` by default. The skill can pass another ID from `sessions`.
- Find `projects/*/<sid>.jsonl`.
- The **launch folder** is the `cwd` of the first transcript record that has one. Check that its encoded name
  (fact 3.1) equals the folder name. If it doesn't, stop and report.
- **Project root = launch folder.**
- **The memory root** is the git repo root containing the launch folder (`git rev-parse --show-toplevel`; for a
  worktree, the main repo's root via `--git-common-dir`), else the launch folder. The memory folder is the first
  of these that exists under `projects\`: the memory root's encoded name, then the launch folder's.
- *[call]* **Home folder or a drive root as the launch folder.** The project folder isn't zipped, because it
  would pull in `.claude`, credentials and AppData. The export becomes session-only plus the session-critical
  outside files (step 4). The skill tells the user why.
- *[call]* **Launch folder inside a larger repo** (a subfolder, or a worktree whose `.git` is a file).
  - Only the launch folder is zipped, per the default. The enclosing repo's `.git` isn't.
  - The manifest records the repo's origin URL, branch, HEAD commit and the launch folder's path inside it.
  - If that repo has commits not on any remote, export warns that they won't come along unless pushed first.
- Big folders, other than the home folder or a drive root, are zipped whole by default. The dry run shows their
  size and the repos inside them, and the skill offers "session only" or leaving out `node_modules`.

**Step 2: cut and snapshot the transcript** *[call]*.

- The transcript is still being appended while the running session is exported. The engine cuts it **before the
  message that asked for the export**. That message is the start of the turn holding the last invocation of the
  export skill: either a `Skill` tool call whose skill ends in `session-export`, or a `<command-name>` record naming
  it.
- Task notifications and chat replies that arrive during the export conversation don't move the cut.
- When no invocation is found (a hand-run CLI export), the cut falls back to the last human prompt. Task
  notifications don't count as human prompts.
- Everything after that is left out, so the coworker resumes at the end of the previous turn instead of halfway
  through the export.
- The cut copy is written to a temp file, up to that record's line.
- The skill tells the user to ask for the export in its own message. Work done earlier in that same message is
  in the zip as file changes, but its conversation isn't.
- The manifest records `cut_after_uuid` (the last record kept).
- The exporter's machine keeps an **export note** at `<claude>\session-transfer\exports\<sid>-<time>.json`. It
  holds `cut_after_uuid`, `export_prompt_uuid` (the prompt that asked for the export) and the export time. Import
  uses it in the round trip (6.4).
- When exporting a session other than the current one, the cut is at the last complete line.

**Step 3: collect Claude data** (fact 3.11): transcript, session folder, memory folder, `file-history/<sid>`,
`todos/<sid>-*`, `tasks/<sid>`, plan files whose paths appear in the transcript, matching `history.jsonl` lines,
and the paste-cache entries they reference.

**Step 4: session-critical files from outside the project root.**

- The dry run lists **candidates**: absolute paths outside the project root that the session used. They come
  from:
  - `file_path`, `path` and `notebook_path` inputs of the Read, Write, Edit, NotebookEdit, Glob and Grep tool
    calls;
  - the tracked paths in file-history records;
  - absolute paths found in Bash and PowerShell commands.
- Each candidate is shown with whether it still exists, its size, and whether the session wrote it.
- Excluded from candidates: paths inside the Claude dir (already handled in step 3), and system locations
  (`C:\Windows`, `C:\Program Files*`).
- The export skill then asks the session itself to choose. Claude, running the skill, reviews the candidates
  against its knowledge of the conversation, plus any files it knows matter that the list missed. It picks the
  files and folders the conversation needs in order to continue: scripts it wrote, data it produced or depends
  on, scratchpad work.
- The skill shows the user that list with sizes and lets them add or remove items, then passes each one as
  `--include-external`.
- When exporting a session other than the current one, Claude has no context for it. The default picks are then
  the candidates the session wrote that still exist.

**Step 5: collect the project folder.**

- Walk the project root without following junctions or symlinks; reparse points are listed as skipped.
- Exclude any folder containing `pyvenv.cfg`, the output zip itself, and the folders the options turn off.
- Unreadable or locked files are listed. Export stops if any exist, unless the skill re-runs with
  `--skip-unreadable` after the user agrees.
- Use `\\?\` paths so `node_modules` paths past 260 characters work.
- *[call]* **Outside files go into the zipped project folder** under `session-files\`, keeping each item's last
  folder name: `C:\...\scratchpad\spike\make_copy.py` becomes `session-files\scratchpad\spike\make_copy.py`
  when the item was the `scratchpad` folder. Name clashes get `-2`, `-3`.
- The manifest records each relocation as `{old_abs, new_rel}`, where `new_rel` is relative to the project root.
- If the project already has a `session-files` folder, the name becomes `session-files-2`.

**Step 6: write the zip.**

- Format: zip64, DEFLATE level 6. Already-compressed types (`.zip .gz .7z .png .jpg .jpeg .gif .webp .mp4 .pdf
  .docx .xlsx .pptx .whl .jar`) are STORED.
- Every file is streamed and hashed (sha256) as it's written.
- Entry names use `/` and are UTF-8 (the zip's UTF-8 flag is set).

**Step 7: write the manifest** as the last entry (`manifest.json`):

- `format: "claude-session-transfer"`, `format_version: 1`, `tool_version`, `created_at`.
- `exporter`: Windows username, computer name, home, Claude dir.
- `source`: launch folder, memory root, encoded folder names, session ID, title, Claude Code version from the
  transcript, `cut_after_uuid`.
- `options`.
- `files[]`: `path`, `size`, `sha256`, `mtime_ns`, `kind` (`claude` or `project`).
- `relocations[]` (step 5).
- `excluded[]` with reasons.
- `mcp_servers_used` (from `mcp__<server>__` tool names).
- `git`: for the project root and each nested repo, its relative path, HEAD branch, origin URL, root commit and
  whether its tree had uncommitted changes; plus the enclosing-repo info from step 1.

**Step 8: verify** by reopening the zip: every manifest entry is present with matching size and CRC.

- Report the zip path, its size and the 4 GB warning.
- Report what was excluded and the outside files included.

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
project/...                         the launch folder, .git included
project/session-files/...           session-critical files from outside it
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
- New launch folder = destination.
- New memory root = the git repo root containing the destination, once git handling is done; else the
  destination.
- New home = `%USERPROFILE%`, and the new Claude dir as resolved above.

**Path map.** An ordered list of prefix pairs. Longest old prefix wins, applied in one pass so nothing is mapped
twice:

1. Each relocation: `<old_abs>` → `<destination>\<new_rel>`.
2. `<old claude>\projects\<old name>\<old sid>` → `<new claude>\projects\<new name>\<new sid>` (only when the
   session ID changes).
3. `<old claude>\projects\<old memory name>\memory` → the new memory folder. This is listed before pair 4 so it
   still wins when the launch folder was its own memory root, in which case pair 4 shares an old prefix with an
   earlier pair.
4. `<old claude>\projects\<old name>` → `<new claude>\projects\<new name>`.
5. `<old claude>\projects\<old memory name>` → `<new claude>\projects\<new memory name>`.
6. `<old claude>` → `<new claude>`.
7. `<old launch folder>` → `<destination>`.
8. `<old home>` → `<new home>`.

Pairs whose old and new are equal are dropped. If two pairs have the same old prefix with different targets, the
earlier one in this list wins. This happens, for example, when the launch folder was the home folder.

Each Windows prefix is matched in four forms, and the replacement keeps the form it found:

- backslash (`C:\a\b`)
- doubled backslash, found inside JSON text held in a string (`C:\\a\\b`)
- forward slash (`C:/a/b`)
- Git Bash (`/c/a/b`)

Matching ignores case. A match must sit on a path boundary:

- Before it: not a letter, digit, `_`, `.`, `-` or `/`. Two exceptions count as a boundary:
  - a JSON escape `\n`, `\r`, `\t`, `\b` or `\f` directly before the path, as in `line1\nC:\\a\\b` inside JSON
    text held in a string;
  - for the drive-letter forms only, a `/` directly before the drive, as in `file:///C:/a/b`. The Git Bash form
    keeps the `/` exclusion, so `/mnt/c/...` is never mapped.
- After it: the end, the same separator, or a character that can't continue a file name. A `.` counts as a
  boundary only when no name character follows it, so `importexport.` at the end of a sentence maps but
  `importexport.zip` doesn't.

**What is rewritten.** The JSON walk visits every string value and every object key, except:

- content blocks whose `type` is `thinking`, `redacted_thinking`, `image`, `document`, `server_tool_use`,
  `mcp_tool_use`, `mcp_tool_result`, `advisor_tool_result`, or any `*_tool_result` other than `tool_result`.
  These are skipped whole. The list comes from a scan of all 4,702 real transcripts;
- any dict holding `encrypted_content`, which the API verifies;
- any key named `signature`.

Two keys mapping to the same new key in one object is an error. That applies to:

- the transcript and subagent transcripts;
- `history.jsonl` lines, `todos`, `tasks` and `*.meta.json` files;
- text in memory `.md` files, plan files and `tool-results/*.txt` (UTF-8 text files only; other files are
  copied as they are).

Never rewritten: `file-history` backups (they are file contents `/rewind` restores), project files, and the
relocated outside files.

**Dropped records.** On import these record types are dropped from every transcript, because they belong to the
exporting machine or account:

- `api-request`, `api-request-shape`, `api-request-blob`;
- `session-owner`, `bridge-session`;
- `dev-mods` (it names a local mods folder);
- `history-suppression` (a Remote Control flag tied to the exporter's account).

Claude Code writes fresh ones on resume (facts 3.4 to 3.6).

**Transcript writing.**

- Stream line by line.
- A line the transform doesn't change is written back byte for byte.
- A changed line is re-serialised compactly (`separators=(",", ":")`, `ensure_ascii=False`, falling back to
  `ensure_ascii=True` for a line holding lone surrogates).
- A line that isn't valid JSON is copied unchanged and counted in the report.

**Session-ID status** (from `plan`). Look for `<sid>.jsonl` anywhere under the importer's `projects/`, using
long-path-safe file access. Compare the sets of every record `uuid`. None of the dropped record types carry a
`uuid`, so the sets stay comparable across machines:

| Status | Meaning | Default (`auto`) |
|---|---|---|
| `new` | Not present | Install with the same ID |
| `identical` | Same uuids | Skip the session; still offer project files |
| `incoming_extends` | Existing ⊂ incoming, ignoring the existing copy's export tail (below) | Replace: back up the existing transcript and its side data, install the incoming one |
| `existing_extends` | Incoming ⊂ existing | Skip; offer `copy` |
| `diverged` | Neither contains the other | `copy`: install under a new session ID |

*[call]* **Export tail (the round trip).** When the importer's machine has an export note for this session, the
export tail is left out of the comparison.

- The tail is the existing copy's records from `export_prompt_uuid` up to, but not including, the first human
  prompt timestamped after the note's `exported_at`.
- So task notifications, tool results and chat replies during the export conversation all belong to the tail.
- The tail is found in the existing transcript at import time, because records keep arriving after the note is
  written.

- So when A exported, B continued, and A imports B's zip, the status is `incoming_extends`, and A's copy is
  replaced (with a backup).
- If A kept working after exporting, A's later uuids aren't in the note, so the status is `diverged`. The skill
  shows how many messages each side added, and the user picks replace or copy.

**Rules for `replace` and `copy`.**

- `replace` is refused while that session ID is live: a `sessions/*.json` entry has it, and its `pid` is running
  and started at the recorded `procStart`.
- `copy` gives a new UUID. It rewrites top-level `sessionId` fields, applies path pair 2, and renames the
  session's folder, `file-history`, `todos` and `tasks` entries.

*[call]* **The session already exists under a different project folder** than the destination's.

- `replace` installs the incoming copy in the destination's folder, and moves the old transcript and its session
  folder to the backup.
- For `identical` and `existing_extends`, the skill asks: move the existing copy to the destination (backup
  kept), or leave it where it is. Leaving it means the printed resume command uses its current folder.
- One session ID is never left in two project folders.

**Project files.** For each incoming `project/` file that is not inside a `.git`:

| Target state | Action |
|---|---|
| Missing | Write it, restoring `mtime` from the manifest |
| Same sha256 | Skip |
| Different | Write the incoming copy as `<name>.incoming` (then `.incoming-2`, ...) beside the original, and list it |

The `.incoming` suffix keeps copies inert: a test runner, build glob or module loader won't pick them up. The
skill shows the list and offers `apply-incoming`, which backs up the originals and moves the incoming copies in.

Guards on project targets:

- A target at or under the importer's Claude dir, or equal to `~\.claude.json` or its `.backup` copy, is
  `blocked` with a warning. The zip is untrusted, and this can happen when the destination is the home folder.
- A destination that is home, an ancestor of home or a drive root gets a warning, and its root `.git` is not
  installed. Installing it would change the memory root of every project under it.
- The plan lists the executable config it will write, so the skill can show it: `.claude/settings*.json`,
  `.mcp.json`, `.claude/{hooks,commands,agents,skills}/**` and an installed `.git/config`. These are part of the
  project's same state, so they are installed, not blocked.

**Git**, applied to the root repo and to each nested repo inside the project folder separately *[call]*:

- Destination has no `.git` at that spot: install the exported `.git` as it is.
- Destination has a `.git` there sharing the root commit or origin URL:
  - Extract the incoming `.git` to staging.
  - Run `git -C <repo> fetch --no-tags <staging repo> "+refs/heads/*:refs/remotes/import-<label>/*"`, where
    `label` defaults to the exporter's username.
  - Report the branches, and the exporter's HEAD branch and whether it had uncommitted changes (those changes are
    already in the project files).
- Destination holds a different repo there: skip that `.git` and warn.
- Files inside any `.git` are never written as `.incoming` copies.
- A `.git` that is a file (a worktree link) is not installed. Its gitdir points into another repo on the
  exporter's machine, so it's reported instead.
- Git operations use `-c core.hooksPath=NUL` so no hook from either repo runs.

**Memory** goes to the new memory root's folder. For files in `memory/`:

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
2. Write the project files (including `session-files`) and handle git.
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
3. Run the dry run and show it:
   - launch folder;
   - file count and size;
   - `.git` / `node_modules` sizes;
   - the excluded `.venv`;
   - warnings: home or drive root, enclosing repo with unpushed commits.
4. **Session-critical files:** Claude reviews the outside-file candidates against the conversation, adds any it
   knows matter, and proposes a list with sizes. The user confirms or edits it.
5. Ask where to save. Removable drives are listed first. The default filename is
   `claude-session-<project>-<title or sid8>-<yyyymmdd-HHMM>.zip`.
6. Export, then report the zip path, its size and any warnings.

`/session-import`:

1. Preflight Python.
2. Ask for the zip. Offer what `find` turns up, plus "Other" for a typed path. Run `inspect` and show who
   exported it, when, the project, the session title and the size.
3. Ask where to import: "Here (<cwd>)" or "Somewhere else". For somewhere else, suggest
   `<parent of cwd>\<original project folder name>`.
4. Run `plan` and show it:
   - session-ID status, asking when it isn't `new`;
   - an existing copy under another folder;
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
  - memory-root resolution (repo root, subfolder, worktree, no repo);
  - path matching (forms, case, boundaries, longest-first, sentence-final `.`, relocations);
  - JSON walk exclusions (thinking, signature, images);
  - dict-key mapping and collisions;
  - lone surrogates, invalid lines;
  - cut-point selection;
  - outside-file candidate extraction;
  - zip safety rules (crafted malicious zips);
  - session-ID status logic, including the export tail;
  - memory merge;
  - `.incoming` naming.
- **Integration** (temp "machines": separate fake home and Claude dirs per user):
  - export, then import into a new folder;
  - import "here" with conflicts;
  - identical files;
  - relocated outside files and their rewritten paths;
  - git restore, fetch into an existing clone, different repo, nested repos, worktree link;
  - the A → B → A round trip ending in `incoming_extends`;
  - `diverged` copy;
  - session existing under another folder;
  - live-session refusal;
  - home-folder launch;
  - `undo`;
  - `apply-incoming`;
  - long paths;
  - a 2 GB synthetic transcript (streaming and memory ceiling).
- **Real-data:** copies of real sessions from this machine (small, large, with subagents, file-history and
  compaction) go through export → import under a fake home. All the checks in 6.4 must pass.
- **End to end with the real CLI:**
  - Import a real session into a temp folder under the real Claude dir.
  - Run `claude -p --resume <sid>`, and confirm it recalls the conversation, reports the new folder, and reads a
    relocated outside file at its new path.
  - Do the same for a `copy` import and a round-trip `replace`.
  - Clean up afterwards.
- **Review:** the finished code and tests go to a Fable agent for an independent review before it's called ready.

## 8. Left to the builder

Internal module layout, exact JSON field names in command output, the sanity limits' exact numbers, log format
details, the candidate-extraction regex for shell commands, and wording of skill prompts, within the behaviour
above.
