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
  - finds zips on USB drives, in Downloads and on the Desktop;
  - shows who exported the zip and when;
  - previews every change, then imports;
  - offers to open the session in a new window.
- **Undo:** ask Claude to undo a session import, or apply the `.incoming` files it left.

[docs/user-guide.md](docs/user-guide.md) walks through all of it step by step.

The engine is a JSON command line that the skills call:

```
python -I scripts\st.py --help
```

Its commands are `sessions`, `export`, `find`, `inspect`, `plan`, `import`, `apply-incoming` and `undo`.

## Limits

- **Windows only.**
- **What never travels:**
  - your global Claude setup (`CLAUDE.md`, rules, skills, plugins, MCP servers, `settings.json`,
    `~\.claude.json`) and your credentials;
  - machine-local session state;
  - Python virtual environments, which break when moved. The import lists them, so you can recreate them.

  The MCP servers the session used are listed on import, so you know what to set up.
- **Home folder or drive root.** If a session was started there, the folder itself isn't exported. Only the
  conversation and the files you pick go.
- **4 GB.** Export warns when the zip is over 4 GB, because a FAT32 USB stick can't hold a file that big. Use an
  exFAT or NTFS drive, or leave `node_modules` out.
- **Long paths** (over 260 characters, such as deep `node_modules` folders) are handled. Git can't work in a
  repo whose path is 240 characters or longer: such a repo's files are imported, but its branches aren't brought
  in, and export records no branch for it.
- **Hard links aren't detected.** A hard link inside the project to a private file, such as Claude's credentials,
  would be exported like any other file. Don't keep such links in a project you export.
- **Diverged sessions aren't merged.** If both sides kept working, the import makes a separate copy with a new
  session ID.

## Development

The engine is stdlib-only Python in `scripts/session_transfer/`; the skills are in `skills/`. Run the tests on
3.12 and 3.14:

```
py -3.14 -m pytest -q -p no:cacheprovider
uv run --system-certs --python 3.12 --no-project --with pytest python -m pytest -q -p no:cacheprovider
```

The design is in `docs/superpowers/specs/2026-12-09-session-transfer-design.md`.
