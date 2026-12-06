"""Reading a station's week grid: conf[<day name>][<hour as text>] is a
slot, and a slot's "tags" say what plays in it."""
import copy
import logging
import math
import random
from datetime import datetime
from typing import Optional

from krevon import timings

_log = logging.getLogger("Krevon.slot_reader")

_MISSING_DAY = ("smooth_tags: station %r is missing day %r — treating as empty. "
                "Repair the station's schedule in the portal to restore that day.")


class SlotReader:
    # get_slot and get_tag_from_slot are called as SlotReader.x(...) for
    # every slot of every day a schedule is built for. Left as plain
    # functions (no staticmethod wrapper) because the wrapper's lookup is
    # a measurable share of their cost.

    def get_slot(conf: dict, when: datetime) -> Optional[dict]:
        """The slot covering `when` (the config's own dict), or None.
        Hours are keyed without padding: "6", not "06"."""
        day_name = timings.DAYS[when.weekday()]
        hour = str(when.hour)
        if day_name in conf and hour in conf[day_name]:
            return conf[day_name][hour]
        return None

    def get_tag_from_slot(slot, when: datetime):
        """The tag that plays at `when` in this slot.

        A list of tags shares the hour out in equal whole-minute pieces
        (two tags: :00 and :30), and the minutes left over at the end of
        the hour go to the last tag. With random_tags set, any one of the
        list is picked instead."""
        if not slot or "tags" not in slot:
            return None
        tags = slot["tags"]
        if type(tags) is not list:
            return tags
        if "random_tags" in slot and slot["random_tags"]:
            return random.choice(tags)
        count = len(tags)
        piece = math.floor(when.minute / math.floor(60 / count))
        return tags[piece] if piece < count else tags[-1]

    @staticmethod
    def smooth_tags(conf: dict) -> dict:
        """A copy of the config where every slot marked "continued" carries
        the tags of the last slot before it that had tags, walking each
        day in broadcast order (6 AM first) and on into the next day.

        A day missing from the config, which a partly edited station can
        end up with, is warned about and treated as empty: one broken
        station must not stop the master or a TV from starting."""
        result = copy.deepcopy(conf)
        station = conf.get("network_name", "<unknown>")
        # Taken from the original config, not the copy, so a continued
        # slot gets the very value the tagged slot holds.
        source = None
        for day_name in timings.DAYS:
            grid = conf.get(day_name)
            if grid is None:
                _log.warning(_MISSING_DAY, station, day_name)
                result.setdefault(day_name, {})
                continue
            for hour in map(str, timings.OPERATING_HOURS):
                if hour not in grid:
                    continue
                slot = grid[hour]
                if "tags" in slot:
                    source = slot
                elif "continued" in slot and slot["continued"]:
                    # A continued slot before any tagged one fails here
                    # (source is None), as it always has.
                    result[day_name][hour]["tags"] = source["tags"]
        return result
