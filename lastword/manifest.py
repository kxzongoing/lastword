"""manifest.json: the archive's table of contents.

Layout (archive_version 1):

    {
      "archive_version": 1,
      "created_by": "lastword 0.1.0",
      "updated_by": "lastword 0.1.0",
      "sessions": {
        "<project dir>/<session id>": {
          "sha256": ..., "size": ..., "mtime": ..., "source_path": ...,
          "exported_at": ..., "render_version": ...,
          "earlier_copies": [...]          # only if a transcript was ever rewritten
        }
      }
    }

Archives written before versioning (version 0) were a bare mapping of
session keys to entries. They are upgraded in memory on load; the first save
afterwards keeps the original file as `manifest.v0.bak.json`.

A manifest written by a newer lastword than this one is refused rather than
guessed at, so an old install (say, a cron job on a different Python) can't
quietly damage an archive it doesn't understand.
"""

from __future__ import annotations

import json
import os
import shutil
from typing import Any, Optional

from lastword import __version__
from lastword.util import atomic_write_text

MANIFEST_FILENAME = "manifest.json"
ARCHIVE_VERSION = 1


class ArchiveError(Exception):
    """A problem with the archive the user has to know about; the CLI prints
    the message and exits non-zero."""


class ArchiveTooNew(ArchiveError):
    pass


def new_manifest() -> dict[str, Any]:
    return {
        "archive_version": ARCHIVE_VERSION,
        "created_by": f"lastword {__version__}",
        "sessions": {},
    }


def manifest_version(data: Any) -> Optional[int]:
    """The archive_version of parsed manifest data, or None if it isn't a
    lastword manifest at all."""
    if not isinstance(data, dict):
        return None
    if "archive_version" in data:
        version = data["archive_version"]
        if isinstance(version, int) and isinstance(data.get("sessions"), dict):
            return version
        return None
    # Version 0: every value is a session entry.
    if all(isinstance(v, dict) and "sha256" in v for v in data.values()):
        return 0
    return None


def read_manifest_version(output_root: str) -> Optional[int]:
    """archive_version of the manifest in `output_root`; None if there is no
    readable lastword manifest there. Never raises."""
    path = os.path.join(output_root, MANIFEST_FILENAME)
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    return manifest_version(data)


def _migrate_0_to_1(data: dict[str, Any]) -> dict[str, Any]:
    # render_version 0 marks every page as rendered by a pre-versioning
    # build, so the next run re-renders each once with the current code.
    return {
        "archive_version": 1,
        "created_by": "lastword (before 0.1.0)",
        "sessions": {key: {**entry, "render_version": 0} for key, entry in data.items()},
    }


MIGRATIONS = {0: _migrate_0_to_1}


def load_manifest(output_root: str) -> dict[str, Any]:
    """Load the manifest, upgraded to ARCHIVE_VERSION; a fresh one if none exists.

    A manifest that exists but can't be read raises instead of being treated
    as empty: an empty manifest would drop every archived session from the
    index, and the next save would make that permanent.
    """
    path = os.path.join(output_root, MANIFEST_FILENAME)
    if not os.path.exists(path):
        return new_manifest()
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError) as exc:
        raise ArchiveError(
            f"cannot read {path}: {exc}\n"
            f"        Nothing was changed. Restore it from a backup (or a {MANIFEST_FILENAME}.tmp / "
            f"manifest.v*.bak.json next to it) and run again."
        ) from exc

    version = manifest_version(data)
    if version is None:
        raise ArchiveError(f"{path} is not a lastword manifest; refusing to use {output_root} as an archive")
    if version > ARCHIVE_VERSION:
        raise ArchiveTooNew(
            f"{path} was written by a newer lastword (archive version {version}; this is "
            f"lastword {__version__}, which understands up to {ARCHIVE_VERSION}). Upgrade lastword to use it."
        )
    while version < ARCHIVE_VERSION:
        data = MIGRATIONS[version](data)
        version += 1
    return data


def save_manifest(output_root: str, manifest: dict[str, Any]) -> None:
    path = os.path.join(output_root, MANIFEST_FILENAME)
    on_disk = read_manifest_version(output_root)
    if on_disk is not None and on_disk < ARCHIVE_VERSION:
        backup = os.path.join(output_root, f"manifest.v{on_disk}.bak.json")
        if not os.path.exists(backup):
            shutil.copy2(path, backup)
    manifest["archive_version"] = ARCHIVE_VERSION
    manifest["updated_by"] = f"lastword {__version__}"
    atomic_write_text(path, json.dumps(manifest, indent=2, sort_keys=True))


def manifest_key(project_dir: str, session_id: str) -> str:
    return f"{project_dir}/{session_id}"
