"""A sequence: the episodes of a show in the order a station plays them,
and the cursor that says which one is next. SequenceIO stores them."""
import math
import os
from typing import Iterable


class SequenceEntry:
    """One episode of a sequence, by file path."""

    def __init__(self, fpath: "str | os.PathLike"):
        # Paths may arrive as pathlib objects; the database holds text.
        self.fpath = f"{fpath}"

    def __str__(self) -> str:
        return "SequenceEntry(fpath=" + self.fpath + ")"


class NamedSequence:
    def __init__(self, station_name: str, sequence_name: str, tag_path: str,
                 start_perc: float, end_perc: float, current_index: int,
                 file_list: Iterable):
        # (station, sequence name, tag) is the sequence's identity.
        self.station_name, self.sequence_name, self.tag_path = (
            station_name, sequence_name, tag_path)
        # The part of the list a station plays, as fractions of its
        # length (sequence_start / sequence_end in the config).
        self.start_perc, self.end_perc = start_perc, end_perc
        # Index of the next episode to air.
        self.current_index: int = current_index
        self.episodes: list = []
        self.populate(file_list)

    def __str__(self) -> str:
        return (f"NamedSequence(station={self.station_name}, sequence={self.sequence_name}, "
                f"tag={self.tag_path}, start={self.start_perc}, end={self.end_perc}, "
                f"index={self.current_index})")

    def populate(self, file_list: Iterable) -> None:
        """Take the episodes exactly in the order given.

        Ordering is the caller's job: library stations hand over files
        sorted by season, episode and path, so S01E01 is index 0. Sorting
        here by path once undid that and new sequences began wherever
        "Pilot ..." or "Season1/" happened to sort (2026-05-03)."""
        self.episodes = list(map(SequenceEntry, file_list))
        count = len(self.episodes)
        self.start_index = math.floor(count * self.start_perc)
        self.end_index = math.floor(count * self.end_perc)
