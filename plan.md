# plan.md: claude-session-transfer (living status)

A Claude Code plugin that hands a session to a coworker as one zip: a stdlib-only Python engine
(`scripts/session_transfer/`, JSON CLI `scripts/st.py`) behind two skills (`skills/session-export`,
`skills/session-import`). Branch: `build/session-transfer`.

- Spec (describes what was built): `docs/superpowers/specs/2026-12-09-session-transfer-design.md`
- Build plan: `docs/superpowers/plans/2026-12-10-session-transfer.md`
- Ledger with every ruling R1 to R52 and its reason: `.superpowers/sdd/2026-12-10-session-transfer/progress.md`
- Final review fix list: `.superpowers/sdd/2026-12-10-session-transfer/final-fix-wave.md`; its report:
  `final-fix-wave-report.md`
- User docs: `README.md`, `docs/user-guide.md`

## Status (2026-12-12)

- All plan tasks done (1 to 15, with 9b and 13b to 13e added during the build), the final whole-branch review
  (Fable: "ready with fixes"), and its fix wave: C1 (export cut for background sessions, R52), I1 to I8 and the
  minor items. Tests pass on 3.14 and 3.12, and the real-data tests pass. The real-CLI end-to-end run
  (`tests/e2e/run_e2e.py`) last passed at 6ac3f92, before the fix wave (which was not allowed to run `claude`);
  re-run it alongside the live walkthrough.
- **Release state:** release candidate on `build/session-transfer`, not merged and not pushed by the fix wave.
- **Last gate (C2):** the plugin and both skills have never been run live. The controller does that with the
  user: install the plugin from a local copy of the branch, export a session, import it on a fake second
  machine or folder, round-trip it back.
- Then: merge to `main` (the GitHub marketplace install reads `main`), push, update `.claude-project`.

## Run the tests

- Python 3.14: `py -3.14 -m pytest -q -p no:cacheprovider`
- Python 3.12 (pytest isn't installed there; `pytest.exe` is blocked by Defender, so always `python -m pytest`):
  `uv run --system-certs --python 3.12 --no-project --with pytest python -m pytest -q -p no:cacheprovider`
- Real data (reads this machine's sessions, recent ones only from copies; slow): set `ST_REAL_SESSIONS=1` and run
  `py -3.14 -m pytest -q -p no:cacheprovider tests/test_realdata.py`.
- Real CLI end to end (writes throwaway entries in the real `~\.claude` and cleans up): `tests/e2e/run_e2e.py`,
  see `docs/e2e-results.md`.
- No GitHub Actions workflow: tests run locally.

## Key decisions (details in the spec and ledger)

- Windows only, Python 3.12 floor, stdlib only at runtime; pytest is the only dev dependency.
- The export cut is the later of the last human prompt before the export invocation and the start of the
  invocation's turn (turnPromptId first); the dry run and result report what it keeps (R33, R37 to R42, R52).
- Zips are untrusted on import: names, sizes, hashes, manifest text and every `.git` are checked or sanitised
  before anything is written (R36, R43 to R45, R48 to R51).
- Nothing is overwritten silently: `.incoming` copies, backups kept under the Claude dir, a write-ahead log, and
  phased undo (R25, R28 to R31).

## Open follow-ups (not blocking the release)

- Import speed: about 30 files a second (antivirus first-read cost). Renaming from staging on the same volume
  instead of copying would roughly halve the opens; deferred by the final review.
- Deferred minors recorded in the ledger (search "minor (deferred)"), for example: hard links to private files
  inside the project are zipped; dry-run candidate guard does many stats per candidate; `find --root .` returns
  relative paths; KeyboardInterrupt bypasses the JSON contract.
- After a hard kill, an import leaves its staging folder and an unfinished log; the import skill tells the user to
  undo, delete the cut-off file it reports, and import again. An engine-side cleanup could make this automatic.
