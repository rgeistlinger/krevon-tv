"""Enrich catalog entries with TMDB TV metadata during catalog build.

The enricher ties the filename parser and the TMDB client together.
For each feature-content CatalogEntry passed in, it:

  1. Tries to parse (show, season, episode) from the file path.
  2. Looks up the show on TMDB (memoized - one search per show per build).
  3. Fetches the specific episode.
  4. Populates the entry's metadata fields in place.

A second pass then applies any manual overrides from the
catalog_metadata_overrides table on top of the TMDB-derived values.
Manual overrides always win and survive catalog rebuilds forever.

Entries that can't be parsed, aren't feature content, or fail any
lookup are left untouched. Nothing ever raises out of the enricher -
failures log a warning and fall through to filename-only titles,
which is the existing (pre-enrichment) behavior. The catalog build
never fails because of TMDB issues.
"""

import logging
import os
import re
from datetime import datetime, timezone
from typing import Iterable, List, Optional

from krevon.catalog_entry import CatalogEntry
from krevon.metadata.episode_parser import parse_episode_info
from krevon.metadata.tmdb_client import TMDBClient, ShowMatch


class CatalogEnricher:
    """Enriches CatalogEntry objects with TMDB TV metadata.

    Construct once per catalog build with a TMDBClient. The enricher
    is stateful - it caches show lookups across calls via the
    underlying client's in-memory memo. Call enrich_entry for each
    feature content entry, or enrich_entries for a whole list.
    """

    # Regex for directory names that look like a season folder so we
    # can walk up to the actual show root. Recognizes:
    #   Season 1, Season_2, Season-01, season1   (US convention)
    #   Series 1, Series_2                        (UK convention)
    #   S01, S1, s06                              (very common short form)
    #   01-Season 1, 01_Series 1                  (leading-number prefix)
    # The Babylon_5/S06/ case (Crusade as a B5 spinoff sharing the
    # parent folder) only buckets correctly at the show root if we
    # treat S06 as a season dir — this regex was originally too narrow
    # and broke the folder identity rule.
    _SEASON_DIR_RE = re.compile(
        r'^((season|series|s)[\s_\-]*\d+|\d+[\s_\-]+(season|series)[\s_\-]*\d+)$',
        re.IGNORECASE,
    )

    def __init__(self, tmdb_client: TMDBClient, show_overrides: dict = None,
                 folder_identities: dict = None,
                 path_overrides: dict = None):
        """
        ``folder_identities``: optional dict {show_dir → {'tmdb_show_id',
        'show_title'}} carrying the established show identity for each
        folder, derived from sibling rows in library_entries that have
        already been enriched (or pinned via show_tmdb_overrides).

        When set, this acts as a SECOND source of truth alongside
        show_overrides — files in a folder with an established identity
        cannot be silently cross-matched to an unrelated TMDB show by
        the filename text-search fallback. This implements the
        principle (2026-05-03) that the folder tag/enrichment wins and
        anything else has to be an explicit user override. The bug
        without it: 13 Crusade files inside Babylon_5/S06/ were mass-
        matched to JoJo's Bizarre Adventure because the filename
        triggered a fuzzy TMDB search that ignored what their siblings
        already established.

        The map is also USED AS A WRITE-THROUGH CACHE during the build:
        when find_show fires for a folder with no prior identity, the
        result is stashed here so subsequent files in the same folder
        inherit the same id (rather than each independently text-
        searching and possibly disagreeing).
        """
        self._client = tmdb_client
        self._show_overrides = show_overrides or {}
        self._folder_identities = dict(folder_identities or {})
        # Path-prefix overrides — used for the "sequence chain folder"
        # pattern where files inside a parent show's folder should be
        # tagged as a different show. Most specific (longest matching
        # prefix) wins, and these win over show_overrides /
        # folder_identities since they're the operator's explicit
        # intent. See backlog/library_card_collision.md.
        self._path_overrides = path_overrides or {}
        self._log = logging.getLogger("TMDB_ENRICH")
        self._stats = {
            "considered": 0,
            "parsed": 0,
            "path_override": 0,
            "show_override": 0,
            "show_hit": 0,
            "show_miss": 0,
            "episode_hit": 0,
            "episode_miss": 0,
            "folder_identity_hit": 0,
            "episode_skipped_show_mismatch": 0,
        }

    # Pull the season number out of a directory name like "S06",
    # "Season 3", "01-Series 1", etc. Used when an episode's TMDB
    # lookup fails but its parent dir name encodes the operator's
    # intended season bucket. Returns int or None.
    _SEASON_NUM_RE = re.compile(
        r'(?:season|series|s)[\s_\-]*(\d+)|^\d+[\s_\-]+(?:season|series)[\s_\-]*(\d+)',
        re.IGNORECASE,
    )

    def _with_overview(self, show: ShowMatch) -> ShowMatch:
        """The same show with TMDB's overview filled in (the operator's
        title and id kept). Unchanged when TMDB has none or fails."""
        try:
            full = self._client.get_show_by_id(int(show.tmdb_id))
        except Exception as e:  # noqa: BLE001
            self._log.debug("overview fetch for %s failed: %s", show.tmdb_id, e)
            return show
        if full is None or not full.overview:
            return show
        return ShowMatch(tmdb_id=show.tmdb_id, name=show.name or full.name,
                         original_name=show.original_name or full.original_name,
                         first_air_date=show.first_air_date or full.first_air_date,
                         popularity=show.popularity or full.popularity,
                         overview=full.overview)

    @classmethod
    def _season_from_folder(cls, file_path: str):
        """Extract a season number from the file's immediate parent
        directory name when the directory looks like a season folder.
        Returns None when no number can be confidently extracted."""
        import os as _os
        parent_name = _os.path.basename(_os.path.dirname(file_path))
        if not parent_name:
            return None
        m = cls._SEASON_NUM_RE.search(parent_name)
        if not m:
            return None
        # Either group 1 (S06 / Season 3 form) or group 2 (01-Series 1
        # form) will have the number. Take whichever matched.
        n = m.group(1) or m.group(2)
        try:
            return int(n)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _get_show_dir(file_path: str) -> str:
        """Return the show folder for an episode file.

        If the immediate parent looks like 'Season N', walk up one more
        level — matching the episode_parser heuristic for shows organised
        as show_name/Season 1/episode.mkv.
        """
        parent = os.path.dirname(file_path)
        if CatalogEnricher._SEASON_DIR_RE.match(os.path.basename(parent)):
            parent = os.path.dirname(parent)
        return parent

    def enabled(self) -> bool:
        """True if the underlying client has an API key and will actually
        try network calls. When False, enrich_entry is a no-op."""
        return self._client.is_configured()

    def stats(self) -> dict:
        """Return a snapshot of the enricher's counters for the current
        build. Useful for logging 'enriched X of Y entries'."""
        return dict(self._stats)

    def enrich_entry(self, entry: CatalogEntry) -> CatalogEntry:
        """Populate TMDB metadata on a single entry in place. Returns
        the same entry for convenience. Never raises."""
        if entry is None:
            return entry
        if not self.enabled():
            return entry
        # Only enrich feature content. Bumps, commercials, sign-off,
        # off-air, clip shows etc. don't need TV episode metadata.
        if (entry.content_type or "feature") != "feature":
            return entry
        # If this entry is already fully enriched and came from TMDB,
        # skip it - we don't want to re-fetch on every rebuild for
        # content that hasn't changed. Manual refresh will get its
        # own path in a later commit.
        if entry.metadata_source == "tmdb" and entry.episode_title:
            return entry

        self._stats["considered"] += 1

        # info may be None when the parser can't extract S/E from the
        # filename (specials, films, oddly-named extras). Don't bail
        # here — we still want show identity to be applied if the row
        # has a pinned id / show_overrides match / folder identity.
        # Only the episode lookup needs S/E. See the
        # `if info is not None and used a real S/E` gates further
        # down.
        info = parse_episode_info(entry.path)
        if info is not None:
            self._stats["parsed"] += 1
        # Convenience accessors that tolerate info=None.
        info_show_name = (info.show_name if info else None) or None
        info_year      = (info.year      if info else None)
        info_season    = (info.season    if info else None)
        info_episode   = (info.episode   if info else None)

        # Pinned tmdb_show_id on the entry wins over every other
        # lookup path. The TV Show detail page's "change the TMDB id"
        # flow works by writing the new id to library_entries + nulling
        # show_title/episode_title; the next enrichment pass sees a
        # row with tmdb_show_id=<new> and missing titles, and we must
        # use the NEW id directly rather than doing a filename search
        # (which would resolve to the ORIGINAL show and silently
        # overwrite the user's edit on every hourly tick).
        show = None
        pinned_id = getattr(entry, "tmdb_show_id", None)
        if pinned_id:
            try:
                show = self._client.get_show_by_id(int(pinned_id))
            except Exception as e:
                self._log.warning(
                    "TMDB show-by-id lookup failed for pinned id=%s: %s",
                    pinned_id, e,
                )
            if show is not None:
                self._stats["show_pinned"] = self._stats.get("show_pinned", 0) + 1
                self._log.debug(
                    "Using pinned tmdb_show_id=%s (%s) for %s",
                    pinned_id, show.name, entry.path,
                )

        # Path used for folder lookups MUST be the absolute realpath —
        # show_overrides and folder_identities are keyed on the
        # absolute form. entry.path may be relative (the way
        # library_enrich passes rows in: 'media/TV Shows/...') which
        # would silently miss every override / identity lookup.
        # library_enrich stashes the realpath as _library_realpath
        # for exactly this reason. Fall back to entry.path only if
        # the realpath isn't available — better something than
        # nothing.
        lookup_path = getattr(entry, "_library_realpath", None) or entry.path

        # Path-prefix override: most specific. Longest matching prefix
        # of the file's full realpath wins. Used for the "sequence
        # chain folder" pattern (Crusade files inside Babylon_5/S06)
        # where _get_show_dir's Season-N walk-up collapses the
        # discriminating subfolder, defeating show_overrides. Path
        # overrides match against the raw lookup_path so they CAN
        # disambiguate sub-season layouts.
        if show is None and self._path_overrides:
            rp = (lookup_path or "").replace("\\", "/").rstrip("/")
            best = None
            best_len = -1
            for prefix, ov in self._path_overrides.items():
                p = prefix.replace("\\", "/").rstrip("/")
                if rp == p or rp.startswith(p + "/"):
                    if len(p) > best_len:
                        best = ov
                        best_len = len(p)
            if best:
                show = ShowMatch(
                    tmdb_id=best["tmdb_show_id"],
                    name=best.get("show_title") or info_show_name or "",
                )
                self._stats["path_override"] += 1
                self._log.debug(
                    "Path override applied for %s → id=%s title=%s",
                    entry.path, best["tmdb_show_id"], best.get("show_title"),
                )

        # Check for a show-level TMDB override keyed by the file's show
        # directory. When present this bypasses the TMDB text search
        # entirely and uses the pinned show ID directly — one override
        # fixes every episode in that folder permanently.
        if show is None and self._show_overrides:
            show_dir = self._get_show_dir(lookup_path)
            override = self._show_overrides.get(show_dir)
            if override is None:
                # Also check prefix matches for Season-subdir layouts
                for stored_dir, ov in self._show_overrides.items():
                    if show_dir == stored_dir or show_dir.startswith(
                        stored_dir.rstrip("/") + "/"
                    ):
                        override = ov
                        break
            if override:
                show = ShowMatch(
                    tmdb_id=override["tmdb_show_id"],
                    name=override.get("show_title") or info_show_name or "",
                )
                self._stats["show_override"] += 1
                self._log.debug(
                    "Show override applied for %s → id=%s title=%s",
                    entry.path,
                    override["tmdb_show_id"],
                    override.get("show_title"),
                )

        # Folder-level established identity. If sibling files in this
        # folder are already identified (or any was identified earlier
        # in this build), use that show — never let a filename text
        # search cross-match into an unrelated TMDB show. See the
        # docstring on `folder_identities` for the bug this prevents.
        # Same lookup_path note as above — must be the absolute
        # realpath, not the possibly-relative entry.path.
        show_dir = self._get_show_dir(lookup_path)
        folder_id = None
        if self._folder_identities:
            folder_id = self._folder_identities.get(show_dir)
            if folder_id is None:
                # Prefix match: a folder identity stored at the show
                # root applies to any season subdir beneath it. Mirrors
                # the same behavior show_overrides already implements
                # so a single root-level identity protects every season
                # folder.
                for stored_dir, ident in self._folder_identities.items():
                    if show_dir == stored_dir or show_dir.startswith(
                        stored_dir.rstrip("/") + "/"
                    ):
                        folder_id = ident
                        break

        # Track whether the show we ended up using came from the folder
        # identity or from a fresh text-search match. This decides
        # whether we trust the parsed (season, episode) — if the show
        # came from the folder but the filename's parsed show name
        # doesn't agree with the folder's established show, the
        # filename's S/E is meaningless against the folder's actual
        # episode list and we must NOT do an episode lookup.
        used_folder_identity = False

        if show is None and folder_id:
            show = ShowMatch(
                tmdb_id=folder_id["tmdb_show_id"],
                name=folder_id.get("show_title") or info_show_name or "",
            )
            used_folder_identity = True
            self._stats["folder_identity_hit"] += 1
            self._log.debug(
                "Using folder identity for %s → id=%s title=%s",
                entry.path,
                folder_id["tmdb_show_id"],
                folder_id.get("show_title"),
            )

        # Text-search fallback only fires when the parser gave us a
        # show name. Without one (specials / oddly-named files) there's
        # nothing to search on; the row stays unenriched unless one of
        # pinned / override / folder identity covered it above.
        if show is None and info is not None and info_show_name:
            try:
                show = self._client.find_show(info_show_name, info_year)
            except Exception as e:
                self._log.warning("Unexpected enricher error on show lookup: %s", e)
                return entry
            # Establish identity for this folder so later files in the
            # same build inherit it rather than each independently
            # text-searching. Persistence across builds happens via
            # library_enrich rebuilding the map from already-enriched
            # rows on the next pass.
            if show is not None:
                self._folder_identities.setdefault(show_dir, {
                    "tmdb_show_id": show.tmdb_id,
                    "show_title": show.name,
                })

        if show is None:
            self._stats["show_miss"] += 1
            return entry
        self._stats["show_hit"] += 1
        # A show known by id alone (path/show override, folder
        # identity) carries no overview — new shows filed by intake
        # get a path override, so every one came in with "No
        # description set." until Refresh metadata (2026-11-15).
        # Fetch it by id; the client caches on disk.
        if not show.overview:
            show = self._with_overview(show)

        # Decide whether to trust the parsed (season, episode) for an
        # episode lookup. If we adopted the folder identity but the
        # filename's parsed show name doesn't roughly match the folder
        # show, the parsed S/E is referring to a DIFFERENT show's
        # numbering and would resolve to wrong episode metadata
        # (e.g. "Crusade S01E01.mp4" inside Babylon_5/ would silently
        # become Babylon 5's "Midnight on the Firing Line"). In that
        # case skip the episode lookup entirely — store show_title +
        # tmdb_show_id from the folder, leave season/episode null.
        # Per the spec (2026-05-03): unmatched at the season/episode
        # level, but still filed under the folder show.
        if info is None or info_season is None or info_episode is None:
            # Parser couldn't extract S/E (specials, films, oddly-named
            # files). We have show identity from pinned/override/folder/
            # find_show, but no episode coordinates to look up. Stamp
            # the show + leave S/E null — same path as a show-mismatch.
            # This keeps the row visible under the show in admin UI for
            # operator disambiguation.
            episode_lookup_safe = False
        elif used_folder_identity:
            # Default to NOT safe when we adopted folder identity. Only
            # allow episode lookup if the parsed filename's show name
            # positively confirms a match against the folder show.
            # An empty / missing parsed name means we can't verify, and
            # a wrong-show filename inside the folder (Crusade in B5)
            # has filename-derived S/E that point at a DIFFERENT show's
            # numbering. If we proceed in either of those cases, the
            # episode lookup will silently apply unrelated metadata —
            # the original Crusade-as-Babylon-5-S01E01 bug.
            # Punctuation-blind: 'Star Trek The Next Generation' (parsed
            # from 'Star Trek_ The Next Generation_S05E01…') IS 'Star
            # Trek: The Next Generation' — a colon stripped Redemption
            # II of its episode number on import (2026-09-30).
            def _norm(t: str) -> str:
                t = (t or "").lower().replace("&", "and")
                return " ".join(re.sub(r"[^a-z0-9]+", " ", t).split())
            parsed = _norm(info_show_name)
            folder_title = _norm(show.name)
            episode_lookup_safe = bool(
                parsed and folder_title and (
                    parsed in folder_title or folder_title in parsed
                )
            )
        else:
            # Show came from pinned_id, show_overrides, or fresh
            # find_show match — trust the parsed S/E.
            episode_lookup_safe = True

        if not episode_lookup_safe:
            self._stats["episode_skipped_show_mismatch"] += 1
            entry.show_title = show.name
            entry.tmdb_show_id = show.tmdb_id
            if show.overview:
                entry.description = show.overview
            # Preserve folder-derived season number when present — the
            # immediate parent dir name (S06, Season 3, etc.) is a
            # strong operator-set hint about how to bucket the episode
            # in the admin UI. Per the spec (2026-05-03): such files
            # land in season 6 as unsorted. Without
            # this, unmatched rows fall into a NULL-season bucket
            # that the UI may not render at all.
            #
            # episode_number stays NULL because the filename's parsed
            # episode number is from the OTHER show's numbering and
            # wouldn't agree with the folder show's actual episode
            # list. Operator can manually fix per-row.
            entry.season_number = self._season_from_folder(lookup_path)
            entry.episode_number = None
            entry.episode_title = None
            entry.episode_overview = None
            entry.episode_air_date = None
            entry.episode_still_path = None
            entry.metadata_source = "tmdb_show_only"
            entry.metadata_fetched_at = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
            return entry

        # episode_lookup_safe gates ensure info_season / info_episode
        # are present here; the no-S/E case routed into the show-only
        # branch above.
        try:
            episode = self._client.get_episode(
                show.tmdb_id, info_season, info_episode
            )
        except Exception as e:
            self._log.warning("Unexpected enricher error on episode lookup: %s", e)
            return entry
        if episode is None:
            self._stats["episode_miss"] += 1
            # We still know which show this belongs to - store the show
            # title so the guide can at least show "Friends" instead of
            # just the filename.
            entry.show_title = show.name
            entry.tmdb_show_id = show.tmdb_id
            if show.overview:
                entry.description = show.overview
            entry.season_number = info_season
            entry.episode_number = info_episode
            entry.metadata_source = "tmdb"
            entry.metadata_fetched_at = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
            return entry

        self._stats["episode_hit"] += 1
        entry.show_title = show.name
        entry.tmdb_show_id = show.tmdb_id
        # Show-level overview — same value for every episode row
        # under this show, so the TV Show detail page's single
        # Description field has something to display.
        if show.overview:
            entry.description = show.overview
        entry.season_number = episode.season_number
        entry.episode_number = episode.episode_number
        entry.episode_title = episode.name or None
        if episode.name:
            entry.title = episode.name
        entry.episode_overview = episode.overview or None
        entry.episode_air_date = episode.air_date or None
        entry.episode_still_path = episode.still_path or None
        entry.metadata_source = "tmdb"
        entry.metadata_fetched_at = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
        return entry

    def enrich_entries(
        self,
        entries: Iterable[CatalogEntry],
        progress_callback=None,
    ) -> List[CatalogEntry]:
        """Enrich a whole collection of entries in place.

        Returns the list for chaining. If the enricher isn't enabled
        this is a cheap iteration — every entry is touched but not
        modified.

        ``progress_callback``, when provided, is called after each
        entry with ``(index, total, entry)`` so callers can report
        progress to a UI. The callback must not raise. Passing None
        (the default) preserves backward compatibility with callers
        that don't need progress.
        """
        entry_list = list(entries) if not isinstance(entries, list) else entries
        total = len(entry_list)
        result = []
        for i, e in enumerate(entry_list):
            try:
                self.enrich_entry(e)
            except Exception as exc:
                # Defense in depth — should never happen but we
                # absolutely cannot let an enrichment bug fail a
                # catalog build.
                self._log.warning(
                    "Unexpected enrichment failure for %s: %s",
                    getattr(e, 'path', '?'), exc,
                )
            result.append(e)
            if progress_callback is not None:
                try:
                    progress_callback(i, total, e)
                except Exception:
                    pass  # callback must never break the enrichment loop
        return result

    def apply_overrides(
        self, entries: Iterable[CatalogEntry], overrides_by_realpath: dict
    ) -> List[CatalogEntry]:
        """Apply manual metadata overrides to entries in place.

        overrides_by_realpath is the dict returned by
        CatalogAPI.get_all_overrides() - keyed by the entry's
        resolved filesystem path (realpath). Not station-scoped;
        the same override applies to every station that references
        the same physical file.

        Non-NULL fields in the override win over whatever the entry
        currently has (filename-derived, TMDB, or empty). Any entry
        that has any override applied gets metadata_source='manual'
        and a fresh metadata_fetched_at timestamp.

        This is the second pass of enrichment - callers should run
        enrich_entries() first (for TMDB lookups), then this, so
        manual overrides correctly win over TMDB values.
        """
        if not overrides_by_realpath:
            return list(entries) if not isinstance(entries, list) else entries

        import os
        count = 0
        result = []
        for e in entries:
            try:
                # Prefer the entry's stored realpath, but fall back to
                # computing it from the path if it's missing. This is
                # a no-op for any entry that came through CatalogIO,
                # which populates realpath on every row.
                key = getattr(e, "realpath", None)
                if not key:
                    try:
                        key = os.path.realpath(e.path) if e.path else None
                    except Exception:
                        key = None
                if not key:
                    result.append(e)
                    continue
                override = overrides_by_realpath.get(key)
                if override is None:
                    result.append(e)
                    continue
                applied = False
                for field_name in (
                    "show_title",
                    "season_number",
                    "episode_number",
                    "episode_title",
                    "episode_overview",
                    "episode_air_date",
                    "episode_still_path",
                    "tmdb_show_id",
                ):
                    value = override.get(field_name)
                    if value is not None:
                        setattr(e, field_name, value)
                        applied = True
                if applied:
                    e.metadata_source = "manual"
                    e.metadata_fetched_at = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
                    count += 1
            except Exception as exc:
                self._log.warning(
                    f"Override application failed for {getattr(e, 'path', '?')}: {exc}"
                )
            result.append(e)
        if count:
            self._log.info("Applied %s manual metadata override(s)", count)
        return result

    def log_summary(self):
        s = self._stats
        if s["considered"] == 0:
            return
        self._log.info(
            f"TMDB enrichment: considered={s['considered']} parsed={s['parsed']} "
            f"show_override={s['show_override']} "
            f"show_hit={s['show_hit']} show_miss={s['show_miss']} "
            f"episode_hit={s['episode_hit']} episode_miss={s['episode_miss']}"
        )
