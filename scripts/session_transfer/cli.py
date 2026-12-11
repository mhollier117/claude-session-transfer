"""The engine's command line: ``python -I scripts\\st.py <command> ...`` (spec 6.2).

A thin layer: parse the arguments, build an Env, call the engine, print one JSON object.

Contract, for the skills that drive it:

- stdout carries exactly one JSON object, UTF-8, and nothing else. Anything the engine prints
  meanwhile goes to stderr.
- Success: ``{"ok": true, ...result}`` and exit code 0.
- Failure: ``{"ok": false, "error": "<ExceptionType>: <message>", "details": <exception.details or null>}``
  and exit code 1. That includes a bad command line (``UsageError``); argparse's own usage message
  and exit code 2 are never used. ``--help`` answers ``{"ok": true, "help": "<text>"}``.
- stderr stays empty, except a traceback with ``--debug``.

Every command takes ``--claude-dir``, ``--home``, ``--staging-root`` (overrides for tests and fake
machines) and ``--debug``. Precedence, highest first:

- ``--claude-dir``: the flag, then ``CLAUDE_CONFIG_DIR``, then ``<home>\\.claude``.
- ``--home``: the flag, then ``%USERPROFILE%``.
- ``--staging-root``: the flag, then ``%LOCALAPPDATA%\\claude-session-transfer\\staging``. It does not
  follow ``--home``; a fake machine passes all three.
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import io
import json
import os
import sys
import traceback
from pathlib import Path

from . import __version__
from .archive import validate_zip
from .env import Env, default_env, lp
from .exporter import ExportOptions, export_dry_run, run_export
from .findzips import find_zips, manifest_summary
from .importer import run_import
from .planner import SESSION_MODES, build_plan, plan_to_dict
from .safetext import require_sid
from .transcript import list_sessions
from .undo import apply_incoming, undo_import

CUT_MODES = ("auto", "last-prompt", "end")
_REPO_KEYS = ("rel", "kind", "head_branch", "origin", "dirty", "included")


class UsageError(Exception):
    """The command line is wrong. details: {"usage": ...} when argparse found the fault."""

    def __init__(self, message: str, usage: str | None = None):
        super().__init__(message)
        self.details = {"usage": usage} if usage else None


class _Parser(argparse.ArgumentParser):
    def error(self, message):  # argparse would print to stderr and exit 2
        raise UsageError(message, self.format_usage().strip())


# --------------------------------------------------------------------------- arguments


def _path(value: str) -> Path:
    return Path(os.path.abspath(value))


def _zip_arg(value: str) -> Path:
    path = _path(value)
    if not os.path.isfile(lp(path)):
        if os.path.isdir(lp(path)):
            raise IsADirectoryError(f"not a zip file, it is a folder: {path}")
        raise FileNotFoundError(f"zip not found: {path}")
    return path


def build_env(args: argparse.Namespace) -> Env:
    """The machine the command runs on: default_env() with the flags applied (precedence in the docstring)."""
    env = default_env()
    home = _path(args.home) if args.home else env.home
    if args.claude_dir:
        claude_dir = _path(args.claude_dir)
    elif args.home and not os.environ.get("CLAUDE_CONFIG_DIR"):
        claude_dir = home / ".claude"
    else:
        claude_dir = env.claude_dir
    staging = _path(args.staging_root) if args.staging_root else env.staging_root
    return dataclasses.replace(env, claude_dir=claude_dir, home=home, staging_root=staging)


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    common.add_argument("--claude-dir", metavar="<dir>", help="Claude config folder (default: CLAUDE_CONFIG_DIR, "
                        "else <home>\\.claude)")
    common.add_argument("--home", metavar="<dir>", help="home folder (default: USERPROFILE)")
    common.add_argument("--staging-root", metavar="<dir>", help="where imports are staged (default: "
                        "%%LOCALAPPDATA%%\\claude-session-transfer\\staging)")
    common.add_argument("--debug", action="store_true", help="print a traceback to stderr when a command fails")

    parser = _Parser(prog="st.py", allow_abbrev=False, description="Export a Claude Code session to a zip, or "
                     "import one. Every command prints one JSON object.")
    parser.add_argument("--version", action="store_true", help="print the version as JSON")
    sub = parser.add_subparsers(dest="command", metavar="<command>")

    def command(name: str, handler, help_text: str) -> argparse.ArgumentParser:
        p = sub.add_parser(name, parents=[common], allow_abbrev=False, help=help_text, description=help_text)
        p.set_defaults(handler=handler)
        return p

    command("version", _cmd_version, "print the version")

    p = command("sessions", _cmd_sessions, "list the sessions of a project folder")
    p.add_argument("--project", required=True, metavar="<dir>", help="the folder the sessions were started in")

    p = command("export", _cmd_export, "export a session to a zip (or, with --dry-run, preview it)")
    p.add_argument("--session", metavar="<sid>", help="session id (default: CLAUDE_CODE_SESSION_ID)")
    p.add_argument("--out", metavar="<zip>", help="zip path or folder (default: the Desktop)")
    p.add_argument("--include-external", action="append", default=[], metavar="<path>",
                   help="a file or folder outside the project to take along; repeatable")
    p.add_argument("--session-only", action="store_true", help="leave the project folder out")
    p.add_argument("--no-node-modules", action="store_true", help="leave node_modules folders out")
    p.add_argument("--no-git", action="store_true", help="leave .git folders out")
    p.add_argument("--skip-unreadable", action="store_true", help="leave out files that cannot be read")
    p.add_argument("--cut", choices=CUT_MODES, default="auto",
                   help="where the transcript ends: before the prompt that asked for the export, or at its end")
    p.add_argument("--dry-run", action="store_true", help="show sizes, warnings and candidates; write nothing")

    command("find", _cmd_find, "list session zips on removable drives, in Downloads and on the Desktop").add_argument(
        "--root", action="append", metavar="<dir>", help="search this folder instead of the usual places; repeatable")

    p = command("inspect", _cmd_inspect, "validate a zip and summarise it")
    p.add_argument("--zip", required=True, metavar="<zip>")
    p.add_argument("--full", action="store_true", help="include the whole manifest")

    p = command("plan", _cmd_plan, "show what an import would do; writes nothing")
    _import_args(p)

    p = command("import", _cmd_import, "import a session zip into a folder")
    _import_args(p)
    p.add_argument("--move-existing", action="store_true",
                   help="move an existing copy of the session from another folder to --dest")

    p = command("apply-incoming", _cmd_apply, "replace originals with the .incoming copies an import wrote")
    p.add_argument("--import", dest="import_id", required=True, metavar="<id>", help="the import id")
    p.add_argument("--files", nargs="+", metavar="<file>", help="only these project-relative files")

    p = command("undo", _cmd_undo, "reverse an import from its log")
    p.add_argument("--import", dest="import_id", required=True, metavar="<id>", help="the import id")
    return parser


def _import_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--zip", required=True, metavar="<zip>")
    p.add_argument("--dest", required=True, metavar="<dir>", help="the project folder to import into")
    p.add_argument("--session-mode", choices=SESSION_MODES, default="auto",
                   help="what to do when the session id is already here (default: auto)")
    p.add_argument("--label", metavar="<name>", help="names the git branches and remote of the import "
                   "(default: the exporter's username)")


# --------------------------------------------------------------------------- commands


def _cmd_version(env: Env, a: argparse.Namespace) -> dict:
    return {"version": __version__}


def _cmd_sessions(env: Env, a: argparse.Namespace) -> dict:
    return {"sessions": list_sessions(env.claude_dir, _path(a.project))}


def _cmd_export(env: Env, a: argparse.Namespace) -> dict:
    sid = a.session or os.environ.get("CLAUDE_CODE_SESSION_ID")
    if not sid:
        raise UsageError("no session: pass --session <id>, or run inside Claude Code "
                         "(CLAUDE_CODE_SESSION_ID is not set)")
    opts = ExportOptions(session_id=sid, out=Path(a.out) if a.out else None,
                         include_external=[_path(p) for p in a.include_external], session_only=a.session_only,
                         no_node_modules=a.no_node_modules, no_git=a.no_git, skip_unreadable=a.skip_unreadable,
                         cut=a.cut)
    return export_dry_run(env, opts) if a.dry_run else run_export(env, opts)


def _cmd_find(env: Env, a: argparse.Namespace) -> dict:
    return {"zips": find_zips(env, [Path(r) for r in a.root] if a.root else None)}


def _count(value) -> int:
    return len(value) if isinstance(value, (list, dict)) else 0


def _cmd_inspect(env: Env, a: argparse.Namespace) -> dict:
    zip_path = _zip_arg(a.zip)
    manifest = validate_zip(zip_path)
    source = manifest.get("source") if isinstance(manifest.get("source"), dict) else {}
    require_sid(source.get("sid"))  # R36: the import would refuse a session id that is not a UUID; so does inspect
    git = manifest.get("git") if isinstance(manifest.get("git"), dict) else {}
    files = [f for f in manifest.get("files", []) if isinstance(f, dict)]
    repos = [{k: r.get(k) for k in _REPO_KEYS} for r in git.get("repos", []) if isinstance(r, dict)]
    out = {
        "zip": str(zip_path),
        "zip_bytes": os.stat(lp(zip_path)).st_size,
        **manifest_summary(manifest),
        "launch_folder": source.get("launch_folder"),
        "project_included": source.get("project_included"),
        "cut_mode": source.get("cut_mode"),
        "tool_version": manifest.get("tool_version"),
        "claude_version": source.get("claude_version"),
        "files": len(files),
        "bytes": sum(f["size"] for f in files),
        "relocations": _count(manifest.get("relocations")),
        "excluded": _count(manifest.get("excluded")),
        "mcp_servers_used": list(manifest.get("mcp_servers_used") or []),
        "git": {"repos": repos, "enclosing": git.get("enclosing")},
        "warnings": list(manifest.get("warnings") or []),
    }
    if a.full:
        out["manifest"] = manifest
    return out


def _cmd_plan(env: Env, a: argparse.Namespace) -> dict:
    return plan_to_dict(build_plan(env, _zip_arg(a.zip), _path(a.dest), session_mode=a.session_mode, label=a.label))


def _cmd_import(env: Env, a: argparse.Namespace) -> dict:
    return run_import(env, _zip_arg(a.zip), _path(a.dest), session_mode=a.session_mode,
                      move_existing=a.move_existing, label=a.label)


def _cmd_apply(env: Env, a: argparse.Namespace) -> dict:
    return apply_incoming(env, a.import_id, a.files)


def _cmd_undo(env: Env, a: argparse.Namespace) -> dict:
    return undo_import(env, a.import_id)


# --------------------------------------------------------------------------- output


def _plain(value):
    """json.dumps default: sets become sorted lists, anything else (a Path, ...) its text."""
    if isinstance(value, (set, frozenset)):
        try:
            return sorted(value)
        except TypeError:
            return list(value)
    return str(value)


def _dumps(obj: dict) -> str:
    return json.dumps(obj, ensure_ascii=False, default=_plain)


def _error_json(e: Exception) -> str:
    details = getattr(e, "details", None)
    try:
        return _dumps({"ok": False, "error": f"{type(e).__name__}: {e}", "details": details})
    except Exception:  # details (or the message) cannot be turned into text
        try:
            return _dumps({"ok": False, "error": f"{type(e).__name__}: {e}", "details": None})
        except Exception:
            return _dumps({"ok": False, "error": type(e).__name__, "details": None})


def _utf8_stdout() -> None:
    """stdout on a pipe uses the ANSI code page (and `python -I` ignores PYTHONIOENCODING)."""
    reconfigure = getattr(sys.stdout, "reconfigure", None)
    if reconfigure is not None:
        try:
            reconfigure(encoding="utf-8", errors="backslashreplace")
        except (OSError, ValueError):
            pass


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    _utf8_stdout()
    debug = "--debug" in argv
    parser = build_parser()
    try:
        help_text = io.StringIO()
        try:
            with contextlib.redirect_stdout(help_text):
                args = parser.parse_args(argv)
        except SystemExit:  # only -h/--help gets here: UsageError replaces every argparse failure
            text, code = _dumps({"ok": True, "help": help_text.getvalue()}), 0
        else:
            if args.version:
                text, code = _dumps({"ok": True, "version": __version__}), 0
            elif args.command is None:
                raise UsageError("no command given", parser.format_usage().strip())
            else:
                with contextlib.redirect_stdout(sys.stderr):  # a stray print must not break the contract
                    result = args.handler(build_env(args), args)
                text, code = _dumps({"ok": True, **result}), 0
    except Exception as e:
        if debug:
            traceback.print_exc()
        text, code = _error_json(e), 1
    sys.stdout.write(text + "\n")
    sys.stdout.flush()
    return code
