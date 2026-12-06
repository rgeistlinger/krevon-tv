import os
from datetime import datetime, timedelta
from fastapi import APIRouter, Depends, Request, HTTPException

from krevon.auth import require_admin
from krevon.station_manager import StationManager
from krevon.sequence_api import SequenceAPI
from krevon.sequence_io import SequenceIO
from krevon.liquid_api import LiquidAPI
from krevon.liquid_blocks import LiquidBlock
from krevon.catalog import ShowCatalog
from krevon.catalog_api import CatalogAPI

router = APIRouter(prefix="/sequences", tags=["sequences"])

# Blocks starting within this many seconds of now cannot be rewritten
# (protects currently-playing / pre-loading blocks). Must match the
# constant in schedules.py for consistency.
EDIT_LOCK_BUFFER_SECONDS = 60


def _norm_tag(tag_path):
    """Normalize a sequence tag_path to its global-tag NAME.

    The 2026-05-10 global-tags migration left two representations of the
    same tag in play: blocks baked from migrated cells store the tag as a
    UUID in `liquid_blocks.sequence_key`, while `named_sequence.tag_path`
    always stores the resolved NAME (`_build_sequence` resolves UUID->name
    before persisting). Shows added after the migration are name-tagged on
    both sides. Joining the two surfaces on raw tag_path therefore silently
    failed for every migrated sequence ("(none scheduled)" on the page).

    Resolving both sides to the NAME before comparing is robust to either
    representation. Falls back to the input if the resolver can't map it.
    """
    if not tag_path:
        return tag_path
    try:
        from krevon.tag_resolver import to_name
        return to_name(tag_path) or tag_path
    except Exception:  # noqa: BLE001
        return tag_path


def _sequence_to_summary(seq):
    """Shape a NamedSequence for list display (no full episode list)."""
    ep_count = len(seq.episodes)
    next_index = seq.current_index
    # The episode the place points at as the page should show it: at or
    # past the end it wraps to 0, and a sequence at 0 with a configured
    # start shows that start.
    effective_index = next_index
    if effective_index >= seq.end_index:
        effective_index = 0
    if effective_index == 0 and seq.start_index > 0:
        effective_index = seq.start_index
    next_fpath = None
    next_basename = None
    if 0 <= effective_index < ep_count:
        next_fpath = seq.episodes[effective_index].fpath
        next_basename = os.path.basename(next_fpath)
    return {
        "sequence_name": seq.sequence_name,
        "tag_path": seq.tag_path,
        "start_perc": seq.start_perc,
        "end_perc": seq.end_perc,
        "start_index": seq.start_index,
        "end_index": seq.end_index,
        "current_index": next_index,
        "effective_next_index": effective_index,
        "episode_count": ep_count,
        "next_episode_path": next_fpath,
        "next_episode_basename": next_basename,
    }


def _episode_list(seq):
    return [
        {
            "index": i,
            "fpath": entry.fpath,
            "basename": os.path.basename(entry.fpath),
        }
        for i, entry in enumerate(seq.episodes)
    ]


def _scheduled_blocks_for_sequence(conf, sequence_name, tag_path):
    """
    Return a lightweight list of already-scheduled blocks (now and into the
    future) that reference this sequence. Read-only display - the sequence
    position manager does NOT modify these.
    """
    now = datetime.now()
    try:
        # Load ALL blocks for the station and filter Python-side. We can't use
        # LiquidAPI.get_blocks(conf, now, None) because its SQL query requires
        # both endpoints (WHERE start_time < end AND end_time > start) and
        # treats a None endpoint as a never-matching NULL comparison.
        all_blocks = LiquidAPI.get_blocks(conf) or []
    except Exception:
        return []
    out = []
    for b in all_blocks:
        if not b.end_time or b.end_time <= now:
            continue  # past block, skip
        sk = getattr(b, "sequence_key", None)
        if not sk:
            continue
        if sk.get("sequence_name") != sequence_name:
            continue
        if _norm_tag(sk.get("tag_path")) != _norm_tag(tag_path):
            continue
        # The block's content here is the episode that was baked in at build time.
        ep_path = None
        content = getattr(b, "content", None)
        if content is not None and not isinstance(content, list):
            ep_path = getattr(content, "path", None)
        out.append({
            "start_time": b.start_time.isoformat() if b.start_time else None,
            "end_time": b.end_time.isoformat() if b.end_time else None,
            "title": getattr(b, "title", None),
            "episode_path": ep_path,
            "episode_basename": os.path.basename(ep_path) if ep_path else None,
        })
    # Sort by start_time (get_liquid_blocks already does, but be explicit)
    out.sort(key=lambda x: x["start_time"] or "")
    return out


@router.get("/{network_name}")
def list_sequences(network_name: str):
    # Sync def (not async) so FastAPI dispatches this to the threadpool —
    # otherwise the sync sqlite reads block the event loop and serialize
    # this endpoint with /catalogs/{name} on schedule-editor load.
    conf = StationManager().station_by_name(network_name)
    if not conf:
        raise HTTPException(status_code=404, detail=f"Station '{network_name}' not found.")
    sequences = SequenceAPI.get_sequences_for_station(conf) or []

    # Batch-load all future blocks once and group by (sequence_name, tag_path)
    # so we can annotate each sequence with its next actually-scheduled episode.
    now = datetime.now()
    try:
        all_blocks = LiquidAPI.get_blocks(conf) or []
    except Exception:
        all_blocks = []
    next_by_key = {}
    for b in all_blocks:
        if not b.end_time or b.end_time <= now:
            continue
        sk = getattr(b, "sequence_key", None)
        if not sk:
            continue
        key = (sk.get("sequence_name"), _norm_tag(sk.get("tag_path")))
        existing = next_by_key.get(key)
        if existing is None or b.start_time < existing.start_time:
            next_by_key[key] = b

    out = []
    for seq in sequences:
        summary = _sequence_to_summary(seq)
        nxt_block = next_by_key.get((seq.sequence_name, _norm_tag(seq.tag_path)))
        nxt_path = None
        nxt_basename = None
        nxt_start = None
        if nxt_block is not None:
            content = getattr(nxt_block, "content", None)
            if content is not None and not isinstance(content, list):
                nxt_path = getattr(content, "path", None)
            if nxt_path:
                nxt_basename = os.path.basename(nxt_path)
            if nxt_block.start_time:
                nxt_start = nxt_block.start_time.isoformat()
        summary["next_scheduled_episode_path"] = nxt_path
        summary["next_scheduled_episode_basename"] = nxt_basename
        summary["next_scheduled_start_time"] = nxt_start
        out.append(summary)

    return {"network_name": network_name, "sequences": out}


@router.get("/{network_name}/detail")
def get_sequence_detail(network_name: str, sequence_name: str, tag_path: str):
    conf = StationManager().station_by_name(network_name)
    if not conf:
        raise HTTPException(status_code=404, detail=f"Station '{network_name}' not found.")
    seq = SequenceAPI.get_sequence(conf, sequence_name, tag_path)
    if not seq:
        raise HTTPException(status_code=404, detail="Sequence not found.")
    summary = _sequence_to_summary(seq)
    return {
        "network_name": network_name,
        **summary,
        "episodes": _episode_list(seq),
        "scheduled_blocks": _scheduled_blocks_for_sequence(conf, sequence_name, tag_path),
    }


@router.put("/{network_name}/position", dependencies=[Depends(require_admin)])
async def set_sequence_position(network_name: str, request: Request,
                                 sequence_name: str, tag_path: str):
    """
    Jump the sequence pointer to a specific episode.

    Body: { "index": int }  OR  { "episode_path": str }

    Only affects future schedule builds - already-scheduled blocks are untouched.
    """
    from krevon.server.api.role_guard import require_master
    require_master()
    conf = StationManager().station_by_name(network_name)
    if not conf:
        raise HTTPException(status_code=404, detail=f"Station '{network_name}' not found.")

    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body.")

    seq = SequenceAPI.get_sequence(conf, sequence_name, tag_path)
    if not seq:
        raise HTTPException(status_code=404, detail="Sequence not found.")

    episode_path = payload.get("episode_path")
    index = payload.get("index")

    if episode_path is None and index is None:
        raise HTTPException(
            status_code=400,
            detail="Body must include either 'index' or 'episode_path'.",
        )

    sio = SequenceIO()
    if episode_path is not None:
        ok = sio.update_sequence_index_by_path(
            conf["network_name"], sequence_name, tag_path, episode_path
        )
        if not ok:
            raise HTTPException(
                status_code=404,
                detail="Episode path not found in this sequence.",
            )
    else:
        try:
            idx = int(index)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="'index' must be an integer.")
        if idx < 0 or idx >= len(seq.episodes):
            raise HTTPException(
                status_code=400,
                detail=f"Index {idx} out of range [0, {len(seq.episodes)}).",
            )
        sio.update_current_index(conf["network_name"], sequence_name, tag_path, idx)

    _note_hand_move(conf["network_name"], sequence_name)

    # Return fresh state
    updated = SequenceAPI.get_sequence(conf, sequence_name, tag_path)
    return {"network_name": network_name, **_sequence_to_summary(updated)}


def _note_hand_move(station: str, sequence_name: str) -> None:
    """A cursor moved here wins over the schedule laid before the move,
    as it does from Lineup / Studio (krevon/cursor_moves.py) — without
    the note, the next Rebuild continued from the old tail and the next
    old block to air dragged the cursor back (review 2026-10-03 P1)."""
    from krevon import cursor_moves
    from krevon.db_util import connect_db
    with connect_db(SequenceIO().db_path) as conn:
        cursor_moves.note_move(conn, station, sequence_name)
        conn.commit()


@router.post("/{network_name}/rescan", dependencies=[Depends(require_admin)])
def rescan_sequence(network_name: str, sequence_name: str, tag_path: str):
    """Re-scan the content directory for a single sequence and pick up
    any newly-added (or removed) files. Preserves the current playback
    position. Faster and more targeted than a full catalog rebuild when
    the only thing that changed is files being added to one sequence's
    directory."""
    from krevon.server.api.role_guard import require_master
    require_master()
    conf = StationManager().station_by_name(network_name)
    if not conf:
        raise HTTPException(status_code=404, detail=f"Station '{network_name}' not found.")

    seq = SequenceAPI.get_sequence(conf, sequence_name, tag_path)
    if not seq:
        raise HTTPException(
            status_code=404,
            detail=(
                f"Sequence '{sequence_name}' with tag '{tag_path}' not found. "
                f"Run a full catalog rebuild first if this is a brand-new sequence."
            ),
        )

    try:
        SequenceAPI.rescan_sequence(conf, sequence_name, tag_path)
    except Exception as e:
        raise HTTPException(status_code=500, detail="Rescan failed. See server logs for details.")

    updated = SequenceAPI.get_sequence(conf, sequence_name, tag_path)
    return {
        "network_name": network_name,
        "rescanned": True,
        **_sequence_to_summary(updated),
    }


@router.post("/{network_name}/scan", dependencies=[Depends(require_admin)])
def scan_sequences(network_name: str):
    """Initialize any sequences declared in the station config that don't
    yet exist in the database. Safe to call after saving/updating a station
    config that adds new sequence references. Existing sequences are not
    modified. Returns the count of sequences found after scanning."""
    from krevon.server.api.role_guard import require_master
    require_master()
    conf = StationManager().station_by_name(network_name)
    if not conf:
        raise HTTPException(status_code=404, detail=f"Station '{network_name}' not found.")
    try:
        SequenceAPI.scan_sequences(conf)
    except Exception as e:
        raise HTTPException(status_code=500, detail="Sequence scan failed. See server logs for details.")
    sequences = SequenceAPI.get_sequences_for_station(conf) or []
    return {
        "network_name": network_name,
        "scanned": True,
        "sequence_count": len(sequences),
    }


@router.post("/{network_name}/reset", dependencies=[Depends(require_admin)])
def reset_sequence(network_name: str, sequence_name: str, tag_path: str):
    """Reset the sequence pointer to the beginning (respects start_index)."""
    from krevon.server.api.role_guard import require_master
    require_master()
    conf = StationManager().station_by_name(network_name)
    if not conf:
        raise HTTPException(status_code=404, detail=f"Station '{network_name}' not found.")

    seq = SequenceAPI.get_sequence(conf, sequence_name, tag_path)
    if not seq:
        raise HTTPException(status_code=404, detail="Sequence not found.")

    SequenceIO().update_current_index(conf["network_name"], sequence_name, tag_path, 0)
    _note_hand_move(conf["network_name"], sequence_name)
    updated = SequenceAPI.get_sequence(conf, sequence_name, tag_path)
    return {"network_name": network_name, **_sequence_to_summary(updated)}


def _matches_sequence(block, sequence_name, tag_path):
    sk = getattr(block, "sequence_key", None)
    if not sk:
        return False
    return (sk.get("sequence_name") == sequence_name and
            _norm_tag(sk.get("tag_path")) == _norm_tag(tag_path))


def _advance_index(i, start_index, end_index):
    """Advance an episode index, wrapping from end_index back to start_index."""
    nxt = i + 1
    if nxt >= end_index:
        return start_index
    return nxt


@router.post("/{network_name}/set_next", dependencies=[Depends(require_admin)])
async def set_next_scheduled_episode(network_name: str, request: Request,
                                      sequence_name: str, tag_path: str):
    """
    Set the "next" episode for this sequence.

    Behavior:
      * If there are future scheduled blocks referencing this sequence
        (start_time > now + EDIT_LOCK_BUFFER_SECONDS), rewrite them in
        time order: the first block gets the chosen episode, each
        subsequent block gets the next consecutive episode, wrapping at
        end_index. The sequence pointer is advanced past the last
        rewritten episode so future schedule builds continue naturally.
      * If there are no such blocks, fall back to pointer-only mode:
        just set current_index to the chosen episode so the next build
        uses it.

    Body: { "index": int }  OR  { "episode_path": str }
    """
    from krevon.server.api.role_guard import require_master
    require_master()
    conf = StationManager().station_by_name(network_name)
    if not conf:
        raise HTTPException(status_code=404, detail=f"Station '{network_name}' not found.")

    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body.")

    seq = SequenceAPI.get_sequence(conf, sequence_name, tag_path)
    if not seq:
        raise HTTPException(status_code=404, detail="Sequence not found.")
    if not seq.episodes:
        raise HTTPException(status_code=400, detail="Sequence has no episodes.")

    # Resolve starting index from the payload
    start_idx = None
    if "index" in payload and payload["index"] is not None:
        try:
            start_idx = int(payload["index"])
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="'index' must be an integer.")
    elif "episode_path" in payload and payload["episode_path"]:
        target = payload["episode_path"]
        for i, entry in enumerate(seq.episodes):
            if entry.fpath == target:
                start_idx = i
                break
        if start_idx is None:
            raise HTTPException(status_code=404, detail="Episode path not found in sequence.")
    else:
        raise HTTPException(
            status_code=400,
            detail="Body must include either 'index' or 'episode_path'.",
        )

    if start_idx < 0 or start_idx >= len(seq.episodes):
        raise HTTPException(
            status_code=400,
            detail=f"Index {start_idx} out of range [0, {len(seq.episodes)}).",
        )

    start_index = seq.start_index
    end_index = seq.end_index
    if end_index <= start_index:
        raise HTTPException(
            status_code=400,
            detail="Sequence has an empty configured range (end_index <= start_index).",
        )

    # Find future blocks using this sequence.
    # Load ALL blocks for the station and filter Python-side - see the
    # comment in _scheduled_blocks_for_sequence for why we can't use the
    # (start, end) form of LiquidAPI.get_blocks with a None endpoint.
    now = datetime.now()
    lock_cutoff = now + timedelta(seconds=EDIT_LOCK_BUFFER_SECONDS)
    try:
        candidate_blocks = LiquidAPI.get_blocks(conf) or []
    except Exception as e:
        raise HTTPException(status_code=500, detail="Failed to load schedule. See server logs for details.")
    future_blocks = [
        b for b in candidate_blocks
        if _matches_sequence(b, sequence_name, tag_path) and b.start_time > lock_cutoff
    ]
    future_blocks.sort(key=lambda b: b.start_time)

    sio = SequenceIO()

    # --- Pointer-only fallback path ---
    if not future_blocks:
        sio.update_current_index(conf["network_name"], sequence_name, tag_path, start_idx)
        updated = SequenceAPI.get_sequence(conf, sequence_name, tag_path)
        return {
            "network_name": network_name,
            "mode": "pointer_only",
            "rewritten_count": 0,
            "final_pointer_index": start_idx,
            **_sequence_to_summary(updated),
        }

    # --- Cascade rewrite path ---
    # Pre-compute the ordered list of episode indices we'll use, one per block
    indices = [start_idx]
    while len(indices) < len(future_blocks):
        indices.append(_advance_index(indices[-1], start_index, end_index))

    # Pre-resolve every needed episode fpath to a CatalogEntry. Abort if ANY
    # episode can't be resolved - partial rewrites would leave an inconsistent
    # schedule.
    resolved = []  # parallel to future_blocks
    missing = []
    seen_missing = set()
    for idx in indices:
        fpath = seq.episodes[idx].fpath
        entry = CatalogAPI.get_by_path(conf, fpath)
        if entry is None:
            if fpath not in seen_missing:
                missing.append(fpath)
                seen_missing.add(fpath)
            resolved.append(None)
        else:
            resolved.append(entry)
    if missing:
        raise HTTPException(
            status_code=400,
            detail=(
                "Cannot rewrite schedule: one or more sequence episodes are not "
                "in the station catalog. Rebuild the catalog and try again. "
                f"Missing: {missing[:5]}" + (" ..." if len(missing) > 5 else "")
            ),
        )

    # Build replacement LiquidBlocks, run make_plan on each, and persist.
    # We catch per-block errors cleanly so a single bad block doesn't leave
    # the DB in a half-written state - do all plan building BEFORE any writes.
    try:
        catalog = ShowCatalog(conf, load=True)
    except Exception as e:
        raise HTTPException(status_code=500, detail="Failed to load catalog. See server logs for details.")

    new_blocks = []
    for old_block, new_entry in zip(future_blocks, resolved):
        try:
            nb = LiquidBlock(
                content=new_entry,
                start_time=old_block.start_time,
                end_time=old_block.end_time,
                title=None,  # auto-derived from new_entry.title
                break_strategy=old_block.break_strategy,
                break_info=old_block.break_info,
            )
            nb.lookahead = old_block.lookahead or []
            # Preserve the sequence binding so this block still shows up as a
            # sequence block after the rewrite.
            nb.sequence_key = SequenceAPI.make_sequence_key(
                conf, sequence_name, tag_path
            )
            nb.liquid_type = "LiquidBlock"
            nb.make_plan(catalog)
            new_blocks.append(nb)
        except ValueError as e:
            raise HTTPException(
                status_code=400,
                detail=f"Cannot fit episode in block starting {old_block.start_time.isoformat()}: {e}",
            )
        except Exception as e:
            raise HTTPException(
                status_code=500,
                detail=f"Failed to build plan for block starting {old_block.start_time.isoformat()}: {e}",
            )

    # All plans built - now commit to DB
    try:
        for old_block, new_block in zip(future_blocks, new_blocks):
            LiquidAPI.delete_block_at(conf, old_block.start_time, old_block.end_time)
            LiquidAPI.add_blocks(conf, [new_block])
    except Exception as e:
        raise HTTPException(status_code=500, detail="Failed to persist rewritten blocks. See server logs for details.")

    # Advance the sequence pointer past the last episode used so future
    # scheduler builds continue naturally.
    final_pointer = _advance_index(indices[-1], start_index, end_index)
    sio.update_current_index(conf["network_name"], sequence_name, tag_path, final_pointer)

    # Player needs to reload because we modified blocks it may pre-load
    command_queue = getattr(request.app.state, "player_command_queue", None)
    if command_queue:
        try:
            command_queue.put({"command": "reload_data"})
        except Exception:
            pass

    updated = SequenceAPI.get_sequence(conf, sequence_name, tag_path)
    return {
        "network_name": network_name,
        "mode": "cascade",
        "rewritten_count": len(new_blocks),
        "first_start": future_blocks[0].start_time.isoformat(),
        "last_start": future_blocks[-1].start_time.isoformat(),
        "final_pointer_index": final_pointer,
        **_sequence_to_summary(updated),
    }
