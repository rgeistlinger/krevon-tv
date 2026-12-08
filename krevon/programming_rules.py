"""Programming rules — the declarative intent layer above slot overrides.

A rule is one sentence of scheduling intent:

    "Cheers · mon–fri · 20:00 · 30 min · in order (continue)"

stored in `programming_rules` (programming_io.py). This module is the
COMPILER: it expands a rule into the artifacts the V2 scheduler already
understands —

  * one `station_slot_overrides` row per selected day
    (source_type='show', rule_uuid backref, replace-by-rule idempotent)
  * for order_mode='sequential', an auto-managed `named_sequence`
    holding the show's episodes in (season, episode) order. The
    sequence's cursor advances at AIR time via the airtime-credit
    agent (blocks persisted with sequence_key), exactly like station
    conf sequences — so regens can never skip episodes, and editing a
    rule's days/time NEVER touches the cursor. Only rule creation with
    anchor='from_start' or an explicit restart_rule() moves it.

The scheduler consumes the compiled overrides in
scheduler_v2/generator.py's override pass (source_type='show' branch).
The user never sees or names a sequence — it's an implementation
detail of "in order".

2026-09-24, Lineup Phase 1 (backlog:
programming_rules_and_studio.md).
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

from krevon.db_util import connect_db

_log = logging.getLogger("Krevon.programming_rules")

# Canonical day names — MUST match scheduler_v2.generator._DOW_NAMES_SCHED
# and the SQL in ProgrammingIO.find_overrides_starting_at.
DOW_NAMES = (
    "monday", "tuesday", "wednesday", "thursday",
    "friday", "saturday", "sunday",
)

# Compiled shuffle overrides get a real repeat-spacing window (the
# generator's LRU pass reads it); sequential rules order by cursor so
# spacing is meaningless there.
_SHUFFLE_MIN_DAYS_BETWEEN_REPEATS = 7


def _fill_chunk_starts(start_time: str, end_time: str,
                       duration_minutes: int) -> List[str]:
    """HH:MM chunk starts for a fill range: every duration_minutes from
    start_time, strictly before end_time. Ranges must not wrap midnight
    (validated API-side; an overnight day-part is two fills)."""
    def _mins(t: str) -> int:
        h, m = t.split(":")
        return int(h) * 60 + int(m)
    out = []
    cur, end = _mins(start_time), _mins(end_time)
    step = max(1, int(duration_minutes))
    while cur < end:
        out.append(f"{cur // 60:02d}:{cur % 60:02d}")
        cur += step
    return out


def sequence_identity(rule: Dict[str, Any]) -> tuple:
    """(station, sequence_name, tag_path) for a rule's auto-sequence."""
    return (
        rule["station_name"],
        f"rule_{rule['uuid'][:8]}",
        rule["source_ref"],
    )


# A station's folder of shows (2026-12-07): a rule whose source is a
# hand-picked list of shows, played in one of three orders.
FOLDER = "folder"
FOLDER_ORDERS = ("shuffle", "rotate", "one_at_a_time")


def folder_shows(rule: Dict[str, Any]) -> List[str]:
    """The shows (derived tags) of a folder rule, in the owner's order."""
    import json
    ref = (rule or {}).get("source_ref")
    try:
        shows = json.loads(ref) if isinstance(ref, str) else list(ref or [])
    except (TypeError, ValueError):
        return []
    return [s for s in shows if isinstance(s, str) and s]


def folder_sequence_identity(rule: Dict[str, Any], show: str) -> tuple:
    """(station, sequence_name, tag_path) of one show's place inside a
    folder rule (rotate / one at a time). The name carries the show, so a
    show's blocks are told apart by their sequence_key alone."""
    import hashlib
    tag = hashlib.sha1(show.encode("utf-8")).hexdigest()[:8]
    return (rule["station_name"], f"rule_{rule['uuid'][:8]}_{tag}", show)


def folder_keeps_places(rule: Dict[str, Any]) -> bool:
    return (rule or {}).get("source_type") == FOLDER \
        and (rule or {}).get("order_mode") in ("rotate", "one_at_a_time")


def _show_episode_files(source_ref: str) -> List[str]:
    """The show's episode realpaths in broadcast order (season, episode,
    specials slotted where they aired; NULLs LAST) — the ordering SequenceAPI uses for
    uses_library conf sequences. Unnumbered shows (Power Puff Girls —
    found on Lab TV, 2026-09-24) are INCLUDED and fall back to
    filename order, same as their conf sequences always played."""
    from krevon.library_io import LibraryIO
    with connect_db(LibraryIO().db_path) as conn:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT realpath, season_number, episode_number, episode_air_date,
                   tmdb_show_id
              FROM library_entries
             WHERE category = 'shows' AND derived_tag = ?
               AND realpath IS NOT NULL AND realpath != ''
            """,
            (source_ref,),
        )
        rows = [{"realpath": r[0], "season_number": r[1],
                 "episode_number": r[2], "episode_air_date": r[3],
                 "tmdb_show_id": r[4]}
                for r in cur.fetchall()]
        cur.close()
    # Broadcast order: specials slotted where they aired.
    from krevon.episode_order import broadcast_order
    files = [r["realpath"] for r in broadcast_order(rows)]
    return files


def _delete_sequence(station: str, name: str, tag_path: str) -> None:
    """Targeted delete of ONE named_sequence + its entries.
    (SequenceIO only offers delete-all-for-station.)"""
    from krevon.sequence_io import SequenceIO
    with connect_db(SequenceIO().db_path) as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT id FROM named_sequence "
            "WHERE station = ? AND sequence_name = ? AND tag_path = ?",
            (station, name, tag_path),
        )
        row = cur.fetchone()
        if row:
            cur.execute(
                "DELETE FROM sequence_entries WHERE named_sequence_id = ?",
                (row[0],),
            )
            cur.execute("DELETE FROM named_sequence WHERE id = ?", (row[0],))
            conn.commit()
        cur.close()


def ensure_sequence(rule: Dict[str, Any], *, reset_cursor: bool = False,
                    force_order: Optional[List[str]] = None,
                    show: Optional[str] = None) -> int:
    """Create or refresh the rule's named_sequence (sequential rules
    only). The cursor is PRESERVED by current-file match (falling
    back to the old index, then 0) unless reset_cursor.

    ORDER CONTRACT (2026-09-25, from the Crime graduation rehearsal):
    once a rule sequence's episode order is ESTABLISHED, it is never
    re-derived — recompiles only reconcile availability (keep the
    existing order for files still in the library, append newly-added
    files in S/E order, drop vanished ones). A fresh sequence gets
    S/E order, unless ``force_order`` supplies one — Convert passes
    the source conf sequence's exact order, because that is the
    continuity viewers have been watching (SG-1's authored order has
    S10E17 at index 143 of 213; re-deriving S/E order diverges at
    wraps and two-parters).

    NOTE deliberately not SequenceIO.update_sequence_entries: that
    helper re-sorts alphabetically (fine for legacy content_dir
    stations, wrong here — "Season 10" sorts before "Season 2").
    put_sequence preserves the order we give it.

    Returns the episode count."""
    from krevon.sequence import NamedSequence
    from krevon.sequence_io import SequenceIO

    if show is not None:
        # one show of a folder rule: its own place
        station, seq_name, tag_path = folder_sequence_identity(rule, show)
    else:
        station, seq_name, tag_path = sequence_identity(rule)
    files = _show_episode_files(show if show is not None else rule["source_ref"])
    if not files:
        _log.warning(
            "rule %s: no S/E-numbered episodes for %r — sequence left empty",
            rule["uuid"][:8], rule["source_ref"],
        )

    sio = SequenceIO()
    existing = sio.get_sequence(station, seq_name, tag_path)

    if files:
        established = None
        if force_order:
            established = force_order
        elif existing is not None and existing.episodes:
            established = [ep.fpath for ep in existing.episodes]
        if established:
            avail = set(files)
            kept = [f for f in established if f in avail]
            seen = set(kept)
            files = kept + [f for f in files if f not in seen]
    new_index = 0
    if existing is not None and not reset_cursor and files:
        old_files = [ep.fpath for ep in existing.episodes]
        cur_file = (
            old_files[existing.current_index]
            if 0 <= existing.current_index < len(old_files) else None
        )
        if cur_file and cur_file in files:
            new_index = files.index(cur_file)
        elif existing.current_index < len(files):
            new_index = existing.current_index

    # put_sequence uses INSERT OR REPLACE, which mints a NEW row id and
    # would orphan the old entries — clear the old sequence first.
    if existing is not None:
        _delete_sequence(station, seq_name, tag_path)
    sio.put_sequence(station, NamedSequence(
        station, seq_name, tag_path, 0.0, 1.0, new_index, files,
    ))
    return len(files)


def compile_rule(rule: Dict[str, Any]) -> Dict[str, Any]:
    """Expand one rule into its slot-override rows (replace-by-rule)
    and, for sequential order, ensure its named_sequence. Disabled
    rules compile to zero overrides (artifacts removed) but KEEP their
    sequence, so pause/resume never loses the episode position."""
    from krevon.programming_io import ProgrammingIO
    prog_io = ProgrammingIO()

    removed = prog_io.delete_overrides_for_rule(rule["uuid"])
    created = 0
    episode_count = None

    is_tag = rule.get("source_type") == "tag_pool"
    is_folder = rule.get("source_type") == FOLDER
    if is_folder:
        if folder_keeps_places(rule):
            episode_count = sum(ensure_sequence(rule, show=sh) for sh in folder_shows(rule))
    elif not is_tag and rule.get("order_mode") == "sequential":
        episode_count = ensure_sequence(rule)

    if rule.get("enabled", True):
        label = rule.get("label") or (
            _tag_label(rule["source_ref"]) if is_tag
            else _folder_label(rule) if is_folder
            else _show_label(rule["source_ref"])
        )
        # Slot rule → ONE start per day. Fill rule → a chunk every
        # duration_minutes from start_time up to (not incl.) end_time;
        # each chunk is an independent pick, and the override
        # machinery's content-driven extension + displacement handles
        # long picks eating the next chunk organically (same behavior
        # the authored schedule has). Slot rules + manual overrides
        # outrank fill chunks at a contested cell (rule_kind ordering
        # in both matchers).
        starts = [rule["start_time"]]
        if rule.get("kind") == "fill" and rule.get("end_time"):
            starts = _fill_chunk_starts(
                rule["start_time"], rule["end_time"],
                int(rule["duration_minutes"]),
            )
        # Repeat spacing: explicit per-rule value wins; sequential
        # order needs none (the cursor IS the order).
        spacing = rule.get("min_days_between_repeats")
        if spacing is None:
            spacing = (0 if ((not is_tag and not is_folder
                              and rule.get("order_mode") == "sequential")
                             or folder_keeps_places(rule))
                       else _SHUFFLE_MIN_DAYS_BETWEEN_REPEATS)
        # One-shot rules: a single DATE instead of weekly days —
        # compiled as the editor's one-shot shape (day_of_week NULL,
        # active_from == active_to == the date).
        one_shot = rule.get("one_shot_date")
        day_iter = [None] if one_shot else list(rule["days"])
        common = dict(
            station_name=rule["station_name"],
            duration_minutes=rule["duration_minutes"],
            # tag_pool overrides ride the generator's EXISTING
            # pick_for_slot path untouched — a tag rule is purely
            # "the editor's tag override, but multi-day + managed".
            source_type="tag_pool" if is_tag else FOLDER if is_folder else "show",
            source_ref=rule["source_ref"],
            label=label,
            min_days_between_repeats=spacing,
            enabled=True,
            active_from=one_shot or rule.get("active_from"),
            active_to=one_shot or rule.get("active_to"),
            annual=bool(rule.get("annual")),
            banner_image_path=rule.get("banner_image_path"),
            intro_clip_path=rule.get("intro_clip_path"),
            rule_uuid=rule["uuid"],
            rule_kind=rule.get("kind", "slot"),
        )
        day_times = rule.get("day_times") or {}
        for day in day_iter:
            if day is not None and day not in DOW_NAMES:
                _log.warning("rule %s: unknown day %r skipped",
                             rule["uuid"][:8], day)
                continue
            # Per-day start times (slot rules): a day with its own
            # clock overrides start_time; the rest keep the default.
            # One rule, one cursor — episodes flow across the week
            # in airing order.
            day_starts = starts
            if (day is not None and rule.get("kind", "slot") != "fill"
                    and day_times.get(day)):
                day_starts = [day_times[day]]
            for st in day_starts:
                prog_io.create_override(
                    day_of_week=day, start_time=st, **common)
                created += 1

    _log.info(
        "compiled rule %s (%s @ %s %s): %d override(s) replaced %d%s",
        rule["uuid"][:8], rule["source_ref"], rule["start_time"],
        ",".join(rule["days"]), created, removed,
        f", sequence={episode_count} eps" if episode_count is not None else "",
    )
    return {"overrides_created": created, "overrides_removed": removed,
            "sequence_episodes": episode_count}


def delete_rule_artifacts(rule: Dict[str, Any]) -> None:
    """Remove a deleted rule's compiled overrides AND its sequence
    (the cursor dies with the rule — that's what Delete means; Pause
    is the position-keeping option)."""
    from krevon.programming_io import ProgrammingIO
    ProgrammingIO().delete_overrides_for_rule(rule["uuid"])
    station, seq_name, tag_path = sequence_identity(rule)
    _delete_sequence(station, seq_name, tag_path)
    if rule.get("source_type") == FOLDER:
        for sh in folder_shows(rule):
            _delete_sequence(*folder_sequence_identity(rule, sh))


def move_cursor(rule: Dict[str, Any], index: int) -> None:
    """Aim a sequential rule's episode cursor by hand, and remember that
    it was moved so the schedule laid before the move can't undo it
    (krevon/cursor_moves.py). Takes effect where the schedule is next
    generated — a Rebuild, or the extender's next addition."""
    if rule.get("order_mode") != "sequential":
        return
    from krevon import cursor_moves
    from krevon.sequence_io import SequenceIO
    station, seq_name, tag_path = sequence_identity(rule)
    sio = SequenceIO()
    sio.update_current_index(station, seq_name, tag_path, int(index))
    with connect_db(sio.db_path) as conn:
        cursor_moves.note_move(conn, station, seq_name)
        conn.commit()


def restart_rule(rule: Dict[str, Any]) -> None:
    """Explicit 'start over': cursor back to episode 0."""
    move_cursor(rule, 0)


def next_up_for_rule(rule: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The Lineup UI's 'next up: SxxEyy' readout — the episode the
    sequence cursor currently points at. None for shuffle rules or an
    empty sequence."""
    if rule.get("order_mode") != "sequential" \
            or rule.get("source_type") in ("tag_pool", FOLDER):
        return None
    from krevon.sequence_io import SequenceIO
    from krevon.library_io import LibraryIO
    station, seq_name, tag_path = sequence_identity(rule)
    seq = SequenceIO().get_sequence(station, seq_name, tag_path)
    if seq is None or not seq.episodes:
        return None
    idx = seq.current_index % len(seq.episodes)
    rp = seq.episodes[idx].fpath
    with connect_db(LibraryIO().db_path) as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT season_number, episode_number, episode_title "
            "FROM library_entries WHERE realpath = ? LIMIT 1", (rp,),
        )
        row = cur.fetchone()
        cur.close()
    if row is None:
        return None
    return {"season_number": row[0], "episode_number": row[1],
            "episode_title": row[2], "index": idx,
            "episode_count": len(seq.episodes)}


def _tag_label(source_ref: str) -> str:
    """Human name for a tag rule's source (global_tags UUID or legacy
    tag name — same dual contract the grid editor's overrides use)."""
    try:
        from krevon.tag_resolver import is_uuid, to_name
        if is_uuid(source_ref):
            return to_name(source_ref) or source_ref
    except Exception:  # noqa: BLE001
        pass
    return source_ref


def _folder_label(rule: Dict[str, Any]) -> str:
    """A folder rule's name when it has no nickname: its shows."""
    names = [_show_label(sh) for sh in folder_shows(rule)]
    if not names:
        return "Folder of shows"
    return names[0] if len(names) == 1 else f"{names[0]} + {len(names) - 1} more"


def _show_label(source_ref: str) -> str:
    """Human title for the compiled overrides' label (block titles in
    the guide read from it)."""
    from krevon.library_io import LibraryIO
    with connect_db(LibraryIO().db_path) as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT show_title FROM library_entries "
            "WHERE derived_tag = ? AND show_title IS NOT NULL LIMIT 1",
            (source_ref,),
        )
        row = cur.fetchone()
        cur.close()
    return (row[0] if row and row[0] else source_ref)
