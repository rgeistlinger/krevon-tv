"""Game Rentals — data access layer (M-GR-2).

One row per rental in the `game_rentals` table. Lifecycle:

  active   ← inserted on POST /games/rent (claims a slot)
  returned ← flipped on POST /games/{rental_id}/return (frees the slot)

No `expired` state in v1 — auto-expire is M-GR-7 (deferred). v1 is
check-in only; expiry is purely manual.

Atomic claim
------------
Two TVs hitting "rent Contra" at the same moment must NOT both
land on the same slot. The claim path takes a process-level lock,
re-reads active rentals, picks a free slot from the pool, INSERTs
the rental row, and returns the assigned slot — all under the
lock. SQLite serializes writes per connection, but the lock
guards the read+write window from racing in the Python layer.

Per-system slot counts
----------------------
A system's available slots = (max_slots_per_system) - (active
rentals in that system). When 0 free, claim returns
SlotPoolExhausted.
"""

from __future__ import annotations

import datetime
import logging
import sqlite3
import threading
from typing import Any, Dict, List, Optional

from krevon.db_util import connect_db
from krevon.station_manager import StationManager

_log = logging.getLogger("Krevon.game_rentals_io")

# Module-level lock for the claim path. Not reentrant; held only
# for the read+insert window which is sub-millisecond in practice.
_claim_lock = threading.Lock()

DEFAULT_DB_PATH = "runtime/krevon_fluid.db"


class SlotPoolExhausted(Exception):
    """Raised when claim_slot can't find a free slot for the
    requested system."""


class GameRentalsIO:
    """Thin DAL over the game_rentals table. Schema is
    idempotently created in __init__ — safe to instantiate from any
    code path."""

    def __init__(self, db_path: Optional[str] = None):
        # Master's DB path comes from server_conf, same pattern as
        # the rest of the IO modules. db_path arg lets tests inject
        # an in-memory or temp path.
        if db_path is None:
            try:
                db_path = StationManager().server_conf.get("master_db_path") \
                          or DEFAULT_DB_PATH
            except Exception:
                db_path = DEFAULT_DB_PATH
            # Players have a master_db_path that points at the NFS-
            # mounted master DB; on master itself the runtime path is
            # the right one.
            try:
                role = StationManager().server_conf.get("role")
            except Exception:
                role = None
            if role in ("master", "standalone"):
                db_path = DEFAULT_DB_PATH
        self.db_path = db_path
        self._ensure_schema()

    def _ensure_schema(self) -> None:
        with connect_db(self.db_path) as cx:
            cx.execute("""
                CREATE TABLE IF NOT EXISTS game_rentals (
                    id                INTEGER PRIMARY KEY AUTOINCREMENT,
                    library_entry_id  INTEGER NOT NULL,
                    system            TEXT NOT NULL,
                    slot_channel      INTEGER NOT NULL,
                    rented_at         TEXT NOT NULL,
                    returned_at       TEXT,
                    save_state_path   TEXT,
                    state             TEXT NOT NULL DEFAULT 'active'
                )
            """)
            cx.execute("""
                CREATE INDEX IF NOT EXISTS idx_game_rentals_active
                    ON game_rentals(state, slot_channel)
            """)
            cx.execute("""
                CREATE INDEX IF NOT EXISTS idx_game_rentals_active_by_system
                    ON game_rentals(state, system)
            """)
            cx.commit()

    # ------------------------------------------------------------------
    # Reads
    # ------------------------------------------------------------------

    def list_active(self) -> List[Dict[str, Any]]:
        # `state` only exists on game_rentals — no qualifier needed.
        return self._list_where("state = 'active'")

    def list_active_by_system(self, system: str) -> List[Dict[str, Any]]:
        # `system` exists on BOTH game_rentals AND library_entries (the
        # latter via the games-library scanner). _list_where LEFT JOINs
        # library_entries, so we must qualify with the rental alias `r`
        # or SQLite raises `ambiguous column name: system` and the TV
        # browse loses its "rented first" ordering (and worse — the
        # admin portal can't surface rental titles either).
        system = (system or "").strip().lower()
        return self._list_where("r.state = 'active' AND r.system = ?", (system,))

    def list_all(self, limit: int = 200) -> List[Dict[str, Any]]:
        # `id` is on both tables — same disambiguation rule as above.
        return self._list_where(
            "1=1 ORDER BY r.id DESC LIMIT ?", (int(limit),),
        )

    def get(self, rental_id: int) -> Optional[Dict[str, Any]]:
        with connect_db(self.db_path) as cx:
            cx.row_factory = sqlite3.Row
            cur = cx.cursor()
            cur.execute("SELECT * FROM game_rentals WHERE id = ?", (int(rental_id),))
            row = cur.fetchone()
            cur.close()
            return dict(row) if row else None

    def active_rental_for_entry(self, library_entry_id: int) -> Optional[Dict[str, Any]]:
        """Return the currently-active rental for a library_entry_id,
        or None if it isn't checked out. Used by /games/rent to dedupe
        — same game can't occupy two slot channels at once.
        """
        with connect_db(self.db_path) as cx:
            cx.row_factory = sqlite3.Row
            cur = cx.cursor()
            cur.execute(
                "SELECT * FROM game_rentals "
                "WHERE state = 'active' AND library_entry_id = ? "
                "ORDER BY id DESC LIMIT 1",
                (int(library_entry_id),),
            )
            row = cur.fetchone()
            cur.close()
            return dict(row) if row else None

    def active_slot_channels_for_system(self, system: str) -> List[int]:
        """Just the slot_channel values currently taken by active
        rentals in this system. Drives the free-slot computation."""
        system = (system or "").strip().lower()
        with connect_db(self.db_path) as cx:
            cur = cx.cursor()
            cur.execute(
                "SELECT slot_channel FROM game_rentals "
                "WHERE state = 'active' AND system = ?",
                (system,),
            )
            out = [int(r[0]) for r in cur.fetchall()]
            cur.close()
        return out

    def _list_where(self, where_clause: str, params: tuple = ()) -> List[Dict[str, Any]]:
        # LEFT JOIN library_entries so callers (admin portal, dashboard
        # rentals rail, TV browse) can show the rented game's title +
        # cover art without a follow-up N+1 fetch. The join is LEFT so
        # rentals whose library row was deleted (rare, but possible
        # during operator cleanup) still come back with their game_
        # rentals fields intact.
        with connect_db(self.db_path) as cx:
            cx.row_factory = sqlite3.Row
            cur = cx.cursor()
            cur.execute(
                f"""
                SELECT
                    r.*,
                    le.title       AS library_title,
                    le.image_url   AS library_image_url,
                    le.realpath    AS library_realpath
                FROM game_rentals r
                LEFT JOIN library_entries le ON le.id = r.library_entry_id
                WHERE {where_clause}
                """,
                params,
            )
            rows = [dict(r) for r in cur.fetchall()]
            cur.close()
        # Normalize convenience aliases that the JS rendering layer
        # expects: `title` + `image_url`. We keep the prefixed
        # `library_*` fields too for any caller that needs to know
        # they came from the join (vs being on the rental row itself).
        for row in rows:
            if "title" not in row and row.get("library_title"):
                row["title"] = row["library_title"]
            if "image_url" not in row and row.get("library_image_url"):
                row["image_url"] = row["library_image_url"]
        return rows

    # ------------------------------------------------------------------
    # Writes
    # ------------------------------------------------------------------

    def claim_slot(self, *, library_entry_id: int, system: str,
                   pool_slots_for_system: List[int]) -> Dict[str, Any]:
        """Atomically pick the first free slot in pool_slots_for_system,
        insert an active rental row, and return the new rental dict
        including its id and slot_channel.

        Raises SlotPoolExhausted if no free slots are available.

        pool_slots_for_system is computed by the caller from
        game_rentals_pool.slot_channels_for_system(config, system) —
        this DAL doesn't read main_config (separation of concerns).
        """
        system = (system or "").strip().lower()
        if not pool_slots_for_system:
            raise SlotPoolExhausted(f"system {system!r} has no slots in the pool")

        with _claim_lock:
            # Race-safe dedupe: even though the endpoint checks first,
            # two concurrent rent calls for the same game could both
            # pass that check before either commits. Catch it inside
            # the lock and short-circuit by returning the existing
            # rental dict (matches the early-return contract from the
            # endpoint).
            existing = self.active_rental_for_entry(library_entry_id)
            if existing:
                return existing
            taken = set(self.active_slot_channels_for_system(system))
            free = [ch for ch in pool_slots_for_system if ch not in taken]
            if not free:
                raise SlotPoolExhausted(
                    f"all {len(pool_slots_for_system)} {system.upper()} slots are in use"
                )
            slot_channel = free[0]
            now_iso = datetime.datetime.utcnow().isoformat(timespec="seconds")
            with connect_db(self.db_path) as cx:
                cur = cx.cursor()
                cur.execute(
                    "INSERT INTO game_rentals "
                    "(library_entry_id, system, slot_channel, rented_at, state) "
                    "VALUES (?, ?, ?, ?, 'active')",
                    (int(library_entry_id), system, int(slot_channel), now_iso),
                )
                rental_id = cur.lastrowid
                cx.commit()
                cur.close()
            _log.info("Claimed %s slot ch %d for library_entry_id=%d (rental %d)",
                      system.upper(), slot_channel, library_entry_id, rental_id)
            return self.get(rental_id) or {}

    def return_rental(self, rental_id: int) -> Optional[Dict[str, Any]]:
        """Flip an active rental to 'returned'. Idempotent: returning
        an already-returned rental is a no-op (returns the row).
        Returns the (post-update) rental row, or None if rental_id
        doesn't exist."""
        rental = self.get(rental_id)
        if rental is None:
            return None
        if rental.get("state") == "returned":
            return rental
        now_iso = datetime.datetime.utcnow().isoformat(timespec="seconds")
        with connect_db(self.db_path) as cx:
            cur = cx.cursor()
            cur.execute(
                "UPDATE game_rentals SET state = 'returned', returned_at = ? "
                "WHERE id = ? AND state = 'active'",
                (now_iso, int(rental_id)),
            )
            cx.commit()
            cur.close()
        _log.info("Returned rental %d (slot ch %d, system %s)",
                  rental_id, rental.get("slot_channel"), rental.get("system"))
        return self.get(rental_id)

    def set_save_state_path(self, rental_id: int, path: Optional[str]) -> None:
        """Record where libretro wrote a save state for this rental.
        Used by the check-in path so we know what file to wipe."""
        with connect_db(self.db_path) as cx:
            cur = cx.cursor()
            cur.execute(
                "UPDATE game_rentals SET save_state_path = ? WHERE id = ?",
                (path, int(rental_id)),
            )
            cx.commit()
            cur.close()
