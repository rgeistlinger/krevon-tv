"""A show's normal slot duration, set from its episodes when nobody has.

2026-10-06: a show brought into the library needed its duration set by
hand, which the system can work out on its own — and the value is the
length the show would normally have aired at (Nurse Jackie was a 30
minute show): the ORIGINAL BROADCAST SLOT, not what fits with breaks.
Phase 8 (2026-05-06) chose no auto-derive so a missing value forced a
decision; now the episodes' median runtime gives it:

    median ≤ 34 min → 30   (network sitcoms ~22-25; cable/BBC half
                            hours with no ads run 26-32: Nurse Jackie,
                            AbFab, The Bear)
           ≤ 67 min → 60   (hour dramas 36-66: Beef, SVU, Bridgerton)
           ≤ 125    → 120, ≤ 185 → 180, else 240

The pilot never counts (many shows have a long pilot, so it can't be
used to determine slot duration) — the show's first
regular episode is dropped, and nothing is set until MIN_EPISODES others
are in, so a show arriving pilot-first waits for its season. A value set
here follows the show as more episodes arrive; an operator's value
always stands, and the row's notes say which is which.

2026-12-05: until those episodes are in, TMDB's episode runtime gives a
first value ("auto: TMDB says ~N min"), so a show filed a few episodes
at a time (a miniseries, a downloader's trickle) isn't left without a
slot length; the episodes' own median replaces it once there are
enough of them.
"""
from __future__ import annotations

import logging
import statistics
import time
from typing import Dict, List, Optional, Tuple

_log = logging.getLogger("Krevon.show_duration")

AUTO_NOTE = "auto"
MIN_EPISODES = 4
_STEPS = ((34.0, 30), (67.0, 60), (125.0, 120), (185.0, 180))
TMDB_NOTE = AUTO_NOTE + ": TMDB says"
_TMDB_RETRY_S = 6 * 3600
_tmdb_tried: Dict[int, float] = {}   # show id -> when TMDB had no runtime


def tier_for(median_minutes: float) -> int:
    for limit, tier in _STEPS:
        if median_minutes <= limit:
            return tier
    return 240


def _medians(conn, tags: Optional[List[str]] = None) -> Dict[str, float]:
    """Median runtime (minutes) of each show's regular episodes, the
    pilot left out — specials (season 0), unnumbered files and slivers
    under a minute don't count. Shows with too few episodes are left
    out entirely."""
    sql = ("SELECT derived_tag, season_number, episode_number, duration "
           "FROM library_entries WHERE category='shows' "
           "AND derived_tag IS NOT NULL AND duration > 60 "
           "AND season_number IS NOT NULL AND season_number != 0 "
           "AND episode_number IS NOT NULL")
    args: list = []
    if tags:
        sql += f" AND derived_tag IN ({','.join('?' * len(tags))})"
        args = list(tags)
    by: Dict[str, List[Tuple[int, int, float]]] = {}
    for tag, sn, en, dur in conn.execute(sql, args).fetchall():
        by.setdefault(tag, []).append((int(sn), int(en), float(dur) / 60.0))
    out: Dict[str, float] = {}
    for tag, eps in by.items():
        rest = sorted(eps)[1:]            # the pilot never counts
        if len(rest) >= MIN_EPISODES:
            out[tag] = statistics.median(d for _s, _e, d in rest)
    return out


def _tmdb_runtime(tmdb_show_id: int) -> Optional[float]:
    """A typical episode runtime (minutes) from TMDB, or None: the show's
    listed run time, else the median of its first season's episodes
    (the first left out, like the pilot here), else its latest
    episode's."""
    from krevon.server.api.tmdb_helper import get_tmdb_helper
    helper = get_tmdb_helper()
    if not helper.is_configured():
        return None
    details = helper.get_tv_details(int(tmdb_show_id)) or {}
    listed = [float(m) for m in (details.get("episode_run_time") or []) if m]
    if listed:
        return statistics.median(listed)
    seasons = sorted(int(x["season_number"]) for x in (details.get("seasons") or [])
                     if x.get("season_number"))
    if seasons:
        try:
            resp = helper.session.get(
                f"https://api.themoviedb.org/3/tv/{int(tmdb_show_id)}"
                f"/season/{seasons[0]}",
                params={"api_key": helper.api_key, "language": "en-US"},
                timeout=10)
            eps = (resp.json() or {}).get("episodes") or [] \
                if resp.status_code == 200 else []
            runs = [float(e["runtime"]) for e in eps if e.get("runtime")]
            if len(runs) > 1:
                runs = runs[1:]
            if runs:
                return statistics.median(runs)
        except Exception as e:  # noqa: BLE001
            _log.debug("show_duration: TMDB season fetch failed: %s", e)
    last = (details.get("last_episode_to_air") or {}).get("runtime")
    return float(last) if last else None


def _too_new(conn, tags: Optional[List[str]], meds: Dict[str, float],
             have: Dict[str, Tuple[int, str]]) -> Dict[str, int]:
    """Shows with episodes but no value yet and too few episodes for a
    median: {tag: TMDB show id}."""
    sql = ("SELECT derived_tag, MAX(tmdb_show_id) FROM library_entries "
           "WHERE category='shows' AND derived_tag IS NOT NULL "
           "AND tmdb_show_id IS NOT NULL")
    args: list = []
    if tags:
        sql += f" AND derived_tag IN ({','.join('?' * len(tags))})"
        args = list(tags)
    try:
        rows = conn.execute(sql + " GROUP BY derived_tag", args).fetchall()
    except Exception:  # noqa: BLE001 — no tmdb_show_id column
        return {}
    return {t: int(i) for t, i in rows
            if i and t not in meds and t not in have}


def _put_automatic(db_path: str, tag: str, minutes: int, notes: str) -> bool:
    """Write an automatic slot length unless the owner's own value is there
    by now: in one statement, so a value set while TMDB was being asked is
    never overwritten (review 2026-12-05). True when it was written."""
    from krevon.db_util import connect_db
    with connect_db(db_path) as conn:
        cur = conn.execute(
            """
            INSERT INTO tag_metadata
                (tag, normal_duration_minutes, notes, created_at, updated_at)
            VALUES (?, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
            ON CONFLICT(tag) DO UPDATE SET
                normal_duration_minutes = excluded.normal_duration_minutes,
                notes = excluded.notes,
                updated_at = CURRENT_TIMESTAMP
            WHERE tag_metadata.notes LIKE ?
            """, (tag, minutes, notes, AUTO_NOTE + ":%"))
        written = cur.rowcount > 0
        conn.commit()
    if written:
        _log.info("tag_metadata put: %s -> %d min (notes=%r)", tag, minutes, notes)
    return written


def fill_missing(tags: Optional[List[str]] = None) -> Dict[str, int]:
    """Set normal_duration_minutes for every show (or just `tags`) that
    has none, and keep an automatic one current as episodes arrive.
    Returns {tag: minutes} for what it wrote."""
    from krevon.db_util import connect_db
    from krevon.tag_metadata_io import TagMetadataIO
    io = TagMetadataIO()
    conn = connect_db(io.db_path)
    try:
        have = {r[0]: (r[1], r[2] or "") for r in conn.execute(
            "SELECT tag, normal_duration_minutes, notes "
            "FROM tag_metadata").fetchall()}
        meds = _medians(conn, tags)
        too_new = _too_new(conn, tags, meds, have)
    finally:
        conn.close()
    out: Dict[str, int] = {}
    for tag, med in sorted(meds.items()):
        minutes = tier_for(med)
        if tag in have:
            cur, notes = have[tag]
            if not notes.startswith(AUTO_NOTE + ":"):
                continue                  # the operator's
            if cur == minutes and not notes.startswith(TMDB_NOTE):
                continue                  # unchanged
        if _put_automatic(io.db_path, tag, minutes,
                          f"{AUTO_NOTE}: episodes run ~{round(med)} min"):
            out[tag] = minutes
    now = time.time()
    for tag, show_id in sorted(too_new.items()):
        if now - _tmdb_tried.get(show_id, 0) < _TMDB_RETRY_S:
            continue
        try:
            run = _tmdb_runtime(show_id)
        except Exception as e:  # noqa: BLE001
            _log.debug("show_duration: TMDB runtime for %s failed: %s", tag, e)
            run = None
        if not run:
            _tmdb_tried[show_id] = now
            continue
        minutes = tier_for(run)
        if _put_automatic(io.db_path, tag, minutes, f"{TMDB_NOTE} ~{round(run)} min"):
            out[tag] = minutes
    if out:
        _log.info("show_duration: set %d show(s) from episode length: %s",
                  len(out), ", ".join(f"{t}={m}" for t, m in out.items()))
    return out
