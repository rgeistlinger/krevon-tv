"""Library enrichment runner.

Fixes the regression that broke the guide's NowShowing card after
the v1.5 universal-library cutover: the existing CatalogEnricher
operates on `catalog_entries` rows. After migration, standard
stations have ZERO catalog_entries rows, so enrichment never ran on
their TV episodes — show_title / episode_title / episode_overview /
episode_still_path stayed NULL forever.

This module ports the enrichment loop to operate on `library_entries`
instead. It reuses the existing enricher (`krevon.metadata.enricher.
CatalogEnricher`) by adapting library rows into CatalogEntry-shaped
objects via `ShowCatalog._library_row_to_catalog_entry`, running the
enricher in place, then writing the TMDB columns back to
library_entries via `LibraryIO.update_tmdb_fields`.

Bounded by design: only enriches rows where TMDB fields are still
empty AND content_type='feature'. Won't re-fetch already-enriched
rows on every call (idempotent), won't waste TMDB lookups on
commercials or bumps.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

_log = logging.getLogger("Krevon.library_enrich")


_TMDB_IMG_BASE = "https://image.tmdb.org/t/p/w500"


def _backfill_season_posters(io, api_key: Optional[str],
                              max_calls: Optional[int] = None) -> int:
    """Fetch + write season_poster_url for every library row that has
    show + season identified but no poster yet. Groups by
    (tmdb_show_id, season_number) so a 22-episode season costs ONE
    /tv/{id}/season/{N} round-trip total. Returns the number of rows
    updated.

    Idempotent — re-running with no missing posters is a cheap no-op
    (one DB SELECT, no network calls).

    Catches network errors per-group so one bad show doesn't break
    the whole pass.

    max_calls (int or None) caps the number of TMDB requests this
    pass will make. None = unbounded (legacy behavior). Excess groups
    are deferred to the next call.
    """
    if not api_key:
        return 0
    missing = io.list_missing_season_posters()
    if not missing:
        return 0
    import requests as _requests

    # Group rows by (show_id, season). One TMDB call per group.
    by_group: Dict[tuple, list] = {}
    for r in missing:
        key = (int(r["tmdb_show_id"]), int(r["season_number"]))
        by_group.setdefault(key, []).append(r)

    updated_total = 0
    calls_made = 0
    for (show_id, season), rows in by_group.items():
        if max_calls is not None and calls_made >= max_calls:
            _log.info(
                "Season poster backfill: hit per-tick cap of %d, "
                "deferring %d remaining season(s) to next pass",
                max_calls, len(by_group) - calls_made,
            )
            break
        calls_made += 1
        try:
            resp = _requests.get(
                f"https://api.themoviedb.org/3/tv/{show_id}/season/{season}",
                params={"api_key": api_key, "language": "en-US"},
                timeout=6,
            )
            if not resp.ok:
                _log.debug("Season poster fetch %s s%s → HTTP %s",
                           show_id, season, resp.status_code)
                continue
            poster_path = (resp.json() or {}).get("poster_path")
        except Exception as e:  # noqa: BLE001
            _log.debug("Season poster fetch %s s%s raised: %s",
                       show_id, season, e)
            continue
        if not poster_path:
            continue
        url = f"{_TMDB_IMG_BASE}{poster_path}"
        for r in rows:
            try:
                n = io.update_tmdb_fields(r["realpath"], {"season_poster_url": url})
                updated_total += n
            except Exception as ue:  # noqa: BLE001
                _log.warning("season_poster_url write failed for %s: %s",
                             r["realpath"], ue)

    if updated_total:
        _log.info("Season poster backfill: updated %d row(s) across %d season(s)",
                  updated_total, len(by_group))
    return updated_total


def _backfill_show_descriptions(io, server_conf,
                                max_calls: Optional[int] = None) -> int:
    """Fill the show description (TMDB overview) for every show none
    of whose rows has one. Shows pinned by a path override came in
    without it (2026-11-15: newly added shows were not getting their
    show information automatically). get_show_by_id caches
    on disk, so a show TMDB has no overview for costs nothing after
    its first look. Returns rows updated."""
    missing = io.list_missing_show_descriptions()
    if not missing:
        return 0
    from krevon.metadata.tmdb_client import make_tmdb_client_from_server_conf
    client = make_tmdb_client_from_server_conf(server_conf)
    if client is None or not client.is_configured():
        return 0
    updated = 0
    for i, show_id in enumerate(missing):
        if max_calls is not None and i >= max_calls:
            break
        try:
            show = client.get_show_by_id(show_id)
        except Exception as e:  # noqa: BLE001
            _log.debug("show description fetch %s failed: %s", show_id, e)
            continue
        if show is not None and show.overview:
            updated += io.fill_show_description(
                tmdb_show_id=show_id, description=show.overview)
    if updated:
        _log.info("Show description backfill: %d row(s) filled", updated)
    return updated


def _backfill_show_posters(io, api_key: Optional[str],
                            max_calls: Optional[int] = None) -> int:
    """Fetch + write show_poster_url for every distinct tmdb_show_id
    in the library that doesn't have one yet. One TMDB /tv/{id} call
    per unique show. Returns the number of rows updated (sum across
    all shows; each show updates N episode rows since the field is
    replicated).

    Idempotent — re-running with no missing posters is a cheap no-op.

    max_calls (int or None) caps the number of TMDB requests this
    pass will make. None = unbounded (legacy behavior). Excess shows
    deferred to the next call.
    """
    if not api_key:
        return 0
    missing = io.list_missing_show_posters()
    if not missing:
        return 0
    import requests as _requests

    updated_total = 0
    calls_made = 0
    for r in missing:
        if max_calls is not None and calls_made >= max_calls:
            _log.info(
                "Show poster backfill: hit per-tick cap of %d, "
                "deferring %d remaining show(s) to next pass",
                max_calls, len(missing) - calls_made,
            )
            break
        calls_made += 1
        show_id = int(r["tmdb_show_id"])
        try:
            resp = _requests.get(
                f"https://api.themoviedb.org/3/tv/{show_id}",
                params={"api_key": api_key, "language": "en-US"},
                timeout=6,
            )
            if not resp.ok:
                _log.debug("Show poster fetch %s → HTTP %s",
                           show_id, resp.status_code)
                continue
            poster_path = (resp.json() or {}).get("poster_path")
        except Exception as e:  # noqa: BLE001
            _log.debug("Show poster fetch %s raised: %s", show_id, e)
            continue
        if not poster_path:
            continue
        url = f"{_TMDB_IMG_BASE}{poster_path}"
        try:
            n = io.update_show_poster_for_show(tmdb_show_id=show_id, poster_url=url)
            updated_total += n
        except Exception as ue:  # noqa: BLE001
            _log.warning("show_poster_url write failed for show %s: %s",
                         show_id, ue)

    if updated_total:
        _log.info("Show poster backfill: updated %d row(s) across %d show(s)",
                  updated_total, len(missing))
    return updated_total


_TMDB_FIELDS = (
    "show_title", "season_number", "episode_number", "episode_title",
    "episode_overview", "episode_air_date", "episode_still_path",
    "tmdb_show_id", "metadata_source", "metadata_fetched_at",
    "season_poster_url",
    # Show-level TMDB overview gets written into library_entries
    # .description so the TV Show detail page's Description field
    # populates automatically on re-fetch (was stuck blank before).
    "description",
    # Universal `title` is included so the enricher's
    # `entry.title = episode.name` write (set on TV episode hits) is
    # actually persisted. The guide reads `title` directly, so without
    # this the auto-enricher's title bump was being dropped at this
    # filter even before update_tmdb_fields' whitelist saw it.
    "title",
)


def enrich_library(*, category: Optional[str] = None,
                   derived_tag: Optional[str] = None,
                   limit: Optional[int] = None,
                   trigger: str = "manual") -> Dict[str, Any]:
    """Run TMDB enrichment over unenriched feature rows in the library.

    `category` (default None = all): restrict to a single
    library_roots key (e.g. 'shows' to skip movies, since movies
    rarely match the SxxExx episode-lookup pattern the existing
    enricher uses).

    `derived_tag` (default None = all shows): restrict to a single
    show's tag. The TV Show detail page's "change TMDB id → re-enrich"
    flow uses this so changing the id on one show doesn't cascade a
    full library enrichment pass.

    `limit` (default None = unbounded): cap how many rows to process
    in one call. Useful for testing / smoke runs.

    Returns a summary dict the REST endpoint surfaces back to the UI.
    Idempotent — re-running with no unenriched rows is a cheap no-op.
    """
    from krevon.library_io import LibraryIO
    from krevon.station_manager import StationManager
    from krevon.catalog import ShowCatalog

    summary: Dict[str, Any] = {
        "total_examined": 0,
        "enriched": 0,
        "unchanged": 0,
        "errors": [],
        "category": category,
        "derived_tag": derived_tag,
    }

    io = LibraryIO()
    rows = io.list_unenriched_features(category=category, derived_tag=derived_tag)
    if limit:
        rows = rows[:limit]
    summary["total_examined"] = len(rows)
    summary["season_posters_added"] = 0
    summary["show_posters_added"] = 0

    # Publish progress to the singleton — endpoint clients poll
    # GET /library/enrich/status. Returns False if a run is already
    # in progress; we proceed anyway (caller-decision is at the
    # endpoint layer, not here) but skip publishing.
    from krevon import enrich_progress as _ep
    _progress = _ep.get()
    _publishing = _progress.start_run(
        total=len(rows),
        category=category,
        derived_tag=derived_tag,
        limit=limit,
        trigger=trigger,
    )

    # Build the enricher with the same configuration the catalog
    # enrichment path uses. Honors tmdb_enabled config flag and
    # show-level TMDB overrides.
    server_conf = StationManager().server_conf
    tmdb_wanted = (
        server_conf.get("tmdb_enabled") is not False
        and bool(server_conf.get("tmdb_api_key"))
    )
    if not tmdb_wanted:
        # Optional service, not a problem: INFO (release review 2026-11-28).
        _log.info("TMDB enrichment skipped: api key not configured")
        if _publishing:
            _progress.finish_run(
                summary=summary, error="tmdb_api_key not configured",
            )
        return summary

    # Always run the season-poster backfill regardless of whether we
    # had any unenriched rows. The unenriched-only filter
    # (show_title IS NULL OR episode_title IS NULL) skips already-
    # enriched episodes — but those episodes still need their
    # season_poster_url set on the first run after the column was
    # introduced (or any later point a poster was missed). One
    # /tv/{id}/season/{N} call per unique (show, season) pair, so
    # cost is bounded.
    # Cap per-tick TMDB calls so a fresh install with a giant library
    # doesn't fire hundreds of HTTP requests in a single hourly tick.
    # Read the same budget the scanner uses for live movie/special
    # TMDB; default 25/tick. Split the budget across both backfills
    # so total bounded calls per pass = budget regardless of mix.
    try:
        tick_budget = int(server_conf.get("library_live_tmdb_budget_per_scan", 25) or 0)
    except Exception:
        tick_budget = 25
    season_budget = max(1, tick_budget // 2) if tick_budget else None
    show_budget   = max(1, tick_budget - season_budget) if tick_budget else None

    try:
        added = _backfill_season_posters(
            io, server_conf.get("tmdb_api_key"), max_calls=season_budget,
        )
        summary["season_posters_added"] = added
    except Exception as bf_e:  # noqa: BLE001
        _log.warning("Season poster backfill failed: %s", bf_e)
        summary["errors"].append(f"season_poster_backfill: {bf_e}")
    try:
        added_show = _backfill_show_posters(
            io, server_conf.get("tmdb_api_key"), max_calls=show_budget,
        )
        summary["show_posters_added"] = added_show
    except Exception as bf_e:  # noqa: BLE001
        _log.warning("Show poster backfill failed: %s", bf_e)
        summary["errors"].append(f"show_poster_backfill: {bf_e}")
    try:
        _backfill_show_descriptions(io, server_conf, max_calls=show_budget)
    except Exception as bf_e:  # noqa: BLE001
        _log.warning("Show description backfill failed: %s", bf_e)
        summary["errors"].append(f"show_description_backfill: {bf_e}")

    if not rows:
        # No unenriched rows — backfill (above) was the only work.
        if _publishing:
            _progress.finish_run(summary=summary)
        return summary

    try:
        from krevon.metadata.tmdb_client import make_tmdb_client_from_server_conf
        from krevon.metadata.enricher import CatalogEnricher
        from krevon.catalog_api import CatalogAPI
    except Exception as e:  # noqa: BLE001
        _log.warning("Enricher modules unavailable: %s", e)
        summary["errors"].append(f"import: {e}")
        if _publishing:
            _progress.finish_run(summary=summary, error=f"import: {e}")
        return summary

    try:
        show_overrides = CatalogAPI.get_all_show_tmdb_overrides() or {}
    except Exception as e:  # noqa: BLE001
        _log.warning("Could not load show TMDB overrides: %s", e)
        show_overrides = {}

    try:
        path_overrides = CatalogAPI.get_all_path_tmdb_overrides() or {}
    except Exception as e:  # noqa: BLE001
        _log.warning("Could not load path TMDB overrides: %s", e)
        path_overrides = {}

    # Build folder-level show identity map from already-enriched
    # siblings. Walks every shows row with a tmdb_show_id, buckets by
    # show_dir (using the same Season-N-aware logic the enricher uses
    # internally), takes the dominant (tmdb_show_id, show_title) pair
    # per folder. This is the data backbone of the "folder identity
    # is king" rule — see CatalogEnricher.__init__'s folder_identities
    # docstring for the bug class this prevents.
    folder_identities: Dict[str, Dict[str, Any]] = {}
    try:
        identified = io.list_identified_show_rows()
        # bucket: show_dir → {(tmdb_show_id, show_title) → count}
        per_dir: Dict[str, Dict[tuple, int]] = {}
        for r in identified:
            try:
                sdir = CatalogEnricher._get_show_dir(r["realpath"])
            except Exception:
                continue
            if not sdir:
                continue
            pair = (int(r["tmdb_show_id"]), r.get("show_title"))
            per_dir.setdefault(sdir, {})
            per_dir[sdir][pair] = per_dir[sdir].get(pair, 0) + 1
        for sdir, pair_counts in per_dir.items():
            best_pair = max(pair_counts.items(), key=lambda kv: kv[1])[0]
            folder_identities[sdir] = {
                "tmdb_show_id": best_pair[0],
                "show_title": best_pair[1],
            }
    except Exception as e:  # noqa: BLE001
        _log.warning("Could not build folder identity map: %s", e)

    try:
        client = make_tmdb_client_from_server_conf(server_conf)
        enricher = CatalogEnricher(
            client,
            show_overrides=show_overrides,
            folder_identities=folder_identities,
            path_overrides=path_overrides,
        )
    except Exception as e:  # noqa: BLE001
        _log.warning("Enricher init failed: %s", e)
        summary["errors"].append(f"enricher_init: {e}")
        if _publishing:
            _progress.finish_run(summary=summary, error=f"enricher_init: {e}")
        return summary

    if not enricher.enabled():
        _log.warning("Enricher reports disabled; skipping")
        if _publishing:
            _progress.finish_run(summary=summary, error="enricher_disabled")
        return summary

    # Adapt library rows → CatalogEntry-shaped objects so the
    # existing enrichment loop can operate on them unchanged.
    # rotation map is empty here — enrichment doesn't touch counts.
    entries = [
        ShowCatalog._library_row_to_catalog_entry(row, {}) for row in rows
    ]
    # Stash a back-pointer to the realpath so we can write back
    # to the right library_entries row even if the enricher mutates
    # other fields in place.
    for r, e in zip(rows, entries):
        e._library_realpath = r["realpath"]

    # Defensive wrap so a TMDB-side exception still flips the
    # progress singleton out of `running`. Without this the
    # `change_tv_show_tmdb_id` / `refetch_tv_show` synchronous
    # call sites would leave the singleton wedged at `running` if
    # enricher.enrich_entries raised mid-batch — locking out any
    # future fire-and-forget run with a 409 conflict.
    # (Code review 2026-05-13 P1 #45.)
    try:
        enricher.enrich_entries(entries)
    except Exception as e:  # noqa: BLE001
        _log.exception("enricher.enrich_entries raised: %s", e)
        summary["errors"].append(f"enrich_entries: {e}")
        if _publishing:
            _progress.finish_run(summary=summary, error=f"enrich_entries: {e}")
        raise

    # Write enriched fields back to library_entries.
    #
    # Critical: every row we attempt gets metadata_fetched_at +
    # metadata_source stamped, even on a no-match. The
    # list_unenriched_features query gates on
    # `metadata_fetched_at IS NULL`, so rows we couldn't match drop
    # out of the auto-enrich candidate set after the first attempt.
    # Without this stamp, foreign / obscure / custom-named content
    # gets re-attempted on every hourly tick forever. The per-show
    # manual refetch UI clears these columns to re-enable retry, so
    # operators have an explicit "try again" path. The forever-retry
    # loop showed up on the prod cutover 2026-05-02.
    from datetime import datetime as _dt
    now_iso = _dt.now().isoformat(timespec="seconds")
    for e in entries:
        realpath = getattr(e, "_library_realpath", None)
        if not realpath:
            continue
        # Only update fields the enricher actually populated —
        # don't blank out columns it left alone.
        update: Dict[str, Any] = {}
        for f in _TMDB_FIELDS:
            v = getattr(e, f, None)
            if v not in (None, ""):
                update[f] = v
        # For the progress tick, capture a display title (TMDB title
        # if matched, basename fallback otherwise — better than the
        # raw realpath for the UI ticker).
        _tick_title = (
            getattr(e, "title", None)
            or getattr(e, "show_title", None)
            or (realpath.rsplit("/", 1)[-1] if realpath else None)
        )
        if update:
            # Real match — stamp source + timestamp, write everything.
            update.setdefault("metadata_source", "tmdb")
            update.setdefault("metadata_fetched_at", now_iso)
            try:
                affected = io.update_tmdb_fields(realpath, update)
                if affected:
                    summary["enriched"] += 1
                    _outcome = "enriched"
                else:
                    summary["unchanged"] += 1
                    _outcome = "unchanged"
            except Exception as ex:  # noqa: BLE001
                _log.warning("update_tmdb_fields failed for %s: %s",
                             realpath, ex)
                summary["errors"].append(f"{realpath}: {ex}")
                _outcome = "error"
        else:
            # No match — still stamp the timestamp so this row drops
            # out of the auto-enrich candidate set. Operator can
            # re-enable retry via the manual refetch UI which clears
            # these columns.
            try:
                io.update_tmdb_fields(realpath, {
                    "metadata_source": "tmdb_no_match",
                    "metadata_fetched_at": now_iso,
                })
                summary["unchanged"] += 1
                _outcome = "unchanged"
            except Exception as ex:  # noqa: BLE001
                _log.debug("no-match stamp failed for %s: %s", realpath, ex)
                summary["unchanged"] += 1
                _outcome = "unchanged"
        if _publishing:
            _progress.row_processed(
                entry_title=_tick_title, outcome=_outcome,
            )

    # Shows confirmed as title-matched (episode_match_modes) drift
    # right back to number-matched metadata on any re-enrich — the
    # enricher above matches episodes by parsed SxxEyy. Re-apply the
    # title matching for every flagged show this pass touched, so
    # Refresh from TMDB / Fix Show keep the operator's confirmed
    # alignment. (2026-09-27, Tales from the Crypt.)
    try:
        from krevon.episode_title_match import (get_title_mode_tags,
                                                get_filename_mode_tags,
                                                apply_filename_authority,
                                                apply_matches)
        touched_tags = {r.get("derived_tag") for r in rows
                        if r.get("derived_tag")}
        for _tag in sorted(get_title_mode_tags() & touched_tags):
            try:
                res = apply_matches(_tag, set_mode=False)
                if res.get("applied"):
                    _log.info("title-match post-pass: %s → %d row(s) "
                              "re-aligned", _tag, res["applied"])
                    summary["title_matched"] = (
                        summary.get("title_matched", 0) + res["applied"])
            except Exception as tm_e:  # noqa: BLE001
                _log.warning("title-match post-pass failed for %s: %s",
                             _tag, tm_e)
                summary["errors"].append(f"title_match {_tag}: {tm_e}")
        # Filename-locked shows (mode='filename'): the operator's
        # filenames are the source of truth for titles, so whatever a
        # provider just wrote gets overruled — a Refresh from TMDB can
        # never clobber them for longer than this pass.
        for _tag in sorted(get_filename_mode_tags() & touched_tags):
            try:
                res = apply_filename_authority(_tag)
                if res.get("written"):
                    _log.info("filename-authority post-pass: %s → %d "
                              "row(s) restored", _tag, res["written"])
                    summary["filename_locked"] = (
                        summary.get("filename_locked", 0)
                        + res["written"])
            except Exception as tm_e:  # noqa: BLE001
                _log.warning("filename-authority post-pass failed for "
                             "%s: %s", _tag, tm_e)
                summary["errors"].append(f"filename_lock {_tag}: {tm_e}")
    except Exception as tm_e:  # noqa: BLE001
        _log.warning("title-match post-pass unavailable: %s", tm_e)

    # Empty overviews TMDB can't fill come from TVmaze / TheTVDB,
    # matched by (season, title). Pins and .nfo run after and override.
    try:
        from krevon.overview_backfill import backfill as _ov_backfill
        touched = sorted({r.get("derived_tag") for r in rows
                          if r.get("derived_tag")})
        filled = 0
        for t in touched:
            res = _ov_backfill(t)
            filled += res["tvmaze"] + res["tvdb"]
        if filled:
            _log.info("overview backfill post-pass: %d filled", filled)
            summary["overviews_filled"] = filled
    except Exception as ov_e:  # noqa: BLE001
        _log.warning("overview backfill post-pass failed: %s", ov_e)
        summary["errors"].append(f"overview_backfill: {ov_e}")

    # Identity pins last so they win: title-less files whose true
    # episode differs from their file number (content-verified or
    # hand remapped) get their pinned metadata back after the
    # number-match above overwrote it.
    try:
        from krevon.episode_pins import apply_pins
        touched = sorted({r.get("derived_tag") for r in rows
                          if r.get("derived_tag")})
        restored = sum(apply_pins(t) for t in touched)
        if restored:
            _log.info("episode pins post-pass: %d row(s) restored",
                      restored)
            summary["pins_restored"] = restored
    except Exception as pin_e:  # noqa: BLE001
        _log.warning("episode pins post-pass failed: %s", pin_e)
        summary["errors"].append(f"episode_pins: {pin_e}")

    # Episode .nfo sidecars are the curated record on disk (hand-written
    # overviews, remaps) — they outrank the provider, so a fresh
    # install or a Refresh Metadata restores them.
    try:
        from krevon.episode_nfo import apply_authority
        touched = sorted({r.get("derived_tag") for r in rows
                          if r.get("derived_tag")})
        restored = sum(apply_authority(t) for t in touched)
        if restored:
            _log.info("episode nfo post-pass: %d row(s) restored",
                      restored)
            summary["nfo_restored"] = restored
    except Exception as nfo_e:  # noqa: BLE001
        _log.warning("episode nfo post-pass failed: %s", nfo_e)
        summary["errors"].append(f"episode_nfo: {nfo_e}")

    # Upcoming guide titles follow whatever the passes above changed.
    try:
        from krevon.block_titles import refresh_future_titles
        summary["block_titles_refreshed"] = refresh_future_titles()
    except Exception as bt_e:  # noqa: BLE001
        _log.warning("block title refresh failed: %s", bt_e)

    # Re-run the season-poster backfill AFTER the writeback so newly-
    # enriched rows (with fresh tmdb_show_id + season_number) are
    # picked up by list_missing_season_posters. The earlier pass at
    # the top of the function handled rows already enriched but
    # missing the poster — this catches the rows we JUST enriched.
    # Same per-tick budget as the upfront pass — limits the post-enrich
    # backfill calls so we don't double-tap TMDB on a single tick.
    try:
        added = _backfill_season_posters(
            io, server_conf.get("tmdb_api_key"), max_calls=season_budget,
        )
        summary["season_posters_added"] = (
            summary.get("season_posters_added", 0) + added
        )
    except Exception as bf_e:  # noqa: BLE001
        _log.warning("Season poster backfill (post-enrich) failed: %s", bf_e)
    try:
        added_show = _backfill_show_posters(
            io, server_conf.get("tmdb_api_key"), max_calls=show_budget,
        )
        summary["show_posters_added"] = (
            summary.get("show_posters_added", 0) + added_show
        )
    except Exception as bf_e:  # noqa: BLE001
        _log.warning("Show poster backfill (post-enrich) failed: %s", bf_e)

    _log.info(
        "Library enrichment: %d examined, %d enriched, %d unchanged, %d errors, %d posters",
        summary["total_examined"], summary["enriched"],
        summary["unchanged"], len(summary["errors"]),
        summary.get("season_posters_added", 0),
    )
    if _publishing:
        _progress.finish_run(summary=summary)
    if summary.get("enriched"):
        # A new show has its TMDB id and title only now; the scan's own
        # wake-up of the genre agent could come too early (review 2026-12-05).
        try:
            from krevon import genre_backfill_agent
            genre_backfill_agent.nudge()
        except Exception:  # noqa: BLE001
            pass
    return summary
