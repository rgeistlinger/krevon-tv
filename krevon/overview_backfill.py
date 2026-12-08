"""Episode summaries from TVmaze and TheTVDB where TMDB has none.

TMDB is the enricher's source, and for plenty of classic episodes its
overview is empty — the "no overview" needs-attention badge promised a
provider backfill that didn't exist. This fills an empty overview from
TVmaze's summary, then TheTVDB's English overview, matched on the
episode's (season, TITLE) — never its number, since numbering is where
the providers disagree.

Only empty overviews are touched, and never on hand-edited rows. Runs
for the shows each enrich pass touched, so a refresh that re-empties
an overview (TMDB still has none) gets it straight back.
"""
from __future__ import annotations

import logging
import re
import sqlite3
from typing import Dict, Optional, Tuple
from krevon.text_repair import repair

_log = logging.getLogger("Krevon.overview_backfill")

_TVDB_CACHE: Dict[int, Dict[Tuple[int, str], str]] = {}


def _conn():
    from krevon.db_util import connect_db
    from krevon.library_io import LibraryIO
    conn = connect_db(LibraryIO().db_path)
    conn.row_factory = sqlite3.Row
    return conn


def _tvdb_id(helper, tmdb_show_id: int) -> Optional[int]:
    try:
        ext = helper.session.get(
            f"https://api.themoviedb.org/3/tv/{tmdb_show_id}/external_ids",
            params={"api_key": helper.api_key}, timeout=10).json() or {}
        return int(ext["tvdb_id"]) if ext.get("tvdb_id") else None
    except Exception:  # noqa: BLE001
        return None


def _tvdb_overviews(helper, tmdb_show_id: int) -> Dict[Tuple[int, str], str]:
    """TheTVDB English overviews keyed by (season, normalized title).
    Empty when TVDB isn't configured or the show can't be found."""
    if tmdb_show_id in _TVDB_CACHE:
        return _TVDB_CACHE[tmdb_show_id]
    from krevon.episode_title_match import (_TVDB_STATE, _tvdb_key,
                                            _tvdb_login, normalize)
    out: Dict[Tuple[int, str], str] = {}
    key = _tvdb_key()
    sid = _tvdb_id(helper, tmdb_show_id) if key else None
    if sid:
        session = helper.session
        for attempt in (0, 1):
            tok = _TVDB_STATE.get("token") or _tvdb_login(session, key)
            _TVDB_STATE["token"] = tok
            if not tok:
                break
            hdrs = {"Authorization": "Bearer " + tok}
            page, retry = 0, False
            try:
                while page < 20:
                    r = session.get(
                        f"https://api4.thetvdb.com/v4/series/{sid}"
                        "/episodes/default/eng",
                        params={"page": page}, headers=hdrs, timeout=15)
                    if r.status_code == 401 and attempt == 0:
                        _TVDB_STATE["token"] = None
                        retry = True
                        break
                    if r.status_code != 200:
                        break
                    body = repair(r.json()) or {}
                    for ep in (body.get("data") or {}).get("episodes") or []:
                        ov = (ep.get("overview") or "").strip()
                        if ep.get("seasonNumber") is not None \
                                and ep.get("name") and ov:
                            out[(int(ep["seasonNumber"]),
                                 normalize(ep["name"]))] = ov
                    if not (body.get("links") or {}).get("next"):
                        break
                    page += 1
            except Exception as e:  # noqa: BLE001
                _log.info("overview_backfill: tvdb %s: %s", sid, e)
            if not retry:
                break
    _TVDB_CACHE[tmdb_show_id] = out
    return out


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", text or "")).strip()


def backfill(show_tag: Optional[str] = None) -> Dict[str, int]:
    """Fill empty episode overviews for one show (or every show).
    Returns counts per source."""
    from krevon.content_verify import _tvmaze_summaries
    from krevon.episode_title_match import normalize
    from krevon.server.api.tmdb_helper import get_tmdb_helper
    helper = get_tmdb_helper()
    tally = {"tvmaze": 0, "tvdb": 0, "still_empty": 0}
    if not helper.is_configured():
        return tally
    conn = _conn()
    try:
        sql = ("SELECT realpath, tmdb_show_id, season_number, "
               "episode_title FROM library_entries "
               "WHERE category = 'shows' AND tmdb_show_id IS NOT NULL "
               "AND season_number IS NOT NULL "
               "AND episode_title IS NOT NULL "
               "AND COALESCE(episode_overview, '') = '' "
               "AND COALESCE(metadata_source, '') != 'manual'")
        args = []
        if show_tag:
            sql += " AND derived_tag = ?"
            args.append(show_tag)
        rows = conn.execute(sql, args).fetchall()
        for r in rows:
            sid = int(r["tmdb_show_id"])
            key = (int(r["season_number"]), normalize(r["episode_title"]))
            text = _clean(_tvmaze_summaries(helper, sid).get(key, ""))
            src = "tvmaze"
            if not text:
                text = _clean(_tvdb_overviews(helper, sid).get(key, ""))
                src = "tvdb"
            if not text:
                tally["still_empty"] += 1
                continue
            conn.execute(
                "UPDATE library_entries SET episode_overview = ? "
                "WHERE realpath = ? AND COALESCE(episode_overview, '') = ''",
                (text, r["realpath"]))
            tally[src] += 1
        conn.commit()
    finally:
        conn.close()
    return tally


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--show")
    a = ap.parse_args()
    print(backfill(a.show))
