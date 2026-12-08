"""Back-to-back runs for stations set to "No commercials, back to back"
(commercials_mode.BACK_TO_BACK, 2026-12-07).

On such a station a fill stretch ("Fill a stretch of the day") plays its
episodes one after another, off the half-hour grid, with only the Coming Up
card between them: episode → card → episode … Starts drift (6:00, 6:23,
6:47 …).

The run ends at its hard end, the earliest of
  - the end of the fill rule that day,
  - the next thing that keeps its time (a slot rule, a one-time change, an
    authored cell, another fill that wins there),
  - an off-air or sign-off cell,
  - midnight (every day starts fresh at 12:00 AM),
  - the end of the generation window.
An episode that can't finish by the hard end doesn't start: nothing is ever
cut off mid-episode. What is left is bumpers and the Station ID, then the
Coming Up card — on the end of the last episode when it is short, as its
own "Station Break" block when it is long.

A scheduled show set to start "around" its time (2026-12-07) is no wall:
at the run's first break at or after its time, the next block is that show,
then the run goes on.

Everything else on the station (slot rules, the station's own cells, the
day's edges) stays on the grid as before; hard ends are therefore always on
the grid, and the generator resumes there.

``lay_out`` is the planner (no database, no catalog); ``apply_run`` picks the
episodes and writes the blocks for the generator.
"""
from __future__ import annotations

import datetime
import json
import math
from dataclasses import dataclass
from typing import Any, Callable, List, Optional

# A leftover longer than this is its own Station Break block in the guide;
# a shorter one rides on the end of the last episode's block.
TAIL_ON_LAST_EPISODE_MAX_SECONDS = 10 * 60


@dataclass
class Piece:
    start: datetime.datetime
    end: datetime.datetime
    content: Any = None          # None: a Station Break (nothing fit)
    feature_seconds: float = 0.0
    card_seconds: float = 0.0
    sequence_key: Optional[str] = None
    source: Optional[dict] = None    # an "around" show's override (else the run's)

    @property
    def tail_seconds(self) -> float:
        """Seconds after the episode and its card (the leftover)."""
        span = (self.end - self.start).total_seconds()
        return max(0.0, span - self.feature_seconds - self.card_seconds)


def next_midnight(t: datetime.datetime) -> datetime.datetime:
    return datetime.datetime.combine(t.date() + datetime.timedelta(days=1),
                                     datetime.time())


def rule_end_on(rule: Optional[dict], day: datetime.date) -> Optional[datetime.datetime]:
    """The fill rule's end time on ``day`` ("24:00" is midnight)."""
    et = (rule or {}).get("end_time")
    if not et:
        return None
    try:
        h, m = (int(x) for x in str(et).split(":"))
    except ValueError:
        return None
    return datetime.datetime.combine(day, datetime.time()) + datetime.timedelta(hours=h, minutes=m)


def on_grid_down(t: datetime.datetime, slot_seconds: int) -> datetime.datetime:
    day = datetime.datetime.combine(t.date(), datetime.time())
    step = max(1, int(slot_seconds))
    return day + datetime.timedelta(seconds=int((t - day).total_seconds() // step) * step)


def whole_days(start: datetime.datetime, end: datetime.datetime, *,
               replace_existing: bool):
    """A generation window on a back-to-back station: whole days. A rebuild
    starts at its day's midnight (what is on the air is kept by the
    generator's roll-forward); a gap fill starts where the schedule ends.
    Both end at a midnight."""
    if replace_existing:
        start = datetime.datetime.combine(start.date(), datetime.time())
    midnight = datetime.datetime.combine(end.date(), datetime.time())
    if end != midnight:
        end = midnight + datetime.timedelta(days=1)
    return start, end


def on_grid_up(t: datetime.datetime, slot_seconds: int) -> datetime.datetime:
    """``t`` moved up to the station's grid (cells from midnight): a fill
    ending off the grid owns the rest of its last cell, as on any station."""
    day = datetime.datetime.combine(t.date(), datetime.time())
    s = (t - day).total_seconds()
    step = max(1, int(slot_seconds))
    return day + datetime.timedelta(seconds=math.ceil(s / step) * step)


def _close_gap(pieces: List[Piece], t: datetime.datetime, until: datetime.datetime,
               card_seconds: float, tail_max: float) -> None:
    """Fill ``t``..``until`` where no episode fits: on the end of the last
    episode when it is short, else a Station Break of its own that takes
    the Coming Up card from the episode before it, so the card names the
    show after the break (on that episode it would name the break)."""
    left = (until - t).total_seconds()
    if left <= 0:
        return
    if pieces and pieces[-1].content is not None and left <= tail_max:
        pieces[-1].end = until
        return
    if pieces and pieces[-1].content is not None and pieces[-1].card_seconds:
        last = pieces[-1]
        last.end -= datetime.timedelta(seconds=last.card_seconds)
        last.card_seconds = 0.0
        t = last.end
    brk = Piece(t, until)
    if (until - t).total_seconds() > card_seconds:
        brk.card_seconds = card_seconds
    pieces.append(brk)


@dataclass
class Anchor:
    """An "around" show inside a run: it airs at the first break between
    episodes at or after ``at``."""
    at: datetime.datetime
    pick: Callable[[datetime.datetime, float], Any]
    source: Optional[dict] = None


def lay_out(start: datetime.datetime, hard_end: datetime.datetime,
            pick: Callable[[datetime.datetime, float], Any],
            card_seconds: float,
            tail_max: float = TAIL_ON_LAST_EPISODE_MAX_SECONDS,
            anchors: Optional[List[Anchor]] = None,
            missed: Optional[List[Anchor]] = None) -> List[Piece]:
    """The run from ``start`` to ``hard_end``.

    ``pick(t, room)`` returns the next episode for a block starting at ``t``
    whose feature must last at most ``room`` seconds — something with
    ``.duration`` (seconds) and optionally ``.sequence_key`` — or None when
    there is nothing (more) that fits. The planner never trusts it: an
    episode longer than the room ends the run.

    ``anchors`` are the "around" shows: at the first break at or after its
    time, the next block is that show (its own ``pick``), then the run goes
    on. When the run has nothing more before one, the gap up to it is a
    Station Break. One that can't fit before the hard end is left out and
    added to ``missed``.
    """
    pieces: List[Piece] = []
    todo = sorted(anchors or [], key=lambda a: a.at)
    t = start

    def place(c, source=None):
        feature = float(math.ceil(float(getattr(c, "duration", 0) or 0)))
        end = t + datetime.timedelta(seconds=feature + card_seconds)
        pieces.append(Piece(t, end, c, feature, card_seconds,
                            getattr(c, "sequence_key", None), source))
        return end

    def fits(c, room):
        feature = float(math.ceil(float(getattr(c, "duration", 0) or 0)))
        return c is not None and 0 < feature and feature + card_seconds <= room

    while t < hard_end:
        room = (hard_end - t).total_seconds()
        if todo and todo[0].at <= t:
            a = todo.pop(0)
            c = a.pick(t, room - card_seconds) if room > card_seconds else None
            if fits(c, room):
                t = place(c, a.source)
            elif missed is not None:
                missed.append(a)
            continue
        if room <= card_seconds:
            break
        c = pick(t, room - card_seconds)
        if fits(c, room):
            t = place(c)
            continue
        if todo:
            # Nothing more before the next "around" show: wait for it.
            _close_gap(pieces, t, todo[0].at, card_seconds, tail_max)
            t = todo[0].at
            continue
        break
    if missed is not None:
        missed.extend(todo)
    _close_gap(pieces, t, hard_end, card_seconds, tail_max)
    return pieces


# ----------------------------------------------------------------------
# Generator glue
# ----------------------------------------------------------------------

_PICKED_SOURCES = ("show", "tag_pool", "folder")


def is_around(override: dict, rules_by_uuid) -> bool:
    """A scheduled show set to start "around" its time (one a run can
    pick: a show or a tag pool)."""
    if (override or {}).get("rule_kind") == "fill":
        return False
    rule = (rules_by_uuid or {}).get((override or {}).get("rule_uuid")) or {}
    return (rule.get("timing") == "around" and (rule.get("kind") or "slot") == "slot"
            and override.get("source_type") in _PICKED_SOURCES)


def _off_grid_change(override: dict, slot_seconds: int) -> bool:
    """A one-time or hand-made change starting off the half hour: on a
    back-to-back station that is "just this once" swapping one episode
    of a run (Studio keys it to the block's own start)."""
    if (override or {}).get("rule_uuid") or override.get("rule_kind") == "fill" \
            or override.get("source_type") not in _PICKED_SOURCES:
        return False
    try:
        h, m = (int(x) for x in str(override.get("start_time") or "").split(":"))
    except ValueError:
        return False
    return ((h * 60 + m) * 60) % max(1, int(slot_seconds)) != 0


def anchors_in(*, start: datetime.datetime, end: datetime.datetime, slot_seconds: int,
               station_overrides_cache, station_rules_cache, preemptions) -> List[dict]:
    """The shows a run plays at its first break at or after their time,
    inside ``start``..``end`` (strictly), earliest first:
    [{"at", "override"}] — "around" shows that win their own time, and
    one-time changes off the half hour (the day re-flows after them)."""
    from krevon.scheduler_v2.generator import (_match_override_in_memory,
                                               _resolve_contested_override)
    out, seen = [], set()
    for o in station_overrides_cache or []:
        if not (is_around(o, station_rules_cache) or _off_grid_change(o, slot_seconds)):
            continue
        try:
            h, m = (int(x) for x in str(o.get("start_time") or "").split(":"))
        except ValueError:
            continue
        at = datetime.datetime.combine(start.date(), datetime.time(h, m))
        if not (start < at < end) or not _match_override_in_memory([o], at, 0):
            continue
        rivals = _match_override_in_memory(station_overrides_cache, at, 0)
        won = _resolve_contested_override(rivals, preemptions or [], at, station_rules_cache)
        if won is not o and (won or {}).get("id") != o.get("id"):
            continue
        key = (o.get("rule_uuid") or o.get("id"), at)
        if key in seen:
            continue
        seen.add(key)
        out.append({"at": at, "override": o})
    return sorted(out, key=lambda a: a["at"])


def hard_end_for(*, override: dict, rule: Optional[dict], slot_dt: datetime.datetime,
                 window_end: datetime.datetime, station_overrides_cache, station_conf,
                 slot_seconds: int, preemptions, rules_by_uuid) -> datetime.datetime:
    from krevon.scheduler_v2.generator import _fill_pin_boundary
    horizon = min(next_midnight(slot_dt), window_end)
    re = rule_end_on(rule, slot_dt.date())
    if re is not None and re > slot_dt:
        horizon = min(horizon, on_grid_up(re, slot_seconds))
    # "Around" shows are no walls: the run plays them at its next break.
    walls = [o for o in station_overrides_cache or [] if not is_around(o, rules_by_uuid)]
    wall = _fill_pin_boundary(
        # its probes walk the grid: from the cell this run starts in
        override=override, slot_dt=on_grid_down(slot_dt, slot_seconds), horizon_dt=horizon,
        station_overrides_cache=walls,
        station_conf=station_conf, slot_seconds=slot_seconds,
        preemptions=preemptions, rules_by_uuid=rules_by_uuid)
    return min(horizon, wall) if wall is not None else horizon


def _card_seconds(station_conf: dict, at: datetime.datetime) -> float:
    """The Coming Up card's length when this station can have one (its
    Coming Up folder exists), else 0 (episodes then simply follow)."""
    try:
        from krevon import coming_up_bumper as cub
        net = station_conf.get("network_name")
        if net and cub._abs_for_rel(cub.bumper_rel_path(net, at)):
            return float(cub.DEFAULT_DURATION_SECONDS)
    except Exception:  # noqa: BLE001
        pass
    return 0.0


def _card_entry(station_conf: dict, piece: Piece) -> dict:
    from krevon import coming_up_bumper as cub
    # Keyed by this block's start: the card shows what starts at its end.
    return {"path": cub.bumper_rel_path(station_conf.get("network_name"), piece.start),
            "skip": 0, "duration": piece.card_seconds, "is_stream": False,
            "content_type": "bump", "media_type": "video", "coming_up": True}


def _plan_for(piece: Piece, *, station_conf: dict, catalog) -> str:
    from krevon.scheduler_v2.generator import _break_reel_plan
    span = (piece.end - piece.start).total_seconds()
    if piece.content is None:
        entries = json.loads(_break_reel_plan(catalog, piece.start, span - piece.card_seconds,
                                              "back to back: nothing fits", realpath="", routine=True))
        if piece.card_seconds:
            entries.append(_card_entry(station_conf, piece))
        return json.dumps(entries)
    c = piece.content
    path = c.realpath
    try:
        entry = catalog.entry_by_fpath(c.realpath) if catalog is not None else None
        if entry is not None and getattr(entry, "path", None):
            path = entry.path
    except Exception:  # noqa: BLE001
        pass
    entries = [{"path": path, "skip": 0, "duration": piece.feature_seconds,
                "is_stream": False, "content_type": "feature", "media_type": "video"}]
    # The end of a run: bumps and the Station ID, then the card, so the
    # card is always what airs right before the next show (2026-12-07).
    if piece.tail_seconds > 0.5:
        try:
            entries.extend(json.loads(_break_reel_plan(
                catalog, piece.start, piece.tail_seconds, "back to back: the end of a run",
                realpath="", routine=True)))
        except Exception:  # noqa: BLE001
            pass
    if piece.card_seconds:
        entries.append(_card_entry(station_conf, piece))
    from krevon.credits_cut import with_credits_at
    return json.dumps(with_credits_at(entries,
                                      squeeze_station=bool(station_conf.get("squeeze_credits"))))


def _write_block(cur, *, station_name: str, piece: Piece, title: str, plan_json: str,
                 content_json: str, override_id, slot_seconds: int, decision_id) -> None:
    from krevon.scheduler_v2.types import BlockKind
    span = int(math.ceil((piece.end - piece.start).total_seconds()))
    cur.execute(
        """
        INSERT INTO liquid_blocks (
            station, liquid_type, start_time, end_time,
            break_strategy, title, sequence_key, break_info,
            content_json, plan_json, count_credited, override_id,
            block_kind, slot_count, decision_id, last_modified_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(station, start_time) DO UPDATE SET
            liquid_type      = excluded.liquid_type,
            end_time         = excluded.end_time,
            break_strategy   = excluded.break_strategy,
            title            = excluded.title,
            sequence_key     = excluded.sequence_key,
            break_info       = excluded.break_info,
            content_json     = excluded.content_json,
            plan_json        = excluded.plan_json,
            override_id      = excluded.override_id,
            block_kind       = excluded.block_kind,
            slot_count       = excluded.slot_count,
            decision_id      = excluded.decision_id,
            last_modified_at = excluded.last_modified_at
        """,
        (station_name, "LiquidBlock", piece.start, piece.end, "none", title,
         piece.sequence_key, None, content_json, plan_json, 0, override_id,
         (BlockKind.CONTENT if piece.content is not None else BlockKind.RANDOM_FILL).value,
         max(1, (span + slot_seconds - 1) // slot_seconds), decision_id,
         datetime.datetime.now()))


def _library_ids(realpaths: List[str]) -> dict:
    if not realpaths:
        return {}
    from krevon.db_util import connect_db
    from krevon.library_io import LibraryIO
    with connect_db(LibraryIO().db_path) as lconn:
        lcur = lconn.cursor()
        lcur.execute("SELECT realpath, id FROM library_entries WHERE realpath IN "
                     f"({','.join('?' for _ in realpaths)})", realpaths)
        out = {r[0]: r[1] for r in lcur.fetchall()}
        lcur.close()
    return out


def apply_run(*, cur, station_conf: dict, station_name: str, slot_dt: datetime.datetime,
              window_end: datetime.datetime, slot_seconds: int, catalog, override: dict,
              prog_io, station_rules_cache: dict, station_overrides_cache: list,
              station_preemptions_cache: list, in_flight_picks: dict,
              rule_seq_cursors: dict, pass_window_start: datetime.datetime) -> Optional[datetime.datetime]:
    """Lay and write the run a fill chunk starts at ``slot_dt``. Returns the
    hard end (where the generator resumes), or None to leave this chunk to
    the ordinary path (nothing at all to play, or a source this doesn't
    handle)."""
    from types import SimpleNamespace

    from krevon.scheduler_v2.generator import (_load_recent_override_picks_lru,
                                               _pick_show_rule_content)

    source_type = override.get("source_type")
    if source_type not in _PICKED_SOURCES:
        return None
    rule = (station_rules_cache or {}).get(override.get("rule_uuid"))
    hard_end = hard_end_for(
        override=override, rule=rule, slot_dt=slot_dt, window_end=window_end,
        station_overrides_cache=station_overrides_cache, station_conf=station_conf,
        slot_seconds=slot_seconds, preemptions=station_preemptions_cache,
        rules_by_uuid=station_rules_cache)
    if hard_end <= slot_dt:
        return None

    min_days = int(override.get("min_days_between_repeats") or 7)
    try:
        committed = _load_recent_override_picks_lru(cur, station_name, slot_dt, min_days)
    except Exception:  # noqa: BLE001
        committed = {}

    def recent() -> dict:
        out = dict(committed)
        for p, dt in (in_flight_picks or {}).items():
            if p not in out or dt > out[p]:
                out[p] = dt
        return out

    def picker(override: dict):
        return lambda t, room: _pick_for(override, t, room)

    def _pick_for(override: dict, t: datetime.datetime, room: float):
        source_type = override.get("source_type")
        min_days = int(override.get("min_days_between_repeats") or 7)
        if source_type in ("show", "folder"):
            before = dict(rule_seq_cursors)
            content, seq_key = _pick_show_rule_content(
                override=override, station_name=station_name, recent=recent(),
                rule_seq_cursors=rule_seq_cursors, slot_dt=t,
                tail_before_dt=pass_window_start, prog_io=prog_io,
                station_conf=station_conf, authored_seconds=None, cur=cur,
                envelope_seconds=int(room))
            if content is None or float(content.duration or 0) > room:
                # In order: the next episode doesn't fit, so the run ends
                # here and it stays next (the pass's place is put back).
                rule_seq_cursors.clear()
                rule_seq_cursors.update(before)
                return None
            content.sequence_key = seq_key
            return content
        from krevon.programming.picker import pick_candidates_for_slot
        try:
            ranked = pick_candidates_for_slot(
                tag_name=override["source_ref"], when=t,
                min_days_between_repeats=min_days, recent_picks=recent(),
                prog_io=prog_io, station_name=station_name)
        except Exception:  # noqa: BLE001
            return None
        for c in ranked or []:
            d = float(getattr(c, "duration", 0) or 0)
            if 0 < d <= room:
                return SimpleNamespace(path=c.path, realpath=getattr(c, "realpath", None) or c.path,
                                       title=c.title, duration=d, sequence_key=None)
        return None

    card = _card_seconds(station_conf, slot_dt)
    placed = []

    def holding(pick):
        def pick_and_hold(t, room):
            c = pick(t, room)
            if c is not None:
                in_flight_picks[c.path] = t
                placed.append(c)
            return c
        return pick_and_hold

    anchors = [Anchor(a["at"], holding(picker(a["override"])), a["override"])
               for a in anchors_in(start=slot_dt, end=hard_end, slot_seconds=slot_seconds,
                                   station_overrides_cache=station_overrides_cache,
                                   station_rules_cache=station_rules_cache,
                                   preemptions=station_preemptions_cache)]
    missed: List[Anchor] = []
    pieces = lay_out(slot_dt, hard_end, holding(picker(override)), card,
                     anchors=anchors, missed=missed)
    if not any(p.content is not None for p in pieces):
        # Nothing at all to play here: the ordinary path decides (its
        # pickers and fallbacks), exactly as on any other station.
        for c in placed:
            in_flight_picks.pop(c.path, None)
        return None

    ids = _library_ids([p.content.realpath for p in pieces if p.content is not None])
    from krevon.programming.title_resolver import resolve_title
    for a in missed:
        src = a.source or {}
        cur.execute(
            "INSERT INTO schedule_decisions (station, slot_start, decision_kind, "
            "rationale, details_json) VALUES (?, ?, ?, ?, ?)",
            (station_name, a.at, "back_to_back",
             f"back to back: {src.get('label') or src.get('source_ref') or 'a show'} around "
             f"{a.at:%H:%M} didn't fit before {hard_end:%H:%M}, left out",
             json.dumps({"override_id": src.get("id"), "around": a.at.isoformat()})))
    for p in pieces:
        src = p.source or override
        if p.content is not None:
            title = (getattr(p.content, "title", None) or "").strip() or src.get("label") \
                or src.get("source_ref") or "?"
            if not src.get("rule_uuid"):
                try:
                    title = resolve_title(p.content.realpath)
                except Exception:  # noqa: BLE001
                    pass
            lib_id = ids.get(p.content.realpath)
            content_json = json.dumps(lib_id) if lib_id is not None else json.dumps([])
            why = (f"back to back: {title} {p.start:%H:%M:%S}-{p.end:%H:%M:%S} "
                   f"(run {slot_dt:%H:%M}-{hard_end:%H:%M})")
            if p.source is not None:
                why += f", around {src.get('start_time')}"
        else:
            title = "Station Break"
            content_json = json.dumps([])
            why = (f"back to back: {int((p.end - p.start).total_seconds()) // 60}m to "
                   f"{p.end:%H:%M} that no episode fits — bumps, the Station ID, the Coming Up card")
        cur.execute(
            "INSERT INTO schedule_decisions (station, slot_start, decision_kind, "
            "rationale, details_json) VALUES (?, ?, ?, ?, ?)",
            (station_name, p.start, "back_to_back", why,
             json.dumps({"override_id": src.get("id"), "run_start": slot_dt.isoformat(),
                         "run_end": hard_end.isoformat(),
                         "feature_seconds": p.feature_seconds,
                         "card_seconds": p.card_seconds,
                         "tail_seconds": p.tail_seconds if p.content is not None
                         else (p.end - p.start).total_seconds()})))
        _write_block(cur, station_name=station_name, piece=p, title=title,
                     plan_json=_plan_for(p, station_conf=station_conf, catalog=catalog),
                     content_json=content_json, override_id=src.get("id"),
                     slot_seconds=slot_seconds, decision_id=cur.lastrowid)
    return hard_end


def covering_fill(*, slot_dt: datetime.datetime, slot_seconds: int,
                  station_overrides_cache, station_rules_cache, preemptions) -> Optional[dict]:
    """The fill chunk whose stretch ``slot_dt`` is inside (its chunk began
    at or before it, its rule ends after it) — where a pass that starts
    mid-stretch picks the run up. None when no stretch covers it."""
    from krevon.scheduler_v2.generator import (_match_override_in_memory,
                                               _resolve_contested_override)
    found = []
    for o in station_overrides_cache or []:
        if o.get("rule_kind") != "fill":
            continue
        try:
            h, m = (int(x) for x in str(o.get("start_time") or "").split(":"))
        except ValueError:
            continue
        chunk = datetime.datetime.combine(slot_dt.date(), datetime.time(h, m))
        if chunk > slot_dt:
            continue
        rule = (station_rules_cache or {}).get(o.get("rule_uuid"))
        end = rule_end_on(rule, slot_dt.date())
        if end is None or slot_dt >= on_grid_up(end, slot_seconds):
            continue
        if not _match_override_in_memory([o], chunk, 0):
            continue            # not on this day / outside its dates
        found.append((chunk, o))
    if not found:
        return None
    latest = max(c for c, _ in found)
    return _resolve_contested_override([o for c, o in found if c == latest],
                                       preemptions or [], latest, station_rules_cache)


def _airs_here(override: dict, dark: bool, station_rules_cache) -> bool:
    if not dark:
        return True
    rule = (station_rules_cache or {}).get(override.get("rule_uuid")) or {}
    return bool(rule.get("airs_when_offair"))


def step(*, cur, station_conf: dict, station_name: str, slot_dt: datetime.datetime,
         window_end: datetime.datetime, slot_seconds: int, catalog, matches: list,
         dark: bool, prog_io, station_rules_cache: dict, station_overrides_cache: list,
         station_preemptions_cache: list, in_flight_picks: dict, rule_seq_cursors: dict,
         pass_window_start: datetime.datetime) -> Optional[datetime.datetime]:
    """One step of the generator's pass on a back-to-back station. Returns
    where the pass resumes (always on the grid), or None for the ordinary
    path (an appointment, the station's own cells, nothing to play)."""
    from krevon.scheduler_v2.generator import (_persist_offair_block,
                                               _resolve_contested_override)
    run = dict(cur=cur, station_conf=station_conf, station_name=station_name,
               window_end=window_end, slot_seconds=slot_seconds, catalog=catalog,
               prog_io=prog_io, station_rules_cache=station_rules_cache,
               station_overrides_cache=station_overrides_cache,
               station_preemptions_cache=station_preemptions_cache,
               in_flight_picks=in_flight_picks, rule_seq_cursors=rule_seq_cursors,
               pass_window_start=pass_window_start)
    grid = on_grid_up(slot_dt, slot_seconds)
    if grid == slot_dt:
        if matches:
            ov = _resolve_contested_override(matches, station_preemptions_cache or [],
                                             slot_dt, station_rules_cache)
            if ov.get("rule_kind") == "fill" and _airs_here(ov, dark, station_rules_cache):
                return apply_run(slot_dt=slot_dt, override=ov, **run)
            return None         # an appointment keeps its time: the ordinary path
        ov = covering_fill(slot_dt=slot_dt, slot_seconds=slot_seconds,
                           station_overrides_cache=station_overrides_cache,
                           station_rules_cache=station_rules_cache,
                           preemptions=station_preemptions_cache)
        if ov is not None and _airs_here(ov, dark, station_rules_cache):
            return apply_run(slot_dt=slot_dt, override=ov, **run)
        return None
    # Off the grid: the pass began after a block on the air that ends
    # between cells. Pick the stretch's run up here …
    ov = covering_fill(slot_dt=slot_dt, slot_seconds=slot_seconds,
                       station_overrides_cache=station_overrides_cache,
                       station_rules_cache=station_rules_cache,
                       preemptions=station_preemptions_cache)
    if ov is not None and _airs_here(ov, dark, station_rules_cache):
        end = apply_run(slot_dt=slot_dt, override=ov, **run)
        if end is not None:
            return end
    # … or, with no stretch here, bridge to the next cell (never leave
    # the pass off the grid, where appointments would be matched early).
    grid = min(grid, window_end)
    if grid <= slot_dt:
        return None
    if dark:
        _persist_offair_block(cur, station_name, slot_dt,
                              int(math.ceil((grid - slot_dt).total_seconds())))
        return grid
    piece = Piece(slot_dt, grid)
    cur.execute(
        "INSERT INTO schedule_decisions (station, slot_start, decision_kind, "
        "rationale, details_json) VALUES (?, ?, ?, ?, ?)",
        (station_name, slot_dt, "back_to_back",
         f"back to back: Coming Up card and bumpers to {grid:%H:%M}, the next cell",
         json.dumps({"bridge_seconds": (grid - slot_dt).total_seconds()})))
    _write_block(cur, station_name=station_name, piece=piece, title="Station Break",
                 plan_json=_plan_for(piece, station_conf=station_conf, catalog=catalog),
                 content_json=json.dumps([]), override_id=None,
                 slot_seconds=slot_seconds, decision_id=cur.lastrowid)
    return grid
