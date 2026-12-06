"""Scheduler V2 — sequence reader.

Pure helper that reads a sequence from the DB and produces the
next-N available episodes as ContentBlock objects (with durations
hydrated from library_entries).

Used by the V2 generator to feed `decide_sizing()`.

Design note: this module DOES touch the DB (for read), but does
NOT mutate state. The cursor is read at gen time; the generator
walks an in-memory cursor forward as it commits sizing decisions.
The actual `named_sequence.current_index` advances via the
existing airtime-credit mechanism after blocks air — same
contract as V1.
"""

from __future__ import annotations

from typing import Optional

from krevon.scheduler_v2.types import ContentBlock


def read_sequence_episodes(
    *,
    station_name: str,
    sequence_name: str,
    tag_path: str,
    in_memory_cursor: Optional[int] = None,
    max_count: int = 4,
) -> list[ContentBlock]:
    """Return up to `max_count` next-up episodes from the sequence,
    starting at `in_memory_cursor` (or DB current_index if None).

    Wraps around if the cursor reaches end-of-sequence (V1 behavior:
    sequences cycle).

    Each ContentBlock has its `duration_seconds` looked up from
    `library_entries` by realpath. If a realpath isn't found in
    library_entries (synthetic injection failure, file removed,
    etc.) the entry is SKIPPED — caller gets fewer episodes than
    requested. This is rare in practice; v2 just degrades
    gracefully.
    """
    from krevon.sequence_io import SequenceIO
    from krevon.library_io import LibraryIO
    from krevon.db_util import connect_db

    seq = SequenceIO().get_sequence(
        station_name=station_name,
        sequence_name=sequence_name,
        tag_path=tag_path,
    )
    if seq is None or not seq.episodes:
        return []

    cursor = (
        in_memory_cursor
        if in_memory_cursor is not None
        else seq.current_index
    )

    n = len(seq.episodes)
    if n == 0:
        return []

    # The station plays only its sequence_start..sequence_end share of
    # the list: [start_index, end_index), wrapping from end back to
    # start (as server/api/sequences.py:_advance_index). A range that
    # is empty or out of bounds means the whole list.
    start, end = _play_range(seq, n)
    span = end - start
    if cursor is None or not (start <= cursor < end):
        cursor = start

    # Collect realpaths for the next max_count episodes, wrapping — but
    # never more than the range HAS: collecting past a full lap returns
    # the same episode again, and decide_sizing would stack one episode
    # against itself back-to-back (any sequence shorter than max_count,
    # e.g. a 5-ep miniseries vs the generator's max_count=8).
    # NamedSequence.episodes is a list of SequenceEntry objects;
    # the realpath string lives in `.fpath`.
    indices = [start + (cursor - start + i) % span
               for i in range(min(max_count, span))]
    realpaths = []
    for idx in indices:
        ep = seq.episodes[idx]
        realpaths.append(ep.fpath if hasattr(ep, "fpath") else str(ep))

    if not realpaths:
        return []

    # Bulk-lookup durations from library_entries
    placeholders = ",".join("?" for _ in realpaths)
    out: list[ContentBlock] = []
    with connect_db(LibraryIO().db_path) as conn:
        cur = conn.cursor()
        cur.execute(
            f"SELECT realpath, title, duration, show_title, "
            f"season_number, episode_number "
            f"FROM library_entries WHERE realpath IN ({placeholders})",
            realpaths,
        )
        rows = {row[0]: row for row in cur.fetchall()}
        cur.close()

    # Preserve order from sequence cursor; fill missing with skip
    for i, rp in enumerate(realpaths):
        row = rows.get(rp)
        if row is None:
            continue
        _rp, title, duration, show_title, season, ep_num = row
        out.append(ContentBlock(
            realpath=rp,
            title=title or rp,
            duration_seconds=int(duration or 0),
            sequence_name=sequence_name,
            sequence_tag=tag_path,
            sequence_ep_index=indices[i],
        ))
    return out


def _play_range(seq, n: int) -> tuple[int, int]:
    """[start, end) of the episodes the station plays, inside [0, n)."""
    start = getattr(seq, "start_index", 0)
    end = getattr(seq, "end_index", n)
    try:
        start, end = int(start), int(end)
    except (TypeError, ValueError):
        return 0, n
    start = max(0, min(start, n))
    end = max(0, min(end, n))
    if end <= start:
        return 0, n
    return start, end
