"""Every channel's schedule in memory, and the question a tuner asks
all day: what is on this channel now, and how far into it are we?

The schedules come from the database (LiquidAPI) when the first
LiquidManager is made and again on reload_schedules; all instances share
that one copy."""
import datetime
import json
import logging

from krevon.catalog import ShowCatalog
from krevon.liquid_api import LiquidAPI
from krevon.liquid_blocks import BlockPlanEntry, LiquidBlock
from krevon.sequence_api import SequenceAPI
from krevon.station_manager import StationManager

_log = logging.getLogger("liquid")

# Channels that have no block schedule: the Guide draws itself and a
# streaming channel plays its stream list.
_UNSCHEDULED = ("guide", "streaming")


class ScheduleQueryNotInBounds(Exception):
    """The time asked about is before or after the channel's schedule."""


class ScheduleNotFound(Exception):
    """The channel has no schedule at all."""


class PlayPoint:
    """Where to start playing: entry `index` of `plan`, `offset` seconds in."""

    def __init__(self, index, offset, plan, block_title="Unknown"):
        self.index = index
        self.offset = offset
        self.plan: list[BlockPlanEntry] = plan
        self.block_title = block_title

    def __str__(self):
        return "PlayPoint: title=%s index=%s offet=%s plan_len=%d" % (
            self.block_title, self.index, self.offset, len(self.plan))


def _open_schedule_db():
    # Looked up at call time (tests stand in for LiquidIO), and
    # liquid_io imports this module's neighbours, not the other way.
    from krevon.db_util import connect_db
    from krevon.liquid_io import LiquidIO
    return connect_db(LiquidIO().db_path)


def _feature_realpath(plan):
    """The absolute path of the episode a stored plan airs: its first
    feature entry, else its first entry; None if neither names a file."""
    path = None
    for entry in plan:
        if isinstance(entry, dict) and entry.get("content_type") == "feature":
            path = entry.get("path")
            break
    if not path and isinstance(plan[0], dict):
        path = plan[0].get("path")
    if not path:
        return None
    from krevon.media_path import local_path
    return local_path(path)


def _sequence_slot(start_time, key_json, plan_json):
    """(start_time, sequence_name, tag_path, realpath) for a stored row
    that airs a sequence episode, or None for anything else."""
    if not plan_json or not key_json:
        return None
    try:
        plan = json.loads(plan_json)
        key = json.loads(key_json) if isinstance(key_json, str) else key_json
    except Exception:  # noqa: BLE001 — an unreadable row is just skipped
        return None
    if not isinstance(plan, list) or not plan or not isinstance(key, dict):
        return None
    name, tag_path = key.get("sequence_name"), key.get("tag_path")
    if not (name and tag_path):
        return None
    realpath = _feature_realpath(plan)
    if not realpath:
        return None
    return (start_time, name, tag_path, realpath)


class LiquidManager(object):
    """The schedules of every channel, shared by all instances: each
    instance's __dict__ is the same dict, so loading once serves all."""

    _shared = {}
    station_configs = []

    def __init__(self):
        self.__dict__ = LiquidManager._shared
        if not self.__dict__.get("_loaded"):
            self._loaded = True
            self.reload_schedules()

    def reload_schedules(self):
        # The new map is built aside and swapped in with one assignment:
        # emptying it first left every channel unscheduled for the whole
        # refill (over 12 s on a player after the hourly sync), and a
        # block boundary or channel change in that window sat 45 s on
        # black (2026-10-01).
        stations = StationManager().stations
        fresh = {}
        for station in stations:
            if station["network_type"] in _UNSCHEDULED:
                continue
            blocks = LiquidAPI.get_blocks(station)
            fresh[station["network_name"]] = blocks
        self.station_configs = stations
        self.schedules = fresh

    def get_schedule_by_name(self, network_name):
        return self.schedules.get(network_name)

    def reset_schedule(self, station_config, force=False):
        """Delete a station's schedule and load the schedules again.

        The sequence cursors are not rewound: they only move when a block
        really airs, so after the delete they already point at the last
        episode that aired. `force` does nothing any more; callers still
        pass it."""
        if station_config["_has_schedule"]:
            from krevon import scheduler
            station_name = station_config["network_name"]
            # Under the station's lock, like every schedule writer: a
            # build running alongside would otherwise write blocks into
            # the schedule being deleted.
            with scheduler.station_lock(station_name):
                _log.info("Deleting schedules for %s", station_name)
                self._keep_sequence_slots(station_name)
                LiquidAPI.delete_blocks(station_config)
                self._forget_v2_state(station_name)
        self.reload_schedules()

    @staticmethod
    def _keep_sequence_slots(station_name):
        """Copy which episode each sequence slot held into
        liquid_blocks_shadow before the delete, so the next regenerate or
        Add Time (Reset and Add Time are two separate requests) gives the
        same slots the same episodes. A second Reset before that simply
        overwrites the copy."""
        try:
            with _open_schedule_db() as conn:
                cur = conn.cursor()
                rows = cur.execute(
                    "SELECT start_time, sequence_key, plan_json FROM liquid_blocks "
                    "WHERE station = ? AND sequence_key IS NOT NULL", (station_name,)).fetchall()
                kept = 0
                for row in rows:
                    slot = _sequence_slot(*row)
                    if slot is None:
                        continue
                    cur.execute(
                        "INSERT OR REPLACE INTO liquid_blocks_shadow "
                        "(station, start_time, sequence_name, tag_path, feature_realpath) "
                        "VALUES (?, ?, ?, ?, ?)", (station_name, *slot))
                    kept += 1
                conn.commit()
                cur.close()
            if kept:
                _log.info("  captured %d sequence-shadow rows for %s "
                          "(consumed by next regen/add_time)", kept, station_name)
        except Exception as e:  # noqa: BLE001
            _log.warning("shadow capture failed for %s (continuing — "
                         "next regen will seed from cursor): %s", station_name, e)

    @staticmethod
    def _forget_v2_state(station_name):
        """Drop the V2 scheduler's protection flags and its decision log
        for the station: left behind, they pointed at blocks that no
        longer exist and the next build looped on cancelling them
        (2026-05-06)."""
        try:
            with _open_schedule_db() as conn:
                cur = conn.cursor()
                cur.execute(
                    "UPDATE named_sequence SET cancellation_protected_realpath = NULL "
                    "WHERE station = ? AND cancellation_protected_realpath IS NOT NULL",
                    (station_name,))
                cleared = cur.rowcount
                cur.execute("DELETE FROM schedule_decisions WHERE station = ?", (station_name,))
                conn.commit()
                cur.close()
            if cleared:
                _log.info("  cleared %d Q5 protection flags for %s", cleared, station_name)
        except Exception as e:  # noqa: BLE001 — an older database may lack the column
            _log.debug("V2 protection wipe skipped: %s", e)

    def reset_sequences(self, station_config):
        """Rewind each sequence to the episode of its first future block
        (the server does this at start, so episodes scheduled but never
        aired are not skipped). Only ever backwards: a first future
        block further along than the cursor means the episodes between
        were never scheduled, and moving forward would lose them."""
        _log.info("Resetting sequences for %s", station_config["network_name"])
        catalog = ShowCatalog(station_config)
        blocks: list[LiquidBlock] = self.schedules[station_config["network_name"]]
        now = datetime.datetime.now()

        sequences = {}
        for seq in SequenceAPI.get_sequences_for_station(station_config):
            sequences.setdefault((seq.sequence_name, seq.tag_path), seq)

        done = set()
        for block in blocks:
            if not block.start_time > now or not block.sequence_key:
                continue
            name = block.sequence_key["sequence_name"]
            tag_path = block.sequence_key["tag_path"]
            seq = sequences.get((name, tag_path))
            if not seq or (name, tag_path) in done:
                continue
            done.add((name, tag_path))
            # Library stations keep sequence episodes by absolute path;
            # folder stations by the media path.
            # A V2 stack's content is a list: its first entry is the
            # episode. Before, .path on the list raised and ended the
            # rewind for the whole station (release review 2026-12-04).
            content = block.content
            if isinstance(content, (list, tuple)):
                content = content[0] if content else None
            episode = (getattr(content, "realpath", None)
                       or getattr(content, "path", None))
            if not episode:
                continue
            try:
                paths = [ep.fpath for ep in seq.episodes]
                if paths.index(episode) > seq.current_index and seq.current_index < len(paths):
                    continue
            except (ValueError, AttributeError):
                pass
            SequenceAPI.reset_by_episode_path(station_config, name, tag_path, episode)

        catalog._write_catalog()

    def get_extents(self, network_name):
        """(first block's start, last block's end), or (None, None) when
        the channel has no blocks or no schedule at all — the callers
        (the summary routes, the agents, tuning) all treat both the
        same."""
        blocks = self.schedules.get(network_name)
        if not blocks:
            return (None, None)
        return (blocks[0].start_time, blocks[-1].end_time)

    def _extents_json(self, network_name):
        start, end = self.get_extents(network_name)
        return {"network_id": network_name,
                "start": start.isoformat() if start else None,
                "end": end.isoformat() if end else None}

    def get_summary_json(self, network_name=None):
        if network_name:
            return self._extents_json(network_name)
        return [self._extents_json(name) for name in self.schedules]

    def get_programming_block(self, network_name, when):
        start, end = self.get_extents(network_name)
        if start is None or end is None:
            raise ScheduleNotFound(f"Schedule doesn't exist for {network_name}")
        if start > when or end < when:
            raise ScheduleQueryNotInBounds(
                f"Query for {network_name} programming at {when} failes because "
                f"schedule is from {start} to {end}")
        # Each block owns [start, end): at the exact boundary the NEW
        # block answers, and a tune-in there starts it from frame 0.
        # (Owning both ends picked the old block, whose plan had nothing
        # left, so the tune failed and retried into the wrong block.)
        for block in self.schedules[network_name]:
            if block.start_time <= when < block.end_time:
                return block
        return None

    def _build_stream_point(self, station_conf, when):
        """A streaming channel plays its stream list from the top."""
        plan = [BlockPlanEntry(stream["url"], 0, stream["duration"], is_stream=True,
                               content_type="stream",
                               media_type=stream.get("media_type", "video"))
                for stream in station_conf["streams"]]
        return PlayPoint(0, 0, plan)

    def get_play_point(self, network_name, when):
        conf = StationManager().station_by_name(network_name)
        if conf["network_type"] == "streaming":
            return self._build_stream_point(conf, when)

        block: LiquidBlock = self.get_programming_block(network_name, when)
        entry_start = block.start_time
        for index, entry in enumerate(block.plan):
            entry_end = entry_start + datetime.timedelta(seconds=entry.duration)
            if entry_end > when:
                return PlayPoint(index, (when - entry_start).total_seconds(),
                                 block.plan, block.title)
            entry_start = entry_end
        if not block.plan:
            return None          # nothing at all to play; the caller copes
        # `when` is past the plan's summed end but still inside the
        # block (float drift over many entries): play the last entry's
        # final moment rather than failing the tune.
        last = len(block.plan) - 1
        tail = max(0.0, float(block.plan[last].duration) - 0.1)
        return PlayPoint(last, tail, block.plan, block.title)
