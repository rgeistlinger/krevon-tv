"""CatalogEntry: one playable clip as the scheduler sees it.

Catalog building makes these from files (MediaProcessor) and from
library rows, catalog_io stores them in catalog_entries and reads them
back with from_db_row, and the /catalogs API serves toJSON(). The
attribute names are read all over the scheduler; the toJSON() keys and
the stored hints are formats other code and stored rows depend on.
"""
from __future__ import annotations

import json
import os
from typing import Any, Optional

from krevon import schedule_hint


class MatchingContentNotFound(Exception):
    """No clip in the catalog fits what the slot asks for."""


class NoFillerContentFound(Exception):
    """No commercial or bump is short enough to fill the gap."""


# The ten TMDB/enrichment columns that follow the first thirteen in a
# current catalog_entries row, in column order. All may be NULL.
_METADATA_FIELDS = (
    "show_title", "season_number", "episode_number", "episode_title", "episode_overview",
    "episode_air_date", "episode_still_path", "tmdb_show_id", "metadata_source",
    "metadata_fetched_at",
)

# realpath, content_type and media_type for rows written before those
# columns existed.
_OLD_ROW_TAIL = (None, "feature", "video")
# The widths catalog_entries rows have had: 10 columns, then realpath (11),
# content_type (12), media_type (13), then the ten metadata columns (23).
_LATER_WIDTHS = (11, 12, 13, 23)

# The /catalogs API dict starts with these attributes as they are.
_API_HEAD = ("dbid", "path", "title", "duration", "tag", "count", "content_type", "media_type")


class CatalogEntry:
    def __init__(self, path: str, duration: float, tag: str, hints: Optional[list] = None,
                 count: int = 0, content_type: str = "feature", media_type: str = "video"):
        self.path, self.realpath = path, None
        # The file name without its extension; the guide uses the parsed
        # show title or display_title() instead where it has one.
        self.title = os.path.basename(os.path.splitext(path)[0])
        self.duration, self.tag, self.count = duration, tag, count
        self.hints = [] if hints is None else hints
        self.content_type, self.media_type = content_type, media_type
        # Known once the entry has been stored.
        self.station = self.dbid = None
        self.created_at = self.updated_at = None
        # Episode metadata the enricher fills in from TMDB (or the file
        # name) for features with a season/episode; None otherwise.
        # metadata_source is "tmdb", "filename" or None.
        self.show_title = self.season_number = self.episode_number = None
        self.episode_title = self.episode_overview = self.episode_air_date = None
        self.episode_still_path = self.tmdb_show_id = None
        self.metadata_source = self.metadata_fetched_at = None
        # The decade an entry belongs to, for era-matched commercials
        # (from the release year or air date; for a commercial, from
        # commercial_meta). None means any era. Set while the catalog is
        # built and never stored.
        self.era_decade = None

    def __str__(self) -> str:
        hint_names = [str(h) for h in self.hints]
        return f"{self.title:<20.20} | {self.tag:<10.10} | {self.duration:<8.1f} | {hint_names} | {self.path}"

    def display_title(self) -> str:
        """'Show - Episode' when the enricher found both, else the file title."""
        show, episode = self.show_title, self.episode_title
        return f"{show} - {episode}" if show and episode else self.title

    def toJSON(self) -> dict:
        """The entry as the /catalogs API serves it (key order included)."""
        out = {name: getattr(self, name) for name in _API_HEAD}
        out["hints"] = [h.toJSON() for h in self.hints]
        out["created_at"] = _timestamp_text(self.created_at)
        out["updated_at"] = _timestamp_text(self.updated_at)
        for name in _METADATA_FIELDS[:-1]:
            out[name] = getattr(self, name)
        out["metadata_fetched_at"] = _timestamp_text(self.metadata_fetched_at)
        out["display_title"] = self.display_title()
        return out

    @staticmethod
    def from_db_row(row) -> "CatalogEntry":
        """An entry from a catalog_entries row (SELECT *), whatever the age
        of the table. The stored title is not used: it is worked out from
        the path again. A row of any other width is a ValueError."""
        width = len(row)
        if width in _LATER_WIDTHS:
            core, later = row[:10], row[10:13] + _OLD_ROW_TAIL[width - 10:]
        else:
            core, later = row, _OLD_ROW_TAIL
        (dbid, station, path, _stored_title, duration, tag, count, hints_text,
         created, updated) = core
        realpath, content_type, media_type = later

        entry = CatalogEntry(path, duration, tag, [], count, content_type, media_type)
        entry.realpath, entry.dbid, entry.station = realpath, dbid, station
        entry.created_at, entry.updated_at = created, updated
        if width == 23:
            # The same order as _METADATA_FIELDS.
            (entry.show_title, entry.season_number, entry.episode_number, entry.episode_title,
             entry.episode_overview, entry.episode_air_date, entry.episode_still_path,
             entry.tmdb_show_id, entry.metadata_source, entry.metadata_fetched_at) = row[13:]
        if hints_text:
            entry.hints = _hints_from_column(hints_text)
        return entry


def _timestamp_text(value: Any) -> Optional[str]:
    # Set in Python these are datetimes; read from SQLite (no
    # PARSE_DECLTYPES on catalog_io's connections) they are already text.
    if value is None:
        return None
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value)


# How each stored hint type is turned back into its object, and the key
# holding its value.
_HINT_READERS = {
    "day_part": (schedule_hint.DayPartHint, "part"),
    "bump": (schedule_hint.BumpHint, "where"),
    "range": (schedule_hint.RangeHint, "range_string"),
    "quarter": (schedule_hint.QuarterHint, "quarter"),
    "month": (schedule_hint.MonthHint, "month"),
    "day_of_week": (schedule_hint.DayofWeekHint, "day"),
}


def _hints_from_column(text) -> list:
    """The hints column: a JSON list whose items are each the JSON text of
    one hint's toJSON(). An unknown or malformed item is skipped; an item
    that cannot be decoded at all drops every hint of the entry. The
    warnings go to standard output, as they always have."""
    if not text:
        return []
    hints = []
    try:
        items = json.loads(text)
        if not isinstance(items, list):
            return []
        for item_text in items:
            item = json.loads(item_text)
            if not (isinstance(item, dict) and "type" in item):
                print(f"Warning: Invalid hint format {item}. Skipping.")
                continue
            kind = item["type"]
            reader = _HINT_READERS.get(kind) if isinstance(kind, str) else None
            if reader is None:
                print(f"Warning: Unknown hint type {kind}. Skipping.")
                continue
            make, key = reader
            hints.append(make(item[key]))
    except (json.JSONDecodeError, TypeError) as e:
        print(f"Warning: Failed to decode hints from string '{text}'. Using empty hints list.")
        print(f"Error: {e}")
        return []
    return hints
