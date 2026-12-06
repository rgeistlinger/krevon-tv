"""Episode identity pins — "this file IS TMDB episode S06E03", held
across any re-enrichment.

The enricher matches episodes by the SxxEyy parsed from the filename.
When a file's true identity differs (a season whose rips split a
double-length premiere, a content-verified relabel, a hand remap), the
fix lives only in the metadata columns — and the next Refresh Metadata
number-matches it straight back. Title-match and filename-lock modes
protect files that carry their title in the name; title-less files had
no protection. A pin is that protection: enrich_library's post-pass
re-applies every pinned row's episode metadata after it writes.

Numbering never changes — only title, overview, air date and still.
Pins key on the file's realpath.
"""
from __future__ import annotations

import logging
import os
import sqlite3
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional

_log = logging.getLogger("Krevon.episode_pins")


def _conn():
    from krevon.db_util import connect_db
    from krevon.library_io import LibraryIO
    conn = connect_db(LibraryIO().db_path)
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE IF NOT EXISTS episode_pins ("
        "  path TEXT PRIMARY KEY,"
        "  tmdb_season INTEGER NOT NULL,"
        "  tmdb_episode INTEGER NOT NULL,"
        "  source TEXT,"
        "  pinned_at TEXT,"
        "  tmdb_show_id INTEGER)")
    cols = {r[1] for r in conn.execute("PRAGMA table_info(episode_pins)")}
    if "tmdb_show_id" not in cols:
        conn.execute("ALTER TABLE episode_pins ADD COLUMN tmdb_show_id INTEGER")
        conn.execute(
            "UPDATE episode_pins SET tmdb_show_id = (SELECT le.tmdb_show_id "
            "FROM library_entries le WHERE le.realpath = episode_pins.path)")
        conn.commit()
    return conn


def pin(path: str, season: int, episode: int, source: str,
        conn=None) -> None:
    own = conn is None
    conn = conn or _conn()
    try:
        conn.execute(
            "INSERT OR REPLACE INTO episode_pins (path, tmdb_season, "
            "tmdb_episode, source, pinned_at, tmdb_show_id) "
            "VALUES (?, ?, ?, ?, ?, (SELECT tmdb_show_id FROM "
            "library_entries WHERE realpath = ?))",
            (path, int(season), int(episode), source,
             datetime.now(timezone.utc).isoformat(timespec="seconds"),
             path))
        if own:
            conn.commit()
    finally:
        if own:
            conn.close()


def unpin(path: str) -> bool:
    conn = _conn()
    try:
        n = conn.execute("DELETE FROM episode_pins WHERE path=?",
                         (path,)).rowcount
        conn.commit()
        return bool(n)
    finally:
        conn.close()


def pins_for(conn, paths: Iterable[str]) -> Dict[str, Dict[str, Any]]:
    paths = [p for p in paths if p]
    if not paths:
        return {}
    try:
        qm = ",".join("?" * len(paths))
        return {r[0]: {"season": r[1], "episode": r[2], "source": r[3]}
                for r in conn.execute(
                    "SELECT path, tmdb_season, tmdb_episode, source "
                    f"FROM episode_pins WHERE path IN ({qm})", paths)}
    except Exception:  # noqa: BLE001 — table not created yet
        return {}


def _write(conn, path: str, e: Dict[str, Any], keep_title: bool = False) -> bool:
    still = e.get("still_path")
    if keep_title:
        # A locked show's filename title is the operator's ('A Benihana
        # Christmas Part 1'); the pin supplies the description only.
        cur = conn.execute(
            "UPDATE library_entries SET episode_overview=?, episode_air_date=?, "
            "episode_still_path=COALESCE(?, episode_still_path) "
            "WHERE realpath=? AND (COALESCE(episode_overview, '') != COALESCE(?, '') "
            "OR COALESCE(episode_air_date, '') != COALESCE(?, ''))",
            (e.get("overview") or None, e.get("air_date") or None,
             f"https://image.tmdb.org/t/p/w300{still}" if still else None,
             path, e.get("overview") or None, e.get("air_date") or None))
        return cur.rowcount > 0
    cur = conn.execute(
        "UPDATE library_entries SET episode_title=?, "
        "episode_overview=?, episode_air_date=?, "
        "episode_still_path=COALESCE(?, episode_still_path) "
        "WHERE realpath=? AND COALESCE(episode_title, '') != ?",
        (e["name"], e.get("overview") or None, e.get("air_date") or None,
         f"https://image.tmdb.org/t/p/w300{still}" if still else None,
         path, e["name"]))
    return cur.rowcount > 0


def apply_pins(show_tag: Optional[str] = None) -> int:
    """Re-assert every pinned row whose stored title drifted. Returns
    rows rewritten."""
    from krevon.content_verify import _season_episodes
    conn = _conn()
    written = 0
    try:
        sql = ("SELECT p.path, p.tmdb_season, p.tmdb_episode, "
               "le.tmdb_show_id, le.derived_tag, le.season_number, "
               "le.metadata_source FROM episode_pins p "
               "JOIN library_entries le ON le.realpath = p.path "
               "WHERE le.tmdb_show_id IS NOT NULL "
               # A file moved under a different show keeps its pin row
               # but the pin names the OLD show's episode — inert.
               "AND le.tmdb_show_id = p.tmdb_show_id")
        args: List[Any] = []
        if show_tag:
            sql += " AND le.derived_tag = ?"
            args.append(show_tag)
        # Filename-locked shows and locked seasons keep their titles.
        try:
            locked_shows = {x[0] for x in conn.execute(
                "SELECT derived_tag FROM episode_match_modes WHERE mode='filename'")}
        except sqlite3.OperationalError:
            locked_shows = set()
        try:
            locked_seasons = {(x[0], int(x[1])) for x in conn.execute(
                "SELECT derived_tag, season_number FROM renumber_locks")}
        except sqlite3.OperationalError:
            locked_seasons = set()
        seasons: Dict[tuple, Dict[int, Dict[str, Any]]] = {}
        for r in conn.execute(sql, args).fetchall():
            # …and so does a hand-set title (Scrubs 8x19 'My Finale
            # (Part 2)': a bare '8x19.mkv' has no part marker to say so).
            # Season 0 (specials) is a real season: `or -1` turned it
            # into "no season" and a locked specials season never matched.
            season_no = (-1 if r["season_number"] is None
                         else int(r["season_number"]))
            keep = r["derived_tag"] in locked_shows or (
                r["derived_tag"], season_no) in locked_seasons \
                or r["metadata_source"] == "manual"
            if not keep:
                # A part of a story TMDB lists once keeps its '(Part N)'
                # title (split numbering: each part its own episode).
                from krevon.episode_renumber import _file_part
                keep = bool(_file_part(r["path"]))
            key = (int(r["tmdb_show_id"]), int(r["tmdb_season"]))
            if key not in seasons:
                try:
                    eps = _season_episodes(conn, *key) or []
                except Exception as e:  # noqa: BLE001
                    _log.warning("pins: season %s fetch failed: %s", key, e)
                    eps = []
                seasons[key] = {int(e["episode"]): e for e in eps
                                if e.get("episode") is not None}
            e = seasons[key].get(int(r["tmdb_episode"]))
            if e and _write(conn, r["path"], e, keep_title=keep):
                written += 1
        conn.commit()
    finally:
        conn.close()
    return written


def backfill_from_titles(show_tag: Optional[str] = None) -> int:
    """Pin files whose stored title already names a TMDB episode other
    than their file number — hand remaps, title matches and earlier
    fixes that predate pins, which a refresh or a fresh import would
    otherwise undo (the pin also puts an .nfo on disk)."""
    from krevon.content_verify import _season_episodes
    from krevon.episode_title_match import normalize
    conn = _conn()
    pinned = 0
    try:
        sql = ("SELECT realpath, tmdb_show_id, season_number, "
               "episode_number, episode_title FROM library_entries "
               "WHERE category='shows' AND tmdb_show_id IS NOT NULL "
               "AND season_number IS NOT NULL "
               "AND episode_number IS NOT NULL "
               "AND episode_title IS NOT NULL "
               "AND realpath NOT IN (SELECT path FROM episode_pins)")
        args: List[Any] = []
        if show_tag:
            sql += " AND derived_tag = ?"
            args.append(show_tag)
        seasons: Dict[tuple, Dict[str, int]] = {}
        for r in conn.execute(sql, args).fetchall():
            key = (int(r["tmdb_show_id"]), int(r["season_number"]))
            if key not in seasons:
                try:
                    eps = _season_episodes(conn, *key) or []
                except Exception as e:  # noqa: BLE001
                    _log.warning("pins: season %s fetch failed: %s", key, e)
                    eps = []
                by_title: Dict[str, int] = {}
                for e in eps:
                    t = normalize(e.get("name") or "")
                    if t and e.get("episode") is not None:
                        # A title TMDB uses twice can't identify a file.
                        by_title[t] = (-1 if t in by_title
                                       else int(e["episode"]))
                seasons[key] = by_title
            en = seasons[key].get(normalize(r["episode_title"]))
            if en and en > 0 and en != int(r["episode_number"]):
                pin(r["realpath"], key[1], en, "backfill", conn=conn)
                pinned += 1
        conn.commit()
    finally:
        conn.close()
    return pinned


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="episode identity pins")
    ap.add_argument("--backfill", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--show")
    a = ap.parse_args()
    if a.backfill:
        print("pinned", backfill_from_titles(a.show))
    if a.apply:
        print("rewritten", apply_pins(a.show))
