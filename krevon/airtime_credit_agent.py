"""Daemon-thread agent that credits play counts when scheduled blocks
air on the master.

The problem
-----------
Before this agent existed, ``LiquidSchedule._build`` incremented
``catalog_entries.count`` at *generation time* — i.e., when the
scheduler picked content for a future slot. That had three real
problems:

1. Counts reflected scheduler INTENTIONS, not what aired. A block
   that was scheduled but later deleted/replaced still inflated the
   count.
2. Surgical schedule edits (delete a block, swap a block, insert
   an override) required count math to keep the rotation honest.
3. It modeled the wrong thing — a real broadcaster's logs track
   what AIRED, not what was once planned.

The right model (2026-04-21): the master is the
broadcaster. A show "aired" if it was scheduled and the block's
start time passed with the content still in the slot. Player
viewership is irrelevant — like NBC airing Cheers Thursday at
9 PM, regardless of whether anyone watched.

What this agent does
--------------------
Every ~60s, query ``liquid_blocks`` for rows where
``count_credited = 0 AND start_time < now``. For each, look up the
catalog entries the block was going to play (via content_json's
dbids), call the existing ``CatalogIO.batch_increment_counts``
helper to bump catalog counts, then mark the block credited so the
next tick doesn't double-bump.

This makes surgical override insertion in Programming Overlay M2
trivial — deleting an uncredited future block before its airtime
is consequence-free: it never gets credited, and its content
sequence stays "next-up" naturally.

Future hook: when Programming Overlay M1 lands the
``tag_assignments`` table, this agent extends to also bump
``play_count`` per (item, tag) for blocks whose content came
from a tag-pool override pick.

Design notes
------------
- Daemon thread, sleep-loop matching ``ScheduleExtenderAgent`` and
  ``BackupAutoAgent`` patterns. Idempotent start/stop.
- 60s default tick interval — work bounded by uncredited-block
  count, which is small under normal operation (a few blocks
  every few minutes per station). Configurable via
  ``main_config.json`` key ``airtime_credit_interval_seconds``.
- Per-tick try/except wrapping so one bad tick can't kill the
  agent.
- Ticks even when there's nothing to do, so a re-enable / config
  change takes effect within one tick window.
- Status snapshot exposed for a future portal endpoint.
- Off-air blocks and blocks with no content_json (e.g.
  LiquidOffAirBlock) are still marked credited so they don't
  accumulate as a phantom backlog — they just don't bump any
  catalog count.
"""

from __future__ import annotations

import datetime
import logging
import os
from krevon.agent_supervisor import supervised
from krevon.media_path import local_path
import threading
import time
from collections import defaultdict
from typing import Any, Dict, List, Optional

_log = logging.getLogger("Krevon.airtime_credit")


def _filter_aired_dbids(item: Dict[str, Any], entries_by_id: Dict[int, Any]) -> List[int]:
    """Return the subset of ``item['dbids']`` whose realpath actually
    appears as a feature entry in ``item['row']['plan_json']``.

    The case this protects against: stack blocks (multi-entry
    content_json) where plan_json only has a plan for the first
    feature. Pre-fix, those un-aired features still bumped
    catalog_entries.count + station_rotation.play_count, biasing the
    fairness picker against episodes that recur as the "second slot"
    of stacks. Post-fix (plan_json includes all features), the
    filter is a no-op for new blocks but cleans up the legacy
    backlog still in liquid_blocks.

    Conservative on errors: if plan_json is missing / unparseable /
    not a list, returns the unfiltered dbid list (preserves the
    pre-fix behavior so we don't silently drop credit for blocks that
    genuinely SHOULD credit everyone).

    NOT conservative on well-formed non-content plans (2026-09-27):
    a plan that parses cleanly but contains ONLY bumps/commercials —
    a filler-fallback block, or a legacy dead-air '[]' — aired no
    content at all, and crediting it anyway advanced sequence cursors
    past episodes that never played (skipped episodes, violating the
    2026-05-03 contract "sequences advance iff the block actually
    aired"). Those return [] now. Entries with no content_type at all
    are treated as features (old rows predate the tag), keeping the
    legacy-safe behavior.
    """
    import json
    dbids = list(item.get("dbids") or [])
    plan_raw = item["row"].get("plan_json") if item.get("row") else None
    if not plan_raw or not dbids:
        return dbids
    try:
        plan = json.loads(plan_raw) if isinstance(plan_raw, str) else plan_raw
    except Exception:
        return dbids
    if not isinstance(plan, list):
        return dbids
    aired_paths: set = set()
    for e in plan:
        if isinstance(e, dict) \
                and e.get("content_type") in (None, "feature"):
            p = e.get("path")
            if isinstance(p, str):
                aired_paths.add(p)
    if not aired_paths:
        return []   # bumps/commercials only (or empty) — nothing aired
    kept: List[int] = []
    for dbid in dbids:
        entry = entries_by_id.get(dbid)
        if entry is None:
            # Couldn't resolve the entry — keep the dbid so the rest
            # of the credit logic gets to see it (matches pre-filter
            # behavior; entry is None means count-bumps will skip
            # this dbid downstream anyway).
            kept.append(dbid)
            continue
        candidate_paths = (
            getattr(entry, "path", None),
            getattr(entry, "realpath", None),
        )
        if any(p in aired_paths for p in candidate_paths if p):
            kept.append(dbid)
    return kept


# Lazy-load these inside the agent — importing at module top would
# pull in StationManager + DB layers before the headless server has
# finished setting up paths.
def _imports():
    from krevon.liquid_io import LiquidIO
    from krevon.catalog_api import CatalogAPI
    from krevon.catalog_io import CatalogIO
    return LiquidIO, CatalogAPI, CatalogIO


def _plan_episode_run(row, ep_index_by_path) -> list:
    """Sequence indices of the feature files a block's plan played, in
    plan order — the fallback when its content ids can't be resolved."""
    import json as _json
    try:
        plan = _json.loads(row.get("plan_json") or "[]")
    except (TypeError, ValueError):
        return []
    run = []
    for e in plan if isinstance(plan, list) else []:
        if not isinstance(e, dict) or e.get("content_type") not in (
                None, "feature"):
            continue
        p = e.get("path") or ""
        for cand in (p, local_path(p), "/app/" + p.lstrip("/"),
                     os.path.realpath(p)):
            if cand in ep_index_by_path:
                idx = ep_index_by_path[cand]
                if not run or run[-1] != idx:
                    run.append(idx)
                break
    return run


#: A credit write that hits a busy database is tried again before the
#: block is marked credited: once marked it is never revisited, so a
#: swallowed "database is locked" was a play count lost for good.
BUSY_RETRIES = 3
BUSY_WAIT_S = 2.0


def _retry_busy(fn):
    import sqlite3
    for attempt in range(BUSY_RETRIES):
        try:
            return fn()
        except sqlite3.OperationalError as e:
            msg = str(e).lower()
            if attempt == BUSY_RETRIES - 1 or not (
                    "locked" in msg or "busy" in msg
                    or "unable to open" in msg):
                raise
            time.sleep(BUSY_WAIT_S)


def _is_busy(e: Exception) -> bool:
    msg = str(e).lower()
    return "locked" in msg or "busy" in msg or "unable to open" in msg


#: Ids per UPDATE ... IN (...): a backlog after a long downtime could pass
#: more than SQLite takes in one statement (as LiquidIO.mark_blocks_credited).
_MARK_CHUNK = 500


def _write_credits(db_path: str, catalog_ops, rotation_ops, tag_ops,
                   block_ids, now: datetime.datetime) -> Dict[str, Any]:
    """Write one tick's play counts and mark its blocks credited, in ONE
    transaction: either the counts and the mark are both kept, or
    neither is and the next tick does both. A busy database raises (the
    caller retries the whole transaction; nothing half-written stays);
    any other failed count write is logged and skipped, as before, so
    one bad row does not hold every block back.

    catalog_ops: (station, path); rotation_ops: (station, realpath);
    tag_ops: (item_path, tag_name). Returns {"marked", "rotation",
    "tags", "catalog_failed": set of stations}."""
    import sqlite3
    from krevon.db_util import connect_db
    out: Dict[str, Any] = {"marked": 0, "rotation": 0, "tags": 0,
                           "catalog_failed": set()}

    def run(sql, args):
        try:
            return conn.execute(sql, args)
        except sqlite3.Error as e:
            if isinstance(e, sqlite3.OperationalError) and _is_busy(e):
                raise
            return e

    with connect_db(db_path) as conn:
        for station, path in catalog_ops:
            if station in out["catalog_failed"]:
                continue
            r = run("UPDATE catalog_entries SET count = count + 1, "
                    "updated_at = CURRENT_TIMESTAMP "
                    "WHERE station = ? AND path = ?", (station, path))
            if isinstance(r, Exception):
                out["catalog_failed"].add(station)
                _log.warning("catalog count bump failed (station=%s): %s",
                             station, r)
        for station, realpath in rotation_ops:
            r = run("""INSERT INTO station_rotation
                         (station, realpath, play_count, last_played_at)
                       VALUES (?, ?, 1, ?)
                       ON CONFLICT(station, realpath) DO UPDATE SET
                           play_count     = play_count + 1,
                           last_played_at = excluded.last_played_at""",
                    (station, realpath, now))
            if isinstance(r, Exception):
                _log.warning(
                    "station_rotation bump failed (station=%s realpath=%s): %s",
                    station, realpath, r)
            else:
                out["rotation"] += 1
        when = datetime.datetime.now()
        for item_path, tag_name in tag_ops:
            r = run("""UPDATE tag_assignments
                       SET play_count = play_count + 1, last_played_at = ?
                       WHERE item_path = ? AND tag_name = ?""",
                    (when, item_path, tag_name))
            if isinstance(r, Exception):
                _log.warning(
                    "tag_assignments bump failed (path=%s tag=%s): %s",
                    item_path, tag_name, r)
            elif r.rowcount > 0:
                out["tags"] += 1
        ids = list(block_ids)
        for at in range(0, len(ids), _MARK_CHUNK):
            part = ids[at:at + _MARK_CHUNK]
            # Not caught: without the mark the counts must not stay.
            out["marked"] += conn.execute(
                "UPDATE liquid_blocks SET count_credited = 1 "
                f"WHERE id IN ({','.join('?' * len(part))})", part).rowcount
    return out


def cursor_after_airing(aired_run, current_index: int, n: int):
    """Where a sequence's cursor goes once `aired_run` (episode indices,
    in airing order) has aired, or None to leave it.

    It moves past the LAST episode aired, never the highest index: a
    run across a wrap [n-1, 0, 1] ends at 1 (wide review 2026-10-01,
    S6 — the max set the cursor to n and 0 and 1 aired twice).
      * A cursor sitting on an episode in the run was tracking these
        airings → it follows them, across a wrap too.
      * One at/past the end ("cycle complete", readers mod it to 0)
        takes the new cycle's position (the 2026-09-24 wrap unfreeze —
        Star_Cops frozen at 9/9).
      * Otherwise only forward: a late credit of an older block never
        rewinds it, and a cursor set by hand ahead stands.
    """
    if not aired_run:
        return None
    new_idx = aired_run[-1] + 1
    if (current_index in aired_run or current_index >= n
            or new_idx > current_index):
        return new_idx
    return None


class AirtimeCreditAgent:
    """Single-instance air-time credit task. Idempotent start/stop."""

    DEFAULT_INTERVAL_SECONDS = 60

    def __init__(self, interval_seconds: Optional[int] = None):
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._interval_seconds = interval_seconds or self._resolve_interval()
        self._state_lock = threading.Lock()
        self._state: Dict[str, Any] = {
            "running": False,
            "last_tick_at": None,
            "last_action_at": None,
            "last_credited_count": 0,
            "lifetime_credited_count": 0,
            "last_tick_duration_ms": None,
            "last_error": None,
            "interval_seconds": self._interval_seconds,
        }

    @staticmethod
    def _resolve_interval() -> int:
        try:
            from krevon.station_manager import StationManager
            conf = StationManager().server_conf
            return int(conf.get(
                "airtime_credit_interval_seconds",
                AirtimeCreditAgent.DEFAULT_INTERVAL_SECONDS,
            ))
        except Exception:
            return AirtimeCreditAgent.DEFAULT_INTERVAL_SECONDS

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=supervised(self._run, "airtime_credit_agent", self),
            name="krevon-airtime-credit",
            daemon=True,
        )
        with self._state_lock:
            self._state["running"] = True
        self._thread.start()
        _log.info(
            "Air-time credit agent started (tick every %ds)",
            self._interval_seconds,
        )

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
        with self._state_lock:
            self._state["running"] = False

    def status(self) -> Dict[str, Any]:
        """Snapshot of agent state for a future portal status endpoint."""
        with self._state_lock:
            return dict(self._state)

    # ------------------------------------------------------------------
    # Tick loop
    # ------------------------------------------------------------------

    def _run(self) -> None:
        while not self._stop_event.is_set():
            tick_start = time.monotonic()
            try:
                credited = self._tick()
                with self._state_lock:
                    self._state["last_tick_at"] = (
                        datetime.datetime.now().isoformat(timespec="seconds")
                    )
                    self._state["last_credited_count"] = credited
                    self._state["last_tick_duration_ms"] = int(
                        (time.monotonic() - tick_start) * 1000
                    )
                    self._state["last_error"] = None
                    if credited:
                        self._state["last_action_at"] = (
                            self._state["last_tick_at"]
                        )
                        self._state["lifetime_credited_count"] += credited
            except Exception as e:
                # Never let one bad tick kill the agent.
                _log.exception("Air-time credit tick failed: %s", e)
                with self._state_lock:
                    self._state["last_error"] = repr(e)

            if self._stop_event.wait(self._interval_seconds):
                return

    def _tick(self, now: Optional[datetime.datetime] = None,
              station_name: Optional[str] = None) -> int:
        """Run one credit pass. Returns the number of blocks credited
        this tick (0 if nothing was due).

        ``now`` is optional and defaults to wall-clock now. Pass an
        explicit datetime in tests to simulate the future without
        sleeping.

        ``station_name`` (optional): scope this tick to a single
        station. Critical for the contract test harness so a
        synthetic-future tick only advances the test station's
        sequences/counts — not every station on the shared test
        master. Without this, the harness pollutes every station's
        state every time it fast-forwards. This bit on 2026-05-03
        when an early harness run advanced every Crime sequence by
        ~24 hours of simulated airings against prod.

        For each block that's past airtime + uncredited:
          1. Catalog count bump (always — for any block with content)
          2. If block has override_id != NULL: ALSO bump the
             tag_assignment for (item_path, source_ref) so the
             override's tag pool rotation reflects the airing.
        """
        LiquidIO, CatalogAPI, CatalogIO = _imports()

        if now is None:
            now = datetime.datetime.now()
        liq = LiquidIO()
        rows = liq.get_uncredited_past_blocks(now, station_name=station_name)

        if not rows:
            return 0

        # Bucket blocks by station so batch_increment_counts can run
        # per-station (it's the existing helper signature). Also
        # collect ALL content dbids in one set so we can fetch every
        # CatalogEntry up front in a single batch lookup.
        import json
        per_station_paths: Dict[str, List[Any]] = defaultdict(list)
        all_dbids: set = set()
        rows_with_dbids: List[Dict[str, Any]] = []

        for row in rows:
            cj = row["content_json"]
            if not cj:
                # Off-air / sign-off block — no catalog content to
                # credit, but still mark credited so it doesn't
                # accumulate.
                rows_with_dbids.append({"row": row, "dbids": []})
                continue
            try:
                parsed = json.loads(cj) if isinstance(cj, str) else cj
            except Exception as e:
                _log.warning(
                    "Block %d (%s): could not parse content_json (%s); "
                    "marking credited anyway to avoid stuck backlog",
                    row["id"], row["station"], e,
                )
                rows_with_dbids.append({"row": row, "dbids": []})
                continue
            # content_json is either a single dbid or a list of dbids.
            # Defensive None handling: a block where content_json is the
            # literal JSON `null` parses to Python None — same intent as
            # an empty/off-air block. Without this guard the int(None)
            # below raised TypeError and aborted the entire credit tick,
            # leaving every other ready-to-credit block stuck. Seen
            # 2026-05-02 morning post-cutover. Filter Nones out of
            # list payloads too for the same reason.
            if parsed is None:
                rows_with_dbids.append({"row": row, "dbids": []})
                continue
            if isinstance(parsed, list):
                dbids = [int(x) for x in parsed if x is not None]
            else:
                dbids = [int(parsed)]
            rows_with_dbids.append({"row": row, "dbids": dbids})
            all_dbids.update(dbids)

        # Single batch fetch of every catalog/library entry referenced
        # this tick. Per-station fetch so library-mode stations resolve
        # against library_entries while legacy stations resolve against
        # catalog_entries (their dbid spaces collide; station context
        # disambiguates).
        # Per station: a legacy catalog station (MTV) and a library
        # station can both have a dbid 42 meaning different files — one
        # shared dict let the last station looked up win, so the other
        # station's block was matched against the wrong file (review 2026-10-01).
        entries_by_station: Dict[str, Dict[int, Any]] = {}
        # Stations whose entry resolution failed this tick — their
        # sequence-keyed blocks must NOT be marked credited, or a
        # one-tick transient permanently swallows a cursor advance
        # (2026-09-27: The Good Doctor pilot aired during Saturday's
        # resource storm, got credited with the advance lost, cursor
        # froze at 0 while the schedule marched on).
        resolve_failed_stations: set = set()
        # Bucket dbids by station first.
        station_dbids: Dict[str, set] = defaultdict(set)
        for item in rows_with_dbids:
            for dbid in item["dbids"]:
                station_dbids[item["row"]["station"]].add(dbid)
        for station_name, dbids in station_dbids.items():
            if not dbids:
                continue
            try:
                station_entries = CatalogAPI.get_entries_by_ids(
                    list(dbids), station_name=station_name, strict=True,
                )
                # Same id might appear across stations in different
                # tables (library vs catalog) — the dispatcher uses
                # the station's own table so the entry returned for
                # this station's blocks is correct. Last-write wins
                # is acceptable because callers below only iterate
                # this station's blocks against this station's entries
                # (per_station_paths is built per-station too).
                entries_by_station[station_name] = dict(station_entries)
            except Exception as e:
                _log.info(
                    "Catalog/library batch lookup for %s failed — this "
                    "station's blocks retry next tick so sequence "
                    "advances aren't lost: %s",
                    station_name, e,
                )
                resolve_failed_stations.add(station_name)

        # Filter each item's dbids down to ones whose realpath actually
        # appears in plan_json. Stack blocks (block_kind='stack') have
        # multiple library_entry ids in content_json but historically
        # only the first feature got a plan_json entry — the rest never
        # aired. Crediting them anyway inflated catalog_entries.count +
        # station_rotation.play_count, biasing the fairness picker.
        # Fixed at gen time 2026-05-14 (multi-feature plan_json) and
        # here at credit time so the data path self-heals on every
        # new tick, including legacy stack rows already in liquid_blocks.
        for item in rows_with_dbids:
            item["dbids"] = _filter_aired_dbids(
                item, entries_by_station.get(item["row"]["station"], {}))

        # ---- Deferral decision FIRST, before ANY side effect ----
        # (review 2026-09-27: bumps ran before the retry
        # decision, so a deferred block re-bumped catalog/rotation on
        # every 60s retry tick — ~2,880 bumps before the 48h cutoff.)
        # A sequence-keyed block younger than 48h defers when its
        # station's entry resolution failed, or when content ids
        # exist that didn't resolve while the plan shows content
        # aired (a clean partial miss would otherwise mark-credit
        # with the cursor advance silently lost).
        import json as _json2

        def _plan_has_features(row) -> bool:
            try:
                plan = _json2.loads(row.get("plan_json") or "[]")
            except Exception:  # noqa: BLE001
                return False
            return any(isinstance(e, dict)
                       and e.get("content_type") in (None, "feature")
                       for e in plan)

        retry_ids: set = set()

        def _defer_young_seq_rows(reason_filter) -> None:
            # Every block, not only sequence-keyed ones (the name is
            # historical): a movie or tag-pool block whose entry didn't
            # resolve during a database hiccup was marked credited with
            # no rotation bump — the picker still saw that film as never
            # played and could air it again at once (review 2026-10-03).
            # Deferred rows have had no side effect, so a retry is clean;
            # the 48 h bound still ends it.
            for item2 in rows_with_dbids:
                row2 = item2["row"]
                if row2["id"] in retry_ids:
                    continue
                try:
                    started = datetime.datetime.fromisoformat(
                        str(row2["start_time"]))
                    if (now - started) > datetime.timedelta(hours=48):
                        continue   # too old — give up, credit as-is
                except Exception:  # noqa: BLE001
                    continue
                if reason_filter(item2, row2):
                    retry_ids.add(row2["id"])

        _defer_young_seq_rows(
            lambda item2, row2:
                row2["station"] in resolve_failed_stations)

        def _unresolved_content(item2, row2) -> bool:
            try:
                ids = _json2.loads(row2.get("content_json") or "[]")
                ids = ids if isinstance(ids, list) else [ids]
            except Exception:  # noqa: BLE001
                return False
            if not ids:
                return False
            mine = entries_by_station.get(row2["station"], {})
            if all(mine.get(i) is not None for i in ids):
                return False
            return _plan_has_features(row2)

        _defer_young_seq_rows(_unresolved_content)

        # Sequence advance pass — for any block with a sequence_key
        # whose start_time has now passed, find the index of the
        # block's content within the named sequence and advance the
        # sequence's current_index past it. This is the airtime-gated
        # half of the contract locked in 2026-05-03:
        #
        #   "Sequences advance iff the block at that position
        #    actually aired — start time passed AND no override
        #    replaced it before then."
        #
        # The other half (generation does NOT advance) lives in
        # LiquidSchedule._fill via SequenceAPI.peek_next_for_generation.
        #
        # Idempotent: uses max() to never go backward, so re-runs of
        # the same tick (or out-of-order block credits) can't rewind
        # a sequence. Off-air blocks and non-sequence blocks skip
        # this pass naturally.
        seq_advances_total = 0
        seq_pass_failed = False
        try:
            import json as _json
            from krevon.sequence_api import SequenceAPI
            from krevon.sequence_io import SequenceIO
            from krevon.station_manager import StationManager
            sio = SequenceIO()
            station_confs_by_name = {
                s["network_name"]: s for s in StationManager().stations
            }
            # Per sequence: the episode indices aired this tick, in
            # airing order (rows come in start_time order, stacks in
            # content order). The cursor follows the LAST one — the
            # numeric max broke across a wrap: [n-1, 0, 1] set the
            # cursor to n ("cycle complete") and episodes 0 and 1
            # aired again (wide review 2026-10-01, S6).
            tick_aired_run: Dict[tuple, list] = {}
            # Cursors moved by hand (Restart / Set next episode): a block
            # laid BEFORE the move still airs and is still credited, but
            # it doesn't move the cursor — that put a restarted show
            # straight back where it was (krevon/cursor_moves.py).
            hand_moves: Dict[tuple, int] = {}
            try:
                from krevon import cursor_moves as _cm
                from krevon.db_util import connect_db as _cdb
                with _cdb(sio.db_path) as _mc:
                    hand_moves = _cm.moves(_mc)
            except Exception:  # noqa: BLE001
                hand_moves = {}
            for item in rows_with_dbids:
                row = item["row"]
                sk_raw = row.get("sequence_key")
                if not sk_raw:
                    continue
                if row["id"] in retry_ids:
                    continue   # deferred wholesale — retried next tick
                try:
                    sk = _json.loads(sk_raw) if isinstance(sk_raw, str) else sk_raw
                except Exception:
                    continue
                if not isinstance(sk, dict):
                    continue
                seq_station = sk.get("station_name") or row["station"]
                seq_name = sk.get("sequence_name")
                tag_path = sk.get("tag_path")
                if not (seq_name and tag_path):
                    continue
                station_conf = station_confs_by_name.get(seq_station)
                if station_conf is None:
                    continue
                if row["id"] <= hand_moves.get((seq_station, seq_name), -1):
                    continue   # laid before a hand move of this cursor
                # The sequence-tagged show is the single dbid in
                # block.content (commercials/bumps live in the plan,
                # not in content_json). For safety, walk all dbids and
                # take the first one whose entry path matches a
                # sequence position.
                seq = sio.get_sequence(seq_station, seq_name, tag_path)
                if not seq:
                    continue
                # Build an O(1) path → index lookup for this sequence
                # (cheap; episode lists are typically <500 entries).
                ep_index_by_path = {ep.fpath: i for i, ep in enumerate(seq.episodes)}
                # Walk ALL dbids: a STACK block airs several
                # consecutive episodes, and the cursor must advance
                # past the LAST of them (pre-2026-09-24 this broke on
                # the first match, under-advancing stacked shows).
                aired_run = []
                mine = entries_by_station.get(row["station"], {})
                for dbid in item["dbids"]:
                    entry = mine.get(dbid)
                    if entry is None:
                        continue
                    candidate_paths = [
                        getattr(entry, "realpath", None),
                        getattr(entry, "path", None),
                    ]
                    for cp in candidate_paths:
                        if cp and cp in ep_index_by_path:
                            aired_run.append(ep_index_by_path[cp])
                            break
                if not aired_run:
                    # The content ids didn't resolve (a lookup failing
                    # past the 48 h deferral, a row whose ids are gone):
                    # the plan names the files that aired — read the
                    # episodes from it so the advance isn't lost (wide
                    # review 2026-10-01).
                    aired_run = _plan_episode_run(row, ep_index_by_path)
                if not aired_run:
                    # Episode that aired isn't in the current sequence
                    # episode list (e.g. file removed between gen and
                    # airtime). Skip the advance — leave current_index
                    # alone so generation still picks the "next-up"
                    # the next time around.
                    continue
                key = (seq_station, seq_name, tag_path)
                tick_aired_run.setdefault(key, []).extend(aired_run)
            # Apply one advance per sequence, past the last episode aired.
            for (seq_station, seq_name, tag_path), aired_run in tick_aired_run.items():
                seq = sio.get_sequence(seq_station, seq_name, tag_path)
                if not seq:
                    continue
                new_idx = cursor_after_airing(
                    aired_run, seq.current_index, len(seq.episodes))
                aired_idx = aired_run[-1]
                if new_idx is not None:
                    sio.update_current_index(seq_station, seq_name, tag_path, new_idx)
                    seq_advances_total += 1
                    _log.debug(
                        "Sequence advance: %s/%s/%s current_index %d → %d "
                        "(aired ep idx %d)",
                        seq_station, seq_name, tag_path,
                        seq.current_index, new_idx, aired_idx,
                    )
        except Exception as e:
            seq_pass_failed = True
            _log.info(
                "Sequence advance pass failed — sequence-keyed blocks "
                "retry next tick so no advance is lost: %s", e,
            )
        # Whole-pass failure: every young sequence-keyed row defers so
        # no advance is lost — and since the bumps below skip deferred
        # rows, retries stay side-effect-clean.
        if seq_pass_failed:
            _defer_young_seq_rows(lambda item2, row2: True)

        # Group fetched entries by station so we can call the existing
        # per-station batch increment helper.
        for item in rows_with_dbids:
            row = item["row"]
            if row["id"] in retry_ids:
                continue   # deferred — no side effects this tick
            mine = entries_by_station.get(row["station"], {})
            for dbid in item["dbids"]:
                entry = mine.get(dbid)
                if entry is not None:
                    per_station_paths[row["station"]].append(entry)

        # The play counts (catalog, station_rotation, per-tag) and the
        # "credited" mark are written in ONE transaction (release review
        # 2026-12-04): committed separately, a crash or a stop between
        # the counts and the mark left the blocks uncredited, and the
        # next tick counted them a second time. Gathered here, written
        # together below; the reads (override lookups) stay outside.
        CatalogIO()   # (makes the catalog tables if missing)
        catalog_ops: list = []          # (station, path)
        catalog_per_station: Dict[str, int] = {}
        for station, entries in per_station_paths.items():
            for entry in entries:
                path = getattr(entry, "path", None)
                if not path:
                    continue
                catalog_ops.append((station, path))
                catalog_per_station[station] = (
                    catalog_per_station.get(station, 0) + 1)

        # Programming Overlay v1.5 — also bump station_rotation. For any
        # station that has uses_library=true (or that just has rows in
        # the library), increment (station, realpath) → play_count so
        # the picker can rotate fairly across episodes for THIS station.
        # This runs alongside the catalog count bump above, not instead
        # of it — during the transition both tables stay current. Once
        # all standard stations have migrated to library mode, the
        # catalog-count side becomes a no-op (those entries won't exist).
        rotation_ops: list = []         # (station, realpath)
        try:
            from krevon.library_io import LibraryIO
            LibraryIO()       # (makes station_rotation if missing)
            for station, entries in per_station_paths.items():
                for entry in entries:
                    realpath = getattr(entry, "realpath", None)
                    if not realpath:
                        # Old catalog rows might not have realpath
                        # populated; library-mode entries always do.
                        continue
                    rotation_ops.append((station, realpath))
        except Exception as e:
            _log.warning(
                "station_rotation pass failed (catalog credits still "
                "applied): %s", e,
            )
            rotation_ops = []

        # Programming Overlay: ALSO bump the per-tag play_count for any
        # block that came from an override pick (override_id != NULL).
        # This is what makes the override's tag-pool rotation work — a
        # movie that aired Friday at 8 PM as "Friday Night Movie" gets
        # its scifi_movies count incremented so the next Friday's pick
        # prefers other items in the pool.
        tag_ops: list = []              # (item_path, tag_name)
        try:
            from krevon.programming_io import ProgrammingIO
            prog = None  # lazy-init only if we have an override block
            for item in rows_with_dbids:
                row = item["row"]
                if row["id"] in retry_ids:
                    continue   # deferred — no side effects this tick
                ovr_id = row.get("override_id")
                if not ovr_id:
                    continue
                if prog is None:
                    prog = ProgrammingIO()
                # Look up the override to get its source_ref (tag name)
                ovr = _lookup_override_by_id(prog, ovr_id)
                if ovr is None:
                    _log.debug(
                        "Block %d had override_id=%s but override row "
                        "no longer exists (deleted? OK to skip tag bump)",
                        row["id"], ovr_id,
                    )
                    continue
                if ovr["source_type"] != "tag_pool":
                    continue
                tag_name = ovr["source_ref"]
                # Phase 3.5 (2026-05-10): if source_ref is a global_tags
                # UUID, the legacy `tag_assignments` table has no row
                # for it (UUIDs don't appear there) — bump is a no-op.
                # Per-path play counting still happens via the catalog
                # credit pass above (station_rotation), which the new
                # picker reads for LRU rotation. Skip the futile DB
                # call.
                from krevon.tag_resolver import is_uuid as _is_uuid
                if _is_uuid(tag_name):
                    continue
                # For each piece of catalog content in this block, bump
                # the per-tag play_count in tag_assignments.
                mine = entries_by_station.get(item["row"]["station"], {})
                for dbid in item["dbids"]:
                    entry = mine.get(dbid)
                    if entry is None:
                        continue
                    tag_ops.append((entry.path, tag_name))
        except Exception as e:
            _log.warning(
                "Programming overlay tag-credit pass failed (catalog "
                "credits still applied): %s", e,
            )
            tag_ops = []

        # Mark every selected block as credited — EXCEPT the deferred
        # set decided up top, before any side effect ran. Deferred
        # rows were skipped by the sequence pass, the catalog/rotation
        # bumps AND the tag bumps, so a retry tick replays them from
        # zero: no advance is ever lost and nothing double-bumps
        # (review 2026-09-27). Deferral is bounded to 48h so a
        # permanently unresolvable block can't spin forever.
        block_ids = [item["row"]["id"] for item in rows_with_dbids
                     if item["row"]["id"] not in retry_ids]
        bumped_total = 0
        rotation_bumps_total = 0
        tag_bumps_total = 0
        if catalog_ops or rotation_ops or tag_ops:
            # Retried as a whole on a busy database: a "database is
            # locked" rolls the transaction back, so a retry never
            # counts twice.
            done = _retry_busy(lambda: _write_credits(
                liq.db_path, catalog_ops, rotation_ops, tag_ops,
                block_ids, now))
            marked = done["marked"]
            bumped_total = sum(n for st, n in catalog_per_station.items()
                               if st not in done["catalog_failed"])
            rotation_bumps_total = done["rotation"]
            tag_bumps_total = done["tags"]
        else:
            # Nothing to count: only the mark, retried on a busy
            # database like the writes (release review 2026-12-04).
            marked = _retry_busy(lambda: liq.mark_blocks_credited(block_ids))
        if retry_ids:
            _log.info(
                "Air-time credit tick: deferred %d block(s) to the next "
                "tick (resolution incomplete)",
                len(retry_ids),
            )

        _log.info(
            "Air-time credit tick: %d block(s) credited "
            "(%d catalog count bumps across %d station(s); "
            "%d tag bumps; %d station_rotation bumps; "
            "%d sequence advances)",
            marked, bumped_total, len(per_station_paths),
            tag_bumps_total, rotation_bumps_total, seq_advances_total,
        )
        return marked


def _lookup_override_by_id(prog, override_id):
    """Helper for the credit agent — fetch a single override row by id.
    Lives outside ProgrammingIO because ProgrammingIO doesn't yet
    expose a single-id getter for slot overrides (CRUD lands in M3).
    Adds the helper here as a private to keep the agent self-contained
    until M3 supersedes it with a real method."""
    from krevon.db_util import connect_db
    with connect_db(prog.db_path) as connection:
        cursor = connection.cursor()
        cursor.execute(
            """SELECT id, station_name, source_type, source_ref
               FROM station_slot_overrides WHERE id = ?""",
            (override_id,),
        )
        row = cursor.fetchone()
        cursor.close()
    if not row:
        return None
    return {
        "id": row[0], "station_name": row[1],
        "source_type": row[2], "source_ref": row[3],
    }


# Module-level singleton ------------------------------------------------

# Mirrors the pattern in schedule_extender_agent / fleet_monitor — one
# global agent reachable from anywhere without threading a reference
# through every layer. Set by start_singleton() in headless_server.py.
_singleton: Optional[AirtimeCreditAgent] = None


def start_singleton() -> AirtimeCreditAgent:
    """Idempotent: returns the running singleton, starting it if needed."""
    global _singleton
    if _singleton is None:
        _singleton = AirtimeCreditAgent()
        _singleton.start()
    elif _singleton._thread is None or not _singleton._thread.is_alive():
        _singleton.start()
    return _singleton


def get_singleton() -> Optional[AirtimeCreditAgent]:
    """Returns the running singleton or None if start_singleton was
    never called."""
    return _singleton
