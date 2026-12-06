"""The schedule store, addressed by station config.

Every call opens its own LiquidIO (which holds no state worth keeping
between calls) and passes the station's network_name along.
"""
from typing import Optional

from krevon.liquid_io import LiquidIO


def _station(station_config: dict) -> str:
    return station_config["network_name"]


class LiquidAPI:

    @staticmethod
    def add_blocks(station_config: dict, blocks: list) -> None:
        LiquidIO().put_liquid_blocks(_station(station_config), blocks)

    @staticmethod
    def get_blocks(station_config: Optional[dict], start=None, end=None) -> Optional[list]:
        """All of a station's blocks, or those overlapping [start, end).

        With only one bound the range query cannot be used (its SQL
        compares against both ends, and a NULL comparison never matches),
        so every block is loaded and filtered here: from `start` keeps
        blocks still running after it, up to `end` keeps blocks that
        began before it. No config, no blocks: None."""
        if not station_config:
            return None
        station = _station(station_config)
        bounded_start, bounded_end = start is not None, end is not None
        if bounded_start and bounded_end:
            return LiquidIO().query_liquid_blocks(station, start, end)
        blocks = LiquidIO().get_liquid_blocks(station)
        if bounded_start:
            return [b for b in blocks if b.end_time and b.end_time > start]
        if bounded_end:
            return [b for b in blocks if b.start_time and b.start_time < end]
        return blocks

    @staticmethod
    def delete_blocks(station_config: dict) -> None:
        LiquidIO().delete_liquid_blocks(_station(station_config))

    @staticmethod
    def delete_blocks_in_range(station_config: dict, start_time, end_time) -> int:
        """Delete the blocks starting in [start_time, end_time); returns
        how many went."""
        station = _station(station_config)
        return LiquidIO().delete_liquid_blocks_in_range(station, start_time, end_time)

    @staticmethod
    def delete_block_at(station_config: dict, start_time, end_time):
        station = _station(station_config)
        return LiquidIO().delete_liquid_block_at(station, start_time, end_time)

    @staticmethod
    def search_blocks(station_config: dict, query: str) -> list:
        return LiquidIO().search_liquid_blocks(_station(station_config), query)

    @staticmethod
    def search_all_blocks(query: str) -> list:
        """Search every station's blocks."""
        store = LiquidIO()
        return store.search_all_liquid_blocks(query)
