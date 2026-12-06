"""What a squeezed-credits promo announces (2026-10-06: the show's
credits in the smaller box and the coming-up bumper in the bigger
space): the next programme and the channel's LATER list. One brain for
the Linux player's panel (krevon/qt/tuner.py, from its synced copy of
the schedule) and the master's Live TV burn-in (krevon/livetv_squeeze.py).

Pure lookups on a connection to the library/schedule database; callers
own the connection and format times for their screens.
"""
from __future__ import annotations

import datetime
import json
from typing import Optional

from krevon.strftime_portable import strftime as _strftime

# The credits box, as screen fractions (left, right, top, bottom
# margins): it fills the right column from the promo's divider to the
# screen edge, its top level with the promo header. Player.qml
# squeezePanel and the Mac's VideoPlayer.squeezeBox carry the same
# numbers.
SPLIT = 0.53
BOX = (0.53, 0.0, 0.08, 0.45)

_OFF_AIR = "LiquidOffAirBlock"

_ENTRY_SQL = ("SELECT show_title, title, season_number, episode_number, "
              "episode_title, episode_still_path, realpath "
              "FROM library_entries ")


def _when(value) -> Optional[datetime.datetime]:
    if isinstance(value, datetime.datetime):
        return value
    try:
        return datetime.datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


def _entry_id(content_json) -> Optional[int]:
    try:
        cid = json.loads(content_json) if content_json else None
    except (TypeError, ValueError):
        return None
    if isinstance(cid, list):
        cid = cid[0] if cid else None
    return cid if isinstance(cid, int) else None


def next_info(conn, network_name: str, next_path: Optional[str],
              after: datetime.datetime) -> dict:
    """The programme the promo announces: `next_path` (the next show in
    the same block — a stack) or else the station's first on-air block
    starting after `after` (off-air blocks are skipped, as in lineup()).
    Keys: show_title, season_number, episode_number, episode_title,
    still_path (raw episode_still_path), realpath, starts_at (datetime,
    block announcements only), off_air_next (True when the block right
    after `after` is off-air — the channel signs off before the
    announced programme)."""
    out: dict = {}
    row = None
    if next_path:
        row = conn.execute(_ENTRY_SQL + "WHERE path = ? OR realpath = ? "
                           "LIMIT 1", (next_path, next_path)).fetchone()
    else:
        first = conn.execute(
            "SELECT COALESCE(liquid_type, '') FROM liquid_blocks "
            "WHERE station = ? AND start_time > ? ORDER BY start_time "
            "LIMIT 1", (network_name, after)).fetchone()
        if first and first[0] == _OFF_AIR:
            out["off_air_next"] = True
        blk = conn.execute(
            "SELECT start_time, title, content_json FROM liquid_blocks "
            "WHERE station = ? AND start_time > ? "
            "AND COALESCE(liquid_type, '') != ? ORDER BY start_time "
            "LIMIT 1", (network_name, after, _OFF_AIR)).fetchone()
        if blk:
            out["starts_at"] = _when(blk[0])
            out["show_title"] = blk[1] or ""
            cid = _entry_id(blk[2])
            if cid is not None:
                row = conn.execute(_ENTRY_SQL + "WHERE id = ?",
                                   (cid,)).fetchone()
    if row:
        out.update({
            "show_title": row[0] or row[1] or out.get("show_title", ""),
            "season_number": int(row[2] or 0),
            "episode_number": int(row[3] or 0),
            "episode_title": row[4] or "",
            "still_path": row[5] or "",
            "realpath": row[6] or "",
        })
    return out


def episode_line(info: dict) -> str:
    """'S8 E9 — Mrs. California' (either half may be missing)."""
    s, e = info.get("season_number") or 0, info.get("episode_number") or 0
    prefix = f"S{s} E{e}" if s and e else ""
    title = info.get("episode_title") or ""
    if title == info.get("show_title"):
        title = ""
    return " — ".join(x for x in (prefix, title) if x)


LATER_COUNT = 2


def lineup(conn, network_name: str, after: datetime.datetime,
           count: int = LATER_COUNT, skip_first: bool = False) -> list:
    """The channel's LATER programmes — [{time: "11:30 PM", title:
    "Clarissa Explains It All", ep: "S2 E7 — Sam in Love"}, …] for
    blocks starting after `after`, past the one already announced as up
    next (skip_first). Off-air blocks are skipped; everything else is
    listed, a repeat included (2026-10-07: there should always be 2
    entries there). Two of them, each time over show over
    episode (2026-10-06: fewer, and still filling the
    space)."""
    out: list = []
    rows = conn.execute(
        "SELECT start_time, title, content_json, liquid_type "
        "FROM liquid_blocks WHERE station = ? AND start_time > ? "
        "AND COALESCE(liquid_type, '') != 'LiquidOffAirBlock' "
        "ORDER BY start_time LIMIT ?",
        (network_name, after, count + 1)).fetchall()
    for st, title, cj, lt in rows:
        if (lt or "") == "LiquidOffAirBlock":
            continue
        when = _when(st)
        if when is None:
            continue
        name = title or ""
        info: dict = {}
        cid = _entry_id(cj)
        if cid is not None:
            r = conn.execute(_ENTRY_SQL + "WHERE id = ?", (cid,)).fetchone()
            if r:
                name = r[0] or r[1] or name
                info = {"show_title": name, "season_number": int(r[2] or 0),
                        "episode_number": int(r[3] or 0),
                        "episode_title": r[4] or ""}
        if skip_first:
            skip_first = False  # that one is the Up Next itself
            continue
        out.append({"time": _strftime(when, "%-I:%M %p"), "title": name,
                    "ep": episode_line(info) if info else ""})
        if len(out) >= count:
            break
    return out
