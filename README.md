# session-transfer

A Claude Code plugin for handing a session to a coworker on a USB stick. It is built for use inside Bastionpoint.

- **Export** packs one session into a zip:
  - the conversation and its side data;
  - the project memory;
  - the folder the session was started in, with `.git` and `node_modules`;
  - the files outside that folder that the conversation needs.
- **Import** unpacks it on another Windows machine and rewrites every path for the new folder and user. It ends
  with the command that resumes the conversation there.
- **Round trip.** The coworker can carry on, export again and hand it back; the longer version then replaces the
  original's copy.

Import never overwrites anything silently:

- A file that differs from yours is saved beside it as `name.incoming`.
- Everything replaced is backed up.
- Every import is logged and can be undone.

Nothing is redacted: secrets in the project folder travel in the zip, which isn't encrypted. Treat the stick
accordingly.

## Prerequisites

- Windows, with Claude Code (which brings Git for Windows).
- Python 3.12 or newer. The skills check for it, and offer to install Python 3.13 with winget if it's missing.

## Install

From GitHub (the repo is private, so you need access to it):

```
/plugin marketplace add mhollier117/claude-session-transfer
/plugin install session-transfer@session-transfer
```

This reads the repo's default branch (`main`), so it works once this release is merged there. Until then the
default branch holds no `.claude-plugin` folder; install from a copy of the release branch as below.

From a copy of this folder, for example on the USB stick:

1. Copy the folder to your disk, for example `C:\Tools\claude-session-transfer`.
2. In Claude Code, run:

   ```
   /plugin marketplace add C:\Tools\claude-session-transfer
   /plugin install session-transfer@session-transfer
   ```

Restart Claude Code if the skills don't show up.

## Usage

- **Export:** in the session you want to hand over, send `/session-transfer:session-export` as a message on its
  own, or say "export this session for a coworker". Claude:
  - shows what will go in the zip;
  - proposes the outside files the conversation needs;
  - asks where to save the zip (USB drives first).
- **Import:** on the other machine, start Claude Code in the folder you want to work in (or anywhere), then run
  `/session-transfer:session-import`. Claude:
  - finds zips on USB drives, in Downloads and on the Desktop. A zip in OneDrive that isn't downloaded is listed
    by name only and isn't opened (opening downloads it) until you pick it;
  - shows who exported the zip and when;
  - previews every change, then imports;
  - offers to open the session in a new window.
- **Getting a session back:** when the coworker returns the zip, start a new conversation in the project folder
  and import it there. Importing from inside the conversation that exported it counts the import as new work, so
  it would arrive as a separate copy.
- **Undo:** ask Claude to undo a session import, or apply the `.incoming` files it left. Undo refuses to run
  while the imported session is open; close it first.
- **Where the conversation ends.** An export from inside the session holds the conversation up to the message
  that asked for the export. The preview says up to when ("up to 14:02, 1,912 of 1,950 lines") and stops to ask
  if later prompts would be left out. Ask for the export in its own message.

[docs/user-guide.md](docs/user-guide.md) walks through all of it step by step.

The engine is a JSON command line that the skills call:

```
python -I scripts\st.py --help
```

Its commands are `sessions`, `export`, `find`, `inspect`, `plan`, `import`, `apply-incoming` and `undo`.

## Performance

Measured on this machine (Windows Defender on), with a 3,001-file project:

| Step | Time | Rate |
|---|---|---|
| Export preview (dry run) | 67 s | about 45 files a second |
| Export (the zip) | 2.8 s | the preview has just read every file |
| Import | 101 s | about 30 files a second |

The skills plan for about 30 files a second for both the preview and the import.

The cost is per file, not per byte: the antivirus checks each file the first time it's opened (about 22 ms
each). So a 40,000-file `node_modules` adds about 22 minutes to an import. The export preview recommends
leaving out a `node_modules` of more than 10,000 files; the coworker runs `npm ci` instead.

The skills plan for this: the preview always runs in the background, and the export and import run in the
background when the file count says they could take more than a few minutes (a single tool call stops after 10
minutes). If an import is stopped anyway, undo it, then import again: see the import skill.

## Limits

- **Windows only.**
- **What never travels:**
  - your global Claude setup (`CLAUDE.md`, rules, skills, plugins, MCP servers, `settings.json`,
    `~\.claude.json`) and your credentials;
  - machine-local session state;
  - Python virtual environments, which break when moved. The import lists them, so you can recreate them.

  The MCP servers the session used are listed on import, so you know what to set up.
- **Never taken as outside files:** your home folder, Claude's own data, AppData roots, credential folders and
  files in your home folder (`.ssh`, `.aws`, `.azure`, `.gnupg`, `.kube`, `.docker`, `.git-credentials`,
  `.netrc`), a folder that contains the project, and network paths. Inside the project folder, everything goes.
- **Home folder, drive root, or a folder that can't be verified.** If a session was started in your home folder
  or a drive root, or its recorded folder is on a network path or doesn't match, the folder itself isn't
  exported. Only the conversation and the files you pick go.
- **A session that came from an import** gets no outside files proposed automatically when you export it again;
  you pick any you need.
- **4 GB.** Export warns when the zip is over 4 GB, because a FAT32 USB stick can't hold a file that big. Use an
  exFAT or NTFS drive, or leave `node_modules` out.
- **Long paths** (over 260 characters, such as deep `node_modules` folders) are handled. Git itself can't run
  in a repo whose path is 240 characters or longer. Where the destination already has a clone of the repo at
  such a path, the zip's branches can't be brought into it; the files still arrive. A fresh `.git` is copied in
  at any length. Export records no branch for a repo at such a path.
- **Git settings are cleaned on import.** A zip's `.git` keeps only a short list of safe config settings.
  Files that point git at other repositories, and in-progress rebase steps, are removed before the `.git` is
  installed or fetched from. The import lists what it removed. Git hooks are kept, and listed for you to
  confirm.
- **Hard links aren't detected.** A hard link inside the project to a private file, such as Claude's credentials,
  would be exported like any other file. Don't keep such links in a project you export.
- **Diverged sessions aren't merged.** If both sides kept working, the import makes a separate copy with a new
  session ID.
- **Not carried:** empty folders, and file attributes (read-only, hidden). Links inside the project aren't
  followed, so a pnpm `node_modules` (made of links) arrives without them: run `pnpm install` after the import.
- **OneDrive files.** The export preview doesn't open files that are only in the cloud; the export itself reads
  them, which downloads them. Saving the zip to a Desktop in OneDrive uploads it to the cloud.
- **Backups are kept.** Everything an import replaces is moved to
  `%USERPROFILE%\.claude\session-transfer\imports\<import id>\backups` (or under `CLAUDE_CONFIG_DIR`), and stays
  there until you delete it. Undo needs it, so delete it only once you're happy with the import.
- **Disk space.** The import unpacks the whole zip to `%LOCALAPPDATA%\claude-session-transfer\staging` first, then
  writes the files; the preview warns when a drive has too little room for both.

## Development

The engine is stdlib-only Python in `scripts/session_transfer/`; the skills are in `skills/`. Run the tests on
3.12 and 3.14:

```
py -3.14 -m pytest -q -p no:cacheprovider
uv run --system-certs --python 3.12 --no-project --with pytest python -m pytest -q -p no:cacheprovider
```

The design is in `docs/superpowers/specs/2026-12-09-session-transfer-design.md`.
