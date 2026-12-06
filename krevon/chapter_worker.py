"""Chapter-detection background worker.

Orchestrates enumeration → intrinsic-probe → derivation → persistence
for library entries needing chapter markers. Two entry points:

  * ``run_pass(force=False, trigger='auto')`` — bulk pass over all
    shows + movies. Skips files that already have any chapter row
    unless ``force=True``, in which case ``source='derived'`` rows are
    redone (intrinsic + manual_override are always preserved).

  * ``derive_one(realpath, override_intrinsic=False)`` — single-file
    path for the operator-override button. Returns the new chapter
    record or None on failure.

Both entry points fan results out to the ``chapter_progress``
singleton so the admin UI can show live status.

The "intrinsic probe" step is delegated to ``MediaProcessor.chapter_detect``
(ffprobe -show_chapters). If that finds anything, we store with
``source='intrinsic'`` and skip derivation. If empty, we run the
clean-room ``chapter_detector.detect_chapters`` pass.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import threading
import time
from typing import Dict, List, Optional

from krevon import chapter_detector, chapter_progress
from krevon.db_util import connect_db
from krevon.fluid_statements import FluidStatements
from krevon.media_processor import MediaProcessor
from krevon.station_manager import StationManager

_log = logging.getLogger("CHAPTER_WORKER")

# Categories we run derivation on. Bumps/commercials are too short to
# need internal break points; music/games aren't video shows.
TARGET_CATEGORIES = ("shows", "movies")


def _ensure_schema() -> None:
    """Make sure the fluid DB has the expected schema (incl. the
    ``chapter_points.source`` column added 2026-05-05). Constructing
    a FluidBuilder runs FluidStatements.init_db, which is idempotent.

    Without this guard, the very first request to /library/chapters/stats
    on a freshly-started container can hit the table before anything
    else has had a chance to trigger the migration. Cheap to call at
    every entry point."""
    try:
        from krevon.fluid_builder import FluidBuilder  # local import to avoid cycle
        FluidBuilder()
    except Exception as e:  # noqa: BLE001
        _log.warning("FluidBuilder schema-init failed: %s", e)


# ---------------------------------------------------------------------------
# Bulk pass
# ---------------------------------------------------------------------------


def run_pass(
    force: bool = False,
    trigger: str = "auto",
    categories: Optional[List[str]] = None,
    only_added_since: Optional[str] = None,
    _state_already_started: bool = False,
    stop_at: Optional[float] = None,
) -> Dict[str, int]:
    """Enumerate target files and derive chapters for those needing it.

    Returns a summary dict on completion. Idempotent: re-running with
    ``force=False`` is a no-op once every file has a row.

    ``categories`` (default: ['shows', 'movies']): scope detection to
    these library categories only. Operator can pick from the admin
    button. Anything outside TARGET_CATEGORIES is silently dropped to
    keep bumps/commercials/music/games out regardless of caller intent.

    ``only_added_since`` (ISO timestamp): when set, restrict to files
    whose ``library_entries.created_at >= only_added_since``. Used by
    the post-scan auto-trigger so steady-state ticks process just the
    new files instead of grinding the whole unscanned backlog every
    hour. Manual / admin-button passes leave this None to catch up
    across the entire library.

    ``stop_at`` (epoch seconds): stop between files once this time has
    passed — the end of the night window when chapter detection is set
    to run overnight only (krevon/overnight.py). The files left over are
    picked up the next night.
    """
    _ensure_schema()
    candidates = _enumerate_candidates(
        force=force,
        categories=categories,
        only_added_since=only_added_since,
    )
    progress = chapter_progress.get()

    if _state_already_started:
        # run_pass_async already called start_pass with total_files=0
        # to close the race window; just update the count now that we
        # know it.
        progress.set_total_files(len(candidates))
    else:
        started = progress.start_pass(total_files=len(candidates), trigger=trigger)
        if not started:
            _log.info("Chapter pass already running; skipping")
            return {"skipped": True, "reason": "already_running"}

    summary = {"processed": 0, "intrinsic": 0, "derived": 0, "empty": 0, "errors": 0}

    cancelled = False
    try:
        for path, duration in candidates:
            # Operator clicked Cancel — exit cleanly between files. We
            # don't interrupt mid-ffmpeg; the longest one file can stall
            # us is whatever the current detector pass takes (typically
            # seconds). Files already processed keep their results.
            if progress.is_cancel_requested():
                cancelled = True
                _log.info("Chapter pass cancelled by operator after %d files", summary["processed"])
                break
            if stop_at is not None and time.time() >= stop_at:
                summary["paused"] = True
                _log.info("Chapter pass stopped at the end of the night "
                          "window after %d files; the rest waits for the "
                          "next night", summary["processed"])
                break
            progress.file_started(path)
            try:
                result = _process_one(path, duration, force=force)
                summary["processed"] += 1
                if result == "intrinsic":
                    summary["intrinsic"] += 1
                    progress.file_finished(path, found=True)
                elif result == "derived":
                    summary["derived"] += 1
                    progress.file_finished(path, found=True)
                else:  # 'empty' or 'skipped'
                    summary["empty"] += 1
                    progress.file_finished(path, found=False)
            except Exception as e:  # noqa: BLE001
                summary["errors"] += 1
                _log.exception("Chapter detection failed for %s: %s", path, e)
                progress.file_errored(path, repr(e))
        if cancelled:
            summary["cancelled"] = True
        progress.finish_pass(summary=summary)
    except Exception as e:  # noqa: BLE001
        _log.exception("Chapter pass crashed: %s", e)
        progress.finish_pass(summary=summary, error=repr(e))
        raise

    return summary


def run_pass_async(
    force: bool = False,
    trigger: str = "auto",
    categories: Optional[List[str]] = None,
    only_added_since: Optional[str] = None,
    stop_at: Optional[float] = None,
) -> bool:
    """Fire-and-forget thread wrapper around ``run_pass``.

    Returns True if a thread was launched, False if a pass was already
    running (the caller can poll status to decide what to do next).
    """
    # Atomically flip progress state to "running" BEFORE spawning the
    # worker thread. Without this there's a race window between the
    # POST handler returning 200 OK and the thread getting scheduled
    # + enumerating candidates + calling start_pass — during which a
    # client polling /chapters/detect/status sees state="idle" and
    # (correctly!) concludes "no pass running, must be done already".
    # That made the UI's first Detect Chapters click look like a no-op
    # because the polling loop terminated before the thread even
    # started doing real work. start_pass returns False if already
    # running; treat that as the same "already running" failure mode
    # the original snapshot+check covered.
    progress = chapter_progress.get()
    if not progress.start_pass(total_files=0, trigger=trigger):
        return False

    t = threading.Thread(
        target=run_pass,
        kwargs={
            "force": force,
            "trigger": trigger,
            "categories": categories,
            "only_added_since": only_added_since,
            "_state_already_started": True,
            "stop_at": stop_at,
        },
        name="chapter-derive-{}".format(trigger),
        daemon=True,
    )
    t.start()
    return True


# ---------------------------------------------------------------------------
# Single-file path (for the override button + post-scan auto-trigger)
# ---------------------------------------------------------------------------


def derive_one(
    realpath: str, *, override_intrinsic: bool = False,
) -> Optional[Dict]:
    """Run intrinsic-probe → derive on a single file.

    If ``override_intrinsic=True`` and intrinsic chapters exist, force
    a derived pass and store with ``source='manual_override'`` so future
    bulk re-detect runs leave it alone.
    """
    _ensure_schema()
    duration = _lookup_duration(realpath)
    if duration is None:
        _log.warning("derive_one: no cached duration in library_entries or "
                     "file_meta for %s; skipping", realpath)
        return None

    if override_intrinsic:
        # Skip intrinsic probe entirely; force derivation, mark as override
        return _derive_and_store(realpath, duration, source="manual_override")

    # Normal flow: prefer intrinsic
    intrinsic = _try_intrinsic(realpath, duration)
    if intrinsic:
        _store(realpath, intrinsic, source="intrinsic")
        return _read_record(realpath)

    derived = _derive_and_store(realpath, duration, source="derived")
    return derived


def reset_to_intrinsic(realpath: str) -> Optional[Dict]:
    """Re-probe intrinsic chapters and overwrite whatever's cached.

    For the "Reset to Intrinsic" button in the edit modal — restores
    the row to ``source='intrinsic'`` if the file actually has them,
    or empty intrinsic record (= "we know there are none baked in") if
    the file has none.
    """
    _ensure_schema()
    duration = _lookup_duration(realpath)
    if duration is None:
        return None
    intrinsic = _try_intrinsic(realpath, duration) or []
    _store(realpath, intrinsic, source="intrinsic")
    return _read_record(realpath)


# ---------------------------------------------------------------------------
# Internals
# ---------------------------------------------------------------------------


def _process_one(path: str, duration: float, *, force: bool) -> str:
    """One file's worth of work for the bulk pass.

    Returns one of: 'intrinsic', 'derived', 'empty', 'skipped'.
    """
    # Stale row whose media was removed (conversion remnant, deleted
    # recording) — skip cleanly. Otherwise the intrinsic ffprobe would log a
    # WARNING and we'd store an empty row for a file that isn't there.
    if not os.path.exists(path):
        return "skipped"
    existing = _read_record(path)
    if existing is not None and not force:
        # Already has a row — skip on a non-force pass
        return "skipped"
    if existing is not None and force:
        # Force pass: only redo derived rows. Intrinsic + override
        # are sacred (operator-trusted).
        if existing["source"] in ("intrinsic", "manual_override"):
            return "skipped"

    # First, intrinsic probe (cheap — ffprobe is fast)
    intrinsic = _try_intrinsic(path, duration)
    if intrinsic:
        _store(path, intrinsic, source="intrinsic")
        return "intrinsic"

    # No intrinsic — derive
    result = _derive_and_store(path, duration, source="derived")
    if result and result["points"]:
        return "derived"
    return "empty"


def _try_intrinsic(path: str, duration: float) -> Optional[List[Dict]]:
    """Use the existing ffprobe-backed intrinsic detector. Returns the
    chapter list (possibly empty if file has none) or None on hard
    error."""
    try:
        result = MediaProcessor.chapter_detect(path, duration)
    except Exception as e:  # noqa: BLE001
        _log.warning("Intrinsic chapter probe failed on %s: %s", path, e)
        return None
    # MediaProcessor.chapter_detect returns None for "skipped / no
    # chapters" — treat that as "intrinsic absent, fall through to derive"
    if result is None:
        return None
    return result if result else None


def _derive_and_store(path: str, duration: float, *, source: str) -> Optional[Dict]:
    """Run the cleanroom detector and persist whatever it returned."""
    try:
        derived = chapter_detector.detect_chapters(path, duration)
    except Exception as e:  # noqa: BLE001
        _log.exception("Derivation failed on %s: %s", path, e)
        return None

    # detect_chapters may return None (hard error) or [] (ran cleanly,
    # no usable break points). Persist [] so we don't keep re-trying.
    points = derived if derived is not None else []
    _store(path, points, source=source)
    return _read_record(path)


def _store(path: str, points: List[Dict], *, source: str) -> None:
    db_path = StationManager().server_conf["db_path"]
    conn = connect_db(db_path)
    try:
        FluidStatements.add_chapter_points(conn, path, points, source=source)
    finally:
        conn.close()


def _read_record(path: str) -> Optional[Dict]:
    db_path = StationManager().server_conf["db_path"]
    conn = connect_db(db_path)
    try:
        return FluidStatements.get_chapter_record(conn, path)
    finally:
        conn.close()


def _lookup_duration(realpath: str) -> Optional[float]:
    """Pull cached duration. Try ``library_entries`` first (the universal
    scan populates this for every video on disk) and fall back to
    ``file_meta`` (the older FluidBuilder cache). On test masters
    without the legacy fluid scan, ``file_meta`` is empty — but
    ``library_entries`` is always populated when a row appears in the
    detection candidate list, so this is the source of truth.

    Returns None if neither table has a row (caller skips the file)."""
    db_path = StationManager().server_conf["db_path"]
    conn = connect_db(db_path)
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT duration FROM library_entries WHERE realpath=?",
            (realpath,),
        )
        row = cur.fetchone()
        if row and row[0]:
            cur.close()
            return float(row[0])
        cur.execute("SELECT duration FROM file_meta WHERE path=?", (realpath,))
        row = cur.fetchone()
        cur.close()
        if row and row[0]:
            return float(row[0])
    finally:
        conn.close()
    return None


def _enumerate_candidates(
    *,
    force: bool,
    categories: Optional[List[str]] = None,
    only_added_since: Optional[str] = None,
) -> List[tuple]:
    """List ``(realpath, duration)`` tuples needing chapter detection.

    Targets shows + movies categories by default. Joins library_entries
    against chapter_points to find files lacking any chapter row.

    On ``force=True`` we additionally include rows whose existing chapter
    record has ``source='derived'`` (intrinsic + manual_override are
    preserved).

    ``categories`` (default: TARGET_CATEGORIES): if set, narrows the
    category filter further. Anything outside TARGET_CATEGORIES is
    silently dropped (defense against operator passing 'bumps' etc).

    ``only_added_since``: ISO timestamp; when set, restricts to rows
    where ``library_entries.created_at >= ?``. Lets the auto-trigger
    process just-added files without churning the whole backlog.
    """
    # Narrow categories to the subset we actually support, in operator-
    # provided order if any. Drops anything not in TARGET_CATEGORIES.
    if categories:
        cats_used = tuple(c for c in categories if c in TARGET_CATEGORIES)
    else:
        cats_used = TARGET_CATEGORIES
    if not cats_used:
        return []

    cats_placeholders = ",".join("?" * len(cats_used))
    where_extras = []
    params = list(cats_used)

    if force:
        where_extras.append("(cp.path IS NULL OR cp.source = 'derived')")
    else:
        where_extras.append("cp.path IS NULL")

    if only_added_since:
        where_extras.append("le.created_at >= ?")
        params.append(only_added_since)

    sql = """
        SELECT le.realpath, le.duration
          FROM library_entries le
          LEFT JOIN chapter_points cp ON cp.path = le.realpath
         WHERE le.category IN ({cats})
           AND {extras}
    """.format(
        cats=cats_placeholders,
        extras=" AND ".join(where_extras),
    )

    db_path = StationManager().server_conf["db_path"]
    conn = connect_db(db_path)
    try:
        cur = conn.cursor()
        cur.execute(sql, params)
        rows = [(r[0], float(r[1]) if r[1] else 0.0) for r in cur.fetchall()]
        cur.close()
    finally:
        conn.close()
    # Drop rows where the file has vanished from disk between scan and now
    return [(p, d) for (p, d) in rows if p and os.path.exists(p) and d > 0]


# ---------------------------------------------------------------------------
# Stats helper for the admin card
# ---------------------------------------------------------------------------


def stats() -> Dict[str, int]:
    _ensure_schema()
    return _stats_inner()


def _stats_inner() -> Dict[str, int]:
    """Counts for the library admin chapter card.

    Returns:
      total_targets: shows + movies in library_entries
      intrinsic / derived / manual_override / empty: matching chapter_points rows
      unscanned: total_targets - sum of source bucket counts (i.e.
        files we haven't detected yet)
    """
    db_path = StationManager().server_conf["db_path"]
    conn = connect_db(db_path)
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT COUNT(*) FROM library_entries WHERE category IN ({})".format(
                ",".join("?" * len(TARGET_CATEGORIES))
            ),
            TARGET_CATEGORIES,
        )
        total_targets = int(cur.fetchone()[0])

        # Per-source counts limited to target categories. Joining
        # ensures we don't count chapter rows for non-target files
        # (e.g. random video bumps) toward the library admin stats.
        cur.execute(
            """
            SELECT cp.source, cp.points, COUNT(*)
              FROM chapter_points cp
              JOIN library_entries le ON le.realpath = cp.path
             WHERE le.category IN ({cats})
             GROUP BY cp.source, (CASE WHEN cp.points IN ('[]', '{{}}', '') THEN 1 ELSE 0 END)
            """.format(cats=",".join("?" * len(TARGET_CATEGORIES))),
            TARGET_CATEGORIES,
        )
        by_source = {"intrinsic": 0, "derived": 0, "manual_override": 0, "empty": 0}
        # We can't easily group_by "empty?" + source via SQLite without
        # JSON extension, so we hand-classify in Python instead. Re-query
        # with a simpler grouping.
        cur.execute(
            """
            SELECT cp.source, cp.points
              FROM chapter_points cp
              JOIN library_entries le ON le.realpath = cp.path
             WHERE le.category IN ({cats})
            """.format(cats=",".join("?" * len(TARGET_CATEGORIES))),
            TARGET_CATEGORIES,
        )
        import json as _json
        for src, pts in cur.fetchall():
            try:
                parsed = _json.loads(pts) if pts else []
            except (TypeError, ValueError):
                parsed = []
            if not parsed:
                by_source["empty"] += 1
            else:
                key = src or "intrinsic"
                by_source[key] = by_source.get(key, 0) + 1
        cur.close()
    finally:
        conn.close()

    scanned = sum(by_source.values())
    return {
        "total_targets": total_targets,
        "intrinsic": by_source.get("intrinsic", 0),
        "derived": by_source.get("derived", 0),
        "manual_override": by_source.get("manual_override", 0),
        "empty": by_source.get("empty", 0),
        "unscanned": max(0, total_targets - scanned),
    }
