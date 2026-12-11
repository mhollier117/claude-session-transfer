"""Earlier copies of the same zip (ruling R26), shared by the planner and the importer.

A session that diverged from the zip is imported as a *copy* under a new id. Importing the same
zip again must not make a second copy: it finds the first one through the import logs. An import
log (``<claude>\\session-transfer\\imports\\<import_id>\\log.json``, written by importer.py) holds
``zip_identity`` (the sha256 of the zip's manifest.json bytes), ``source_sid`` (the session id the
zip names), ``session_action``, ``new_sid`` and ``finished``/``undone``.

planner.build_plan calls find_prior_copy, so ``plan`` and ``import`` agree about it.
"""

from __future__ import annotations

import hashlib
import json
import os
import uuid
from dataclasses import dataclass
from pathlib import Path

from . import transcript as tr
from .archive import MANIFEST_NAME, UnsafeZipError, open_member
from .env import Env, lp

IMPORTS = ("session-transfer", "imports")  # under the Claude dir: one folder per import
_LOG_HEAD = 16 * 1024  # zip_identity sits near the top of a log.json
_MAX_MANIFEST = 256 * 1024 * 1024


@dataclass
class PriorCopy:
    sid: str  # the copy's session id
    locations: list[tr.SessionLocation]  # where its transcript is on this machine
    import_id: str  # the import that made it

    def location_in(self, project_dir: Path) -> tr.SessionLocation:
        """The copy that sits in project_dir, else the first one."""
        key = os.path.normcase(os.path.abspath(str(project_dir)))
        for loc in self.locations:
            if os.path.normcase(os.path.abspath(str(loc.project_dir))) == key:
                return loc
        return self.locations[0]


def zip_identity(zip_path: Path) -> str:
    """sha256 of the zip's manifest.json bytes: what makes two zips "the same export"."""
    with open_member(zip_path, MANIFEST_NAME) as f:
        data = f.read(_MAX_MANIFEST + 1)
    if len(data) > _MAX_MANIFEST:
        raise UnsafeZipError(f"{MANIFEST_NAME} is implausibly large")
    return hashlib.sha256(data).hexdigest()


def find_prior_copy(env: Env, identity: str, source_sid: str | None) -> PriorCopy | None:
    """The newest finished, not undone import of this same zip (zip_identity and source_sid) that
    installed the session as a copy whose transcript is still on this machine."""
    if not source_sid:
        return None
    folder = env.claude_dir.joinpath(*IMPORTS)
    try:
        with os.scandir(lp(folder)) as it:
            names = sorted((e.name for e in it if e.is_dir(follow_symlinks=False)), reverse=True)
    except OSError:
        return None
    needle = identity.encode("ascii")
    for name in names:  # import ids start with the time: newest first
        try:
            with open(lp(folder / name / "log.json"), "rb") as f:
                if needle not in f.read(_LOG_HEAD):
                    continue
                f.seek(0)
                log = json.loads(f.read())
        except (OSError, ValueError, RecursionError):
            continue
        if (not isinstance(log, dict) or log.get("zip_identity") != identity
                or log.get("source_sid") != source_sid or log.get("finished") is not True
                or log.get("undone") or log.get("session_action") != "copy"):
            continue
        new_sid = log.get("new_sid")
        try:
            if not isinstance(new_sid, str) or str(uuid.UUID(new_sid)) != new_sid:
                continue
        except ValueError:
            continue
        locations = tr.find_sessions(env.claude_dir, new_sid)
        if locations:
            return PriorCopy(new_sid, locations, name)
    return None
