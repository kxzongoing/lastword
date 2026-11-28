"""Project renames: move a project's sessions to a new folder name.

Claude Code files each session under `<root>/<encoded cwd>/`, so renaming a
project folder splits its history: old sessions stay under the old encoded
name, new ones start under the new one. `move_project` joins them again in
both places that key on the encoded name — the live Claude Code projects dir
and the archive (sessions/ + manifest.json) — and records an alias so every
rendering shows the old path as the new one.

Transcripts themselves are never rewritten: raw records keep the `cwd` they
were recorded with, and the alias is applied only when rendering.
"""

from __future__ import annotations

import filecmp
import json
import os
import re
import shutil
import time

from lastword.manifest import load_manifest, manifest_key, save_manifest
from lastword.store import LEGACY_FILENAME, transcript_path

ALIASES_FILENAME = "project_aliases.json"
# A transcript written to this recently probably belongs to a running session.
ACTIVE_WINDOW_SECONDS = 120
_DERIVED_FILES = ("conversation.md", "conversation.html")


def encode_project_dir(path: str) -> str:
    """Claude Code's project dir name for a cwd: every non-alphanumeric becomes `-`."""
    return re.sub(r"[^A-Za-z0-9]", "-", path)


def load_aliases(output_root: str) -> dict[str, str]:
    path = os.path.join(output_root, ALIASES_FILENAME)
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (json.JSONDecodeError, OSError):
        return {}
    return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}


def save_aliases(output_root: str, aliases: dict[str, str]) -> None:
    path = os.path.join(output_root, ALIASES_FILENAME)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(aliases, f, indent=2, sort_keys=True)
    os.replace(tmp, path)


def resolve_path(path: str | None, aliases: dict[str, str]) -> str | None:
    """Follow aliases (transitively) for `path` or any path under it."""
    if not path or not aliases:
        return path
    for _ in range(len(aliases) + 1):
        for old, new in aliases.items():
            # Paths under the project: `/` on macOS and Linux, `\` on Windows.
            if path == old or (path.startswith(old) and path[len(old)] in "/\\"):
                path = new + path[len(old):]
                break
        else:
            return path
    return path  # alias cycle; stop rather than loop forever


def apply_aliases(session, aliases: dict[str, str]):
    """Show a session's recorded paths under their current project names."""
    if not aliases:
        return session
    session.project_cwd = resolve_path(session.project_cwd, aliases)
    for turn in session.turns:
        turn.cwd = resolve_path(turn.cwd, aliases)
    for tc in session.tool_calls:
        tc.project_cwd = resolve_path(tc.project_cwd, aliases)
    return session


def _record_uuids(path: str) -> set[str] | None:
    """uuids of a transcript's conversation records, or None if unreadable.

    Reads a `.jsonl` transcript (live, or an archived source.jsonl) or a
    legacy archived `raw.json` record array.
    """
    try:
        with open(path, "r", encoding="utf-8") as f:
            if path.endswith(".jsonl"):
                records = [json.loads(line) for line in f if line.strip()]
            else:
                records = json.load(f)
        return {rec["uuid"] for rec in records if rec.get("uuid")}
    except (OSError, ValueError, AttributeError, TypeError):
        return None


def _is_transcript(path: str | None) -> bool:
    return bool(path) and (path.endswith(".jsonl") or os.path.basename(path) == LEGACY_FILENAME)


def _superseded(src: str | None, dst: str | None) -> bool:
    """True if transcript `src` holds no conversation record missing from `dst`.

    A session that was running during a move keeps its original path, and on
    exit Claude Code appends a few bookkeeping records (last prompt, title,
    cost) there, recreating a stub of the old file. Everything that matters
    is already in the moved copy.
    """
    if not (_is_transcript(src) and _is_transcript(dst)):
        return False
    src_ids, dst_ids = _record_uuids(src), _record_uuids(dst)
    return src_ids is not None and dst_ids is not None and src_ids <= dst_ids


def _plan_source_moves(src_dir: str, dst_dir: str):
    """Pair every file under src_dir with its destination, sorted into
    (moves, redundant, conflicts). Redundant files are identical to, or a
    leftover stub of, a file already at the destination; conflicts exist
    there with content of their own."""
    moves, redundant, conflicts = [], [], []
    for dirpath, _, filenames in os.walk(src_dir):
        for fname in filenames:
            src = os.path.join(dirpath, fname)
            dst = os.path.join(dst_dir, os.path.relpath(src, src_dir))
            if not os.path.exists(dst):
                moves.append((src, dst))
            elif os.path.isfile(dst) and (filecmp.cmp(src, dst, shallow=False) or _superseded(src, dst)):
                redundant.append((src, dst))
            else:
                conflicts.append((src, dst))
    return moves, redundant, conflicts


def _pid_alive(pid: int) -> bool:
    if os.name == "nt":
        return _pid_alive_windows(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # exists, owned by someone else
    except (OSError, ValueError):
        return False
    return True


def _pid_alive_windows(pid: int) -> bool:
    """Windows has no signal 0: os.kill(pid, 0) there terminates the process.
    Open it with query-only rights and read its exit code instead."""
    import ctypes
    from ctypes import wintypes

    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    STILL_ACTIVE = 259
    ERROR_ACCESS_DENIED = 5

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel32.CloseHandle.restype = wintypes.BOOL

    if pid <= 0:
        return False
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return ctypes.get_last_error() == ERROR_ACCESS_DENIED  # exists, owned by someone else
    try:
        code = wintypes.DWORD()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return True  # it exists; assume running rather than move its files
        return code.value == STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


def _running_sessions(root: str) -> set[str]:
    """Session ids Claude Code reports as running, best effort.

    Claude Code registers each live process in `<claude home>/sessions/<pid>.json`
    (`pid`, `sessionId`, `cwd`). The format is internal and may change, so
    anything unexpected is ignored rather than trusted.
    """
    registry = os.path.join(os.path.dirname(root), "sessions")
    running = set()
    try:
        names = os.listdir(registry)
    except OSError:
        return running
    for name in names:
        if not name.endswith(".json"):
            continue
        try:
            with open(os.path.join(registry, name), "r", encoding="utf-8") as f:
                entry = json.load(f)
            if _pid_alive(int(entry["pid"])) and entry.get("sessionId"):
                running.add(str(entry["sessionId"]))
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return running


def _active_sessions(root: str, src_dir: str) -> list[str]:
    """Transcripts under src_dir that look like a session still in use: owned
    by a running Claude Code process, or written to in the last few minutes."""
    running = _running_sessions(root)
    cutoff = time.time() - ACTIVE_WINDOW_SECONDS
    active = []
    for dirpath, _, filenames in os.walk(src_dir):
        for fname in filenames:
            path = os.path.join(dirpath, fname)
            if fname.endswith(".jsonl") and (fname[: -len(".jsonl")] in running or os.path.getmtime(path) >= cutoff):
                active.append(path)
    return active


def _remove_empty_dirs(top: str) -> None:
    for dirpath, _, _ in sorted(os.walk(top), key=lambda w: -len(w[0])):
        try:
            os.rmdir(dirpath)
        except OSError:
            pass  # not empty


def move_project(
    root: str,
    output: str,
    old_path: str,
    new_path: str,
    *,
    archive_only: bool = False,
    dry_run: bool = False,
    force: bool = False,
    log=print,
) -> int:
    old_path = os.path.abspath(os.path.expanduser(old_path))
    new_path = os.path.abspath(os.path.expanduser(new_path))
    old_dir, new_dir = encode_project_dir(old_path), encode_project_dir(new_path)
    if old_dir == new_dir:
        log(f"[error] {old_path} and {new_path} map to the same project dir ({old_dir}); nothing to move")
        return 1

    src_dir, dst_dir = os.path.join(root, old_dir), os.path.join(root, new_dir)
    sessions_dir = os.path.join(output, "sessions")
    manifest = load_manifest(output)
    sessions = manifest["sessions"]
    archived = sorted(k for k in sessions if k.rpartition("/")[0] == old_dir)
    has_source = not archive_only and os.path.isdir(src_dir)

    if not archived and not has_source:
        log(f"[error] no sessions found for {old_path}")
        log(f"        looked for {src_dir}" + ("" if archive_only else " and archived sessions under that name"))
        return 1

    # --- plan, and refuse before touching anything if the move is unsafe ---
    moves, redundant, conflicts = _plan_source_moves(src_dir, dst_dir) if has_source else ([], [], [])
    if conflicts:
        log("[error] these files already exist at the destination with different content:")
        for src, dst in conflicts:
            log(f"        {src}\n     -> {dst}")
        log("        Resolve them by hand, then run move-project again.")
        return 1
    active = _active_sessions(root, src_dir) if has_source else []
    if active and not force:
        level = "[warn]" if dry_run else "[error]"
        log(f"{level} a Claude Code session still looks active in this project (running, or written to")
        log(f"        in the last {ACTIVE_WINDOW_SECONDS // 60} minutes):")
        for path in active:
            log(f"        {path}")
        log("        Close it and try again, or pass --force.")
        if not dry_run:
            return 1

    archive_moves, archive_stubs, archive_kept = [], [], []
    for key in archived:
        session_id = key.rpartition("/")[2]
        src = os.path.join(sessions_dir, old_dir, session_id)
        dst = os.path.join(sessions_dir, new_dir, session_id)
        new_key = manifest_key(new_dir, session_id)
        if new_key not in sessions and not os.path.exists(dst):
            archive_moves.append((key, new_key, src, dst))
        elif _superseded(transcript_path(src), transcript_path(dst)):
            archive_stubs.append((key, src))
        else:
            # Both copies hold records of their own: keep both. The exporter
            # indexes each session id once, from the most complete copy.
            archive_kept.append(key)

    log(f"Project:  {old_path}\n      ->  {new_path}")
    if has_source:
        log(f"Claude Code files: {len(moves)} to move, {len(redundant)} already present ({src_dir} -> {dst_dir})")
        for src, dst in redundant:
            if not filecmp.cmp(src, dst, shallow=False):
                log(f"        leftover stub, its conversation is already at the new name: {os.path.basename(src)}")
    elif not archive_only:
        log(f"Claude Code files: none ({src_dir} does not exist)")
    log(
        f"Archived sessions: {len(archive_moves)} to move, {len(archive_stubs)} leftover stubs to remove, "
        f"{len(archive_kept)} kept under both names"
    )
    if dry_run:
        log("\nDry run: nothing changed.")
        return 0

    # --- apply. Every intermediate state is safe to re-run or export from:
    # the exporter dedupes by session id, so a session briefly present
    # under both names is still indexed once. ---
    aliases = load_aliases(output)
    aliases.pop(new_path, None)  # moving back undoes the earlier alias
    aliases[old_path] = new_path
    save_aliases(output, aliases)

    for key, new_key, src, dst in archive_moves:
        if os.path.isdir(src):
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            os.rename(src, dst)
            for name in _DERIVED_FILES:  # re-rendered on the next export, under the new name
                derived = os.path.join(dst, name)
                if os.path.isfile(derived):
                    os.remove(derived)
        entry = dict(sessions.pop(key))
        source_path = entry.get("source_path") or ""
        if source_path.startswith(src_dir + os.sep):
            entry["source_path"] = dst_dir + source_path[len(src_dir):]
        sessions[new_key] = entry
    for key, _ in archive_stubs:
        del sessions[key]
    save_manifest(output, manifest)
    for _, src in archive_stubs:
        shutil.rmtree(src, ignore_errors=True)
    _remove_empty_dirs(os.path.join(sessions_dir, old_dir))

    for src, dst in moves:
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.move(src, dst)
    for src, _ in redundant:
        os.remove(src)
    if has_source:
        _remove_empty_dirs(src_dir)

    log("\nDone. Run `lastword` to rebuild the archive under the new name.")
    return 0
