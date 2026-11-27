"""The archive of record: one byte-exact copy of every transcript.

Each archived session directory holds `source.jsonl`, a copy of Claude Code's
`.jsonl` transcript exactly as it was on disk; its sha256 is the one in the
manifest, so `lastword verify` can prove the copy intact. Nothing ever
rewrites it: project aliases, titles and every other presentation choice are
applied when rendering, never to this file.

Claude Code only ever appends to a transcript, so a newer snapshot normally
starts with every byte of the older one. When it doesn't — the transcript was
rewritten or truncated — the older copy is kept beside the new one as
`source.<sha256 prefix>.jsonl` rather than overwritten, so no snapshot is
ever lost.

Archives written before 0.1.0 hold `raw.json` instead: the parsed records,
re-serialised. It is kept until a byte-exact copy provably contains every
record in it, then removed.
"""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from typing import Optional

from lastword.parser import read_jsonl_records, read_legacy_records
from lastword.util import fsync_dir, sha256_file

SOURCE_FILENAME = "source.jsonl"
LEGACY_FILENAME = "raw.json"
_CHUNK = 1 << 20


@dataclass
class Snapshot:
    sha256: str
    size: int
    preserved: Optional[str] = None  # filename the previous copy was kept under, if it wasn't a prefix


def transcript_path(session_dir: str) -> Optional[str]:
    """The archived transcript for a session dir: the byte-exact copy if
    there is one, else a legacy raw.json, else None."""
    for name in (SOURCE_FILENAME, LEGACY_FILENAME):
        path = os.path.join(session_dir, name)
        if os.path.isfile(path):
            return path
    return None


def _copy_hashed(src: str, dst: str) -> tuple[str, int]:
    """Copy src to dst, flushed to disk; return the sha256 and size of exactly
    the bytes copied. Hashing the copy, not the source, keeps the checksum
    right even while Claude Code is still appending to the source."""
    h = hashlib.sha256()
    size = 0
    with open(src, "rb") as fin, open(dst, "wb") as fout:
        while True:
            chunk = fin.read(_CHUNK)
            if not chunk:
                break
            h.update(chunk)
            size += len(chunk)
            fout.write(chunk)
        fout.flush()
        os.fsync(fout.fileno())
    return h.hexdigest(), size


def is_prefix(old: str, new: str) -> bool:
    """True if file `new` starts with every byte of file `old`."""
    if os.path.getsize(old) > os.path.getsize(new):
        return False
    with open(old, "rb") as fa, open(new, "rb") as fb:
        while True:
            a = fa.read(_CHUNK)
            if not a:
                return True
            if fb.read(len(a)) != a:
                return False


def snapshot_source(src: str, session_dir: str) -> Snapshot:
    """Archive the current contents of transcript `src` as session_dir/source.jsonl."""
    os.makedirs(session_dir, exist_ok=True)
    dst = os.path.join(session_dir, SOURCE_FILENAME)
    tmp = dst + ".tmp"
    try:
        sha, size = _copy_hashed(src, tmp)
        preserved = None
        if os.path.isfile(dst) and not is_prefix(dst, tmp):
            preserved = f"source.{sha256_file(dst)[:12]}.jsonl"
            os.replace(dst, os.path.join(session_dir, preserved))
        os.replace(tmp, dst)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    fsync_dir(session_dir)
    return Snapshot(sha256=sha, size=size, preserved=preserved)


def drop_redundant_legacy(session_dir: str) -> bool:
    """Remove a legacy raw.json once source.jsonl provably holds all of it.

    raw.json is the parsed records of an earlier snapshot, so it is redundant
    exactly when those records, in order, are how the byte-exact copy's
    records begin. Anything else — a rewritten transcript, an unreadable
    file — keeps it. Returns True if it was removed.
    """
    legacy = os.path.join(session_dir, LEGACY_FILENAME)
    source = os.path.join(session_dir, SOURCE_FILENAME)
    if not (os.path.isfile(legacy) and os.path.isfile(source)):
        return False
    try:
        old = read_legacy_records(legacy)
        new, _ = read_jsonl_records(source)
    except (OSError, ValueError):
        return False
    if new[: len(old)] != old:
        return False
    os.remove(legacy)
    return True


def check_transcript(session_dir: str, entry: dict) -> tuple[str, Optional[str]]:
    """Verify one archived session against its manifest entry.

    Returns (kind, problem): kind is "exact" (source.jsonl), "legacy"
    (raw.json only) or "missing"; problem is None when the copy is sound.
    """
    path = transcript_path(session_dir)
    if path is None:
        return "missing", "no archived transcript (source.jsonl or raw.json)"
    if path.endswith(".jsonl"):
        actual = sha256_file(path)
        if actual == entry.get("sha256"):
            return "exact", None
        live = entry.get("source_path") or ""
        if live and os.path.isfile(live) and sha256_file(live) == actual:
            return "exact", "archived copy is newer than manifest.json (an interrupted run?); run `lastword` to reconcile"
        return "exact", f"checksum mismatch: manifest says {entry.get('sha256', '?')[:12]}, file is {actual[:12]}"
    try:
        read_legacy_records(path)
    except (OSError, ValueError) as exc:
        return "legacy", f"raw.json unreadable: {exc}"
    return "legacy", None


def earlier_copies_missing(session_dir: str, entry: dict) -> list[str]:
    return [name for name in entry.get("earlier_copies") or [] if not os.path.isfile(os.path.join(session_dir, name))]

