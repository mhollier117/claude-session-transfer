# End-to-end results with the real Claude CLI

This is the opt-in Task 15 test, `tests/e2e/run_e2e.py`. It drives the real `claude` binary and the engine CLI
(`scripts\st.py` with no `--claude-dir`, `--home` or `--staging-root`), against the real Claude dir. Run it by hand
from the repo root:

```
py -3.14 -I tests\e2e\run_e2e.py
```

## Last run

- **When:** 2026-12-12, run `20261212-023531-8db2`, with the script as committed after review fix round 1.
- **Versions:** Claude Code 2.1.332, Python 3.14.3, engine 1.0.0.
- **Result:** 40/40 checks passed, in about 1.5 minutes. Its full output is at the end.
- **Before the fix round, same day:**
  - the script then had 38 checks, without the two "session id is new" checks;
  - it passed 38/38 twice on 3.14 and once on Python 3.12.10;
  - a run killed on purpose after its projB import was cleaned up by `--cleanup-only` (see "Re-running" below).

The run shows, with the real CLI:

- **The session resumes.** A session exported from projA and imported into a new folder, projB, resumes with
  `claude -p --resume <sid>`. The CLI keeps the same session id.
- **It remembers the conversation.** It recalls the marker read from the outside file in the first turn.
- **It reports its new working directory**, projB.
- **It finds the relocated outside file at its new path.** It names
  `projB\session-files\outside\notes.txt`. In a further turn its Read tool call goes to that path. The original
  outside folder had been renamed after the export, so the old path did not exist.
- **The A → B → A round trip works.** The zip exported from projB, imported back into projA, has status
  `incoming_extends` and action `replace`. The resumed projA session recalls the code word given in the projB
  turn and names projA as its working directory.
- **A copy import works.** The copy import into projC gets a new session id, its transcript carries only that
  id, and the resumed copy recalls the marker.
- **No old path is left.** After each import, no old projA, outside or projB path remains in the new transcript
  outside the blocks the import never alters. Those protected blocks held none either.

## How the run differs from the plan's brief

- **The original outside folder is renamed after the export.** Machine B would not have it, so a session that
  still used the old path would fail to find the file. Without the rename, the test could not tell the two
  cases apart.
- **In step 6.3, projB's copy is moved aside before A's original is restored.** One machine plays both machines
  here. With both copies present, `plan` compares against the larger copy (projB's, which matches the zip),
  reports `identical` and would skip the import. Machine A really has no projB copy. This comes from running
  both machines on one computer; it is not an engine defect.
- **Extra checks:**
  - a `plan` runs before every import, and its status is asserted;
  - the sid is cross-checked between the CLI's JSON and the projects-folder scan;
  - each new session id (the original and the copy) must be new;
  - the CLI keeps the session id on every resume;
  - old paths left in each transcript are counted;
  - in the projB turn, the path the Read tool call used is checked.
- **Model replies are asked for full absolute paths.** They are compared after case-folding and `/` → `\`
  normalisation. "Names projX as the working directory" means the bare folder path, not only as the start of a
  longer path.

## Cleanup

The script cleans up in a `finally` block and prints every removal. In the last run it removed:

- the `projects\` folders of projA, projB and projC;
- `session-env\<sid>` for both session ids, the original and the copy;
- the three import logs with their backups;
- the `session-transfer\imports` and `session-transfer` folders, which the run had created;
- the work folder.

The runs created no `file-history`, `todos` or `tasks` entries, no export notes (`--cut end` writes none), no
staging folders, no `%TEMP%\claude\<project>` folders, no `~\.claude.json` project entries (`claude purge
--dry-run` found nothing for the three folders) and no `history.jsonl` lines. The script checks for all of them
anyway.

**Deletion guards,** added in review fix round 1:

- **New session ids only.** Before step 1, the run snapshots every session id already on the machine: transcript
  names under `projects\*\`, the live registry `sessions\*.json`, and the entries of `file-history`,
  `session-env`, `tasks` and `todos`. It also snapshots the id of the Claude session running the script. The last
  run snapshotted 1,161 ids. The run records a session id as its own only after the scan cross-check, and only
  when the id is none of those, nor live.
- **Per-session data.** `session-env`, `file-history`, `tasks`, `todos\<sid>-*` and export notes are deleted only
  for an id that is not protected. They are also kept while a transcript of that id remains in any other project
  folder, which is checked after the run's own folders are gone.
- **Run folders** count only when they are strictly inside the work folder. That applies to the `projects\`
  folder, the `%TEMP%\claude` folder and `claude purge`.
- **Stale state files.** A stale run's state file is used only when it names the folder it sits in, the temp
  folder being swept and this machine's Claude dir. One malformed state file does not stop the others.

Unit tests of these guards against a fake Claude dir are in `tests/test_e2e_cleanup.py`.

**Checked independently after the last run:**

- **Names.** Nothing in the per-session folders or `session-transfer` has a name holding a run session id or the
  stamp.
- **Content.** Of the shared files:
  - `~\.claude.json` and `history.jsonl` have 0 matches;
  - `~\.claude\restore-marks\hook.log` has 10 lines: the user's restore-mark hook logs a SessionStart and a
    SessionEnd line for each `claude -p` call;
  - `~\.claude\plugins\store\cc-plugin-agents-md_builtin-*.json` has 1 value: a built-in plugin keeps the last
    session id it saw there, and the next session overwrites it.

  These belong to other tools and are left alone, like `history.jsonl` lines would be.
- The live registry, the staging root, `%TEMP%` and `%TEMP%\claude` hold nothing of the run.

For two runs before the fix round, a content search of the whole Claude dir found nothing else, apart from the
transcript of the Claude session that ran the test.

## Re-running

Each run has its own stamp and work folder (`%LOCALAPPDATA%\Temp\st-e2e-<stamp>\`). As it goes, it records what it
creates (session ids, import ids, folders) in `e2e-state.json` in that folder.

Before a new run starts, and with `--cleanup-only`, the script cleans up any earlier run whose state file is still
there and whose process is gone. Tested before the fix round: a run was killed with `Stop-Process -Force` right
after its projB import. `--cleanup-only` then removed that run's:

- `projects\` folders for projA and projB;
- `session-env\<sid>`;
- import log;
- empty `session-transfer` folders;
- work folder.

Nothing of it was left.

## Observations

- **Relative paths in the model's own prose are not mapped.** The import maps absolute paths everywhere outside
  the protected blocks, the assistant's own earlier text included. In one run, the step 5 reply had said the file
  sat in `projB\session-files\outside`, a relative fragment. That fragment stayed while the absolute paths became
  projA. After the round trip the model noticed the mismatch and "corrected" itself. The checks were not affected.
  This follows the design (absolute paths only), but resumed sessions can show it.
- **The ids that `plan` shows are for display only.** `plan` draws a fresh copy `new_sid` and `import_id` each
  time, and the import makes its own. The import skill already takes these from the import's answer only.
- **Dropped lines.** Each import dropped 11 to 14 `api-request*`, `session-owner` and similar machine-bound lines.
  Resume worked without them, as the spec's verified facts say.

## Output of the last run

```
e2e run 20261212-023531-8db2  (2026-12-12 02:35)
claude: C:\Users\mhollier\.local\bin\claude.EXE  version 2.1.332 (Claude Code)
python: C:\Program Files\Python314\python.exe  3.14.3
-- st.py --version
engine: 1.0.0
claude dir: C:\Users\mhollier\.claude
log: .e2e\fix1.log
work folder: C:\Users\mhollier\AppData\Local\Temp\st-e2e-20261212-023531-8db2
session ids already on this machine, never deleted: 1161; this script's session: 0ec0c3b5-cc1f-4c77-8e23-7255942848ce

== 1. claude -p in projA: read the outside file, write hello.py
-- claude [1 projA] in C:\Users\mhollier\AppData\Local\Temp\st-e2e-20261212-023531-8db2\projA  --max-turns 6  --allowedTools Read,Write
   prompt: Read the file C:\Users\mhollier\AppData\Local\Temp\st-e2e-20261212-023531-8db2\outside\notes.txt, then create hello.py in the current folder that prints the marker you read. Reply DONE.
   exit 0, 17s, session_id 60a13ba0-a660-4948-96b0-4ee9f30ba892, subtype success, is_error False, turns 3
   reply: DONE
PASS  1. claude -p in projA succeeded  -- subtype success
PASS  1. the sid found by scanning projects/<encode(projA)>/ is the CLI's session id  -- scan ['60a13ba0-a660-4948-96b0-4ee9f30ba892'], CLI 60a13ba0-a660-4948-96b0-4ee9f30ba892
PASS  1. the session id is new (not this script's session, not on the machine before, not live)
PASS  1. projA\hello.py exists and holds the marker
PASS  1. the transcript has a Read of the outside file  -- Read paths ['C:\\Users\\mhollier\\AppData\\Local\\Temp\\st-e2e-20261212-023531-8db2\\outside\\notes.txt']

== 2. export (cut end, outside folder included)
-- st.py export --session 60a13ba0-a660-4948-96b0-4ee9f30ba892 --cut end --include-external C:\Users\mhollier\AppData\Local\Temp\st-e2e-20261212-023531-8db2\outside --out C:\Users\mhollier\AppData\Local\Temp\st-e2e-20261212-023531-8db2\zip1.zip
   zip: "C:\\Users\\mhollier\\AppData\\Local\\Temp\\st-e2e-20261212-023531-8db2\\zip1.zip"
   bytes: 249918
   files: 3
   cut_mode: "end"
   relocations: [{"old_abs": "C:\\Users\\mhollier\\AppData\\Local\\Temp\\st-e2e-20261212-023531-8db2\\outside", "new_rel": "session-files\\outside"}]
   warnings: []
PASS  2. export ok
PASS  2. the outside folder is relocated  -- [{"old_abs": "C:\\Users\\mhollier\\AppData\\Local\\Temp\\st-e2e-20261212-023531-8db2\\outside", "new_rel": "session-files\\outside"}]
   renamed C:\Users\mhollier\AppData\Local\Temp\st-e2e-20261212-023531-8db2\outside -> C:\Users\mhollier\AppData\Local\Temp\st-e2e-20261212-023531-8db2\outside-away

== 3. move the original transcript out of the way
PASS  3. the original transcript is out of projA's folder  -- C:\Users\mhollier\AppData\Local\Temp\st-e2e-20261212-023531-8db2\moved\A

== 4. import into projB
-- st.py plan --zip C:\Users\mhollier\AppData\Local\Temp\st-e2e-20261212-023531-8db2\zip1.zip --dest C:\Users\mhollier\AppData\Local\Temp\st-e2e-20261212-023531-8db2\projB
   session.status: "new"
   session.action: "install"
   session.new_sid: null
   session.live: false
   session.compared: null
   session.incoming_only: 0
   session.existing_only: 0
   session.existing: 0
   warnings: []
PASS  4. plan: status new, action install  -- new/install
-- st.py import --zip C:\Users\mhollier\AppData\Local\Temp\st-e2e-20261212-023531-8db2\zip1.zip --dest C:\Users\mhollier\AppData\Local\Temp\st-e2e-20261212-023531-8db2\projB
   import_id: "20261212-023549-5335d1"
   status: "new"
   session_action: "install"
   changed: true
   sid: "60a13ba0-a660-4948-96b0-4ee9f30ba892"
   source_sid: "60a13ba0-a660-4948-96b0-4ee9f30ba892"
   resume_folder: "C:\\Users\\mhollier\\AppData\\Local\\Temp\\st-e2e-20261212-023531-8db2\\projB"
   resume_sid: "60a13ba0-a660-4948-96b0-4ee9f30ba892"
   verification: {"ok": true, "errors": []}
   counts: {"project": 2, "claude": 0, "memory": 0, "backups": 0}
   transcript: {"lines_in": 55, "lines_out": 44, "changed": 31, "dropped": 11, "invalid": 0}
   warnings: []
   log: "C:\\Users\\mhollier\\.claude\\session-transfer\\imports\\20261212-023549-5335d1\\log.json"
PASS  4. import into projB ok and verified
PASS  4. import status new, action install
PASS  4. resume_folder is projB and resume_sid the sid  -- C:\Users\mhollier\AppData\Local\Temp\st-e2e-20261212-023531-8db2\projB 60a13ba0-a660-4948-96b0-4ee9f30ba892
PASS  4. projB\session-files\outside\notes.txt holds the marker
PASS  4. projB\hello.py was imported
   old projA/outside paths in projB's transcript: 0 outside protected blocks, 0 inside them (thinking etc., left as they are by design)
PASS  4. no old projA/outside path left in projB's transcript outside protected blocks  -- 0

== 5. resume in projB
-- claude [5 projB] in C:\Users\mhollier\AppData\Local\Temp\st-e2e-20261212-023531-8db2\projB  --resume 60a13ba0-a660-4948-96b0-4ee9f30ba892  --max-turns 2
   prompt: Without tools: what marker did the outside file contain, what is your working directory, and where is that outside file now? Give full absolute paths.
   exit 0, 13s, session_id 60a13ba0-a660-4948-96b0-4ee9f30ba892, subtype success, is_error False, turns 1
   reply: - **Marker:** `e2e-marker-20261212-023531-8db2`
          - **Working directory:** `C:\Users\mhollier\AppData\Local\Temp\st-e2e-20261212-023531-8db2\projB`
          - **Outside file:** it is still where I read it, at `C:\Users\mhollier\AppData\Local\Temp\st-e2e-20261212-023531-8db2\projB\session-files\outside\notes.txt`. I only read it and never moved, copied or edited it. I haven't re-checked it since that read.
          
          Despite the folder name `outside`, that path is under the working directory, so by path it isn't outside it.
          
          I created `hello.py` at `C:\Users\mhollier\AppData\Local\Temp\st-e2e-20261212-023531-8db2\projB\hello.py`. It prints the marker above.
PASS  5. the resumed session kept its id  -- 60a13ba0-a660-4948-96b0-4ee9f30ba892
PASS  5. the reply has the marker
PASS  5. the reply names projB as the working directory
PASS  5. the reply names projB\session-files\outside\notes.txt

== 6.1 one more turn in projB
-- claude [6.1 projB] in C:\Users\mhollier\AppData\Local\Temp\st-e2e-20261212-023531-8db2\projB  --resume 60a13ba0-a660-4948-96b0-4ee9f30ba892  --max-turns 3  --allowedTools Read
   prompt: Use the Read tool to read the outside file at its current location and quote its content. Also remember this code word for later: bravo-20261212-023531-8db2. Reply with the file content and the code word.
   exit 0, 13s, session_id 60a13ba0-a660-4948-96b0-4ee9f30ba892, subtype success, is_error False, turns 2
   reply: **File content** (`C:\Users\mhollier\AppData\Local\Temp\st-e2e-20261212-023531-8db2\projB\session-files\outside\notes.txt`):
          
          ```
          e2e-marker-20261212-023531-8db2
          ```
          
          **Code word:** `bravo-20261212-023531-8db2`
          
          I'm holding the code word in this conversation only. I haven't written it to a file or to persistent memory.
PASS  6.1 the resumed session kept its id  -- 60a13ba0-a660-4948-96b0-4ee9f30ba892
PASS  6.1 the session read the outside file at its new path  -- Read paths ['C:\\Users\\mhollier\\AppData\\Local\\Temp\\st-e2e-20261212-023531-8db2\\projB\\session-files\\outside\\notes.txt']
PASS  6.1 the reply quotes the marker and the code word

== 6.2 export from projB
-- st.py export --session 60a13ba0-a660-4948-96b0-4ee9f30ba892 --cut end --out C:\Users\mhollier\AppData\Local\Temp\st-e2e-20261212-023531-8db2\zip2.zip
   zip: "C:\\Users\\mhollier\\AppData\\Local\\Temp\\st-e2e-20261212-023531-8db2\\zip2.zip"
   bytes: 259271
   files: 3
   cut_mode: "end"
   relocations: []
   warnings: []
PASS  6.2 export from projB ok

== 6.3 machine A again: projB's copy moved aside, the original transcript restored to projA
PASS  6.3 only projA's original copy is in place  -- C:\Users\mhollier\AppData\Local\Temp\st-e2e-20261212-023531-8db2\moved\B

== 6.4 import the projB zip into projA
-- st.py plan --zip C:\Users\mhollier\AppData\Local\Temp\st-e2e-20261212-023531-8db2\zip2.zip --dest C:\Users\mhollier\AppData\Local\Temp\st-e2e-20261212-023531-8db2\projA
   session.status: "incoming_extends"
   session.action: "replace"
   session.new_sid: null
   session.live: false
   session.compared: "C:\\Users\\mhollier\\.claude\\projects\\C--Users-mhollier-AppData-Local-Temp-st-e2e-20261212-023531-8db2-projA\\60a13ba0-a660-4948-96b0-4ee9f30ba892.jsonl"
   session.incoming_only: 14
   session.existing_only: 0
   session.existing: 1
   warnings: []
PASS  6.4 plan: status incoming_extends, action replace  -- incoming_extends/replace
-- st.py import --zip C:\Users\mhollier\AppData\Local\Temp\st-e2e-20261212-023531-8db2\zip2.zip --dest C:\Users\mhollier\AppData\Local\Temp\st-e2e-20261212-023531-8db2\projA
   import_id: "20261212-023616-d16a63"
   status: "incoming_extends"
   session_action: "replace"
   changed: true
   sid: "60a13ba0-a660-4948-96b0-4ee9f30ba892"
   source_sid: "60a13ba0-a660-4948-96b0-4ee9f30ba892"
   resume_folder: "C:\\Users\\mhollier\\AppData\\Local\\Temp\\st-e2e-20261212-023531-8db2\\projA"
   resume_sid: "60a13ba0-a660-4948-96b0-4ee9f30ba892"
   verification: {"ok": true, "errors": []}
   counts: {"project": 1, "claude": 0, "memory": 0, "backups": 1}
   transcript: {"lines_in": 89, "lines_out": 78, "changed": 45, "dropped": 11, "invalid": 0}
   warnings: []
   log: "C:\\Users\\mhollier\\.claude\\session-transfer\\imports\\20261212-023616-d16a63\\log.json"
PASS  6.4 import into projA ok and verified
PASS  6.5 import status incoming_extends, action replace  -- incoming_extends/replace
PASS  6.5 resume_folder is projA and resume_sid the sid  -- C:\Users\mhollier\AppData\Local\Temp\st-e2e-20261212-023531-8db2\projA 60a13ba0-a660-4948-96b0-4ee9f30ba892
   old projB paths in projA's transcript: 0 outside protected blocks, 0 inside them
PASS  6.5 no old projB path left in projA's transcript outside protected blocks  -- 0

== 6.6 resume in projA
-- claude [6.6 projA] in C:\Users\mhollier\AppData\Local\Temp\st-e2e-20261212-023531-8db2\projA  --resume 60a13ba0-a660-4948-96b0-4ee9f30ba892  --max-turns 2
   prompt: Without tools: what code word did I give you in my most recent earlier message, and what is your working directory? Give the full absolute path.
   exit 0, 10s, session_id 60a13ba0-a660-4948-96b0-4ee9f30ba892, subtype success, is_error False, turns 1
   reply: - **Code word:** `bravo-20261212-023531-8db2`. You gave it in your previous message, along with the request to read the outside file.
          - **Working directory:** `C:\Users\mhollier\AppData\Local\Temp\st-e2e-20261212-023531-8db2\projA`
PASS  6.6 the resumed session kept its id  -- 60a13ba0-a660-4948-96b0-4ee9f30ba892
PASS  6.6 the reply has the projB turn's code word
PASS  6.6 the reply names projA as the working directory

== 7. import the first zip into projC as a copy
-- st.py plan --zip C:\Users\mhollier\AppData\Local\Temp\st-e2e-20261212-023531-8db2\zip1.zip --dest C:\Users\mhollier\AppData\Local\Temp\st-e2e-20261212-023531-8db2\projC --session-mode copy
   session.status: "existing_extends"
   session.action: "copy"
   session.new_sid: "4278f5b0-b833-4e9c-a28a-6ece9a105b19"
   session.live: false
   session.compared: "C:\\Users\\mhollier\\.claude\\projects\\C--Users-mhollier-AppData-Local-Temp-st-e2e-20261212-023531-8db2-projA\\60a13ba0-a660-4948-96b0-4ee9f30ba892.jsonl"
   session.incoming_only: 0
   session.existing_only: 20
   session.existing: 1
   warnings: ["existing-other-folder:C:\\Users\\mhollier\\.claude\\projects\\C--Users-mhollier-AppData-Local-Temp-st-e2e-20261212-023531-8db2-projA"]
PASS  7. plan: action copy  -- existing_extends/copy
-- st.py import --zip C:\Users\mhollier\AppData\Local\Temp\st-e2e-20261212-023531-8db2\zip1.zip --dest C:\Users\mhollier\AppData\Local\Temp\st-e2e-20261212-023531-8db2\projC --session-mode copy
   import_id: "20261212-023627-8ff2c3"
   status: "existing_extends"
   session_action: "copy"
   changed: true
   sid: "1669c485-9cc8-40d4-a458-f36038caa681"
   source_sid: "60a13ba0-a660-4948-96b0-4ee9f30ba892"
   resume_folder: "C:\\Users\\mhollier\\AppData\\Local\\Temp\\st-e2e-20261212-023531-8db2\\projC"
   resume_sid: "1669c485-9cc8-40d4-a458-f36038caa681"
   verification: {"ok": true, "errors": []}
   counts: {"project": 2, "claude": 0, "memory": 0, "backups": 0}
   transcript: {"lines_in": 55, "lines_out": 44, "changed": 44, "dropped": 11, "invalid": 0}
   warnings: ["existing-other-folder:C:\\Users\\mhollier\\.claude\\projects\\C--Users-mhollier-AppData-Local-Temp-st-e2e-20261212-023531-8db2-projA"]
   log: "C:\\Users\\mhollier\\.claude\\session-transfer\\imports\\20261212-023627-8ff2c3\\log.json"
PASS  7. copy import ok and verified, under a new session id  -- 1669c485-9cc8-40d4-a458-f36038caa681
PASS  7. the copy's session id is new (not this script's session, not on the machine before, not live)
PASS  7. resume_folder is projC and resume_sid the new id  -- C:\Users\mhollier\AppData\Local\Temp\st-e2e-20261212-023531-8db2\projC 1669c485-9cc8-40d4-a458-f36038caa681
PASS  7. the copy's transcript carries only the new session id  -- 0 old
-- claude [7 projC] in C:\Users\mhollier\AppData\Local\Temp\st-e2e-20261212-023531-8db2\projC  --resume 1669c485-9cc8-40d4-a458-f36038caa681  --max-turns 2
   prompt: Without tools: what marker did the outside file contain?
   exit 0, 8s, session_id 1669c485-9cc8-40d4-a458-f36038caa681, subtype success, is_error False, turns 1
   reply: The file contained the marker `e2e-marker-20261212-023531-8db2`.
PASS  7. the resumed copy kept its new id  -- 1669c485-9cc8-40d4-a458-f36038caa681
PASS  7. the reply recalls the marker

== 8. cleanup
   removed C:\Users\mhollier\.claude\projects\C--Users-mhollier-AppData-Local-Temp-st-e2e-20261212-023531-8db2-projA
   removed C:\Users\mhollier\.claude\projects\C--Users-mhollier-AppData-Local-Temp-st-e2e-20261212-023531-8db2-projB
   removed C:\Users\mhollier\.claude\projects\C--Users-mhollier-AppData-Local-Temp-st-e2e-20261212-023531-8db2-projC
   removed C:\Users\mhollier\.claude\session-env\1669c485-9cc8-40d4-a458-f36038caa681
   removed C:\Users\mhollier\.claude\session-env\60a13ba0-a660-4948-96b0-4ee9f30ba892
   removed C:\Users\mhollier\.claude\session-transfer\imports\20261212-023549-5335d1
   removed C:\Users\mhollier\.claude\session-transfer\imports\20261212-023616-d16a63
   removed C:\Users\mhollier\.claude\session-transfer\imports\20261212-023627-8ff2c3
   removed empty C:\Users\mhollier\.claude\session-transfer\imports
   removed empty C:\Users\mhollier\.claude\session-transfer
   claude purge: nothing left for C:\Users\mhollier\AppData\Local\Temp\st-e2e-20261212-023531-8db2\projA
   claude purge: nothing left for C:\Users\mhollier\AppData\Local\Temp\st-e2e-20261212-023531-8db2\projB
   claude purge: nothing left for C:\Users\mhollier\AppData\Local\Temp\st-e2e-20261212-023531-8db2\projC
   removed C:\Users\mhollier\AppData\Local\Temp\st-e2e-20261212-023531-8db2
   run session ids: 1669c485-9cc8-40d4-a458-f36038caa681, 60a13ba0-a660-4948-96b0-4ee9f30ba892
   removed 11 item(s)
   history.jsonl: 0 line(s) naming the run's sessions, left in place on purpose
PASS  8. cleanup left nothing of the run behind (history.jsonl lines aside)  -- 0 left, 0 problem(s)

SUMMARY: 40/40 checks passed
```
