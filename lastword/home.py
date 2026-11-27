"""Where the archive lives, and keeping two runs from writing it at once.

The archive home is chosen in this order, first match wins:

  1. --home DIR
  2. the LASTWORD_HOME environment variable
  3. the current directory, if it already holds a lastword archive — so a
     git checkout that has been archiving into itself keeps doing so
  4. ~/.lastword

The archive holds whatever was said in your sessions, credentials pasted
into prompts included, so the home directory is kept private to your user
(0700) and everything is written with a 0077 umask.
"""

from __future__ import annotations

import os
import stat
import sys
import time
from contextlib import contextmanager

from lastword.manifest import ArchiveError, read_manifest_version

DEFAULT_HOME = "~/.lastword"
HOME_ENV = "LASTWORD_HOME"
LOCK_FILENAME = ".lastword.lock"
LOCK_WAIT_SECONDS = 60.0


class ArchiveBusy(ArchiveError):
    pass


def _abs(path: str) -> str:
    return os.path.abspath(os.path.expanduser(path))


def is_archive(path: str) -> bool:
    """True if `path` holds a lastword manifest. Other tools' manifest.json
    files (a browser extension's, say) don't count."""
    version = read_manifest_version(path)
    if version is None:
        return False
    if version == 0:
        # A version-0 manifest is a bare mapping; `{}` alone proves nothing.
        return os.path.isdir(os.path.join(path, "sessions"))
    return True


def resolve_home(arg: str | None = None, *, use_cwd: bool = True) -> tuple[str, str]:
    """(archive home, where that choice came from)."""
    if arg:
        return _abs(arg), "--home"
    env = os.environ.get(HOME_ENV)
    if env:
        return _abs(env), HOME_ENV
    if use_cwd:
        cwd = os.getcwd()
        if is_archive(cwd):
            return cwd, "current directory"
    return _abs(DEFAULT_HOME), "default"


def check_home(home: str, root: str) -> None:
    """Refuse an archive home inside Claude Code's projects dir: the archive's
    own transcript copies would be scanned as sessions on the next run."""
    home_real, root_real = os.path.realpath(home), os.path.realpath(root)
    if home_real == root_real or home_real.startswith(root_real + os.sep):
        raise ArchiveError(f"archive home {home} is inside {root}; choose a home outside Claude Code's projects dir")


def prepare_home(home: str, log=print) -> None:
    """Create the archive home, private to this user."""
    os.makedirs(home, mode=0o700, exist_ok=True)
    if os.name != "posix":
        return
    mode = stat.S_IMODE(os.stat(home).st_mode)
    if mode & 0o077:
        os.chmod(home, 0o700)
        log(f"[note] made {home} private to your user (was {mode:o}, now 700): it holds your transcripts")


def _try_lock(fd: int) -> bool:
    try:
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


def _unlock(fd: int) -> None:
    try:
        if os.name == "nt":
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass


def _holder(path: str) -> str:
    try:
        with open(path, "r", encoding="utf-8") as f:
            pid = f.read().strip()
    except OSError:
        return ""
    return f" (pid {pid})" if pid.isdigit() else ""


@contextmanager
def archive_lock(home: str, wait: float = LOCK_WAIT_SECONDS):
    """Hold the archive's lock for the duration of the block.

    A scheduled run and a session-end hook can fire together; the second one
    waits for the first instead of both writing manifest.json. The OS drops
    the lock if its holder dies, so a crash never leaves the archive locked.
    """
    path = os.path.join(home, LOCK_FILENAME)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        deadline = time.monotonic() + wait
        announced = False
        while not _try_lock(fd):
            if time.monotonic() >= deadline:
                raise ArchiveBusy(f"another lastword run is using {home}{_holder(path)}; try again when it finishes")
            if not announced:
                print(f"[note] waiting for another lastword run to finish with {home}{_holder(path)}", file=sys.stderr)
                announced = True
            time.sleep(0.25)
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            os.write(fd, f"{os.getpid()}\n".encode())
            os.ftruncate(fd, os.lseek(fd, 0, os.SEEK_CUR))
        except OSError:
            pass  # the pid is only for the busy message
        try:
            yield
        finally:
            _unlock(fd)
    finally:
        os.close(fd)
