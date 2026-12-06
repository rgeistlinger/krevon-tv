"""
Genre catalog — maps genre names → lists of show tags + optional color.

Source of truth (post Phase 3b migration, 2026-05-10): the
`global_tags` SQLite table on master, where genres are stored as
rows with `is_genre=1`. Memberships are `tag_ref` rules in
`global_tag_membership_rules` pointing at the matching system tag
(one per show — system tags are name-keyed by `derived_tag`).

Backwards-compatibility path: if the DB has zero `is_genre=1` rows
(pre-migration installs, slaves that never ran the migration), this
class falls back to reading `confs/genres.json` from disk — exactly
the behaviour shipped before Phase 3b. Master writes the file out
on every `replace_all()` so players syncing via `/system/confs`
continue to see a fresh copy. No call-site changes needed across
liquid_schedule, catalog, library_post_scan, or guide_builder —
they all consume the same `is_genre / shows_in / color_for / all`
methods.

Schema (genres.json):

    {
      "sitcoms": {
        "shows": ["Cheers", "Frasier", "Friends"],
        "color": "#FF6B9D"
      },
      "drama": {
        "shows": ["Sopranos"],
        "color": "#3B82F6"
      }
    }

Where this gets used:
  - liquid_schedule slot resolver: when a slot's tag is a genre name,
    expand to a random show in the genre. The chosen show's existing
    catalog rotation (by `count`) handles per-episode fairness.
  - Players' guide channels (Mac + Linux): color the grid cells based
    on the genre containing the block's tag.
  - Krevon Studio: admin UI for editing the file + color-coding the
    schedule editor's tag dropdown.

Backward-compatible: if confs/genres.json doesn't exist (or is empty
or malformed), every method here returns "no genres" — system behaves
exactly as it did before genres existed.
"""

import json
import logging
import os
import re
import threading
from typing import Optional

_log = logging.getLogger("Krevon.genres")

# Tag names Krevon uses internally for catalog-special concepts. Genre
# keys can't collide with these — would create ambiguity in the
# scheduler about whether to expand or not.
_RESERVED_TAG_NAMES = {"bumps", "commercials", "sign_off", "off_air", "content"}

# Hex color regex — accepts #RGB, #RRGGBB, #RRGGBBAA, case-insensitive.
_HEX_COLOR_RE = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})$")

# Shows already logged as being in several colored genres.
_told_colors: set = set()



class GenreSpec:
    """One genre entry. Built from genres.json after validation."""

    def __init__(self, name: str, shows: list[str], color: Optional[str]):
        self.name = name
        self.shows = list(shows)
        self.color = color

    def to_dict(self) -> dict:
        out: dict = {"shows": list(self.shows)}
        if self.color:
            out["color"] = self.color
        return out

    def __repr__(self) -> str:
        return f"GenreSpec(name={self.name!r}, shows={self.shows!r}, color={self.color!r})"


class GenreCatalog:
    """In-memory cache of confs/genres.json with lookup helpers.

    Process-wide singleton accessed via class methods. Thread-safe for
    concurrent reads (loader uses a lock during reload). Reload is
    triggered explicitly — `GenreCatalog.reload()` after a Studio
    write so callers see the latest data without restarting master.
    """

    _lock = threading.Lock()
    _genres: dict[str, GenreSpec] = {}
    _loaded = False
    _path = os.path.join("confs", "genres.json")
    # `db_backed` records which source last hydrated the cache.
    # True ⇒ global_tags supplied data ⇒ writes go through DB
    # (and also export to disk for player sync compatibility).
    # False ⇒ legacy file-only mode (pre-migration installs, slaves).
    _db_backed: bool = False
    # mtime of the file at last successful load. None until the first
    # load. Used by _ensure_loaded() to detect on-disk changes (e.g.
    # /system/sync-from-master rewriting the file) and auto-reload
    # without requiring an explicit reload() call. Mirrors the Mac
    # player's GenreCatalog.swift behavior — both clients now stay
    # consistent with the file even if the in-process Studio /
    # /system/genres PUT path is bypassed (the common case for sync).
    _loaded_mtime: Optional[float] = None

    # ------------------------------------------------------------------
    # Loading
    # ------------------------------------------------------------------

    @classmethod
    def reload(cls) -> None:
        """Refresh the in-memory cache. Tries the DB first; if no
        `is_genre=1` rows exist, falls back to `confs/genres.json`
        (legacy + slave path). Logs every reject so the user can
        see what got dropped."""
        with cls._lock:
            cls._genres = {}
            cls._loaded = True
            cls._db_backed = False

            # ---- Path 1: DB-backed (post-migration, master) ----
            db_loaded = cls._reload_from_db_locked()
            if db_loaded:
                cls._db_backed = True
                # File mtime no longer authoritative when DB is the
                # source. Stash the current value so the auto-reload
                # mtime check still works for legacy fallback paths
                # (e.g. if the DB later returns 0 rows we'd flip back
                # to file mode).
                try:
                    cls._loaded_mtime = (
                        os.stat(cls._path).st_mtime_ns
                        if os.path.isfile(cls._path) else None
                    )
                except OSError:
                    cls._loaded_mtime = None
                _log.info(
                    "loaded %d genre(s) from global_tags: %s",
                    len(cls._genres), sorted(cls._genres.keys()),
                )
                return

            # ---- Path 2: file-backed (legacy / slave / pre-migration) ----
            if not os.path.isfile(cls._path):
                _log.info("genres.json not found at %s — no genres loaded", cls._path)
                cls._loaded_mtime = None
                return
            try:
                # Capture mtime BEFORE reading so a write that races
                # with us is detected on the next access (we'd see a
                # newer mtime than the one we just stored). Worst
                # case: we re-read the same file once. Better than
                # missing an update.
                # Use st_mtime_ns (int) not getmtime() (float). Float
                # mtimes can drift in the last few bits across NFS /
                # different filesystems / Python<->C round-trips, which
                # would falsely invalidate the cache (or worse, miss a
                # real update where the float happens to round equal).
                # st_mtime_ns is the kernel's exact int — comparison is
                # reliable across surfaces.
                cls._loaded_mtime = os.stat(cls._path).st_mtime_ns
                with open(cls._path, "r", encoding="utf-8") as f:
                    data = json.load(f)
            except (OSError, json.JSONDecodeError) as e:
                _log.warning("genres.json malformed or unreadable, ignoring: %s", e)
                return
            if not isinstance(data, dict):
                _log.warning("genres.json must be an object at top level, got %s — ignoring", type(data).__name__)
                return
            for raw_name, raw_spec in data.items():
                spec = cls._build_spec(raw_name, raw_spec)
                if spec is not None:
                    cls._genres[spec.name] = spec
            _log.info("loaded %d genre(s) from %s: %s",
                      len(cls._genres), cls._path, sorted(cls._genres.keys()))

    @classmethod
    def _reload_from_db_locked(cls) -> bool:
        """Hydrate `_genres` from `global_tags WHERE is_genre=1`.
        Returns True if at least one genre row was found (caller flips
        `_db_backed=True`); False if the table is empty / unreachable
        so the caller falls through to the file path. Caller MUST
        already hold `_lock`."""
        try:
            from krevon.db_util import connect_db
            from krevon.station_manager import StationManager
            db_path = StationManager().server_conf["db_path"]
        except Exception as e:  # noqa: BLE001
            # No StationManager / no DB path: never the case on master,
            # but tooling that imports genres.py outside the server
            # context (smoke tests, ad-hoc scripts) hits this. Fall
            # through to file-mode silently.
            _log.debug("genres: DB context unavailable (%s) — file mode", e)
            return False
        try:
            import sqlite3
            with connect_db(db_path) as conn:
                conn.row_factory = sqlite3.Row
                cur = conn.cursor()
                # Schema may not exist (legacy DB without Phase 2
                # migration applied yet). Probe first.
                cur.execute(
                    "SELECT name FROM sqlite_master "
                    " WHERE type='table' AND name='global_tags'"
                )
                if cur.fetchone() is None:
                    cur.close()
                    return False
                cur.execute(
                    "SELECT id, name, color FROM global_tags "
                    " WHERE is_genre = 1 ORDER BY name"
                )
                genre_rows = cur.fetchall()
                if not genre_rows:
                    cur.close()
                    return False
                # Resolve membership in one pass: for each genre,
                # tag_ref rules point at system_tag UUIDs; look up
                # the target tag's name to expose as a "show".
                # show_ref / static_item / folder_ref rules are not
                # part of the legacy genre contract and are ignored
                # here (they're still queryable via the Tags page).
                cur.execute(
                    "SELECT r.tag_id, t.name AS show_name "
                    "  FROM global_tag_membership_rules r "
                    "  JOIN global_tags t ON t.id = r.ref_value "
                    " WHERE r.rule_type = 'tag_ref' "
                    "   AND r.tag_id IN ("
                    "         SELECT id FROM global_tags WHERE is_genre = 1)"
                )
                shows_by_genre: dict[str, list[str]] = {}
                for r in cur.fetchall():
                    shows_by_genre.setdefault(r["tag_id"], []).append(r["show_name"])
                cur.close()
                for r in genre_rows:
                    name = r["name"]
                    color = r["color"]
                    shows = sorted(shows_by_genre.get(r["id"], []))
                    cls._genres[name] = GenreSpec(
                        name=name, shows=shows, color=color,
                    )
                return True
        except Exception as e:  # noqa: BLE001
            _log.warning("genres: DB read failed (%s) — falling back to file", e)
            return False

    @classmethod
    def _build_spec(cls, raw_name, raw_spec) -> Optional[GenreSpec]:
        """Validate + construct a GenreSpec, or None if rejected."""
        if not isinstance(raw_name, str) or not raw_name.strip():
            _log.warning("genres.json: skipping entry with non-string/empty key (%r)", raw_name)
            return None
        name = raw_name.strip()
        if name.lower() in _RESERVED_TAG_NAMES:
            _log.warning("genres.json: rejecting reserved name '%s' as a genre key", name)
            return None
        # Tolerate the shorthand `"name": ["Show1", "Show2"]` too — older
        # docs hint at it and it's a tiny ergonomic win.
        if isinstance(raw_spec, list):
            raw_spec = {"shows": raw_spec}
        if not isinstance(raw_spec, dict):
            _log.warning("genres.json: '%s' value must be object or list, got %s — skipping",
                         name, type(raw_spec).__name__)
            return None
        shows_raw = raw_spec.get("shows", [])
        if not isinstance(shows_raw, list):
            _log.warning("genres.json: '%s'.shows must be a list, got %s — treating as empty",
                         name, type(shows_raw).__name__)
            shows_raw = []
        shows: list[str] = []
        for item in shows_raw:
            if isinstance(item, str) and item.strip():
                shows.append(item.strip())
            else:
                _log.warning("genres.json: '%s' shows entry %r is not a non-empty string — skipping",
                             name, item)
        color = raw_spec.get("color")
        if color is not None:
            if not isinstance(color, str) or not _HEX_COLOR_RE.match(color):
                _log.warning("genres.json: '%s'.color %r is not a valid hex color — dropping",
                             name, color)
                color = None
        return GenreSpec(name=name, shows=shows, color=color)

    @classmethod
    def _ensure_loaded(cls) -> None:
        """Reload from disk if the file's mtime advanced since the
        last load (or if we've never loaded). Caller can be the
        scheduler resolver, the GET /system/genres endpoint, or the
        guide cell-coloring code — all benefit from this auto-reload
        because the sync endpoint rewrites genres.json on disk
        without any in-process notification.

        Mirrors the Mac player's `ensureFresh` behavior. One stat
        per call is cheap (sub-millisecond).
        """
        if not cls._loaded:
            cls.reload()
            return
        # In DB-backed mode the file mtime is no longer the truth
        # signal — the cache is invalidated by replace_all() instead.
        # We DO still reload on every access if a previous probe
        # came up empty (so a freshly-migrated DB starts being
        # picked up without an explicit reload call).
        if cls._db_backed:
            return
        # File-backed: detect on-disk changes via mtime (sync writes
        # genres.json and we'd miss them otherwise).
        try:
            current_mtime = os.stat(cls._path).st_mtime_ns if os.path.isfile(cls._path) else None
        except OSError:
            current_mtime = None
        if current_mtime != cls._loaded_mtime:
            cls.reload()

    # ------------------------------------------------------------------
    # Read API
    # ------------------------------------------------------------------

    @classmethod
    def all(cls) -> dict[str, GenreSpec]:
        """Snapshot of every loaded genre, keyed by name."""
        cls._ensure_loaded()
        return dict(cls._genres)

    @classmethod
    def _coerce_to_name(cls, tag: Optional[str]) -> Optional[str]:
        """Phase 3.5 (2026-05-10): runtime callers may hand us a tag
        UUID where they previously passed a tag NAME (post day_block
        rewrite). Resolve UUIDs to their canonical name via
        tag_resolver so the rest of this module can keep treating
        keys as names. Name-shaped input passes through unchanged.

        Returns None for empty / non-string input. Returns the
        original string when resolver lookup fails (might still be
        a legitimate genre key the cache simply doesn't know about
        in DB-backed mode where global_tags has the row but the
        cache is stale; downstream `tag in _genres` will then
        decide)."""
        if not tag or not isinstance(tag, str):
            return None
        try:
            from krevon.tag_resolver import is_uuid, to_name
        except Exception:  # noqa: BLE001
            return tag
        if not is_uuid(tag):
            return tag
        resolved = to_name(tag)
        return resolved if resolved is not None else tag

    @classmethod
    def is_genre(cls, tag: str) -> bool:
        """True if `tag` matches a known genre — accepts either the
        legacy name string or a global_tags UUID (Phase 3.5).
        Name comparison is case-sensitive (genre keys are stored
        as-typed; users should use consistent casing in genres.json
        + slot configs)."""
        cls._ensure_loaded()
        name = cls._coerce_to_name(tag)
        return name in cls._genres if name is not None else False

    @classmethod
    def shows_in(cls, genre: str) -> list[str]:
        """List of show tags belonging to `genre`. Accepts genre
        identifier as name OR UUID (Phase 3.5). Empty list if
        unknown / no shows configured."""
        cls._ensure_loaded()
        name = cls._coerce_to_name(genre)
        if name is None:
            return []
        spec = cls._genres.get(name)
        return list(spec.shows) if spec else []

    @classmethod
    def color_for(cls, tag: str) -> Optional[str]:
        """Hex color string for `tag`. Accepts name or UUID (Phase
        3.5). Lookup order:
          1. If tag is itself a genre → that genre's color.
          2. Else, find the first COLORED genre (alphabetically by
             name) whose shows list contains tag → that color.
             Uncolored genres are skipped — they're "grouping
             buckets" (e.g. saturday_morning) that intentionally
             don't compete for visual ownership of a show.
          3. None if no match (caller uses default color).

        Alphabetical ordering makes the tie-break deterministic
        across processes / restarts and matches the Mac player's
        GenreCatalog.swift, so the color a show gets in the master
        guide-data and the color it gets in the player's grid
        always agree. A show in two colored genres takes the first one's
        color; the log says so once per show."""
        cls._ensure_loaded()
        name = cls._coerce_to_name(tag)
        if name is None:
            return None
        if name in cls._genres:
            return cls._genres[name].color
        winner: Optional[GenreSpec] = None
        also_in: list[str] = []
        for gname in sorted(cls._genres.keys()):
            spec = cls._genres[gname]
            if spec.color and name in spec.shows:
                if winner is None:
                    winner = spec
                else:
                    also_in.append(gname)
        if also_in and winner is not None and name not in _told_colors:
            # A show in two colored genres is a normal library (Buffy is
            # drama, horror and scifi): said once per show, as INFO — it
            # was a WARNING on every Guide build and print (2026-12-01).
            _told_colors.add(name)
            _log.info(
                "show '%s' is in multiple colored genres — keeping color from '%s', ignoring %s",
                name, winner.name, also_in,
            )
        return winner.color if winner else None

    @classmethod
    def sweep_against_library(cls, known_tags: set) -> dict:
        """Remove any show entries in genres.json whose tag isn't in
        `known_tags`. Preserves the genre itself (name + color) even
        if its shows list becomes empty — users spent effort setting
        up the grouping, we don't want to discard that when a folder
        temporarily disappears.

        `known_tags` should be the full set of distinct derived_tag
        values currently present in library_entries (from the library
        scanner's latest pass).

        Returns a dict `{genre_name: [removed_show_1, removed_show_2...]}`
        so callers can surface what was swept. Empty dict when
        nothing changed.

        Idempotent — re-running after a sweep with the same inputs
        is a cheap no-op that returns {}.
        """
        cls._ensure_loaded()
        removed_by_genre: dict = {}
        with cls._lock:
            if not cls._genres:
                return {}
            changed = False
            for name, spec in list(cls._genres.items()):
                kept = [s for s in spec.shows if s in known_tags]
                dropped = [s for s in spec.shows if s not in known_tags]
                if dropped:
                    removed_by_genre[name] = dropped
                    spec.shows = kept
                    changed = True
                    _log.info(
                        "genre sweep: removed %d stale show(s) from '%s': %s",
                        len(dropped), name, dropped,
                    )
            if not changed:
                return {}
            # Persist the pruned state back. replace_all routes to DB
            # vs file based on the cache's source. We have to release
            # the lock first because replace_all calls reload() which
            # re-takes the lock.
            current = {n: s.to_dict() for n, s in cls._genres.items()}
        try:
            cls.replace_all(current)
        except Exception as e:  # noqa: BLE001
            _log.warning("genre sweep: replace_all failed (changes stayed in-memory): %s", e)
        return removed_by_genre

    # ------------------------------------------------------------------
    # Write API (used by /system/genres PUT in the API layer)
    # ------------------------------------------------------------------

    @classmethod
    def replace_all(cls, raw_dict: dict) -> dict:
        """Validate + write a new genre catalog. Returns the in-memory
        snapshot post-reload so the API layer can echo it back to
        the caller.

        Behaviour depends on which source `reload()` last hydrated
        from:
          - DB-backed (post-migration master): writes through to
            `global_tags` + `global_tag_membership_rules` in a single
            transaction, then ALSO writes `genres.json` as a derived
            export (so /system/confs sync to players keeps working).
          - File-backed (legacy / slave): writes `genres.json` only,
            same atomic temp+rename behaviour as before.

        Per-entry validation is permissive — bad entries get logged
        and dropped, valid ones land. A wrong top-level type raises
        ValueError (caller maps to 400)."""
        if not isinstance(raw_dict, dict):
            raise ValueError(f"genres payload must be an object, got {type(raw_dict).__name__}")
        # Round-trip through _build_spec so what we persist matches
        # what the in-memory cache will hold (drops invalid entries).
        clean: dict = {}
        for raw_name, raw_spec in raw_dict.items():
            spec = cls._build_spec(raw_name, raw_spec)
            if spec is not None:
                clean[spec.name] = spec.to_dict()

        # Force a hydrate so we know which mode we're in.
        cls._ensure_loaded()

        if cls._db_backed:
            cls._replace_all_db(clean)

        # Always export the file (derived state for player sync, OR
        # canonical state in file-backed mode).
        cls._write_file(clean)

        cls.reload()
        return {name: spec.to_dict() for name, spec in cls.all().items()}

    @classmethod
    def _write_file(cls, clean: dict) -> None:
        """Atomic temp+rename write of `genres.json`."""
        os.makedirs(os.path.dirname(cls._path) or ".", exist_ok=True)
        tmp_path = cls._path + ".tmp"
        with open(tmp_path, "w", encoding="utf-8", newline="\n") as f:
            json.dump(clean, f, indent=2, sort_keys=True)
            f.write("\n")
        os.replace(tmp_path, cls._path)

    @classmethod
    def _replace_all_db(cls, clean: dict) -> None:
        """Reconcile `global_tags` (is_genre=1 rows) + their tag_ref
        rules to match `clean`. Single transaction: drop genres no
        longer present, upsert genres in payload (color refresh),
        rebuild their tag_ref rules from the `shows` lists by
        looking up each show name → its system_tag UUID.

        Shows whose names don't match any existing tag are logged
        and skipped — same as the file-mode permissive behaviour for
        bad entries. Operators see warnings; a later scan promoting
        new system tags will let them re-add."""
        from krevon.db_util import connect_db
        from krevon.station_manager import StationManager
        import sqlite3
        import uuid as _uuid

        db_path = StationManager().server_conf["db_path"]
        with connect_db(db_path) as conn:
            conn.row_factory = sqlite3.Row
            cur = conn.cursor()

            # Explicit BEGIN IMMEDIATE so the writer lock is acquired
            # up front rather than at first-DML. Without this the
            # delete + upsert + rules-rebuild runs under an
            # implicitly-started DEFERRED transaction, which means a
            # concurrent writer could BEGIN IMMEDIATE between our
            # initial reads and our first DML and beat us to the lock.
            # WAL readers see a consistent snapshot either way (this is
            # NOT a read-isolation fix — the existing code is already
            # snapshot-isolated under Python's auto-transaction
            # management), but acquiring the lock up front makes the
            # genre rewrite deterministic vs other writers.
            # (Code review 2026-05-13 P1 #7.)
            cur.execute("BEGIN IMMEDIATE")

            # Snapshot existing genre rows so we know what to delete
            # vs update.
            cur.execute(
                "SELECT id, name FROM global_tags WHERE is_genre = 1"
            )
            existing = {r["name"]: r["id"] for r in cur.fetchall()}

            # Resolve all referenced show names to tag UUIDs in one
            # query so we don't fan out N selects per genre.
            wanted_show_names: set[str] = set()
            for spec in clean.values():
                for show in spec.get("shows", []):
                    wanted_show_names.add(show)
            show_uuid_by_name: dict[str, str] = {}
            if wanted_show_names:
                placeholders = ",".join("?" * len(wanted_show_names))
                cur.execute(
                    f"SELECT id, name FROM global_tags "
                    f" WHERE name IN ({placeholders})",
                    tuple(wanted_show_names),
                )
                for r in cur.fetchall():
                    # If multiple tags share a name (legacy + system),
                    # prefer the first hit by name ordering — UNIQUE
                    # index on (name, COALESCE(station_name,'')) means
                    # at most one global-scoped tag per name anyway.
                    show_uuid_by_name.setdefault(r["name"], r["id"])

            # 1) Delete genres no longer in payload. Membership rules
            #    cascade via FK ON DELETE CASCADE.
            for name, gid in existing.items():
                if name not in clean:
                    cur.execute(
                        "DELETE FROM global_tags WHERE id = ?",
                        (gid,),
                    )
                    _log.info("genre %r removed via replace_all", name)

            # 2) Upsert each genre + rebuild its tag_ref rules.
            for name, spec_dict in clean.items():
                color = spec_dict.get("color")
                shows = spec_dict.get("shows", [])
                tag_id = existing.get(name)
                if tag_id is None:
                    tag_id = str(_uuid.uuid4())
                    cur.execute(
                        "INSERT INTO global_tags "
                        "  (id, name, color, is_system, is_genre, "
                        "   description) "
                        "VALUES (?, ?, ?, 0, 1, ?)",
                        (tag_id, name, color,
                         "Created via Genres page."),
                    )
                else:
                    cur.execute(
                        "UPDATE global_tags "
                        "   SET color = ?, "
                        "       updated_at = CURRENT_TIMESTAMP "
                        " WHERE id = ?",
                        (color, tag_id),
                    )
                # Rebuild tag_ref rules: drop existing tag_refs,
                # insert new ones. Other rule types (static_item,
                # folder_ref) on this genre tag, if any, are
                # preserved — this method is the genres-page surface
                # only.
                cur.execute(
                    "DELETE FROM global_tag_membership_rules "
                    " WHERE tag_id = ? AND rule_type = 'tag_ref'",
                    (tag_id,),
                )
                for show in shows:
                    show_uuid = show_uuid_by_name.get(show)
                    if show_uuid is None:
                        _log.warning(
                            "genre %r: show %r has no matching tag in "
                            "global_tags — skipping. Re-scan the library "
                            "to auto-promote a system tag, or create the "
                            "tag manually via the Tags page.",
                            name, show,
                        )
                        continue
                    if show_uuid == tag_id:
                        # User somehow listed the genre as its own show.
                        # The cycle-prevention check in TagsIO would
                        # catch this; surface with a clearer warning.
                        _log.warning(
                            "genre %r references itself as a show — "
                            "skipping (would create a tag_ref cycle)",
                            name,
                        )
                        continue
                    cur.execute(
                        "INSERT INTO global_tag_membership_rules "
                        "  (id, tag_id, rule_type, ref_value) "
                        "VALUES (?, ?, 'tag_ref', ?)",
                        (str(_uuid.uuid4()), tag_id, show_uuid),
                    )
            cur.close()
            conn.commit()
