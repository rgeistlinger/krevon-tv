"""One file, several TMDB episodes (M-IN-4).

Streaming sources pair short cartoons into half-hours (Care Bears: the
Nelvana collection's 22-minute files each hold two TMDB episodes) and
split long specials into parts. On 2026-09-30 Care Bears was made to work
by hand — a pin to the first episode, a manual "A / B" title and
combined overview, an .nfo so a re-enrich keeps them, and a verification
exemption. This module is that recipe as data:

  episode_segments(realpath, part, tmdb_season, tmdb_episode, start_seconds)

and apply() derives everything else from the rows: the display title,
the combined overview, the pin (first segment) and the .nfo. Content
verification accepts a file as any of its segments.

Rows follow the file through moves/renames (library_io._REALPATH_KEYED).
"""
from __future__ import annotations

import logging
import re
import sqlite3
from typing import Any, Dict, List, Optional, Sequence, Tuple

_log = logging.getLogger("Krevon.episode_segments")

_DDL = ("CREATE TABLE IF NOT EXISTS episode_segments ("
        "  path TEXT NOT NULL, part INTEGER NOT NULL,"
        "  tmdb_season INTEGER NOT NULL, tmdb_episode INTEGER NOT NULL,"
        "  start_seconds REAL,"
        "  PRIMARY KEY (path, part))")


def ensure_table(conn) -> None:
    conn.execute(_DDL)


def _conn():
    from krevon.db_util import connect_db
    from krevon.library_io import LibraryIO
    conn = connect_db(LibraryIO().db_path)
    conn.row_factory = sqlite3.Row
    ensure_table(conn)
    return conn


def get(conn, realpath: str) -> List[Tuple[int, int]]:
    """The file's segments as (tmdb_season, tmdb_episode), in order."""
    try:
        return [(int(r[0]), int(r[1])) for r in conn.execute(
            "SELECT tmdb_season, tmdb_episode FROM episode_segments "
            "WHERE path = ? ORDER BY part", (realpath,))]
    except sqlite3.OperationalError:
        return []


def set_segments(conn, realpath: str, slots: Sequence[Tuple[int, int]],
                 starts: Optional[Sequence[Optional[float]]] = None) -> None:
    ensure_table(conn)
    conn.execute("DELETE FROM episode_segments WHERE path = ?", (realpath,))
    for i, (s, e) in enumerate(slots):
        st = starts[i] if starts and i < len(starts) else None
        conn.execute("INSERT INTO episode_segments VALUES (?,?,?,?,?)",
                     (realpath, i + 1, int(s), int(e), st))


def combine(eps: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """Display metadata for a file holding `eps` (TMDB episode dicts
    with name/overview/air_date): "A / B", each overview under its
    title, the first air date."""
    names = [e.get("name") or "" for e in eps]
    title = " / ".join(n for n in names if n) or None
    # Both halves of a two-parter in one file (Punky Brewster's 49-min
    # 'Yes, Punky, There Is a Santa Claus', TMDB's (1) and (2)) are one
    # story: "X (Parts 1 & 2)", not "X (1) / X (2)" — and the parts it
    # really holds (Mad About You's 'The Finale' file is TMDB's (2)+(3)).
    part_re = re.compile(r"\s*\((?:part\s*)?(\d+)\)\s*$", re.IGNORECASE)
    bases = {part_re.sub("", n).strip() for n in names}
    nums = [m.group(1) for m in (part_re.search(n) for n in names) if m]
    if len(names) > 1 and len(bases) == 1 and "" not in bases \
            and len(nums) == len(names):
        label = (" & ".join(nums) if len(nums) == 2
                 else ", ".join(nums[:-1]) + " & " + nums[-1])
        title = f"{bases.pop()} (Parts {label})"
    parts = []
    for e in eps:
        ov = (e.get("overview") or "").strip()
        if ov:
            parts.append(f"{e.get('name')}: {ov}" if len(eps) > 1 else ov)
    return {"episode_title": title,
            "episode_overview": "\n\n".join(parts) or None,
            "episode_air_date": next((e.get("air_date") for e in eps
                                      if e.get("air_date")), None)}


def apply(realpath: str, pool: Sequence[Dict[str, Any]],
          tmdb_show_id: Optional[int] = None) -> Dict[str, Any]:
    """Write the combined title/overview, pin the first segment, write
    the .nfo. `pool` is the show's TMDB episode list."""
    conn = _conn()
    try:
        slots = get(conn, realpath)
        if not slots:
            return {"applied": False}
        by = {(int(e["season"]), int(e["episode"])): e for e in pool}
        eps = [by.get(s, {"name": f"S{s[0]:02d}E{s[1]:02d}"}) for s in slots]
        meta = combine(eps)
        conn.execute(
            "UPDATE library_entries SET episode_title = ?, episode_overview "
            "= ?, episode_air_date = ?, metadata_source = 'manual' "
            "WHERE realpath = ?",
            (meta["episode_title"], meta["episode_overview"],
             meta["episode_air_date"], realpath))
        from krevon.episode_pins import _conn as _pins_conn  # ensures table
        _pins_conn().close()
        conn.execute(
            "INSERT OR REPLACE INTO episode_pins (path, tmdb_season, "
            "tmdb_episode, source, pinned_at, tmdb_show_id) VALUES "
            "(?,?,?,?,datetime('now'),?)",
            (realpath, slots[0][0], slots[0][1], "segments", tmdb_show_id))
        conn.commit()
    finally:
        conn.close()
    from krevon import episode_nfo
    nfo = episode_nfo.sync(realpath=realpath)
    return {"applied": True, "title": meta["episode_title"], "nfo": nfo}


def claimed_in_season(realpath: str, season: int) -> Optional[set]:
    """The TMDB episodes of `season` this file holds, when it has
    segments there (content verification's claim)."""
    conn = _conn()
    try:
        eps = {e for s, e in get(conn, realpath) if s == int(season)}
        return eps or None
    finally:
        conn.close()
