"""The file cache and chapter store, each call on its own short connection.

Building one creates the tables (db_schema does that at every start);
the legacy content-folder catalog build fills file_meta through
scan_file_cache, and the schedule builder reads a show's chapters and
breaks back with get_chapters / get_breaks.
"""
from __future__ import annotations

import logging
from contextlib import closing

from krevon.db_util import connect_db
from krevon.fluid_statements import FluidStatements
from krevon.media_processor import MediaProcessor
from krevon.station_manager import StationManager


class FluidBuilder:
    def __init__(self, db_path=None):
        # No path means the configured database, the usual case.
        self.db_path = StationManager().server_conf["db_path"] if db_path is None else db_path
        self._l = logging.getLogger("FLUID")
        with closing(connect_db(self.db_path)) as connection:
            FluidStatements.init_db(connection)
            connection.commit()

    def _connection(self):
        # Closed, not committed, on the way out: every statement helper
        # commits its own writes.
        return closing(connect_db(self.db_path))

    def scan_file_cache(self, content_dir, media_filter="video"):
        """Cache the length of every media file under content_dir that is
        new or changed since it was last cached."""
        with self._connection() as connection:
            self._l.info("Fluid file cache scan - reading %s with media_filter=%s", content_dir, media_filter)
            found = MediaProcessor.rich_find_media(content_dir, media_filter)
            self._l.info("Comparing cache against %s files", len(found))
            FluidStatements.iterate_file_entries(connection, found)
            self._l.info("Checking file meta for stale entries.")

    def check_file_cache(self, full_path):
        with self._connection() as connection:
            return FluidStatements.check_file_cache(connection, full_path)

    def get_breaks(self, full_path):
        with self._connection() as connection:
            return FluidStatements.get_break_points(connection, full_path)

    def get_chapters(self, full_path):
        with self._connection() as connection:
            return FluidStatements.get_chapter_points(connection, full_path)

    def scan_chapters_for_entries(self, entries):
        """Read the declared chapters of every entry never looked at
        before. The result is stored even when empty ([]), so a file
        without chapters is not probed again on the next build."""
        with self._connection() as connection:
            for entry in entries:
                realpath = getattr(entry, "realpath", None)
                if not realpath:
                    continue
                seen = connection.execute(
                    "SELECT path FROM chapter_points WHERE path=?", (realpath,)).fetchone()
                if seen:
                    continue
                chapters = MediaProcessor.chapter_detect(realpath, entry.duration)
                FluidStatements.add_chapter_points(connection, realpath, chapters if chapters else [])
                if chapters:
                    self._l.info("Added %s chapters for %s", len(chapters), realpath)
            connection.commit()
