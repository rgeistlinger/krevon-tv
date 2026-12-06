"""DST-aware naive-datetime advancement helpers.

Krevon stores all schedule datetimes as **naive local time** (no
tzinfo) — the schema in `liquid_io.py` predates tz-aware handling
and the schedule grid is authored in local wall-clock terms
(Sunday hour 14 = SG-1). That model works fine UNTIL a schedule
generation crosses a DST transition:

  * **Fall-back (Nov 1, 2026 in US/Eastern):** 02:00 EDT happens,
    then the clock jumps back to 01:00 EST. The wall-clock hour
    01:00-02:00 effectively repeats. Naive `cursor + timedelta(s)`
    silently skips the second occurrence — the second 01:xx hour
    gets no schedule data at all.

  * **Spring-forward (Mar 8, 2027 in US/Eastern):** 02:00 EST
    jumps directly to 03:00 EDT. The wall-clock 02:00-03:00 hour
    doesn't exist. Naive math constructs a datetime that's not a
    real instant; players reading it tune in at "02:15" and find
    nothing.

This module provides `advance_local_naive` — converts a naive
local datetime to an aware UTC instant, advances by `timedelta`
seconds, and converts back to naive local. Net effect:

  * **Fall-back:** cursor at 01:30 EDT (UTC 05:30) + 30min →
    UTC 06:00 → naive "02:00" (EDT) → +30min → UTC 06:30 →
    naive "01:30" (EST, the second 01:30). The cursor REWINDS
    in naive terms but advances monotonically in real time. The
    scheduler writes 2× rows for the repeated 01:xx hour, both
    with the SAME naive `start_time` label.

  * **Spring-forward:** cursor at 01:30 EST (UTC 06:30) + 30min →
    UTC 07:00 → naive "03:00" (EDT, since 02:00 EST doesn't exist).
    The cursor skips the non-existent 02:00 EDT hour cleanly.

**Storage ambiguity on fall-back is accepted.** Two rows with
duplicate naive `start_time` strings can't be disambiguated by a
naive `block_at_time(now)` query — the player serves whichever the
DB returns first (lower rowid = the EDT block). At the second
01:30 (EST), the viewer sees the previously-aired EDT block
"replay." Design decision 2026-05-11: this matches what most cable
feeds do on fall-back; acceptable.

The "expensive path" — migrating `liquid_blocks.start_time` to
UTC + updating every consumer — would let both rows fire distinctly.
Out of scope for this fix; if it becomes important pre-public-release,
file a separate backlog item.

Spec: `backlog/dst_transitions.md`.
"""

from __future__ import annotations

import datetime
import logging
import os
import time

from typing import Optional

_l = logging.getLogger("Krevon.dst_utils")


def _local_zone():
    """Return the system local timezone object.

    Strategy:
      1. If `TZ` env var is set + zoneinfo can find it → return that
         (matches what mktime/localtime are using inside the
         container).
      2. Else fall back to `datetime.now().astimezone().tzinfo` which
         is the timezone Python infers from the OS — usually correct
         on a non-containerized machine.
      3. As an absolute last resort, return UTC. In that case
         advance_local_naive becomes a pass-through (naive == UTC,
         no DST risk), which is safe but unhelpful.
    """
    tz_name = os.environ.get("TZ", "").strip()
    if tz_name:
        try:
            from zoneinfo import ZoneInfo
            return ZoneInfo(tz_name)
        except Exception as e:
            _l.debug("zoneinfo lookup for TZ=%r failed: %s", tz_name, e)
    # OS-inferred fallback. Works on macOS / non-container Linux.
    try:
        tz = datetime.datetime.now().astimezone().tzinfo
        if tz is not None:
            return tz
    except Exception:
        pass
    return datetime.timezone.utc


# Cache the resolved zone at module load. The container's TZ doesn't
# change mid-run — re-resolving on every cursor advance would be
# silly overhead.
_LOCAL_TZ = _local_zone()


# Module-level cache: naive datetime → aware UTC instant that the
# helper most recently produced FOR that naive value. Lets the
# helper handle ambiguous-naive inputs correctly during a forward
# cursor walk across fall-back, where the same wall-clock string
# (e.g. "01:30") refers to two distinct UTC instants. Without this
# cache, every input is interpreted as fold=0 (the first occurrence,
# i.e. EDT), and a cursor that walks past the transition would loop
# backwards: 01:30 EDT → 01:00 EST → "01:00" reinterpreted as EDT
# → 01:30 EDT → loop.
#
# The cache is bounded (most-recent N entries) since for a cursor
# walk we only ever need the last-produced value. Single-threaded
# generation per regen call means no race concerns; concurrent
# regens would each contribute their own naive→utc pairs, all
# correct.
_aware_utc_for_naive: dict[datetime.datetime, datetime.datetime] = {}
_CACHE_MAX = 256


def reset_cursor_state() -> None:
    """Clear the naive→aware-UTC cache. Tests call this between
    scenarios to keep state from bleeding across; not needed in
    production (the cache grows bounded and self-corrects)."""
    _aware_utc_for_naive.clear()


def advance_local_naive(
    naive_dt: datetime.datetime,
    seconds: float,
    *,
    fold: int = 0,
) -> datetime.datetime:
    """Advance a naive local datetime by `seconds`, respecting DST.

    Internally maintains a naive→aware-UTC mapping so that a
    cursor walking past a fall-back transition correctly returns
    monotonically-advancing real-time values even though the naive
    labels repeat. See module docstring.

    `fold` is the disambiguation hint used ONLY for the FIRST
    interpretation of a naive value (when the cache has no prior
    entry). Default `fold=0` picks the first wall-clock occurrence
    (DST-active, e.g. EDT) — natural for the start of a forward
    cursor walk.

    Returns a naive local datetime suitable for the caller's
    existing storage path (no tzinfo). Both spring-forward and
    fall-back are handled:
      * Spring-forward: cursor at 01:30 EST + 30min → naive "03:00"
        (skipping non-existent 02:00).
      * Fall-back: cursor at 01:30 EDT + 30min → naive "01:00"
        (the second 01:00, EST). The next call reads the cache for
        "01:00" and continues forward correctly.
    """
    if _LOCAL_TZ is datetime.timezone.utc:
        # Local zone resolves to UTC — DST doesn't apply. Naive math
        # is correct by construction.
        return naive_dt + datetime.timedelta(seconds=seconds)

    # Look up the aware UTC for this naive datetime. Cache hit means
    # an earlier call produced this naive value; reuse the same UTC
    # so the cursor stays forward-walking through ambiguity. Cache
    # miss means this is a fresh entry point (e.g. the very first
    # call in a regen) — use the fold hint.
    aware_utc = _aware_utc_for_naive.get(naive_dt)
    if aware_utc is None:
        aware_local = naive_dt.replace(tzinfo=_LOCAL_TZ, fold=fold)
        aware_utc = aware_local.astimezone(datetime.timezone.utc)

    advanced_utc = aware_utc + datetime.timedelta(seconds=seconds)
    advanced_local = advanced_utc.astimezone(_LOCAL_TZ)
    naive_result = advanced_local.replace(tzinfo=None)

    # Remember which aware UTC produced this naive value so the
    # next call can resolve ambiguity correctly.
    _aware_utc_for_naive[naive_result] = advanced_utc
    # Bound the cache. When it grows past _CACHE_MAX, evict the
    # oldest entries (we don't preserve insertion order on a
    # plain dict pre-3.7 but 3.12 maintains it).
    if len(_aware_utc_for_naive) > _CACHE_MAX:
        # Pop arbitrary half — simple bound, not LRU. The walks
        # we care about are bounded (max blocks per regen) so
        # capacity rarely matters.
        for k in list(_aware_utc_for_naive.keys())[:_CACHE_MAX // 2]:
            _aware_utc_for_naive.pop(k, None)

    return naive_result


def block_end(start: datetime.datetime, seconds: float) -> datetime.datetime:
    """Naive local end of a block of `seconds` starting at `start`.

    Spring-forward (2027-03-14, 02:00 → 03:00): the clock skips an hour,
    so a block that runs into or across it ends an hour LATER on the
    clock than start + seconds says:
      * an end INSIDE the missing hour ('02:30' for 60 min from 01:30)
        names a time that never comes → 03:30;
      * an end BEYOND it (2 hours from 01:00 → naive '03:00') is one
        real hour short → 04:00. This case was missed: the block was
        stored 01:00–03:00, a single real hour for a two-hour plan,
        while the slot cursor put the next block at 04:00 (review
        2026-10-03).
    An end exactly at the gap's start ('02:00') is the same instant as
    03:00 and stays. Fall-back is untouched: naive math keeps the
    repeated hour once (the generator's fall-back guard relies on it)."""
    naive = start + datetime.timedelta(seconds=seconds)
    if _LOCAL_TZ is datetime.timezone.utc:
        return naive

    def real(dt: datetime.datetime) -> datetime.datetime:
        return (dt.replace(tzinfo=_LOCAL_TZ, fold=0)
                .astimezone(datetime.timezone.utc)
                .astimezone(_LOCAL_TZ).replace(tzinfo=None))

    def missing(dt: datetime.datetime) -> bool:
        return real(dt) != dt
    if missing(naive):
        if missing(naive - datetime.timedelta(seconds=1)):
            return real(naive)
        return naive                      # exactly the gap's start
    try:
        true_end = (start.replace(tzinfo=_LOCAL_TZ, fold=0)
                    .astimezone(datetime.timezone.utc)
                    + datetime.timedelta(seconds=seconds)
                    ).astimezone(_LOCAL_TZ).replace(tzinfo=None)
    except (OverflowError, ValueError):
        return naive
    return true_end if true_end > naive else naive


def real_seconds(start: datetime.datetime, end: datetime.datetime) -> float:
    """Seconds that really pass between two naive local labels. On the
    spring-forward night an hour of the clock never happens, so a block
    labelled 01:00–04:00 is two hours of air, not three — and a plan
    sized from the labels carried an hour of filler nobody would see.
    Everywhere else (fall-back included: the naive timeline holds the
    repeated hour once) it is simply end − start."""
    naive = (end - start).total_seconds()
    if _LOCAL_TZ is datetime.timezone.utc:
        return naive
    try:
        true = (end.replace(tzinfo=_LOCAL_TZ, fold=0)
                .astimezone(datetime.timezone.utc)
                - start.replace(tzinfo=_LOCAL_TZ, fold=0)
                .astimezone(datetime.timezone.utc)).total_seconds()
    except (OverflowError, ValueError):
        return naive
    return true if 0 <= true < naive else naive


def crosses_dst_transition(
    start: datetime.datetime, end: datetime.datetime,
) -> bool:
    """True iff the naive-local interval [start, end) crosses a DST
    transition in the local zone. Useful for diagnostic logging /
    test scaffolding — the actual fix doesn't need this since
    advance_local_naive handles transitions transparently.

    Both endpoints are naive (the schedule's storage format).
    """
    if _LOCAL_TZ is datetime.timezone.utc:
        return False
    try:
        s_aware = start.replace(tzinfo=_LOCAL_TZ, fold=0)
        e_aware = end.replace(tzinfo=_LOCAL_TZ, fold=0)
        s_dst = s_aware.dst()
        e_dst = e_aware.dst()
        if s_dst is None or e_dst is None:
            return False
        return s_dst != e_dst
    except Exception:
        return False
