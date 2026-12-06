import logging
import os
import threading
import uuid
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Request
from krevon.auth import require_admin
from krevon.catalog_api import CatalogAPI
from krevon.station_manager import StationManager

# Browsing and searching stations' catalogs, and the manual metadata and
# TMDB corrections an operator makes to them.
router = APIRouter(prefix="/catalogs", tags=["catalogs"])

_log = logging.getLogger("Krevon.catalogs_api")

# -----------------------------------------------------------------------
# Background TMDB enrichment task state (same pattern as build.py)
# -----------------------------------------------------------------------
_enrich_tasks: dict = {}
_enrich_tasks_lock = threading.Lock()

# Fields the manual correction API allows writing. Must match the
# OVERRIDE_FIELDS in CatalogIO so nothing goes out of sync.
_EDITABLE_METADATA_FIELDS = {
    "show_title",
    "season_number",
    "episode_number",
    "episode_title",
    "episode_overview",
    "episode_air_date",
    "episode_still_path",
    "tmdb_show_id",
}

@router.get("/search_all")
def search_all_catalogs(query: str = None):
    """Search every station's catalog. For display surfaces (Programming,
    metadata editor, catalog browser) we rewrite each entry's `title`
    via the programming title resolver — so movies show their TMDB/NFO
    name ("Ginger Snaps Back: The Beginning") instead of the raw
    filename ("Ginger.Snaps.Back.The.Beginning.2004.720p.BluRay.x264-
    [YTS.LT]"). TV episodes whose catalog title is already an episode
    name are untouched (the resolver falls through to a cleaned
    basename which would be worse than the episode title).
    """
    results = []

    # Resolver is cheap (NFO stat + cache-file stat) but import
    # inside the function so module-load order doesn't matter — the
    # programming module loads after the server starts.
    try:
        from krevon.programming.title_resolver import resolve_title
    except Exception:
        resolve_title = None

    def _friendly_title_for(entry) -> str:
        """Return the display-friendly title for a catalog entry.
        Works on both CatalogEntry objects and plain dicts (the API
        layer historically passed dicts; CatalogIO returns objects).
        Only rewrites when the catalog title IS the raw basename —
        if a previous step already set a better title (episode
        scanner, TMDB enrichment, manual override), preserve it."""
        if hasattr(entry, "title"):
            raw = entry.title or ""
            path = getattr(entry, "realpath", None) or getattr(entry, "path", None) or ""
        else:
            raw = entry.get("title") or ""
            path = entry.get("realpath") or entry.get("path") or ""
        if not raw or not path:
            return raw
        basename_noext = os.path.splitext(os.path.basename(path))[0]
        if raw != basename_noext:
            return raw
        if resolve_title is None:
            return raw
        try:
            return resolve_title(path) or raw
        except Exception:
            return raw

    def _retitle(entry):
        # In place: CatalogEntry objects have a `title` attribute, plain
        # dicts a "title" key.
        friendly = _friendly_title_for(entry)
        if hasattr(entry, "title"):
            entry.title = friendly
        else:
            entry["title"] = friendly

    for station in StationManager().stations:
        if not station.get("_has_catalog", False):
            continue
        name = station["network_name"]
        # One unreadable catalog is reported in its own row, not as a
        # failure of the whole search.
        try:
            entries = (CatalogAPI.search_entries(station, query) if query
                       else CatalogAPI.get_entries(station))
            for entry in entries or ():
                _retitle(entry)
        except Exception as e:
            results.append({"network_name": name, "error": str(e), "catalog_entries": []})
            continue
        if entries:
            results.append({"network_name": name, "catalog_entries": entries})

    return {"query": query, "results": results}

# -----------------------------------------------------------------------
# Show-level TMDB overrides
# These GET routes MUST live before GET /{network_name} so FastAPI
# doesn't swallow /show-overrides and /tmdb-search as network names.
# -----------------------------------------------------------------------

@router.get("/show-overrides")
def list_show_overrides():
    """Return all show-level TMDB overrides."""
    return {"overrides": CatalogAPI.list_show_tmdb_overrides()}


@router.put("/show-overrides", dependencies=[Depends(require_admin)])
async def set_show_override(request: Request):
    """Set (or replace) a show-level TMDB override.

    Body: {"show_dir": str, "tmdb_show_id": int}

    Fetches the canonical show name from TMDB (if the API key is
    configured) and stores it alongside the ID so the UI can display
    a human-readable label without an extra round-trip.
    """
    from krevon.server.api.role_guard import require_master
    require_master()
    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body.")

    show_dir = (payload.get("show_dir") or "").strip()
    if not show_dir:
        raise HTTPException(status_code=400, detail="show_dir is required.")
    try:
        tmdb_show_id = int(payload.get("tmdb_show_id"))
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="tmdb_show_id must be an integer.")

    # Try to fetch the show title from TMDB for a friendly display label.
    show_title = None
    server_conf = StationManager().server_conf
    if server_conf.get("tmdb_api_key"):
        try:
            import requests as _req
            import asyncio as _asyncio
            # Wrap in to_thread so a slow TMDB roundtrip (or a
            # silent timeout) doesn't block the uvicorn event loop
            # while every other admin request stalls behind it.
            resp = await _asyncio.to_thread(
                _req.get,
                f"https://api.themoviedb.org/3/tv/{tmdb_show_id}",
                params={"api_key": server_conf["tmdb_api_key"], "language": "en-US"},
                timeout=6,
            )
            if resp.ok:
                show_title = (resp.json() or {}).get("name")
        except Exception:
            pass

    CatalogAPI.put_show_tmdb_override(show_dir, tmdb_show_id, show_title)
    return {"show_dir": show_dir, "tmdb_show_id": tmdb_show_id, "show_title": show_title}


@router.delete("/show-overrides/{show_dir_encoded:path}", dependencies=[Depends(require_admin)])
def remove_show_override(show_dir_encoded: str):
    """Remove the show-level override for the given show_dir.
    The show_dir must be URL-encoded in the path."""
    from krevon.server.api.role_guard import require_master
    require_master()
    import urllib.parse
    show_dir = urllib.parse.unquote(show_dir_encoded)
    CatalogAPI.delete_show_tmdb_override(show_dir)
    return {"deleted": show_dir}


@router.post("/show-overrides/apply", dependencies=[Depends(require_admin)])
async def apply_show_override(request: Request):
    """Re-enrich all catalog entries under a specific show_dir using
    the stored show-level override.  Resets metadata_source so the
    enricher re-fetches even entries it has already processed.

    Body: {"show_dir": str}
    Returns a task_id; poll GET /catalogs/enrich/status/{task_id}.
    """
    from krevon.server.api.role_guard import require_master
    require_master()
    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body.")

    show_dir = (payload.get("show_dir") or "").strip()
    if not show_dir:
        raise HTTPException(status_code=400, detail="show_dir is required.")

    override = None
    for row in CatalogAPI.list_show_tmdb_overrides():
        if row["show_dir"] == show_dir:
            override = row
            break
    if not override:
        raise HTTPException(
            status_code=404,
            detail=f"No show override found for '{show_dir}'. Save one first."
        )

    server_conf = StationManager().server_conf
    if not server_conf.get("tmdb_api_key"):
        raise HTTPException(status_code=400, detail="TMDB is not configured (no API key).")

    task_id = str(uuid.uuid4())
    with _enrich_tasks_lock:
        _enrich_tasks[task_id] = {
            "status": "starting",
            "station": f"show:{show_dir}",
            "total": 0, "processed": 0,
            "current_entry": "", "stats": {}, "log": "",
        }
        # Evict completed tasks beyond the 50 most recent to prevent unbounded growth
        done = [k for k, v in _enrich_tasks.items()
                if v.get("status") in ("done", "error") and k != task_id]
        for old in done[:-50]:
            del _enrich_tasks[old]

    def apply_worker():
        try:
            from krevon.metadata.enricher import CatalogEnricher
            from krevon.metadata.tmdb_client import make_tmdb_client_from_server_conf

            with _enrich_tasks_lock:
                _enrich_tasks[task_id]["status"] = "running"
                _enrich_tasks[task_id]["log"] += (
                    f"Collecting entries under {show_dir}...\n"
                )

            # Resolve show_dir to both its stored form and its absolute realpath
            # so we match regardless of whether the user stored a relative or
            # absolute path, and regardless of symlinks.
            abs_show_dir = os.path.realpath(show_dir)
            candidate_dirs = {show_dir.rstrip("/"), abs_show_dir.rstrip("/")}
            candidate_prefixes = {d + "/" for d in candidate_dirs}

            def _entry_matches(p: str) -> bool:
                """True if the file at path p belongs to show_dir."""
                if not p:
                    return False
                # Use the same show-dir heuristic as CatalogEnricher so that
                # Season-N subdirectory layouts match correctly.
                entry_show_dir = CatalogEnricher._get_show_dir(p)
                entry_show_dir_real = os.path.realpath(entry_show_dir)
                for d in candidate_dirs:
                    if entry_show_dir == d or entry_show_dir_real == d:
                        return True
                # Fallback: direct prefix match on the file path itself
                for pfx in candidate_prefixes:
                    if p.startswith(pfx) or os.path.realpath(p).startswith(pfx):
                        return True
                return False

            seen_realpaths = set()
            unique_entries = []
            for station in StationManager().stations:
                if not station.get("_has_catalog"):
                    continue
                for e in (CatalogAPI.get_entries(station) or []):
                    if getattr(e, "content_type", "feature") != "feature":
                        continue
                    p = getattr(e, "path", "") or ""
                    if not _entry_matches(p):
                        continue
                    rp = getattr(e, "realpath", None) or (
                        os.path.realpath(p) if p else None
                    )
                    if rp and rp in seen_realpaths:
                        continue
                    if rp:
                        seen_realpaths.add(rp)
                    unique_entries.append(e)

            with _enrich_tasks_lock:
                _enrich_tasks[task_id]["total"] = len(unique_entries)
                resolved_note = f" (resolved: {abs_show_dir})" if abs_show_dir != show_dir else ""
                _enrich_tasks[task_id]["log"] += (
                    f"Found {len(unique_entries)} unique file(s) under {show_dir}{resolved_note}.\n"
                )

            if not unique_entries:
                with _enrich_tasks_lock:
                    _enrich_tasks[task_id]["status"] = "done"
                    _enrich_tasks[task_id]["log"] += "No entries found — nothing to do.\n"
                return

            # Force re-enrichment by clearing the skip guard.
            for e in unique_entries:
                e.metadata_source = None
                e.episode_title = None

            show_overrides = CatalogAPI.get_all_show_tmdb_overrides()
            client = make_tmdb_client_from_server_conf(server_conf)
            enricher = CatalogEnricher(client, show_overrides=show_overrides)

            def on_progress(index, total, entry):
                with _enrich_tasks_lock:
                    _enrich_tasks[task_id]["processed"] = index + 1
                    _enrich_tasks[task_id]["current_entry"] = getattr(entry, "title", "?")
                    _enrich_tasks[task_id]["stats"] = enricher.stats()

            enricher.enrich_entries(unique_entries, progress_callback=on_progress)
            enricher.log_summary()

            # Write updated metadata back to catalog_entries.
            updated = 0
            for e in unique_entries:
                if not getattr(e, "show_title", None):
                    continue
                try:
                    rp = getattr(e, "realpath", None)
                    if not rp and e.path:
                        rp = os.path.realpath(e.path)
                    if not rp:
                        continue
                    fields = {}
                    for f in (
                        "show_title", "season_number", "episode_number",
                        "episode_title", "episode_overview", "episode_air_date",
                        "episode_still_path", "tmdb_show_id",
                        "metadata_source", "metadata_fetched_at",
                    ):
                        val = getattr(e, f, None)
                        if val is not None:
                            fields[f] = val
                    if fields:
                        CatalogAPI.update_entries_by_realpath(rp, fields)
                        updated += 1
                except Exception as we:
                    _log.warning("Failed to write enrichment for %s: %s", e.path, we)

            # v1.5: ALSO walk library_entries. After the migration to
            # uses_library=true, standard stations have zero
            # catalog_entries rows — so a Fix Show apply that only
            # touched catalog_entries silently did nothing for the
            # very stations that needed it. Walk the universal
            # library too, scope to rows whose realpath is under the
            # show_dir, force-clear TMDB shape, and re-enrich via the
            # library_enrich path.
            library_updated = 0
            try:
                from krevon.library_io import LibraryIO as _LibIO
                from krevon.library_enrich import enrich_library as _do_lib_enrich

                lib_io = _LibIO()
                lib_rows = []
                seen_lib_realpaths = set()
                for r in lib_io.list_entries(content_type="feature"):
                    rp = r.get("realpath") or ""
                    if not rp or rp in seen_lib_realpaths:
                        continue
                    if not _entry_matches(rp):
                        continue
                    seen_lib_realpaths.add(rp)
                    lib_rows.append(r)

                if lib_rows:
                    with _enrich_tasks_lock:
                        _enrich_tasks[task_id]["log"] += (
                            f"Library: found {len(lib_rows)} matching row(s) under {show_dir}.\n"
                        )
                    # Force re-enrichment by clearing TMDB columns so
                    # library_enrich's "unenriched only" filter picks
                    # them up. Has to be a real DB write — the in-memory
                    # row dicts mean nothing to library_enrich.
                    for r in lib_rows:
                        try:
                            lib_io.update_tmdb_fields(r["realpath"], {
                                "show_title":          None,
                                "episode_title":       None,
                                "episode_overview":    None,
                                "episode_air_date":    None,
                                "episode_still_path":  None,
                                "metadata_source":     None,
                                "metadata_fetched_at": None,
                            })
                        except Exception as we:
                            _log.warning("Library reset failed for %s: %s",
                                         r["realpath"], we)

                    # enrich_library walks list_unenriched_features which
                    # selects on (show_title IS NULL OR episode_title IS
                    # NULL) — the reset above guarantees our rows match.
                    # Other unenriched library rows in the same category
                    # also get processed; that's acceptable (and arguably
                    # desirable) collateral.
                    lib_summary = _do_lib_enrich(category=None,
                                                 limit=None) or {}
                    library_updated = int(lib_summary.get("enriched") or 0)
                    with _enrich_tasks_lock:
                        _enrich_tasks[task_id]["log"] += (
                            f"Library: enriched {library_updated} row(s) "
                            f"({lib_summary.get('errors') or []})\n"
                        )
            except Exception as lib_e:
                _log.warning("Library-side show override apply failed: %s", lib_e)
                with _enrich_tasks_lock:
                    _enrich_tasks[task_id]["log"] += (
                        f"Library re-enrich error: {lib_e}\n"
                    )

            with _enrich_tasks_lock:
                _enrich_tasks[task_id]["status"] = "done"
                _enrich_tasks[task_id]["stats"] = enricher.stats()
                _enrich_tasks[task_id]["log"] += (
                    f"Done. Updated {updated} catalog entries"
                    f"{f' + {library_updated} library entries' if library_updated else ''}.\n"
                )

        except Exception as e:
            _log.exception("apply_show_override worker failed: %s", e)
            with _enrich_tasks_lock:
                _enrich_tasks[task_id]["status"] = "error"
                _enrich_tasks[task_id]["log"] += f"Error: {e}\n"

    threading.Thread(target=apply_worker, daemon=True).start()
    return {"task_id": task_id}


@router.get("/tmdb-search")
async def tmdb_show_search(q: str = ""):
    """Proxy a TMDB TV show search so the Fix Show UI can let users find
    the correct show ID without leaving the metadata page.

    Returns up to 8 results with id, name, first_air_date, overview.
    """
    q = (q or "").strip()
    if not q:
        raise HTTPException(status_code=400, detail="q is required.")
    server_conf = StationManager().server_conf
    if not server_conf.get("tmdb_api_key"):
        raise HTTPException(status_code=400, detail="TMDB is not configured.")
    try:
        import requests as _req
        import asyncio as _asyncio
        # Wrap in to_thread — see set_show_override above for the
        # same rationale (don't block uvicorn on TMDB roundtrips).
        resp = await _asyncio.to_thread(
            _req.get,
            "https://api.themoviedb.org/3/search/tv",
            params={
                "api_key": server_conf["tmdb_api_key"],
                "query": q,
                "language": "en-US",
                "page": 1,
            },
            timeout=6,
        )
        resp.raise_for_status()
    except Exception as e:
        raise HTTPException(status_code=502, detail="TMDB search failed. See server logs for details.")

    results = (resp.json().get("results") or [])[:8]
    return {
        "results": [
            {
                "id": r["id"],
                "name": r.get("name"),
                "first_air_date": r.get("first_air_date"),
                "overview": (r.get("overview") or "")[:200],
            }
            for r in results
        ]
    }


@router.post("/show/clear-metadata", dependencies=[Depends(require_admin)])
async def clear_show_metadata(request: Request):
    """Reset all TMDB metadata fields to NULL for every catalog entry
    under the given show_dir (path or realpath, any depth).

    Body: {"show_dir": str}
    Returns: {"cleared": N, "show_dir": str}
    """
    from krevon.server.api.role_guard import require_master
    require_master()
    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body.")
    show_dir = (payload.get("show_dir") or "").strip()
    if not show_dir:
        raise HTTPException(status_code=400, detail="show_dir is required.")
    cleared = CatalogAPI.clear_show_metadata(show_dir)
    return {"cleared": cleared, "show_dir": show_dir}


@router.post("/show/remove-entries", dependencies=[Depends(require_admin)])
async def remove_show_entries(request: Request):
    """Delete every catalog entry under the given show_dir so the next
    catalog rebuild re-adds them fresh.

    Body: {"show_dir": str}
    Returns: {"deleted": N, "show_dir": str}
    """
    from krevon.server.api.role_guard import require_master
    require_master()
    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body.")
    show_dir = (payload.get("show_dir") or "").strip()
    if not show_dir:
        raise HTTPException(status_code=400, detail="show_dir is required.")
    deleted = CatalogAPI.delete_show_entries(show_dir)
    return {"deleted": deleted, "show_dir": show_dir}


@router.get("/{network_name}")
def get_catalog(network_name: str):
    # Sync def (not async) so FastAPI dispatches this to the threadpool —
    # otherwise the sync sqlite reads block the event loop and serialize
    # this endpoint with /sequences/{name} on schedule-editor load.
    station = StationManager().station_by_name(network_name)
    return {"network_name": network_name, "catalog_entries": CatalogAPI.get_entries(station)}


@router.get("/search/{network_name}")
def search_catalog(network_name: str, query: str = None):
    """The station's entries matching ``query``; all of them without one."""
    station = StationManager().station_by_name(network_name)
    entries = (CatalogAPI.search_entries(station, query) if query
               else CatalogAPI.get_entries(station))
    return {"network_name": network_name, "query": query, "catalog_entries": entries}


# ----------------------------------------------------------------------
# Manual metadata correction API
# ----------------------------------------------------------------------

def _station_or_404(network_name: str):
    conf = StationManager().station_by_name(network_name)
    if not conf:
        raise HTTPException(status_code=404, detail=f"Station '{network_name}' not found.")
    return conf


def _classify_metadata_status(entry) -> str:
    """Bucket a catalog entry by its metadata enrichment state. Used
    by the metadata manager page's filter dropdown.

    Buckets:
      'enriched'   - has show_title AND episode_title
      'show_only'  - has show_title but no episode_title (partial hit)
      'manual'     - metadata_source == 'manual' (user override applied)
      'unparsed'   - feature content, no metadata at all, filename
                     doesn't parse as TV (a candidate for manual entry)
      'missing'    - feature content, no metadata, filename parses but
                     TMDB had no match
    """
    if not getattr(entry, "content_type", "feature") == "feature":
        return "non_feature"
    if getattr(entry, "metadata_source", None) == "manual":
        return "manual"
    has_show = bool(getattr(entry, "show_title", None))
    has_episode = bool(getattr(entry, "episode_title", None))
    if has_show and has_episode:
        return "enriched"
    if has_show and not has_episode:
        return "show_only"
    # No metadata at all. Distinguish "filename was parseable but TMDB
    # had nothing" from "filename didn't parse" by consulting the parser.
    try:
        from krevon.metadata.episode_parser import parse_episode_info
        info = parse_episode_info(getattr(entry, "path", None))
        if info is None:
            return "unparsed"
    except Exception:
        pass
    return "missing"


@router.get("/{network_name}/metadata")
def list_metadata(network_name: str):
    """Return every feature-content entry for a station with its
    metadata fields plus a computed 'status' bucket. Drives the
    metadata manager page's table."""
    conf = _station_or_404(network_name)
    entries = CatalogAPI.get_entries(conf) or []
    items = []
    for e in entries:
        # Skip non-feature entries (bumps, commercials, etc) - they
        # don't get metadata enrichment and shouldn't clutter the
        # manager page.
        if getattr(e, "content_type", "feature") != "feature":
            continue
        items.append({
            "dbid": e.dbid,
            "path": e.path,
            "title": e.title,
            "tag": e.tag,
            "duration": e.duration,
            "show_title": e.show_title,
            "season_number": e.season_number,
            "episode_number": e.episode_number,
            "episode_title": e.episode_title,
            "episode_overview": e.episode_overview,
            "episode_air_date": e.episode_air_date,
            "episode_still_path": e.episode_still_path,
            "tmdb_show_id": e.tmdb_show_id,
            "metadata_source": e.metadata_source,
            "metadata_fetched_at": e.metadata_fetched_at,
            "status": _classify_metadata_status(e),
        })
    return {"network_name": network_name, "entries": items}


@router.get("/{network_name}/metadata/summary")
def metadata_summary(network_name: str):
    """Return status bucket counts for the metadata manager page's
    header banner."""
    conf = _station_or_404(network_name)
    entries = CatalogAPI.get_entries(conf) or []
    counts = {
        "enriched": 0,
        "show_only": 0,
        "manual": 0,
        "unparsed": 0,
        "missing": 0,
        "total_feature": 0,
    }
    for e in entries:
        if getattr(e, "content_type", "feature") != "feature":
            continue
        counts["total_feature"] += 1
        status = _classify_metadata_status(e)
        if status in counts:
            counts[status] += 1
    return {"network_name": network_name, **counts}


def _find_entry_by_dbid(conf, dbid: int):
    """Look up a catalog entry by dbid, scoped to the given station.
    Raises 404 if not found or if it belongs to a different station."""
    entry = CatalogAPI.get_entry_by_id(dbid)
    if entry is None:
        raise HTTPException(status_code=404, detail=f"Catalog entry {dbid} not found.")
    if entry.station != conf["network_name"]:
        raise HTTPException(
            status_code=404,
            detail=f"Catalog entry {dbid} does not belong to station '{conf['network_name']}'.",
        )
    return entry


def _extract_editable_fields(payload: dict) -> dict:
    """Pull just the allow-listed editable fields from a request body,
    coercing types and rejecting anything we don't recognize."""
    fields = {}
    for k, v in (payload or {}).items():
        if k not in _EDITABLE_METADATA_FIELDS:
            continue
        if v is None or v == "":
            # Treat empty strings as clear-this-field
            fields[k] = None
            continue
        if k in ("season_number", "episode_number", "tmdb_show_id"):
            try:
                fields[k] = int(v)
            except (TypeError, ValueError):
                raise HTTPException(
                    status_code=400,
                    detail=f"Field '{k}' must be an integer or null.",
                )
        else:
            fields[k] = str(v)
    return fields


def _entry_realpath(entry) -> str:
    """Return the best stable key for this entry's physical file.
    Prefers the stored realpath; falls back to computing it from the
    path if missing (should be rare - CatalogIO populates realpath
    on every row)."""
    rp = getattr(entry, "realpath", None)
    if rp:
        return rp
    try:
        import os
        if entry.path:
            return os.path.realpath(entry.path)
    except Exception:
        pass
    return entry.path


@router.put("/{network_name}/entry/{dbid}/metadata", dependencies=[Depends(require_admin)])
async def set_entry_metadata(network_name: str, dbid: int, request: Request):
    """Write a manual metadata override for this entry's underlying
    physical file. The edit cascades to every station that references
    the same file - one correction applies everywhere.

    Body: any subset of show_title, season_number, episode_number,
    episode_title, episode_overview, episode_air_date,
    episode_still_path, tmdb_show_id. Explicit null values clear
    that field everywhere.

    Writes go to both catalog_metadata_overrides (the permanent
    record, keyed by realpath, survives catalog rebuilds) and
    catalog_entries (immediate effect on the guide). The catalog
    write is a bulk UPDATE over every row with the same realpath,
    so other stations pick up the change without requiring any
    additional action."""
    from krevon.server.api.role_guard import require_master
    require_master()
    conf = _station_or_404(network_name)
    entry = _find_entry_by_dbid(conf, dbid)

    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body.")
    fields = _extract_editable_fields(payload)
    if not fields:
        raise HTTPException(status_code=400, detail="No editable fields supplied.")

    realpath = _entry_realpath(entry)

    # Write to the overrides table keyed by realpath - this is the
    # permanent record that survives catalog rebuilds.
    CatalogAPI.put_metadata_override(realpath, fields)

    # Cascade the update to every catalog_entries row that points at
    # the same physical file. Covers the current station AND every
    # other station that references the file. Scheduled blocks
    # dereference catalog entries by dbid, so as soon as we've
    # updated the catalog rows the guide on every station will
    # show the new metadata on its next fetch.
    entry_update = dict(fields)
    entry_update["metadata_source"] = "manual"
    entry_update["metadata_fetched_at"] = datetime.utcnow().isoformat()
    affected = CatalogAPI.update_entries_by_realpath(realpath, entry_update)

    # Nudge the running player (if any) to refresh its in-memory
    # LiquidManager cache so its on-screen guide sees the new
    # metadata across every station. Best-effort.
    _notify_player_reload(request)

    # Return the fresh entry so the frontend can re-render without
    # re-fetching the whole list, plus the cascade count so callers
    # can tell the user "this affected N catalog entries across
    # all stations".
    refreshed = CatalogAPI.get_entry_by_id(dbid)
    return {
        "dbid": dbid,
        "entry": refreshed.toJSON() if refreshed else None,
        "cascade_affected": affected,
    }


def _notify_player_reload(request):
    """Push a reload_data command to the player command queue so the
    running player picks up fresh catalog / schedule state. Identical
    pattern to the block-editor and schedule rebuild endpoints."""
    try:
        command_queue = getattr(request.app.state, "player_command_queue", None)
        if command_queue:
            command_queue.put({"command": "reload_data"})
    except Exception:
        # Never fail a successful metadata write because of a
        # player-queue hiccup.
        pass


@router.post("/{network_name}/entry/{dbid}/refetch", dependencies=[Depends(require_admin)])
async def refetch_entry_metadata(network_name: str, dbid: int, request: Request):
    """Pull fresh metadata from TMDB for a single entry given a
    specific (tmdb_show_id, season, episode). Populates the
    response fields without writing anything to either the
    overrides table or catalog_entries - the frontend is expected
    to show the result, let the user review it, and then call
    PUT /metadata to commit.

    Body: {"tmdb_show_id": int, "season": int, "episode": int}
    At minimum tmdb_show_id is required; if season/episode are
    omitted we fall back to the entry's current values.
    """
    # Master-only — even though this endpoint doesn't mutate the DB
    # itself (the frontend has to follow up with PUT /metadata), it
    # spends a TMDB API call against master's quota, so a player or
    # casual URL hit could drain the budget. Also matches the gating
    # pattern of the sibling /library/entries/refetch-movie endpoint.
    from krevon.server.api.role_guard import require_master
    require_master()
    conf = _station_or_404(network_name)
    entry = _find_entry_by_dbid(conf, dbid)

    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body.")

    tmdb_show_id = payload.get("tmdb_show_id")
    season = payload.get("season", entry.season_number)
    episode = payload.get("episode", entry.episode_number)

    if tmdb_show_id is None:
        raise HTTPException(status_code=400, detail="'tmdb_show_id' is required.")
    try:
        tmdb_show_id = int(tmdb_show_id)
        season = int(season) if season is not None else None
        episode = int(episode) if episode is not None else None
    except (TypeError, ValueError):
        raise HTTPException(
            status_code=400,
            detail="'tmdb_show_id', 'season', and 'episode' must be integers.",
        )
    if season is None or episode is None:
        raise HTTPException(
            status_code=400,
            detail="'season' and 'episode' are required (or already stored on the entry).",
        )

    try:
        from krevon.metadata.tmdb_client import make_tmdb_client_from_server_conf
    except Exception as e:
        raise HTTPException(status_code=500, detail="TMDB client unavailable. See server logs for details.")

    server_conf = StationManager().server_conf
    if not server_conf.get("tmdb_api_key"):
        raise HTTPException(
            status_code=400,
            detail="TMDB is not configured on this server (no tmdb_api_key in main_config.json).",
        )

    client = make_tmdb_client_from_server_conf(server_conf)
    episode_data = client.get_episode(tmdb_show_id, season, episode)
    if episode_data is None:
        raise HTTPException(
            status_code=404,
            detail=(
                f"TMDB had no match for show_id={tmdb_show_id} "
                f"s{season}e{episode}. Check the show ID at themoviedb.org/tv/{tmdb_show_id}."
            ),
        )

    # Also try to pull the show name if the caller doesn't already
    # have one - requires a light GET /tv/{id} call which the client
    # doesn't expose yet, so derive from whatever the episode endpoint
    # returned. TMDB's episode payload doesn't include the show name
    # directly, so fall back to a TV detail fetch via direct HTTP.
    show_name = None
    try:
        import requests
        import asyncio as _asyncio
        # Wrap in to_thread for the same reason as set_show_override
        # / tmdb_show_search above — refetch_entry_metadata is async,
        # this call must not block the event loop.
        resp = await _asyncio.to_thread(
            requests.get,
            f"https://api.themoviedb.org/3/tv/{tmdb_show_id}",
            params={"api_key": server_conf.get("tmdb_api_key"), "language": "en-US"},
            timeout=6,
        )
        if resp.ok:
            show_name = (resp.json() or {}).get("name")
    except Exception:
        pass

    return {
        "dbid": dbid,
        "preview": {
            "show_title": show_name,
            "season_number": episode_data.season_number,
            "episode_number": episode_data.episode_number,
            "episode_title": episode_data.name,
            "episode_overview": episode_data.overview,
            "episode_air_date": episode_data.air_date,
            "episode_still_path": episode_data.still_path,
            "tmdb_show_id": tmdb_show_id,
        },
    }


@router.delete("/{network_name}/entry/{dbid}/metadata", dependencies=[Depends(require_admin)])
def clear_entry_metadata(network_name: str, dbid: int, request: Request):
    """Remove the manual override for this entry's physical file
    from every station that references it, and clear metadata on
    every corresponding catalog_entries row. The guide falls back
    to the filename-derived title immediately on every affected
    station. The next catalog rebuild re-runs TMDB enrichment and
    picks up whatever TMDB currently says."""
    from krevon.server.api.role_guard import require_master
    require_master()
    conf = _station_or_404(network_name)
    entry = _find_entry_by_dbid(conf, dbid)
    realpath = _entry_realpath(entry)

    CatalogAPI.delete_metadata_override(realpath)
    affected = CatalogAPI.update_entries_by_realpath(realpath, {
        "show_title": None,
        "season_number": None,
        "episode_number": None,
        "episode_title": None,
        "episode_overview": None,
        "episode_air_date": None,
        "episode_still_path": None,
        "tmdb_show_id": None,
        "metadata_source": None,
        "metadata_fetched_at": None,
    })

    _notify_player_reload(request)

    refreshed = CatalogAPI.get_entry_by_id(dbid)
    return {
        "dbid": dbid,
        "entry": refreshed.toJSON() if refreshed else None,
        "cascade_affected": affected,
    }


# =====================================================================
# Standalone TMDB enrichment (background task with progress)
# =====================================================================


@router.post("/{station_name}/enrich", dependencies=[Depends(require_admin)])
def start_enrichment(station_name: str):
    """Start a background TMDB enrichment for all feature entries of
    a station. Does NOT do a catalog rebuild — it reads existing
    catalog_entries and enriches them in place.

    Returns a task_id for polling via GET /catalogs/enrich/status/{task_id}.
    """
    from krevon.server.api.role_guard import require_master
    require_master()
    station = StationManager().station_by_name(station_name)
    if not station:
        raise HTTPException(status_code=404, detail="Station not found.")

    server_conf = StationManager().server_conf
    if not server_conf.get("tmdb_api_key"):
        raise HTTPException(
            status_code=400,
            detail="TMDB is not configured (no API key set).",
        )

    # Prevent double-runs for the same station.
    with _enrich_tasks_lock:
        for tid, task in _enrich_tasks.items():
            if (
                task.get("station") == station_name
                and task.get("status") in ("starting", "running")
            ):
                return {"task_id": tid, "already_running": True}

    task_id = str(uuid.uuid4())
    with _enrich_tasks_lock:
        _enrich_tasks[task_id] = {
            "status": "starting",
            "station": station_name,
            "total": 0,
            "processed": 0,
            "current_entry": "",
            "stats": {},
            "log": "",
        }

    def enrich_worker():
        try:
            from krevon.metadata.enricher import CatalogEnricher
            from krevon.metadata.tmdb_client import make_tmdb_client_from_server_conf

            with _enrich_tasks_lock:
                _enrich_tasks[task_id]["status"] = "running"
                _enrich_tasks[task_id]["log"] += (
                    "Starting TMDB enrichment for %s...\n" % station_name
                )

            # Read existing catalog entries for this station.
            all_entries = CatalogAPI.get_entries(station)
            features = [
                e for e in all_entries
                if getattr(e, "content_type", "feature") == "feature"
            ]

            with _enrich_tasks_lock:
                _enrich_tasks[task_id]["total"] = len(features)
                _enrich_tasks[task_id]["log"] += (
                    "Found %d feature entries to enrich.\n" % len(features)
                )

            if not features:
                with _enrich_tasks_lock:
                    _enrich_tasks[task_id]["status"] = "done"
                    _enrich_tasks[task_id]["log"] += "No feature entries to enrich.\n"
                return

            # Create enricher, loading any show-level overrides.
            show_overrides = {}
            try:
                show_overrides = CatalogAPI.get_all_show_tmdb_overrides()
            except Exception as oe:
                _log.warning("Could not load show TMDB overrides: %s", oe)
            client = make_tmdb_client_from_server_conf(server_conf)
            enricher = CatalogEnricher(client, show_overrides=show_overrides)

            def on_progress(index, total, entry):
                title = getattr(entry, "title", "?")
                show = getattr(entry, "show_title", None)
                ep = getattr(entry, "episode_title", None)
                display = title
                if show and ep:
                    display = "%s - %s" % (show, ep)
                elif show:
                    display = show
                with _enrich_tasks_lock:
                    _enrich_tasks[task_id]["processed"] = index + 1
                    _enrich_tasks[task_id]["current_entry"] = display
                    _enrich_tasks[task_id]["stats"] = enricher.stats()

            # Run enrichment with progress callback.
            enricher.enrich_entries(features, progress_callback=on_progress)
            enricher.log_summary()

            with _enrich_tasks_lock:
                _enrich_tasks[task_id]["log"] += "Enrichment pass complete. Writing updates...\n"

            # Write enriched metadata back to catalog_entries.
            # For each entry that has metadata, update via realpath
            # cascade so all stations see the new data.
            updated = 0
            for entry in features:
                if not getattr(entry, "show_title", None):
                    continue
                try:
                    rpath = getattr(entry, "realpath", None)
                    if not rpath and entry.path:
                        rpath = os.path.realpath(entry.path)
                    if not rpath:
                        continue
                    fields = {}
                    for f in (
                        "show_title", "season_number", "episode_number",
                        "episode_title", "episode_overview",
                        "episode_air_date", "episode_still_path",
                        "tmdb_show_id", "metadata_source",
                        "metadata_fetched_at",
                    ):
                        val = getattr(entry, f, None)
                        if val is not None:
                            fields[f] = val
                    if fields:
                        CatalogAPI.update_entries_by_realpath(rpath, fields)
                        updated += 1
                except Exception as e:
                    _log.warning("Failed to write enrichment for %s: %s", entry.path, e)

            with _enrich_tasks_lock:
                _enrich_tasks[task_id]["status"] = "done"
                _enrich_tasks[task_id]["stats"] = enricher.stats()
                _enrich_tasks[task_id]["log"] += (
                    "Done. Updated %d entries.\n" % updated
                )

        except Exception as e:
            _log.exception("Enrichment worker failed: %s", e)
            with _enrich_tasks_lock:
                _enrich_tasks[task_id]["status"] = "error"
                _enrich_tasks[task_id]["log"] += "Error: %s\n" % str(e)

    thread = threading.Thread(target=enrich_worker, daemon=True)
    thread.start()
    return {"task_id": task_id}


@router.get("/enrich/status/{task_id}")
def enrichment_status(task_id: str):
    """Poll enrichment progress."""
    with _enrich_tasks_lock:
        task = _enrich_tasks.get(task_id)
        if not task:
            raise HTTPException(status_code=404, detail="Task not found.")
        return dict(task)
