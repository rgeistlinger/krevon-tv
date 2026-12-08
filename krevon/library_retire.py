"""Taking a file out of the library, or swapping in a better copy,
without leaving the schedule pointing at nothing.

2026-09-30 showed what goes wrong when files move by hand: the
Nutcracker move left tomorrow's Toon TV block playing a missing path,
and a cross-folder renumber left 13 Clarissa/Punky rows whose relative
path named a file that didn't exist. Every removal and replacement goes
through here (docs/Krevon-Library-Import-Kickoff.md, decisions 6–8):

  * replace(old, new): the library ROW stays — uuid, play history,
    sequence places, rotation — and points at the new file. The old
    copy goes to media/.Trash. Upcoming blocks are rewritten to the new
    path. The next scan re-reads the file and resets what was derived
    from the old bytes (transcript, breaks, verdicts).
  * retire(path, dest): the file leaves (to .Trash, or back to
    incoming on an undo), its row and per-file records go, it leaves
    its sequences, and upcoming blocks that played it are re-picked
    right away by the same orphan-block repair every scan runs when a
    file disappears from disk (library_post_scan.repair_orphan_blocks)
    — not a schedule regen, which stays the operator's call.

Neither touches a file that is on air right now (Airing is raised; the
caller retries later). Every operation returns an undo record.
"""
from __future__ import annotations

import datetime
import errno
import json
import logging
import os
import shutil
import sqlite3
from typing import Any, Dict, List, Optional, Tuple

_log = logging.getLogger("Krevon.library_retire")

TRASH = ".Trash"
# Timed text belongs to one encode; a different copy of the episode
# gets its own (the subtitle agent fetches and validates it).
SUBTITLE_EXTS = (".srt", ".ass", ".ssa", ".sub", ".idx", ".vtt", ".sup")


class Airing(Exception):
    """The file is on air right now."""


class Conflict(Exception):
    """The destination already exists."""


def _db_path() -> str:
    from krevon.library_io import LibraryIO
    return LibraryIO().db_path


def media_root(path: str) -> str:
    """The folder holding this file's .Trash (/app/media in the Docker
    image; on the Mac and Windows servers the media folder, or the
    library folder when it is elsewhere)."""
    from krevon.media_path import media_folder_of
    return media_folder_of(path)


def relpath(realpath: str) -> str:
    """library_entries.path form ("media/TV Shows/...")."""
    from krevon.media_path import to_library_path
    return to_library_path(realpath)


def trash_path(realpath: str) -> str:
    """media/.Trash/<same relative path>, never overwriting."""
    root = media_root(realpath)
    rel = os.path.relpath(realpath, root)
    dest = os.path.join(root, TRASH, rel)
    stem, ext = os.path.splitext(dest)
    n = 2
    while os.path.exists(dest):
        dest = f"{stem} ({n}){ext}"
        n += 1
    return dest


def sidecars(realpath: str) -> List[str]:
    from krevon.episode_rename import _sidecars
    return _sidecars(realpath)


def _sidecar_dest(sidecar: str, old_video: str, new_video: str) -> str:
    """"Old Name.en.srt" → "<new stem>.en.srt" next to new_video."""
    old_stem = os.path.splitext(os.path.basename(old_video))[0]
    tail = os.path.basename(sidecar)[len(old_stem):]
    return os.path.join(os.path.dirname(new_video),
                        os.path.splitext(os.path.basename(new_video))[0]
                        + tail)


def move(src: str, dst: str) -> None:
    """Move a file, never over an existing one; creates the destination
    folder. A rename when both sides share a drive, else a copy then a
    delete (incoming on one drive, the library on another or a share)."""
    if os.path.exists(dst):
        raise Conflict(f"already exists: {dst}")
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    _relocate(src, dst)


def _cross_device(e: OSError) -> bool:
    # Windows reports a move between drives as ERROR_NOT_SAME_DEVICE.
    return e.errno == errno.EXDEV or getattr(e, "winerror", None) == 17


def _relocate(src: str, dst: str) -> None:
    """os.rename, falling back to copy-then-delete across drives. The
    copy lands under a temporary name first, so a half-copied file never
    shows up under the real name, and nothing existing is overwritten."""
    try:
        os.rename(src, dst)
        return
    except OSError as e:
        if not _cross_device(e):
            raise
    tmp = os.path.join(os.path.dirname(dst),
                       f".{os.path.basename(dst)}.moving-{os.getpid()}")
    try:
        shutil.copy2(src, tmp)
        if os.path.exists(dst):
            raise Conflict(f"already exists: {dst}")
        os.rename(tmp, dst)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise
    try:
        os.remove(src)
    except OSError:
        # The original can't go: take the copy back so the file is in
        # exactly one place, and report the failure.
        try:
            os.remove(dst)
        except OSError:
            pass
        raise


def move_with_sidecars(src: str, dst: str, *, only=None
                       ) -> List[Tuple[str, str]]:
    """Move a video and its same-stem sidecars (filtered by `only`).
    Returns the (from, to) moves made, video first."""
    done: List[Tuple[str, str]] = []
    cars = [c for c in sidecars(src) if only is None or only(c)]
    move(src, dst)
    done.append((src, dst))
    for c in cars:
        d = _sidecar_dest(c, src, dst)
        if os.path.exists(d):
            continue
        try:
            move(c, d)
            done.append((c, d))
        except OSError as e:
            _log.info("sidecar %s not moved: %s", c, e)
    return done


def prune_empty_dirs(path: str) -> None:
    """Remove `path` and its parents while they're empty — only inside
    media/.Trash, never .Trash itself. Never in media/incoming: a folder
    there can be empty for a moment between two files of an upload that
    is still running (2026-10-01 — filing the first Psych files
    removed the folder and the rest of the upload queue failed);
    incoming.sync tidies folders that stay empty for a day."""
    root = media_root(path)
    stops = {os.path.join(root, TRASH)}
    d = path
    while any(d.startswith(s + os.sep) for s in stops):
        try:
            os.rmdir(d)
        except OSError:
            return
        d = os.path.dirname(d)


def undo_moves(moves: List[Tuple[str, str]]) -> List[str]:
    """Reverse (from, to) moves, last first. Returns problems."""
    problems = []
    for src, dst in reversed(moves):
        try:
            if os.path.exists(src):
                problems.append(f"{src} exists again — left {dst}")
                continue
            os.makedirs(os.path.dirname(src), exist_ok=True)
            _relocate(dst, src)
            prune_empty_dirs(os.path.dirname(dst))
        except (OSError, Conflict) as e:
            problems.append(f"{dst} → {src}: {e}")
    return problems


def _is_subtitle(p: str) -> bool:
    return p.lower().endswith(SUBTITLE_EXTS)


def airing_station(cur, realpath: str) -> Optional[str]:
    from krevon.transcode_swap import _find_currently_airing_with_cursor
    return _find_currently_airing_with_cursor(cur, realpath,
                                              relpath(realpath))


def upcoming_blocks(cur, realpath: str) -> List[Dict[str, Any]]:
    """Blocks not yet finished whose plan plays this file. Now is written
    as the schedule writes its times (a space, not isoformat's "T": compared
    as text, the "T" counted every block of the day as not yet finished)."""
    from krevon.transcode_swap import _schedule_now
    now = _schedule_now()
    rel = relpath(realpath)
    out = []
    for station, start, plan in cur.execute(
            "SELECT station, start_time, plan_json FROM liquid_blocks "
            "WHERE end_time > ? AND (plan_json LIKE ? OR plan_json LIKE ?)",
            (now, f"%{realpath}%", f"%{rel}%")):
        try:
            entries = json.loads(plan or "[]")
        except ValueError:
            continue
        if any(isinstance(e, dict) and e.get("path") in (rel, realpath)
               for e in entries if isinstance(entries, list)):
            out.append({"station": station, "start": start})
    return out


# ---------------------------------------------------------------------
# Sequences
# ---------------------------------------------------------------------

def add_to_sequences(conn, show_tag: str, realpath: str) -> int:
    """Put a new episode into every whole-show sequence of its show, in
    broadcast order, each keeping its next-up episode. Sequences over
    part of a show (start/end not 0..1) get it at their next rebuild."""
    from krevon.episode_renumber import resort_sequence_ids
    ids = []
    for sid, start, end in conn.execute(
            "SELECT id, start_perc, end_perc FROM named_sequence "
            "WHERE tag_path = ?", (show_tag,)):
        if (start or 0) > 0 or (end if end is not None else 1) < 1:
            continue
        if conn.execute("SELECT 1 FROM sequence_entries WHERE "
                        "named_sequence_id = ? AND fpath = ?",
                        (sid, realpath)).fetchone():
            continue
        n = conn.execute("SELECT COUNT(*) FROM sequence_entries WHERE "
                         "named_sequence_id = ?", (sid,)).fetchone()[0]
        conn.execute("INSERT INTO sequence_entries (fpath, sequence_index, "
                     "named_sequence_id) VALUES (?,?,?)", (realpath, n, sid))
        ids.append(sid)
    return resort_sequence_ids(conn, ids) if ids else 0


def remove_from_sequences(conn, realpath: str) -> int:
    """Take a file out of every sequence; each keeps its next-up
    episode (the one after, when the removed file was next up)."""
    n = 0
    for (sid,) in conn.execute(
            "SELECT DISTINCT named_sequence_id FROM sequence_entries "
            "WHERE fpath = ?", (realpath,)).fetchall():
        entries = [r[0] for r in conn.execute(
            "SELECT fpath FROM sequence_entries WHERE named_sequence_id = ? "
            "ORDER BY sequence_index", (sid,))]
        row = conn.execute("SELECT current_index FROM named_sequence "
                           "WHERE id = ?", (sid,)).fetchone()
        cur = row[0] if row else 0
        idx = entries.index(realpath)
        kept = [e for e in entries if e != realpath]
        if idx < cur:
            cur -= 1
        if kept:
            cur = cur % len(kept) if cur >= len(kept) else cur
        else:
            cur = 0
        conn.execute("DELETE FROM sequence_entries WHERE "
                     "named_sequence_id = ?", (sid,))
        for i, fp in enumerate(kept):
            conn.execute("INSERT INTO sequence_entries (fpath, "
                         "sequence_index, named_sequence_id) VALUES (?,?,?)",
                         (fp, i, sid))
        if row:
            conn.execute("UPDATE named_sequence SET current_index = ? "
                         "WHERE id = ?", (cur, sid))
        n += 1
    return n


def forget_paths(cur, realpaths) -> int:
    """Everything keyed to files that have left the library: their
    sequence places (each sequence keeps its next-up episode) and their
    per-file records (transcripts index, pins, segments, verdicts…).
    Used by retire() and by the scan when files vanish from disk.
    Returns how many sequence entries were removed."""
    from krevon.library_io import _REALPATH_KEYED, _RELPATH_KEYED
    seqs = 0
    for rp in realpaths:
        seqs += remove_from_sequences(cur, rp)
        for table, col in _REALPATH_KEYED:
            if (table, col) in (("sequence_entries", "fpath"),
                                ("named_sequence",
                                 "cancellation_protected_realpath"),
                                ("path_tmdb_overrides", "path_prefix")):
                continue
            try:
                cur.execute(f"DELETE FROM {table} WHERE {col} = ?", (rp,))
            except sqlite3.OperationalError:
                pass
        rel = relpath(rp)
        for table, col in _RELPATH_KEYED:
            try:
                cur.execute(f"DELETE FROM {table} WHERE {col} = ?", (rel,))
            except sqlite3.OperationalError:
                pass
    return seqs


# ---------------------------------------------------------------------
# Replace
# ---------------------------------------------------------------------

def replace(old_realpath: str, new_file: str, final_realpath: str
            ) -> Dict[str, Any]:
    """Swap `new_file` in for the library file `old_realpath`, landing it
    at `final_realpath` (usually the old name with the new extension).
    Returns the undo record."""
    from krevon.db_util import connect_db
    from krevon.library_io import migrate_path_keyed_rows
    from krevon.transcode_swap import (_delete_metadata_keyed_by_path,
                                       _rewrite_plan_json)
    if not os.path.isfile(old_realpath):
        raise FileNotFoundError(old_realpath)
    if not os.path.isfile(new_file):
        raise FileNotFoundError(new_file)
    if final_realpath != old_realpath and os.path.exists(final_realpath):
        raise Conflict(f"already exists: {final_realpath}")
    old_rel, final_rel = relpath(old_realpath), relpath(final_realpath)
    trash_old = trash_path(old_realpath)
    moves: List[Tuple[str, str]] = []
    undo: Dict[str, Any] = {"kind": "replace", "old": old_realpath,
                            "final": final_realpath, "new_from": new_file,
                            "trash_old": trash_old}
    conn = connect_db(_db_path())
    conn.row_factory = sqlite3.Row
    try:
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        try:
            st = airing_station(cur, old_realpath)
            if st:
                raise Airing(f"on air on {st} right now")
            row = cur.execute("SELECT id, file_size, mtime FROM "
                              "library_entries WHERE realpath = ?",
                              (old_realpath,)).fetchone()
            if not row:
                raise FileNotFoundError(f"not in the library: {old_realpath}")
            undo["row_id"] = row["id"]
            undo["old_size"], undo["old_mtime"] = row["file_size"], row["mtime"]
            # Old copy and its timed text out; its .nfo / artwork stay
            # for the new copy (they describe the episode, not the
            # encode).
            moves += move_with_sidecars(old_realpath, trash_old,
                                        only=_is_subtitle)
            leftover = sidecars(old_realpath)
            moves += move_with_sidecars(new_file, final_realpath)
            if final_realpath != old_realpath:
                for c in leftover:
                    d = _sidecar_dest(c, old_realpath, final_realpath)
                    if not os.path.exists(d):
                        move(c, d)
                        moves.append((c, d))
            # size -1: the next scan sees a changed file, re-reads it
            # and resets derived data (library_scanner, settle guard).
            # last_seen_at: a scan already past the old name mustn't
            # prune the row it can no longer find (review 2026-10-01).
            cur.execute("UPDATE library_entries SET realpath = ?, path = ?, "
                        "file_size = -1, partial_hash = NULL, updated_at = "
                        "CURRENT_TIMESTAMP, last_seen_at = CURRENT_TIMESTAMP "
                        "WHERE id = ?",
                        (final_realpath, final_rel, row["id"]))
            _delete_metadata_keyed_by_path(cur, old_realpath, old_rel)
            # The generated subtitle went to .Trash with the old copy; a
            # subtitle that came with the upload is a real one — never
            # "Krevon's own" (its recheck would have deleted it).
            try:
                cur.execute("DELETE FROM transcript_subtitles WHERE path IN "
                            "(?, ?)", (old_realpath, final_realpath))
            except sqlite3.OperationalError:
                pass
            if final_realpath != old_realpath:
                migrate_path_keyed_rows(cur, old_realpath, final_realpath,
                                        old_rel, final_rel)
                undo["plans"] = _rewrite_plan_json(
                    cur, old_rel, final_rel, old_realpath, final_realpath)
            conn.commit()
        except Exception:
            conn.rollback()
            problems = undo_moves(moves)
            if problems:
                _log.error("replace rollback left files behind: %s", problems)
            raise
    finally:
        conn.close()
    undo["moves"] = moves
    _log.info("replaced %s with %s (old copy → %s)", old_realpath,
              final_realpath, trash_old)
    # Same name (mkv→mkv) = a path the subtitle fetcher already marked
    # done: without this the new copy stays bare for ever.
    try:
        from krevon import subtitle_fetch_agent
        subtitle_fetch_agent.request_retry([final_realpath])
    except Exception as e:  # noqa: BLE001
        _log.info("replace: subtitle refetch request failed: %s", e)
    return undo


def undo_replace(undo: Dict[str, Any]) -> Dict[str, Any]:
    from krevon.db_util import connect_db
    from krevon.library_io import migrate_path_keyed_rows
    from krevon.transcode_swap import _rewrite_plan_json
    old, final = undo["old"], undo["final"]
    conn = connect_db(_db_path())
    conn.row_factory = sqlite3.Row
    try:
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        st = airing_station(cur, final)
        if st:
            conn.rollback()
            raise Airing(f"on air on {st} right now")
        problems = undo_moves([tuple(m) for m in undo.get("moves") or []])
        if problems:
            conn.rollback()
            raise RuntimeError("; ".join(problems))
        cur.execute("UPDATE library_entries SET realpath = ?, path = ?, "
                    "file_size = -1, partial_hash = NULL, last_seen_at = "
                    "CURRENT_TIMESTAMP WHERE id = ?",
                    (old, relpath(old), undo["row_id"]))
        if final != old:
            migrate_path_keyed_rows(cur, final, old, relpath(final),
                                    relpath(old))
            _rewrite_plan_json(cur, relpath(final), relpath(old), final, old)
        conn.commit()
    finally:
        conn.close()
    return {"restored": old}


# ---------------------------------------------------------------------
# Retire
# ---------------------------------------------------------------------

def _retired_table(conn) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS library_retired ("
        "  id INTEGER PRIMARY KEY, realpath TEXT, category TEXT,"
        "  show_tag TEXT, title TEXT, dest TEXT, moves_json TEXT,"
        "  reason TEXT, retired_by TEXT, retired_at REAL, restored_at REAL,"
        "  records_json TEXT)")
    cols = {r[1] for r in conn.execute("PRAGMA table_info(library_retired)")}
    if "records_json" not in cols:
        conn.execute("ALTER TABLE library_retired ADD COLUMN records_json TEXT")


# Records a restore brings back with the file (wide review 2026-10-01,
# L8): its library row (id, play history, curated titles) and every
# per-file record — pins, segments, verdicts, chapters, transcripts,
# tags. Sequence places are rebuilt by add_to_sequences; the rest are
# schedule bookkeeping that has moved on.
_NOT_KEPT = {("sequence_entries", "fpath"),
             ("named_sequence", "cancellation_protected_realpath"),
             ("path_tmdb_overrides", "path_prefix"),
             ("liquid_blocks_shadow", "feature_realpath")}


def _snapshot_records(cur, realpath: str) -> Dict[str, list]:
    from krevon.library_io import _REALPATH_KEYED, _RELPATH_KEYED
    out: Dict[str, list] = {}
    keys = ([("library_entries", "realpath", realpath)]
            + [(t, c, realpath) for t, c in _REALPATH_KEYED
               if (t, c) not in _NOT_KEPT]
            + [(t, c, relpath(realpath)) for t, c in _RELPATH_KEYED])
    for table, col, value in keys:
        try:
            rows = cur.execute(f"SELECT * FROM {table} WHERE {col} = ?",
                               (value,)).fetchall()
        except sqlite3.OperationalError:
            continue
        if rows:
            out[table] = [dict(r) for r in rows]
    return out


def _encode_records(records: Dict[str, list]) -> str:
    import base64

    def enc(v):
        if isinstance(v, (bytes, bytearray, memoryview)):
            return {"__b64__": base64.b64encode(bytes(v)).decode()}
        return v
    return json.dumps({t: [{k: enc(v) for k, v in r.items()} for r in rows]
                       for t, rows in records.items()}, default=str)


def _decode_records(text: Optional[str]) -> Dict[str, list]:
    import base64
    try:
        records = json.loads(text or "{}")
    except (TypeError, ValueError):
        return {}

    def dec(v):
        if isinstance(v, dict) and set(v) == {"__b64__"}:
            return base64.b64decode(v["__b64__"])
        return v
    return {t: [{k: dec(v) for k, v in r.items()} for r in rows]
            for t, rows in records.items()}


def _restore_records(conn, records: Dict[str, list]) -> int:
    """Put snapshot rows back. A row whose integer id has been taken
    since goes in under a new id; one a unique key says is already
    there (the scan, an earlier attempt) is left as it is."""
    n = 0
    for table, rows in records.items():
        try:
            info = conn.execute(f"PRAGMA table_info({table})").fetchall()
        except sqlite3.OperationalError:
            continue
        cols = {r[1] for r in info}
        int_pk = {r[1] for r in info
                  if r[5] == 1 and (r[2] or "").upper() == "INTEGER"}

        def insert(row):
            names = list(row)
            return conn.execute(
                f"INSERT OR IGNORE INTO {table} ({', '.join(names)}) "
                f"VALUES ({', '.join('?' * len(names))})",
                [row[k] for k in names]).rowcount
        for row in rows:
            row = {k: v for k, v in row.items() if k in cols}
            done = insert(row)
            if not done and int_pk & set(row):
                taken = conn.execute(
                    f"SELECT 1 FROM {table} WHERE "
                    + " AND ".join(f"{k} = ?" for k in int_pk),
                    [row[k] for k in int_pk]).fetchone()
                if taken:
                    done = insert({k: v for k, v in row.items()
                                   if k not in int_pk})
            n += done
    return n


def retire(realpath: str, *, dest: Optional[str] = None,
           reason: str = "", repair_blocks: bool = True,
           record_by: Optional[str] = None) -> Dict[str, Any]:
    """Take a file out of the library: to .Trash (or `dest`), with its
    sidecars; its row and per-file records go; it leaves its sequences.
    Upcoming blocks that play it are returned for the operator."""
    from krevon.db_util import connect_db
    dest = dest or trash_path(realpath)
    rel = relpath(realpath)
    conn = connect_db(_db_path())
    conn.row_factory = sqlite3.Row
    moves: List[Tuple[str, str]] = []
    try:
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        try:
            st = airing_station(cur, realpath)
            if st:
                raise Airing(f"on air on {st} right now")
            blocks = upcoming_blocks(cur, realpath)
            info = cur.execute(
                "SELECT category, derived_tag, COALESCE(episode_title, "
                "title) FROM library_entries WHERE realpath = ?",
                (realpath,)).fetchone()
            records = (_snapshot_records(cur, realpath)
                       if record_by is not None else {})
            cur.execute("DELETE FROM library_entries WHERE realpath = ?",
                        (realpath,))
            rows = cur.rowcount
            seqs = forget_paths(cur, [realpath])
            moves = move_with_sidecars(realpath, dest)
            retired_id = None
            if record_by is not None:
                _retired_table(cur)
                cur.execute(
                    "INSERT INTO library_retired (realpath, category, "
                    "show_tag, title, dest, moves_json, reason, retired_by, "
                    "retired_at, records_json) VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (realpath, info[0] if info else None,
                     info[1] if info else None, info[2] if info else None,
                     dest, json.dumps(moves), reason, record_by,
                     __import__("time").time(),
                     _encode_records(records)))
                retired_id = cur.lastrowid
            conn.commit()
        except Exception:
            conn.rollback()
            undo_moves(moves)
            raise
    finally:
        conn.close()
    repaired = None
    if blocks and repair_blocks:
        try:
            from krevon.library_post_scan import repair_orphan_blocks
            rep = repair_orphan_blocks()
            repaired = {k: rep.get(k) for k in ("orphans", "repicked",
                                                 "off_air_fallbacks")}
        except Exception as e:  # noqa: BLE001
            _log.info("orphan block repair after retiring %s failed: %s",
                      realpath, e)
    _log.info("retired %s → %s (%s; %d row, %d sequence(s), %d upcoming "
              "block(s), repair %s)", realpath, dest, reason or "no reason",
              rows, seqs, len(blocks), repaired)
    return {"kind": "retire", "from": realpath, "to": dest, "moves": moves,
            "sequences": seqs, "upcoming_blocks": blocks,
            "blocks_repaired": repaired, "retired_id": retired_id}


def _show_uses(conn, show_tag: str) -> Dict[str, Any]:
    """Programming that names `show_tag`: Lineup/Studio rules and station
    configs. Removing the show leaves those slots to their fallback."""
    rules = []
    try:
        for r in conn.execute(
                "SELECT station_name, day_of_week, start_time, label, enabled "
                "FROM station_slot_overrides WHERE source_type = 'show' AND "
                "source_ref = ? ORDER BY station_name, day_of_week, start_time",
                (show_tag,)):
            rules.append({"station": r[0], "day": r[1], "time": r[2],
                          "label": r[3], "enabled": bool(r[4])})
    except sqlite3.OperationalError:
        pass
    stations = []
    try:
        from krevon.station_manager import StationManager
        for st in StationManager().stations:
            if show_tag in json.dumps(st):
                stations.append(st.get("network_name"))
    except Exception:  # noqa: BLE001 — informational only
        pass
    return {"rules": rules, "stations": sorted(s for s in stations if s)}


def show_files(conn, show_tag: str) -> List[Tuple[str, int]]:
    """(realpath, size) of every library file of the show."""
    out = []
    for (rp,) in conn.execute(
            "SELECT realpath FROM library_entries WHERE derived_tag = ? "
            "AND category = 'shows' ORDER BY realpath", (show_tag,)):
        try:
            out.append((rp, os.path.getsize(rp)))
        except OSError:
            out.append((rp, 0))
    return out


def _shows_top(d: str) -> str:
    """The TV Shows library folder holding folder `d`: library_roots'
    'shows' (wherever the owner keeps it), else <media>/TV Shows."""
    try:
        from krevon.media_path import _under
        from krevon.station_manager import StationManager
        top = ((StationManager().server_conf or {}).get("library_roots")
               or {}).get("shows")
        if isinstance(top, str) and top and _under(d, top) is not None:
            return os.path.normpath(top)
    except Exception:  # noqa: BLE001
        pass
    return os.path.join(media_root(d), "TV Shows")


def _up_to_show_root(dirs) -> set:
    """Each folder and its parents up to (and including) the show's own
    folder — the first level under the media root's TV Shows."""
    out = set()
    for d in dirs:
        top = _shows_top(d)
        rel = os.path.relpath(d, top)
        if rel.startswith("..") or rel == ".":
            continue
        parts = rel.split(os.sep)
        for k in range(1, len(parts) + 1):
            out.add(os.path.join(top, *parts[:k]))
    return out


def retire_show(show_tag: str, *, reason: str = "", record_by: str,
                dry_run: bool = False) -> Dict[str, Any]:
    """Take a whole show out of the library: every episode to .Trash the
    way retire() does one (sidecars with it, rows and per-file records
    kept in library_retired so each can be restored, out of sequences),
    schedules repaired once at the end, emptied folders removed. A file
    on the air right now is skipped and reported. dry_run: what it would
    do — files, size, what's airing, and the programming that names the
    show (rules / station configs, which fall back once it's gone).
    The Vampire Diaries, 2026-10-04: 22 files by hand before this."""
    from krevon.db_util import connect_db
    conn = connect_db(_db_path())
    try:
        files = show_files(conn, show_tag)
        uses = _show_uses(conn, show_tag)
        cur = conn.cursor()
        airing = [rp for rp, _ in files if airing_station(cur, rp)]
        upcoming = sum(len(upcoming_blocks(cur, rp)) for rp, _ in files)
    finally:
        conn.close()
    out: Dict[str, Any] = {
        "show_tag": show_tag, "files": len(files),
        "bytes": sum(b for _, b in files), "airing": airing,
        "upcoming_blocks": upcoming, **uses}
    if dry_run or not files:
        return out
    retired, skipped, dirs = [], [], set()
    for rp, _ in files:
        try:
            r = retire(rp, reason=reason or "show removed",
                       repair_blocks=False, record_by=record_by)
            retired.append(r["retired_id"])
            dirs.add(os.path.dirname(rp))
        except (Airing, Conflict, FileNotFoundError) as e:
            skipped.append({"realpath": rp, "why": str(e)})
    repaired = None
    if upcoming:
        try:
            from krevon.library_post_scan import repair_orphan_blocks
            rep = repair_orphan_blocks()
            repaired = {k: rep.get(k) for k in ("orphans", "repicked",
                                                 "off_air_fallbacks")}
        except Exception as e:  # noqa: BLE001
            _log.info("orphan block repair after removing %s failed: %s",
                      show_tag, e)
    # Folders left empty — season folders, then the show folder. os.rmdir
    # only removes an EMPTY folder: anything still in one (an upload, an
    # extra the library doesn't list) keeps it.
    gone = []
    for d in sorted(_up_to_show_root(dirs), key=len, reverse=True):
        try:
            os.rmdir(d)
            gone.append(d)
        except OSError:
            pass
    _log.info("removed show %s: %d file(s) to .Trash, %d skipped, repair %s",
              show_tag, len(retired), len(skipped), repaired)
    out.update(retired=len(retired), retired_ids=retired, skipped=skipped,
               blocks_repaired=repaired, folders_removed=len(gone))
    return out


def restore(retired_id: int) -> Dict[str, Any]:
    """Put a retired file back and bring it into the library again with
    the records it left with — its row (same id while that's free: play
    history, curated titles), pins, segments, verdicts, chapters,
    transcripts and tags. Rejoins its show's sequences. (Older removals
    have no records saved: those come back as a new row, a Krevon .nfo
    bringing curated titles back.)"""
    from krevon.db_util import connect_db
    conn = connect_db(_db_path())
    conn.row_factory = sqlite3.Row
    try:
        _retired_table(conn)
        r = conn.execute("SELECT * FROM library_retired WHERE id = ?",
                         (retired_id,)).fetchone()
        if not r:
            raise FileNotFoundError("no such removal")
        if r["restored_at"]:
            raise Conflict("already restored")
        problems = undo_moves([tuple(m) for m in json.loads(
            r["moves_json"] or "[]")])
        if problems:
            raise RuntimeError("; ".join(problems))
        records = _decode_records(r["records_json"])
        restored_rows = _restore_records(conn, records) if records else 0
        conn.execute("UPDATE library_retired SET restored_at = ? WHERE id = ?",
                     (__import__("time").time(), retired_id))
        conn.commit()
        rec = dict(r)
    finally:
        conn.close()
    from krevon.library_scanner import LibraryScanner
    cat = rec.get("category") or "shows"
    summary = LibraryScanner().scan(categories=[cat],
                                    progress_trigger="restore")
    if cat == "shows":
        try:
            from krevon.library_agent import LibraryRescanAgent
            LibraryRescanAgent._enrich_tv_after_scan(summary)
        except Exception as e:  # noqa: BLE001
            _log.info("enrich after restoring %s failed: %s",
                      rec["realpath"], e)
        if rec.get("show_tag"):
            conn = connect_db(_db_path())
            try:
                add_to_sequences(conn, rec["show_tag"], rec["realpath"])
                conn.commit()
            finally:
                conn.close()
    _log.info("restored %s from %s (%d record(s) back)", rec["realpath"],
              rec["dest"], restored_rows)
    return {"restored": rec["realpath"], "records": restored_rows}
