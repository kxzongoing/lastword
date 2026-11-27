"""Archive automatically whenever a Claude Code session ends.

`lastword hook install` adds a SessionEnd hook to Claude Code's user
settings. When a session ends, Claude Code runs `lastword hook run`, which
starts a full archive run in the background and returns at once, so ending a
session never waits on lastword. Background runs take turns on the archive
lock, and their output goes to `hook.log` in the archive home.

The hook only fires when a session ends normally; a killed terminal or a
crash skips it. A daily scheduled run is still the backstop.

settings.json is edited carefully: everything else in it is kept as it was,
a backup is written first, and only the hook entry lastword added is ever
changed or removed.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys

from lastword.manifest import ArchiveError
from lastword.util import atomic_write_text, now_iso

EVENT = "SessionEnd"
RUN_ARGS = ("hook", "run")
# Seconds Claude Code may spend on the hook. SessionEnd hooks share a
# 1.5-second budget unless a hook asks for more; `hook run` only starts a
# background process, so this is just headroom for a slow Python start.
HOOK_TIMEOUT = 5
# How long a background run waits for an earlier one to release the archive.
BACKGROUND_LOCK_WAIT = 900
LOG_FILENAME = "hook.log"
LOG_MAX_BYTES = 1 << 20


def claude_settings_path() -> str:
    config_dir = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join("~", ".claude")
    return os.path.join(os.path.abspath(os.path.expanduser(config_dir)), "settings.json")


def lastword_executable() -> str:
    """Absolute path of the `lastword` command Claude Code should run.

    Hooks run in whatever project the session was in, so `python -m
    lastword` from a checkout wouldn't be importable there; the installed
    command is required.
    """
    argv0 = sys.argv[0] if sys.argv else ""
    if os.path.splitext(os.path.basename(argv0))[0] == "lastword" and os.path.isfile(argv0) and not is_temporary(argv0):
        return os.path.abspath(argv0)
    found = shutil.which("lastword")
    if found and not is_temporary(found):
        return os.path.abspath(found)
    how = "through `uvx` or `pipx run`, which delete their environment later" if is_temporary(argv0) else ""
    raise ArchiveError(
        "can't find an installed `lastword` command for Claude Code to run"
        + (f" (this one is running {how})" if how else "")
        + ". Install it first (`uv tool install lastword-cc` or `pipx install lastword-cc`), "
        "then run `lastword hook install` again."
    )


def is_temporary(path: str) -> bool:
    """True for a lastword run by `uvx` / `pipx run`: those environments live
    in a cache that gets cleaned, so a hook pointing there would break."""
    if not path:
        return False
    path = os.path.realpath(path)
    caches = [os.environ.get("UV_CACHE_DIR"), os.path.join("~", ".cache", "uv"), os.path.join("~", "Library", "Caches", "uv")]
    for cache in filter(None, caches):
        cache = os.path.realpath(os.path.expanduser(cache))
        if path.startswith(cache + os.sep):
            return True
    parts = path.split(os.sep)
    return any(p.startswith("archive-v") for p in parts) or ("pipx" in parts and ".cache" in parts)


def hook_command(executable: str, home: str) -> str:
    args = [executable, *RUN_ARGS, "--home", home]
    if os.name == "nt":
        return subprocess.list2cmdline(args)
    return " ".join(shlex.quote(a) for a in args)


def _is_ours(hook: object) -> bool:
    if not isinstance(hook, dict) or hook.get("type") != "command":
        return False
    try:
        args = shlex.split(str(hook.get("command", "")), posix=os.name != "nt")
    except ValueError:
        return False
    return (
        len(args) >= 3
        and os.path.splitext(os.path.basename(args[0].strip('"')))[0] == "lastword"
        and tuple(args[1:3]) == RUN_ARGS
    )


def load_settings(path: str) -> dict:
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError) as exc:
        raise ArchiveError(f"cannot read {path}: {exc}; left it unchanged") from exc
    if not isinstance(data, dict):
        raise ArchiveError(f"{path} is not a JSON object; left it unchanged")
    return data


def installed_commands(settings: dict) -> list[str]:
    groups = (settings.get("hooks") or {}).get(EVENT) or []
    return [
        h["command"]
        for g in groups if isinstance(g, dict)
        for h in g.get("hooks") or [] if _is_ours(h)
    ]


def _without_ours(settings: dict) -> dict:
    """settings with lastword's hook entries removed, and any group, event
    or `hooks` key left empty by that removal dropped too."""
    hooks = settings.get("hooks")
    if not isinstance(hooks, dict) or not isinstance(hooks.get(EVENT), list):
        return settings
    groups = []
    for group in hooks[EVENT]:
        if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
            groups.append(group)
            continue
        kept = [h for h in group["hooks"] if not _is_ours(h)]
        if kept:
            groups.append({**group, "hooks": kept})
        elif len(kept) == len(group["hooks"]):
            groups.append(group)  # an empty group we didn't create; leave it
    hooks = dict(hooks)
    if groups:
        hooks[EVENT] = groups
    else:
        del hooks[EVENT]
    settings = dict(settings)
    if hooks:
        settings["hooks"] = hooks
    else:
        del settings["hooks"]
    return settings


def _write_settings(path: str, after: dict) -> str | None:
    """Write `after`, backing up the current file first. Returns the backup path."""
    backup = None
    if os.path.exists(path):
        backup = path + ".lastword-backup"
        shutil.copy2(path, backup)
        mode = os.stat(path).st_mode & 0o777
    else:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        mode = 0o600
    atomic_write_text(path, json.dumps(after, indent=2, ensure_ascii=False) + "\n")
    os.chmod(path, mode)
    return backup


def install(path: str, command: str, *, dry_run: bool = False, log=print) -> int:
    settings = load_settings(path)
    current = installed_commands(settings)
    if current == [command]:
        log(f"The hook is already installed in {path}:\n  {command}")
        return 0

    updated = _without_ours(settings)
    hooks = dict(updated.get("hooks") or {})
    if not isinstance(updated.get("hooks", {}), dict) or not isinstance(hooks.get(EVENT, []), list):
        raise ArchiveError(f"{path} has a `hooks` setting lastword doesn't recognise; left it unchanged")
    hooks[EVENT] = [*hooks.get(EVENT, []), {"hooks": [{"type": "command", "command": command, "timeout": HOOK_TIMEOUT}]}]
    updated = {**updated, "hooks": hooks}

    verb = "Would replace" if current and dry_run else "Would add" if dry_run else "Replaced" if current else "Added"
    if dry_run:
        log(f"{verb} a {EVENT} hook in {path}:\n  {command}\n\nDry run: nothing changed.")
        return 0
    backup = _write_settings(path, updated)
    log(f"{verb} a {EVENT} hook in {path}:\n  {command}")
    if backup:
        log(f"Your previous settings are saved as {backup}")
    log("From now on every Claude Code session is archived when it ends; output goes to "
        f"{LOG_FILENAME} in the archive home. `lastword hook uninstall` removes it.")
    return 0


def uninstall(path: str, *, dry_run: bool = False, log=print) -> int:
    settings = load_settings(path)
    if not installed_commands(settings):
        log(f"No lastword hook in {path}; nothing to remove.")
        return 0
    if dry_run:
        log(f"Would remove the lastword {EVENT} hook from {path}.\n\nDry run: nothing changed.")
        return 0
    backup = _write_settings(path, _without_ours(settings))
    log(f"Removed the lastword {EVENT} hook from {path}.")
    if backup:
        log(f"Your previous settings are saved as {backup}")
    return 0


def status(path: str, home: str, log=print) -> int:
    commands = installed_commands(load_settings(path))
    if not commands:
        log(f"Not installed ({path} has no lastword hook). Add it with `lastword hook install`.")
        return 0
    for command in commands:
        log(f"Installed in {path}:\n  {command}")
        exe = shlex.split(command, posix=os.name != "nt")[0]
        if not os.path.isfile(exe):
            log(f"[warn] {exe} no longer exists; run `lastword hook install` again to repair it")
    log_path = os.path.join(home, LOG_FILENAME)
    if os.path.isfile(log_path):
        with open(log_path, "r", encoding="utf-8", errors="replace") as f:
            tail = f.readlines()[-6:]
        log(f"\nLast lines of {log_path}:\n" + "".join("  " + line for line in tail).rstrip())
    return 0


def _open_log(home: str):
    os.makedirs(home, mode=0o700, exist_ok=True)
    path = os.path.join(home, LOG_FILENAME)
    try:
        if os.path.getsize(path) > LOG_MAX_BYTES:
            os.replace(path, path + ".1")
    except OSError:
        pass
    return open(path, "a", encoding="utf-8")


def run(home: str, stdin=None) -> int:
    """Called by Claude Code when a session ends: start a background archive
    run and return straight away. It never fails the hook — a problem is
    written to hook.log instead of interrupting the user's exit."""
    stdin = sys.stdin if stdin is None else stdin
    try:
        try:
            event = json.loads(stdin.read() or "{}")
        except (OSError, ValueError):
            event = {}
        session = event.get("session_id", "?") if isinstance(event, dict) else "?"
        reason = event.get("reason", "?") if isinstance(event, dict) else "?"
        log = _open_log(home)
        with log:
            log.write(f"\n[{now_iso()}] session {session} ended ({reason}); archiving in the background\n")
            log.flush()
            args = [sys.executable, "-m", "lastword", "archive", "--quiet", "--home", home,
                    "--wait", str(BACKGROUND_LOCK_WAIT)]
            options = {"stdin": subprocess.DEVNULL, "stdout": log, "stderr": log, "close_fds": True}
            if os.name == "nt":
                options["creationflags"] = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
            else:
                options["start_new_session"] = True  # outlive Claude Code's exit
            subprocess.Popen(args, **options)
    except Exception as exc:  # noqa: BLE001 - never break the user's exit
        try:
            with _open_log(home) as log:
                log.write(f"[{now_iso()}] [error] could not start the archive run: {exc}\n")
        except OSError:
            pass
    return 0
