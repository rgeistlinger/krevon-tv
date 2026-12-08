"""Catalog rows whose file is gone are removed (2026-12-07).

A station built from its own folders rebuilds its catalog by adding new
files and refreshing the ones it finds; nothing removed the rows of
files that went away (deleted, quarantined, renamed outside Krevon, old
Coming Up cards). On one server they had grown to 45,856 rows in seven
months, and a schedule could still pick one of them.

`prune_gone` removes them: after a station's folder build (that
station's rows) and once at a master's start (every station's). Only
database rows go; no file is ever touched.

A drive that is not mounted makes every file on it look gone, and its
catalog must never be wiped for that. So a file only counts as gone
when the folder it would be in can be reached: the nearest folder above
it that exists must have something in it (an unmounted share's mount
point is empty) and must not be where drives are mounted (/Volumes on a
Mac, where an unmounted drive's folder disappears; /mnt, /media, the
root). And a station whose rows look more than
half gone (past a few) is left alone and logged: that is a drive
problem, not a clean-up.
"""
from __future__ import annotations

import logging
import os
from typing import Dict, List, Optional

_log = logging.getLogger("Krevon.catalog_prune")

BATCH = 500
# A station with more rows than this that looks more than half gone is
# left alone (a drive problem).
FEW = 20
# Where drives are mounted: a file whose nearest existing folder is one
# of these is on a drive that is not there.
MOUNT_PARENTS = {"/", "/Volumes", "/mnt", "/media", "/run/media"}


def _reachable_dir(path: str, seen: Dict[str, bool]) -> bool:
    """Whether the nearest existing folder above `path` holds anything."""
    d = os.path.dirname(path)
    while d and d not in seen:
        if d in MOUNT_PARENTS or os.path.dirname(d) in ("/run/media",):
            return False
        if os.path.isdir(d):
            try:
                with os.scandir(d) as it:
                    seen[d] = any(True for _ in it)
            except OSError:
                seen[d] = False
            return seen[d]
        parent = os.path.dirname(d)
        if parent == d:
            return False
        d = parent
    return seen.get(d, False)


def gone_rows(db, station: Optional[str] = None) -> Dict[str, List[int]]:
    """{station: [row ids]} of the rows whose file is gone, per station,
    leaving out any station that looks like a drive problem."""
    where, args = "realpath IS NOT NULL AND realpath != ''", ()
    if station is not None:
        where += " AND station = ?"
        args = (station,)
    totals: Dict[str, int] = {}
    gone: Dict[str, List[int]] = {}
    seen: Dict[str, bool] = {}
    exists: Dict[str, bool] = {}
    for rid, st, rp in db.execute(f"SELECT id, station, realpath FROM catalog_entries WHERE {where}", args):
        totals[st] = totals.get(st, 0) + 1
        there = exists.get(rp)
        if there is None:
            there = exists[rp] = os.path.exists(rp) or not _reachable_dir(rp, seen)
        if not there:
            gone.setdefault(st, []).append(rid)
    for st in list(gone):
        if len(gone[st]) > FEW and len(gone[st]) * 2 > totals[st]:
            _log.warning("catalog: %s has %d of %d files missing; a drive may be "
                         "unmounted, nothing removed", st, len(gone[st]), totals[st])
            del gone[st]
    return gone


def prune_gone(db_path: str, station: Optional[str] = None) -> int:
    """Remove the catalog rows whose file is gone (one station's, or every
    station's), in small batches. Returns how many were removed."""
    from krevon.db_util import connect_db
    with connect_db(db_path) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='catalog_entries'").fetchone():
            return 0
        gone = gone_rows(db, station)
    ids = [i for st in gone for i in gone[st]]
    for k in range(0, len(ids), BATCH):
        with connect_db(db_path) as db:
            db.executemany("DELETE FROM catalog_entries WHERE id = ?", [(i,) for i in ids[k:k + BATCH]])
            db.commit()
    if ids:
        _log.info("catalog: removed %d rows of files that are gone (%s)", len(ids),
                  ", ".join(f"{st} {len(v)}" for st, v in sorted(gone.items())))
    return len(ids)
