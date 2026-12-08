"""Transcode swap-in — atomically replace a library file with its
re-encoded sibling.

Called by ``transcode_worker`` when a job has ``swap_after_done=1``.
Performs all the bookkeeping the library scanner's rename-reconcile
path already does for plain renames, but synchronously (we KNOW the
mapping; no need to detect it from size/mtime heuristics).

Atomic in spirit: every DB UPDATE runs in a single transaction; the
filesystem move (original → quarantine, converted → canonical name)
happens AFTER the DB commit, never before. A crash between the two
leaves the DB pointing at a path that exists (the not-yet-moved
converted file) and the original still in place — operator can re-run
the swap or manually clean up.

Currently-airing protection
---------------------------
Refuses to swap if any liquid_block whose plan_json references the
source path has ``start_time <= now() < end_time`` on any station.
Operator sees the rejection in the job's ``error`` field with a
clear "currently airing on Station X" message and can retry once
playback moves past the live block.

Quarantine
----------
The original file moves to
``<media_root>/.transcode_quarantine/YYYY-MM-DD/<basename>``.
No hard-delete in Phase 1 — a separate sweep handler (TBD) prunes
quarantined files older than N days.
"""

from __future__ import annotations

import datetime
import logging
import os
import shutil
import sqlite3
from typing import Any, Dict, List, Optional

from krevon.db_util import connect_db
from krevon.station_manager import StationManager

_log = logging.getLogger("Krevon.transcode_swap")


class SwapError(Exception):
    """Base for swap failures. Subclasses describe what went wrong."""


class SwapCurrentlyAiring(SwapError):
    pass


class SwapSourceNotInLibrary(SwapError):
    pass


class SwapTargetMissing(SwapError):
    pass


class SwapTargetConflict(SwapError):
    """Renaming the converted file to its canonical name would
    collide with an existing file."""


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def swap_in_transcoded(
    *,
    source_realpath: str,
    converted_realpath: str,
    timing_kept: bool = False,
    keep_original: bool = False,
) -> Dict[str, Any]:
    """Atomic swap. ``timing_kept``: the new file has the old one's
    timestamps (a copy into a new container, no re-encode), so chapter
    and break points, segments and the judge's ledger follow the file
    instead of being re-derived.

    ``keep_original`` (a short clip, 2026-12-07): swapped even while a
    block on the air plays it; the original stays at its place for a day
    (krevon/transcode_kept.py) instead of going to the quarantine now, so
    a TV playing it, or holding an older copy of the schedule, still
    finds it.

    Order of operations (revised 2026-05-14 evening after a
    correctness review flagged the post-commit FS-move window as
    non-atomic):

    1. Validate inputs (both files exist).
    2. Compute the "clean" final filename (strip ``.converted`` token).
    3. Pre-flight: refuse if the source is currently airing.
    4. BEGIN IMMEDIATE.
    5. Re-check currently-airing INSIDE the transaction (TOCTOU
       defense — a block could have started airing in the window
       between the pre-flight check and now).
    6. DB updates (library_entries, station_rotation, etc., plan_json).
    7. Rename converted → final via ``os.rename`` (atomic on same FS).
       If this fails, rollback DB.
    8. COMMIT. From here forward, the DB points at a real file on
       disk — the most important invariant.
    9. Move the original to quarantine. Failure here is non-fatal:
       DB is correct, new file is in place, original just sits as an
       orphan that the operator can clean up manually.

    Raises a SwapError subclass on failure; caller (transcode_worker)
    persists the message into the job's error field.
    """
    if not os.path.isfile(source_realpath):
        raise SwapSourceNotInLibrary(f"source not on disk: {source_realpath}")
    if not os.path.isfile(converted_realpath):
        raise SwapTargetMissing(f"converted not on disk: {converted_realpath}")

    final_realpath = _compute_final_realpath(source_realpath, converted_realpath)
    if final_realpath != converted_realpath and os.path.exists(final_realpath):
        raise SwapTargetConflict(
            f"final destination already exists, refusing to overwrite: {final_realpath}"
        )

    db_path = StationManager().server_conf.get("db_path")
    media_root = _detect_media_root(source_realpath)

    # Compute the relative-to-media-root form ("media/TV Shows/..."
    # — what `library_entries.path` and `plan_json["path"]` use).
    source_path_rel = _relative_to_media_root(source_realpath, media_root)
    final_path_rel = _relative_to_media_root(final_realpath, media_root)

    # ----- Pre-flight currently-airing guard --------------------------
    # Cheap check before we take the write lock. The authoritative
    # check happens INSIDE the transaction below — this just gives a
    # faster error message in the common case.
    airing = None if keep_original else _find_currently_airing(
        db_path, source_realpath, source_path_rel)
    if airing:
        raise SwapCurrentlyAiring(
            f"file is currently airing on station '{airing}' — retry after the block ends"
        )

    # ----- DB updates + FS rename in a single transaction --------------
    summary: Dict[str, Any] = {
        "library_entries_id": None,
        "old_realpath": source_realpath,
        "new_realpath": final_realpath,
        "old_path": source_path_rel,
        "new_path": final_path_rel,
        "tables_updated": {},
    }
    fs_renamed = False
    with connect_db(db_path) as conn:
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        try:
            # TOCTOU defense: re-check airing INSIDE the transaction
            # so we see committed state at the moment we acquired the
            # write lock. If a block went live between the pre-flight
            # and here, abort.
            airing_now = None if keep_original else _find_currently_airing_with_cursor(
                cur, source_realpath, source_path_rel,
            )
            if airing_now:
                raise SwapCurrentlyAiring(
                    f"file went live on station '{airing_now}' between pre-flight and "
                    "transaction — retry after the block ends"
                )

            dbid = _lookup_library_id(cur, source_realpath)
            if dbid is None:
                raise SwapSourceNotInLibrary(
                    f"no library_entries row for: {source_realpath}"
                )
            summary["library_entries_id"] = dbid

            # New file's size/mtime differ from old. Refresh those so the
            # next scan doesn't accidentally treat this as a "renamed
            # back to a missing file" candidate.
            try:
                st = os.stat(final_realpath if final_realpath == converted_realpath else converted_realpath)
                new_size, new_mtime = int(st.st_size), float(st.st_mtime)
            except OSError:
                new_size, new_mtime = None, None

            n = _update_library_entries(
                cur, dbid, final_realpath, final_path_rel, new_size, new_mtime,
            )
            summary["tables_updated"]["library_entries"] = n

            # Timestamp-derived records go first, while still keyed on
            # the old path; everything else then follows the file.
            n = _delete_metadata_keyed_by_path(cur, source_realpath, source_path_rel,
                                               timing_kept=timing_kept)
            summary["tables_updated"].update(n)

            from krevon.library_io import migrate_path_keyed_rows
            n = migrate_path_keyed_rows(
                cur, source_realpath, final_realpath,
                source_path_rel, final_path_rel,
            )
            summary["tables_updated"].update(n)

            n = _rewrite_plan_json(cur, source_path_rel, final_path_rel,
                                   source_realpath, final_realpath)
            summary["tables_updated"]["liquid_blocks_plan_json"] = n

            # FS rename BEFORE commit. ``os.rename`` is atomic on the
            # same filesystem (which is always true here — final and
            # converted share the source file's directory). If it
            # fails, we rollback the DB and the caller sees a clean
            # error. If it succeeds and the commit then fails (rare
            # but possible — disk full / IO error mid-COMMIT), we
            # attempt to rollback the FS rename below.
            if final_realpath != converted_realpath:
                os.rename(converted_realpath, final_realpath)
                fs_renamed = True
                summary["renamed_converted_to_final"] = True

            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            # Best-effort FS rollback: if we got past the rename but
            # before commit, restore the converted file's location so
            # the caller can retry cleanly.
            if fs_renamed:
                try:
                    os.rename(final_realpath, converted_realpath)
                except OSError as e:
                    _log.error(
                        "swap rollback could NOT restore %s → %s after commit failure: %s",
                        final_realpath, converted_realpath, e,
                    )
            raise

    # ----- Quarantine move (post-commit, recoverable) ------------------
    # DB now points at final_realpath, which contains the new file.
    # Moving the original to quarantine is best-effort — if it fails,
    # the swap is still correct on disk + in DB; the original just sits
    # as an orphan at source_realpath until the operator cleans it up.
    quarantine_dest = _quarantine_path(source_realpath, media_root)
    if keep_original:
        from krevon import transcode_kept
        summary["original_kept_until"] = transcode_kept.keep(source_realpath, quarantine_dest)
        _log.info("swap done: dbid=%s %s -> %s (original kept until %s)",
                  dbid, source_realpath, final_realpath, summary["original_kept_until"])
        return summary
    try:
        os.makedirs(os.path.dirname(quarantine_dest), exist_ok=True)
        shutil.move(source_realpath, quarantine_dest)
        summary["quarantined_to"] = quarantine_dest
    except (OSError, shutil.Error) as e:
        _log.warning(
            "swap quarantine move failed (DB + new file are correct; "
            "original left at %s as orphan): %s",
            source_realpath, e,
        )
        summary["quarantine_error"] = str(e)

    _log.info(
        "swap done: dbid=%s %s -> %s (quarantine=%s)",
        dbid, source_realpath, final_realpath,
        summary.get("quarantined_to", "FAILED"),
    )
    return summary


# ---------------------------------------------------------------------------
# Internals
# ---------------------------------------------------------------------------


def _detect_media_root(any_path: str) -> str:
    """The folder holding the file's .transcode_quarantine (``/app/media``
    in the Docker image; see media_path.media_folder_of)."""
    from krevon.media_path import media_folder_of
    return media_folder_of(any_path)


def _relative_to_media_root(realpath: str, media_root: str) -> str:
    """library_entries.path is stored as 'media/TV Shows/...' (note: no
    leading slash, "/" on every OS). plan_json's entry.path uses the same
    form. `media_root` is kept for the callers; the form comes from
    library_roots (media_path.to_library_path)."""
    from krevon.media_path import to_library_path
    return to_library_path(realpath)


def _compute_final_realpath(source_realpath: str, converted_realpath: str) -> str:
    """Strip the ``.converted`` token from the converted file's basename
    so the new canonical file is ``Foo.mkv`` not ``Foo.converted.mkv``."""
    d = os.path.dirname(converted_realpath)
    base = os.path.basename(converted_realpath)
    # Pattern: foo.converted.mkv → foo.mkv
    if ".converted." in base:
        first, _, ext = base.rpartition(".")
        # first = "foo.converted"; strip the trailing ".converted"
        if first.endswith(".converted"):
            first = first[: -len(".converted")]
        return os.path.join(d, f"{first}.{ext}")
    return converted_realpath


def _quarantine_path(source_realpath: str, media_root: str) -> str:
    today = datetime.date.today().isoformat()
    return os.path.join(
        media_root, ".transcode_quarantine", today, os.path.basename(source_realpath),
    )


def _schedule_now() -> str:
    """Now as liquid_blocks write their times ("2026-12-07 23:00:00", local,
    a space before the time). The times are compared as text: with
    isoformat()'s "T" every block of the day sorted as begun and not yet
    ended, so a file anywhere in today's schedule counted as on the air
    all day (2026-12-07)."""
    return datetime.datetime.now().isoformat(sep=" ")


def _find_currently_airing(db_path: str, source_realpath: str,
                           source_path_rel: str) -> Optional[str]:
    """Return the station name if a liquid_block whose plan_json
    contains either form of the source path is live now, else None.
    Pre-flight check used before the transaction; the authoritative
    check is ``_find_currently_airing_with_cursor`` called inside the
    BEGIN IMMEDIATE."""
    with connect_db(db_path) as conn:
        return _find_currently_airing_with_cursor(
            conn.cursor(), source_realpath, source_path_rel,
        )


def _find_currently_airing_with_cursor(
    cur, source_realpath: str, source_path_rel: str,
) -> Optional[str]:
    """Same check as ``_find_currently_airing`` but on the caller's
    existing cursor — used to re-check airing AFTER the BEGIN IMMEDIATE
    write lock is acquired, defending against TOCTOU races where a
    block becomes live between the pre-flight check and the swap."""
    # liquid_blocks.start_time/end_time are stored as NAIVE LOCAL
    # datetimes (see liquid_io). Comparing against utcnow() offset the
    # guard by the host's UTC offset (e.g. -4h on America/New_York), so
    # a block airing NOW looked "already past" and the swap could rename/
    # quarantine the source MID-BROADCAST. Use local now() to match the
    # schedule's basis. Fixed 2026-06-02, review #8.
    now_iso = _schedule_now()
    # Two LIKE prefilters (one for realpath, one for relative path) —
    # plan_json stores the relative form in practice but be defensive
    # about both.
    cur.execute(
        "SELECT station FROM liquid_blocks "
        "WHERE start_time <= ? AND end_time > ? "
        "  AND (plan_json LIKE ? OR plan_json LIKE ?) "
        "LIMIT 1",
        (now_iso, now_iso, f"%{source_realpath}%", f"%{source_path_rel}%"),
    )
    row = cur.fetchone()
    return row[0] if row else None


def on_the_air_until(source_realpath: str, db_path: Optional[str] = None):
    """(station, end) when a block airing now plays this file, else None.
    ``end`` is the latest end among such blocks, local ISO time as the
    blocks keep it: the moment a swap is allowed."""
    db_path = db_path or StationManager().server_conf["db_path"]
    media_root = _detect_media_root(source_realpath)
    rel = _relative_to_media_root(source_realpath, media_root)
    now_iso = _schedule_now()
    with connect_db(db_path) as conn:
        row = conn.execute(
            "SELECT station, MAX(end_time) FROM liquid_blocks "
            "WHERE start_time <= ? AND end_time > ? AND (plan_json LIKE ? OR plan_json LIKE ?)",
            (now_iso, now_iso, f"%{source_realpath}%", f"%{rel}%")).fetchone()
    return (row[0], row[1]) if row and row[1] else None


def _lookup_library_id(cur, source_realpath: str) -> Optional[int]:
    cur.execute(
        "SELECT id FROM library_entries WHERE realpath = ? LIMIT 1",
        (source_realpath,),
    )
    row = cur.fetchone()
    return row["id"] if row else None


def _update_library_entries(
    cur,
    dbid: int,
    new_realpath: str,
    new_path: str,
    new_size: Optional[int],
    new_mtime: Optional[float],
) -> int:
    """UPDATE library_entries: realpath, path, refreshed size/mtime,
    updated_at + last_seen_at bumped. Same dbid → all FK references
    (sequence_state, tag_assignments, etc.) are preserved transparently."""
    cur.execute(
        """UPDATE library_entries
           SET realpath = ?,
               path     = ?,
               file_size = COALESCE(?, file_size),
               mtime     = COALESCE(?, mtime),
               partial_hash = NULL,
               last_seen_at = CURRENT_TIMESTAMP,
               updated_at   = CURRENT_TIMESTAMP
           WHERE id = ?""",
        (new_realpath, new_path, new_size, new_mtime, dbid),
    )
    return cur.rowcount


def _delete_metadata_keyed_by_path(
    cur, old_realpath: str, old_path_rel: str, timing_kept: bool = False,
) -> Dict[str, int]:
    """Timestamp-derived per-file records, keyed by ``path``.
    DELETE so they're re-derived against the new encode — break-point
    timestamps can shift slightly from re-encode and we don't want
    stale data feeding into newly-generated schedules. Existing
    plan_json structures are unaffected (those are pre-baked strings)."""
    out: Dict[str, int] = {}

    def safe_delete(table: str, column: str) -> None:
        try:
            cur.execute(
                f"DELETE FROM {table} WHERE {column} = ? OR {column} = ?",
                (old_realpath, old_path_rel),
            )
            out[f"{table}.{column}"] = cur.rowcount
        except sqlite3.OperationalError as e:
            if "no such table" in str(e) or "no such column" in str(e):
                return
            raise

    safe_delete("file_meta",      "path")   # size and the like: re-read
    if timing_kept:
        return out
    safe_delete("chapter_points", "path")
    safe_delete("break_points",   "path")
    # Segment bounds are timestamps too, and the judge's ledger must
    # reopen so it rules on the re-derived chapter boundaries. Its
    # verdicts, transcripts and history are kept — they follow the
    # file (same audio, same content).
    safe_delete("media_segments",      "path")
    safe_delete("media_segments_scan", "path")
    safe_delete("break_judge_ledger",  "path")
    return out


def _rewrite_plan_json(
    cur,
    source_path_rel: str,
    final_path_rel: str,
    source_realpath: str,
    final_realpath: str,
) -> int:
    """Rewrite ``liquid_blocks.plan_json`` entries that reference the
    swapped file. Operates on the caller's existing cursor (inside the
    BEGIN IMMEDIATE transaction) so we avoid a second connection that
    would silently block on the swap's own write lock — the failure
    mode that leaked a stale path on the first end-to-end swap test.
    Mirrors the JSON-aware logic in
    ``library_post_scan.rebuild_plans_for_relinked_paths`` but stays
    in-transaction.
    """
    import json

    # Map both the relative form ("media/...") and the absolute form
    # ("/app/media/...") since either could in principle appear in a
    # plan_json (in practice it's the relative form, but be defensive).
    rename_map: Dict[str, str] = {}
    if source_path_rel and final_path_rel:
        rename_map[source_path_rel] = final_path_rel
    if source_realpath and final_realpath and source_realpath not in rename_map:
        rename_map[source_realpath] = final_realpath
    if not rename_map:
        return 0

    candidate_ids: set = set()
    for old in rename_map.keys():
        cur.execute(
            "SELECT id FROM liquid_blocks WHERE plan_json LIKE ?",
            (f"%{old}%",),
        )
        for (bid,) in cur.fetchall():
            candidate_ids.add(bid)
    if not candidate_ids:
        return 0

    rewritten = 0
    for bid in sorted(candidate_ids):
        cur.execute("SELECT plan_json FROM liquid_blocks WHERE id = ?", (bid,))
        row = cur.fetchone()
        if not row or not row[0]:
            continue
        try:
            plan = json.loads(row[0])
        except (ValueError, TypeError):
            continue
        if not isinstance(plan, list):
            continue
        n = 0
        for entry in plan:
            if not isinstance(entry, dict):
                continue
            p = entry.get("path")
            if isinstance(p, str) and p in rename_map:
                entry["path"] = rename_map[p]
                n += 1
        if n:
            cur.execute(
                "UPDATE liquid_blocks SET plan_json = ? WHERE id = ?",
                (json.dumps(plan), bid),
            )
            rewritten += 1
    return rewritten
