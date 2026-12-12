# Handing a Claude Code session to a coworker

This guide shows how to pass a Claude Code conversation to a Bastionpoint coworker on a USB stick, so they can
carry on where you left off on their own computer. The coworker sees the whole conversation, and they get the
project folder and the files it used.

You do this with two commands in Claude Code: one to export, one to import. Claude asks a few questions along the
way; pick an answer, or type your own.

## Once: install the plugin

Both of you need the plugin. In Claude Code, run:

```
/plugin marketplace add mhollier117/claude-session-transfer
/plugin install session-transfer@session-transfer
```

That works once the release is on the repository's main branch. Before then, or if you can't reach that
repository, copy the plugin folder from a colleague. Put it on your disk, for example in
`C:\Tools\claude-session-transfer`, then run:

```
/plugin marketplace add C:\Tools\claude-session-transfer
/plugin install session-transfer@session-transfer
```

The plugin needs Python 3.12 or newer. If it's missing, Claude offers to install it for you the first time.

## 1. Export (the person handing over)

1. Open the conversation you want to hand over.
2. Send this **as a message on its own**:

   ```
   /session-transfer:session-export
   ```

   Anything else you ask for in the same message ends up in the zip as file changes, but that part of the
   conversation doesn't. If you cancel and ask again later, ask in a new message; Claude starts the export over.
3. Claude first checks every file of the project folder, which takes a moment for a big folder (about 30 files a
   second). It tells you how far the conversation in the zip goes ("up to 14:02"). If it says later prompts would
   be left out, and those aren't just your replies to its questions, stop and ask for the export again.
4. Answer Claude's questions. Pick an answer, or type your own; replying in the chat is fine too. The questions
   are:
   - **Which conversation:** this one, or another.
   - **What goes in:** everything (the usual answer), or without the `node_modules` packages, without the git
     history, or the conversation only. For a very big `node_modules` (over 10,000 files) Claude recommends
     leaving it out; your coworker rebuilds it with `npm ci` in a minute or two instead of waiting for the copy.
   - **Files from outside the project folder:** Claude lists the ones the conversation needs, with their sizes.
     Tick or change the list. For a conversation you imported from someone else, Claude suggests none; pick any
     you need.
   - **Where to save:** a USB drive, the Desktop, or a folder you type. A Desktop in OneDrive uploads the zip to
     the cloud.
5. Claude reports the zip's name and size, and anything it left out.

If Claude says some files can't be read, close the program that has them open (Excel, for example) and try again,
or let Claude leave them out.

## 2. Hand it over

Copy the zip to a USB stick and give it to your coworker. A stick formatted as FAT32 can't hold a file over 4 GB;
Claude warns you if the zip is that big.

Once you've exported, stop working in that conversation until it comes back. If you carry on, the version your
coworker returns can't replace yours; you'd end up with two separate copies.

## 3. Import (the person receiving)

1. Plug in the USB stick.
2. Open Claude Code. Start it in the folder where you want the project, or anywhere.
3. Run:

   ```
   /session-transfer:session-import
   ```

4. Answer Claude's questions:
   - **Which zip:** Claude lists the ones it finds on USB drives, in Downloads and on the Desktop, with who made
     each one and when. A zip in OneDrive that isn't on your computer yet is listed by name only; picking it
     downloads it.
   - **Where it goes:** here (the folder Claude is running in), or a new folder next to it with the project's
     name. If that name can't be used as a folder name here, Claude asks you for a folder instead.
5. Claude shows what will happen before anything changes:
   - **New files:** these are added.
   - **Files that differ from yours:** your file stays. Theirs is saved next to it with `.incoming` added to its
     name.
   - **Git history:** it is restored. If you already have the same repository, their branches arrive under
     `import-<their name>/...`, and your own branches aren't touched. Git settings that could be unsafe are
     removed first, and Claude lists them.
   - **Files that can run commands:** project settings, hooks or MCP setup, listed so you know they're coming.
   - **If you already have this conversation:** Claude asks whether to replace yours (yours is backed up first),
     keep both, or skip it.
   - **Time and space:** roughly how long it takes (about 30 files a second), and a warning if a drive is short of
     space.
6. Confirm, and Claude imports it. A big import runs in the background; Claude tells you when it's done.

## 4. Resume

Claude shows the command that opens the conversation, for example:

```
Set-Location -LiteralPath 'C:\Work\my-project'; claude --resume '1234abcd-...'
```

Paste it into PowerShell. Claude also offers to open it in a new window for you. The conversation continues as if it had been started on your
computer.

Afterwards Claude may mention a few things:

- **MCP servers** the conversation used. If you don't have them set up, their tools won't work.
- **Python environments** to recreate. Claude can run the commands for you. This installs the packages the
  project lists, which can run code from the project, so only say yes for a project you trust.
- **The `.incoming` files.** You can ask Claude to put their versions in place. Yours are backed up first.

## 5. Undo

If something isn't right, ask Claude to "undo the session import". It removes what the import added and puts back
anything it replaced. Files you've edited since are kept, and Claude tells you which. Close the imported
conversation first: undo refuses to run while it's open.

The backups an import makes stay in your Claude folder (`.claude\session-transfer\imports\<import id>\backups`)
until you delete them. Undo needs them, so delete them only once you're happy.

## Sending it back

Do the same steps the other way round. When the original owner imports your zip, their older copy is replaced
by your longer one, and theirs is backed up first. This works as long as they didn't keep working in it after
exporting.

The original owner imports it from a **new conversation** started in the project folder, not from the
conversation they exported: asking for the import there would itself count as new work, so the returned version
would arrive as a separate copy.
