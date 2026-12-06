"""An exclusive lock between processes on a lock file, on every system:
flock on Linux and the Mac, msvcrt.locking on Windows (which has no
fcntl; found running the server natively on Windows, 2026-11-30)."""
from __future__ import annotations

import contextlib
import os
import sys
import time


@contextlib.contextmanager
def exclusive(lock_path: str):
    """Hold an exclusive lock on `lock_path` (created if missing) for the
    with block. Raises OSError if the lock file can't be opened; a lock
    that can't be taken is not fatal (the block runs unlocked), as with
    the flock calls this replaces."""
    os.makedirs(os.path.dirname(lock_path) or ".", exist_ok=True)
    with open(lock_path, "a+b") as lk:
        locked = _lock(lk)
        try:
            yield
        finally:
            if locked:
                _unlock(lk)


if sys.platform == "win32":
    import msvcrt

    def _lock(f) -> bool:
        # LK_LOCK retries for about 10 seconds, then raises; keep trying
        # for a minute in all before running unlocked.
        f.seek(0)
        deadline = time.monotonic() + 60
        while True:
            try:
                msvcrt.locking(f.fileno(), msvcrt.LK_LOCK, 1)
                return True
            except OSError:
                if time.monotonic() >= deadline:
                    return False

    def _unlock(f) -> None:
        try:
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
else:
    import fcntl

    def _lock(f) -> bool:
        try:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX)
            return True
        except OSError:
            return False

    def _unlock(f) -> None:
        try:
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
