"""Top-level scheduler dispatch — pick V2 generator by network_type.

Replaces V1's `LiquidSchedule.generate_range` + `add_amount` outer
prep. Calls the appropriate V2 generator based on `network_type`.

Outer prep applied uniformly before any generator fires:
  1. **Hour-snap** `start_dt` down. Slot configs are hour-keyed
     (Sunday hour 14 = SG-1, etc.); a regen invoked mid-slot must
     backfill from the slot's natural start so its scheduled start
     time stays sacred. Snapping to schedule_increment only silently
     skips the front half of an in-progress slot. Seen
     2026-05-03 with a 2-hour SG-1 pilot block.
  2. **Extend-back** to swallow any in-progress block (block whose
     `start_time < start_dt < end_time`). The block is in the
     to-be-deleted window so we extend the window to include its
     start. Contract 2026-05-03: the schedule must always be
     correct no matter what; interrupting viewers on regen is
     acceptable. Skipped when `replace_existing=False` (caller is
     gap-filling, not replacing).

The leaf generators handle their own `replace_existing` semantics
(delete-in-range + generate, or generate-only). This module is
pure dispatch + outer-prep.

Public surface:
  generate_range(station_conf, start_dt, end_dt, replace_existing=True)
  add_amount(station_conf, amount: int)  — extend N more days

After V1 retirement (Phase D, 2026-05-11), these are THE entry
points. The old `LiquidSchedule(conf).generate_range(...)` /
`.add_amount(...)` pattern is dead.
"""

from __future__ import annotations

import datetime
import logging
import threading
from typing import Optional

_l = logging.getLogger("Krevon.scheduler_dispatch")

# One generation per station at a time (wide review 2026-10-01, S10).
# The extender, Add Time, the Build page, override regens and Lineup
# rebuilds all write the same station's liquid_blocks; two at once
# read the same tail or wipe each other's window, and the second
# waited on SQLite's writer lock until it failed. Re-entrant: a regen
# re-lays the rest of the schedule (the sequence ripple) on the same
# thread.
_station_locks: dict = {}
_station_locks_guard = threading.Lock()


def station_lock(name: Optional[str]) -> "threading.RLock":
    with _station_locks_guard:
        return _station_locks.setdefault(name or "", threading.RLock())


def generate_range(
    station_conf: dict,
    start_dt: datetime.datetime,
    end_dt: datetime.datetime,
    replace_existing: bool = True,
    _sequence_anchor: str = "schedule",
    _ripple: bool = True,
) -> Optional[dict]:
    from krevon import player_command_queue as _pcq
    _pcq.generation_started()
    try:
        with station_lock(station_conf.get("network_name")):
            return _generate_range(station_conf, start_dt, end_dt,
                                   replace_existing, _sequence_anchor,
                                   _ripple)
    finally:
        _pcq.generation_finished()
        # Anything that changes the next few hours changes what players
        # are about to air: tell them to pull it now (once per burst)
        # instead of at their hourly sync. In a `finally`: a regen that
        # dies part-way has still committed its first chunks and filled
        # the rest off-air; and not only replacing regens — a lapsed
        # schedule picked up again from "now" is new for the players too
        # (review 2026-10-03). The nightly extend starts weeks out and
        # doesn't trigger it.
        try:
            if start_dt <= (datetime.datetime.now()
                            + datetime.timedelta(hours=6)):
                _pcq.request_fleet_sync("schedule change")
        except Exception:  # noqa: BLE001 — never fail a regen on this
            pass


def _generate_range(
    station_conf: dict,
    start_dt: datetime.datetime,
    end_dt: datetime.datetime,
    replace_existing: bool,
    _sequence_anchor: str,
    _ripple: bool,
) -> Optional[dict]:
    """Generate schedule content for the given window.

    Dispatches by `station_conf["network_type"]`:
      standard        → `scheduler_v2.generator.generate_range_v2`
      playlist        → `scheduler_v2.playlist_generator.generate_playlist_range`
      guide / web / emulator / streaming / loop / weather → no-op
                       (return None)

    Applies hour-snap + extend-back to swallow in-progress block
    before dispatching (when `replace_existing=True`).

    Returns whatever the leaf generator returns (V2 standard returns
    a summary dict; playlist returns None). None for no-op station
    types.
    """
    network_type = station_conf.get("network_type", "standard")

    # No-op station types — return immediately so we don't waste the
    # outer-prep work. `loop` joined this list 2026-05-13 per the V1
    # retirement audit (P1 #42): commit 8f756a0 added `loop` to
    # `NO_SCHEDULE`, but the leaf dispatch below still routed loop
    # stations into `generate_range_v2`. Any caller that bypassed
    # `_has_schedule` (ad-hoc CLI, future code) would silently
    # re-acquire schedule rows on a loop station, re-triggering the
    # original "LiquidLoopBlock requires content" failure. Short-
    # circuit explicitly here.
    if network_type in ("guide", "web", "emulator", "streaming", "loop", "weather"):
        _l.debug(
            "generate_range: %s is %s — no schedule to generate",
            station_conf.get("network_name"), network_type,
        )
        return None

    # Outer prep: hour-snap + extend-back. Only applied when
    # replace_existing=True (otherwise the caller is gap-filling
    # an explicit window and we shouldn't move start_dt).
    if replace_existing:
        start_dt = start_dt.replace(minute=0, second=0, microsecond=0)
        start_dt = _extend_back_to_swallow_in_progress_block(
            station_conf, start_dt,
        )

    if network_type == "standard":
        from krevon.scheduler_v2.generator import generate_range_v2
        try:
            out = generate_range_v2(
                station_conf=station_conf,
                start_dt=start_dt,
                end_dt=end_dt,
                replace_existing=replace_existing,
                sequence_anchor=_sequence_anchor,
            )
        except Exception:
            if replace_existing:
                _fill_gaps_offair(station_conf.get("network_name"),
                                  start_dt, end_dt)
            raise
        if replace_existing and _ripple:
            _ripple_sequences_past(station_conf, end_dt)
        if replace_existing:
            _purge_coming_up(station_conf)
        return out

    if network_type == "playlist":
        from krevon.scheduler_v2.playlist_generator import (
            generate_playlist_range,
        )
        # Playlist generator wants the catalog passed explicitly
        # (for bump lookups). Lazy-construct so non-playlist paths
        # don't pay the cost.
        from krevon.catalog import ShowCatalog
        try:
            catalog = ShowCatalog(station_conf)
        except Exception as e:
            _l.warning(
                "playlist generate_range: ShowCatalog build failed "
                "for %s — proceeding without bumps: %s",
                station_conf.get("network_name"), e,
            )
            catalog = None
        out = generate_playlist_range(
            station_conf, start_dt, end_dt,
            replace_existing=replace_existing,
            catalog=catalog,
        )
        if replace_existing:
            _purge_coming_up(station_conf)
        return out

    # Unknown network_type → log at ERROR (was WARN) so a station-
    # config typo surfaces in monitoring. We still return None
    # rather than raising because the regen flow has to keep
    # processing the remaining stations — raising here would abort
    # the whole "regen all" loop on a single typo. (Code review
    # 2026-05-13 P2 #47, softer-than-suggested fix.)
    _l.error(
        "generate_range: unknown network_type %r on %s — skipping. "
        "Check the station's network_type field for a typo.",
        network_type, station_conf.get("network_name"),
    )
    return None


def _fill_gaps_offair(station_name: str, start_dt: datetime.datetime,
                      end_dt: datetime.datetime) -> int:
    """A regen that died part-way has committed its first chunks (see
    generator.REGEN_COMMIT_SECONDS) and wiped the rest of its window:
    fill the holes with off-air blocks, hour by hour, so nothing is left
    empty mid-schedule (the extender only grows the END) and the guide
    shows plainly what needs a re-run. Returns blocks written."""
    from krevon.db_util import connect_db
    from krevon.liquid_io import LiquidIO
    from krevon.scheduler_v2.generator import _persist_offair_block

    def _dt(v):
        return datetime.datetime.fromisoformat(v) if isinstance(v, str) else v
    n = 0
    try:
        with connect_db(LiquidIO().db_path) as conn:
            cur = conn.cursor()
            rows = cur.execute(
                "SELECT start_time, end_time FROM liquid_blocks "
                "WHERE station = ? AND end_time > ? AND start_time < ? "
                "ORDER BY start_time", (station_name, start_dt, end_dt)
            ).fetchall()
            t = start_dt
            gaps = []
            for a, b in rows:
                a, b = _dt(a), _dt(b)
                if a > t:
                    gaps.append((t, a))
                t = max(t, b)
            # The window's end is only a hole when the schedule goes on
            # after it; otherwise the extender carries on from the end.
            if t < end_dt and cur.execute(
                    "SELECT 1 FROM liquid_blocks WHERE station = ? "
                    "AND start_time >= ? LIMIT 1",
                    (station_name, end_dt)).fetchone():
                gaps.append((t, end_dt))
            for a, b in gaps:
                while a < b:
                    nxt = min(b, a.replace(minute=0, second=0, microsecond=0)
                              + datetime.timedelta(hours=1))
                    _persist_offair_block(cur, station_name, a,
                                          int((nxt - a).total_seconds()))
                    n += 1
                    a = nxt
            conn.commit()
    except Exception as e:  # noqa: BLE001
        _l.error("%s: could not fill the failed regen's gaps: %s",
                 station_name, e)
        return n
    if n:
        _l.error("%s: the regen failed part-way — %d off-air block(s) fill "
                 "%s → %s until it is re-run", station_name, n,
                 start_dt, end_dt)
    return n


def _sequence_breaks_at(station_name: str,
                        boundary: datetime.datetime) -> list:
    """Sequences whose first block at/after `boundary` is not the episode
    that follows their last block before it — a regen ending at
    `boundary` shifted their run (an override or overrun took a slot,
    so one fewer episode fit), and the blocks after it would skip one.
    [] when every run continues cleanly (the normal case)."""
    import json as _json
    from krevon.db_util import connect_db
    from krevon.liquid_io import LiquidIO
    from krevon.scheduler_v2.generator import _cursor_tag_name
    from krevon.scheduler_v2.sequence_reader import read_sequence_episodes
    from krevon.sequence_io import SequenceIO

    last_before: dict = {}
    first_after: dict = {}
    with connect_db(LiquidIO().db_path) as conn:
        rows = conn.execute(
            "SELECT start_time, content_json, sequence_key FROM liquid_blocks "
            "WHERE station = ? AND sequence_key IS NOT NULL "
            "ORDER BY start_time", (station_name,)).fetchall()
        b = boundary.isoformat(sep=" ")
        for start, cj, sk_raw in rows:
            try:
                sk = _json.loads(sk_raw) if isinstance(sk_raw, str) else sk_raw
                ids = _json.loads(cj) if isinstance(cj, str) else cj
            except (TypeError, ValueError):
                continue
            if not isinstance(sk, dict) or not sk.get("sequence_name") \
                    or not sk.get("tag_path"):
                continue
            ids = ids if isinstance(ids, list) else [ids]
            if not ids:
                continue
            key = (sk["sequence_name"], _cursor_tag_name(sk["tag_path"]))
            if str(start) < b:
                last_before[key] = ids[-1]
            elif key not in first_after:
                first_after[key] = ids[0]
        want = set(first_after.values()) | {
            last_before[k] for k in first_after if k in last_before}
        if not want:
            return []
        marks = ",".join("?" * len(want))
        rp = dict(conn.execute(
            f"SELECT id, realpath FROM library_entries WHERE id IN ({marks})",
            [int(i) for i in want]).fetchall())
    breaks = []
    sio = SequenceIO()
    for key, first_id in first_after.items():
        seq_name, tag = key
        seq = sio.get_sequence(station_name, seq_name, tag)
        if seq is None or not seq.episodes:
            continue
        idx = {ep.fpath: i for i, ep in enumerate(seq.episodes)}
        if rp.get(int(first_id)) not in idx:
            continue
        if key in last_before:
            last_i = idx.get(rp.get(int(last_before[key])))
            if last_i is None:
                continue
            cursor = (last_i + 1) % len(seq.episodes)
        else:
            # Nothing of this sequence left before the boundary (the
            # window's only slot was taken): next up is the stored
            # cursor — the episode that never aired (review).
            cursor = None
        nxt = read_sequence_episodes(
            station_name=station_name, sequence_name=seq_name, tag_path=tag,
            in_memory_cursor=cursor, max_count=1)
        if nxt and nxt[0].realpath != rp.get(int(first_id)):
            breaks.append(seq_name)
    return breaks


def _ripple_sequences_past(station_conf: dict,
                           boundary: datetime.datetime) -> None:
    """Sequence rule (2026-10-01): a show never skips an
    episode. When a regen window's runs no longer meet the blocks after
    it, those blocks are re-laid to the end of the schedule continuing
    from the new runs, so every displaced episode airs one slot later
    instead of vanishing. (The override path already regenerates to the
    tail; this covers the Build page's dated regens and anything else
    that ends mid-schedule.)"""
    name = station_conf.get("network_name")
    try:
        breaks = _sequence_breaks_at(name, boundary)
    except Exception as e:  # noqa: BLE001
        _l.info("sequence continuity check failed for %s: %s", name, e)
        return
    if not breaks:
        return
    from krevon.db_util import connect_db
    from krevon.liquid_io import LiquidIO
    with connect_db(LiquidIO().db_path) as conn:
        (tail,) = conn.execute(
            "SELECT MAX(end_time) FROM liquid_blocks WHERE station = ?",
            (name,)).fetchone()
    tail = (datetime.datetime.fromisoformat(tail)
            if isinstance(tail, str) else tail)
    if tail is None or tail <= boundary:
        return
    tail = min(tail, datetime.datetime.now() + datetime.timedelta(days=365))
    _l.info("%s: %s shifted at %s — re-laying the schedule to %s so no "
            "episode is skipped", name, ", ".join(sorted(set(breaks))),
            boundary, tail)
    generate_range(station_conf, boundary, tail, replace_existing=True,
                   _sequence_anchor="continue", _ripple=False)


def _purge_coming_up(station_conf: dict) -> None:
    """A regen changes what's on next, so the station's rendered "Coming
    Up Next" bumpers are stale: wipe them and the coming-up agent
    renders the new schedule's. Only the legacy build endpoint did this;
    rules rebuilds and override regens (everything since the Programming
    page) left this morning's cards advertising the old lineup (Toon TV,
    2026-09-30)."""
    try:
        from krevon import coming_up_bumper
        coming_up_bumper.purge_station_bumpers(
            station_conf.get("network_name") or "")
    except Exception as e:  # noqa: BLE001
        _l.info("coming-up purge after regen failed for %s: %s",
                station_conf.get("network_name"), e)


def add_amount(station_conf: dict, amount) -> Optional[dict]:
    """Extend a station's schedule by `amount` from where it ends —
    the end is read under the station's lock (see `station_lock`)."""
    with station_lock(station_conf.get("network_name")):
        return _add_amount(station_conf, amount)


def _add_amount(station_conf: dict, amount) -> Optional[dict]:
    """Extend a station's schedule by `amount`, starting where the
    existing schedule ends.

    `amount` accepts:
      - int → that many days
      - "day" → 1 day  (V1 string overload)
      - "week" → next-week boundary (V1 string overload — preserves
        legacy month/week alignment via `timings.next_week`)
      - "month" → next-month boundary (V1 string overload)

    Replaces V1's `LiquidSchedule.add_amount(amount)` /
    `_increment` path. Mirrors `_increment`'s shape: looks up the
    current end-of-schedule, computes the new window, calls
    `generate_range` with `replace_existing=False` (gap-fill).
    """
    from krevon import timings
    from krevon.liquid_io import LiquidIO
    from krevon.db_util import connect_db

    network_name = station_conf.get("network_name")
    db_path = LiquidIO().db_path
    with connect_db(db_path) as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT MAX(end_time) FROM liquid_blocks WHERE station = ?",
            (network_name,),
        )
        (row,) = cur.fetchone() or (None,)
        cur.close()

    if row:
        try:
            current_end = (
                datetime.datetime.fromisoformat(row)
                if isinstance(row, str) else row
            )
        except Exception:
            current_end = None
    else:
        current_end = None

    this_hour = datetime.datetime.now().replace(
        minute=0, second=0, microsecond=0)
    if current_end is None:
        # No existing schedule — start at the top of the current hour.
        current_end = this_hour
    elif current_end < this_hour:
        # A lapsed schedule (extender off, a failed generation, master
        # down): extending from the old end wrote blocks in the PAST,
        # which the credit agent credited on its next tick — every
        # sequence jumped past episodes nobody saw (wide review
        # 2026-10-01). Pick up from now instead.
        _l.info("add_amount: %s's schedule ended %s — extending from %s, "
                "not the past", network_name, current_end, this_hour)
        current_end = this_hour

    # An extension starts exactly where the schedule ends. The old
    # schedule_offset was added here (and only here): the generator then
    # rounded that start up to the next cell, leaving a hole at every
    # weekly seam that the boot audit reported as a gap. The generator
    # places the cells itself, so the offset is not applied.
    start_building = current_end

    # Translate amount → end_target.
    if isinstance(amount, int):
        end_target = start_building + datetime.timedelta(days=amount)
    elif amount == "day":
        end_target = start_building + datetime.timedelta(days=1)
    elif amount == "week":
        end_target = timings.next_week(start_building)
    elif amount == "month":
        end_target = timings.next_month(start_building)
    else:
        _l.warning(
            "add_amount: unrecognized amount %r for %s — skipping",
            amount, network_name,
        )
        return None

    return generate_range(
        station_conf,
        start_building,
        end_target,
        replace_existing=False,
    )


def _extend_back_to_swallow_in_progress_block(
    station_conf: dict,
    start_dt: datetime.datetime,
) -> datetime.datetime:
    """If a block already exists whose `start_time < start_dt <
    end_time`, return that block's `start_time` so the regen
    window covers it. Otherwise return `start_dt` unchanged.

    Per V1 contract: schedule integrity > viewer continuity.
    Regenerating mid-block re-creates that block from its natural
    start; the player will mid-cut. Cleaner than leaving a stub.
    """
    try:
        from krevon.liquid_io import LiquidIO
        from krevon.db_util import connect_db
        with connect_db(LiquidIO().db_path) as conn:
            cur = conn.cursor()
            cur.execute(
                "SELECT start_time FROM liquid_blocks "
                "WHERE station = ? AND start_time < ? AND end_time > ? "
                "ORDER BY start_time LIMIT 1",
                (station_conf["network_name"], start_dt, start_dt),
            )
            row = cur.fetchone()
            cur.close()
        if row and row[0]:
            ip_start = (
                datetime.datetime.fromisoformat(row[0])
                if isinstance(row[0], str) else row[0]
            )
            if ip_start < start_dt:
                _l.info(
                    "generate_range: extending start_dt %s → %s to swallow "
                    "in-progress block",
                    start_dt, ip_start,
                )
                return ip_start
    except Exception as e:
        _l.debug(
            "in-progress-block extension lookup failed (continuing "
            "with hour-snapped start_dt): %s", e,
        )
    return start_dt
