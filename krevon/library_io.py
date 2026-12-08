"""Universal library I/O — replaces the per-station catalog model.

The library is the canonical index of every media file on disk.
One row per realpath, regardless of how many stations program from
it. Standard stations consume from the library at schedule-generation
time; their per-station rotation state lives in `station_rotation`.

Web + PPV + guide stations don't use this — they keep their
existing per-station `catalog_entries` model. The library is
standard-stations-only.

Schema (created on first import):

  library_entries
      One row per physical file. Realpath is the primary identity.
      Tags + content_type + duration come from the scanner's path
      walk; TMDB metadata fields mirror catalog_entries' shape so
      the existing enricher can be pointed at this table without
      schema friction.

  station_rotation
      Tiny per-station rotation table. (station, realpath) → count
      + last_played_at. Picker queries this directly during schedule
      generation; air-time credit agent bumps it as blocks air.
      Empty by design at start (gets populated as content airs);
      can be regenerated from liquid_blocks if needed.

Both tables live alongside (not replacing) catalog_entries during
v1.5. Standard stations migrate to the library; web stays on
catalog_entries. v1.6 cleanup will eventually drop the standard-
station rows from catalog_entries.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import uuid
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional

from krevon.db_util import connect_db
from krevon.station_manager import StationManager


_log = logging.getLogger("Krevon.library_io")

# Database files whose tables this process has set up, by the file's
# identity (path, device, inode, creation): a LibraryIO is made per lookup in places,
# and setting the tables up each time opened a connection and ran every
# CREATE/ALTER — 26,000 times in one schedule reload, minutes on Windows
# where a connection is slow to open (2026-11-29). A file replaced at the
# same path has a new identity and is set up again.
_tables_ready: set = set()
_tables_lock = __import__("threading").Lock()


def _db_identity(db_path: str):
    try:
        st = os.stat(db_path)
    except OSError:
        return None
    # Creation time where the system keeps one: st_birthtime_ns on
    # Windows, st_birthtime on macOS (only the Windows name was read, so
    # the Mac server app fell back to the change time, which moves on
    # every write, and set the tables up again after each one; release
    # review 2026-12-04). Else (Linux) the change time: a recreated file
    # can get the same inode number.
    born = (getattr(st, "st_birthtime_ns", None) or getattr(st, "st_birthtime", None)
            or st.st_ctime_ns)
    return (os.path.abspath(db_path), st.st_dev, st.st_ino, born)

# Operator-editable music-video strap fields (the mv_manual JSON keys).
_MV_MANUAL_FIELDS = ("mv_artist", "mv_title", "mv_album", "mv_director",
                     "mv_label", "mv_year")


def _parse_mv_manual(raw) -> Dict[str, Any]:
    """Parse the mv_manual JSON column → dict (or {} on null/garbage)."""
    if not raw:
        return {}
    if isinstance(raw, dict):
        return raw
    try:
        d = json.loads(raw)
        return d if isinstance(d, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


# Library category for the Adult Channels feature. Walled off behind
# a PIN-gated admin page. All tag-based scheduling, regular library
# admin, on-TV guide, and standard-station pickers MUST default to
# excluding rows with this category. The PIN-gated endpoints pass
# ``include_adult=True`` (or explicit ``category=ADULT_CATEGORY``)
# to opt in. See docs/Krevon-Adult-Channels-Kickoff.md.
ADULT_CATEGORY = "adult"


# Every per-file record keyed on the absolute path, as (table, column).
# A rename that doesn't carry these throws away real work: transcripts
# (hours of GPU), break judgments, intro/credits/recap segments, chapter
# points incl. operator overrides, rotation + first-aired history,
# sequence membership. Tables that may not exist yet are skipped.
_REALPATH_KEYED = (
    ("transcripts_index", "path"),
    ("break_judgments", "path"),
    ("break_judge_ledger", "path"),
    ("media_segments", "path"),
    ("media_segments_scan", "path"),
    ("content_verify", "path"),
    ("episode_pins", "path"),
    ("episode_segments", "path"),
    ("episode_proofs", "path"),
    ("chapter_points", "path"),
    ("break_points", "path"),
    ("file_meta", "path"),
    ("station_rotation", "realpath"),
    ("station_first_aired", "realpath"),
    ("sequence_entries", "fpath"),
    ("named_sequence", "cancellation_protected_realpath"),
    ("liquid_blocks_shadow", "feature_realpath"),
    ("catalog_entries", "realpath"),
    ("catalog_metadata_overrides", "realpath"),
    ("commercial_meta", "realpath"),
    ("path_tmdb_overrides", "path_prefix"),
    ("transcript_subtitles", "path"),
    ("decode_checks", "realpath"),
)
# Keyed on the relative library path instead.
_RELPATH_KEYED = (
    ("tag_assignments", "item_path"),
    # The per-station catalog keeps the library form too (2026-12-07: a
    # converted or renamed file's realpath moved here but its path did not).
    ("catalog_entries", "path"),
)


def repair_catalog_paths(db_path: str) -> int:
    """Catalog rows whose path still names a file's old name after a
    rename or conversion moved its realpath (those moves carried the
    realpath only, before 2026-12-07): the path is set to the library's,
    or the row is removed when the station already has one under the new
    name (a duplicate). Once at master start; a second run finds none.
    Works in small batches so the write lock is never held for long.
    Returns rows changed or removed."""
    from krevon.db_util import connect_db
    with connect_db(db_path) as db:
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"catalog_entries", "library_entries"} <= tables:
            return 0
        rows = db.execute(
            "SELECT ce.rowid, le.path, EXISTS (SELECT 1 FROM catalog_entries x WHERE "
            "x.station = ce.station AND x.tag IS ce.tag AND x.path = le.path) "
            "FROM catalog_entries ce JOIN library_entries le ON le.realpath = ce.realpath "
            "WHERE le.path IS NOT NULL AND le.path != ce.path").fetchall()
    fix = [(path, rowid) for rowid, path, twin in rows if not twin]
    drop = [(rowid,) for rowid, path, twin in rows if twin]
    for sql, batch_rows in (("UPDATE OR IGNORE catalog_entries SET path = ? WHERE rowid = ?", fix),
                            ("DELETE FROM catalog_entries WHERE rowid = ?", drop)):
        _in_batches(db_path, sql, batch_rows)
    if rows:
        _log.info("catalog: %d rows now name their file as the library does, %d duplicates removed",
                  len(fix), len(drop))
    return len(rows)


def _in_batches(db_path: str, sql: str, rows, size: int = 500) -> None:
    """executemany in short transactions: other writers get the lock between."""
    from krevon.db_util import connect_db
    for i in range(0, len(rows), size):
        with connect_db(db_path) as db:
            db.executemany(sql, rows[i:i + size])
            db.commit()


def moved_relpath(old_realpath: str, new_realpath: str,
                  old_path: Optional[str]) -> Optional[str]:
    """A file's library-relative path after it moves from old_realpath to
    new_realpath — including into another folder (cross-season fixes move
    'Clarissa's Crush' from S01/ to S02/). Joining the new basename onto
    the OLD relative folder left rows whose relative path named a file
    that doesn't exist, and the schedule plays by that path. Worked out in
    the stored "/" form, whichever separator the real paths use (Windows,
    2026-11-30)."""
    if not old_path:
        return None
    import posixpath
    old_real = old_realpath.replace("\\", "/")
    new_real = new_realpath.replace("\\", "/")
    od, nd = posixpath.dirname(old_real), posixpath.dirname(new_real)
    rd = posixpath.dirname(old_path.replace("\\", "/"))
    name = posixpath.basename(new_real)
    if od == nd:
        return posixpath.join(rd, name)
    # The relative folder is the real folder's tail: strip the common
    # trailing components to find the two roots, then re-root.
    o, r = od.split("/"), rd.split("/") if rd else []
    k = 0
    while k < min(len(o), len(r)) and o[-1 - k] == r[-1 - k]:
        k += 1
    real_root = "/".join(o[:len(o) - k])
    rel_root = "/".join(r[:len(r) - k])
    if k == 0 or not (nd == real_root or nd.startswith(real_root + "/")):
        return posixpath.join(rd, name)
    tail = posixpath.relpath(nd, real_root) if nd != real_root else ""
    return posixpath.normpath(posixpath.join(rel_root, tail, name)) \
        if (rel_root or tail) else name


def cursor_paths(connection, derived_tag: str, tmdb_show_id: int):
    """Realpaths of a show's files carrying one TMDB identity."""
    return connection.execute(
        "SELECT realpath FROM library_entries WHERE category = 'shows' "
        "AND derived_tag = ? AND tmdb_show_id = ?",
        (derived_tag, tmdb_show_id)).fetchall()


def migrate_path_keyed_rows(cursor, old_realpath: str, new_realpath: str,
                            old_path: Optional[str] = None,
                            new_path: Optional[str] = None) -> Dict[str, int]:
    """Point every per-file record at a file's new location. OR IGNORE:
    if the new path somehow already has a row, that row wins and the
    old one is left behind rather than failing the relink."""
    moved: Dict[str, int] = {}
    pairs = [(t, c, old_realpath, new_realpath) for t, c in _REALPATH_KEYED]
    if old_path and new_path:
        pairs += [(t, c, old_path, new_path) for t, c in _RELPATH_KEYED]
    for table, col, old, new in pairs:
        if not old or not new or old == new:
            continue
        try:
            cursor.execute(
                f"UPDATE OR IGNORE {table} SET {col} = ? WHERE {col} = ?",
                (new, old))
            if cursor.rowcount:
                moved[table] = cursor.rowcount
        except Exception:  # noqa: BLE001 — table/column not created yet
            continue
    if old_path and new_path and old_path != new_path:
        # A station that already lists the file under its new name kept
        # the old row (OR IGNORE): that one is a duplicate now.
        try:
            cursor.execute(
                "DELETE FROM catalog_entries WHERE path = ? AND EXISTS (SELECT 1 FROM "
                "catalog_entries x WHERE x.station = catalog_entries.station "
                "AND x.tag IS catalog_entries.tag AND x.path = ?)", (old_path, new_path))
            if cursor.rowcount:
                moved["catalog_entries duplicates"] = cursor.rowcount
        except Exception:  # noqa: BLE001 — table not created yet
            pass
    if old_realpath and new_realpath and old_realpath != new_realpath:
        n = _relink_episode_still(cursor, old_realpath, new_realpath)
        if n:
            moved["episode_still_path"] = n
    return moved


# ---- episode stills follow their file (2026-12-07) ------------------------
#
# A still is cached as runtime/episode_stills/<sha1(realpath)[:16]><ext> and
# linked as "/library/episode-still?realpath=<the realpath>". When the file
# moves, the link is rewritten in the move's own transaction, and the move of
# the cached image is written down beside it (episode_still_moves); the image
# itself is moved only once that is committed (apply_episode_still_moves), so
# a move that rolls back leaves the image where its link still points.

_STILL_URL = "/library/episode-still?realpath="
_STILL_EXTS = (".jpg", ".jpeg", ".png", ".webp", ".gif")


def _still_url(realpath: str) -> str:
    from urllib.parse import quote
    return _STILL_URL + quote(realpath, safe="")


def ensure_still_moves(conn) -> None:
    """Create episode_still_moves when missing: at start (krevon/db_schema.py)."""
    conn.execute("CREATE TABLE IF NOT EXISTS episode_still_moves ("
                 "id INTEGER PRIMARY KEY, old_realpath TEXT NOT NULL, new_realpath TEXT NOT NULL)")


def _relink_episode_still(cursor, old_realpath: str, new_realpath: str) -> int:
    """Point the still links at the new realpath and note the image move."""
    old_url, new_url = _still_url(old_realpath), _still_url(new_realpath)
    changed = 0
    for table in ("library_entries", "catalog_entries"):
        try:
            cursor.execute(f"UPDATE {table} SET episode_still_path = ? WHERE episode_still_path = ?",
                           (new_url, old_url))
            changed += cursor.rowcount or 0
        except Exception:  # noqa: BLE001 — table/column not created yet
            continue
    try:
        cursor.execute("INSERT INTO episode_still_moves (old_realpath, new_realpath) VALUES (?, ?)",
                       (old_realpath, new_realpath))
    except Exception:  # noqa: BLE001 — no such table (a TV's copy): the image stays put
        pass
    return changed


def apply_episode_still_moves(db_path: str, still_dir: Optional[str] = None) -> int:
    """Move the cached images of committed moves, in the order they were
    made (a renumber goes A → pending → B), with the TMDB note that marks
    an image as TMDB's. Returns how many images moved."""
    from krevon.db_util import connect_db
    from krevon import tmdb_image_cache
    still_dir = still_dir or tmdb_image_cache.EPISODE_STILL_DIR
    name = tmdb_image_cache._sha1_basename
    with connect_db(db_path) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                          "AND name='episode_still_moves'").fetchone():
            return 0
        rows = db.execute("SELECT id, old_realpath, new_realpath FROM episode_still_moves "
                          "ORDER BY id").fetchall()
    if not rows:
        return 0
    moved_names = []
    dropped_names = []
    done_ids = []
    for row_id, old, new in rows:
        done_ids.append(row_id)
        if not os.path.isdir(still_dir):
            continue
        if any(os.path.exists(os.path.join(still_dir, name(new) + e)) for e in _STILL_EXTS):
            # The new file has its own still already: the old one is left
            # over, and nothing is left behind.
            for ext in _STILL_EXTS:
                try:
                    os.remove(os.path.join(still_dir, name(old) + ext))
                    dropped_names.append(name(old))
                except OSError:
                    pass
            continue
        for ext in _STILL_EXTS:
            src = os.path.join(still_dir, name(old) + ext)
            if os.path.exists(src):
                try:
                    os.replace(src, os.path.join(still_dir, name(new) + ext))
                    moved_names.append((name(old), name(new)))
                except OSError as e:
                    _log.warning("episode still not moved (%s): %s", src, e)
                break
    if moved_names or dropped_names:
        try:
            from krevon import tmdb_refresh
            tmdb_refresh.rename_image_notes("still", moved_names, drop=dropped_names)
        except Exception as e:  # noqa: BLE001 — the image moved; only its note is behind
            _log.warning("TMDB notes for moved stills not updated: %s", e)
    with connect_db(db_path) as db:
        db.executemany("DELETE FROM episode_still_moves WHERE id = ?", [(i,) for i in done_ids])
        db.commit()
    if moved_names or dropped_names:
        _log.info("episode stills: %d moved with their files, %d left over removed",
                  len(moved_names), len(dropped_names))
    return len(moved_names) + len(dropped_names)


def repair_episode_still_links(db_path: str) -> int:
    """Stills left behind by moves made before stills followed their file:
    a row whose link names a realpath the library no longer has gets a link
    to its own realpath, and the image is moved to match. Once at master
    start; a second run finds none. Reads first, then writes in small
    batches by rowid, so the write lock is never held for long. Returns
    how many links changed."""
    from urllib.parse import unquote
    from krevon.db_util import connect_db
    updates = {}
    moves = []
    with connect_db(db_path) as db:
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "library_entries" not in tables:
            return 0
        known = {r[0] for r in db.execute("SELECT realpath FROM library_entries")}
        noted = set()
        for table in ("library_entries", "catalog_entries"):
            if table not in tables:
                continue
            cols = {r[1] for r in db.execute(f"PRAGMA table_info({table})")}
            if not {"episode_still_path", "realpath"} <= cols:
                continue
            fixes = []
            for rowid, realpath, url in db.execute(
                    f"SELECT rowid, realpath, episode_still_path FROM {table} "
                    "WHERE episode_still_path LIKE ?", (_STILL_URL + "%",)):
                linked = unquote(url[len(_STILL_URL):])
                if not realpath or linked == realpath or linked in known or realpath not in known:
                    continue
                fixes.append((_still_url(realpath), rowid))
                if (linked, realpath) not in noted:
                    noted.add((linked, realpath))
                    moves.append((linked, realpath))
            updates[table] = fixes
    for table, fixes in updates.items():
        _in_batches(db_path, f"UPDATE {table} SET episode_still_path = ? WHERE rowid = ?", fixes)
    if moves and "episode_still_moves" in tables:
        _in_batches(db_path, "INSERT INTO episode_still_moves (old_realpath, new_realpath) "
                    "VALUES (?, ?)", moves)
    changed = sum(len(f) for f in updates.values())
    if changed:
        _log.info("episode stills: %d links now name their file", changed)
    apply_episode_still_moves(db_path)
    return changed


def _renamed_folder(old_realpath: str, new_realpath: str):
    """(old_dir, new_dir) for the folder whose rename moved this file:
    walk up both paths while the folder names still agree ("S01" ==
    "S01"); the first pair that differs is the renamed one. None when
    the file moved somewhere structurally different."""
    old_dir = os.path.dirname(old_realpath)
    new_dir = os.path.dirname(new_realpath)
    while old_dir != new_dir:
        ob, nb = os.path.basename(old_dir), os.path.basename(new_dir)
        if not ob or not nb:
            return None
        if ob != nb:
            if os.path.dirname(old_dir) != os.path.dirname(new_dir):
                return None
            return old_dir, new_dir
        old_dir, new_dir = os.path.dirname(old_dir), os.path.dirname(new_dir)
    return None


def _carry_folder_overrides(cursor, old_realpath: str,
                            new_realpath: str) -> None:
    """Folder-keyed TMDB overrides follow a show-folder rename. Runs
    per relinked file; after the first file the rows already point at
    the new folder, so the rest are no-ops."""
    pair = _renamed_folder(old_realpath, new_realpath)
    if not pair:
        return
    old_dir, new_dir = pair
    for table, col in (("path_tmdb_overrides", "path_prefix"),
                       ("show_tmdb_overrides", "show_dir")):
        try:
            cursor.execute(
                f"UPDATE OR IGNORE {table} SET {col} = ? || substr({col}, ?) "
                f"WHERE {col} = ? OR {col} LIKE ? ESCAPE '\\'",
                (new_dir, len(old_dir) + 1, old_dir,
                 old_dir.replace("\\", "\\\\").replace("%", "\\%")
                 .replace("_", "\\_") + "/%"))
            cursor.execute(
                f"UPDATE OR IGNORE {table} SET {col} = ? WHERE {col} = ?",
                (os.path.basename(new_dir), os.path.basename(old_dir)))
        except Exception:  # noqa: BLE001 — table not created yet
            continue


def _relink_update_with_enrichment_reset(cursor, orphan: Dict[str, Any],
                                         new_row: Dict[str, Any]) -> None:
    """Apply a relink (UPDATE realpath/path on the existing dbid).

    Location-derived columns travel WITH the file: the scanner already
    computed derived_tag / bump_theme / system / folder_id for the new
    location on the freshly-inserted row we're about to delete, while
    the surviving old row still carries the previous folder's values.
    Copy them over — otherwise a file moved between show folders keeps
    its old show tag forever (2026-09-27: Sailor Moon's five arc
    folders consolidated into one show dir, and 154 episodes stayed
    grouped under the four dead arc names).

    Enrichment reset, two triggers:
      * The rename made the filename newly parseable for season/episode
        (e.g. "07 - The Last Laugh.avi" → "S01E07 - ...") — clear
        `metadata_fetched_at`/`metadata_source` so the next post-scan
        TMDB pass picks the row up. Without this, the skip-list locks
        the row out forever after one failed 'tmdb_show_only' attempt.
      * derived_tag CHANGED — the file now lives under a different
        show, so the old TMDB identity is presumptively wrong; clear
        the whole TMDB shape (show_title / tmdb_show_id / episode
        fields) so it re-matches under its new home instead of
        dragging the old show's grouping along.
    """
    old_dbid = orphan["id"]
    old_realpath = orphan["realpath"]
    new_realpath = new_row["realpath"]
    new_path = new_row["path"]

    clear_enrichment = False
    try:
        from krevon.metadata.episode_parser import parse_episode_info
        old_parsed = parse_episode_info(old_realpath)
        new_parsed = parse_episode_info(new_realpath)
        old_has_se = bool(old_parsed and old_parsed.season is not None and old_parsed.episode is not None)
        new_has_se = bool(new_parsed and new_parsed.season is not None and new_parsed.episode is not None)
        if new_has_se and not old_has_se:
            clear_enrichment = True
    except Exception:
        pass

    tag_changed = ((orphan.get("derived_tag") or None)
                   != (new_row.get("derived_tag") or None))
    if tag_changed and orphan.get("derived_tag") \
            and new_row.get("derived_tag"):
        # Episode-match modes (title-matched / filename-locked /
        # audit-dismissed) key on derived_tag — a show-folder rename
        # must carry the mode along or its protection silently
        # detaches (2026-09-27). Same DB, same transaction; the
        # existing mode of an already-populated target tag wins.
        try:
            cursor.execute(
                "CREATE TABLE IF NOT EXISTS episode_match_modes ("
                "  derived_tag TEXT PRIMARY KEY,"
                "  mode        TEXT NOT NULL,"
                "  updated_at  TEXT)")
            cursor.execute(
                "INSERT OR IGNORE INTO episode_match_modes "
                "  (derived_tag, mode, updated_at) "
                "SELECT ?, mode, updated_at FROM episode_match_modes "
                " WHERE derived_tag = ?",
                (new_row["derived_tag"], orphan["derived_tag"]))
        except Exception:  # noqa: BLE001
            pass
        # Accepted needs-attention gaps are the operator's decisions
        # about this show — they follow the rename like the mode does.
        try:
            cursor.execute(
                "INSERT OR IGNORE INTO health_acks "
                "  (derived_tag, category, acked_count, acked_at) "
                "SELECT ?, category, acked_count, acked_at "
                "  FROM health_acks WHERE derived_tag = ?",
                (new_row["derived_tag"], orphan["derived_tag"]))
        except Exception:  # noqa: BLE001 — table not created yet
            pass
        _carry_folder_overrides(cursor, old_realpath, new_row["realpath"])

    migrate_path_keyed_rows(cursor, old_realpath, new_realpath,
                            orphan.get("path"), new_path)

    sets = ("realpath = ?, path = ?, derived_tag = ?, bump_theme = ?, "
            "system = ?, folder_id = ?, "
            "last_seen_at = CURRENT_TIMESTAMP, "
            "updated_at = CURRENT_TIMESTAMP")
    vals: List[Any] = [new_realpath, new_path,
                       new_row.get("derived_tag"), new_row.get("bump_theme"),
                       new_row.get("system"), new_row.get("folder_id")]
    if tag_changed:
        # list_unenriched_features gates on (show_title IS NULL OR
        # episode_title IS NULL) AND metadata_fetched_at IS NULL —
        # this reset must satisfy it or the row never re-enriches.
        # genres go too: they belong to the OLD show, and the genre
        # backfill agent refills NULL from the new home.
        sets += (", show_title = NULL, tmdb_show_id = NULL, "
                 "episode_title = NULL, episode_overview = NULL, "
                 "episode_air_date = NULL, episode_still_path = NULL, "
                 "genres = NULL, "
                 "metadata_fetched_at = NULL, metadata_source = NULL")
    elif clear_enrichment:
        sets += ", metadata_fetched_at = NULL, metadata_source = NULL"

    cursor.execute(
        "UPDATE library_entries SET " + sets + " WHERE id = ?",
        vals + [old_dbid],
    )


def ensure_health_acks(conn) -> None:
    """Create health_acks when missing: at start (krevon/db_schema.py,
    release review 2026-11-28) and before an acknowledgment is saved.

    Operator-acknowledged data gaps (2026-09-28 — a triage inbox that
    can never empty is a guilt list, and on a public release it's a
    support-question generator). Count-snapshot semantics: the show only
    re-flags if a category's missing count GROWS past what the operator
    accepted."""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS health_acks ("
        "  derived_tag TEXT NOT NULL,"
        "  category    TEXT NOT NULL,"
        "  acked_count INTEGER NOT NULL,"
        "  acked_at    TEXT,"
        "  PRIMARY KEY (derived_tag, category))")


def _schema_unstamped(cursor) -> bool:
    """True while the database carries no schema version (db_schema's
    PRAGMA user_version, written at the end of a start): one-time repairs
    for databases from before versions were recorded run only then."""
    try:
        return int(cursor.execute("PRAGMA user_version").fetchone()[0]) == 0
    except Exception:  # noqa: BLE001
        return False


def compute_partial_hash(realpath: str) -> Optional[str]:
    """Cheap content fingerprint: sha1 of (head 64KB || tail 64KB || size).

    Used by reconcile_renames as a tiebreaker when multiple new files
    share an orphan's (file_size, mtime). The head + tail bytes
    distinguish distinct files reliably even at identical durations
    (video container headers + trailers differ between distinct files),
    and they're cheap to read — typically a few ms even on a NAS.

    Returns None on any I/O error; callers treat None as "no fingerprint
    available" and fall back to the next reconciliation tier.
    """
    try:
        import hashlib
        import os as _os
        size = _os.path.getsize(realpath)
        chunk = 64 * 1024
        h = hashlib.sha1()
        with open(realpath, "rb") as f:
            head = f.read(chunk)
            h.update(head)
            if size > 2 * chunk:
                f.seek(max(0, size - chunk))
                h.update(f.read(chunk))
            elif size > chunk:
                # File is between 64KB and 128KB — head already covered
                # what we'd hash for tail. Re-read the second half so the
                # hash genuinely depends on the full file.
                f.seek(chunk)
                h.update(f.read(chunk))
            # Files <= 64KB: head IS the whole file; nothing else to add
        h.update(str(size).encode())
        return h.hexdigest()
    except Exception:
        return None


# Fields that are user-settable (TMDB enrichment, manual overrides)
# vs derived (path, title, duration, content_type from scanner).
# Used by upsert to know what to preserve on conflict.
_TMDB_FIELDS = (
    "show_title", "season_number", "episode_number", "episode_title",
    "episode_overview", "episode_air_date", "episode_still_path",
    "tmdb_show_id", "metadata_source", "metadata_fetched_at",
    "season_poster_url",
)


class LibraryIO:
    """DB I/O for library_entries + station_rotation.

    Same connection pattern as CatalogIO (one connection per call,
    no shared cursors). Cheap; SQLite handles this well at
    Krevon-scale traffic.
    """

    def __init__(self):
        self.db_path = StationManager().server_conf["db_path"]
        ident = _db_identity(self.db_path)
        if ident is not None and ident in _tables_ready:
            return
        with _tables_lock:
            self._init_tables()
            ident = _db_identity(self.db_path)
            if ident is not None:
                _tables_ready.add(ident)

    # ------------------------------------------------------------------
    # Schema
    # ------------------------------------------------------------------

    def _init_tables(self) -> None:
        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS library_entries (
                    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
                    realpath              TEXT NOT NULL UNIQUE,
                    path                  TEXT NOT NULL,
                    title                 TEXT NOT NULL,
                    duration              REAL NOT NULL,
                    -- File state cache (incremental scan support).
                    -- Populated by scanner from os.stat. When the on-
                    -- disk file's stat matches the row's cached values
                    -- the scanner skips ffprobe / NFO / sidecar / ID3
                    -- reads and just touches last_seen_at.
                    file_size             INTEGER,
                    mtime                 REAL,
                    derived_tag           TEXT,
                    content_type          TEXT NOT NULL DEFAULT 'feature',
                    media_type            TEXT NOT NULL DEFAULT 'video',
                    hints                 TEXT,
                    -- TMDB enrichment (mirrors catalog_entries shape)
                    show_title            TEXT,
                    season_number         INTEGER,
                    episode_number        INTEGER,
                    episode_title         TEXT,
                    episode_overview      TEXT,
                    episode_air_date      TEXT,
                    episode_still_path    TEXT,
                    tmdb_show_id          INTEGER,
                    metadata_source       TEXT,
                    metadata_fetched_at   TIMESTAMP,
                    -- Lifecycle
                    last_seen_at          TIMESTAMP NOT NULL,
                    created_at            TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at            TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_library_realpath ON library_entries(realpath)")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_library_derived_tag ON library_entries(derived_tag)")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_library_content_type ON library_entries(content_type)")

            # Pending manual-reconcile queue for ambiguous renames.
            # reconcile_renames() pairs orphaned rows with newly-inserted
            # rows by (size, mtime); when the match isn't unique, we
            # leave the orphan alive (delete_orphans skips rows in this
            # table) and the operator picks the right partner via the
            # /library/reconcile UI. Created here so subqueries against
            # it are always safe even on a fresh DB.
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS library_pending_reconcile (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    old_dbid INTEGER NOT NULL,
                    old_realpath TEXT NOT NULL,
                    candidate_new_realpaths TEXT NOT NULL,
                    detected_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    resolution TEXT,
                    chosen_new_realpath TEXT,
                    resolved_at TIMESTAMP
                )
            """)
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_pending_reconcile_unresolved "
                           "ON library_pending_reconcile(resolution) WHERE resolution IS NULL")

            # Migration: add category column so the UI can distinguish
            # TV Shows vs Movies (both are content_type=feature for the
            # scheduler, but presentation needs to split them). Stores
            # the library_roots key the file came from at scan time
            # ('shows', 'movies', 'commercials', 'bumps', 'specials',
            # …). Nullable for back-compat with rows that pre-date this
            # column; next rebuild populates them.
            cursor.execute("PRAGMA table_info(library_entries)")
            existing_cols = {row[1] for row in cursor.fetchall()}
            if "category" not in existing_cols:
                cursor.execute("ALTER TABLE library_entries ADD COLUMN category TEXT")
                cursor.execute("CREATE INDEX IF NOT EXISTS idx_library_category ON library_entries(category)")

            # PPV migration: capture full NFO data + local poster path
            # so PPV's listing endpoint can read everything from the
            # library instead of scanning disk per request.
            #   description    — short overview (NFO line 3 OR TMDB
            #                    overview)
            #   release_year   — year for movies (NFO line 2 cleaned
            #                    OR TMDB release_date[:4])
            #   image_url      — fully-resolved poster URL: either a
            #                    local /ppv/image/... path (when sibling
            #                    .jpg/.png exists) or a TMDB CDN URL
            #                    when only TMDB has art. NULL = no
            #                    poster known.
            if "description" not in existing_cols:
                cursor.execute("ALTER TABLE library_entries ADD COLUMN description TEXT")
            if "release_year" not in existing_cols:
                cursor.execute("ALTER TABLE library_entries ADD COLUMN release_year TEXT")
            if "image_url" not in existing_cols:
                cursor.execute("ALTER TABLE library_entries ADD COLUMN image_url TEXT")
            # M5b follow-up: store the SEASON poster on every TV episode
            # row in addition to the per-episode still. This is used
            # for browse-by-show UIs where a uniform season poster reads
            # better than a wall of episode stills. Populated by
            # library_enrich during the same TMDB pass that fills the
            # episode still. Movies + specials don't use it (image_url
            # already covers them).
            if "season_poster_url" not in existing_cols:
                cursor.execute("ALTER TABLE library_entries ADD COLUMN season_poster_url TEXT")

            # Show-level poster (TMDB /tv/{id}.poster_path). Distinct
            # from season_poster_url — TMDB shows often have a
            # different "main" image than any single season cover
            # (e.g. Star Trek: Voyager). Powers the TV Shows browse
            # page where a show needs ONE representative image.
            # Replicated across all rows of the same show (same
            # pattern as season_poster_url) so the UI doesn't need
            # to JOIN.
            if "show_poster_url" not in existing_cols:
                cursor.execute("ALTER TABLE library_entries ADD COLUMN show_poster_url TEXT")

            # Movie backdrop (TMDB /movie/{id}.backdrop_path). 16:9
            # landscape art for the on-TV guide top panel and
            # anywhere else that wants a hero image rather than a
            # portrait poster. image_url stays the portrait poster
            # for movies (used in browse-by-movie grids); this is the
            # complementary landscape art. NULL on TV episodes and
            # any movie TMDB didn't return a backdrop for.
            # 2026-05-09: introduced after the on-TV guide top panel
            # was cropping movie posters when an override was active.
            if "movie_backdrop_path" not in existing_cols:
                cursor.execute(
                    "ALTER TABLE library_entries ADD COLUMN movie_backdrop_path TEXT"
                )

            # Bump theming (2026-04-23): for entries in the bumps
            # category, this is the second-level subfolder name (the
            # "theme") if any. The first-level subfolder is the
            # station name (stored in derived_tag), so files under
            # bumps/AfterHours/holiday/xmas.mp4 land as
            # derived_tag='AfterHours', bump_theme='holiday'. Files
            # directly under a station's bump folder
            # (bumps/AfterHours/intro.mp4) get bump_theme=NULL.
            # NULL on every non-bump category. Powers themed bump
            # selection driven by Pool Calendar bump rules.
            if "bump_theme" not in existing_cols:
                cursor.execute("ALTER TABLE library_entries ADD COLUMN bump_theme TEXT")
                cursor.execute("CREATE INDEX IF NOT EXISTS idx_library_bump_theme "
                               "ON library_entries(bump_theme)")

            # Incremental scan support (2026-05-03): cache file size +
            # mtime so the scanner can skip the expensive ffprobe / NFO
            # / sidecar / ID3 read on files that haven't changed since
            # last scan. Without these, every scan re-processed every
            # file regardless of whether it changed — making a 10k-row
            # library multi-minute on every hourly tick. With them,
            # steady-state scans only do real work on new + changed
            # rows. Existing rows pre-migration have NULL — first scan
            # after deploy populates them, subsequent scans are fast.
            if "file_size" not in existing_cols:
                cursor.execute("ALTER TABLE library_entries ADD COLUMN file_size INTEGER")
            if "mtime" not in existing_cols:
                cursor.execute("ALTER TABLE library_entries ADD COLUMN mtime REAL")

            # Content fingerprint (2026-05-07): partial sha1 of (head 64KB
            # || tail 64KB || file_size) used as a tiebreaker when
            # reconcile_renames finds multiple new files that share the
            # same (size, mtime) as an orphaned row. Off by default —
            # enable via the /library/settings endpoint or the Library
            # Settings section of the features page. NULL means "not
            # computed yet"; the scanner fills it on insert when the
            # toggle is on.
            if "partial_hash" not in existing_cols:
                cursor.execute("ALTER TABLE library_entries ADD COLUMN partial_hash TEXT")
                cursor.execute("CREATE INDEX IF NOT EXISTS idx_library_partial_hash "
                               "ON library_entries(partial_hash) WHERE partial_hash IS NOT NULL")

            # Music metadata (2026-04-24): audio rows get their own
            # first-class fields rather than overloading show_title /
            # episode_title. Populated at scan time by library_scanner
            # via mutagen ID3 / Vorbis / MP4 tag extraction. NULL on
            # non-audio rows. image_url (declared above) holds the
            # album art URL for music rows.
            for col in ("artist", "album", "track_title"):
                if col not in existing_cols:
                    cursor.execute(f"ALTER TABLE library_entries ADD COLUMN {col} TEXT")
            if "track_number" not in existing_cols:
                cursor.execute("ALTER TABLE library_entries ADD COLUMN track_number INTEGER")
            # Admin override — pin a MusicBrainz artist MBID so the
            # enricher doesn't have to search. Mirrors tmdb_show_id's
            # role for TV Shows. NULL means "auto-match by name."
            # Replicated across every row of an artist the same way
            # tmdb_show_id is replicated across every episode.
            if "musicbrainz_artist_id" not in existing_cols:
                cursor.execute("ALTER TABLE library_entries ADD COLUMN musicbrainz_artist_id TEXT")
            # Admin-managed poster override. The scanner + enricher
            # maintain image_url (embedded art / Cover Art Archive);
            # when the user manually pins a poster URL in the edit
            # form we store it here so subsequent refetches don't
            # clobber the choice. Effective poster is COALESCE(
            # poster_override_url, image_url).
            if "poster_override_url" not in existing_cols:
                cursor.execute("ALTER TABLE library_entries ADD COLUMN poster_override_url TEXT")
            # Per-album overrides. Album-level values (release MBID,
            # album name) get written to EVERY track row of that album
            # so a simple SELECT can always read them; the API updates
            # all members in one UPDATE. Track-level override is
            # per-row.
            #   musicbrainz_release_id    — pin album to a specific
            #                                MusicBrainz release
            #                                (skips search in enricher)
            #   album_override            — rename album in UI + OSD
            #                                (display = COALESCE(
            #                                album_override, album))
            #   track_title_override      — rename an individual track
            if "musicbrainz_release_id" not in existing_cols:
                cursor.execute("ALTER TABLE library_entries ADD COLUMN musicbrainz_release_id TEXT")
            if "album_override" not in existing_cols:
                cursor.execute("ALTER TABLE library_entries ADD COLUMN album_override TEXT")
            if "track_title_override" not in existing_cols:
                cursor.execute("ALTER TABLE library_entries ADD COLUMN track_title_override TEXT")
            # artist_override — pin a track's artist so a multi-artist
            # tag ("NOFX,Avenged Sevenfold") doesn't keep splitting it
            # into its own group on every rescan. Scanner only writes
            # `artist`; this column is never touched by scans, so the
            # pin survives. Browse/sort group on
            # COALESCE(artist_override, artist, derived_tag).
            if "artist_override" not in existing_cols:
                cursor.execute("ALTER TABLE library_entries ADD COLUMN artist_override TEXT")
            # has_embedded_sub: 1 if the video container has a
            # subtitle stream, 0 if not, NULL if unknown/not-probed
            # (rom/audio, or pre-migration rows until a rescan). Set
            # at scan time from the SAME ffprobe that reads duration
            # (zero extra cost) so the "needs subtitles" filter can
            # tell embedded-sub episodes from truly-missing ones
            # without an ffprobe storm. (Bug: Beef flagged despite
            # all eps having embedded subs, 2026-05-17.)
            if "has_embedded_sub" not in existing_cols:
                cursor.execute("ALTER TABLE library_entries ADD COLUMN has_embedded_sub INTEGER")
            # genres: JSON array of TMDB genre NAME strings (e.g.
            # ["Action","Science Fiction"]). Populated from the
            # genre_ids TMDB already returns on search/movie + the
            # `genres` array on /tv/{id} — no extra API calls; the
            # id→name maps are static (krevon.tmdb_genres). Powers the
            # PPV channel + Movies-page genre filter. NULL until a
            # scan/enrich or the backfill pass fills it.
            if "genres" not in existing_cols:
                cursor.execute("ALTER TABLE library_entries ADD COLUMN genres TEXT")
            # preferred_audio_lang: ISO-639 language code (e.g. "eng",
            # "jpn") the player should select when a file has multiple
            # audio tracks. NULL/empty = use the file's default track.
            # Set per-show in the portal (applies to all episodes); read
            # by web_hls (transcode) + the on-device players (mpv alang).
            if "preferred_audio_lang" not in existing_cols:
                cursor.execute(
                    "ALTER TABLE library_entries "
                    "ADD COLUMN preferred_audio_lang TEXT")
            # preferred_subtitle_lang: ISO-639 code the player should
            # auto-enable (subtitles ON in that language) when a file
            # has matching subs. NULL/empty = subtitles off by default
            # (the historical behavior). Set per-show in the portal;
            # honored by web_hls (DEFAULT=YES rendition) + the on-device
            # players (auto-select sid on tune).
            if "preferred_subtitle_lang" not in existing_cols:
                cursor.execute(
                    "ALTER TABLE library_entries "
                    "ADD COLUMN preferred_subtitle_lang TEXT")
            # Music-video info strap (MTV-style lower-third, 2026-05-31).
            # Populated by music_video_enricher (IMVDb credits → director +
            # video year + canonical artist/title; MusicBrainz → album +
            # record label). Independent of the audio `artist`/`album`
            # columns above (those serve the audio music channel) so the
            # two features never collide. NULL on non-music-video rows.
            #   mv_is_music_video: 1 = classified as a music video (matched
            #     + above the confidence gate) → eligible for the strap;
            #     0 = evaluated and NOT a music video (an MTV special, etc.)
            #     → no strap; NULL = not yet evaluated.
            #   mv_override: manual classification pin — NULL = auto (trust
            #     the enricher), 1 = force "is a music video", 0 = force
            #     "exclude". Survives re-enrichment (the enricher never
            #     overwrites a non-NULL override).
            # mv_manual: JSON dict of OPERATOR-set field overrides, e.g.
            #   {"mv_album": "Nevermind", "mv_label": "DGC Records"}.
            #   Overlaid on top of the enricher's auto fields at read time
            #   (manual wins), so a manual edit survives re-enrichment — the
            #   enricher keeps writing the auto columns but they're shadowed.
            #   Same "manual wins, never clobbered" contract as mv_override,
            #   but per-field instead of just the classification pin.
            for _c in ("mv_artist", "mv_title", "mv_album", "mv_director",
                       "mv_label", "mv_year", "mv_imvdb_id", "mv_source",
                       "mv_enriched_at", "mv_manual"):
                if _c not in existing_cols:
                    cursor.execute(
                        f"ALTER TABLE library_entries ADD COLUMN {_c} TEXT")
            if "mv_is_music_video" not in existing_cols:
                cursor.execute(
                    "ALTER TABLE library_entries "
                    "ADD COLUMN mv_is_music_video INTEGER")
            if "mv_override" not in existing_cols:
                cursor.execute(
                    "ALTER TABLE library_entries "
                    "ADD COLUMN mv_override INTEGER")
            # Count of enrichment attempts — lets the music-video enrich
            # agent bound how many times it retries an entry whose
            # album/label came back blank (MusicBrainz timeouts), so it
            # fills coverage over time without re-hitting the APIs forever.
            if "mv_enrich_attempts" not in existing_cols:
                cursor.execute(
                    "ALTER TABLE library_entries "
                    "ADD COLUMN mv_enrich_attempts INTEGER")
            # PPV split: movies become their own first-class library
            # category; `ppv_available` is the user's opt-in flag for
            # rental. PPV station filters `category=movies AND
            # ppv_available=1`; Movies library page toggles it via
            # checkbox. Unflagged movies stay scheduleable (programming
            # overlay slots, genre pools, sequences) but don't list on
            # the PPV channel carousel.
            #
            # One-shot migration (below) flips every existing
            # category='movies' row to 1 so current PPV behavior is
            # preserved; future scans leave new rows at the 0 default
            # so adding files means intentionally opting in.
            if "ppv_available" not in existing_cols:
                cursor.execute("ALTER TABLE library_entries ADD COLUMN ppv_available INTEGER DEFAULT 0")
                # Pre-existing rows: flag all movies as rentable so
                # the PPV carousel doesn't go empty on the first boot
                # after deploy. Runs ONCE at the ALTER boundary — the
                # `if "ppv_available" not in existing_cols` guard
                # ensures it doesn't re-flip on subsequent boots.
                cursor.execute("""
                    UPDATE library_entries
                       SET ppv_available = 1
                     WHERE category = 'movies'
                """)
                migrated = cursor.rowcount
                if migrated:
                    _log.info(
                        "ppv_available migration: flagged %d existing movie(s) as rentable",
                        migrated,
                    )
            elif _schema_unstamped(cursor):
                # Self-heal pass for installs where the column existed
                # at DB-init time but movies were inserted by a buggy
                # earlier scanner that didn't set ppv_available
                # explicitly (the upsert relied on the column DEFAULT
                # 0, so every brand-new movie arrived opted-out and
                # the PPV channel rendered "no content available").
                #
                # Heuristic: if there are movies AND every single one
                # is ppv_available=0, that's the symptom of the bug.
                # It runs ONCE per database: only while the database has
                # no schema version stamped yet (db_schema stamps it at
                # the end of the first start, so the stamp records that
                # this ran). Run at every start it turned every movie
                # back on after an owner switched them all off ("no PPV
                # here"); the scanner has long set new movies rentable.
                cursor.execute("""
                    SELECT
                        SUM(CASE WHEN ppv_available = 1 THEN 1 ELSE 0 END) AS flagged,
                        COUNT(*) AS total
                      FROM library_entries
                     WHERE category = 'movies'
                """)
                row = cursor.fetchone()
                if row and row[1] and row[1] > 0 and (row[0] or 0) == 0:
                    cursor.execute("""
                        UPDATE library_entries
                           SET ppv_available = 1
                         WHERE category = 'movies'
                    """)
                    healed = cursor.rowcount
                    if healed:
                        _log.info(
                            "ppv_available self-heal: flagged %d movie(s) "
                            "as rentable (all were unflagged — symptom of "
                            "buggy upsert that didn't set the field)",
                            healed,
                        )
            # Per-movie credit-price override. NULL or 1 = default
            # (1 credit per rental). Admin sets higher for premium
            # titles via the popup on the PPV admin page. Separate
            # guard from ppv_available because that column shipped
            # first; test rigs already past that boundary need to
            # pick up ppv_price on their next boot.
            if "ppv_price" not in existing_cols:
                cursor.execute("ALTER TABLE library_entries ADD COLUMN ppv_price INTEGER DEFAULT 1")

            # Games library (2026-04-25). Each ROM under
            # library_roots.games gets a row with category='games' and
            # `system` set to the immediate subfolder name (nes, snes,
            # genesis, n64, ps1…). The system field powers the per-
            # system browse pages and lets the IGDB enricher constrain
            # platform searches. release_year + description + image_url
            # already exist (PPV migration); they get reused for games.
            # ppv_available + ppv_price reused if/when we add a "rent
            # this game" flow.
            if "system" not in existing_cols:
                cursor.execute("ALTER TABLE library_entries ADD COLUMN system TEXT")
                cursor.execute("CREATE INDEX IF NOT EXISTS idx_library_system ON library_entries(system)")
            # Games-specific IGDB metadata. Mirrors the
            # tmdb_show_id / metadata_source pattern used for TV/movies.
            # Single id from IGDB's /games endpoint; fetched_at lives
            # in the existing metadata_fetched_at column.
            if "igdb_game_id" not in existing_cols:
                cursor.execute("ALTER TABLE library_entries ADD COLUMN igdb_game_id INTEGER")

            # Phase 1.5 of KREVON_GLOBAL_TAGS rollout (2026-05-09):
            # universal UUID identity for library_entries.
            #
            # Adds a `uuid` column alongside the existing INTEGER `id`.
            # Existing INTEGER-id references (liquid_blocks.content_json,
            # tag_assignments, station_rotation, etc.) keep working —
            # this column does NOT replace the PK. It's a forward-
            # compatible secondary identifier so:
            #
            #   1. New tables (Phase 2 tag_membership_rules.ref_value
            #      for static_item rules) can reference entries by UUID
            #   2. Future multi-node / cross-install merge has a
            #      collision-free identity primitive
            #   3. Future external API endpoints look like
            #      /api/entries/{uuid} not /api/entries/{integer}
            #   4. DB rebuild from scratch preserves identity if we
            #      ever back the UUIDs up to a sidecar
            #
            # Generation: uuid4 (random). Each new INSERT generates one
            # in upsert_entry (see below). Backfill happens in this
            # migration block — every existing row gets a UUID once,
            # at the column-add boundary.
            if "uuid" not in existing_cols:
                cursor.execute("ALTER TABLE library_entries ADD COLUMN uuid TEXT")
                # Backfill: stamp uuid on every existing row.
                # Done in batches to avoid one giant transaction on a
                # ~10k-row table; sqlite handles this fine but we keep
                # it tidy.
                cursor.execute(
                    "SELECT id FROM library_entries WHERE uuid IS NULL"
                )
                missing = [r[0] for r in cursor.fetchall()]
                for row_id in missing:
                    cursor.execute(
                        "UPDATE library_entries SET uuid = ? WHERE id = ?",
                        (str(uuid.uuid4()), row_id),
                    )
                if missing:
                    _log.info(
                        "library_entries uuid backfill: stamped %d row(s)",
                        len(missing),
                    )
                cursor.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS idx_library_entries_uuid "
                    "ON library_entries(uuid)"
                )
            # Defensive AFTER INSERT trigger: catches any future code
            # path that INSERTs without setting uuid. The existing
            # upsert_entry sets it Python-side via str(uuid.uuid4()),
            # so this trigger is mostly a safety net (ON CONFLICT
            # preserves existing values; trigger only fires if the
            # INSERT itself produced NEW.uuid IS NULL).
            from krevon.db_util import make_uuid_trigger_sql
            cursor.execute(make_uuid_trigger_sql("library_entries"))

            # Phase 1 of KREVON_GLOBAL_TAGS rollout (2026-05-09):
            # folder_id stamps each library_entries row with the UUID of
            # the library_folders row that physically contains it. Set
            # by the library scanner during _index_file. NULL means the
            # row predates the global-tags scaffolding OR sits at a
            # library_root with no derived_tag (i.e. files at category
            # root, no immediate-subfolder context). The global-tags
            # consumer code in Phase 3+ uses this column to resolve
            # folder_ref membership rules; nothing reads it in Phase 1.
            #
            # No FK constraint declared — sqlite would treat it as a
            # soft hint anyway (FKs require PRAGMA foreign_keys=ON,
            # which Krevon doesn't enable). The consolidate-folders
            # post-scan pass + the rename-aware reconcile flow both
            # treat this as a soft pointer and tolerate stale values.
            if "folder_id" not in existing_cols:
                cursor.execute(
                    "ALTER TABLE library_entries ADD COLUMN folder_id TEXT"
                )
                cursor.execute(
                    "CREATE INDEX IF NOT EXISTS idx_library_folder_id "
                    "ON library_entries(folder_id)"
                )

            # Phase 1 of KREVON_GLOBAL_TAGS rollout: library_folders
            # and library_shows identity tables.
            #
            # library_folders carries one row per distinct folder under
            # a library_root that hosts content (i.e. one per derived_tag
            # value, per category). Identity (id) is a UUID — survives
            # folder renames via the consolidate-folders post-scan pass
            # which detects renames by correlating entries' new realpaths
            # with their existing folder_id. The reconcile-renames flow
            # (existing) preserves library_entries.folder_id when it
            # relinks an orphan to a new realpath, and the consolidation
            # pass then updates the folder row's current_path to match
            # the entries' new parent — same UUID throughout.
            #
            # No code reads this table in Phase 1 — it's pure scaffolding
            # populated by the scanner. Phase 3 wires it into the catalog
            # for tag resolution.
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS library_folders (
                    id              TEXT PRIMARY KEY,
                    current_path    TEXT NOT NULL UNIQUE,
                    derived_tag     TEXT NOT NULL,
                    parent_id       TEXT,
                    rename_history  TEXT,
                    first_seen_at   TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    last_seen_at    TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_library_folders_path "
                "ON library_folders(current_path)"
            )
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_library_folders_derived_tag "
                "ON library_folders(derived_tag)"
            )
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_library_folders_parent "
                "ON library_folders(parent_id)"
            )

            # library_shows: stable identity for TV shows, anchored on
            # tmdb_show_id when present and on a folder UUID otherwise.
            # Built post-scan by build_show_identities() which walks TV
            # category folders and creates/updates one row per show. The
            # primary_folder_id points at the library_folders row that
            # is the "main" folder for this show (typically the only one,
            # but split-disk scenarios could have multiple folders for
            # the same show — we pick the first encountered).
            #
            # fallback_key is "tmdb:NNN" when tmdb_show_id is set, or
            # "folder:<uuid>" otherwise. The TMDB enrichment pass migrates
            # a folder-anchored row to tmdb-anchored when a tmdb_show_id
            # is added later (per locked Q3 in KREVON_GLOBAL_TAGS.md §10).
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS library_shows (
                    id                  TEXT PRIMARY KEY,
                    tmdb_show_id        INTEGER UNIQUE,
                    display_show_title  TEXT NOT NULL,
                    primary_folder_id   TEXT,
                    fallback_key        TEXT NOT NULL UNIQUE,
                    first_seen_at       TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    last_seen_at        TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_library_shows_tmdb "
                "ON library_shows(tmdb_show_id)"
            )
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_library_shows_folder "
                "ON library_shows(primary_folder_id)"
            )

            cursor.execute("""
                CREATE TABLE IF NOT EXISTS station_rotation (
                    station        TEXT NOT NULL,
                    realpath       TEXT NOT NULL,
                    play_count     INTEGER NOT NULL DEFAULT 0,
                    last_played_at TIMESTAMP,
                    PRIMARY KEY (station, realpath)
                )
            """)
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_station_rotation_station ON station_rotation(station)")

            # On-demand music channel — user playlists (master-global;
            # one source of truth, every TV shares them). Tracks
            # reference library_entries.id so a rescan that moves a
            # file keeps the playlist intact (we join live for the
            # current realpath/title). `position` is 0-based and kept
            # contiguous by the add/remove helpers.
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS music_playlists (
                    id          INTEGER PRIMARY KEY AUTOINCREMENT,
                    name        TEXT NOT NULL,
                    created_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS music_playlist_tracks (
                    playlist_id INTEGER NOT NULL,
                    entry_id    INTEGER NOT NULL,
                    position    INTEGER NOT NULL,
                    added_at    TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (playlist_id, position)
                )
            """)
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_mpt_playlist "
                "ON music_playlist_tracks(playlist_id)"
            )
            # Recently played — master-global, one row per (kind,ref)
            # so re-playing the same artist/playlist just bumps its
            # timestamp instead of duplicating. kind ∈ {artist,playlist};
            # ref = artist name or playlist id (as text).
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS music_recent (
                    kind       TEXT NOT NULL,
                    ref        TEXT NOT NULL,
                    title      TEXT NOT NULL,
                    art        TEXT,
                    played_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (kind, ref)
                )
            """)

            # -----------------------------------------------------------
            # In-browser TV-show watch progress (continue-watching) +
            # pre-transcoded web-friendly variant siblings. Phase A.1 of
            # the in-browser TV-Shows-on-demand feature (2026-05-18).
            # -----------------------------------------------------------

            # Per-user position store keyed (user_id, entry_uuid). Upserted
            # every ~10s by the web player + on pause + on close. The
            # updated_at index drives the "Continue Watching" rail
            # (ORDER BY updated_at DESC). completed_at flips when the
            # user crosses 95% of duration so a finished episode falls
            # out of the rail and "Next ▶" treats it as done.
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS watch_progress (
                    user_id          TEXT NOT NULL,
                    entry_uuid       TEXT NOT NULL,
                    position_seconds REAL NOT NULL,
                    duration_seconds REAL,
                    completed_at     TIMESTAMP,
                    updated_at       TIMESTAMP NOT NULL,
                    PRIMARY KEY (user_id, entry_uuid)
                )
            """)
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS ix_watch_progress_recent "
                "ON watch_progress(user_id, updated_at DESC)"
            )

            # Pre-transcoded web variants (Phase A.1 ships 'web_720p'
            # only). One row per (source_uuid, variant_label). Status
            # flows queued → transcoding → ready (or failed). The
            # /library/entries/{uuid}/playable endpoint joins on this
            # to expose available variants; the "Make web copy" button
            # on episode cards POSTs /web-copy which inserts a queued
            # row and hands the job to the existing transcode worker.
            # output_path is relative to the media root; the convention
            # is media/.web_variants/<source_uuid>/<variant_label>.mp4
            # so web copies don't pollute the library scan.
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS web_variants (
                    id             INTEGER PRIMARY KEY AUTOINCREMENT,
                    source_uuid    TEXT NOT NULL,
                    variant_label  TEXT NOT NULL,
                    status         TEXT NOT NULL,
                    output_path    TEXT,
                    duration_seconds REAL,
                    size_bytes     INTEGER,
                    queued_at      TIMESTAMP NOT NULL,
                    finished_at    TIMESTAMP,
                    error          TEXT,
                    UNIQUE(source_uuid, variant_label)
                )
            """)
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS ix_web_variants_status "
                "ON web_variants(status)"
            )

            cursor.close()
            connection.commit()

    # ------------------------------------------------------------------
    # library_entries CRUD
    # ------------------------------------------------------------------

    def get_size_mtime_by_realpath(self, realpath: str):
        """Cheap probe used by the scanner's incremental fast-path.
        Returns (file_size, mtime) tuple if the row exists, else None.
        Both fields may be None on legacy rows that pre-date the
        incremental scan migration — caller treats that as a cache
        miss + does the full scan, which then populates both columns.
        """
        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            cursor.execute(
                "SELECT file_size, mtime FROM library_entries "
                "WHERE realpath = ?",
                (realpath,),
            )
            row = cursor.fetchone()
            cursor.close()
            if row is None:
                return None
            return (row[0], row[1])

    def touch_last_seen(self, realpath: str) -> int:
        """Bump last_seen_at to now without rewriting any other column.
        Used by the scanner's incremental skip path so orphan-pruning
        (which gates on last_seen_at) still treats unchanged-but-still-
        present files as live. Returns rowcount."""
        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            cursor.execute(
                "UPDATE library_entries "
                "SET last_seen_at = CURRENT_TIMESTAMP "
                "WHERE realpath = ?",
                (realpath,),
            )
            n = cursor.rowcount
            cursor.close()
            connection.commit()
            return n

    def upsert_entry(self, *, realpath: str, path: str, title: str,
                     duration: float, derived_tag: Optional[str],
                     content_type: str = "feature",
                     media_type: str = "video",
                     hints: Optional[List[Any]] = None,
                     category: Optional[str] = None,
                     description: Optional[str] = None,
                     release_year: Optional[str] = None,
                     image_url: Optional[str] = None,
                     movie_backdrop_path: Optional[str] = None,
                     bump_theme: Optional[str] = None,
                     artist: Optional[str] = None,
                     album: Optional[str] = None,
                     track_title: Optional[str] = None,
                     track_number: Optional[int] = None,
                     system: Optional[str] = None,
                     file_size: Optional[int] = None,
                     mtime: Optional[float] = None,
                     has_embedded_sub: Optional[int] = None,
                     folder_id: Optional[str] = None) -> int:
        """Insert or update a library entry. Returns the row id.

        Preserves TMDB enrichment fields on conflict — the scanner
        populates the file-derived columns, while the enricher
        populates TMDB columns separately. We don't want a re-scan
        to wipe enrichment results.

        Updates `last_seen_at` to CURRENT_TIMESTAMP every call so a
        post-scan sweep can identify orphans (rows whose files
        disappeared from disk).
        """
        hints_json = json.dumps(hints) if hints else None
        # Per-category default for the PPV-rentable flag. Movies are
        # opt-OUT (rentable by default — admin can toggle off via the
        # Movies library page); every other category is opt-IN
        # (commercials / bumps / shows / music / games never appear
        # on a PPV channel without explicit configuration).
        #
        # The column's DEFAULT 0 is preserved for back-compat, but
        # specifying the value here on INSERT means brand-new movie
        # rows in a fresh install carry the right flag without
        # depending on the one-shot migration that runs only at the
        # column-ALTER boundary. Without this, a fresh install
        # produces an empty PPV channel because no row was present
        # when the migration ran. The ON CONFLICT clause below does
        # NOT touch ppv_available, so a user's manual unflag in the
        # admin UI persists across rescans.
        ppv_available_default = 1 if (category or "").lower() == "movies" else 0
        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            cursor.execute(
                """INSERT INTO library_entries
                       (realpath, path, title, duration, derived_tag,
                        content_type, media_type, hints, category,
                        description, release_year, image_url,
                        movie_backdrop_path, bump_theme,
                        artist, album, track_title, track_number, system,
                        file_size, mtime, has_embedded_sub,
                        ppv_available, folder_id, uuid,
                        last_seen_at, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                           ?, ?,
                           ?, ?, ?, ?, ?,
                           ?, ?, ?,
                           ?, ?, ?,
                           CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
                   ON CONFLICT(realpath) DO UPDATE SET
                       path         = excluded.path,
                       file_size    = excluded.file_size,
                       mtime        = excluded.mtime,
                       -- folder_id: only overwrite when the scanner
                       -- knows what it should be (non-NULL excluded).
                       -- NULL means "I don't have a folder context for
                       -- this file" (root-level file, or a category
                       -- the scanner wasn't given a folder for) and
                       -- shouldn't clobber a previously-set value.
                       folder_id    = COALESCE(excluded.folder_id, library_entries.folder_id),
                       -- Enrichment-preserving fields: when a row has been
                       -- enriched (metadata_source set, e.g. 'igdb'/'tmdb'/
                       -- 'manual'), keep the existing values for title /
                       -- description / release_year / image_url instead of
                       -- the scanner-derived ones. Without this, a rescan
                       -- (which happens on every container start) wipes
                       -- IGDB-fetched game art + admin-edited movie titles
                       -- back to filename-derived defaults. The scanner
                       -- still updates path/derived_tag/category/etc. so
                       -- file-system-state changes propagate.
                       title        = CASE WHEN library_entries.metadata_source IS NOT NULL
                                            THEN library_entries.title
                                            ELSE excluded.title END,
                       description  = CASE WHEN library_entries.metadata_source IS NOT NULL
                                            THEN library_entries.description
                                            ELSE excluded.description END,
                       release_year = CASE WHEN library_entries.metadata_source IS NOT NULL
                                            THEN library_entries.release_year
                                            ELSE excluded.release_year END,
                       image_url    = CASE WHEN library_entries.metadata_source IS NOT NULL
                                            THEN library_entries.image_url
                                            ELSE excluded.image_url END,
                       movie_backdrop_path = CASE WHEN library_entries.metadata_source IS NOT NULL
                                            THEN library_entries.movie_backdrop_path
                                            ELSE excluded.movie_backdrop_path END,
                       duration     = excluded.duration,
                       derived_tag  = excluded.derived_tag,
                       content_type = excluded.content_type,
                       media_type   = excluded.media_type,
                       hints        = excluded.hints,
                       category     = excluded.category,
                       bump_theme   = excluded.bump_theme,
                       artist       = excluded.artist,
                       album        = excluded.album,
                       track_title  = excluded.track_title,
                       track_number = excluded.track_number,
                       system       = excluded.system,
                       -- only overwrite when this scan actually probed
                       -- it (non-NULL); audio/rom pass NULL and must
                       -- not wipe a video row's known value.
                       has_embedded_sub = COALESCE(excluded.has_embedded_sub,
                                                   library_entries.has_embedded_sub),
                       last_seen_at = CURRENT_TIMESTAMP,
                       updated_at   = CURRENT_TIMESTAMP""",
                (realpath, path, title, duration, derived_tag,
                 content_type, media_type, hints_json, category,
                 description, release_year, image_url,
                 movie_backdrop_path, bump_theme,
                 artist, album, track_title, track_number, system,
                 file_size, mtime, has_embedded_sub,
                 ppv_available_default, folder_id, str(uuid.uuid4())),
            )
            row_id = cursor.lastrowid
            # On conflict-update, lastrowid is unreliable; query back.
            if not row_id:
                cursor.execute("SELECT id FROM library_entries WHERE realpath = ?", (realpath,))
                row = cursor.fetchone()
                row_id = row[0] if row else 0
            cursor.close()
            connection.commit()
            return row_id

    def set_ppv_price(self, entry_id: int, price: int) -> bool:
        """Set a movie's per-rental credit price. Category-gated so a
        mis-routed id on a TV row is a silent no-op. Caller enforces
        the floor of 1 via the HTTP layer; DB layer accepts anything
        non-negative to keep the API surface dumb and the validation
        rules in one place."""
        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            cursor.execute(
                "UPDATE library_entries "
                "   SET ppv_price = ?, updated_at = CURRENT_TIMESTAMP "
                " WHERE id = ? AND category = 'movies'",
                (int(price), entry_id),
            )
            changed = cursor.rowcount > 0
            cursor.close()
            connection.commit()
            return changed

    def set_ppv_available(self, entry_id: int, available: bool) -> bool:
        """Flip the PPV-rentable flag on one library row by id. Only
        meaningful on category='movies' rows, but the UPDATE is
        category-gated so a mis-targeted id on a TV episode silently
        does nothing rather than corrupting unrelated rows. Returns
        True on success."""
        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            cursor.execute(
                "UPDATE library_entries "
                "   SET ppv_available = ?, updated_at = CURRENT_TIMESTAMP "
                " WHERE id = ? AND category = 'movies'",
                (1 if available else 0, entry_id),
            )
            changed = cursor.rowcount > 0
            cursor.close()
            connection.commit()
            return changed

    def update_row_image_url(self, realpath: str, image_url: Optional[str]) -> bool:
        """Overwrite a single library_entries row's image_url. Used by
        the music enricher to stamp newly-fetched album art URLs onto
        every track of an album. Returns True when the row was
        updated, False when no row matched."""
        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            cursor.execute(
                "UPDATE library_entries SET image_url = ?, updated_at = CURRENT_TIMESTAMP "
                "WHERE realpath = ?",
                (image_url, realpath),
            )
            changed = cursor.rowcount > 0
            cursor.close()
            connection.commit()
            return changed

    def set_music_video_info(self, realpath: str, info: Dict[str, Any]) -> bool:
        """Write enricher-resolved mv_* fields onto a row. Never touches
        mv_override (the operator's manual classification pin) — that wins
        at read time via COALESCE(mv_override, mv_is_music_video). Returns
        True if a row matched."""
        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            cursor.execute(
                "UPDATE library_entries SET "
                "  mv_is_music_video = ?, mv_artist = ?, mv_title = ?, "
                "  mv_album = ?, mv_director = ?, mv_label = ?, mv_year = ?, "
                "  mv_imvdb_id = ?, mv_source = ?, "
                "  mv_enrich_attempts = COALESCE(mv_enrich_attempts, 0) + 1, "
                "  mv_enriched_at = CURRENT_TIMESTAMP "
                "WHERE realpath = ?",
                (info.get("is_music_video"), info.get("mv_artist"),
                 info.get("mv_title"), info.get("mv_album"),
                 info.get("mv_director"), info.get("mv_label"),
                 info.get("mv_year"), info.get("mv_imvdb_id"),
                 info.get("mv_source"), realpath),
            )
            changed = cursor.rowcount > 0
            cursor.close()
            connection.commit()
            return changed

    def get_music_video_info(self, path: str) -> Optional[Dict[str, Any]]:
        """Effective music-video strap fields for a file (by realpath OR
        media-relative path, like the preferred-lang lookups), or None if
        it isn't an enriched music video. Honors mv_override (manual
        classification pin) over the auto classification, and overlays
        mv_manual (operator-set per-field overrides) over the auto fields
        so a manual edit (e.g. a hand-typed album) wins + survives
        re-enrichment."""
        if not path:
            return None
        try:
            with connect_db(self.db_path) as connection:
                cursor = connection.cursor()
                cursor.execute(
                    "SELECT mv_is_music_video, mv_override, mv_artist, "
                    "  mv_title, mv_album, mv_director, mv_label, mv_year, "
                    "  mv_manual, mv_source "
                    "FROM library_entries WHERE realpath = ? OR path = ? "
                    "LIMIT 1",
                    (path, path),
                )
                row = cursor.fetchone()
                cursor.close()
        except Exception:  # noqa: BLE001
            return None
        if not row:
            return None
        auto, override = row[0], row[1]
        manual = _parse_mv_manual(row[8])
        # A manual edit on any strap field also IMPLIES it's a music video,
        # so the strap renders even if classification was NULL/0 — unless
        # the operator explicitly force-excluded it (override == 0).
        effective = override if override is not None else auto
        if not effective and not (manual and override != 0):
            return None
        if override == 0:
            return None
        out = {
            "artist": row[2], "title": row[3], "album": row[4],
            "director": row[5], "label": row[6], "year": row[7],
        }
        # Discogs' API terms ask for "Data provided by Discogs" next to
        # data shown from it (2026-12-02): true when the album or label on
        # the strap is the one Discogs gave, not a hand-typed one.
        from_discogs = "discogs" in str(row[9] or "")
        out["discogs"] = bool(from_discogs and (
            (row[4] and "mv_album" not in manual)
            or (row[6] and "mv_label" not in manual)))
        # Manual fields win (mv_album → "album", etc.). Empty string clears.
        for col, key in (("mv_artist", "artist"), ("mv_title", "title"),
                         ("mv_album", "album"), ("mv_director", "director"),
                         ("mv_label", "label"), ("mv_year", "year")):
            if col in manual:
                v = manual[col]
                out[key] = v if (v is not None and str(v).strip()) else None
        return out

    def list_mv_enrich_candidates(self, folder: str, *, limit: int = 8,
                                  max_attempts: int = 4,
                                  backoff_hours: int = 12) -> List[str]:
        """Realpaths under `folder` that the music-video enrich agent
        should process: never-evaluated entries first, then classified
        music videos still missing album/label that are under the retry
        cap and past the backoff window. Returns at most `limit`."""
        if not folder:
            return []
        prefix = folder.rstrip("/") + "/"
        try:
            with connect_db(self.db_path) as connection:
                cursor = connection.cursor()
                cursor.execute(
                    "SELECT realpath FROM library_entries "
                    "WHERE realpath LIKE ? "
                    "  AND mv_override IS NOT 0 "        # never touch force-off
                    "  AND ("
                    "    mv_is_music_video IS NULL "      # never evaluated
                    "    OR (COALESCE(mv_override, mv_is_music_video) = 1 "
                    "        AND (mv_album IS NULL OR mv_label IS NULL "
                    "             OR mv_director IS NULL) "
                    "        AND COALESCE(mv_enrich_attempts, 0) < ? "
                    "        AND (mv_enriched_at IS NULL "
                    "             OR mv_enriched_at < datetime('now', ?))) "
                    "  ) "
                    "ORDER BY (mv_is_music_video IS NOT NULL), realpath "
                    "LIMIT ?",
                    (prefix + "%", max_attempts, f"-{int(backoff_hours)} hours",
                     int(limit)),
                )
                rows = [r[0] for r in cursor.fetchall()]
                cursor.close()
                return rows
        except Exception:  # noqa: BLE001
            return []

    def list_music_videos_for_folder(self, folder: str, *,
                                     filt: str = "all", search: str = "",
                                     limit: int = 1000,
                                     offset: int = 0) -> Dict[str, Any]:
        """List entries under `folder` for the Music Videos management page.

        `filt` ∈ {all, mv, special, incomplete, overridden, pending}:
          - all:        every file under the folder
          - mv:         effective music videos (auto or pinned on)
          - special:    effective non-music-videos (auto or pinned off)
          - incomplete: effective MVs missing any of album/label/director
          - overridden: rows with a manual pin (mv_override IS NOT NULL)
          - pending:    never evaluated (mv_is_music_video IS NULL)
        `search` matches filename / artist / title (case-insensitive).
        Returns {total, rows:[{uuid, filename, realpath, mv_artist, ...,
        effective_is_mv, mv_override, complete, mv_source}]}."""
        out: Dict[str, Any] = {"total": 0, "rows": []}
        if not folder:
            return out
        prefix = folder.rstrip("/") + "/"
        eff = "COALESCE(mv_override, mv_is_music_video)"
        complete_expr = ("(mv_director IS NOT NULL AND mv_label IS NOT NULL "
                         "AND mv_album IS NOT NULL)")
        where = ["realpath LIKE ?"]
        params: List[Any] = [prefix + "%"]
        if filt == "mv":
            where.append(f"{eff} = 1")
        elif filt == "special":
            where.append(f"{eff} = 0")
        elif filt == "incomplete":
            where.append(f"{eff} = 1 AND NOT {complete_expr}")
        elif filt == "overridden":
            where.append("mv_override IS NOT NULL")
        elif filt == "pending":
            where.append("mv_is_music_video IS NULL")
        if search:
            like = f"%{search.strip()}%"
            where.append("(realpath LIKE ? OR mv_artist LIKE ? "
                         "OR mv_title LIKE ?)")
            params.extend([like, like, like])
        where_sql = " AND ".join(where)
        try:
            with connect_db(self.db_path) as connection:
                cur = connection.cursor()
                cur.execute(
                    f"SELECT COUNT(*) FROM library_entries WHERE {where_sql}",
                    tuple(params),
                )
                out["total"] = int(cur.fetchone()[0] or 0)
                cur.execute(
                    "SELECT uuid, realpath, path, "
                    "  mv_is_music_video, mv_override, "
                    f"  {eff} AS eff, "
                    "  mv_artist, mv_title, mv_album, mv_director, mv_label, "
                    "  mv_year, mv_imvdb_id, mv_source, mv_enrich_attempts, "
                    "  mv_manual, "
                    f"  {complete_expr} AS complete "
                    f"FROM library_entries WHERE {where_sql} "
                    "ORDER BY realpath LIMIT ? OFFSET ?",
                    tuple(params) + (int(limit), int(offset)),
                )
                cols = [c[0] for c in cur.description]
                for r in cur.fetchall():
                    d = dict(zip(cols, r))
                    rp = d.get("realpath") or d.get("path") or ""
                    manual = _parse_mv_manual(d.get("mv_manual"))
                    # Effective field values = manual override (if set +
                    # non-empty) else the enricher's auto value.
                    def _eff_field(col):
                        if col in manual:
                            v = manual[col]
                            return v if (v is not None and str(v).strip()) else None
                        return d.get(col)
                    row = {
                        "uuid": d.get("uuid"),
                        "filename": os.path.basename(rp),
                        "realpath": rp,
                        "mv_artist": _eff_field("mv_artist"),
                        "mv_title": _eff_field("mv_title"),
                        "mv_album": _eff_field("mv_album"),
                        "mv_director": _eff_field("mv_director"),
                        "mv_label": _eff_field("mv_label"),
                        "mv_year": _eff_field("mv_year"),
                        "mv_imvdb_id": d.get("mv_imvdb_id"),
                        "mv_source": d.get("mv_source"),
                        "mv_is_music_video": d.get("mv_is_music_video"),
                        "mv_override": d.get("mv_override"),
                        "effective_is_mv": d.get("eff"),
                        # which fields the operator has manually overridden
                        "manual_fields": sorted(
                            k for k in manual if k in _MV_MANUAL_FIELDS
                            and str(manual.get(k) or "").strip()),
                        "attempts": d.get("mv_enrich_attempts") or 0,
                    }
                    # Recompute completeness on the EFFECTIVE (manual-merged)
                    # values so a hand-typed album flips the row to complete.
                    row["complete"] = bool(row["mv_director"] and row["mv_label"]
                                           and row["mv_album"])
                    out["rows"].append(row)
                cur.close()
        except Exception:  # noqa: BLE001
            pass
        return out

    def reset_mv_enrichment(self, folder: str) -> int:
        """Re-open enrichment for every (non-force-excluded) entry under
        `folder`: zero the attempt counter and clear the timestamp so the
        enrich agent re-attempts any with missing fields. Returns rows
        affected. (The 'Re-enrich this station' button.)"""
        if not folder:
            return 0
        prefix = folder.rstrip("/") + "/"
        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            cursor.execute(
                "UPDATE library_entries SET mv_enrich_attempts = 0, "
                "  mv_enriched_at = NULL "
                "WHERE realpath LIKE ? AND mv_override IS NOT 0",
                (prefix + "%",),
            )
            n = cursor.rowcount
            cursor.close()
            connection.commit()
            return n

    def mv_status_for_folder(self, folder: str) -> Dict[str, int]:
        """Enrichment progress counts for a station folder (for the portal
        status line)."""
        out = {"total": 0, "evaluated": 0, "music_videos": 0,
               "not_mv": 0, "with_director": 0, "complete": 0}
        if not folder:
            return out
        prefix = folder.rstrip("/") + "/"
        try:
            with connect_db(self.db_path) as connection:
                cur = connection.cursor()
                cur.execute(
                    "SELECT "
                    " COUNT(*), "
                    " SUM(mv_is_music_video IS NOT NULL), "
                    " SUM(COALESCE(mv_override, mv_is_music_video) = 1), "
                    " SUM(COALESCE(mv_override, mv_is_music_video) = 0), "
                    " SUM(mv_director IS NOT NULL), "
                    " SUM(mv_director IS NOT NULL AND mv_label IS NOT NULL "
                    "     AND mv_album IS NOT NULL) "
                    "FROM library_entries WHERE realpath LIKE ?",
                    (prefix + "%",),
                )
                r = cur.fetchone()
                cur.close()
            keys = ("total", "evaluated", "music_videos", "not_mv",
                    "with_director", "complete")
            for k, v in zip(keys, r):
                out[k] = int(v or 0)
        except Exception:  # noqa: BLE001
            pass
        return out

    def set_mv_override(self, uuid: str, value: Optional[int]) -> bool:
        """Manual classification pin: value 1 = force music video, 0 =
        force exclude, None = auto (trust the enricher). Returns True if a
        row matched."""
        if value not in (0, 1, None):
            raise ValueError("mv_override must be 0, 1, or None")
        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            cursor.execute(
                "UPDATE library_entries SET mv_override = ? WHERE uuid = ?",
                (value, uuid),
            )
            changed = cursor.rowcount > 0
            cursor.close()
            connection.commit()
            return changed

    def reset_mv_attempts_for_uuid(self, uuid: str) -> bool:
        """Clear one entry's attempt counter + timestamp so a manual
        refetch isn't blocked by the retry cap. Returns True if matched."""
        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            cursor.execute(
                "UPDATE library_entries SET mv_enrich_attempts = 0, "
                "  mv_enriched_at = NULL WHERE uuid = ?",
                (uuid,),
            )
            changed = cursor.rowcount > 0
            cursor.close()
            connection.commit()
            return changed

    def set_mv_manual_fields(self, uuid: str,
                             fields: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Merge operator-set strap field overrides into mv_manual (JSON).
        Keys must be in _MV_MANUAL_FIELDS (mv_artist/title/album/director/
        label/year). A value of "" or None CLEARS that field's override
        (reverts to the enricher's auto value). These win at read time and
        survive re-enrichment. Returns the resulting mv_manual dict, or None
        if no such entry. Setting a field also un-force-excludes the row so
        the strap can render (clears mv_override == 0 → NULL)."""
        clean: Dict[str, Any] = {}
        for k, v in (fields or {}).items():
            if k not in _MV_MANUAL_FIELDS:
                continue
            clean[k] = (str(v).strip() if v is not None else "")
        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            cursor.execute(
                "SELECT mv_manual, mv_override FROM library_entries "
                "WHERE uuid = ? LIMIT 1", (uuid,))
            row = cursor.fetchone()
            if not row:
                cursor.close()
                return None
            manual = _parse_mv_manual(row[0])
            for k, v in clean.items():
                if v == "":
                    manual.pop(k, None)        # clear → revert to auto
                else:
                    manual[k] = v
            # If the operator typed any real field value, make sure a stale
            # force-exclude pin doesn't suppress the strap.
            new_override = row[1]
            if any(v for v in manual.values()) and row[1] == 0:
                new_override = None
            cursor.execute(
                "UPDATE library_entries SET mv_manual = ?, mv_override = ? "
                "WHERE uuid = ?",
                (json.dumps(manual) if manual else None, new_override, uuid))
            cursor.close()
            connection.commit()
            return manual

    def get_entry_by_id(self, entry_id: int) -> Optional[Dict[str, Any]]:
        """Single library row by primary key. Used by game_rentals
        when claiming a slot for a specific game — needs realpath +
        title + system + image_url to populate the rented slot's
        station config."""
        with connect_db(self.db_path) as connection:
            connection.row_factory = sqlite3.Row
            cursor = connection.cursor()
            cursor.execute("SELECT * FROM library_entries WHERE id = ?", (int(entry_id),))
            row = cursor.fetchone()
            cursor.close()
            return dict(row) if row else None

    def get_entry_by_realpath(self, realpath: str) -> Optional[Dict[str, Any]]:
        with connect_db(self.db_path) as connection:
            connection.row_factory = sqlite3.Row
            cursor = connection.cursor()
            cursor.execute("SELECT * FROM library_entries WHERE realpath = ?", (realpath,))
            row = cursor.fetchone()
            cursor.close()
            return dict(row) if row else None

    def get_preferred_audio_lang(self, path: str) -> Optional[str]:
        """Look up a library entry's preferred audio language by its
        plan/realpath (matches either column, since scheduled plan
        entries store the media-relative path while library_entries
        keys on the absolute realpath). Returns the ISO-639 code or
        None. Used by the on-device players to set mpv's audio track
        per show on multi-audio files."""
        if not path:
            return None
        try:
            with connect_db(self.db_path) as connection:
                cursor = connection.cursor()
                cursor.execute(
                    "SELECT preferred_audio_lang FROM library_entries "
                    " WHERE realpath = ? OR path = ? LIMIT 1",
                    (path, path),
                )
                row = cursor.fetchone()
                cursor.close()
        except Exception:
            return None
        val = (row[0] if row else None)
        return (val or None)

    def get_preferred_subtitle_lang(self, path: str) -> Optional[str]:
        """Per-show preferred subtitle language (ISO-639) for a plan/
        realpath, or None. When set, the players auto-enable that
        subtitle track. Matches realpath OR path (see
        get_preferred_audio_lang)."""
        if not path:
            return None
        try:
            with connect_db(self.db_path) as connection:
                cursor = connection.cursor()
                cursor.execute(
                    "SELECT preferred_subtitle_lang FROM library_entries "
                    " WHERE realpath = ? OR path = ? LIMIT 1",
                    (path, path),
                )
                row = cursor.fetchone()
                cursor.close()
        except Exception:
            return None
        return ((row[0] if row else None) or None)

    def get_entries_by_tag(self, derived_tag: str,
                           include_adult: bool = False) -> List[Dict[str, Any]]:
        """Library entries with the given derived_tag.

        Default-excludes adult-category entries (Phase 1 of the Adult
        Channels feature). Standard-station scheduling, programming
        overlays, the regular library admin — none should ever see
        adult rows. The PIN-gated adult admin endpoint is the only
        caller that passes ``include_adult=True``."""
        sql = "SELECT * FROM library_entries WHERE derived_tag = ?"
        params: list = [derived_tag]
        if not include_adult:
            sql += f" AND category != '{ADULT_CATEGORY}'"
        sql += " ORDER BY title"
        with connect_db(self.db_path) as connection:
            connection.row_factory = sqlite3.Row
            cursor = connection.cursor()
            cursor.execute(sql, params)
            rows = cursor.fetchall()
            cursor.close()
            return [dict(r) for r in rows]

    def list_entries(self, *, content_type: Optional[str] = None,
                     category: Optional[str] = None,
                     include_adult: bool = False,
                     limit: int = 0, offset: int = 0) -> List[Dict[str, Any]]:
        """List library entries with optional content_type + category
        filters.

        Default-excludes adult-category rows (see Adult Channels
        kickoff). Caller can override with ``include_adult=True`` —
        used only by the PIN-gated adult admin endpoints. An explicit
        ``category=ADULT_CATEGORY`` is ALSO honored (returns adult
        rows) so the gated admin can pass either ergonomic."""
        sql = "SELECT * FROM library_entries"
        wheres = []
        params: list = []
        if content_type:
            wheres.append("content_type = ?")
            params.append(content_type)
        if category:
            wheres.append("category = ?")
            params.append(category)
        elif not include_adult:
            wheres.append(f"category != '{ADULT_CATEGORY}'")
        if wheres:
            sql += " WHERE " + " AND ".join(wheres)
        sql += " ORDER BY title"
        if limit:
            sql += f" LIMIT {int(limit)} OFFSET {int(offset)}"
        with connect_db(self.db_path) as connection:
            connection.row_factory = sqlite3.Row
            cursor = connection.cursor()
            cursor.execute(sql, params)
            rows = cursor.fetchall()
            cursor.close()
            return [dict(r) for r in rows]

    def search_entries(self, query: str, *,
                       content_type: Optional[str] = None,
                       category: Optional[str] = None,
                       include_adult: bool = False,
                       limit: int = 100) -> List[Dict[str, Any]]:
        """Title + path + derived_tag substring search, case-insensitive.
        Optional content_type filter (feature/commercial/bump) for picker
        semantics; optional category filter (shows/movies/...) for
        finer presentation distinctions like "TV Shows vs Movies".

        Default-excludes adult-category rows. Same override rules as
        list_entries (explicit ``category=ADULT_CATEGORY`` wins, OR
        ``include_adult=True``)."""
        like = f"%{query}%"
        sql = (
            "SELECT * FROM library_entries "
            "WHERE (title LIKE ? COLLATE NOCASE "
            "    OR path LIKE ? COLLATE NOCASE "
            "    OR derived_tag LIKE ? COLLATE NOCASE)"
        )
        params: list = [like, like, like]
        if content_type:
            sql += " AND content_type = ?"
            params.append(content_type)
        if category:
            sql += " AND category = ?"
            params.append(category)
        elif not include_adult:
            sql += f" AND category != '{ADULT_CATEGORY}'"
        sql += f" ORDER BY title LIMIT {int(limit)}"
        with connect_db(self.db_path) as connection:
            connection.row_factory = sqlite3.Row
            cursor = connection.cursor()
            cursor.execute(sql, params)
            rows = cursor.fetchall()
            cursor.close()
            return [dict(r) for r in rows]

    def set_partial_hash(self, realpath: str, partial_hash: str) -> bool:
        """Stash a precomputed partial_hash on a row by realpath.
        Returns True if a row was updated. Idempotent — safe to call
        repeatedly with the same value.
        """
        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            cursor.execute(
                "UPDATE library_entries SET partial_hash = ? "
                "WHERE realpath = ? AND (partial_hash IS NULL OR partial_hash != ?)",
                (partial_hash, realpath, partial_hash),
            )
            changed = cursor.rowcount > 0
            cursor.close()
            connection.commit()
            return changed

    def reconcile_renames(self, scan_started_at: datetime, *,
                          categories: Optional[List[str]] = None) -> Dict[str, Any]:
        """Detect file renames before delete_orphans runs.

        A rename produces two rows: the OLD row (last_seen_at < scan_start
        because the scanner didn't visit its realpath this pass) and a
        NEW row at the new realpath (created_at >= scan_start). We pair
        them by (file_size, mtime) — preserved across plain renames /
        moves on the same volume — and when the match is unique:

          - UPDATE the OLD row's realpath/path to point at the new file
          - DELETE the NEW duplicate row
          - Stamp last_seen_at on the OLD row so delete_orphans skips it

        The OLD row keeps its dbid, every TMDB enrichment field, every
        FK reference from `liquid_blocks.content_json`, sequence cursor
        positions, override targets — all of it stays intact. Only the
        physical file pointer moves.

        Ambiguous orphans (multiple new candidates with the same
        size+mtime) and unmatched orphans (no new candidate at all)
        are LEFT IN PLACE. Ambiguous ones get queued in
        `library_pending_reconcile` for the manual UI. Unmatched ones
        fall through to `delete_orphans` as before.

        Returns a summary dict:
          {"relinked":  [{"dbid":..., "old_realpath":..., "new_realpath":...}, ...],
           "ambiguous": [{"dbid":..., "old_realpath":..., "candidates":[...]}, ...],
           "unmatched_count": int}

        Callers use the `relinked` list to drive plan-rebuild for any
        liquid_blocks whose plan_json referenced the old realpaths.
        """
        out: Dict[str, Any] = {"relinked": [], "ambiguous": [], "unmatched_count": 0}
        with connect_db(self.db_path) as connection:
            connection.row_factory = sqlite3.Row
            cursor = connection.cursor()

            # Orphan candidates: rows the scanner didn't touch this pass.
            # derived_tag rides along so the relink can tell whether the
            # move crossed show folders (→ TMDB identity reset).
            orphan_sql = ("SELECT id, realpath, path, file_size, mtime, category, partial_hash, "
                          "       derived_tag "
                          "FROM library_entries "
                          "WHERE last_seen_at < ? "
                          "  AND file_size IS NOT NULL AND mtime IS NOT NULL")
            orphan_params: List[Any] = [scan_started_at]
            if categories:
                placeholders = ",".join("?" * len(categories))
                orphan_sql += f" AND category IN ({placeholders})"
                orphan_params.extend(categories)
            cursor.execute(orphan_sql, orphan_params)
            orphans = [dict(r) for r in cursor.fetchall()]
            if not orphans:
                cursor.close()
                return out

            # New-row candidates: rows freshly inserted during this scan.
            # We use created_at (stamped at INSERT) rather than last_seen_at
            # because every surviving row also has its last_seen_at bumped
            # to CURRENT_TIMESTAMP, but only brand-new rows have a fresh
            # created_at. Scope by category match — a movie can't have been
            # renamed into a TV folder.
            # Location-derived columns (derived_tag / bump_theme / system /
            # folder_id) are fetched so the relink can copy the scanner's
            # fresh derivation onto the surviving row.
            new_sql = ("SELECT id, realpath, path, file_size, mtime, category, partial_hash, "
                       "       derived_tag, bump_theme, system, folder_id "
                       "FROM library_entries "
                       "WHERE created_at >= ? "
                       "  AND file_size IS NOT NULL AND mtime IS NOT NULL")
            new_params: List[Any] = [scan_started_at]
            if categories:
                new_sql += f" AND category IN ({placeholders})"
                new_params.extend(categories)
            cursor.execute(new_sql, new_params)
            new_rows = [dict(r) for r in cursor.fetchall()]
            if not new_rows:
                out["unmatched_count"] = len(orphans)
                cursor.close()
                return out

            # Build (size, mtime, category) → list[new_row] index. Including
            # category in the key prevents a movie file with the same size
            # and mtime as a TV episode from cross-matching by coincidence.
            from collections import defaultdict
            by_stat: Dict[tuple, List[Dict[str, Any]]] = defaultdict(list)
            for r in new_rows:
                key = (int(r["file_size"]), float(r["mtime"]), r.get("category"))
                by_stat[key].append(r)

            # Track which new rows we've consumed so a single new file
            # can't be claimed by two orphans.
            consumed_new_ids: set = set()
            now_iso = datetime.utcnow().isoformat()

            for orph in orphans:
                key = (int(orph["file_size"]), float(orph["mtime"]), orph.get("category"))
                candidates = [c for c in by_stat.get(key, []) if c["id"] not in consumed_new_ids]
                if not candidates:
                    out["unmatched_count"] += 1
                    continue
                if len(candidates) > 1:
                    # Tiebreaker: if the orphan has a partial_hash AND
                    # any candidate has a matching partial_hash, that's
                    # the winner. Compute hashes lazily for candidates
                    # that don't have one yet (we know the file exists
                    # at the new realpath).
                    orph_hash = orph.get("partial_hash")
                    if orph_hash:
                        hash_winners = []
                        for c in candidates:
                            ch = c.get("partial_hash")
                            if not ch:
                                ch = compute_partial_hash(c["realpath"])
                                if ch:
                                    cursor.execute(
                                        "UPDATE library_entries SET partial_hash = ? WHERE id = ?",
                                        (ch, c["id"]),
                                    )
                                    c["partial_hash"] = ch
                            if ch and ch == orph_hash:
                                hash_winners.append(c)
                        if len(hash_winners) == 1:
                            # Hash uniquely identified the partner.
                            new = hash_winners[0]
                            consumed_new_ids.add(new["id"])
                            cursor.execute("DELETE FROM library_entries WHERE id = ?", (new["id"],))
                            _relink_update_with_enrichment_reset(cursor, orph, new)
                            out["relinked"].append({
                                "dbid": orph["id"],
                                "old_realpath": orph["realpath"],
                                "new_realpath": new["realpath"],
                                "old_path": orph.get("path"),
                                "new_path": new.get("path"),
                                "tiebreaker": "partial_hash",
                            })
                            continue
                    # Hash didn't disambiguate (no orphan hash, no
                    # candidates matched, or multiple matched). Queue
                    # for manual review.
                    out["ambiguous"].append({
                        "dbid": orph["id"],
                        "old_realpath": orph["realpath"],
                        "candidates": [c["realpath"] for c in candidates],
                    })
                    continue

                # Unique match: relink. DELETE the new row first so its
                # realpath is free, then UPDATE the old row to point at
                # that realpath. Doing it the other way around hits the
                # UNIQUE(realpath) constraint because both rows briefly
                # claim the same realpath. (Discovered 2026-05-07 on
                # the test rig: reconcile pair was found correctly but
                # the UPDATE failed with "UNIQUE constraint failed".)
                new = candidates[0]
                consumed_new_ids.add(new["id"])
                cursor.execute("DELETE FROM library_entries WHERE id = ?", (new["id"],))
                _relink_update_with_enrichment_reset(cursor, orph, new)
                out["relinked"].append({
                    "dbid": orph["id"],
                    "old_realpath": orph["realpath"],
                    "new_realpath": new["realpath"],
                    # plan_json stores the RELATIVE `path`, not the
                    # absolute realpath. The plan-rewrite step matches
                    # by path, so propagate it here.
                    "old_path": orph.get("path"),
                    "new_path": new.get("path"),
                })

            connection.commit()

            # Persist ambiguous orphans for the manual reconcile UI.
            # The table itself is created in _init_tables.
            if out["ambiguous"]:
                # Don't double-queue: a previous unresolved entry for the same
                # old_dbid is left in place (its candidate list might have
                # changed; resolve manually).
                for amb in out["ambiguous"]:
                    cursor.execute(
                        "SELECT id FROM library_pending_reconcile "
                        "WHERE old_dbid = ? AND resolution IS NULL LIMIT 1",
                        (amb["dbid"],),
                    )
                    if cursor.fetchone():
                        continue
                    cursor.execute(
                        "INSERT INTO library_pending_reconcile "
                        "  (old_dbid, old_realpath, candidate_new_realpaths) "
                        "VALUES (?, ?, ?)",
                        (amb["dbid"], amb["old_realpath"],
                         json.dumps(amb["candidates"])),
                    )
                connection.commit()

            cursor.close()
            return out

    def delete_orphans(self, scan_started_at: datetime) -> int:
        """Delete entries whose `last_seen_at` is older than the
        scan start time (i.e. weren't seen during the most recent
        scan = file is gone from disk). Returns deleted count.

        Pass the timestamp captured BEFORE the scan started so a
        partial-failure scan doesn't wipe entries that simply
        weren't reached yet.
        """
        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            # Skip rows queued for manual reconciliation — the user is
            # going to decide whether they're a rename or a true delete,
            # and pulling the rug out from under that pending decision
            # would lose the dbid + every reference to it.
            cursor.execute(
                "DELETE FROM library_entries "
                "WHERE last_seen_at < ? AND id NOT IN ("
                "  SELECT old_dbid FROM library_pending_reconcile "
                "  WHERE resolution IS NULL"
                ")",
                (scan_started_at,),
            )
            deleted = cursor.rowcount
            cursor.close()
            connection.commit()
            return deleted

    def delete_orphans_in_categories(self, scan_started_at: datetime,
                                     categories: List[str]) -> int:
        """Scoped variant of delete_orphans — only prune entries
        in the named categories. Used by partial scans so a "rebuild
        movies only" doesn't wipe TV rows just because their
        last_seen_at predates the scan start.

        Categories can include None (entries scanned before the
        category column existed); SQL handles the NULL case explicitly
        via OR category IS NULL when 'uncategorized' is in the list.
        """
        if not categories:
            return 0
        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            placeholders = ",".join("?" * len(categories))
            cursor.execute(
                f"DELETE FROM library_entries "
                f"WHERE last_seen_at < ? AND category IN ({placeholders}) "
                f"  AND id NOT IN ("
                f"    SELECT old_dbid FROM library_pending_reconcile "
                f"    WHERE resolution IS NULL"
                f"  )",
                (scan_started_at, *categories),
            )
            deleted = cursor.rowcount
            cursor.close()
            connection.commit()
            return deleted

    def count_entries(self) -> int:
        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            cursor.execute("SELECT COUNT(*) FROM library_entries")
            n = cursor.fetchone()[0]
            cursor.close()
            return n

    def video_format_counts(self) -> List[Dict[str, Any]]:
        """Distribution of video files by container extension.

        Returns ``[{"ext": "avi", "count": 1508}, ...]`` most-common
        first, over ``media_type='video'`` rows only (audio / ROM rows
        excluded). Drives the Convert tool's "source format" picker so
        the operator can find every legacy-container file (AVI/FLV/WMV…)
        without knowing the paths up front. Extension is taken from the
        realpath basename, lowercased, dot stripped.
        """
        counts: Dict[str, int] = {}
        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            cursor.execute(
                "SELECT realpath FROM library_entries WHERE media_type = 'video'"
            )
            for (rp,) in cursor.fetchall():
                ext = os.path.splitext(rp or "")[1].lower().lstrip(".")
                if ext:
                    counts[ext] = counts.get(ext, 0) + 1
            cursor.close()
        return [
            {"ext": ext, "count": n}
            for ext, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
        ]

    def video_entries_by_extension(self, ext: str) -> List[Dict[str, Any]]:
        """Video rows whose file extension == ``ext``, grouped by show.

        Returns one dict per (derived_tag, category):
        ``{"tag", "category", "count", "paths": [realpath, ...]}`` sorted
        by descending count. ``paths`` are absolute realpaths — exactly
        what ``POST /admin/transcode/jobs/batch`` validates against. The
        SQL ``LIKE`` prefilter is confirmed with a real splitext check so
        ``ext='mpg'`` never sweeps in ``.mpeg`` files.
        """
        ext_norm = (ext or "").strip().lower().lstrip(".")
        if not ext_norm:
            return []
        pattern = "%." + ext_norm
        shows: Dict[tuple, Dict[str, Any]] = {}
        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            cursor.execute(
                "SELECT realpath, derived_tag, category FROM library_entries "
                "WHERE media_type = 'video' AND lower(realpath) LIKE ? "
                "ORDER BY derived_tag, realpath",
                (pattern,),
            )
            for rp, tag, cat in cursor.fetchall():
                if os.path.splitext(rp or "")[1].lower().lstrip(".") != ext_norm:
                    continue
                key = (tag or "", cat or "")
                grp = shows.get(key)
                if grp is None:
                    grp = {
                        "tag": tag or "(untagged)",
                        "category": cat or "",
                        "count": 0,
                        "paths": [],
                    }
                    shows[key] = grp
                grp["count"] += 1
                grp["paths"].append(rp)
            cursor.close()
        return sorted(
            shows.values(),
            key=lambda g: (-g["count"], g["tag"].lower()),
        )

    # ------------------------------------------------------------------
    # station_rotation CRUD
    # ------------------------------------------------------------------

    def get_rotation(self, station: str) -> Dict[str, Dict[str, Any]]:
        """Return rotation state for a station as
        ``{realpath: {play_count, last_played_at}}``. Used by the
        picker to find lowest-count candidates without N round trips."""
        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            cursor.execute(
                "SELECT realpath, play_count, last_played_at FROM station_rotation "
                "WHERE station = ?",
                (station,),
            )
            rows = cursor.fetchall()
            cursor.close()
        return {
            r[0]: {"play_count": r[1], "last_played_at": r[2]}
            for r in rows
        }

    def bump_rotation(self, station: str, realpath: str,
                      played_at: Optional[datetime] = None) -> None:
        """Increment a (station, realpath) play_count by 1 and set
        last_played_at. Called by the air-time credit agent when a
        block credits."""
        when = played_at or datetime.now()
        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            cursor.execute(
                """INSERT INTO station_rotation (station, realpath, play_count, last_played_at)
                   VALUES (?, ?, 1, ?)
                   ON CONFLICT(station, realpath) DO UPDATE SET
                       play_count     = play_count + 1,
                       last_played_at = excluded.last_played_at""",
                (station, realpath, when),
            )
            cursor.close()
            connection.commit()

    def reset_station_rotation(self, station: str) -> int:
        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            cursor.execute("DELETE FROM station_rotation WHERE station = ?", (station,))
            n = cursor.rowcount
            cursor.close()
            connection.commit()
            return n

    def update_tmdb_fields(self, realpath: str, fields: Dict[str, Any]) -> int:
        """Bulk UPDATE of TMDB enrichment fields on a single library
        entry. Used by the enricher after a TMDB lookup. Whitelist
        keeps the API surface tight — only the enrichment columns
        can change via this path.

        'description' is included so the show-level overview from
        TMDB (ShowMatch.overview) can be written back during TV
        enrichment — before, only the per-episode overview was
        persisted, leaving the TV Show detail page's show-level
        Description field stuck on 'No description set.' even after
        a successful re-fetch."""
        allowed = {
            "show_title", "season_number", "episode_number", "episode_title",
            "episode_overview", "episode_air_date", "episode_still_path",
            "tmdb_show_id", "metadata_source", "metadata_fetched_at",
            "season_poster_url", "show_poster_url", "description",
            # Universal `title` is included so the enricher's
            # entry.title = episode.name write (for TV episode hits)
            # actually persists. The guide reads `title` directly, so
            # without this the enricher's own edit was being silently
            # dropped at the whitelist gate. Movies don't touch title
            # in the enricher, so this can't override a user-edited
            # movie title via auto-enrich.
            "title",
        }
        return self._update_allowed(realpath, fields, allowed)

    # User-editable column whitelist for the library metadata admin
    # page. Broader than the TMDB-only set above because users editing
    # via the admin page may want to override the universal title /
    # description / poster URL / year (movie context) AND the TV
    # enrichment fields. Note `derived_tag` is included so an admin
    # can re-tag a misplaced file without renaming it on disk; this
    # is the same affordance the per-station catalog metadata page
    # used to offer.
    _USER_EDITABLE_FIELDS = frozenset({
        "title",
        "description",
        "release_year",
        "image_url",
        "movie_backdrop_path",
        "season_poster_url",
        "derived_tag",
        "show_title", "season_number", "episode_number", "episode_title",
        "episode_overview", "episode_air_date", "episode_still_path",
        "tmdb_show_id", "metadata_source", "metadata_fetched_at",
        # Games library: user can paste a known IGDB id to lock the
        # match. system column is intentionally NOT here — it's
        # derived from the file path on every scan.
        "igdb_game_id",
        # TMDB genres (JSON array of name strings). Written by the
        # genre_backfill_agent; editable here so an operator can
        # correct a mis-tagged title from the metadata admin page.
        "genres",
        # Preferred audio language (ISO-639 code) for multi-audio files;
        # set per-show in the portal, honored by web_hls + the players.
        "preferred_audio_lang",
        # Preferred subtitle language (ISO-639); set => subtitles auto-on
        # in that language. Honored by web_hls + the players.
        "preferred_subtitle_lang",
    })

    def update_entry_fields(self, realpath: str,
                            fields: Dict[str, Any]) -> int:
        """User-driven UPDATE for a single library entry. Admin-page
        save path. Same whitelist as the metadata admin page exposes
        (see _USER_EDITABLE_FIELDS). Empty-string values are coerced
        to NULL so the page's "clear field" interaction works (an
        empty input becomes a NULL column, not the literal string '')."""
        coerced = {
            k: (None if isinstance(v, str) and v == "" else v)
            for k, v in fields.items()
        }
        return self._update_allowed(realpath, coerced, self._USER_EDITABLE_FIELDS)

    def clear_entry_metadata(self, realpath: str) -> int:
        """Reset the user-editable metadata + TMDB columns to NULL,
        leaving the scanner-derived columns (path, duration, content_type,
        media_type, category, derived_tag) intact. The next library
        scan / tmdb-resync repopulates them from NFO + TMDB cache.

        Title is reset to a placeholder taken from the basename — the
        scanner overwrites it cleanly on its next pass. We don't NULL
        title because the column is NOT NULL in the schema."""
        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            # Two-stage: pull the realpath's basename for a sensible
            # placeholder title before we wipe.
            cursor.execute(
                "SELECT realpath FROM library_entries WHERE realpath = ?",
                (realpath,),
            )
            row = cursor.fetchone()
            if not row:
                cursor.close()
                return 0
            placeholder = os.path.splitext(os.path.basename(row[0]))[0]
            cursor.execute(
                """UPDATE library_entries SET
                       title              = ?,
                       description        = NULL,
                       release_year       = NULL,
                       image_url          = NULL,
                       movie_backdrop_path= NULL,
                       show_title         = NULL,
                       season_number      = NULL,
                       episode_number     = NULL,
                       episode_title      = NULL,
                       episode_overview   = NULL,
                       episode_air_date   = NULL,
                       episode_still_path = NULL,
                       tmdb_show_id       = NULL,
                       metadata_source    = NULL,
                       metadata_fetched_at= NULL,
                       updated_at         = CURRENT_TIMESTAMP
                   WHERE realpath = ?""",
                (placeholder, realpath),
            )
            n = cursor.rowcount
            cursor.close()
            connection.commit()
            return n

    def _update_allowed(self, realpath: str, fields: Dict[str, Any],
                        allowed: Iterable[str]) -> int:
        allowed_set = set(allowed)
        cols = [k for k in fields if k in allowed_set]
        if not cols:
            return 0
        assignments = ", ".join(f"{c} = ?" for c in cols)
        values = [fields[k] for k in cols] + [realpath]
        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            cursor.execute(
                f"UPDATE library_entries SET {assignments}, "
                f"updated_at = CURRENT_TIMESTAMP "
                f"WHERE realpath = ?",
                values,
            )
            n = cursor.rowcount
            cursor.close()
            connection.commit()
            return n

    def update_season_poster_for_show_season(self, *, tmdb_show_id: int,
                                              season_number: int,
                                              poster_url: Optional[str]) -> int:
        """Set season_poster_url on EVERY library row that matches the
        given (tmdb_show_id, season_number) pair. Used by the
        season-poster upload endpoint so a single uploaded file
        propagates to all episodes in that season in one DB write
        rather than N individual updates.

        Pass poster_url=None to clear the column on all matching rows
        (used by the DELETE endpoint).
        """
        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            cursor.execute(
                "UPDATE library_entries SET season_poster_url = ?, "
                "updated_at = CURRENT_TIMESTAMP "
                "WHERE tmdb_show_id = ? AND season_number = ?",
                (poster_url, int(tmdb_show_id), int(season_number)),
            )
            n = cursor.rowcount
            cursor.close()
            connection.commit()
            return n

    def list_missing_season_posters(self) -> List[Dict[str, Any]]:
        """Library rows that have show + season identified but no
        season_poster_url yet. Used by the library_enrich season-
        poster backfill pass so already-enriched episodes get the
        poster on a subsequent run (the unenriched-only filter
        skips them, so they'd otherwise wait forever).

        Bounded to rows where both tmdb_show_id and season_number
        are non-null — the TMDB endpoint is /tv/{id}/season/{N},
        no point querying without both.
        """
        sql = (
            "SELECT id, realpath, tmdb_show_id, season_number "
            "FROM library_entries "
            "WHERE season_poster_url IS NULL "
            "AND tmdb_show_id IS NOT NULL "
            "AND season_number IS NOT NULL"
        )
        with connect_db(self.db_path) as connection:
            connection.row_factory = sqlite3.Row
            cursor = connection.cursor()
            cursor.execute(sql)
            rows = cursor.fetchall()
            cursor.close()
            return [dict(r) for r in rows]

    def update_show_poster_for_show(self, *, tmdb_show_id: int,
                                     poster_url: Optional[str]) -> int:
        """Set show_poster_url on EVERY library row matching tmdb_show_id.
        Same pattern as update_season_poster_for_show_season but at the
        show level (no season qualifier).

        Pass poster_url=None to clear.
        """
        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            cursor.execute(
                "UPDATE library_entries SET show_poster_url = ?, "
                "updated_at = CURRENT_TIMESTAMP "
                "WHERE tmdb_show_id = ?",
                (poster_url, int(tmdb_show_id)),
            )
            n = cursor.rowcount
            cursor.close()
            connection.commit()
            return n

    def list_missing_show_descriptions(self) -> List[int]:
        """TV shows (tmdb_show_id) where no row has a description —
        the backfill fills them from TMDB's overview. A show whose
        description the operator typed has it on its rows, so it's
        never listed."""
        sql = (
            "SELECT tmdb_show_id FROM library_entries "
            "WHERE category = 'shows' AND tmdb_show_id IS NOT NULL "
            "GROUP BY tmdb_show_id "
            "HAVING SUM(COALESCE(description, '') != '') = 0"
        )
        with connect_db(self.db_path) as connection:
            return [int(r[0]) for r in connection.execute(sql).fetchall()]

    def fill_show_description(self, *, tmdb_show_id: int,
                              description: str) -> int:
        """Write a show's overview onto its rows that have none."""
        with connect_db(self.db_path) as connection:
            n = connection.execute(
                "UPDATE library_entries SET description = ?, "
                "updated_at = CURRENT_TIMESTAMP "
                "WHERE tmdb_show_id = ? AND category = 'shows' "
                "AND COALESCE(description, '') = ''",
                (description, int(tmdb_show_id))).rowcount
            connection.commit()
            return n

    def list_missing_show_posters(self) -> List[Dict[str, Any]]:
        """Distinct tmdb_show_id values that have at least one library
        row but no show_poster_url anywhere. Used by the show-poster
        backfill pass — one TMDB /tv/{id} call per show.

        Returns one row per missing show with the tmdb_show_id and a
        sample realpath (for logging context).
        """
        sql = (
            "SELECT tmdb_show_id, MIN(realpath) AS realpath "
            "FROM library_entries "
            "WHERE show_poster_url IS NULL "
            "AND tmdb_show_id IS NOT NULL "
            "GROUP BY tmdb_show_id"
        )
        with connect_db(self.db_path) as connection:
            connection.row_factory = sqlite3.Row
            cursor = connection.cursor()
            cursor.execute(sql)
            rows = cursor.fetchall()
            cursor.close()
            return [dict(r) for r in rows]

    def list_shows(self, *, offset: int = 0, limit: int = 25,
                   search: Optional[str] = None,
                   health: bool = False,
                   sort: str = "alpha") -> Dict[str, Any]:
        """Distinct TV shows in the library, alphabetical by show_title
        (falling back to derived_tag when show_title is null), with
        per-show counts and the show poster.

        Powers the TV Shows browse page. Pagination uses simple
        offset/limit; the table is small enough that we don't need
        keyset pagination.

        `search` (optional) substring-matches show_title or derived_tag
        case-insensitively.

        `health` (optional): also return per-show "missing data" tallies
        so the browse page's "needs attention" filter can surface shows
        with gaps. Adds, per show:
          - eps_missing_still: episodes with no episode_still_path
          - eps_missing_enrichment: episodes with no TMDB match
            (tmdb_show_id NULL or episode_overview empty)
          - eps_missing_chapters: episodes with no usable chapter_points
            row (chapter_points lives in the same DB; LEFT JOIN on
            realpath, empty '[]'/'{}'/'' counts as missing)
        Only computed when requested — the lean default query (normal
        pagination) is left exactly as-is to avoid any regression.
        """
        offset = max(0, int(offset))
        limit = max(1, min(200, int(limit)))
        params: List[Any] = []
        where = ["category = 'shows'"]
        if search:
            where.append("(LOWER(COALESCE(show_title,'')) LIKE ? "
                         "OR LOWER(COALESCE(derived_tag,'')) LIKE ?)")
            like = f"%{search.lower()}%"
            params.extend([like, like])
        where_sql = " AND ".join(where)

        with connect_db(self.db_path) as connection:
            connection.row_factory = sqlite3.Row
            cursor = connection.cursor()
            # Count distinct shows (by derived_tag — more stable than
            # show_title which can be NULL for unenriched rows).
            cursor.execute(
                f"SELECT COUNT(DISTINCT derived_tag) AS n "
                f"FROM library_entries WHERE {where_sql}",
                params,
            )
            total = int(cursor.fetchone()["n"])
            # Page of distinct shows. Aggregations:
            #   - tmdb_show_id: MAX (any non-null is fine; same per show)
            #   - show_poster_url: MAX (replicated across rows)
            #   - season_poster_url: MAX of season 1's url as a fallback
            #     (used when show_poster_url is null)
            #   - episode_count, season_count
            # "Dominant identity" aggregation, per the folder-is-king
            # principle (see backlog/library_card_collision.md). When a
            # tag has rows with conflicting tmdb_show_id values
            # (sequence-chain folder, or stale mis-enrichment like the
            # B5/Crusade case), MAX-each-column would mix-and-match
            # (JoJo's title beside B5's poster). Instead:
            #   1. Group rows within each tag by tmdb_show_id.
            #   2. The bucket with the most rows wins the card's
            #      tmdb_show_id, show_title, and show_poster_url.
            #   3. NULL tmdb_show_id is the loser of any tie (real
            #      enriched buckets beat unenriched stragglers).
            #   4. Per-tag counts (episode_count, season_count,
            #      season1_poster_url) still aggregate across ALL rows
            #      so the count on the card matches what the detail
            #      view will show.
            # Health fragments built as locals (no f-string/.format
            # mixing). `{where}` is the only template placeholder; the
            # SQL has no literal braces. chapter_points lives in THIS
            # db (same place chapter_worker JOINs it), so a plain
            # LEFT JOIN on realpath works — no cross-db ATTACH.
            if health:
                health_cte = (
                    ",\n                   health AS (\n"
                    "                       SELECT le.derived_tag AS derived_tag,\n"
                    "                              SUM(CASE WHEN le.episode_still_path IS NULL\n"
                    "                                        OR le.episode_still_path = ''\n"
                    "                                       THEN 1 ELSE 0 END) AS eps_missing_still,\n"
                    # Filename-locked shows (episode_match_modes mode
                    # 'filename') nulled their own overviews on purpose
                    # — the operator declared every provider wrong for
                    # those rows (The Heart Guy S5). Counting them as
                    # "missing enrichment" flags a show forever for a
                    # gap nobody can fill, so the lock auto-exempts
                    # overview-nulls (a missing tmdb_show_id still
                    # counts — that's a different problem).
                    "                              SUM(CASE WHEN le.tmdb_show_id IS NULL THEN 1\n"
                    "                                       WHEN (le.episode_overview IS NULL\n"
                    "                                        OR le.episode_overview = '')\n"
                    "                                        AND NOT EXISTS (SELECT 1 FROM episode_match_modes emm\n"
                    "                                                        WHERE emm.derived_tag = le.derived_tag\n"
                    "                                                          AND emm.mode = 'filename')\n"
                    "                                       THEN 1 ELSE 0 END) AS eps_missing_enrichment,\n"
                    "                              SUM(CASE WHEN cp.path IS NULL\n"
                    "                                        OR cp.points IS NULL\n"
                    "                                        OR cp.points IN ('', '[]', '{}')\n"
                    "                                       THEN 1 ELSE 0 END) AS eps_missing_chapters\n"
                    "                       FROM library_entries le\n"
                    "                       LEFT JOIN chapter_points cp ON cp.path = le.realpath\n"
                    "                       WHERE " + where_sql + "\n"
                    "                       GROUP BY le.derived_tag\n"
                    "                   )"
                )
                health_cols = (
                    ",\n                          "
                    "COALESCE(h.eps_missing_still,0) AS eps_missing_still,\n"
                    "                          "
                    "COALESCE(h.eps_missing_enrichment,0) AS eps_missing_enrichment,\n"
                    "                          "
                    "COALESCE(h.eps_missing_chapters,0) AS eps_missing_chapters"
                )
                health_join = (
                    " LEFT JOIN health h ON h.derived_tag = a.derived_tag")
                health_params = list(params)
            else:
                health_cte = health_cols = health_join = ""
                health_params = []

            sql = (
                "WITH per_tmdb AS ("
                " SELECT derived_tag, tmdb_show_id,"
                " MAX(show_title) AS show_title,"
                " MAX(show_poster_url) AS show_poster_url,"
                " COUNT(*) AS row_cnt"
                " FROM library_entries WHERE " + where_sql +
                " GROUP BY derived_tag, tmdb_show_id"
                " ), dom AS ("
                " SELECT *, ROW_NUMBER() OVER ("
                " PARTITION BY derived_tag"
                " ORDER BY row_cnt DESC, (tmdb_show_id IS NULL) ASC"
                " ) AS rnk FROM per_tmdb"
                " ), agg AS ("
                " SELECT derived_tag, COUNT(*) AS episode_count,"
                " COUNT(DISTINCT season_number) AS season_count,"
                " MAX(created_at) AS last_added,"
                # genres are show-level but stored on every episode row
                # (D.4.3 backfill) — MAX() collapses them back to one
                # per show; parsed to a name-array in Python below.
                " MAX(genres) AS genres_json,"
                " MAX(CASE WHEN season_number = 1"
                " THEN season_poster_url END) AS season1_poster_url"
                " FROM library_entries WHERE " + where_sql +
                " GROUP BY derived_tag"
                " )" + health_cte +
                " SELECT a.derived_tag,"
                " COALESCE(d.show_title, a.derived_tag) AS show_title,"
                " d.tmdb_show_id, d.show_poster_url,"
                " a.season1_poster_url, a.episode_count,"
                " a.season_count, a.last_added, a.genres_json" + health_cols +
                " FROM agg a"
                " JOIN dom d ON d.derived_tag = a.derived_tag AND d.rnk = 1"
                + health_join +
                # "added" = most-recently-added episode for the show
                # first (surfaces newly added shows / new episodes);
                # alpha (default) keeps the original A-Z order.
                # Whitelisted — never interpolate user input.
                (" ORDER BY a.last_added DESC,"
                 " LOWER(COALESCE(d.show_title, a.derived_tag)) ASC"
                 if sort == "added" else
                 " ORDER BY LOWER(COALESCE(d.show_title, a.derived_tag)) ASC")
                + " LIMIT ? OFFSET ?"
            )
            if health:
                # The health CTE consults tables other features own
                # lazily — make sure they exist on a fresh install
                # before the query references them.
                cursor.execute(
                    "CREATE TABLE IF NOT EXISTS episode_match_modes ("
                    "  derived_tag TEXT PRIMARY KEY,"
                    "  mode        TEXT NOT NULL,"
                    "  updated_at  TEXT)")
                # health_acks (ensure_health_acks) is not created here:
                # this is a page load, and the read below already
                # treats a missing table as "nothing acknowledged".
            cursor.execute(
                sql,
                params + params + health_params + [limit, offset],
            )
            shows = []
            for r in cursor.fetchall():
                d = dict(r)
                # Compose a single "poster_url" the UI uses without
                # having to remember the priority. show > season1 > none.
                d["poster_url"] = d.get("show_poster_url") or d.get("season1_poster_url")
                # Show-level genres (JSON name-array) → real array; the
                # hub groups shows into per-genre rails on this field.
                raw_g = d.pop("genres_json", None)
                try:
                    parsed = json.loads(raw_g) if raw_g else []
                    d["genres"] = parsed if isinstance(parsed, list) else []
                except Exception:  # noqa: BLE001
                    d["genres"] = []
                shows.append(d)
            cursor.close()

            # Comedy vs drama is one or the other (2026-09-29: Gilmore
            # Girls never belongs in comedies, nor Wings in dramas). TMDB tags dramedies both; the
            # genre classification decides, and the browse rails follow.
            # Genre-classification attention rides along for the grid.
            # One genre system (2026-09-29: the two were merged): the
            # rails show the programming genres — the same ones channel
            # slots draw from. TMDB's list stays available as a signal.
            try:
                from krevon.genre_classify import (BUCKET_LABELS, effective,
                                                   needs_attention)
                need = needs_attention(connection) if health else {}
                for s in shows:
                    eff = effective(connection, s["derived_tag"])
                    if eff.get("confidence") is not None or eff["source"] == "override":
                        s["tmdb_genres"] = s["genres"]
                        s["genres"] = [BUCKET_LABELS[b] for b in eff["buckets"]
                                       if b in BUCKET_LABELS]
                    if health:
                        s["genre_attention"] = need.get(s["derived_tag"])
            except Exception as e:  # noqa: BLE001 — classification not run yet
                _log.debug("genre classification unavailable: %s", e)

            # Attach acknowledged-gap snapshots so the UI can compare
            # current counts against what the operator accepted.
            if health and shows:
                try:
                    tags = [s["derived_tag"] for s in shows]
                    qm = ",".join("?" * len(tags))
                    cur3 = connection.cursor()
                    cur3.execute(
                        "SELECT derived_tag, category, acked_count "
                        f"FROM health_acks WHERE derived_tag IN ({qm})",
                        tags)
                    acks: Dict[str, Dict[str, int]] = {}
                    for tag, cat, cnt in cur3.fetchall():
                        acks.setdefault(tag, {})[cat] = int(cnt or 0)
                    cur3.close()
                    for s in shows:
                        s["health_acks"] = acks.get(s["derived_tag"], {})
                except Exception:  # noqa: BLE001
                    for s in shows:
                        s.setdefault("health_acks", {})

            # Subtitle health (sidecar-only — fast, FS-based, not in
            # the DB so it can't be a SQL aggregate). Only in health
            # mode (the fat-fetch filter pass). One os.listdir per
            # season directory, cached across the whole library.
            if health and shows:
                try:
                    from krevon.subtitle_fetch import sidecar_present_cached
                    tags = [s["derived_tag"] for s in shows]
                    qmarks = ",".join("?" * len(tags))
                    cur2 = connection.cursor()
                    cur2.execute(
                        "SELECT derived_tag, realpath, has_embedded_sub "
                        "FROM library_entries "
                        "WHERE category='shows' AND derived_tag IN "
                        f"({qmarks})", tags)
                    miss: Dict[str, int] = {t: 0 for t in tags}
                    dir_cache: Dict[str, list] = {}
                    for tag, rp, emb in cur2.fetchall():
                        # An episode only "needs subtitles" if it has
                        # NEITHER a sidecar NOR an embedded sub track.
                        if emb == 1:
                            continue
                        if rp and not sidecar_present_cached(rp, dir_cache):
                            miss[tag] = miss.get(tag, 0) + 1
                    cur2.close()
                    for s in shows:
                        s["eps_missing_subs"] = miss.get(s["derived_tag"], 0)
                except Exception as e:  # noqa: BLE001
                    _log.warning("subtitle health pass failed: %s", e)
                    for s in shows:
                        s["eps_missing_subs"] = 0

            # Title-mismatch health: filename-embedded episode titles
            # vs the stored TMDB episode_title (numbering drift —
            # combined premieres, air-vs-production order). Python
            # pass like subs: fuzzy matching isn't SQL. Cheap in
            # practice — the fuzzy path only runs on rows whose
            # normalized titles aren't already equal.
            if health and shows:
                try:
                    from krevon.episode_title_match import (
                        count_mismatches, get_numbers_mode_tags)
                    dismissed = get_numbers_mode_tags()
                    tags2 = [s["derived_tag"] for s in shows
                             if s["derived_tag"] not in dismissed]
                    mm = {}
                    if tags2:
                        qmarks2 = ",".join("?" * len(tags2))
                        cur3 = connection.cursor()
                        cur3.execute(
                            "SELECT derived_tag, realpath, episode_title "
                            "FROM library_entries "
                            "WHERE category='shows' AND derived_tag IN "
                            f"({qmarks2})", tags2)
                        mm = count_mismatches(cur3.fetchall())
                        cur3.close()
                    for s in shows:
                        s["eps_title_mismatch"] = mm.get(s["derived_tag"], 0)
                except Exception as e:  # noqa: BLE001
                    _log.warning("title-mismatch health pass failed: %s", e)
                    for s in shows:
                        s["eps_title_mismatch"] = 0

            # Content mismatches: title-less files whose transcript
            # names another episode's guest characters (content_verify
            # agent verdicts still valid for the current metadata).
            if health and shows:
                from krevon.content_verify import mismatch_counts
                cm = mismatch_counts(connection)
                for s in shows:
                    s["eps_content_mismatch"] = cm.get(s["derived_tag"], 0)

        return {
            "total": total,
            "offset": offset,
            "limit": limit,
            "shows": shows,
        }

    def distinct_movie_genres(self) -> List[str]:
        """Sorted list of distinct genre name strings present across all
        movies. Powers the Movies-page Genre dropdown — only genres you
        actually have show up (keeps the list honest, mirroring the PPV
        page). genres is a JSON name-array column; we parse in Python
        rather than rely on the JSON1 extension being present."""
        seen: set = set()
        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            cursor.execute(
                "SELECT genres FROM library_entries "
                " WHERE category = 'movies' AND genres IS NOT NULL "
                "   AND genres NOT IN ('', '[]')"
            )
            for (raw,) in cursor.fetchall():
                try:
                    for name in (json.loads(raw) or []):
                        if isinstance(name, str) and name:
                            seen.add(name)
                except Exception:
                    continue
            cursor.close()
        return sorted(seen, key=str.lower)

    def list_movies(self, *, offset: int = 0, limit: int = 25,
                    search: Optional[str] = None,
                    ppv_only: bool = False,
                    genre: Optional[str] = None,
                    sort: str = "alpha") -> Dict[str, Any]:
        """Paginated list of library movies (category='movies') — one
        row per file. Powers the Movies browse page.

        Fields returned per movie: id, realpath, title (effective:
        library title, else filename stem), description, release_year,
        image_url (TMDB poster or local sibling if set), ppv_available,
        duration, metadata_source (nfo|tmdb|null).

        `search` substring-matches title (case-insensitive). `ppv_only`
        filters to movies currently flagged rentable — used by the
        admin PPV page to show just the rentable subset without
        re-implementing the filter client-side.
        """
        offset = max(0, int(offset))
        limit = max(1, min(500, int(limit)))
        params: List[Any] = []
        where = ["category = 'movies'"]
        if search:
            where.append("LOWER(COALESCE(title,'')) LIKE ?")
            params.append(f"%{search.lower()}%")
        if ppv_only:
            where.append("ppv_available = 1")
        if genre:
            # genres is a JSON name-array (e.g. ["Romance","Drama"]).
            # Match the quoted form so "Action" can't partial-match
            # another genre, and genre names come from TMDB's fixed
            # vocabulary so there's no embedded-quote ambiguity.
            where.append("genres LIKE ?")
            params.append('%"' + genre.replace('"', '') + '"%')
        where_sql = " AND ".join(where)

        with connect_db(self.db_path) as connection:
            connection.row_factory = sqlite3.Row
            cursor = connection.cursor()
            cursor.execute(
                f"SELECT COUNT(*) AS n FROM library_entries WHERE {where_sql}",
                params,
            )
            total = int(cursor.fetchone()["n"])
            # "added" = newest-into-the-library first (created_at is
            # the row-insert timestamp; id DESC tiebreaks rows that
            # share a second). "alpha" (default) keeps the original
            # title order. Whitelisted — never interpolate user input.
            order_sql = ("created_at DESC, id DESC" if sort == "added"
                         else "LOWER(COALESCE(title, path)) ASC")
            cursor.execute(
                f"""SELECT id, uuid, realpath, path, title, description,
                           release_year, image_url, ppv_available,
                           COALESCE(ppv_price, 1) AS ppv_price,
                           metadata_source, duration, created_at, genres
                      FROM library_entries
                     WHERE {where_sql}
                     ORDER BY {order_sql}
                     LIMIT ? OFFSET ?""",
                params + [limit, offset],
            )
            movies = []
            for r in cursor.fetchall():
                m = dict(r)
                # Parse the JSON genres column into a list so the
                # browse grid / filters get a clean array, not raw JSON.
                raw = m.get("genres")
                try:
                    m["genres"] = json.loads(raw) if raw else []
                except Exception:
                    m["genres"] = []
                movies.append(m)
            cursor.close()

        return {
            "total": total,
            "offset": offset,
            "limit": limit,
            "movies": movies,
        }

    # ------------------------------------------------------------------
    # Music library views — mirrors list_shows / get_tv_show_detail for
    # the music category. Artist = show, Album = season, Track = episode.
    # ------------------------------------------------------------------
    def list_artists(self, *, offset: int = 0, limit: int = 25,
                     search: Optional[str] = None) -> Dict[str, Any]:
        """Distinct artists under category='music', alphabetical by
        artist (falling back to derived_tag when artist is null).
        Returns per-artist album_count / track_count / a representative
        album-art URL so the browse grid has a poster per card.
        """
        offset = max(0, int(offset))
        limit = max(1, min(500, int(limit)))
        params: List[Any] = []
        where = ["category = 'music'"]
        if search:
            where.append("(LOWER(COALESCE(artist,'')) LIKE ? "
                         "OR LOWER(COALESCE(derived_tag,'')) LIKE ?)")
            like = f"%{search.lower()}%"
            params.extend([like, like])
        where_sql = " AND ".join(where)

        with connect_db(self.db_path) as connection:
            connection.row_factory = sqlite3.Row
            cursor = connection.cursor()
            # Total distinct artists — group key is COALESCE(artist, tag)
            # so untagged files (which fell back to path-derived artist
            # at scan time) still count.
            cursor.execute(
                f"SELECT COUNT(*) AS n FROM ("
                f"  SELECT COALESCE(artist_override, artist, derived_tag) AS k "
                f"  FROM library_entries WHERE {where_sql} "
                f"  GROUP BY k"
                f")",
                params,
            )
            total = int(cursor.fetchone()["n"])
            cursor.execute(
                f"""SELECT
                       COALESCE(artist_override, artist, derived_tag) AS artist_key,
                       COALESCE(MAX(artist_override), MAX(artist), MAX(derived_tag)) AS artist,
                       COUNT(*) AS track_count,
                       COUNT(DISTINCT COALESCE(album,'')) AS album_count,
                       COALESCE(MAX(poster_override_url), MAX(image_url)) AS poster_url,
                       MAX(poster_override_url) AS poster_override_url,
                       MAX(image_url) AS fetched_poster_url,
                       MAX(musicbrainz_artist_id) AS musicbrainz_artist_id,
                       MAX(description) AS description
                   FROM library_entries
                   WHERE {where_sql}
                   GROUP BY artist_key
                   ORDER BY LOWER(COALESCE(MAX(artist_override), MAX(artist), MAX(derived_tag))) ASC
                   LIMIT ? OFFSET ?""",
                params + [limit, offset],
            )
            artists = [dict(r) for r in cursor.fetchall()]
            cursor.close()

        return {
            "total": total,
            "offset": offset,
            "limit": limit,
            "artists": artists,
        }

    def list_albums(self, *, offset: int = 0, limit: int = 25,
                    search: Optional[str] = None) -> Dict[str, Any]:
        """Distinct (artist, album) pairs under category='music' for
        the standalone Albums browse grid. Album browse currently only
        exists via artist detail; this powers the top-level "Albums"
        tile. Grouped on the RAW album column (override-independent)
        so a rename doesn't split an album; the effective (override)
        name is surfaced for display. Null-album rows are skipped
        (they're orphan singles, shown under the artist instead).
        """
        offset = max(0, int(offset))
        limit = max(1, min(500, int(limit)))
        params: List[Any] = []
        where = ["category = 'music'", "album IS NOT NULL", "album <> ''"]
        if search:
            where.append("(LOWER(COALESCE(album,'')) LIKE ? "
                         "OR LOWER(COALESCE(artist,derived_tag,'')) LIKE ?)")
            like = f"%{search.lower()}%"
            params.extend([like, like])
        where_sql = " AND ".join(where)

        with connect_db(self.db_path) as connection:
            connection.row_factory = sqlite3.Row
            cursor = connection.cursor()
            cursor.execute(
                f"SELECT COUNT(*) AS n FROM ("
                f"  SELECT 1 FROM library_entries WHERE {where_sql} "
                f"  GROUP BY COALESCE(artist_override,artist,derived_tag), album"
                f")",
                params,
            )
            total = int(cursor.fetchone()["n"])
            cursor.execute(
                f"""SELECT
                       COALESCE(artist_override, artist, derived_tag) AS artist_key,
                       COALESCE(MAX(artist_override), MAX(artist), MAX(derived_tag)) AS artist,
                       album AS album_raw,
                       COALESCE(MAX(album_override), album) AS album,
                       COUNT(*) AS track_count,
                       MAX(image_url) AS poster_url
                   FROM library_entries
                   WHERE {where_sql}
                   GROUP BY COALESCE(artist_override, artist, derived_tag), album
                   ORDER BY LOWER(COALESCE(MAX(artist_override),MAX(artist),MAX(derived_tag))) ASC,
                            LOWER(album) ASC
                   LIMIT ? OFFSET ?""",
                params + [limit, offset],
            )
            albums = [dict(r) for r in cursor.fetchall()]
            cursor.close()

        return {"total": total, "offset": offset,
                "limit": limit, "albums": albums}

    def search_music(self, query: str, *, limit: int = 30) -> Dict[str, Any]:
        """Combined search for the music channel's Search screen.
        Returns matching artists, albums and individual tracks (each
        capped at `limit`). Artists/albums reuse the existing browse
        queries; tracks match on track title (override-aware) or the
        effective artist/album so a song search works even when the
        title doesn't contain the term."""
        q = (query or "").strip()
        limit = max(1, min(100, int(limit)))
        if not q:
            return {"artists": [], "albums": [], "tracks": []}
        artists = self.list_artists(limit=limit, search=q).get("artists", [])
        albums = self.list_albums(limit=limit, search=q).get("albums", [])
        like = f"%{q.lower()}%"
        with connect_db(self.db_path) as connection:
            connection.row_factory = sqlite3.Row
            cursor = connection.cursor()
            cursor.execute(
                """SELECT
                       id,
                       realpath,
                       path,
                       track_number,
                       COALESCE(track_title_override, track_title, title)
                           AS track_title,
                       duration,
                       COALESCE(artist_override, artist, derived_tag)
                           AS artist,
                       COALESCE(album_override, album) AS album,
                       image_url AS album_art_url
                   FROM library_entries
                   WHERE category = 'music'
                     AND (
                       LOWER(COALESCE(track_title_override, track_title,
                                      title, '')) LIKE ?
                       OR LOWER(COALESCE(artist_override, artist,
                                         derived_tag, '')) LIKE ?
                       OR LOWER(COALESCE(album_override, album, '')) LIKE ?
                     )
                   ORDER BY
                     LOWER(COALESCE(track_title_override, track_title,
                                    title, '')) ASC
                   LIMIT ?""",
                (like, like, like, limit),
            )
            tracks = [dict(r) for r in cursor.fetchall()]
            cursor.close()
        return {"artists": artists, "albums": albums, "tracks": tracks}

    # ------------------------------------------------------------------
    # Music playlists (master-global; user-curated)
    # ------------------------------------------------------------------

    def record_recent(self, kind: str, ref: str, title: str,
                       art: Optional[str] = None,
                       cap: int = 24) -> None:
        """Upsert a recently-played entry (artist/playlist) and prune
        to the newest `cap` rows. Re-playing the same thing bumps its
        timestamp rather than duplicating (PK = kind,ref)."""
        kind = (kind or "").strip()
        ref = str(ref or "").strip()
        if kind not in ("artist", "playlist") or not ref or not title:
            return
        with connect_db(self.db_path) as cx:
            c = cx.cursor()
            c.execute("""
                INSERT INTO music_recent (kind, ref, title, art, played_at)
                VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(kind, ref) DO UPDATE SET
                    title = excluded.title,
                    art = excluded.art,
                    played_at = CURRENT_TIMESTAMP
            """, (kind, ref, title, art))
            c.execute("""
                DELETE FROM music_recent WHERE rowid NOT IN (
                    SELECT rowid FROM music_recent
                    ORDER BY played_at DESC LIMIT ?
                )
            """, (int(cap),))
            c.close()
            cx.commit()

    def list_recent(self, limit: int = 24) -> List[Dict[str, Any]]:
        """Recently played artists/playlists, newest first."""
        limit = max(1, min(100, int(limit)))
        with connect_db(self.db_path) as cx:
            cx.row_factory = sqlite3.Row
            c = cx.cursor()
            c.execute("""
                SELECT kind, ref, title, art, played_at
                  FROM music_recent
                 ORDER BY played_at DESC
                 LIMIT ?
            """, (limit,))
            rows = [dict(r) for r in c.fetchall()]
            c.close()
        return rows

    def list_playlists(self) -> List[Dict[str, Any]]:
        """All playlists with track_count + a representative cover
        (first track's art). Newest-updated first so an active
        playlist floats up."""
        with connect_db(self.db_path) as cx:
            cx.row_factory = sqlite3.Row
            c = cx.cursor()
            c.execute("""
                SELECT p.id, p.name, p.created_at, p.updated_at,
                       COUNT(t.entry_id) AS track_count,
                       (SELECT le.image_url
                          FROM music_playlist_tracks mt
                          JOIN library_entries le ON le.id = mt.entry_id
                         WHERE mt.playlist_id = p.id
                         ORDER BY mt.position ASC LIMIT 1) AS poster_url
                  FROM music_playlists p
                  LEFT JOIN music_playlist_tracks t ON t.playlist_id = p.id
                 GROUP BY p.id
                 ORDER BY p.updated_at DESC, p.id DESC
            """)
            rows = [dict(r) for r in c.fetchall()]
            c.close()
        return rows

    def get_playlist(self, pid: int) -> Optional[Dict[str, Any]]:
        """Playlist detail with ordered tracks joined LIVE to
        library_entries (so a moved/rescanned file still resolves).
        Tracks whose entry_id no longer exists are skipped."""
        with connect_db(self.db_path) as cx:
            cx.row_factory = sqlite3.Row
            c = cx.cursor()
            c.execute("SELECT * FROM music_playlists WHERE id = ?", (int(pid),))
            head = c.fetchone()
            if head is None:
                c.close()
                return None
            c.execute("""
                SELECT mt.position, mt.entry_id,
                       le.realpath, le.path, le.track_number,
                       COALESCE(le.track_title_override, le.track_title,
                                le.title) AS track_title,
                       le.artist, le.derived_tag, le.album,
                       le.album_override, le.duration, le.image_url
                  FROM music_playlist_tracks mt
                  JOIN library_entries le ON le.id = mt.entry_id
                 WHERE mt.playlist_id = ?
                 ORDER BY mt.position ASC
            """, (int(pid),))
            tracks = []
            for r in c.fetchall():
                tracks.append({
                    "position": r["position"],
                    "entry_id": r["entry_id"],
                    "realpath": r["realpath"],
                    # What a TV plays: the stored form (media/<folder>/...);
                    # realpath is the master's own disk path (2026-12-07).
                    "path": r["path"],
                    "track_number": r["track_number"],
                    "track_title": r["track_title"] or "Untitled",
                    "artist": r["artist"] or r["derived_tag"],
                    "album": r["album_override"] or r["album"],
                    "duration": r["duration"],
                    "art": r["image_url"],
                })
            c.close()
        d = dict(head)
        d["tracks"] = tracks
        d["track_count"] = len(tracks)
        return d

    def create_playlist(self, name: str) -> Dict[str, Any]:
        name = (name or "").strip() or "Untitled playlist"
        with connect_db(self.db_path) as cx:
            c = cx.cursor()
            c.execute("INSERT INTO music_playlists (name) VALUES (?)", (name,))
            pid = c.lastrowid
            c.close()
            cx.commit()
        return {"id": pid, "name": name}

    def rename_playlist(self, pid: int, name: str) -> bool:
        name = (name or "").strip()
        if not name:
            return False
        with connect_db(self.db_path) as cx:
            c = cx.cursor()
            c.execute("UPDATE music_playlists SET name = ?, "
                      "updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                      (name, int(pid)))
            changed = c.rowcount > 0
            c.close()
            cx.commit()
        return changed

    def delete_playlist(self, pid: int) -> bool:
        with connect_db(self.db_path) as cx:
            c = cx.cursor()
            c.execute("DELETE FROM music_playlist_tracks WHERE playlist_id = ?",
                      (int(pid),))
            c.execute("DELETE FROM music_playlists WHERE id = ?", (int(pid),))
            changed = c.rowcount > 0
            c.close()
            cx.commit()
        return changed

    def add_tracks_to_playlist(self, pid: int,
                               entry_ids: List[int]) -> int:
        """Append entry_ids to the end (preserving the given order —
        used for both per-song [one id] and per-album [many ids]).
        Skips ids already present so re-adding an album doesn't
        duplicate. Returns the number actually appended."""
        with connect_db(self.db_path) as cx:
            c = cx.cursor()
            c.execute("SELECT 1 FROM music_playlists WHERE id = ?",
                      (int(pid),))
            if c.fetchone() is None:
                c.close()
                return 0
            c.execute("SELECT COALESCE(MAX(position), -1) "
                      "FROM music_playlist_tracks WHERE playlist_id = ?",
                      (int(pid),))
            pos = int(c.fetchone()[0]) + 1
            c.execute("SELECT entry_id FROM music_playlist_tracks "
                      "WHERE playlist_id = ?", (int(pid),))
            existing = {r[0] for r in c.fetchall()}
            added = 0
            for eid in entry_ids:
                try:
                    eid = int(eid)
                except (TypeError, ValueError):
                    continue
                if eid in existing:
                    continue
                c.execute("INSERT INTO music_playlist_tracks "
                          "(playlist_id, entry_id, position) "
                          "VALUES (?, ?, ?)", (int(pid), eid, pos))
                existing.add(eid)
                pos += 1
                added += 1
            if added:
                c.execute("UPDATE music_playlists SET "
                          "updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                          (int(pid),))
            c.close()
            cx.commit()
        return added

    def remove_playlist_track(self, pid: int, position: int) -> bool:
        """Remove the track at `position`, then compact positions so
        they stay 0-based contiguous (keeps the PRIMARY KEY happy and
        reorder logic simple)."""
        with connect_db(self.db_path) as cx:
            c = cx.cursor()
            c.execute("DELETE FROM music_playlist_tracks "
                      "WHERE playlist_id = ? AND position = ?",
                      (int(pid), int(position)))
            if c.rowcount == 0:
                c.close()
                return False
            c.execute("SELECT entry_id FROM music_playlist_tracks "
                      "WHERE playlist_id = ? ORDER BY position ASC",
                      (int(pid),))
            remaining = [r[0] for r in c.fetchall()]
            c.execute("DELETE FROM music_playlist_tracks WHERE playlist_id = ?",
                      (int(pid),))
            for i, eid in enumerate(remaining):
                c.execute("INSERT INTO music_playlist_tracks "
                          "(playlist_id, entry_id, position) VALUES (?,?,?)",
                          (int(pid), eid, i))
            c.execute("UPDATE music_playlists SET "
                      "updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                      (int(pid),))
            c.close()
            cx.commit()
        return True

    # ------------------------------------------------------------------
    # Games library (read side)
    # ------------------------------------------------------------------

    def list_game_systems(self) -> List[Dict[str, Any]]:
        """One row per system that has at least one game on disk.

        Returns: [{system, game_count, has_metadata_count, image_url}, …]
        sorted alphabetically by system. Powers the games.html landing
        page. `has_metadata_count` lets the UI show a "12 of 800
        enriched" progress hint per system. `image_url` is set when
        the admin has uploaded a banner image for this system to
        runtime/system_art/<system>.<ext> — null otherwise so the
        UI can fall back to the text-only card layout.
        """
        with connect_db(self.db_path) as connection:
            connection.row_factory = sqlite3.Row
            cursor = connection.cursor()
            cursor.execute(
                """SELECT system,
                          COUNT(*) AS game_count,
                          SUM(CASE WHEN metadata_source IS NOT NULL THEN 1 ELSE 0 END)
                              AS has_metadata_count
                     FROM library_entries
                    WHERE category = 'games' AND system IS NOT NULL
                    GROUP BY system
                    ORDER BY system ASC"""
            )
            rows = [dict(r) for r in cursor.fetchall()]
            cursor.close()

        # Attach admin-uploaded banner art if present. Cheap dir scan
        # — if this ever needs caching, do it then; the games landing
        # page hits this endpoint once per visit and there are <50
        # systems on the most stuffed retro library.
        import os
        art_dir = "runtime/system_art"
        if os.path.isdir(art_dir):
            existing = {f.lower(): f for f in os.listdir(art_dir)}
            for row in rows:
                slug = (row.get("system") or "").lower()
                # Look for any extension match. Order matters only
                # for cache-busting; first hit wins.
                for ext in (".jpg", ".jpeg", ".png", ".webp"):
                    candidate = f"{slug}{ext}"
                    if candidate in existing:
                        # URL-encode the actual filename (preserves
                        # original case) for the response.
                        row["image_url"] = f"/runtime/system_art/{existing[candidate]}"
                        break
                else:
                    row["image_url"] = None
        else:
            for row in rows:
                row["image_url"] = None
        return rows

    def list_games(self, *, system: Optional[str] = None,
                   offset: int = 0, limit: int = 50,
                   search: Optional[str] = None,
                   letter: Optional[str] = None,
                   unmatched_only: bool = False) -> Dict[str, Any]:
        """Paginated list of games, optionally filtered by system,
        free-text search on title, AND/OR a starting-letter bucket,
        AND/OR "unmatched only" (no IGDB cover art yet).

        `letter`: single character A-Z (case-insensitive) or '#' for
        titles starting with a digit / non-letter. None = all letters.
        `unmatched_only`: True restricts results to image_url IS NULL —
        the master-only "find what to fix" filter.

        Fields per game: id, realpath, title, system, description,
        release_year, image_url, metadata_source, igdb_game_id,
        ppv_available, ppv_price.
        """
        offset = max(0, int(offset))
        # Cap is high enough to return an entire system in one shot —
        # NES alone has 858 games and the TV browse page paginates
        # locally rather than back-and-forth to master. Bumped from
        # 500 → 5000 on 2026-04-25 evening after noticing the
        # picker was capping at 500 of 858. Server-side pagination
        # is still here for admin pages that want it.
        limit = max(1, min(5000, int(limit)))
        where = ["category = 'games'"]
        params: List[Any] = []
        if system:
            where.append("system = ?")
            params.append(system.lower())
        if search:
            where.append("LOWER(COALESCE(title,'')) LIKE ?")
            params.append(f"%{search.lower()}%")
        if unmatched_only:
            where.append("image_url IS NULL")
        if letter:
            l = letter.strip()
            if l == "#":
                # Titles starting with a non-letter (digits, symbols).
                # SQLite's GLOB is the cheapest portable test.
                where.append("UPPER(SUBSTR(title,1,1)) NOT GLOB '[A-Z]'")
            elif len(l) == 1 and l.isalpha():
                where.append("UPPER(SUBSTR(title,1,1)) = ?")
                params.append(l.upper())
            # Anything else: silently ignore (no filter).
        where_sql = " AND ".join(where)

        with connect_db(self.db_path) as connection:
            connection.row_factory = sqlite3.Row
            cursor = connection.cursor()
            cursor.execute(
                f"SELECT COUNT(*) AS n FROM library_entries WHERE {where_sql}",
                params,
            )
            total = int(cursor.fetchone()["n"])
            cursor.execute(
                f"""SELECT id, realpath, path, title, system,
                           description, release_year, image_url,
                           metadata_source, igdb_game_id,
                           COALESCE(ppv_available, 0) AS ppv_available,
                           COALESCE(ppv_price, 1) AS ppv_price
                      FROM library_entries
                     WHERE {where_sql}
                     ORDER BY LOWER(title) ASC, id ASC
                     LIMIT ? OFFSET ?""",
                params + [limit, offset],
            )
            games = [dict(r) for r in cursor.fetchall()]
            cursor.close()

        return {
            "total": total,
            "offset": offset,
            "limit": limit,
            "system": system,
            "search": search,
            "letter": letter,
            "games": games,
        }

    def list_unenriched_games(self, system: str, limit: int = 50) -> List[Dict[str, Any]]:
        """Return up to `limit` games for `system` that lack a cover
        image (image_url IS NULL). Image is the primary "needs
        enrichment" signal because IGDB game records reliably have
        cover art, but description + release_year are often missing
        upstream — using either as a candidate signal made the loop
        re-process the same rows forever (each pass would fetch the
        same image-only payload, no-op the description/year column,
        but still match the filter on the next pass).

        Ordered by id so the bulk-enrich loop naturally walks the
        library: as covers land, those rows drop out and the next
        batch returns the next chunk.
        """
        with connect_db(self.db_path) as connection:
            connection.row_factory = sqlite3.Row
            cursor = connection.cursor()
            cursor.execute(
                """SELECT id, realpath, title, system,
                          description, release_year, image_url,
                          metadata_source, igdb_game_id
                     FROM library_entries
                    WHERE category = 'games'
                      AND system = ?
                      AND image_url IS NULL
                    ORDER BY id ASC
                    LIMIT ?""",
                (system.lower(), max(1, min(500, int(limit)))),
            )
            rows = [dict(r) for r in cursor.fetchall()]
            cursor.close()
        return rows

    def count_unenriched_games(self, system: str) -> int:
        """Total count of un-enriched games for one system. Lets the UI
        show "X of Y games need enrichment" before kicking off a run.
        Same filter as list_unenriched_games: image_url IS NULL.
        """
        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            cursor.execute(
                """SELECT COUNT(*) FROM library_entries
                    WHERE category = 'games'
                      AND system = ?
                      AND image_url IS NULL""",
                (system.lower(),),
            )
            n = cursor.fetchone()[0]
            cursor.close()
        return int(n)

    def list_games_letter_buckets(self, system: Optional[str] = None) -> List[str]:
        """Distinct first-letter buckets that have games for `system`
        (or all systems if None). Used to grey-out empty letter
        buttons in the alphabet bar. '#' represents non-letter starts.
        """
        where = ["category = 'games'"]
        params: List[Any] = []
        if system:
            where.append("system = ?")
            params.append(system.lower())
        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            cursor.execute(
                f"""SELECT DISTINCT UPPER(SUBSTR(title,1,1)) AS letter
                      FROM library_entries
                     WHERE {' AND '.join(where)}
                       AND title IS NOT NULL AND title != ''""",
                params,
            )
            raw = {row[0] for row in cursor.fetchall() if row[0]}
            cursor.close()
        out = []
        for ch in raw:
            if ch.isalpha() and len(ch) == 1:
                out.append(ch)
            else:
                out.append("#")
        # Dedupe + sort.
        return sorted(set(out))

    def get_artist_detail(self, artist_name: str) -> Optional[Dict[str, Any]]:
        """Artist detail: albums list with their tracks. Returns None if
        no rows match. Artist match is a case-insensitive compare
        against `artist` column (falls back to `derived_tag` for files
        missing ID3 artist)."""
        with connect_db(self.db_path) as connection:
            connection.row_factory = sqlite3.Row
            cursor = connection.cursor()
            cursor.execute(
                """SELECT * FROM library_entries
                   WHERE category = 'music'
                     AND LOWER(COALESCE(artist_override, artist, derived_tag, '')) = LOWER(?)
                   ORDER BY COALESCE(album, ''),
                            COALESCE(track_number, 9999),
                            COALESCE(track_title, title)""",
                (artist_name,),
            )
            rows = [dict(r) for r in cursor.fetchall()]
            cursor.close()
        if not rows:
            return None

        # Group by album. Key on the RAW album column (not the
        # override) so renaming an album doesn't split its tracks into
        # two buckets. Preserve order of first appearance; null-album
        # rows land in a "(Singles)" bucket.
        albums_by_key: Dict[str, Dict[str, Any]] = {}
        album_order: List[str] = []
        for r in rows:
            raw_album = (r.get("album") or "").strip()
            key = raw_album if raw_album else "(Singles)"
            effective = (r.get("album_override") or raw_album or "(Singles)").strip() or "(Singles)"
            if key not in albums_by_key:
                albums_by_key[key] = {
                    "album": effective,
                    "album_raw": raw_album or None,
                    "album_override": r.get("album_override"),
                    "musicbrainz_release_id": r.get("musicbrainz_release_id"),
                    "album_art_url": r.get("image_url"),
                    "tracks": [],
                }
                album_order.append(key)
            albums_by_key[key]["tracks"].append({
                "id": r.get("id"),
                "realpath": r.get("realpath"),
                "path": r.get("path"),
                "track_number": r.get("track_number"),
                "track_title": (r.get("track_title_override")
                                or r.get("track_title")
                                or r.get("title")),
                "track_title_raw": r.get("track_title") or r.get("title"),
                "track_title_override": r.get("track_title_override"),
                "duration": r.get("duration"),
            })

        return {
            "artist": rows[0].get("artist") or rows[0].get("derived_tag") or artist_name,
            "artist_key": rows[0].get("artist") or rows[0].get("derived_tag") or artist_name,
            "track_count": len(rows),
            "album_count": len(albums_by_key),
            # Effective poster — override wins over fetched. Both raw
            # values surfaced so the edit form knows whether the user
            # has pinned a manual URL.
            "poster_url": rows[0].get("poster_override_url") or rows[0].get("image_url"),
            "poster_override_url": rows[0].get("poster_override_url"),
            "fetched_poster_url": rows[0].get("image_url"),
            "musicbrainz_artist_id": rows[0].get("musicbrainz_artist_id"),
            "description": rows[0].get("description"),
            "albums": [albums_by_key[key] for key in album_order],
        }

    def update_album_fields(self, artist_name: str, album_key: str,
                            updates: Dict[str, Any]) -> int:
        """Update every track row for (artist, album). `album_key` is
        the RAW album column value — group uses the override-ignoring
        key so renames still target the original rows. Pass
        '(Singles)' to hit rows where album IS NULL (the Singles
        bucket — in practice those are orphaned tracks and per-album
        pinning doesn't apply; kept for symmetry).

        Allowed columns:
          - album_override           (rename album)
          - musicbrainz_release_id   (pin release MBID for enricher)
        """
        allowed = {"album_override", "musicbrainz_release_id"}
        clean = {k: v for k, v in updates.items() if k in allowed}
        if not clean:
            return 0
        set_sql = ", ".join(f"{k} = ?" for k in clean.keys()) + ", updated_at = CURRENT_TIMESTAMP"
        params = list(clean.values()) + [artist_name]

        if album_key == "(Singles)":
            where = ("WHERE category = 'music' "
                     "  AND LOWER(COALESCE(artist_override, artist, derived_tag, '')) = LOWER(?) "
                     "  AND (album IS NULL OR album = '')")
        else:
            where = ("WHERE category = 'music' "
                     "  AND LOWER(COALESCE(artist_override, artist, derived_tag, '')) = LOWER(?) "
                     "  AND album = ?")
            params.append(album_key)

        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            cursor.execute(
                f"UPDATE library_entries SET {set_sql} {where}",
                params,
            )
            n = cursor.rowcount
            cursor.close()
            connection.commit()
            return n

    def update_track_fields(self, entry_id: int,
                            updates: Dict[str, Any]) -> int:
        """Update a single music-track row by primary-key id. Whitelist:
          - track_title_override
          - artist_override   (pin artist; survives rescans)
        """
        allowed = {"track_title_override", "artist_override"}
        clean = {k: v for k, v in updates.items() if k in allowed}
        if not clean:
            return 0
        set_sql = ", ".join(f"{k} = ?" for k in clean.keys()) + ", updated_at = CURRENT_TIMESTAMP"
        params = list(clean.values()) + [entry_id]
        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            cursor.execute(
                f"UPDATE library_entries SET {set_sql} "
                f"WHERE id = ? AND category = 'music'",
                params,
            )
            n = cursor.rowcount
            cursor.close()
            connection.commit()
            return n

    def update_artist_fields(self, artist_name: str, updates: Dict[str, Any]) -> int:
        """Bulk-update every music library row matching `artist_name`
        (case-insensitive on COALESCE(artist, derived_tag)). Only the
        columns listed below are honored; anything else in `updates`
        is silently ignored to keep the surface tight. Returns the
        number of rows updated.

        Allowed:
          - artist                (rename — overwrites ID3 tag value)
          - description           (artist bio / notes)
          - image_url             (artist poster override)
          - musicbrainz_artist_id (MBID pin for the enricher)
        """
        allowed = {"artist", "description", "image_url",
                   "poster_override_url", "musicbrainz_artist_id"}
        clean = {k: v for k, v in updates.items() if k in allowed}
        if not clean:
            return 0
        set_sql = ", ".join(f"{k} = ?" for k in clean.keys()) + ", updated_at = CURRENT_TIMESTAMP"
        params = list(clean.values()) + [artist_name]
        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            cursor.execute(
                f"UPDATE library_entries SET {set_sql} "
                f"WHERE category = 'music' "
                f"  AND LOWER(COALESCE(artist_override, artist, derived_tag, '')) = LOWER(?)",
                params,
            )
            n = cursor.rowcount
            cursor.close()
            connection.commit()
            return n

    def get_tv_show_detail(self, derived_tag: str) -> Optional[Dict[str, Any]]:
        """Show-detail payload: header fields + every episode grouped
        by season. Returns None if no rows match the tag.

        Uses the same "dominant tmdb_show_id wins" rule as `list_shows`
        (folder-is-king principle, see backlog/library_card_collision.md)
        so the header reads consistently when the tag contains
        cross-matched stragglers (B5 folder with mis-enriched Crusade
        files, or an intentional sequence-chain layout). All rows
        still render in the seasons list — stragglers are NOT hidden;
        they're flagged as `mismatched_show: true` so the UI can
        annotate them for operator review.
        """
        with connect_db(self.db_path) as connection:
            connection.row_factory = sqlite3.Row
            cursor = connection.cursor()
            cursor.execute(
                """SELECT * FROM library_entries
                   WHERE category = 'shows' AND derived_tag = ?
                   ORDER BY season_number, episode_number, title""",
                (derived_tag,),
            )
            rows = [dict(r) for r in cursor.fetchall()]
            cursor.close()
        if not rows:
            return None

        # Per-episode subtitle status (sidecar only — fast; one
        # os.listdir per season folder, cached). Lets the detail page
        # show which episodes have/lack subs without an ffprobe storm.
        try:
            from krevon.subtitle_fetch import sidecar_present_cached
            _dir_cache: Dict[str, list] = {}
            for r in rows:
                rp = r.get("realpath") or ""
                r["has_sub"] = (r.get("has_embedded_sub") == 1) or (
                    bool(rp) and sidecar_present_cached(rp, _dir_cache))
        except Exception:  # noqa: BLE001
            for r in rows:
                r["has_sub"] = False

        # Pick the dominant tmdb_show_id (most rows wins; non-null
        # beats null on ties). Same algorithm as list_shows so the
        # card and the detail header agree.
        bucket_counts: Dict[Any, int] = {}
        for r in rows:
            tid = r.get("tmdb_show_id")
            bucket_counts[tid] = bucket_counts.get(tid, 0) + 1
        # Stable sort: high count first, non-null before null on ties.
        ranked = sorted(
            bucket_counts.items(),
            key=lambda kv: (-kv[1], kv[0] is None),
        )
        dominant_tmdb = ranked[0][0] if ranked else None

        # Header fields come from the dominant bucket only — never
        # mix-and-matched across stragglers.
        def _first_in_dominant(field):
            for r in rows:
                if r.get("tmdb_show_id") != dominant_tmdb:
                    continue
                v = r.get(field)
                if v is not None and v != "":
                    return v
            return None

        # Tag stragglers so the season grid can render them with a
        # "doesn't match this show" hint without filtering them out.
        for r in rows:
            r["mismatched_show"] = (
                r.get("tmdb_show_id") is not None
                and r.get("tmdb_show_id") != dominant_tmdb
            )

        seasons: Dict[int, List[Dict[str, Any]]] = {}
        for r in rows:
            sn = r.get("season_number")
            seasons.setdefault(sn if sn is not None else -1, []).append(r)

        straggler_count = sum(1 for r in rows if r["mismatched_show"])

        # Show-level genres (JSON name-array on the dominant row) → real
        # array, so the show-editor's genre checklist pre-checks them.
        _g_raw = _first_in_dominant("genres")
        try:
            _genres = json.loads(_g_raw) if _g_raw else []
            if not isinstance(_genres, list):
                _genres = []
        except Exception:  # noqa: BLE001
            _genres = []

        # Per-episode chapter state (fluid DB) — the needs-attention
        # chapters flag's per-row answer: 'yes' (has points), 'empty'
        # (scanned, detector found no cuts — an honest result), None
        # (never scanned — the background pass hasn't reached it).
        try:
            from krevon.station_manager import StationManager as _SM
            with connect_db(_SM().server_conf["db_path"]) as _fc:
                _rps = [r.get("realpath") for r in rows if r.get("realpath")]
                _qm = ",".join("?" * len(_rps))
                _cmap = {}
                if _rps:
                    for _p, _pts in _fc.execute(
                            "SELECT path, points FROM chapter_points "
                            f"WHERE path IN ({_qm})", _rps):
                        try:
                            _has = bool(json.loads(_pts)) if _pts else False
                        except Exception:  # noqa: BLE001
                            _has = False
                        _cmap[_p] = "yes" if _has else "empty"
            for r in rows:
                r["chapter_state"] = _cmap.get(r.get("realpath"))
        except Exception:  # noqa: BLE001
            for r in rows:
                r["chapter_state"] = None

        try:
            from krevon.content_verify import mismatch_details
            with connect_db(self.db_path) as _cc:
                _cm = mismatch_details(
                    _cc, [r.get("realpath") for r in rows
                          if r.get("realpath")])
            from krevon.episode_pins import pins_for
            with connect_db(self.db_path) as _pc:
                _pins = pins_for(_pc, [r.get("realpath") for r in rows])
            for r in rows:
                r["content_mismatch"] = _cm.get(r.get("realpath"))
                r["pinned_episode"] = _pins.get(r.get("realpath"))
        except Exception:  # noqa: BLE001
            for r in rows:
                r["content_mismatch"] = None
                r["pinned_episode"] = None

        # Episode-title mode (episode_match_modes): surfaces the lever
        # the operator pulled — 'filename' (locked), 'title'
        # (auto re-align), 'numbers' (audit dismissed) — so the detail
        # page can SHOW the state and offer the reversal control
        # (2026-09-28: an invisible mode isn't a lever).
        _match_mode = None
        try:
            with connect_db(self.db_path) as _mc:
                _mr = _mc.execute(
                    "SELECT mode FROM episode_match_modes "
                    "WHERE derived_tag=?", (derived_tag,)).fetchone()
                _match_mode = _mr[0] if _mr else None
        except Exception:  # noqa: BLE001 — table not created yet
            _match_mode = None

        try:
            from krevon.show_break_mode import get as _sbm_get
            _at_end = _sbm_get(derived_tag)
        except Exception:  # noqa: BLE001
            _at_end = False

        return {
            "derived_tag": derived_tag,
            "episode_match_mode": _match_mode,
            "commercials_at_end": _at_end,
            "show_title": _first_in_dominant("show_title") or derived_tag,
            "tmdb_show_id": dominant_tmdb,
            "show_poster_url": _first_in_dominant("show_poster_url"),
            "description": _first_in_dominant("description"),
            "preferred_audio_lang": _first_in_dominant("preferred_audio_lang"),
            "preferred_subtitle_lang": _first_in_dominant("preferred_subtitle_lang"),
            "genres": _genres,
            "episode_count": len(rows),
            "season_count": len([s for s in seasons.keys() if s != -1]),
            "straggler_count": straggler_count,
            "seasons": [
                {
                    "season_number": s,
                    "episode_count": len(eps),
                    "season_poster_url": next((e.get("season_poster_url") for e in eps if e.get("season_poster_url")), None),
                    "episodes": eps,
                }
                for s, eps in sorted(seasons.items(), key=lambda kv: (0 if kv[0] == -1 else 1, kv[0]))
            ],
        }

    def list_show_stragglers(self) -> List[Dict[str, Any]]:
        """Find every (derived_tag, alternate_tmdb_show_id) bucket of
        rows whose tmdb_show_id disagrees with the dominant identity
        for their derived_tag.

        Surfaces the residual fallout from the pre-folder-is-king
        enrichment bug (B5/Crusade case + any silent cousins) AND
        intentional sequence-chain folders that the operator has
        chosen to leave mixed. Either way the operator wants to see
        the list — review, fix, or annotate.

        Returns one row per (derived_tag, straggler_tmdb_show_id):
            {
              derived_tag,
              dominant_tmdb_show_id, dominant_show_title,
              straggler_tmdb_show_id, straggler_show_title,
              row_count, sample_path,
            }
        Sorted by tag then row_count desc so the worst-affected
        buckets surface first within each tag.
        """
        with connect_db(self.db_path) as connection:
            connection.row_factory = sqlite3.Row
            cursor = connection.cursor()
            cursor.execute(
                """WITH dom AS (
                       SELECT derived_tag, tmdb_show_id,
                              MAX(show_title) AS show_title,
                              COUNT(*) AS cnt,
                              ROW_NUMBER() OVER (
                                  PARTITION BY derived_tag
                                  ORDER BY COUNT(*) DESC,
                                           (tmdb_show_id IS NULL) ASC
                              ) AS rnk
                       FROM library_entries
                       WHERE category = 'shows'
                       GROUP BY derived_tag, tmdb_show_id
                   ),
                   dominant_per_tag AS (
                       SELECT derived_tag, tmdb_show_id, show_title
                       FROM dom WHERE rnk = 1
                   )
                   SELECT le.derived_tag,
                          dpt.tmdb_show_id   AS dominant_tmdb_show_id,
                          dpt.show_title     AS dominant_show_title,
                          le.tmdb_show_id    AS straggler_tmdb_show_id,
                          MAX(le.show_title) AS straggler_show_title,
                          COUNT(*)           AS row_count,
                          MIN(le.realpath)   AS sample_path
                   FROM library_entries le
                   JOIN dominant_per_tag dpt
                     ON dpt.derived_tag = le.derived_tag
                   WHERE le.category = 'shows'
                     AND le.tmdb_show_id IS NOT NULL
                     AND dpt.tmdb_show_id IS NOT NULL
                     AND le.tmdb_show_id != dpt.tmdb_show_id
                   GROUP BY le.derived_tag, le.tmdb_show_id
                   ORDER BY le.derived_tag, row_count DESC""",
            )
            rows = [dict(r) for r in cursor.fetchall()]
            # A file inside a folder the operator declared to be this
            # show (path_tmdb_overrides, "Set per-subfolder override")
            # is intended, not a straggler: Josie_Pussycats holds the
            # 1970 original and 1972's 'in Outer Space' in their own
            # subfolders, 16 episodes each, and was flagged for ever.
            try:
                from krevon.catalog_io import CatalogIO
                declared = [(o["path_prefix"].rstrip("/") + "/",
                             int(o["tmdb_show_id"]))
                            for o in CatalogIO().list_path_tmdb_overrides()]
            except Exception:  # noqa: BLE001
                declared = []
            if declared and rows:
                kept = []
                for r in rows:
                    paths = [p for (p,) in cursor_paths(
                        connection, r["derived_tag"],
                        r["straggler_tmdb_show_id"])]
                    undeclared = [p for p in paths if not any(
                        p.startswith(pre) and sid == r["straggler_tmdb_show_id"]
                        for pre, sid in declared)]
                    if undeclared:
                        r["row_count"] = len(undeclared)
                        r["sample_path"] = min(undeclared)
                        kept.append(r)
                rows = kept
            cursor.close()
        return rows

    def update_tv_show_fields(self, derived_tag: str,
                              fields: Dict[str, Any]) -> int:
        """Show-level edit: propagate the given fields to EVERY library
        row matching derived_tag (and category='shows'). Used by the
        TV Shows page show-edit affordance so e.g. setting a custom
        show_title or show_poster_url updates all 26 episodes in one go.

        Whitelist applies — only show-level columns may pass through
        (no per-episode fields like episode_title)."""
        allowed = frozenset({
            "show_title", "show_poster_url", "description", "tmdb_show_id",
            # Per-show preferred audio language — propagates to all
            # episodes so multi-audio shows default consistently.
            "preferred_audio_lang",
            # Per-show preferred subtitle language (auto-on when set).
            "preferred_subtitle_lang",
            # Manual genre override (JSON name-array) — set by the portal
            # show-editor. The PUT handler normalizes a list → JSON string
            # before this runs; written to every episode row, so the TV
            # genre rails pick it up. Sticky: the auto-backfill agent only
            # touches shows with NO genres, so it won't clobber an override.
            "genres",
        })
        coerced = {
            k: (None if isinstance(v, str) and v == "" else v)
            for k, v in fields.items() if k in allowed
        }
        if not coerced:
            return 0
        sets = ", ".join(f"{k} = ?" for k in coerced)
        params = list(coerced.values()) + [derived_tag]
        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            cursor.execute(
                f"UPDATE library_entries SET {sets}, updated_at = CURRENT_TIMESTAMP "
                f"WHERE category = 'shows' AND derived_tag = ?",
                params,
            )
            n = cursor.rowcount
            cursor.close()
            connection.commit()
            return n

    def list_unenriched_features(self,
                                  category: Optional[str] = None,
                                  derived_tag: Optional[str] = None,
                                  ) -> List[Dict[str, Any]]:
        """Return library_entries that look like TV episodes (have a
        season/episode markers in path or filename) but lack TMDB
        enrichment. Used by the library enrichment runner to bound
        TMDB lookups to rows that actually need them.

        `derived_tag` scopes the match to a single show (the TV Show
        detail page's "change TMDB id → re-enrich" flow uses this
        so it doesn't sweep every unenriched row in the library)."""
        # Auto-enrich candidate criteria:
        #   * content_type = 'feature' (TV episodes / movies)
        #   * lacks core TMDB metadata (show_title or episode_title NULL)
        #   * AND we haven't already tried to enrich it
        #     (metadata_fetched_at IS NULL)
        #
        # The metadata_fetched_at gate is critical: without it the
        # auto-enrich loop forever picks up rows TMDB can't match
        # (foreign content, obscure naming, custom rips). This showed
        # up on prod cutover 2026-05-02 — about 657 rows were stuck
        # being re-attempted on every call. Once stamped (even on
        # miss, with metadata_source='tmdb_no_match'), the row drops
        # out and the operator can manually fix it via the per-show
        # refetch UI which clears these columns to re-enable retry.
        sql = (
            "SELECT * FROM library_entries "
            "WHERE content_type = 'feature' "
            "AND (show_title IS NULL OR episode_title IS NULL) "
            "AND metadata_fetched_at IS NULL"
        )
        params: list = []
        if category:
            sql += " AND category = ?"
            params.append(category)
        if derived_tag:
            sql += " AND derived_tag = ?"
            params.append(derived_tag)
        sql += " ORDER BY id"
        with connect_db(self.db_path) as connection:
            connection.row_factory = sqlite3.Row
            cursor = connection.cursor()
            cursor.execute(sql, params)
            rows = cursor.fetchall()
            cursor.close()
            return [dict(r) for r in rows]

    def list_entries_under_path(self, path_prefix: str) -> List[Dict[str, Any]]:
        """Return every library_entries row whose realpath starts with
        the given prefix (recursive — direct children + all subfolders).
        Used by playlist stations to gather their content pool from a
        single configured folder. The prefix should typically end with
        '/' to avoid matching sibling folders that happen to share the
        same name prefix (e.g., 'My Mix' would otherwise also match
        'My Mix 2'). Caller is responsible for ensuring the trailing
        slash semantics it wants."""
        sql = (
            "SELECT * FROM library_entries "
            "WHERE realpath LIKE ? "
            "AND duration > 0 "
            "ORDER BY realpath"
        )
        with connect_db(self.db_path) as connection:
            connection.row_factory = sqlite3.Row
            cursor = connection.cursor()
            cursor.execute(sql, (path_prefix + "%",))
            rows = cursor.fetchall()
            cursor.close()
            return [dict(r) for r in rows]

    def list_identified_show_rows(self) -> List[Dict[str, Any]]:
        """Return realpath + tmdb_show_id + show_title for every shows
        row that already has a TMDB identity. Used by the enrichment
        runner to build a per-folder identity map so future enrichment
        passes can refuse to cross-match files in an established folder
        to an unrelated TMDB show. See `CatalogEnricher.__init__`'s
        `folder_identities` docstring for the bug class this prevents."""
        sql = (
            "SELECT realpath, tmdb_show_id, show_title "
            "FROM library_entries "
            "WHERE category = 'shows' AND tmdb_show_id IS NOT NULL "
            "AND realpath IS NOT NULL"
        )
        with connect_db(self.db_path) as connection:
            connection.row_factory = sqlite3.Row
            cursor = connection.cursor()
            cursor.execute(sql)
            rows = cursor.fetchall()
            cursor.close()
            return [dict(r) for r in rows]

    def clear_tmdb_fields_for_tag(self, derived_tag: str) -> int:
        """Blank out every TMDB-sourced column on all shows rows
        matching the given derived_tag, so the next enrichment pass
        picks them up and repopulates from whatever tmdb_show_id is
        currently on the rows. Used by the TV Show detail page when
        the user changes tmdb_show_id — clearing the stale show+
        episode metadata is the only way to force a re-fetch, because
        the enricher's `list_unenriched_features` filter ignores rows
        that already have a show_title / episode_title.

        Does NOT touch tmdb_show_id itself (the caller sets that) or
        any user-owned columns (derived_tag, realpath, content_type).
        Returns rowcount."""
        cols = [
            "show_title", "show_poster_url", "description",
            "episode_title", "episode_overview", "episode_air_date",
            "episode_still_path", "season_poster_url",
            "metadata_source", "metadata_fetched_at",
        ]
        sets = ", ".join(f"{c} = NULL" for c in cols)
        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            cursor.execute(
                f"UPDATE library_entries SET {sets}, updated_at = CURRENT_TIMESTAMP "
                f"WHERE category = 'shows' AND derived_tag = ?",
                (derived_tag,),
            )
            n = cursor.rowcount
            cursor.close()
            connection.commit()
            return n

    def reset_all_rotation(self) -> int:
        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            cursor.execute("DELETE FROM station_rotation")
            n = cursor.rowcount
            cursor.close()
            connection.commit()
            return n

    # ------------------------------------------------------------------
    # Phase 1 of KREVON_GLOBAL_TAGS rollout (2026-05-09)
    #
    # library_folders + library_shows identity-table CRUD. Pure
    # scaffolding — populated by the scanner's _index_file hook and the
    # post-scan consolidate/build passes; not consumed by any code
    # outside this module in Phase 1. Phase 3 of the rollout wires the
    # global tags catalog through these tables.
    #
    # See KREVON_GLOBAL_TAGS.md §3 for the table design and §9 Phase 1
    # for the acceptance criteria these methods are written against.
    # ------------------------------------------------------------------

    def upsert_folder(self, current_path: str, derived_tag: str) -> str:
        """Get-or-create a library_folders row for a given path.

        Returns the folder's UUID id. Idempotent — repeat calls with
        the same `current_path` return the same id and just bump
        `last_seen_at` so the post-scan consolidation pass can detect
        folders the scanner DIDN'T touch this scan.

        `derived_tag` is updated on every call to track scanner-level
        derivation changes (e.g. if the immediate-subfolder convention
        changes for a category). Stale rows whose entries have been
        relinked to a renamed path retain their UUID; the consolidate
        pass updates `current_path` separately based on entry-side
        evidence.
        """
        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            cursor.execute(
                "SELECT id FROM library_folders WHERE current_path = ?",
                (current_path,),
            )
            row = cursor.fetchone()
            if row:
                folder_id = row[0]
                cursor.execute(
                    "UPDATE library_folders "
                    "   SET last_seen_at = CURRENT_TIMESTAMP, "
                    "       derived_tag = ? "
                    " WHERE id = ?",
                    (derived_tag, folder_id),
                )
            else:
                folder_id = str(uuid.uuid4())
                cursor.execute(
                    "INSERT INTO library_folders "
                    "   (id, current_path, derived_tag, "
                    "    first_seen_at, last_seen_at) "
                    "VALUES (?, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)",
                    (folder_id, current_path, derived_tag),
                )
            cursor.close()
            connection.commit()
            return folder_id

    def get_folder_by_id(self, folder_id: str) -> Optional[Dict[str, Any]]:
        with connect_db(self.db_path) as connection:
            connection.row_factory = sqlite3.Row
            cursor = connection.cursor()
            cursor.execute(
                "SELECT * FROM library_folders WHERE id = ?",
                (folder_id,),
            )
            row = cursor.fetchone()
            cursor.close()
            return dict(row) if row else None

    def get_folder_by_path(self, current_path: str) -> Optional[Dict[str, Any]]:
        with connect_db(self.db_path) as connection:
            connection.row_factory = sqlite3.Row
            cursor = connection.cursor()
            cursor.execute(
                "SELECT * FROM library_folders WHERE current_path = ?",
                (current_path,),
            )
            row = cursor.fetchone()
            cursor.close()
            return dict(row) if row else None

    def list_folders(self) -> List[Dict[str, Any]]:
        """All library_folders rows. Used by diagnostics + Phase 1
        rehearsal verification; not on any hot path."""
        with connect_db(self.db_path) as connection:
            connection.row_factory = sqlite3.Row
            cursor = connection.cursor()
            cursor.execute(
                "SELECT * FROM library_folders ORDER BY current_path"
            )
            rows = cursor.fetchall()
            cursor.close()
            return [dict(r) for r in rows]

    def consolidate_folders_post_scan(self, scan_started_at: datetime) -> Dict[str, Any]:
        """Detect renamed folders + drop folders with no surviving entries.

        Runs after `reconcile_renames()` (which has already pointed any
        renamed library_entries rows at their new realpaths while
        preserving their `folder_id`) and after `delete_orphans()`
        (which has dropped truly-gone library_entries rows).

        For each library_folders row the scanner did NOT bump
        `last_seen_at` on this scan, we look at the entries pointing at
        it via `folder_id`:

          1. No entries → folder is genuinely orphaned. Delete it.
          2. All entries share a single new parent dir different from
             `current_path` → folder was renamed on disk. Update the
             folder's `current_path`, push the prior path into
             `rename_history`, refresh `derived_tag` from the new
             basename, bump `last_seen_at`. UUID is preserved — this
             is the whole point of the scaffolding.
          3. All entries' parent matches `current_path` → no rename, the
             scanner just didn't traverse this folder this scan. Bump
             `last_seen_at` so we don't keep re-evaluating it. (Happens
             for category-scoped scans that skip other categories.)
          4. Entries' parents are inconsistent → log a warning and
             skip; this is unexpected and worth diagnostics.

        If a fresh INSERT for the new path was made earlier in the
        scan (the scanner saw the renamed folder as "new" and called
        upsert_folder on the new path), we collapse the duplicate:
        repoint any of its entries to the original folder_id, then
        delete the duplicate row. Identity stays with the original UUID.

        Returns a summary dict for diagnostics + the rehearsal
        verification harness.
        """
        out: Dict[str, Any] = {
            "renamed": [],
            "deleted_orphan_folders": 0,
            "duplicates_collapsed": 0,
            "inconsistent": [],
            "self_healed": 0,
        }
        with connect_db(self.db_path) as connection:
            connection.row_factory = sqlite3.Row
            cursor = connection.cursor()

            # Folders the scanner didn't touch this scan are candidates.
            cursor.execute(
                "SELECT id, current_path, derived_tag, rename_history "
                "  FROM library_folders "
                " WHERE last_seen_at < ?",
                (scan_started_at,),
            )
            stale_folders = [dict(r) for r in cursor.fetchall()]

            for folder in stale_folders:
                folder_id = folder["id"]
                old_path = folder["current_path"]

                # Find entries still pointing at this folder.
                cursor.execute(
                    "SELECT realpath FROM library_entries WHERE folder_id = ?",
                    (folder_id,),
                )
                entries = [r["realpath"] for r in cursor.fetchall()]
                if not entries:
                    # Case 1: no direct entries. Could be:
                    #   1a. A truly orphaned folder (nothing under it
                    #       on disk anymore) → drop.
                    #   1b. A "container" folder — its content lives
                    #       in subfolders that have their own
                    #       library_folders rows. Phase 1.7
                    #       category-root folders for shows / music /
                    #       other / games are exactly this shape:
                    #       direct content count is zero, but child
                    #       folders point at them by path prefix.
                    #       MUST NOT delete these or the Tags page
                    #       library browser loses its top-level grouping.
                    cursor.execute(
                        "SELECT 1 FROM library_folders "
                        " WHERE current_path LIKE ? || ? || '%' "
                        " LIMIT 1",
                        (old_path, os.sep),
                    )
                    if cursor.fetchone() is not None:
                        # Case 1b: container — bump last_seen_at so we
                        # stop re-evaluating it.
                        cursor.execute(
                            "UPDATE library_folders "
                            "   SET last_seen_at = ? "
                            " WHERE id = ?",
                            (scan_started_at.strftime("%Y-%m-%d %H:%M:%S"),
                             folder_id),
                        )
                        out["self_healed"] += 1
                        continue
                    # Case 1a: real orphan — drop it.
                    cursor.execute(
                        "DELETE FROM library_folders WHERE id = ?",
                        (folder_id,),
                    )
                    out["deleted_orphan_folders"] += 1
                    continue

                # Compute the new folder path from entries' realpaths.
                # We can't just take os.path.dirname(realpath) because TV
                # show folders typically have Season N subdirectories
                # (entries live at <show>/Season 01/E01.mkv, NOT at
                # <show>/E01.mkv). The right operation is the COMMON
                # path prefix across all entries, then walked up to
                # the same directory depth as the old folder path.
                #
                # For a folder whose entries are flat (no subdirs):
                #   commonpath == the parent dir == old folder path.
                # For a folder with seasons:
                #   commonpath == the show root == old folder path.
                # For a renamed folder:
                #   commonpath shifts to the new show root, same depth.
                # For genuinely inconsistent entries (spanning unrelated
                # libraries):
                #   commonpath bubbles up above the folder's natural
                #   depth — we detect this and skip with a warning.
                if len(entries) == 1:
                    common = os.path.dirname(entries[0])
                else:
                    try:
                        common = os.path.commonpath(entries)
                    except ValueError:
                        # commonpath raises on mixed absolute/relative
                        # or different drive letters (Windows). Synology
                        # is POSIX-only so this should never fire here,
                        # but defensive — degrade to inconsistent.
                        common = ""

                old_depth = old_path.rstrip(os.sep).count(os.sep)
                new_path = common.rstrip(os.sep) if common else ""
                # If commonpath is below the folder's natural depth
                # (e.g. file-level for single entry), walk UP to match
                # the old folder's depth.
                # A path that can't go up (a share's root, "\\\\host\\share\\"
                # on Windows, or "/") stops the walk: dirname() gives it
                # back unchanged, and this loop spun forever with the
                # write transaction open — the Windows server's database
                # was locked for 17 hours (2026-11-30/12-01).
                while new_path and new_path.count(os.sep) > old_depth:
                    up = os.path.dirname(new_path)
                    if up == new_path:
                        new_path = ""
                        break
                    new_path = up

                # If commonpath is ABOVE the folder's natural depth,
                # the entries span unrelated parents — inconsistent.
                if not new_path or new_path.count(os.sep) < old_depth:
                    out["inconsistent"].append({
                        "folder_id": folder_id,
                        "old_path": old_path,
                        "common_path": common,
                        "entry_count": len(entries),
                    })
                    _log.warning(
                        "consolidate_folders: folder %s (path %s) has "
                        "entries whose common prefix %r is shallower than "
                        "the folder's depth — leaving untouched.",
                        folder_id, old_path, common,
                    )
                    continue
                if new_path == old_path:
                    # Case 3: scanner skipped this folder (e.g. category
                    # not in scope this scan). Self-heal last_seen so we
                    # don't keep evaluating.
                    cursor.execute(
                        "UPDATE library_folders SET last_seen_at = CURRENT_TIMESTAMP "
                        "WHERE id = ?",
                        (folder_id,),
                    )
                    out["self_healed"] += 1
                    continue

                # Case 2: folder was renamed. Look for a duplicate row
                # the scanner may have INSERTed at the new path.
                cursor.execute(
                    "SELECT id FROM library_folders "
                    " WHERE current_path = ? AND id != ?",
                    (new_path, folder_id),
                )
                dup = cursor.fetchone()
                if dup:
                    dup_id = dup["id"]
                    # Repoint any entries that landed on the duplicate
                    # back to the original folder UUID.
                    cursor.execute(
                        "UPDATE library_entries SET folder_id = ? "
                        "WHERE folder_id = ?",
                        (folder_id, dup_id),
                    )
                    # Delete the duplicate row.
                    cursor.execute(
                        "DELETE FROM library_folders WHERE id = ?",
                        (dup_id,),
                    )
                    out["duplicates_collapsed"] += 1

                # Push the old path into rename_history.
                history = []
                if folder.get("rename_history"):
                    try:
                        history = json.loads(folder["rename_history"])
                        if not isinstance(history, list):
                            history = []
                    except (ValueError, TypeError):
                        history = []
                history.append(old_path)
                new_derived_tag = os.path.basename(new_path) or folder["derived_tag"]
                cursor.execute(
                    "UPDATE library_folders "
                    "   SET current_path = ?, "
                    "       derived_tag = ?, "
                    "       rename_history = ?, "
                    "       last_seen_at = CURRENT_TIMESTAMP "
                    " WHERE id = ?",
                    (new_path, new_derived_tag, json.dumps(history), folder_id),
                )
                out["renamed"].append({
                    "folder_id": folder_id,
                    "old_path": old_path,
                    "new_path": new_path,
                    "entry_count": len(entries),
                })

            cursor.close()
            connection.commit()
        return out

    def backfill_entry_folder_ids(self) -> Dict[str, Any]:
        """Stamp folder_id on library_entries rows that are missing it.

        Used to migrate the existing library forward to Phase 1's
        identity scaffolding without forcing a full rescan. Without this
        the scanner's incremental fast-path (size+mtime unchanged →
        skip slow indexing) leaves existing rows' `folder_id` at NULL
        forever even though their folder is already in
        `library_folders`.

        For every library_folders row, UPDATE library_entries SET
        folder_id = <folder.id> WHERE folder_id IS NULL AND realpath
        starts with <folder.current_path + os.sep>. The path prefix
        match is anchored on the OS separator so files at deeper
        levels (e.g. catalog/tv/Friends/S03/E14.mkv under
        catalog/tv/Friends/) match the right folder while sibling
        prefix-collision folders don't (Friends_UK/ doesn't get
        stamped with Friends/'s id).

        One UPDATE per folder. Cheap relative to a real scan.
        Idempotent — once an entry has a folder_id, the WHERE clause
        skips it on subsequent calls. Returns counts for diagnostics.
        """
        out = {"folders_processed": 0, "entries_stamped": 0}
        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            # ORDER BY path-length DESC so DEEPER folders are processed
            # FIRST. With Phase 1.7's category-root folders (e.g.
            # /app/media/Movies), a movie file at
            # /app/media/Movies/Title.mkv has no immediate-subfolder
            # derived_tag, so its folder_id gets stamped here. But if
            # we processed the category-root folder before any deeper
            # matches, the WHERE folder_id IS NULL guard would still
            # work correctly — UPDATE only stamps NULL rows. The
            # ordering matters more for the EDGE case where a file
            # could match both a category-root and a deeper folder
            # (e.g. someone adds a Movies/Christmas/ subfolder later);
            # we want the deeper folder to win.
            cursor.execute(
                "SELECT id, current_path FROM library_folders "
                " ORDER BY length(current_path) DESC"
            )
            folders = cursor.fetchall()
            for folder_row in folders:
                folder_id, current_path = folder_row
                # Anchor the prefix match on the path separator so
                # sibling-prefix folders (Friends_UK vs Friends) don't
                # collide. We match BOTH "<path>/<rest>" and "<path>"
                # itself for direct-child files (uncommon under TV
                # category but possible under movies / commercials).
                prefix_with_sep = current_path.rstrip(os.sep) + os.sep
                cursor.execute(
                    "UPDATE library_entries "
                    "   SET folder_id = ? "
                    " WHERE folder_id IS NULL "
                    "   AND (realpath = ? OR realpath LIKE ?)",
                    (folder_id, current_path, prefix_with_sep + "%"),
                )
                out["entries_stamped"] += cursor.rowcount or 0
                out["folders_processed"] += 1
            cursor.close()
            connection.commit()
        return out

    def upsert_show(self, *, tmdb_show_id: Optional[int],
                    display_show_title: str,
                    primary_folder_id: Optional[str],
                    fallback_key: str) -> str:
        """Get-or-create a library_shows row.

        When `tmdb_show_id` is set, the row is anchored on that id
        (UNIQUE column). When NULL, the row is anchored on
        `fallback_key` ("folder:<uuid>") which is also UNIQUE. Either
        way, repeat calls converge on a single row whose id is stable.

        `display_show_title` and `primary_folder_id` are refreshed on
        every call.

        Per locked Q3 in KREVON_GLOBAL_TAGS.md §10: when a show that
        was previously folder-anchored (`fallback_key = "folder:<uuid>"`)
        gains a TMDB id, the caller is responsible for migrating the
        anchor — this method does NOT auto-migrate. The migration is
        handled by `migrate_show_to_tmdb_anchor()` (added at Phase 3
        when TMDB enrichment integrates with this table; for Phase 1
        scaffolding we just keep both forms working).
        """
        with connect_db(self.db_path) as connection:
            connection.row_factory = sqlite3.Row
            cursor = connection.cursor()

            existing_row = None
            if tmdb_show_id is not None:
                cursor.execute(
                    "SELECT * FROM library_shows WHERE tmdb_show_id = ?",
                    (int(tmdb_show_id),),
                )
                existing_row = cursor.fetchone()
            if existing_row is None:
                cursor.execute(
                    "SELECT * FROM library_shows WHERE fallback_key = ?",
                    (fallback_key,),
                )
                existing_row = cursor.fetchone()

            if existing_row is not None:
                show_id = existing_row["id"]
                cursor.execute(
                    "UPDATE library_shows "
                    "   SET tmdb_show_id = ?, "
                    "       display_show_title = ?, "
                    "       primary_folder_id = ?, "
                    "       fallback_key = ?, "
                    "       last_seen_at = CURRENT_TIMESTAMP "
                    " WHERE id = ?",
                    (tmdb_show_id, display_show_title, primary_folder_id,
                     fallback_key, show_id),
                )
            else:
                show_id = str(uuid.uuid4())
                cursor.execute(
                    "INSERT INTO library_shows "
                    "   (id, tmdb_show_id, display_show_title, "
                    "    primary_folder_id, fallback_key, "
                    "    first_seen_at, last_seen_at) "
                    "VALUES (?, ?, ?, ?, ?, "
                    "        CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)",
                    (show_id, tmdb_show_id, display_show_title,
                     primary_folder_id, fallback_key),
                )
            cursor.close()
            connection.commit()
            return show_id

    def list_show_identities(self) -> List[Dict[str, Any]]:
        """All library_shows rows from the Phase 1 identity table.
        Used by diagnostics + rehearsal verification."""
        with connect_db(self.db_path) as connection:
            connection.row_factory = sqlite3.Row
            cursor = connection.cursor()
            cursor.execute(
                "SELECT * FROM library_shows ORDER BY display_show_title"
            )
            rows = cursor.fetchall()
            cursor.close()
            return [dict(r) for r in rows]

    def build_show_identities(self, *,
                              tv_categories: Optional[List[str]] = None) -> Dict[str, Any]:
        """Walk TV-category folders + populate library_shows rows.

        For each library_folders row whose entries include any with
        category in `tv_categories` (default: ["shows"]):

          - If any entry has a `tmdb_show_id`, upsert a TMDB-anchored
            show with `fallback_key = "tmdb:<id>"`.
          - Otherwise, upsert a folder-anchored show with
            `fallback_key = "folder:<folder_uuid>"`.

        `display_show_title` is taken from the first non-NULL
        `show_title` column on entries (the TMDB-enriched show name);
        falls back to the folder's `derived_tag`.

        Returns a summary dict for diagnostics.
        """
        cats = tv_categories or ["shows"]
        out: Dict[str, Any] = {
            "tmdb_anchored": 0,
            "folder_anchored": 0,
            "skipped_no_tv_entries": 0,
        }
        placeholders = ",".join("?" * len(cats))
        with connect_db(self.db_path) as connection:
            connection.row_factory = sqlite3.Row
            cursor = connection.cursor()

            cursor.execute("SELECT * FROM library_folders")
            folders = [dict(r) for r in cursor.fetchall()]

            for folder in folders:
                folder_id = folder["id"]
                cursor.execute(
                    f"SELECT tmdb_show_id, show_title, derived_tag "
                    f"  FROM library_entries "
                    f" WHERE folder_id = ? "
                    f"   AND category IN ({placeholders})",
                    (folder_id, *cats),
                )
                tv_entries = [dict(r) for r in cursor.fetchall()]
                if not tv_entries:
                    out["skipped_no_tv_entries"] += 1
                    continue

                # Pick a TMDB id if any entry has one. Use the most
                # common (mode), to handle the rare split-disk case
                # where one stray entry has the wrong id.
                tmdb_ids = [int(e["tmdb_show_id"]) for e in tv_entries
                            if e.get("tmdb_show_id")]
                tmdb_id: Optional[int] = None
                if tmdb_ids:
                    from collections import Counter
                    tmdb_id = Counter(tmdb_ids).most_common(1)[0][0]

                # Display title: first non-NULL show_title from
                # TMDB-enriched entries; else derived_tag.
                display_title = None
                for e in tv_entries:
                    if e.get("show_title"):
                        display_title = e["show_title"]
                        break
                if not display_title:
                    display_title = folder.get("derived_tag") or "Unknown Show"

                if tmdb_id is not None:
                    fallback_key = f"tmdb:{tmdb_id}"
                    out["tmdb_anchored"] += 1
                else:
                    fallback_key = f"folder:{folder_id}"
                    out["folder_anchored"] += 1

                self.upsert_show(
                    tmdb_show_id=tmdb_id,
                    display_show_title=display_title,
                    primary_folder_id=folder_id,
                    fallback_key=fallback_key,
                )

            cursor.close()
        return out
