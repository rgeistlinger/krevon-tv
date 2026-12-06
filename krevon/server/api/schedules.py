from fastapi import APIRouter, Depends, Request, HTTPException
from fastapi.encoders import jsonable_encoder
from datetime import datetime, timedelta
from krevon.auth import require_admin
from krevon.catalog import ShowCatalog
from krevon.catalog_api import CatalogAPI
from krevon.liquid_api import LiquidAPI
from krevon.liquid_blocks import LiquidBlock
from krevon.station_manager import StationManager

# Reading a station's schedule (the Guide, the schedule editor, search)
# and the few edits an operator may make to blocks that have not aired.
router = APIRouter(prefix="/schedules", tags=["schedules"])

# Minimum seconds into the future a block must start in order to be editable.
# This protects against editing the currently-playing block or one the player
# may already be pre-loading.
EDIT_LOCK_BUFFER_SECONDS = 60

def _station_blocks_or_error(station):
    """One station's blocks for the cross-station listing. A station
    whose blocks cannot be read is listed with the reason and no blocks,
    so one broken schedule does not hide all the others."""
    name = station["network_name"]
    try:
        blocks = LiquidAPI.get_blocks(station)
    except Exception as e:
        return {"network_name": name, "error": str(e), "schedule_blocks": []}
    return {"network_name": name, "schedule_blocks": blocks} if blocks else None


@router.get("/search_all")
def search_all_schedules(query: str = None):
    """Blocks of every scheduled station (no query), or the blocks that
    match ``query`` across all stations. Stations with nothing to show
    are left out."""
    if not query:
        listed = [_station_blocks_or_error(st) for st in StationManager().stations
                  if st.get("_has_schedule", False)]
        return {"query": query, "results": [r for r in listed if r is not None]}
    try:
        found = LiquidAPI.search_all_blocks(query)
    except Exception as e:
        return {"query": query, "error": str(e), "results": []}
    return {"query": query, "results": [
        {"network_name": name, "schedule_blocks": blocks}
        for name, blocks in found.items() if blocks
    ]}


@router.get("/search/{network_name}")
def search_schedule(network_name: str, query: str = None):
    station = StationManager().station_by_name(network_name)
    blocks = (LiquidAPI.search_blocks(station, query) if query
              else LiquidAPI.get_blocks(station))
    return {"network_name": network_name, "query": query, "schedule_blocks": blocks}


def _expand_multi_movie_stacks(blocks):
    """Split a STACK span block (operator dragged a tag across many
    cells; the picker stacked N distinct features into one big block)
    into one display block per feature.

    Why: a STACK block is a single LiquidBlock — one title, one
    [start,end] over the whole span — with `content` as a list of N
    CatalogEntries. The on-TV guide grid (guide_channel.js) renders
    one cell per block and labels it with `block.title`, which the
    scheduler set to "<first> (+ N more)". Result: a 10-hour overnight
    movie marathon shows as a single 10-hour "Batman (+ 4 more)" cell
    — at 6am while MacGyver is actually airing the guide still says
    Batman. now-showing already resolves the *current* item by path,
    so the channel banner is correct; only the grid was atomic.

    We reconstruct per-feature time windows from `plan` (ordered
    playback list of {path,duration,content_type}). A movie boundary
    is each new distinct consecutive `feature` path. Movie 0 absorbs
    any leading bumps/commercials; inter-movie filler stays with the
    movie it follows; the last movie runs to the block's real end.
    Windows are contiguous and sum to the original block, so the grid
    renders them as adjacent cells with no gaps or overlaps.

    Single-feature spans (Sunday's lone Dogma block) and non-stack
    blocks are returned untouched. This only restructures the
    *display* projection — the authored conf, the scheduler, the
    credit agent and editing endpoints all keep operating on the real
    atomic block.
    """
    out = []
    for b in blocks:
        content = b.get("content")
        plan = b.get("plan") or []
        if not (isinstance(content, list) and len(content) >= 2 and plan):
            out.append(b)
            continue
        try:
            st = datetime.fromisoformat(b["start_time"])
            et = datetime.fromisoformat(b["end_time"])
        except (KeyError, TypeError, ValueError):
            out.append(b)
            continue

        # Walk plan; bucket entries by distinct consecutive feature
        # path. Each bucket = [offset_at_feature_start, path, [entries]].
        buckets = []
        cum = 0.0
        cur_path = None
        for p in plan:
            ctype = p.get("content_type")
            if ctype == "feature":
                fp = p.get("path")
                if fp != cur_path:
                    cur_path = fp
                    buckets.append([cum, fp, []])
            if buckets:
                buckets[-1][2].append(p)
            else:
                # Leading filler before the first feature — hold it in
                # a path-less bucket that movie 0 will absorb.
                buckets.append([0.0, None, [p]])
            cum += float(p.get("duration", 0) or 0)

        movies = [m for m in buckets if m[1] is not None]
        if len(movies) < 2:
            out.append(b)
            continue

        span_seconds = (et - st).total_seconds()
        n = len(movies)
        for i, m in enumerate(movies):
            seg_start = 0.0 if i == 0 else m[0]
            seg_end = movies[i + 1][0] if i + 1 < n else span_seconds
            seg_st = st + timedelta(seconds=seg_start)
            seg_et = st + timedelta(seconds=seg_end)

            # Match this feature to its CatalogEntry. content list
            # order mirrors plan feature order; refine by path so a
            # reorder can't mislabel. Fall back to ordinal.
            ce = content[i] if i < len(content) else content[-1]
            mpath = m[1]
            if mpath:
                for c in content:
                    if isinstance(c, dict) and (
                        c.get("path") == mpath or c.get("realpath") == mpath
                    ):
                        ce = c
                        break

            if isinstance(ce, dict) and ce.get("show_title") and ce.get("episode_title"):
                seg_title = f"{ce['show_title']} - {ce['episode_title']}"
            elif isinstance(ce, dict) and ce.get("title"):
                seg_title = ce["title"]
            else:
                seg_title = b.get("title")

            nb = dict(b)
            nb["start_time"] = seg_st.isoformat()
            nb["end_time"] = seg_et.isoformat()
            nb["content"] = ce
            nb["title"] = seg_title
            nb["plan"] = m[2]
            nb["_stack_segment"] = True
            nb["_stack_segment_index"] = i
            nb["_stack_segment_count"] = n
            out.append(nb)
    return out


def _prefer_movie_title(blocks):
    """For the on-TV guide grid: when a block's content is a MOVIE,
    label the cell with the movie's own title rather than the block
    title. A movie block scheduled into a named programming slot (e.g.
    a "Saturday Afternoon Movies" slot) otherwise shows the slot name
    instead of the film — while a movie not in a named slot already
    shows its title. This normalizes movies to always read as the film.

    SCOPED TO MOVIES ONLY — a block is treated as a movie iff its
    content is a single entry with a `title` but NO `show_title`. TV
    episodes carry `show_title`, so shows are never touched and their
    grid labels stay exactly as they are. Stack segments already get a
    content-derived title upstream and are skipped.
    """
    for b in blocks:
        if not isinstance(b, dict) or b.get("_stack_segment"):
            continue
        content = b.get("content")
        if not isinstance(content, dict):
            continue  # stacks (list) / off-air / missing — leave alone
        if content.get("show_title"):
            continue  # TV episode → untouched
        movie_title = content.get("title")
        if movie_title and movie_title != b.get("title"):
            b["title"] = movie_title
    return blocks


@router.get("/{network_name}")
def get_schedule(network_name: str, start: str = None, end: str = None):
    """The station's blocks, all of them or (with both start and end,
    ISO date-times) the ones in that window. A window given only by
    half is ignored."""
    station = StationManager().station_by_name(network_name)
    window = (None, None)
    if start and end:
        try:
            window = (datetime.fromisoformat(start), datetime.fromisoformat(end))
        except ValueError:
            return {"error": "Invalid date format. Use ISO format "
                             "(YYYY-MM-DDTHH:MM:SS) for start and end."}

    encoded = jsonable_encoder(LiquidAPI.get_blocks(station, *window))
    encoded = _expand_multi_movie_stacks(encoded)
    encoded = _prefer_movie_title(encoded)
    return {"network_name": network_name, "schedule_blocks": encoded}


@router.put("/{network_name}/block", dependencies=[Depends(require_admin)])
async def edit_block_content(network_name: str, request: Request):
    """
    Replace the main show content of a single scheduled block.

    Body:
        {
            "start_time":   ISO 8601 datetime string identifying the block,
            "end_time":     ISO 8601 datetime string identifying the block,
            "content_dbid": int - dbid of the new CatalogEntry to use
        }

    Rules:
      * Station must be network_type == "standard".
      * Block must start more than EDIT_LOCK_BUFFER_SECONDS in the future.
      * Block must be a plain LiquidBlock (not Clip / Loop / OffAir).
      * Block must not be part of a sequence.
      * Replacement CatalogEntry must belong to the same station.
    """
    # Master-only — without this guard, a player would write to its
    # local DB (which gets overwritten on next sync, silently losing
    # the user's edit). Added after code-review pass 2026-04-20.
    from krevon.server.api.role_guard import require_master
    require_master()
    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body.")

    start_str = payload.get("start_time")
    end_str = payload.get("end_time")
    content_dbid = payload.get("content_dbid")

    if not start_str or not end_str or content_dbid is None:
        raise HTTPException(
            status_code=400,
            detail="Body must include start_time, end_time, and content_dbid.",
        )

    try:
        sdt = datetime.fromisoformat(start_str)
        edt = datetime.fromisoformat(end_str)
    except ValueError:
        raise HTTPException(
            status_code=400,
            detail="Invalid date format. Use ISO format (YYYY-MM-DDTHH:MM:SS).",
        )

    try:
        content_dbid = int(content_dbid)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="content_dbid must be an integer.")

    # 1. Station lookup + type check
    station_conf = StationManager().station_by_name(network_name)
    if not station_conf:
        raise HTTPException(status_code=404, detail=f"Station '{network_name}' not found.")
    if station_conf.get("network_type") != "standard":
        raise HTTPException(
            status_code=400,
            detail="Only standard-type stations support block editing.",
        )

    # 2. Time lock - can't edit currently-playing or imminent blocks
    now = datetime.now()
    if sdt <= now + timedelta(seconds=EDIT_LOCK_BUFFER_SECONDS):
        raise HTTPException(
            status_code=409,
            detail="Block is currently playing or starts too soon to edit.",
        )

    # 3. Locate the exact target block
    candidates = LiquidAPI.get_blocks(station_conf, sdt, edt) or []
    target_block = None
    for b in candidates:
        if b.start_time == sdt and b.end_time == edt:
            target_block = b
            break
    if target_block is None:
        raise HTTPException(status_code=404, detail="Block not found.")

    # 4. Block type + sequence restrictions (v1)
    if type(target_block).__name__ != "LiquidBlock":
        raise HTTPException(
            status_code=400,
            detail=f"Editing {type(target_block).__name__} is not supported.",
        )
    if target_block.sequence_key:
        raise HTTPException(
            status_code=400,
            detail="This block is part of a sequence and cannot be edited.",
        )

    # 5. Resolve replacement catalog entry and verify station ownership
    new_entry = CatalogAPI.get_entry_by_id(content_dbid)
    if new_entry is None:
        raise HTTPException(status_code=404, detail="Replacement content not found in catalog.")
    if new_entry.station and new_entry.station != network_name:
        raise HTTPException(
            status_code=400,
            detail="Replacement content belongs to a different station.",
        )

    # 6. Construct replacement block, preserving everything except content
    new_block = LiquidBlock(
        content=new_entry,
        start_time=target_block.start_time,
        end_time=target_block.end_time,
        title=None,  # auto-derived from new_entry.title
        break_strategy=target_block.break_strategy,
        break_info=target_block.break_info,
    )
    new_block.lookahead = target_block.lookahead or []
    new_block.liquid_type = "LiquidBlock"

    # 7. Re-run plan building with the new content (reuses chapter detection,
    #    bumps, commercial break logic, and filler to fit the slot duration).
    try:
        catalog = ShowCatalog(station_conf, load=True)
        new_block.make_plan(catalog)
    except ValueError as e:
        # Most common case: new content is longer than the slot
        raise HTTPException(status_code=400, detail=f"Cannot fit content in block: {e}")
    except Exception as e:
        raise HTTPException(status_code=500, detail="Failed to build block plan. See server logs for details.")

    # 8. Persist: delete the old row by (station, start, end) then insert the new one.
    #    The liquid_blocks table has no unique index on (station, start_time, end_time),
    #    so a naked INSERT would duplicate the row.
    try:
        LiquidAPI.delete_block_at(station_conf, target_block.start_time, target_block.end_time)
        LiquidAPI.add_blocks(station_conf, [new_block])
    except Exception as e:
        raise HTTPException(status_code=500, detail="Failed to persist edited block. See server logs for details.")

    # 9. Tell the running player to reload its schedules, if it's attached
    command_queue = getattr(request.app.state, "player_command_queue", None)
    if command_queue:
        try:
            command_queue.put({"command": "reload_data"})
        except Exception:
            # Don't fail the edit because the player queue is unavailable
            pass

    return {"network_name": network_name, "block": new_block}
