# plan.md: claude-session-transfer (living status)

Stdlib-only Python engine (`scripts/session_transfer/`) behind a Claude Code plugin that exports a Claude Code
session to a zip and imports it on another Windows machine. Branch: `build/session-transfer`.

- Spec: `docs/superpowers/specs/2026-12-09-session-transfer-design.md`
- Task briefs and constraints: `.superpowers/sdd/2026-12-10-session-transfer/` (`constraints.md`, `task-N-brief.md`)

## Status

- Current: Task 1 done (package skeleton, `env.py`: `Env`, `default_env`, `java_hash`, `encode_folder_name`,
  `canonical_path`, `lp`, `is_home_or_drive_root`; `tests/conftest.py` `machine(name)` fixture).
- Next: Task 2 (see the sdd folder; path mapping, `pathmap.py`).

## Key decisions

- Windows only, Python 3.12 floor, stdlib only at runtime; pytest is the only dev dependency.
- `encode_folder_name` follows JS semantics per UTF-16 code unit (astral char = two dashes); over 200 units it is
  the first 200 + `-` + base36(abs(java_hash)). Verified against a folder the real CLI created.
- `canonical_path`: on-disk casing for existing components; a missing tail is appended unchanged.
- conftest has an autouse fixture removing `CLAUDE_CODE_SESSION_ID`, `CLAUDE_CONFIG_DIR`, `ST_KEEP_STAGING` (R6).
  Tests never touch the real `%USERPROFILE%\.claude`.
- No GitHub Actions workflow; tests run locally.

## Run tests

- `py -3.14 -m pytest -q`
- Python 3.12 (no pytest installed; `pytest.exe` is blocked by Defender, so use `python -m`):
  `uv run --system-certs --python 3.12 --no-project --with pytest python -m pytest -q -p no:cacheprovider`

## Known issues

- None.
