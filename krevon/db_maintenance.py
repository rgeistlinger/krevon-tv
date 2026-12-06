"""Scheduled database maintenance — the missing janitor.

Before this module (2026-06-10 review): aired liquid_blocks and
schedule_decisions accumulated FOREVER (deletes only happened inside
regen windows / station resets), nothing ever ran VACUUM or a WAL
checkpoint-truncate, and `get_liquid_blocks` reads a station's whole
history — so a 24/7 multi-station box got slower and its nightly
full-copy backups got bigger, unboundedly.

Registered with the existing housekeeping framework as a daily task:

  * prune liquid_blocks rows that ended more than ``liquid_retention_
    days`` ago AND are already play-credited (count_credited=1) — the
    credit agent never needs them again, no schedule/guide surface
    looks that far back, and the sequence-cursor seeder only needs
    recent history. UNCREDITED past rows are left alone (the credit
    agent may still owe them a pass).
  * prune schedule_decisions audit rows older than the same horizon.
  * PRAGMA wal_checkpoint(TRUNCATE) + PRAGMA optimize.
  * VACUUM only when the freelist says it's worth it (>20% of pages
    free) — data-driven, not calendar-driven, so the expensive full
    rewrite happens right after a big prune and never otherwise.

Retention knob: ``liquid_retention_days`` in main_config.json
(declared in main_config_schema so it actually flows through —
see the 2026-06-10 agent-knob finding). 0/negative disables pruning
(checkpoint/optimize still run).
"""

from __future__ import annotations

import datetime
import logging

from krevon.db_util import connect_db

_log = logging.getLogger("Krevon.db_maintenance")

_DEFAULT_RETENTION_DAYS = 45
# VACUUM when free pages exceed this fraction of the file.
_VACUUM_FREELIST_FRACTION = 0.20


def _retention_days() -> int:
    try:
        from krevon.station_manager import StationManager
        conf = StationManager().server_conf or {}
        return int(conf.get("liquid_retention_days",
                            _DEFAULT_RETENTION_DAYS))
    except Exception:
        return _DEFAULT_RETENTION_DAYS


def run_db_maintenance() -> dict:
    """Housekeeping handler. Returns the run-log payload."""
    from krevon.library_io import LibraryIO
    db_path = LibraryIO().db_path
    days = _retention_days()
    out: dict = {"retention_days": days, "blocks_pruned": 0,
                 "decisions_pruned": 0, "vacuumed": False}

    with connect_db(db_path) as cx:
        cur = cx.cursor()
        if days > 0:
            cutoff = (datetime.datetime.now()
                      - datetime.timedelta(days=days))
            # Credited-only: never delete a row the airtime-credit
            # agent still owes a pass.
            cur.execute(
                "DELETE FROM liquid_blocks "
                "WHERE end_time < ? AND count_credited = 1",
                (cutoff,),
            )
            out["blocks_pruned"] = cur.rowcount
            cur.execute(
                "DELETE FROM schedule_decisions WHERE slot_start < ?",
                (cutoff,),
            )
            out["decisions_pruned"] = cur.rowcount
            # Blocks can OUTLIVE the cutoff (the credited-only guard
            # above keeps uncredited rows, and any block STRADDLING the
            # cutoff instant survives by end_time) while their decision
            # rows — pruned unconditionally by slot_start — do not.
            # Detach the now-dangling pointers so the boot integrity
            # scan doesn't flag v2_orphan_decision_id on every restart
            # (2026-08-06 stragglers did exactly that, found 2026-09-20).
            # KEYED ON start_time to mirror the DELETE's slot_start
            # boundary exactly: every block starting before the cutoff
            # just had its decision pruned; keying on end_time instead
            # left the straddlers dangling for a day per run.
            cur.execute(
                "UPDATE liquid_blocks SET decision_id = NULL "
                "WHERE start_time < ? AND decision_id IS NOT NULL",
                (cutoff,),
            )
            out["decision_ids_detached"] = cur.rowcount
        cx.commit()

        cur.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        cur.execute("PRAGMA optimize")

        cur.execute("PRAGMA page_count")
        pages = cur.fetchone()[0] or 0
        cur.execute("PRAGMA freelist_count")
        free = cur.fetchone()[0] or 0
        out["page_count"] = pages
        out["freelist_count"] = free
        cur.close()

    if pages and (free / pages) > _VACUUM_FREELIST_FRACTION:
        out.update(_vacuum(db_path, free, pages))

    _log.info("db_maintenance: pruned %d block(s) + %d decision row(s) "
              "older than %dd; vacuumed=%s",
              out["blocks_pruned"], out["decisions_pruned"], days,
              out["vacuumed"])
    return out


def _generation_running() -> bool:
    """A schedule generation holds its station's lock (scheduler.
    station_lock) for its whole run."""
    try:
        from krevon import scheduler
        locks = list(scheduler._station_locks.values())
    except Exception:  # noqa: BLE001
        return False
    for lock in locks:
        if not lock.acquire(blocking=False):
            return True
        lock.release()
    return False


def _vacuum(db_path: str, free: int, pages: int) -> dict:
    """VACUUM through connect_db, then truncate the WAL (wide review
    2026-10-01, V9). In WAL mode VACUUM writes the whole database into
    the WAL; the bare sqlite3.connect it used had no journal_size_limit
    and nothing truncated it, so the WAL stayed the size of the database.
    Skipped — tried again next night — while a schedule generation runs
    or the database stays busy: VACUUM needs every writer out of the way
    and would otherwise stall them or fail."""
    import sqlite3
    if _generation_running():
        _log.info("db_maintenance: VACUUM skipped — a schedule generation "
                  "is running")
        return {"vacuum_skipped": "generation running"}
    _log.info("db_maintenance: freelist %d/%d pages (>%.0f%%) — vacuuming",
              free, pages, _VACUUM_FREELIST_FRACTION * 100)
    vc = None
    try:
        vc = connect_db(db_path)
        vc.execute("PRAGMA busy_timeout = 10000")
        vc.execute("VACUUM")
        try:
            vc.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except sqlite3.OperationalError as e:
            # journal_size_limit still trims it at the next checkpoint
            _log.info("db_maintenance: WAL truncate after VACUUM: %s", e)
        return {"vacuumed": True}
    except sqlite3.OperationalError as e:
        if "locked" in str(e) or "busy" in str(e):
            _log.info("db_maintenance: VACUUM skipped — database busy")
            return {"vacuum_skipped": "busy"}
        raise
    finally:
        if vc is not None:
            vc.close()


def register_housekeeping_tasks() -> None:
    from krevon import housekeeping_registry as _hk
    from krevon import housekeeping_io as _hk_io
    _hk.register("db_maintenance", run_db_maintenance)
    _hk_io.upsert_task(
        "db_maintenance",
        schedule_kind="daily_at",
        schedule_value="04:30",   # after the 03:00 backup + sweeps
        enabled=True,
    )
