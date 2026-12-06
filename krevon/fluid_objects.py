"""One row of the file_meta cache: a media file's length and tags, and
the size and modification time that tell whether it changed since."""
from __future__ import annotations

import datetime
from typing import Optional


class FileRepoEntry:
    def __init__(self, db_row=None):
        if db_row:
            self.from_db_row(db_row)
            return
        self.path: Optional[str] = None
        self.duration: float = 0.0
        self.size: int = 0
        self.first_added: Optional[datetime.datetime] = None
        self.last_mod: Optional[datetime.datetime] = None
        self.last_checked: Optional[datetime.datetime] = None
        # The file_meta column is last_updated; the attribute has always
        # been spelled this way and code outside reads it.
        self.last_updates: Optional[datetime.datetime] = None
        self.meta = ""
        self.media_type = "video"

    def from_db_row(self, row) -> None:
        """Fill in from a file_meta row: nine columns, or the eight that
        rows had before media_type existed (those are video)."""
        values = tuple(row)
        if len(values) == 9:
            columns, media_type = values[:8], values[8]
        else:
            columns, media_type = values, "video"
        (self.path, self.duration, self.size, self.first_added, self.last_mod,
         self.last_checked, self.last_updates, self.meta) = columns
        self.media_type = media_type

    def to_db_row(self) -> tuple:
        """The first eight file_meta columns (media_type is added by the
        caller, which knows it from the file's extension)."""
        return (self.path, self.duration, self.size, self.first_added, self.last_mod,
                self.last_checked, self.last_updates, self.meta)

    def to_stat_check(self) -> tuple:
        """What "unchanged" means for the cache: same path, size and mtime."""
        return (self.path, self.size, self.last_mod)

    def __eq__(self, other) -> bool:
        return self.to_stat_check() == other.to_stat_check()

    def __str__(self) -> str:
        return f"Path:{self.path}, Dur:{self.duration}, Sz:{self.size}, Mod:{self.last_mod}"
