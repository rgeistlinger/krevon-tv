"""What the rest of Krevon asks of a station's catalog: its entries,
search, lookups by id / path / tag, and the manual metadata and TMDB
overrides.

Two kinds of station answer differently. A station with
``uses_library`` takes its programmes from the shared library
(library_entries), adapted to look like catalog entries; any other
station has its own rows in catalog_entries (CatalogIO). Callers never
need to know which.
"""
from typing import Optional

from krevon.catalog_io import CatalogIO


def _catalog_io():
    return CatalogIO()


class CatalogAPI:
    @staticmethod
    def _entries_for(network_name):
        """Every entry of the named station, from whichever store it uses."""
        if network_name and CatalogAPI._station_uses_library(network_name):
            return CatalogAPI._all_library_entries_adapted()
        return _catalog_io().get_catalog_entries(network_name)

    @staticmethod
    def get_summary(station_config):
        """Entry count and total running time (seconds) for the
        dashboard. Library stations report the whole library — the
        catalog_entries table is empty for them."""
        name = station_config.get("network_name")
        entries = CatalogAPI._entries_for(name)
        return {
            "network_name": name,
            "entry_count": len(entries),
            # Entries without a known length count as nothing.
            "total_duration": sum(e.duration for e in entries if e.duration),
        }

    @staticmethod
    def delete_catalog(station_config):
        """Drop the station's own catalog rows (not library rows)."""
        _catalog_io().delete_all_entries_for_station(station_config["network_name"])

    @staticmethod
    def upsert_catalog(station_config, entries):
        """Insert new entries or update existing ones without deleting the
        catalog first.  Existing row IDs are preserved, so schedule blocks
        whose content_json references those IDs remain valid after a
        rebuild."""
        _catalog_io().upsert_catalog_entries(station_config["network_name"], entries)

    @staticmethod
    def search_entries(station_config, query: str):
        """Entries whose title, path or tag contains ``query`` (any case).
        A blank query on a library station returns everything."""
        name = station_config.get("network_name")
        if not (name and CatalogAPI._station_uses_library(name)):
            return _catalog_io().search_catalog_entries(name, query)
        everything = CatalogAPI._all_library_entries_adapted()
        needle = (query or "").strip().lower()
        if not needle:
            return everything

        def mentions_needle(entry):
            return any(needle in (getattr(entry, field, "") or "").lower()
                       for field in ("title", "path", "tag"))
        return [e for e in everything if mentions_needle(e)]

    @staticmethod
    def get_entries(station_config):
        """Every entry of the station. The admin Browse Catalog tab and
        the cross-station search show library stations' programmes this
        way too."""
        return CatalogAPI._entries_for(station_config.get("network_name"))

    @staticmethod
    def get_by_tag(station_config, tag):
        """The station's own catalog rows carrying ``tag`` (sign-off and
        off-air clips are found this way)."""
        return _catalog_io().get_by_tag(station_config["network_name"], tag)

    @staticmethod
    def get_by_path(station_config, path):
        """The entry for one file. Library stations store the file's real
        path in sequences and schedule blocks, so they look in the library
        first; the station's own rows are the fallback for a station that
        is only part-way moved to the library."""
        name = station_config.get("network_name")
        if name and CatalogAPI._station_uses_library(name):
            try:
                from krevon.library_io import LibraryIO
                from krevon.catalog import ShowCatalog
                row = LibraryIO().get_entry_by_realpath(path)
                if row is not None:
                    return ShowCatalog._library_row_to_catalog_entry(row, {})
            except Exception:
                pass
        return _catalog_io().get_entry_by_path(name, path)

    @staticmethod
    def get_entry_by_id(entry_id, *, station_name: Optional[str] = None):
        """Resolve a content dbid (from liquid_blocks.content_json) to
        a CatalogEntry-shaped object.

        v1.5 dispatch: if `station_name` is provided AND that station
        has `uses_library=true`, the dbid is interpreted as a
        `library_entries.id`; otherwise it's a `catalog_entries.id`.
        Without `station_name`, default to catalog_entries with a
        library fallback — keeps backward-compatible behavior for old
        callers but surfaces library content if present.

        Knowing the station avoids the `catalog_entries.id` ↔
        `library_entries.id` collision risk: each station's blocks
        unambiguously reference one table or the other based on the
        station's mode at generation time.
        """
        if station_name and CatalogAPI._station_uses_library(station_name):
            entry = CatalogAPI._library_entry_by_id(entry_id)
            if entry is not None:
                return entry
            # Fall through to catalog if library miss — defensive,
            # in case migration hasn't fully populated yet.
        entry = _catalog_io().entry_by_id(entry_id)
        if entry is not None:
            return entry
        # Last-resort library lookup (no station context).
        return CatalogAPI._library_entry_by_id(entry_id)

    @staticmethod
    def get_entries_by_ids(entry_ids: list[int],
                           *, station_name: Optional[str] = None,
                           strict: bool = False) -> dict:
        """Batch lookup. Same dispatch rules as get_entry_by_id.

        `strict=False` (default): a failing legacy-catalog leg
        degrades to partial results — right for the guide, which
        renders with less metadata rather than 500ing. `strict=True`:
        the CatalogIO exception propagates — required by the
        airtime-credit agent, whose transient-failure deferral keys
        off the raise (review 2026-09-27: the silent degrade was
        marking blocks credited with their advances lost)."""
        result: dict = {}
        if not entry_ids:
            return result
        if station_name and CatalogAPI._station_uses_library(station_name):
            # Library-first, in batches over one connection (one lookup
            # per id opened 52,000 connections in a schedule reload —
            # minutes on Windows, 2026-11-29).
            result.update(CatalogAPI._library_entries_by_ids(entry_ids, strict=strict))
            # Anything missed → catalog fallback. A fallback lookup
            # must never take the whole response down (2026-09-27:
            # transient sqlite 'unable to open database file' under a
            # request burst 500'd the guide 112 times in a minute) —
            # degrade to whatever resolved and let the caller render.
            missing = [eid for eid in entry_ids if eid not in result]
            if missing:
                try:
                    result.update(_catalog_io().entries_by_ids(missing))
                except Exception as e:  # noqa: BLE001
                    if strict:
                        raise
                    import logging
                    logging.getLogger("CATIO").info(
                        "legacy-catalog fallback unavailable for %d "
                        "id(s) (%s) — serving partial metadata",
                        len(missing), e)
            return result
        # Catalog-first (legacy default)
        try:
            result.update(_catalog_io().entries_by_ids(entry_ids))
        except Exception as e:  # noqa: BLE001
            if strict:
                raise
            import logging
            logging.getLogger("CATIO").info(
                "legacy-catalog lookup unavailable (%s) — falling "
                "through to library", e)
        missing = [eid for eid in entry_ids if eid not in result]
        if missing:
            result.update(CatalogAPI._library_entries_by_ids(missing, strict=strict))
        return result

    # --- v1.5 helpers ------------------------------------------------

    @staticmethod
    def _station_uses_library(station_name: str) -> bool:
        """Look up station's uses_library flag without importing the
        full StationManager into module load (StationManager has its
        own circular-import surface). Cached for hot-path callers."""
        try:
            from krevon.station_manager import StationManager
            for s in StationManager().stations:
                if s.get("network_name") == station_name:
                    return bool(s.get("uses_library"))
        except Exception:
            pass
        return False

    # Process-wide cache for the (expensive) full-library adaptation.
    # Adapter parses JSON per row + builds CatalogEntry objects; with
    # ~12k rows that's ~700ms of pure Python work. Called once per
    # `uses_library` station per /summary build (6+ stations on a
    # typical deployment → up to 6 walks per call → ~4s). Caching
    # collapses those to one walk every TTL window; admin surfaces
    # see at most a few-second lag on library changes which is well
    # within their already-existing /summary cache window.
    _LIB_ADAPTED_TTL_SECONDS = 30.0
    _lib_adapted_cache: list = []
    _lib_adapted_at: float = 0.0

    @staticmethod
    def _all_library_entries_adapted() -> list:
        """Return every library_entries row adapted to a CatalogEntry-
        shaped object.

        Used by the library-aware variants of `get_entries`,
        `search_entries`, and `get_summary` so admin surfaces
        (`/summary/catalogs`, the per-station Browse Catalog tab,
        cross-station `/catalogs/search`) render library content for
        uses_library stations instead of returning empty after the
        catalog_entries cleanup.

        Note: this returns the full library — every uses_library
        station sees the same row set. The slot-config-aware
        "which library rows is THIS station actually scheduled to
        consume" filter lives in `ShowCatalog._load_from_library`
        and isn't replicated here. For admin browse / summary
        purposes the full library is the right answer; for scheduling
        the existing per-station ShowCatalog path is.

        Result cached for `_LIB_ADAPTED_TTL_SECONDS` (30s) to keep
        /summary recompute and other admin endpoints from re-parsing
        the entire library multiple times per request.
        """
        import time as _time
        now = _time.monotonic()
        if CatalogAPI._lib_adapted_cache and (now - CatalogAPI._lib_adapted_at) < CatalogAPI._LIB_ADAPTED_TTL_SECONDS:
            return CatalogAPI._lib_adapted_cache
        try:
            from krevon.library_io import LibraryIO
            from krevon.catalog import ShowCatalog
            rows = LibraryIO().list_entries(limit=0)
            adapted = [
                ShowCatalog._library_row_to_catalog_entry(r, {})
                for r in rows
            ]
            CatalogAPI._lib_adapted_cache = adapted
            CatalogAPI._lib_adapted_at = now
            return adapted
        except Exception:
            return []

    @staticmethod
    def _library_entries_by_ids(entry_ids, strict: bool = False) -> dict:
        """Batch form of _library_entry_by_id: {id: CatalogEntry} for the
        ids that exist. One connection, 500 ids a query. ``strict`` as
        there: a failed lookup raises instead of reading as "none found"."""
        ids = []
        for eid in entry_ids:
            try:
                ids.append(int(eid))
            except (TypeError, ValueError):
                continue
        found: dict = {}
        if not ids:
            return found
        try:
            from krevon.library_io import LibraryIO
            from krevon.db_util import connect_db
            from krevon.catalog import ShowCatalog
            import sqlite3 as _sqlite3
            io = LibraryIO()
            rows = []
            with connect_db(io.db_path) as connection:
                connection.row_factory = _sqlite3.Row
                cursor = connection.cursor()
                for i in range(0, len(ids), 500):
                    chunk = ids[i:i + 500]
                    cursor.execute(
                        "SELECT * FROM library_entries WHERE id IN (%s)"
                        % ",".join("?" * len(chunk)), chunk)
                    rows.extend(cursor.fetchall())
                cursor.close()
            wanted = {}
            for eid in entry_ids:
                try:
                    wanted.setdefault(int(eid), []).append(eid)
                except (TypeError, ValueError):
                    pass
            for row in rows:
                entry = ShowCatalog._library_row_to_catalog_entry(dict(row), {})
                for key in wanted.get(int(row["id"]), []):
                    found[key] = entry
            return found
        except Exception:
            if strict:
                raise
            return found

    @staticmethod
    def _library_entry_by_id(entry_id, strict: bool = False):
        """Fetch a library_entries row by id and adapt it to a
        CatalogEntry-shaped object using the same row→CE adapter
        ShowCatalog uses for library-mode loads.

        `strict`: a failed lookup (database busy / unopenable) raises
        instead of reading as "no such entry". The credit agent needs
        the difference: "not found" during a hiccup marked a film as
        aired with its rotation bump lost, so the picker still saw it
        as never played (review 2026-10-03)."""
        try:
            from krevon.library_io import LibraryIO
            from krevon.db_util import connect_db
            import sqlite3 as _sqlite3
            io = LibraryIO()
            with connect_db(io.db_path) as connection:
                connection.row_factory = _sqlite3.Row
                cursor = connection.cursor()
                cursor.execute("SELECT * FROM library_entries WHERE id = ?", (int(entry_id),))
                row = cursor.fetchone()
                cursor.close()
            if not row:
                return None
            from krevon.catalog import ShowCatalog
            return ShowCatalog._library_row_to_catalog_entry(dict(row), {})
        except Exception:
            if strict:
                raise
            return None
    

    # ------------------------------------------------------------------
    # Manual metadata override helpers. All keyed by realpath so one
    # edit applies to every station that references the same physical
    # file.

    @staticmethod
    def get_metadata_override(realpath: str):
        return _catalog_io().get_metadata_override(realpath)

    @staticmethod
    def get_all_overrides() -> dict:
        """Return every override keyed by realpath. Not station-scoped -
        the enricher uses this to apply overrides globally during build."""
        return _catalog_io().get_all_overrides()

    @staticmethod
    def put_metadata_override(realpath: str, fields: dict):
        return _catalog_io().put_metadata_override(realpath, fields)

    @staticmethod
    def delete_metadata_override(realpath: str):
        return _catalog_io().delete_metadata_override(realpath)

    @staticmethod
    def update_entry_metadata(dbid: int, fields: dict):
        """Single-row catalog_entries update by dbid. Used when we only
        have a dbid in hand; prefer update_entries_by_realpath for
        cascading across stations."""
        return _catalog_io().update_entry_metadata_fields(dbid, fields)

    @staticmethod
    def update_entries_by_realpath(realpath: str, fields: dict) -> int:
        """Cascade a metadata update to every catalog_entries row that
        points at the given physical file. This is how a manual override
        on one station's entry becomes visible on every other station
        that references the same file. Returns the number of catalog
        rows affected."""
        return _catalog_io().update_entries_by_realpath(realpath, fields)

    # ------------------------------------------------------------------
    # Show-level TMDB override helpers. Keyed by show_dir (the folder
    # that contains a show's episode files). One override pins the TMDB
    # show ID for every episode in that folder, permanently, across all
    # future rebuilds and enrichment runs.

    @staticmethod
    def get_all_show_tmdb_overrides() -> dict:
        """Return all overrides as a dict keyed by show_dir.
        Loaded once per enrichment run so a single DB call covers
        every show."""
        return _catalog_io().get_all_show_tmdb_overrides()

    @staticmethod
    def put_show_tmdb_override(
        show_dir: str, tmdb_show_id: int, show_title: str = None
    ):
        _catalog_io().put_show_tmdb_override(show_dir, tmdb_show_id, show_title)

    @staticmethod
    def delete_show_tmdb_override(show_dir: str):
        _catalog_io().delete_show_tmdb_override(show_dir)

    @staticmethod
    def list_show_tmdb_overrides() -> list:
        return _catalog_io().list_show_tmdb_overrides()

    @staticmethod
    def clear_show_metadata(show_dir: str) -> int:
        return _catalog_io().clear_show_metadata(show_dir)

    @staticmethod
    def delete_show_entries(show_dir: str) -> int:
        return _catalog_io().delete_show_entries(show_dir)

    # ------------------------------------------------------------------
    # Path-prefix TMDB override helpers. Used for the "sequence chain
    # folder" pattern — files physically inside a parent show's folder
    # that should be tagged as a DIFFERENT TMDB show (e.g. Crusade
    # files under Babylon_5/S06). See
    # backlog/library_card_collision.md for the full design.

    @staticmethod
    def get_all_path_tmdb_overrides() -> dict:
        return _catalog_io().get_all_path_tmdb_overrides()

    @staticmethod
    def put_path_tmdb_override(
        path_prefix: str, tmdb_show_id: int, show_title: str = None
    ):
        _catalog_io().put_path_tmdb_override(path_prefix, tmdb_show_id, show_title)

    @staticmethod
    def delete_path_tmdb_override(path_prefix: str) -> int:
        return _catalog_io().delete_path_tmdb_override(path_prefix)

    @staticmethod
    def list_path_tmdb_overrides() -> list:
        return _catalog_io().list_path_tmdb_overrides()
