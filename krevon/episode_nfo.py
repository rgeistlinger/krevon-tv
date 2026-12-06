"""Episode .nfo sidecars — curated episode metadata that survives a
rebuild.

2026-09-28: a reset shouldn't lose what was fixed by hand. Titles
written into filenames cover identity, but hand-written overviews (the
episodes no provider describes) and remapped episodes live only in the
database. This writes them next to the video as a standard Kodi
<episodedetails> .nfo — the format Kodi, Jellyfin and Emby read, so the
library describes itself to any tool — and enrich_library's post-pass
reads them back as the authority, so a fresh install (or a Refresh
Metadata) restores them instead of taking TMDB's number-matched guess.

Scope: episodes TMDB alone can't reproduce — hand-edited
(metadata_source='manual') or identity-pinned. We only ever overwrite
an .nfo this module wrote; anything else at that path is the
operator's and is left alone.
"""
from __future__ import annotations

import logging
import os
import sqlite3
import xml.etree.ElementTree as ET
from typing import Any, Dict, Optional

_log = logging.getLogger("Krevon.episode_nfo")

_MARK = "krevon"   # <episodedetails generator="krevon">


def nfo_path(realpath: str) -> str:
    return os.path.splitext(realpath)[0] + ".nfo"


def read_nfo(realpath: str) -> Optional[Dict[str, Any]]:
    """The episode fields from an <episodedetails> .nfo beside the file,
    or None when there's no such file (or it's another format)."""
    p = nfo_path(realpath)
    try:
        with open(p, "rb") as fh:
            head = fh.read(256).lstrip()
        if not head.startswith(b"<"):
            return None
        root = ET.parse(p).getroot()
    except (OSError, ET.ParseError):
        return None
    if root.tag != "episodedetails":
        return None

    def txt(tag: str) -> Optional[str]:
        el = root.find(tag)
        v = (el.text or "").strip() if el is not None else ""
        return v or None
    return {"title": txt("title"), "plot": txt("plot"),
            "aired": txt("aired"), "ours": root.get("generator") == _MARK}


def _render(row: Dict[str, Any]) -> bytes:
    root = ET.Element("episodedetails", generator=_MARK)
    for tag, val in (("title", row.get("episode_title")),
                     ("showtitle", row.get("show_title")),
                     ("season", row.get("season_number")),
                     ("episode", row.get("episode_number")),
                     ("plot", row.get("episode_overview")),
                     ("aired", row.get("episode_air_date"))):
        if val not in (None, ""):
            ET.SubElement(root, tag).text = str(val)
    ET.indent(root)
    return (b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            + ET.tostring(root, encoding="utf-8") + b"\n")


def _conn():
    from krevon.db_util import connect_db
    from krevon.library_io import LibraryIO
    conn = connect_db(LibraryIO().db_path)
    conn.row_factory = sqlite3.Row
    return conn


def sync(show_tag: Optional[str] = None,
         realpath: Optional[str] = None) -> Dict[str, int]:
    """Write/refresh .nfo files for curated episodes. Idempotent: a file
    is only rewritten when its content would change."""
    conn = _conn()
    tally = {"written": 0, "unchanged": 0, "foreign": 0, "error": 0}
    try:
        try:
            conn.execute("SELECT 1 FROM episode_pins LIMIT 1")
            pinned = "OR realpath IN (SELECT path FROM episode_pins)"
        except sqlite3.OperationalError:
            pinned = ""
        sql = ("SELECT realpath, show_title, season_number, "
               "episode_number, episode_title, episode_overview, "
               "episode_air_date FROM library_entries "
               "WHERE category = 'shows' AND episode_title IS NOT NULL "
               f"AND (metadata_source = 'manual' {pinned})")
        args = []
        if show_tag:
            sql += " AND derived_tag = ?"
            args.append(show_tag)
        if realpath:
            sql += " AND realpath = ?"
            args.append(realpath)
        rows = conn.execute(sql, args).fetchall()
    finally:
        conn.close()
    for r in rows:
        rp = r["realpath"]
        if not os.path.exists(rp):
            continue   # video moved/removed; the scan prunes its row
        p = nfo_path(rp)
        body = _render(dict(r))
        try:
            if os.path.exists(p):
                with open(p, "rb") as fh:
                    cur = fh.read()
                if cur == body:
                    tally["unchanged"] += 1
                    continue
                existing = read_nfo(rp)
                if not existing or not existing["ours"]:
                    tally["foreign"] += 1
                    continue
            tmp = p + ".tmp"
            with open(tmp, "wb") as fh:
                fh.write(body)
            os.replace(tmp, p)
            tally["written"] += 1
        except OSError as e:
            _log.warning("episode_nfo: %s: %s", p, e)
            tally["error"] += 1
    return tally


def apply_authority(show_tag: str) -> int:
    """Restore episode title/overview/air date from each episode .nfo
    in the show (any <episodedetails>, ours or the operator's). Returns
    rows rewritten."""
    conn = _conn()
    written = 0
    try:
        rows = conn.execute(
            "SELECT realpath, episode_title, episode_overview, "
            "episode_air_date FROM library_entries "
            "WHERE category = 'shows' AND derived_tag = ?",
            (show_tag,)).fetchall()
        for r in rows:
            if not os.path.exists(nfo_path(r["realpath"])):
                continue
            n = read_nfo(r["realpath"])
            if not n or not n["title"]:
                continue
            new = (n["title"], n["plot"], n["aired"])
            if new == (r["episode_title"], r["episode_overview"],
                       r["episode_air_date"]):
                continue
            conn.execute(
                "UPDATE library_entries SET episode_title = ?, "
                "episode_overview = ?, episode_air_date = ?, "
                "metadata_source = 'manual' WHERE realpath = ?",
                new + (r["realpath"],))
            written += 1
        conn.commit()
    finally:
        conn.close()
    return written


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="episode .nfo sidecars")
    ap.add_argument("--show")
    a = ap.parse_args()
    print(sync(a.show))
