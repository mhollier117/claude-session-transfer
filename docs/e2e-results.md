# End-to-end results with the real Claude CLI

This is the opt-in Task 15 test, `tests/e2e/run_e2e.py`. It drives the real `claude` binary and the engine CLI
(`scripts\st.py` with no `--claude-dir`, `--home` or `--staging-root`), against the real Claude dir. Run it by hand
from the repo root:

```
py -3.14 -I tests\e2e\run_e2e.py
```

## Last run

- **Date:** 2026-12-12.
- **Versions:** Claude Code 2.1.332, Python 3.14.3, engine 1.0.0.
- **Result:** 38/38 checks passed, in about 1.5 minutes.
- **Other runs, same day:**
  - an earlier full run on 3.14 passed 38/38;
  - a run under Python 3.12.10 passed 38/38 and left nothing behind;
  - one run was killed on purpose after its projB import, and `--cleanup-only` then removed everything it had
    left (see "Re-running" below).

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
  - the CLI keeps the session id on every resume;
  - old paths left in each transcript are counted;
  - in the projB turn, the path the Read tool call used is checked.
- **Model replies are asked for full absolute paths.** They are compared after case-folding and `/` → `\`
  normalisation. "Names projX as the working directory" means the bare folder path, not only as the start of a
  longer path.

## Cleanup

The script cleans up in a `finally` block and prints every removal. For each run it removed:

- the `projects\` folders of projA, projB and projC;
- `session-env\<sid>` for both session ids, the original and the copy;
- the three import logs with their backups;
- the `session-transfer\imports` and `session-transfer` folders, which the run had created;
- the work folder.

These runs created no `file-history`, `todos` or `tasks` entries, no export notes (`--cut end` writes none), no
staging folders, no `%TEMP%\claude\<project>` folders, no `~\.claude.json` project entries (`claude purge
--dry-run` found nothing for the three folders) and no `history.jsonl` lines. The script checks for all of them
anyway.

Checked independently afterwards, for both full runs:

- **Names.** Nothing under `~\.claude` has a name holding a run session id or the run's stamp.
- **Content.** A content search of the whole Claude dir for the ids and stamp found only:
  - `~\.claude\restore-marks\hook.log`: the user's restore-mark hook logs a SessionStart and a SessionEnd line for
    each `claude -p` call (10 lines per run);
  - `~\.claude\plugins\store\cc-plugin-agents-md_builtin-*.json`: a built-in plugin keeps the last session id it
    saw in one value, which the next session overwrites;
  - the transcript of the Claude session that ran the test.

  These are shared logs and state that belong to other tools. They are left alone, like `history.jsonl` lines would
  be.

## Re-running

Each run has its own stamp and work folder (`%LOCALAPPDATA%\Temp\st-e2e-<stamp>\`). As it goes, it records what it
creates (session ids, import ids, folders) in `e2e-state.json` in that folder.

Before a new run starts, and with `--cleanup-only`, the script cleans up any earlier run whose state file is still
there and whose process is gone. Tested: a run was killed with `Stop-Process -Force` right after its projB import.
`--cleanup-only` then removed that run's:

- `projects\` folders for projA and projB;
- `session-env\<sid>`;
- import log;
- empty `session-transfer` folders;
- work folder.

Nothing of it was left.

## Observations

- **Relative paths in the model's own prose are not mapped.** The import maps absolute paths everywhere outside
  the protected blocks, the assistant's own earlier text included. In the first run, the step 5 reply had said
  the file sat in `projB\session-files\outside`, a relative fragment. That fragment stayed while the absolute
  paths became projA. After the round trip the model noticed the mismatch and "corrected" itself. The checks were
  not affected. This follows the design (absolute paths only), but resumed sessions can show it.
- **The id that `plan` shows for a copy is not the one the import uses.** `plan --session-mode copy` draws a fresh
  `new_sid` each time, so the import's id differs from the plan's. The import report's `sid` and `resume_sid` are
  the real ones.
- **Dropped lines.** Each import dropped 11 to 14 `api-request*`, `session-owner` and similar machine-bound lines.
  Resume worked without them, as the spec's verified facts say.

## Output of the last run

```
e2e run 20261212-020111-21d0  (2026-12-12 02:01)
claude: C:\Users\mhollier\.local\bin\claude.EXE  version 2.1.332 (Claude Code)
python: C:\Program Files\Python314\python.exe  3.14.3
-- st.py --version
engine: 1.0.0
claude dir: C:\Users\mhollier\.claude
log: .e2e\final.log
work folder: C:\Users\mhollier\AppData\Local\Temp\st-e2e-20261212-020111-21d0

== 1. claude -p in projA: read the outside file, write hello.py
-- claude [1 projA] in C:\Users\mhollier\AppData\Local\Temp\st-e2e-20261212-020111-21d0\projA  --max-turns 6  --allowedTools Read,Write
   prompt: Read the file C:\Users\mhollier\AppData\Local\Temp\st-e2e-20261212-020111-21d0\outside\notes.txt, then create hello.py in the current folder that prints the marker you read. Reply DONE.
   exit 0, 14s, session_id 9f5702ca-46eb-4416-826c-8916319476c0, subtype success, is_error False, turns 3
   reply: DONE
PASS  1. claude -p in projA succeeded  -- subtype success
PASS  1. the sid found by scanning projects/<encode(projA)>/ is the CLI's session id  -- scan ['9f5702ca-46eb-4416-826c-8916319476c0'], CLI 9f5702ca-46eb-4416-826c-8916319476c0
PASS  1. projA\hello.py exists and holds the marker
PASS  1. the transcript has a Read of the outside file  -- Read paths ['C:\\Users\\mhollier\\AppData\\Local\\Temp\\st-e2e-20261212-020111-21d0\\outside\\notes.txt']

== 2. export (cut end, outside folder included)
-- st.py export --session 9f5702ca-46eb-4416-826c-8916319476c0 --cut end --include-external C:\Users\mhollier\AppData\Local\Temp\st-e2e-20261212-020111-21d0\outside --out C:\Users\mhollier\AppData\Local\Temp\st-e2e-20261212-020111-21d0\zip1.zip
   zip: "C:\\Users\\mhollier\\AppData\\Local\\Temp\\st-e2e-20261212-020111-21d0\\zip1.zip"
   bytes: 247768
   files: 3
   cut_mode: "end"
   relocations: [{"old_abs": "C:\\Users\\mhollier\\AppData\\Local\\Temp\\st-e2e-20261212-020111-21d0\\outside", "new_rel": "session-files\\outside"}]
   warnings: []
PASS  2. export ok
PASS  2. the outside folder is relocated  -- [{"old_abs": "C:\\Users\\mhollier\\AppData\\Local\\Temp\\st-e2e-20261212-020111-21d0\\outside", "new_rel": "session-files\\outside"}]
   renamed C:\Users\mhollier\AppData\Local\Temp\st-e2e-20261212-020111-21d0\outside -> C:\Users\mhollier\AppData\Local\Temp\st-e2e-20261212-020111-21d0\outside-away

== 3. move the original transcript out of the way
PASS  3. the original transcript is out of projA's folder  -- C:\Users\mhollier\AppData\Local\Temp\st-e2e-20261212-020111-21d0\moved\A

== 4. import into projB
-- st.py plan --zip C:\Users\mhollier\AppData\Local\Temp\st-e2e-20261212-020111-21d0\zip1.zip --dest C:\Users\mhollier\AppData\Local\Temp\st-e2e-20261212-020111-21d0\projB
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
-- st.py import --zip C:\Users\mhollier\AppData\Local\Temp\st-e2e-20261212-020111-21d0\zip1.zip --dest C:\Users\mhollier\AppData\Local\Temp\st-e2e-20261212-020111-21d0\projB
   import_id: "20261212-020127-902af2"
   status: "new"
   session_action: "install"
   changed: true
   sid: "9f5702ca-46eb-4416-826c-8916319476c0"
   source_sid: "9f5702ca-46eb-4416-826c-8916319476c0"
   resume_folder: "C:\\Users\\mhollier\\AppData\\Local\\Temp\\st-e2e-20261212-020111-21d0\\projB"
   resume_sid: "9f5702ca-46eb-4416-826c-8916319476c0"
   verification: {"ok": true, "errors": []}
   counts: {"project": 2, "claude": 0, "memory": 0, "backups": 0}
   transcript: {"lines_in": 58, "lines_out": 45, "changed": 31, "dropped": 13, "invalid": 0}
   warnings: []
   log: "C:\\Users\\mhollier\\.claude\\session-transfer\\imports\\20261212-020127-902af2\\log.json"
PASS  4. import into projB ok and verified
PASS  4. import status new, action install
PASS  4. resume_folder is projB and resume_sid the sid  -- C:\Users\mhollier\AppData\Local\Temp\st-e2e-20261212-020111-21d0\projB 9f5702ca-46eb-4416-826c-8916319476c0
PASS  4. projB\session-files\outside\notes.txt holds the marker
PASS  4. projB\hello.py was imported
   old projA/outside paths in projB's transcript: 0 outside protected blocks, 0 inside them (thinking etc., left as they are by design)
PASS  4. no old projA/outside path left in projB's transcript outside protected blocks  -- 0

== 5. resume in projB
-- claude [5 projB] in C:\Users\mhollier\AppData\Local\Temp\st-e2e-20261212-020111-21d0\projB  --resume 9f5702ca-46eb-4416-826c-8916319476c0  --max-turns 2
   prompt: Without tools: what marker did the outside file contain, what is your working directory, and where is that outside file now? Give full absolute paths.
   exit 0, 12s, session_id 9f5702ca-46eb-4416-826c-8916319476c0, subtype success, is_error False, turns 1
   reply: - **Marker:** `e2e-marker-20261212-020111-21d0`
          - **Working directory:** `C:\Users\mhollier\AppData\Local\Temp\st-e2e-20261212-020111-21d0\projB`
          - **Outside file:** `C:\Users\mhollier\AppData\Local\Temp\st-e2e-20261212-020111-21d0\projB\session-files\outside\notes.txt`
          
          I only read that file and never moved, copied or edited it, so it is still where I found it. The `outside` folder name is a bit misleading, because by path it sits under the working directory.
          
          I created `hello.py` at `C:\Users\mhollier\AppData\Local\Temp\st-e2e-20261212-020111-21d0\projB\hello.py`. I haven't run it.
PASS  5. the resumed session kept its id  -- 9f5702ca-46eb-4416-826c-8916319476c0
PASS  5. the reply has the marker
PASS  5. the reply names projB as the working directory
PASS  5. the reply names projB\session-files\outside\notes.txt

== 6.1 one more turn in projB
-- claude [6.1 projB] in C:\Users\mhollier\AppData\Local\Temp\st-e2e-20261212-020111-21d0\projB  --resume 9f5702ca-46eb-4416-826c-8916319476c0  --max-turns 3  --allowedTools Read
   prompt: Use the Read tool to read the outside file at its current location and quote its content. Also remember this code word for later: bravo-20261212-020111-21d0. Reply with the file content and the code word.
   exit 0, 12s, session_id 9f5702ca-46eb-4416-826c-8916319476c0, subtype success, is_error False, turns 2
   reply: The file content is:
          
          ```
          e2e-marker-20261212-020111-21d0
          ```
          
          The code word is `bravo-20261212-020111-21d0`. I'm holding it in this conversation and haven't saved it to a file.
PASS  6.1 the resumed session kept its id  -- 9f5702ca-46eb-4416-826c-8916319476c0
PASS  6.1 the session read the outside file at its new path  -- Read paths ['C:\\Users\\mhollier\\AppData\\Local\\Temp\\st-e2e-20261212-020111-21d0\\projB\\session-files\\outside\\notes.txt']
PASS  6.1 the reply quotes the marker and the code word

== 6.2 export from projB
-- st.py export --session 9f5702ca-46eb-4416-826c-8916319476c0 --cut end --out C:\Users\mhollier\AppData\Local\Temp\st-e2e-20261212-020111-21d0\zip2.zip
   zip: "C:\\Users\\mhollier\\AppData\\Local\\Temp\\st-e2e-20261212-020111-21d0\\zip2.zip"
   bytes: 330671
   files: 3
   cut_mode: "end"
   relocations: []
   warnings: []
PASS  6.2 export from projB ok

== 6.3 machine A again: projB's copy moved aside, the original transcript restored to projA
PASS  6.3 only projA's original copy is in place  -- C:\Users\mhollier\AppData\Local\Temp\st-e2e-20261212-020111-21d0\moved\B

== 6.4 import the projB zip into projA
-- st.py plan --zip C:\Users\mhollier\AppData\Local\Temp\st-e2e-20261212-020111-21d0\zip2.zip --dest C:\Users\mhollier\AppData\Local\Temp\st-e2e-20261212-020111-21d0\projA
   session.status: "incoming_extends"
   session.action: "replace"
   session.new_sid: null
   session.live: false
   session.compared: "C:\\Users\\mhollier\\.claude\\projects\\C--Users-mhollier-AppData-Local-Temp-st-e2e-20261212-020111-21d0-projA\\9f5702ca-46eb-4416-826c-8916319476c0.jsonl"
   session.incoming_only: 18
   session.existing_only: 0
   session.existing: 1
   warnings: []
PASS  6.4 plan: status incoming_extends, action replace  -- incoming_extends/replace
-- st.py import --zip C:\Users\mhollier\AppData\Local\Temp\st-e2e-20261212-020111-21d0\zip2.zip --dest C:\Users\mhollier\AppData\Local\Temp\st-e2e-20261212-020111-21d0\projA
   import_id: "20261212-020152-93bbb6"
   status: "incoming_extends"
   session_action: "replace"
   changed: true
   sid: "9f5702ca-46eb-4416-826c-8916319476c0"
   source_sid: "9f5702ca-46eb-4416-826c-8916319476c0"
   resume_folder: "C:\\Users\\mhollier\\AppData\\Local\\Temp\\st-e2e-20261212-020111-21d0\\projA"
   resume_sid: "9f5702ca-46eb-4416-826c-8916319476c0"
   verification: {"ok": true, "errors": []}
   counts: {"project": 1, "claude": 0, "memory": 0, "backups": 1}
   transcript: {"lines_in": 104, "lines_out": 90, "changed": 49, "dropped": 14, "invalid": 0}
   warnings: []
   log: "C:\\Users\\mhollier\\.claude\\session-transfer\\imports\\20261212-020152-93bbb6\\log.json"
PASS  6.4 import into projA ok and verified
PASS  6.5 import status incoming_extends, action replace  -- incoming_extends/replace
PASS  6.5 resume_folder is projA and resume_sid the sid  -- C:\Users\mhollier\AppData\Local\Temp\st-e2e-20261212-020111-21d0\projA 9f5702ca-46eb-4416-826c-8916319476c0
   old projB paths in projA's transcript: 0 outside protected blocks, 0 inside them
PASS  6.5 no old projB path left in projA's transcript outside protected blocks  -- 0

== 6.6 resume in projA
-- claude [6.6 projA] in C:\Users\mhollier\AppData\Local\Temp\st-e2e-20261212-020111-21d0\projA  --resume 9f5702ca-46eb-4416-826c-8916319476c0  --max-turns 2
   prompt: Without tools: what code word did I give you in my most recent earlier message, and what is your working directory? Give the full absolute path.
   exit 0, 11s, session_id 9f5702ca-46eb-4416-826c-8916319476c0, subtype success, is_error False, turns 1
   reply: - **Code word:** `bravo-20261212-020111-21d0`. You gave it in your earlier message that asked me to read the outside file and remember it.
          - **Working directory:** `C:\Users\mhollier\AppData\Local\Temp\st-e2e-20261212-020111-21d0\projA`
PASS  6.6 the resumed session kept its id  -- 9f5702ca-46eb-4416-826c-8916319476c0
PASS  6.6 the reply has the projB turn's code word
PASS  6.6 the reply names projA as the working directory

== 7. import the first zip into projC as a copy
-- st.py plan --zip C:\Users\mhollier\AppData\Local\Temp\st-e2e-20261212-020111-21d0\zip1.zip --dest C:\Users\mhollier\AppData\Local\Temp\st-e2e-20261212-020111-21d0\projC --session-mode copy
   session.status: "existing_extends"
   session.action: "copy"
   session.new_sid: "ef359103-66c7-4d8b-875c-763dee9e4e71"
   session.live: false
   session.compared: "C:\\Users\\mhollier\\.claude\\projects\\C--Users-mhollier-AppData-Local-Temp-st-e2e-20261212-020111-21d0-projA\\9f5702ca-46eb-4416-826c-8916319476c0.jsonl"
   session.incoming_only: 0
   session.existing_only: 24
   session.existing: 1
   warnings: ["existing-other-folder:C:\\Users\\mhollier\\.claude\\projects\\C--Users-mhollier-AppData-Local-Temp-st-e2e-20261212-020111-21d0-projA"]
PASS  7. plan: action copy  -- existing_extends/copy
-- st.py import --zip C:\Users\mhollier\AppData\Local\Temp\st-e2e-20261212-020111-21d0\zip1.zip --dest C:\Users\mhollier\AppData\Local\Temp\st-e2e-20261212-020111-21d0\projC --session-mode copy
   import_id: "20261212-020203-02a1bd"
   status: "existing_extends"
   session_action: "copy"
   changed: true
   sid: "8d92493e-dee3-4f22-9cfe-ad0fe3dfcdaf"
   source_sid: "9f5702ca-46eb-4416-826c-8916319476c0"
   resume_folder: "C:\\Users\\mhollier\\AppData\\Local\\Temp\\st-e2e-20261212-020111-21d0\\projC"
   resume_sid: "8d92493e-dee3-4f22-9cfe-ad0fe3dfcdaf"
   verification: {"ok": true, "errors": []}
   counts: {"project": 2, "claude": 0, "memory": 0, "backups": 0}
   transcript: {"lines_in": 58, "lines_out": 45, "changed": 45, "dropped": 13, "invalid": 0}
   warnings: ["existing-other-folder:C:\\Users\\mhollier\\.claude\\projects\\C--Users-mhollier-AppData-Local-Temp-st-e2e-20261212-020111-21d0-projA"]
   log: "C:\\Users\\mhollier\\.claude\\session-transfer\\imports\\20261212-020203-02a1bd\\log.json"
PASS  7. copy import ok and verified, under a new session id  -- 8d92493e-dee3-4f22-9cfe-ad0fe3dfcdaf
PASS  7. resume_folder is projC and resume_sid the new id  -- C:\Users\mhollier\AppData\Local\Temp\st-e2e-20261212-020111-21d0\projC 8d92493e-dee3-4f22-9cfe-ad0fe3dfcdaf
PASS  7. the copy's transcript carries only the new session id  -- 0 old
-- claude [7 projC] in C:\Users\mhollier\AppData\Local\Temp\st-e2e-20261212-020111-21d0\projC  --resume 8d92493e-dee3-4f22-9cfe-ad0fe3dfcdaf  --max-turns 2
   prompt: Without tools: what marker did the outside file contain?
   exit 0, 10s, session_id 8d92493e-dee3-4f22-9cfe-ad0fe3dfcdaf, subtype success, is_error False, turns 1
   reply: The file contained the marker `e2e-marker-20261212-020111-21d0`. I used that string in `hello.py`, which prints it.
PASS  7. the resumed copy kept its new id  -- 8d92493e-dee3-4f22-9cfe-ad0fe3dfcdaf
PASS  7. the reply recalls the marker

== 8. cleanup
   removed C:\Users\mhollier\.claude\projects\C--Users-mhollier-AppData-Local-Temp-st-e2e-20261212-020111-21d0-projA
   removed C:\Users\mhollier\.claude\projects\C--Users-mhollier-AppData-Local-Temp-st-e2e-20261212-020111-21d0-projB
   removed C:\Users\mhollier\.claude\projects\C--Users-mhollier-AppData-Local-Temp-st-e2e-20261212-020111-21d0-projC
   removed C:\Users\mhollier\.claude\session-env\8d92493e-dee3-4f22-9cfe-ad0fe3dfcdaf
   removed C:\Users\mhollier\.claude\session-env\9f5702ca-46eb-4416-826c-8916319476c0
   removed C:\Users\mhollier\.claude\session-transfer\imports\20261212-020127-902af2
   removed C:\Users\mhollier\.claude\session-transfer\imports\20261212-020152-93bbb6
   removed C:\Users\mhollier\.claude\session-transfer\imports\20261212-020203-02a1bd
   removed empty C:\Users\mhollier\.claude\session-transfer\imports
   removed empty C:\Users\mhollier\.claude\session-transfer
   claude purge: nothing left for C:\Users\mhollier\AppData\Local\Temp\st-e2e-20261212-020111-21d0\projA
   claude purge: nothing left for C:\Users\mhollier\AppData\Local\Temp\st-e2e-20261212-020111-21d0\projB
   claude purge: nothing left for C:\Users\mhollier\AppData\Local\Temp\st-e2e-20261212-020111-21d0\projC
   removed C:\Users\mhollier\AppData\Local\Temp\st-e2e-20261212-020111-21d0
   run session ids: 8d92493e-dee3-4f22-9cfe-ad0fe3dfcdaf, 9f5702ca-46eb-4416-826c-8916319476c0
   removed 11 item(s)
   history.jsonl: 0 line(s) naming the run's sessions, left in place on purpose
PASS  8. cleanup left nothing of the run behind (history.jsonl lines aside)  -- 0 left, 0 problem(s)

SUMMARY: 38/38 checks passed
```
