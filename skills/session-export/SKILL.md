---
name: session-export
description: Export a Claude Code session to one zip that a coworker can import and resume on their own Windows machine, with the conversation, its memory, the project folder and the outside files it needs. Use when the user wants to export, hand off, share, pass on or give this session (or another one) to a coworker, put a session on a USB stick, or move a conversation to another computer.
---

# Export a session

Packs a Claude Code session into one zip for a Bastionpoint coworker:

- the conversation and its side data (subagents, tool results, file history, todos, plans);
- the project memory;
- the folder the session was started in, with `.git` and `node_modules`;
- the files outside that folder that the conversation needs.

The coworker imports it with `/session-transfer:session-import` and resumes the conversation on their machine.
The zip is not encrypted and nothing is redacted, because the tool is for use inside Bastionpoint. It holds
secrets if the project folder holds them.

**Announce:** "Using session-export to pack <session title> into a zip."

## Ground rules

- **Every choice goes through AskUserQuestion,** with 2 to 4 options; the tool adds "Other" for a typed answer.
  When there's only one real option, add "None" or "Cancel" as the second. A reply typed in the chat is fine
  too.
- **Speak plainly.** Never paste raw JSON to the user. Translate every warning with the table at the end.
- **Sizes** go in KB, MB or GB (1 KB = 1024 bytes) with one decimal. Times go in the user's local time.
- **Quoting.** A path, a session id or any other text from a transcript, the disk or the user goes into a
  command only inside single quotes. Inside single quotes, double every `'` and every curly single quote:
  U+2018 `‘`, U+2019 `’`, U+201A `‚` and U+201B `‛`. PowerShell reads all five as quote marks. Write
  `'C:\Bob''s files'` and `'C:\Bob’’s files'`. For a value already in a variable, use
  `$v -replace "(['‘-‛])", '$1$1'`. Never end a quoted path with `\`, except a bare drive root such as `E:\`.
  This applies to every value below: `--session`, `--project`, `--out`, `--include-external`, and every path
  you look up.
- **Session ids.** Before a session id goes into any command, check that it is one:

  ```powershell
  $g = [guid]::Empty; [guid]::TryParse('<sid>', [ref]$g) -and ('<sid>' -cmatch '^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}\z')
  ```

  If that doesn't print `True`, stop and say the session id looks wrong. (`-cmatch` takes lower case only, and
  `\z` lets no trailing newline through.)
- **Stop on errors.** When a command answers `"ok": false`, say its `error` in plain words, then stop or offer
  the remedy that step names.

## The engine

`SKILL_DIR` is the folder shown as "Base directory for this skill" when this skill loads. The engine is
`<SKILL_DIR>\..\..\scripts\st.py`, and the Python check is `<SKILL_DIR>\..\..\scripts\find-python.ps1`.

Run every command with the PowerShell tool. Shell variables don't survive from one call to the next, so start
every engine call with the first two lines below. Replace `<python>` with the path from step 1, and
`<SKILL_DIR>` with the real folder, both quoted as above:

```powershell
[Console]::OutputEncoding = [Text.Encoding]::UTF8
$py = '<python>'; $st = '<SKILL_DIR>\..\..\scripts\st.py'
& $py -I $st version
```

- Each command prints exactly one JSON object: `{"ok": true, ...}` or `{"ok": false, "error": "...",
  "details": ...}`. Read it even when the exit code is 1.
- **How long it takes.** The dry run opens every file of the project folder once to check it can be read, at about
  30 files a second (the antivirus checks each new file): 3,000 files take under 2 minutes, a 40,000-file
  `node_modules` about 20. A tool call stops after 10 minutes. So:
  - run the dry run with `run_in_background: true` every time, and wait for its completion notice;
  - run the export itself with `run_in_background: true` when the dry run's `project.files` + `claude.files` is
    over 20,000, or the total is over 2 GB. Otherwise give it `timeout: 600000`. (The export is much faster than
    the dry run: the files were just checked.)
- **Moved to the background.** If the tool says a command was moved to the background, never start it again.
  Wait for its completion notice, then read the output file the tool names; for the dry run and the export, the
  `Tee-Object` copy works too.
- **Long output.** If a read-only command's output comes back cut short, run it again as
  `$r = & $py -I $st <command> ... | ConvertFrom-Json` and print only the parts you need, for example
  `$r.candidates | Select-Object path, kind, size, written | Format-Table -AutoSize | Out-String -Width 400`.
  Never run the real export twice to see its output: read the saved copy instead (step 6).

## Procedure

### 1. Check Python

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File '<SKILL_DIR>\..\..\scripts\find-python.ps1'
```

It prints one line: `{"found": true, "path": "...", "version": "3.x.y"}` or `{"found": false, "reason": "..."}`.

- **Found:** `path` is `<python>` from now on. Run the `version` command above. It should answer
  `{"ok": true, "version": "..."}`.
- **Not found:** tell the user the export needs Python 3.12 or newer. Then ask with AskUserQuestion:
  "Install Python 3.13 now (Recommended)" or "Not now".
  - On install, run this with `timeout: 600000`:

    ```powershell
    winget install -e --id Python.Python.3.13 --accept-package-agreements --accept-source-agreements
    ```

    Then run the Python check again. It also looks in the standard install folders, because this shell doesn't
    see the new PATH yet.
  - If winget is missing or fails, ask the user to install Python 3.12 or newer from python.org, then ask for the
    export again. Stop.
  - On "Not now", stop.

### 2. Pick the session

**Was this skill loaded for this request?** The cut (below) is anchored to the turn in which this export skill was
invoked. If the user asks for the export again after other work (for example "do the export again" after a
cancelled export), and this skill has not been loaded since that latest request,
invoke it again with the Skill tool before running any engine command. Otherwise the cut stays at the old
request, and everything since is left out of the zip. A completion notice (the dry run's, or any other background task's) or a reply to one of your
questions is not a new request: never re-invoke the skill for those, or the export conversation itself would
land in the zip. The dry run's `cut` (step 3) shows what was kept, which catches the rest.

```powershell
$env:CLAUDE_CODE_SESSION_ID
```

That is the current session's id. "Here" is **the primary working directory shown in your environment
section**, not `$PWD` of the tool shell, which drifts after `Set-Location`. List the sessions started here:

```powershell
& $py -I $st sessions --project '<primary working directory>'
```

The answer holds `sessions`: `[{sid, title, last_activity, size}]`, newest first. Find the current id in it
to get its title. If it isn't there, the session was started in another folder; you'll see its title in step 3.

Ask with AskUserQuestion, "Which session should go in the zip?":

- **This session:** its title and last activity.
- **Another session:** one started here or in another folder.

For another session, offer up to 3 of the newest other sessions from the list (title, last activity, size), and
let Other take a session id or a folder path. For a folder path, run `sessions --project` on it and ask again.
If `$env:CLAUDE_CODE_SESSION_ID` is empty, there's no current session to offer; go straight to another session.
Check the chosen id with the session-id check before going on.

For **this session**, tell the user once:

> Ask for the export in its own message. Anything else done in the same message reaches the zip as file
> changes, but its conversation doesn't.

The conversation is cut just before the message that started this export. Your questions and the user's replies
during the export don't move that point. One case differs: if the export was asked for while you were still busy
(a queued message), the cut is at that queued message, and the earlier work in that turn is kept.

If the message that asked for the export also asked for other work, say that this work's files are in the zip
but that part of the conversation isn't. Then ask "Continue the export" or "Stop, so I can ask again on its
own".

### 3. Preview it (dry run)

Run it with `run_in_background: true`, saving the answer as it prints, and tell the user it checks every file of
the project folder (about 30 files a second). Wait for the completion notice, then read the saved answer:

```powershell
& $py -I $st export --session '<sid>' --dry-run | Tee-Object -FilePath "$env:TEMP\session-export-dryrun.json"
```

`Get-Content -Raw -LiteralPath "$env:TEMP\session-export-dryrun.json" | ConvertFrom-Json` reads it back; run the
dry run again only when this step says so.

The answer holds:

- `session`: `sid`, `title`, `launch_folder` (the folder the session was started in; null when it couldn't be
  verified) and `memory_folder`;
- `session_imported`: true when this session was installed on this machine by an import (step 4);
- `project`: `included`, and when it's false, `reason` (`home-or-drive-root`, `launch-folder-missing`,
  `launch-folder-unverified`, `launch-folder-unsafe` or `session-only`). Also `files`, `bytes`, `git_bytes`,
  `node_modules_bytes`, `node_modules_files`, `venvs`, `reparse_points` and `unreadable`;
- `claude`: `files` and `bytes` of the conversation and its Claude data;
- `cut`: what the zip's conversation holds: `kept_lines` of `total_lines`, `last_kept_prompt_time` (the newest
  prompt kept) and `human_prompts_after_cut` (prompts after the one that asked for this export);
- `cloud_only`: `files` and `bytes` of files in OneDrive that aren't downloaded (the dry run doesn't open them);
- `repos`: the git repos inside the project (`rel`, `head_branch`, `origin`, `dirty`; `dirty` is null when it
  couldn't be checked);
- `enclosing_repo`: a larger repo around the folder (`root`, `origin`, `head_branch`, `unpushed`), or null;
- `candidates`: outside files the session used (step 4);
- `unreadable`, `warnings` and `suggested_name`.

**The total** is `project.bytes` + `claude.bytes` (when `project.included` is false, `project.bytes` is 0), plus
the outside items picked in step 4. It is the size before compression.

Show the user, plainly:

- the session's title, and the folder it was started in. If `launch_folder` is null, say the folder couldn't be
  verified;
- what the conversation in the zip holds: "The zip will hold the conversation up to <last_kept_prompt_time>
  (<kept_lines> of <total_lines> lines)." When `human_prompts_after_cut` is above 0, add "<n> later prompts are not
  included." (see "Prompts after the cut" below). `last_kept_prompt_time` is a UTC timestamp: show it in local
  time, as the time alone when it is today ("14:02") and with the date otherwise ("Dec 9, 14:02"). If it is null,
  leave the "up to" part out;
- the project folder: file count and size, with the `.git` and `node_modules` sizes. If it isn't included, say
  why, using the warning table;
- the conversation and Claude data: file count and size;
- what is left out automatically:
  - each folder in `venvs`: "Python virtual environments are left out, because they break when moved. The
    coworker recreates them.";
  - `reparse_points`: "Links (junctions and symbolic links) aren't followed.";
- the git repos inside, with their branch. A repo with `dirty: true` has uncommitted changes; those files are
  in the zip either way;
- an `enclosing_repo`: "This folder is part of a larger git repo (<origin>, branch <head_branch>). Only this
  folder goes in the zip, not that repo's history.";
- `cloud_only` with `files` above 0: "<files> files (<bytes>) are in OneDrive and not downloaded to this computer.
  Exporting downloads them.";
- every warning, translated.

**Prompts after the cut.** When `human_prompts_after_cut` is above 0, stop before going on. Say: "The zip will hold
the conversation up to <last_kept_prompt_time>. <n> later prompts are not included." For this session, add: "If
those are only replies you typed during this export, that's expected. Otherwise the conversation's newest part
would be missing: ask for the export again in a new message." Ask with AskUserQuestion: "Continue the export" or
"Stop". On "Stop", stop.

**What to include.** When `project.included` is true, ask with AskUserQuestion, "What should the zip hold?".
Offer only the options that apply:

- **Everything (Recommended):** the total size; the project folder, its git history and the conversation.
- **Leave out node_modules** (if `node_modules_bytes` > 0): saves that much. The coworker reinstalls packages.
  When `node_modules_files` is over 10,000, call it **"Leave out node_modules (rebuild with npm ci)"** and make it
  the Recommended option instead of Everything: every file costs time on both sides (about 30 files a second
  on import), so 40,000 files add some 20 minutes, while `npm ci` rebuilds it in a minute or two.
- **Leave out .git** (if `git_bytes` > 0): saves that much. The files go; the git history stays behind.
- **Conversation only:** no project folder; only the conversation, its Claude data and the outside files picked
  next.

These map to `--no-node-modules`, `--no-git` and `--session-only`. A combination can come through Other.

**Unreadable files.** If `unreadable` isn't empty, list them (the first 10, then a count). Say "These files can't
be read right now, usually because another program has them open (Excel, a database, a running app)." Then ask:

- **Check again:** after the user closes them; run the dry run again.
- **Leave them out:** adds `--skip-unreadable` to the export.
- **Cancel.**

### 4. Outside files the session needs

`candidates` lists absolute paths outside the project folder that the session used. They come from file tools,
file history and shell commands. Each candidate has:

- `path`;
- `kind`: `file`, `dir`, `missing` or `unsafe-path`;
- `size` in bytes. For a folder this is its total; `capped` in `sources` means it is at least that much;
- `written`: true if the session wrote or edited it;
- `sources`: the tools that touched it.

**An `unsafe-path` candidate** is a network path or an unusual form. Never touch it: no `Get-Item`, no
`Test-Path`, and never propose it. Mention it only as "skipped: a network or unusual path."

**You are the Claude running this skill, so judge the list against what you know of this conversation.**

Propose what the conversation needs in order to continue:

- files the session wrote or edited: scripts, notes, outputs;
- data it produced, or depends on and will keep using;
- scratchpad and work folders.

Choose the folder when several files in one work folder matter. Choose single files when the folder is large or
mostly unrelated.

Add outside files you know the conversation depends on that the list missed, such as a path used in a command
the scanner didn't catch. Check that each one exists, and get its size:

```powershell
Get-Item -LiteralPath '<path>' | Select-Object FullName, Length
(Get-ChildItem -LiteralPath '<folder>' -Recurse -File -Force -ErrorAction SilentlyContinue | Measure-Object Length -Sum).Sum
```

Never propose:

- `missing` or `unsafe-path` items;
- installed software, tool folders or system locations;
- another project's files that the session only glanced at;
- a folder that contains the project folder;
- very large folders (over 1 GB), unless the conversation truly needs them;
- the user's home folder, anything under `~\.claude`, `~\.claude.json`, an AppData root, or a credential folder or
  file (`.ssh`, `.aws`, `.azure`, `.gnupg`, `.kube`, `.docker`, `.git-credentials`, `.netrc`). The export refuses
  these anyway, as `private-profile`.

**A session that came from an import** (`session_imported` is true). Propose nothing. Say "This session came from
an import, so I won't suggest outside files automatically; pick any you need." Then show the list the way
"Nothing proposed" below describes.

**Another session.** When exporting a session other than the current one, you have no context for it. Propose
the candidates with `written: true` whose `kind` is `file` or `dir`.

**Show the proposal.** List it with sizes and a short reason for each item, then let the user change it:

- **1 item:** ask with AskUserQuestion: that item, or "None".
- **2 to 4 items:** ask with AskUserQuestion and `multiSelect: true`, one option per item. The label is the file
  or folder name, and the description gives the full path, size and reason. What the user ticks goes in; "none"
  can come through Other.
- **More than 4:** show a numbered list, then ask with AskUserQuestion: "Take this list" or "Take none of them".
  Changes come through Other or a chat reply (for example "drop 3 and 5, add C:\data\input.csv").
- **Nothing proposed, but there are candidates:** show the candidates as a numbered list, leaving out
  `unsafe-path` and `missing` ones (a file that no longer exists can't be exported; the export would stop with
  "unreadable files"). Then ask "Add any of these?" with "None" and "Yes, I'll say which". Take the numbers or
  paths from the reply. If no candidate is left after that, treat it as no candidates.

Check any path the user adds as above. Turn down a folder that contains the project folder, and explain why: it
would pack the project a second time, along with everything around it (the export also refuses it, as
`contains-project`). If there are no candidates and nothing to add, say "No outside files are needed" and go on.

### 5. Where to save it

```powershell
Get-CimInstance Win32_LogicalDisk -Filter 'DriveType=2' | Select-Object DeviceID, VolumeName, FileSystem, FreeSpace
[Environment]::GetFolderPath('Desktop')
(New-Object -ComObject Shell.Application).NameSpace('shell:Downloads').Self.Path
```

Ask with AskUserQuestion, "Where should the zip go?":

- each USB drive (up to 2), labelled like "USB drive E:", with its name, free space and file system;
- **Desktop**, with its path;
- **Downloads**, with its path, if there are fewer than 2 options so far.

Other takes a folder, or a full path ending in `.zip`.

When the Desktop (or the folder picked) is inside OneDrive (its path contains `\OneDrive`), say in its option's
description: "OneDrive uploads a zip saved here to the cloud."

The zip will be about the size of everything included, less what compression saves. Before going on:

- on a FAT32 drive, if the total is over 4 GB, say that FAT32 can't hold a file over 4 GB and suggest
  "Leave out node_modules", another drive, or an exFAT or NTFS drive;
- if the free space is less than the total, say so and ask again.

The zip path is `<folder>\<suggested_name>`, or the typed `.zip` path as given. If the folder doesn't exist,
create it:

```powershell
[IO.Directory]::CreateDirectory('<folder>') | Out-Null
```

### 6. Export

Build one command: the session and the zip path, the options from step 3, and one `--include-external` per
outside item from step 4, each value quoted as the ground rules say. Save the answer to a file as it prints, so
a cut-off output never needs a second run. For example:

```powershell
& $py -I $st export --session '<sid>' --out '<zip path>' --no-node-modules --include-external '<outside item 1>' --include-external '<outside item 2>' | Tee-Object -FilePath "$env:TEMP\session-export-result.json"
```

Leave out the flags that weren't chosen. Add `--skip-unreadable` if the user chose "Leave them out" in step 3.
If the output is cut short, read the saved answer:
`Get-Content -Raw -LiteralPath "$env:TEMP\session-export-result.json" | ConvertFrom-Json`.

On success the answer holds:

- `zip` and `bytes`;
- `files`;
- `cut`: as in the dry run;
- `relocations`: `[{old_abs, new_rel}]`. Each outside item is in the project folder under `new_rel`, such as
  `session-files\scratchpad`;
- `excluded`: `[{path, reason}]`;
- `warnings`.

Report:

- "Saved <zip> (<size>)."
- "The zip holds the conversation up to <last_kept_prompt_time> (<kept_lines> of <total_lines> lines)." When
  `human_prompts_after_cut` is above 0: "<n> later prompts are not included" (your replies during this export
  count among them).
- Each outside item: "<old_abs> travels as <new_rel> inside the project folder. On their machine it ends up at
  <their folder>\<new_rel>."
- What was left out. Group `excluded` by reason and translate it (table at the end). Give counts and a few
  examples, not every path. Skip `output-zip`, and mention `no-git` or `no-node-modules` only as "left out as
  you chose".
- An outside item that isn't in `relocations`: find it in `excluded` and explain its reason.
- Every warning, translated.

On `"ok": false`:

- **`ExportError: unreadable files`:** `details` lists the files. Show them (the first 10, then a count), then
  ask:
  - **Try again:** often it's a file that was being written at that moment, sometimes by Claude Code itself.
  - **Leave them out:** run the same command with `--skip-unreadable`.
  - **Cancel.**
- **`ExportError: cannot write the zip`:** `details` says why in plain words (the drive isn't there, the folder
  can't be created, access is denied, the disk is full). Say it, then go back to step 5.
- **`ExportError: verification failed`:** the zip didn't check out after writing and was deleted. Try again,
  perhaps on another drive.
- **`ExportError: session not found`** or **`nothing to export`:** say so. There's nothing to pack.
- **Anything else:** show the `error` plainly and stop.

### 7. Hand it over

Tell the user:

- Give the zip to the coworker. On their machine they install this plugin (see its README) and run
  `/session-transfer:session-import`, or ask Claude to import a session zip.
- If you keep working in this session here, their version can't replace yours when it comes back. It arrives as a
  separate copy. To swap versions cleanly, stop working on it here until it returns.
- To bring a returned session back, start a new conversation in the project folder, then import. Importing from
  inside this conversation doesn't work: the import request itself would count as new work here, so it would
  arrive as a separate copy.

## Warnings and reasons, in plain words

| Code | Say |
|---|---|
| `home-or-drive-root` | "This session was started in your home folder or a drive root, so only the conversation and the files you pick next will be exported, not the folder." |
| `launch-folder-unverified` | "This session's folder couldn't be verified (its recorded path doesn't match), so only the conversation is exported." |
| `launch-folder-unsafe` | "This session's folder is on a network path or has an unusual form, so only the conversation is exported." |
| `launch-folder-missing` | "The folder this session started in no longer exists, so only the conversation and the outside files you pick are exported." |
| `session-only` (reason) | "Conversation only, as you chose." |
| `enclosing-repo-unpushed:<n>` | "This folder is inside a repo with <n> commits that aren't pushed. Push first, or they won't come along." |
| `git-redirect-ignored:<rel>` | "Git pointed outside this folder for <rel>; that was ignored." |
| `git-dirty-unknown:<rel>` | "Couldn't check the repo at <rel> for uncommitted changes." |
| `session-in-several-folders:<n>` | "This conversation is saved under <n> project folders on this machine. The most recently changed one was used." |
| `paste-cache-missing:<x>`, `paste-cache-unresolved:<x>` | "Some text pasted into earlier prompts wasn't found, so the prompt history may show placeholders. The conversation itself is complete." |
| `unreadable-skipped:<n>` | "<n> files couldn't be read and were left out." |
| `over-4gb` | "This zip is over 4 GB. A FAT32 USB stick can't hold it; use an exFAT or NTFS drive." |
| `private-profile` (excluded) | "Left out: private profile data (Claude's own settings and credentials, a credential folder such as .ssh or .aws, or a whole profile or AppData folder)." |
| `claude-dir` (excluded) | "Left out: it's inside Claude's own data folder; the parts this session needs are already in the zip." |
| `contains-project` (excluded) | "Left out: that folder contains the project itself, which is already in the zip." |
| `unsafe-path` (excluded, or a candidate's kind) | "Skipped: a network or unusual path." |
| `venv` (excluded) | "Left out: Python virtual environment. The coworker recreates it." |
| `reparse-point` (excluded) | "Left out: a link (junction or symbolic link); links aren't followed." |
| `inside-project`, `inside-other-external` (excluded) | "Already included through the project folder or another item you picked." |
| `unreadable` (excluded) | "Left out: couldn't be read." |
| `duplicate-name`, `unsafe-name: ...`, `not-a-file-or-folder` (excluded) | "Left out: a name a zip can't hold safely (for example one that differs only in case, or a short name like `GIT~1`)." |

An unknown code: say what it names in plain words, and add that it's informational.
