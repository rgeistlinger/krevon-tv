"""Put a file in place without ever overwriting what's already there.

os.replace() overwrites. Every Krevon writer that places a subtitle next
to a video decided earlier that the slot was free — and a subtitle that
arrived in between (the OpenSubtitles fetcher, a manual fetch, the
operator) was silently replaced by a generated or stale one (review
2026-10-01). link() fails if the name exists, so the check and the move
are one atomic step, on local disks and on the NFS media share alike.
"""
from __future__ import annotations

import errno
import os


def move_no_clobber(src: str, dest: str) -> bool:
    """Move `src` to `dest` unless `dest` exists. True when moved; False
    leaves `src` exactly where it was."""
    if os.name == "nt":
        # Windows' rename refuses an existing name: the check and the move
        # are already one step there, on every filesystem (hard links are
        # NTFS-only and not on a network share).
        try:
            os.rename(src, dest)
        except FileExistsError:
            return False
        return True
    try:
        os.link(src, dest)
    except FileExistsError:
        return False
    except OSError as e:
        if e.errno not in (errno.EPERM, errno.EXDEV, errno.ENOTSUP,
                           errno.EOPNOTSUPP, errno.EMLINK):
            raise
        # A filesystem without hard links: the best non-atomic fallback.
        if os.path.lexists(dest):
            return False
        os.rename(src, dest)
        return True
    os.unlink(src)
    return True
