"""SQLite backup / restore for Krevon.

This module is the single source of truth for everything that reads,
writes, lists, prunes, or restores ``runtime/krevon_fluid.db`` snapshots.
Callers are the ``/system/backups`` API router and the
``krevon_player.py`` startup path (which consumes the restore marker).

Storage layout
--------------
Backups live in ``runtime/backups/`` and are named::

    krevon_fluid_<YYYYMMDD_HHMMSS>[_<label>].db

where:

- ``<YYYYMMDD_HHMMSS>`` is the UTC-naive local time the backup was taken
- ``<label>`` is optional. When supplied by the user it is sanitized to
  ``[A-Za-z0-9_-]`` so it round-trips safely through a filename. Auto
  snapshots use reserved labels like ``preRebuild``.

Each backup also has a tiny sidecar metadata file at
``<backup>.json`` that stores:

- the creation timestamp in ISO 8601
- the label as the user typed it (pre-sanitization)
- whether the backup is pinned (excluded from auto-prune)
- whether the backup was created automatically vs manually
- a build-id string for the Krevon code that took it, for forensics

The sidecar exists because filesystem mtimes are unreliable across
moves / syncs and we want a stable record of pin state.

Backup safety
-------------
Backups are taken via SQLite's Online Backup API
(``sqlite3.Connection.backup``) against a fresh read-only connection
to the live DB. This is the only safe way to snapshot an open
database and is explicitly designed to work while other processes
hold write locks.

What is NOT backed up
---------------------
The backup subsystem snapshots the SQLite database file and nothing
else. In particular it does NOT back up:

- ``runtime/secrets.json`` (per-install secrets, e.g. TMDB API key)
- ``confs/*.json`` (station configs - these live in git)
- ``runtime/player_state.json`` (trivial, last channel index)
- media files on disk

The secrets file in particular is intentionally excluded so that a
restore never regresses or leaks credentials. Secrets follow the
install, not the data.

Restore safety
--------------
The restore path NEVER swaps the live DB file in-process. Any
restore request writes a marker file at ``runtime/pending_restore.json``
and signals the player to exit. When ``krevon_player.py`` next starts
up, BEFORE it opens any DB connection, it calls
``apply_pending_restore()`` here, which:

1. Moves the current DB aside to a timestamped
   ``krevon_fluid.db.prerestore_<ts>`` file (rollback-of-the-rollback).
2. Copies the requested backup into place as the new live DB.
3. Deletes any stale ``-wal`` / ``-shm`` sidecars that belong to the
   old DB file.
4. Deletes the marker file.
5. Logs what happened.

That means a restore is guaranteed to apply at a moment when zero
Krevon processes hold a handle to the DB file, which is the only way
to do it safely.
"""

from __future__ import annotations

import datetime as _dt
import json
import logging
import os
import re
import shutil
import sqlite3
from dataclasses import dataclass
from typing import List, Optional

_log = logging.getLogger("Krevon.backup")

# -----------------------------------------------------------------------
# Filesystem layout
# -----------------------------------------------------------------------

DEFAULT_DB_PATH = "runtime/krevon_fluid.db"
DEFAULT_BACKUP_DIR = "runtime/backups"
PENDING_RESTORE_PATH = "runtime/pending_restore.json"

_FILENAME_PREFIX = "krevon_fluid_"
_FILENAME_EXT = ".db"
_TIMESTAMP_FORMAT = "%Y%m%d_%H%M%S"

# Default retention: keep this many most recent unpinned backups.
# Pinned backups are excluded — those are user-marked snapshots a
# fleet operator wants kept indefinitely (e.g. "before the big
# schedule-rebuild experiment"). Only auto-created daily +
# pre-op-snapshot backups age out.
DEFAULT_RETENTION_COUNT = 5

# -----------------------------------------------------------------------
# Data model
# -----------------------------------------------------------------------


@dataclass
class BackupEntry:
    """In-memory representation of a single backup file + sidecar."""

    filename: str             # just the basename, e.g. krevon-fluid_20260405_123456.db
    path: str                 # full path on disk
    timestamp: str            # ISO 8601, UTC-naive local time
    size_bytes: int
    label: Optional[str]      # user-supplied label, pre-sanitization
    pinned: bool
    is_auto: bool
    build: Optional[str]      # code build id at the time of the snapshot

    def to_dict(self) -> dict:
        return {
            "filename": self.filename,
            "timestamp": self.timestamp,
            "size_bytes": self.size_bytes,
            "label": self.label,
            "pinned": self.pinned,
            "is_auto": self.is_auto,
            "build": self.build,
        }


# -----------------------------------------------------------------------
# Label sanitization and filename parsing
# -----------------------------------------------------------------------

_LABEL_SANITIZE_RE = re.compile(r"[^A-Za-z0-9_-]+")


def _sanitize_label(label: Optional[str]) -> Optional[str]:
    """Normalize a user-supplied label into a filename-safe token.

    Returns None for empty / all-special input so we can tell
    "no label" apart from "empty label" at the call site.
    """
    if not label:
        return None
    cleaned = _LABEL_SANITIZE_RE.sub("", label).strip("_-")
    cleaned = cleaned[:40]  # hard cap so filenames stay reasonable
    return cleaned or None


def _build_filename(ts: _dt.datetime, label: Optional[str]) -> str:
    base = _FILENAME_PREFIX + ts.strftime(_TIMESTAMP_FORMAT)
    safe = _sanitize_label(label)
    if safe:
        base = f"{base}_{safe}"
    return base + _FILENAME_EXT


def _sidecar_path(backup_path: str) -> str:
    return backup_path + ".json"


# -----------------------------------------------------------------------
# Public API
# -----------------------------------------------------------------------


def ensure_backup_dir(backup_dir: str = DEFAULT_BACKUP_DIR) -> None:
    os.makedirs(backup_dir, exist_ok=True)


def create_backup(
    label: Optional[str] = None,
    *,
    pinned: bool = False,
    is_auto: bool = False,
    db_path: str = DEFAULT_DB_PATH,
    backup_dir: str = DEFAULT_BACKUP_DIR,
    retention_count: int = DEFAULT_RETENTION_COUNT,
) -> BackupEntry:
    """Snapshot the live DB via SQLite's Online Backup API.

    Returns the BackupEntry for the new file. Runs an auto-prune
    afterwards so on-disk backup count stays bounded. Raises
    FileNotFoundError if the live DB does not exist yet.
    """
    if not os.path.exists(db_path):
        raise FileNotFoundError(f"Live database not found at {db_path}")

    ensure_backup_dir(backup_dir)

    # Collision-safe timestamp: if two backups are requested in the same
    # second (rare but possible on auto + manual overlap) we append a
    # counter to the filename so neither clobbers the other.
    now = _dt.datetime.now()
    attempt = 0
    while True:
        base_name = _build_filename(now, label)
        if attempt:
            stem, ext = os.path.splitext(base_name)
            base_name = f"{stem}_{attempt}{ext}"
        dest_path = os.path.join(backup_dir, base_name)
        if not os.path.exists(dest_path):
            break
        attempt += 1

    _log.info("Creating backup at %s (label=%r, pinned=%s, auto=%s)",
              dest_path, label, pinned, is_auto)

    # Open the source DB read-only via a URI filename. Read-only
    # prevents any chance of accidentally writing to it during the
    # backup (SQLite's backup copy is read-only on the source side
    # anyway, but a read-only handle makes it impossible to
    # misconfigure).
    src_uri = f"file:{db_path}?mode=ro"
    src_conn = sqlite3.connect(src_uri, uri=True)
    try:
        dst_conn = sqlite3.connect(dest_path)
        try:
            src_conn.backup(dst_conn)
            # A copy keeps the live database's WAL mode, and then even a
            # read-only open (the check below, a restore) leaves -wal and
            # -shm files beside it, which nothing removed: 748 of them on
            # the household server (2026-12-05). A backup is one file.
            dst_conn.execute("PRAGMA journal_mode=DELETE")
        finally:
            dst_conn.close()
    except Exception:
        # A copy that died part-way (disk full, I/O error) leaves an
        # empty or partial file that the Backups page then lists as
        # restorable — and, having no sidecar, counts as the newest
        # MANUAL backup, so retention prunes real ones in its favour
        # (review 2026-10-03).
        try:
            os.remove(dest_path)
        except OSError:
            pass
        raise
    finally:
        src_conn.close()

    # Verify the snapshot BEFORE declaring success — a backup that
    # doesn't pass integrity_check is worse than no backup (it sits
    # there looking restorable until the day it's needed). Cheap
    # relative to the copy itself. (2026-06-10 review: no backup was
    # ever verified.)
    try:
        chk_conn = sqlite3.connect(
            f"file:{dest_path}?mode=ro", uri=True)
        try:
            row = chk_conn.execute(
                "PRAGMA integrity_check(1)").fetchone()
        finally:
            chk_conn.close()
        if not row or row[0] != "ok":
            try:
                os.remove(dest_path)
            except OSError:
                pass
            raise RuntimeError(
                f"backup failed integrity_check ({row[0] if row else 'no result'}) "
                f"— snapshot deleted, live DB untouched")
    except sqlite3.Error as e:
        try:
            os.remove(dest_path)
        except OSError:
            pass
        raise RuntimeError(f"backup unreadable post-copy: {e}") from e

    # Write sidecar metadata.
    build_id = _current_build()
    sidecar = {
        "timestamp": now.isoformat(timespec="seconds"),
        "label": label,  # original user input, not the sanitized form
        "pinned": bool(pinned),
        "is_auto": bool(is_auto),
        "build": build_id,
    }
    with open(_sidecar_path(dest_path), "w", encoding="utf-8") as f:
        json.dump(sidecar, f, indent=2)

    entry = BackupEntry(
        filename=base_name,
        path=dest_path,
        timestamp=sidecar["timestamp"],
        size_bytes=os.path.getsize(dest_path),
        label=label,
        pinned=bool(pinned),
        is_auto=bool(is_auto),
        build=build_id,
    )

    try:
        prune_old_backups(backup_dir=backup_dir, keep=retention_count)
    except Exception as e:
        _log.warning("Backup retention prune failed (non-fatal): %s", e)

    return entry


def list_backups(backup_dir: str = DEFAULT_BACKUP_DIR) -> List[BackupEntry]:
    """Return all backups in the directory, newest first.

    Silently skips any file whose name does not match the expected
    prefix/extension so future sidecars or stray files never crash
    the listing.
    """
    if not os.path.isdir(backup_dir):
        return []

    entries: List[BackupEntry] = []
    for name in os.listdir(backup_dir):
        if not name.startswith(_FILENAME_PREFIX) or not name.endswith(_FILENAME_EXT):
            continue
        full_path = os.path.join(backup_dir, name)
        try:
            size = os.path.getsize(full_path)
        except OSError:
            continue
        sidecar = _read_sidecar(full_path)
        entries.append(
            BackupEntry(
                filename=name,
                path=full_path,
                timestamp=sidecar.get("timestamp") or _fallback_timestamp(full_path),
                size_bytes=size,
                label=sidecar.get("label"),
                pinned=bool(sidecar.get("pinned", False)),
                is_auto=bool(sidecar.get("is_auto", False)),
                build=sidecar.get("build"),
            )
        )

    # Sort newest first. We sort on the filename timestamp token rather
    # than the sidecar value because the filename is the only thing
    # guaranteed to be present.
    entries.sort(key=lambda e: e.filename, reverse=True)
    return entries


def delete_backup(filename: str, backup_dir: str = DEFAULT_BACKUP_DIR) -> None:
    """Delete a single backup and its sidecar, if present.

    Refuses to touch anything outside backup_dir or anything whose
    name does not look like an Krevon backup.
    """
    safe_name = _require_safe_backup_name(filename)
    path = os.path.join(backup_dir, safe_name)
    if not os.path.exists(path):
        raise FileNotFoundError(f"Backup not found: {safe_name}")
    sidecar = _sidecar_path(path)
    os.remove(path)
    for extra in (sidecar, path + "-wal", path + "-shm"):
        if os.path.exists(extra):
            try:
                os.remove(extra)
            except OSError as e:
                _log.warning("Failed to delete %s: %s", extra, e)
    _log.info("Deleted backup %s", safe_name)


def _remove_stray_side_files(backup_dir: str) -> int:
    """-wal / -shm files whose backup is gone (left by older versions)."""
    removed = 0
    try:
        names = os.listdir(backup_dir)
    except OSError:
        return 0
    for name in names:
        if not name.startswith(_FILENAME_PREFIX) or not name.endswith(
                (_FILENAME_EXT + "-wal", _FILENAME_EXT + "-shm")):
            continue
        if os.path.exists(os.path.join(backup_dir, name[:-4])):
            continue
        try:
            os.remove(os.path.join(backup_dir, name))
            removed += 1
        except OSError:
            pass
    return removed


def set_pinned(
    filename: str,
    pinned: bool,
    backup_dir: str = DEFAULT_BACKUP_DIR,
) -> BackupEntry:
    """Update the pinned flag on an existing backup's sidecar."""
    safe_name = _require_safe_backup_name(filename)
    path = os.path.join(backup_dir, safe_name)
    if not os.path.exists(path):
        raise FileNotFoundError(f"Backup not found: {safe_name}")
    sidecar_p = _sidecar_path(path)
    sidecar = _read_sidecar(path)
    sidecar["pinned"] = bool(pinned)
    with open(sidecar_p, "w", encoding="utf-8", newline="\n") as f:
        json.dump(sidecar, f, indent=2)
    _log.info("Backup %s pinned=%s", safe_name, bool(pinned))

    return BackupEntry(
        filename=safe_name,
        path=path,
        timestamp=sidecar.get("timestamp") or _fallback_timestamp(path),
        size_bytes=os.path.getsize(path),
        label=sidecar.get("label"),
        pinned=bool(pinned),
        is_auto=bool(sidecar.get("is_auto", False)),
        build=sidecar.get("build"),
    )


def _retention_group(b) -> str:
    """Backups compete for retention only with their own KIND: the
    label minus its station suffix ("preRebuild_MedTV" → "preRebuild").
    Grouping every is_auto snapshot as 'auto' put dailies, preRebuild,
    preAddTime and preAutoExtend in ONE 5-slot pool, so a few Lineup
    rebuilds aged out every daily (wide review 2026-10-01)."""
    if b.label:
        return b.label.split("_", 1)[0]
    return "auto" if b.is_auto else "manual"


def prune_old_backups(
    *,
    backup_dir: str = DEFAULT_BACKUP_DIR,
    keep: int = DEFAULT_RETENTION_COUNT,
) -> List[str]:
    """Delete the oldest UNPINNED backups past the retention threshold —
    PER LABEL GROUP, not globally. Pinned backups are never counted.

    Per-group matters: dailies and preRebuild snapshots used to share
    one global quota, so a rebuild-heavy day could age out EVERY daily
    (2026-06-10 review). Groups: 'auto' (is_auto), else the label, else
    'manual' — each keeps its own newest `keep`. Returns the deleted
    filenames so the caller can log them.
    """
    if keep < 0:
        return []

    all_backups = list_backups(backup_dir)
    groups: dict = {}
    for b in all_backups:           # newest-first within each group
        if b.pinned:
            continue
        key = _retention_group(b)
        groups.setdefault(key, []).append(b)
    to_delete = [b for grp in groups.values() for b in grp[keep:]]

    deleted: List[str] = []
    for entry in to_delete:
        try:
            delete_backup(entry.filename, backup_dir=backup_dir)
            deleted.append(entry.filename)
        except Exception as e:
            _log.warning("Failed to prune %s: %s", entry.filename, e)

    if deleted:
        _log.info("Pruned %d old backup(s): %s", len(deleted), deleted)
    stray = _remove_stray_side_files(backup_dir)
    if stray:
        _log.info("Removed %d leftover -wal/-shm file(s) of deleted backups", stray)

    return deleted


# -----------------------------------------------------------------------
# Restore (two halves)
# -----------------------------------------------------------------------


def queue_restore(
    filename: str,
    *,
    backup_dir: str = DEFAULT_BACKUP_DIR,
    marker_path: str = PENDING_RESTORE_PATH,
) -> None:
    """Write the pending-restore marker so that the next player start
    applies the given backup. Does NOT touch the live DB - that only
    happens at startup from apply_pending_restore().
    """
    safe_name = _require_safe_backup_name(filename)
    backup_path = os.path.join(backup_dir, safe_name)
    if not os.path.exists(backup_path):
        raise FileNotFoundError(f"Backup not found: {safe_name}")
    _refuse_newer_snapshot(backup_path)

    os.makedirs(os.path.dirname(marker_path) or ".", exist_ok=True)
    payload = {
        "backup_filename": safe_name,
        "backup_path": backup_path,
        "queued_at": _dt.datetime.now().isoformat(timespec="seconds"),
    }
    tmp = marker_path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(payload, f, indent=2)
    os.replace(tmp, marker_path)
    _log.info("Queued restore from %s (marker at %s)", safe_name, marker_path)


def apply_pending_restore(
    *,
    db_path: str = DEFAULT_DB_PATH,
    marker_path: str = PENDING_RESTORE_PATH,
) -> Optional[dict]:
    """Called once at player startup BEFORE any DB connection is opened.

    If a pending-restore marker exists, move the current DB aside to
    a timestamped prerestore file, copy the backup into place, remove
    any stale WAL / SHM sidecars, delete the marker, and return a
    dict describing what happened (for logging). If there is no
    marker, returns None.

    Any failure is logged and re-raised so the caller can decide
    whether to continue with a half-restored state or abort - in
    practice we keep the marker in place so a re-run can retry.
    """
    if not os.path.exists(marker_path):
        return None

    with open(marker_path, "r", encoding="utf-8") as f:
        marker = json.load(f)
    backup_path = marker.get("backup_path")
    backup_filename = marker.get("backup_filename")
    if not backup_path or not os.path.exists(backup_path):
        _log.error(
            "Pending restore marker points at %s but the file does not exist. "
            "Removing the marker so the player can continue.",
            backup_path,
        )
        _safe_remove(marker_path)
        return {"status": "missing_source", "backup_filename": backup_filename}

    db_dir = os.path.dirname(db_path) or "."
    os.makedirs(db_dir, exist_ok=True)

    # Move the current DB (if any) aside. We never delete it outright.
    moved_aside: Optional[str] = None
    if os.path.exists(db_path):
        aside = f"{db_path}.prerestore_{_dt.datetime.now().strftime(_TIMESTAMP_FORMAT)}"
        os.replace(db_path, aside)
        moved_aside = aside
        _log.info("Moved live DB aside to %s", aside)

    # Clean up any stale WAL/SHM files. These are tied to the OLD
    # krevon_fluid.db file and will confuse SQLite if left in place
    # when the new file is copied in.
    for sidecar_ext in ("-wal", "-shm"):
        sidecar_file = db_path + sidecar_ext
        if os.path.exists(sidecar_file):
            try:
                os.remove(sidecar_file)
                _log.info("Removed stale sidecar %s", sidecar_file)
            except OSError as e:
                _log.warning("Could not remove %s: %s", sidecar_file, e)

    # Copy the backup into place. We use copy2 to preserve mtime, then
    # SQLite will re-open the file cleanly on first connect.
    shutil.copy2(backup_path, db_path)
    _log.info("Restored DB from %s", backup_path)

    # Only delete the marker after the copy succeeds - a failure
    # before this point leaves the marker in place so a subsequent
    # startup can retry.
    _safe_remove(marker_path)

    return {
        "status": "restored",
        "backup_filename": backup_filename,
        "backup_path": backup_path,
        "previous_db_moved_to": moved_aside,
    }


# -----------------------------------------------------------------------
# Inline restore (headless master only)
# -----------------------------------------------------------------------


def apply_inline_restore(
    filename: str,
    *,
    db_path: str = DEFAULT_DB_PATH,
    backup_dir: str = DEFAULT_BACKUP_DIR,
) -> dict:
    """Restore a backup IN-PROCESS, while the FastAPI server is running.

    This is the headless-master counterpart to ``apply_pending_restore``.
    On a standalone box (with a long-running MPV process holding open
    DB handles) we can't safely swap the DB file out from under the
    player — so the standalone path uses the marker-and-exit pattern
    instead. But on a headless master container there's no MPV; the
    only thing holding the DB is the FastAPI process itself, and our
    Borg singletons (StationManager / LiquidManager) re-open
    connections per call rather than caching them. That makes an
    in-process file swap safe IF we:

    1. Take a pinned "preRestore" snapshot (online backup API) as the
       rollback copy.
    2. Copy the backup INTO the live database with SQLite's backup API
       (one locked transaction; WAL stays consistent; agents keep
       their connections). Swapping files under live connections
       could leave an empty DB — wide review 2026-10-01.
    3. (unused)
    4. (unused)
    5. Reload StationManager + LiquidManager so their cached parsed
       data reflects the restored DB (the in-memory station list,
       schedules, indexes — not just the bytes on disk).

    The rare race window: an in-flight rebuild_worker thread (in
    ``api/build.py``) may have an open transaction during the swap.
    That transaction will fail with "database is locked" or similar,
    and the user will see the rebuild's status flip to error. Restore
    is rare (and a deliberate, code-confirmed action), so the choice
    is to let the rebuild fail rather than block the restore on a
    queue-drain. The user can re-trigger the rebuild after restore.

    The standalone path is unchanged — ``queue_restore`` continues to
    write the marker, signal the player to exit, and let
    ``apply_pending_restore`` do the swap on next startup. That flow
    is correct on standalone where the MPV process owns the DB.

    Returns the same dict shape as ``apply_pending_restore`` for
    symmetry — caller can log/respond without branching on which
    code path produced it.
    """
    safe_name = _require_safe_backup_name(filename)
    backup_path = os.path.join(backup_dir, safe_name)
    if not os.path.exists(backup_path):
        raise FileNotFoundError(f"Backup not found: {safe_name}")
    _refuse_newer_snapshot(backup_path)

    db_dir = os.path.dirname(db_path) or "."
    os.makedirs(db_dir, exist_ok=True)

    # Steps 1-4 (rewritten 2026-10-01, wide review P0): moving the live
    # file aside and copying the backup in while ~20 agents and the TVs
    # keep opening connections let any connect in that gap create a NEW
    # EMPTY database (and its own -wal) — the one time you restore, you
    # got nothing. Instead:
    #   1. the rollback copy is a consistent online snapshot, pinned so
    #      retention never ages it out;
    #   2. the backup is copied INTO the live database with SQLite's
    #      backup API — one locked transaction, WAL kept consistent;
    #      every connection simply sees the restored data next query.
    moved_aside: Optional[str] = None
    if os.path.exists(db_path):
        pre = create_backup(label="preRestore", pinned=True,
                            db_path=db_path, backup_dir=backup_dir)
        moved_aside = os.path.join(backup_dir, pre.filename)
        _log.info("Pre-restore snapshot %s (inline restore)", pre.filename)

    from krevon.db_util import connect_db
    src = sqlite3.connect(f"file:{backup_path}?mode=ro", uri=True)
    try:
        dst = connect_db(db_path)
        try:
            src.backup(dst)
            dst.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            dst.close()
    finally:
        src.close()
    _log.info("Restored DB from %s (inline)", backup_path)

    # Step 5: reload in-memory state so callers stop serving cached
    # data from the pre-restore DB. Imports inline because backup_manager
    # is imported by station_manager.py via krevon_player.py — top-level
    # imports here would create a circular dependency at module load.
    reload_error: Optional[str] = None
    try:
        from krevon.station_manager import StationManager
        from krevon.liquid_manager import LiquidManager
        # The restored file may predate CatalogIO's newer tables; the
        # DDL-once latch (2026-09-27) would otherwise skip re-creating
        # them until a process restart — clear it so the next
        # CatalogIO() self-heals like it always used to.
        try:
            from krevon import catalog_io as _cio
            _cio._TABLES_READY.clear()
        except Exception:  # noqa: BLE001
            pass
        StationManager()._reload_stations()
        # _reload_stations chains LiquidManager.reload_schedules()
        # internally; calling it explicitly here is belt-and-suspenders
        # in case that chain is ever refactored away.
        LiquidManager().reload_schedules()
        _log.info("Reloaded StationManager + LiquidManager after inline restore")
    except Exception as e:
        # Don't fail the restore if reload errors — the bytes are on
        # disk correctly and the next request that touches the borgs
        # will see the restored state. Surface the error so the UI
        # can suggest a server restart if needed.
        reload_error = str(e)
        _log.exception("Reload after inline restore failed: %s", e)

    return {
        "status": "restored",
        "backup_filename": safe_name,
        "backup_path": backup_path,
        "previous_db_moved_to": moved_aside,
        "mode": "inline",
        "reload_error": reload_error,
    }


# -----------------------------------------------------------------------
# Internal helpers
# -----------------------------------------------------------------------


def _refuse_newer_snapshot(backup_path: str) -> None:
    """A snapshot made by a NEWER Krevon is not restored into this one:
    the running server would be older code writing to a newer database,
    and the next start would refuse it (krevon/db_schema.py). ValueError
    reaches the Backups page as the message."""
    from krevon import db_schema
    problem = db_schema.newer_backup_error(backup_path)
    if problem:
        raise ValueError(problem)


def _read_sidecar(backup_path: str) -> dict:
    """Load a sidecar JSON, returning {} if missing or unreadable."""
    sidecar_p = _sidecar_path(backup_path)
    if not os.path.exists(sidecar_p):
        return {}
    try:
        with open(sidecar_p, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return data
    except (OSError, json.JSONDecodeError) as e:
        _log.warning("Unreadable sidecar %s: %s", sidecar_p, e)
    return {}


def _fallback_timestamp(backup_path: str) -> str:
    """Best-effort ISO timestamp if the sidecar is missing.

    Tries to parse the embedded timestamp from the filename first,
    falls back to the file mtime.
    """
    name = os.path.basename(backup_path)
    body = name[len(_FILENAME_PREFIX):-len(_FILENAME_EXT)]
    ts_token = body.split("_", 2)
    if len(ts_token) >= 2:
        candidate = "_".join(ts_token[:2])
        try:
            return _dt.datetime.strptime(candidate, _TIMESTAMP_FORMAT).isoformat(
                timespec="seconds"
            )
        except ValueError:
            pass
    try:
        return _dt.datetime.fromtimestamp(
            os.path.getmtime(backup_path)
        ).isoformat(timespec="seconds")
    except OSError:
        return "unknown"


def _require_safe_backup_name(filename: str) -> str:
    """Reject anything that looks like a path traversal or isn't ours.

    Filenames must match the ``krevon-fluid_<ts>[_<label>].db`` pattern
    and contain no path separators. Raises ValueError on any mismatch.
    """
    if not filename or "/" in filename or "\\" in filename or ".." in filename:
        raise ValueError(f"Unsafe backup filename: {filename!r}")
    if not filename.startswith(_FILENAME_PREFIX) or not filename.endswith(_FILENAME_EXT):
        raise ValueError(f"Not an Krevon backup filename: {filename!r}")
    return filename


def _safe_remove(path: str) -> None:
    try:
        os.remove(path)
    except FileNotFoundError:
        pass
    except OSError as e:
        _log.warning("Could not remove %s: %s", path, e)


def _current_build() -> Optional[str]:
    """The build that took the snapshot, for the sidecar (purely
    informational): krevon/build_id.py, which runs git only in a git
    checkout, never in the Mac app, where it asked users to install
    Apple's developer tools (2026-12-02)."""
    try:
        from krevon.build_id import current_build
        return current_build()
    except Exception:
        return None
