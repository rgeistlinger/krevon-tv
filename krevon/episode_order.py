"""Broadcast order for a show's episodes — the order sequences play in.

Regular episodes run by (season, episode). Specials (season 0) are
slotted by air date: right after the last regular episode that aired
before them. Sorting season 0 first put Doctor Who's 2008-10 specials
(The Next Doctor … The End of Time) at the very START of a sequence,
before the first episode; files filed the TMDB way as specials (Archer's
'Heart of Archness', aired just before season 3) belong where they aired.
Specials without an air date go at the end. Unnumbered files (no season
or episode) sort last, by path, as before. A wrong, too-late air date on
one regular episode can't drag specials forward (suffix-minimum dates).

A show folder can hold more than one series (Josie_Pussycats: the 1970
original and 1972's 'in Outer Space', each its own TMDB show, both
S01E01..). Rows carrying tmdb_show_id are grouped by series and each
series plays whole, earliest-premiering first — never interleaved.
"""
from __future__ import annotations

from typing import Any, Dict, List


def _num(v):
    return float("inf") if v is None else v


def _date(r: Dict[str, Any]) -> str:
    d = (r.get("episode_air_date") or "").strip()
    return d[:10] if len(d) >= 10 else ""


def broadcast_order(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """rows: dicts with season_number, episode_number, episode_air_date,
    realpath and (optionally) tmdb_show_id. Returns them in broadcast
    order."""
    series: Dict[Any, List[Dict[str, Any]]] = {}
    for r in rows:
        series.setdefault(r.get("tmdb_show_id"), []).append(r)
    if len(series) <= 1:
        return _one_series(rows)
    # Rows not yet identified (None) belong with the show's main series
    # — the one holding the most files — rather than forming their own.
    if None in series:
        main = max((k for k in series if k is not None),
                   key=lambda k: len(series[k]))
        series[main] += series.pop(None)

    def premiere(k):
        dates = [_date(r) for r in series[k] if _date(r)]
        return (0, min(dates), "") if dates else \
            (1, "", min(r.get("realpath") or "" for r in series[k]))
    out: List[Dict[str, Any]] = []
    for k in sorted(series, key=premiere):
        out += _one_series(series[k])
    return out


def _one_series(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    def key(r):
        return (_num(r.get("season_number")), _num(r.get("episode_number")),
                r.get("realpath") or "")
    regular = sorted((r for r in rows if r.get("season_number") != 0), key=key)
    specials = [r for r in rows if r.get("season_number") == 0]
    dated = sorted((r for r in specials if _date(r)),
                   key=lambda r: (_date(r), _num(r.get("episode_number")),
                                  r.get("realpath") or ""))
    undated = sorted((r for r in specials if not _date(r)), key=key)
    # A regular episode's slotting date is the earliest date from it
    # onward: one wrong, too-late date (Doctor Who has a Series 3 episode
    # dated 2021) mustn't pull every earlier special in ahead of it.
    eff: List[str] = [""] * len(regular)
    low = ""
    for k in range(len(regular) - 1, -1, -1):
        d = _date(regular[k])
        if d and (not low or d < low):
            low = d
        eff[k] = low if d else ""
    out: List[Dict[str, Any]] = []
    i = 0
    for k, r in enumerate(regular):
        d = eff[k]
        if d:
            while i < len(dated) and _date(dated[i]) < d:
                out.append(dated[i])
                i += 1
        out.append(r)
    return out + dated[i:] + undated


def keep_start(old: List[str], new: List[str]) -> List[str]:
    """`new` (a sequence's files in broadcast order), rotated to begin
    where the operator's sequence began when that was deliberate.

    Some sequences start mid-show on purpose (Stargate SG-1 runs
    S5 → S10, then wraps to S1 → S4). Such an order is a rotation: it
    begins at X and ends with an episode that comes BEFORE X in broadcast
    order. Rebuilding or re-sorting it into plain broadcast order threw
    that away. A sequence that merely began wrong (Doctor Who's specials
    sorted first, ending with the last episode) isn't a rotation and
    gets plain broadcast order."""
    if not old or not new or old[0] == new[0] or old[0] not in new \
            or old[-1] not in new:
        return new
    i = new.index(old[0])
    if new.index(old[-1]) >= i:
        return new
    return new[i:] + new[:i]
