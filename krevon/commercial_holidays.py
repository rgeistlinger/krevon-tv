"""Holiday commercials in one place — which ads each holiday has, when
they air, and the likely ones not tagged yet.

2026-10-11: the holiday page was the only obvious place to change when
holiday commercials run, and the Commercials library showed pools but
neither when they play nor how to assign commercials to holiday pools.
The pieces existed in three places that never mentioned each
other: an ad's holiday is its occasion tag (commercial_meta — the
Commercials page's Occasion dropdown); WHEN a holiday's ads air is a
Pool Calendar rule naming that occasion (commercial_pool_rules); and an
occasion-tagged ad airs ONLY inside its rule's window (catalog).

This module joins them for the Commercials page's Holiday commercials
card, and finds the ads that sound like a holiday but aren't tagged
(their transcript or name mentions it — Santa, trick-or-treat …) for
the operator to confirm. Tagging stays the operator's call.
"""
from __future__ import annotations

import datetime
import os
import re
from typing import Any, Dict, List, Optional

from krevon.commercial_era import OCCASIONS, occasion_from_name

LABELS = {
    "christmas": "Christmas", "halloween": "Halloween",
    "thanksgiving": "Thanksgiving", "easter": "Easter",
    "valentines": "Valentine's Day", "july4th": "July 4th",
    "newyears": "New Year", "backtoschool": "Back to School",
}

# Words an ad for the holiday says. Whole words/phrases, case-blind.
KEYWORDS = {
    "christmas": ["christmas", "xmas", "santa", "santa claus", "sleigh",
                  "reindeer", "rudolph", "mistletoe", "jingle bells",
                  "merry", "north pole", "stocking", "stockings",
                  "nutcracker", "frosty", "season's greetings", "noel",
                  "elves", "holiday season", "gift wrap", "under the tree"],
    "halloween": ["halloween", "trick or treat", "trick-or-treat",
                  "trick or treaters", "costume", "costumes", "spooky",
                  "haunted", "jack o lantern", "jack-o-lantern", "pumpkin",
                  "pumpkins", "witch", "witches", "boo", "creepy",
                  "monster mash", "candy corn"],
    "thanksgiving": ["thanksgiving", "pilgrim", "pilgrims", "gobble",
                     "stuffing", "cranberry", "turkey day", "harvest"],
    "easter": ["easter", "easter bunny", "egg hunt", "easter eggs",
               "peeps", "jelly beans", "easter basket"],
    "valentines": ["valentine", "valentines", "valentine's",
                   "sweetheart", "be mine", "cupid"],
    "july4th": ["fourth of july", "4th of july", "independence day",
                "fireworks", "red white and blue", "firecracker"],
    "newyears": ["new year", "new year's", "new year's eve",
                 "auld lang syne", "resolution", "resolutions",
                 "countdown to midnight"],
    "backtoschool": ["back to school", "back-to-school", "school year",
                     "school supplies", "first day of school",
                     "backpack", "lunch box", "lunchbox"],
}
_KW_RES = {occ: [(kw, re.compile(r"(?<![a-z])" + re.escape(kw) + r"(?![a-z])"))
                 for kw in kws] for occ, kws in KEYWORDS.items()}

_MONTHS = ["", "Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug",
           "Sep", "Oct", "Nov", "Dec"]


def _db_path() -> str:
    from krevon.library_io import LibraryIO
    return LibraryIO().db_path


def _default_share() -> int:
    from krevon.programming.pool_calendar_io import DEFAULT_HOLIDAY_SHARE
    return DEFAULT_HOLIDAY_SHARE


def _counts() -> Dict[str, int]:
    from krevon.db_util import connect_db
    with connect_db(_db_path()) as cx:
        return dict(cx.execute(
            "SELECT m.occasion, COUNT(*) FROM commercial_meta m JOIN "
            "library_entries le ON le.realpath = m.realpath WHERE "
            "le.category = 'commercials' AND m.occasion IS NOT NULL AND "
            "COALESCE(m.retired, 0) = 0 GROUP BY m.occasion").fetchall())


def window_text(rule: Dict[str, Any]) -> str:
    if rule.get("mode") == "date_range":
        return f"{rule.get('start_date') or '?'} → {rule.get('end_date') or '?'}"
    return (f"{_MONTHS[int(rule.get('start_month') or 0)]} "
            f"{rule.get('start_day')} → "
            f"{_MONTHS[int(rule.get('end_month') or 0)]} {rule.get('end_day')}")


def next_start(rule: Dict[str, Any], now: datetime.datetime
               ) -> Optional[datetime.date]:
    """The next day this rule's window opens (annual), or its start date."""
    try:
        if rule.get("mode") == "date_range":
            d = datetime.date.fromisoformat(str(rule.get("start_date")))
            return d if d >= now.date() else None
        m, day = int(rule["start_month"]), int(rule["start_day"])
        d = datetime.date(now.year, m, day)
        return d if d >= now.date() else datetime.date(now.year + 1, m, day)
    except (KeyError, TypeError, ValueError):
        return None


def _rules_for(occ: str, rules: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [r for r in rules
            if (r.get("pool_type") or "commercial") == "commercial"
            and occ in (r.get("pools") or [])]


def overview(now: Optional[datetime.datetime] = None,
             with_likely: bool = True) -> List[Dict[str, Any]]:
    """One row per holiday: its ads, when they air, and its status."""
    from krevon.programming.pool_calendar_io import PoolCalendarIO, is_active_at
    now = now or datetime.datetime.now()
    counts = _counts()
    rules = PoolCalendarIO().list_rules()
    out = []
    for occ in OCCASIONS:
        mine = _rules_for(occ, rules)
        on = [r for r in mine if r.get("enabled")]
        airing = any(is_active_at(r, now) for r in on)
        nxt = min((d for d in (next_start(r, now) for r in on) if d),
                  default=None)
        primary = (on or mine or [None])[0]
        out.append({
            "occasion": occ, "label": LABELS.get(occ, occ),
            "count": int(counts.get(occ, 0)),
            "airing_now": airing,
            "next_start": nxt.isoformat() if nxt and not airing else None,
            "enabled": bool(on),
            "window": window_text(primary) if primary else None,
            "rule_id": primary.get("id") if primary else None,
            "start_month": primary.get("start_month") if primary else None,
            "start_day": primary.get("start_day") if primary else None,
            "end_month": primary.get("end_month") if primary else None,
            "end_day": primary.get("end_day") if primary else None,
            "other_rules": max(0, len(mine) - 1),
            "share": (primary.get("share") if primary and primary.get("share") is not None
                      else _default_share()),
        })
    if with_likely:
        for row in out:
            try:
                row["likely"] = sum(1 for x in suggest(row["occasion"], 10 ** 6)
                                    if x["strong"])
            except Exception:  # noqa: BLE001 — no transcripts yet
                row["likely"] = 0
    return out


def matches(occ: str, text: str) -> List[str]:
    t = (text or "").lower()
    return [kw for kw, rx in _KW_RES.get(occ, []) if rx.search(t)]


def suggest(occ: str, limit: int = 60) -> List[Dict[str, Any]]:
    """Year-round ads that sound like this holiday: their transcript,
    their name, or their filename mentions it. Strongest first."""
    if occ not in OCCASIONS:
        raise ValueError(f"unknown holiday {occ!r}")
    from krevon.commercial_io import _ad_names, _said_texts
    from krevon.db_util import connect_db
    db = _db_path()
    said, named = _said_texts(db), _ad_names(db)
    with connect_db(db) as cx:
        rows = cx.execute(
            "SELECT le.realpath, le.duration, m.decade FROM library_entries le "
            "LEFT JOIN commercial_meta m ON m.realpath = le.realpath WHERE "
            "le.category = 'commercials' AND m.occasion IS NULL AND "
            "COALESCE(m.retired, 0) = 0").fetchall()
    out = []
    for rp, dur, decade in rows:
        hits = matches(occ, said.get(rp, "")) + [
            h for h in matches(occ, named.get(rp, "")) if h]
        if occasion_from_name(rp) == occ:
            hits.append("its file name")
        hits = list(dict.fromkeys(hits))
        if not hits:
            continue
        # One generic word ("merry", "boo", "witch") alone is weak; the
        # holiday's own name, or two different signals, is strong.
        stems = {re.sub(r"(es|s)$", "", h) for h in hits}   # witch = witches
        strong = any(h in (occ, LABELS[occ].lower(), "its file name")
                     or " " in h for h in hits) or len(stems) >= 2
        out.append({"realpath": rp, "name": os.path.basename(rp),
                    "ad_name": named.get(rp), "duration": dur,
                    "decade": decade, "said": (said.get(rp) or "")[:160],
                    "hits": hits, "strong": strong})
    out.sort(key=lambda x: (not x["strong"], -len(x["hits"]), x["name"]))
    return out[:limit]


def set_window(occ: str, start_month: int, start_day: int, end_month: int,
               end_day: int, enabled: bool = True,
               share: Optional[int] = None) -> Dict[str, Any]:
    """When this holiday's ads air (every year). Updates its calendar
    rule, or makes one ("<Holiday> (auto)") when it has none."""
    from krevon.programming.pool_calendar_io import PoolCalendarIO
    if occ not in OCCASIONS:
        raise ValueError(f"unknown holiday {occ!r}")
    io = PoolCalendarIO()
    mine = _rules_for(occ, io.list_rules())
    payload = {"mode": "annual", "start_month": int(start_month),
               "start_day": int(start_day), "end_month": int(end_month),
               "end_day": int(end_day), "enabled": bool(enabled)}
    if share is not None:
        payload["share"] = int(share)
    if mine:
        rule = (([r for r in mine if r.get("enabled")] or mine)[0])
        return io.update_rule(int(rule["id"]), payload)
    return io.create_rule({**payload, "name": f"{LABELS[occ]} (auto)",
                           "pools": [occ], "pool_type": "commercial"})
