"""Episodes TMDB lists that no library file covers.

One answer for the Health page (nightly, "episodes missing") and the
show page (greyed "Missing" rows in each season), so the two never
disagree. 2026-10-01: four Miami Vice episodes were missing for
months behind duplicate files and nobody could see it.

A file covers:
  * the TMDB episodes recorded inside it (episode_segments — a
    double-length two-parter, Punky's two-story half-hours), else
  * the episode it's pinned to (split numbering, title/content pins),
  * else its own season/episode number.

Only seasons the library holds at least one episode of are checked
(a show you have two seasons of isn't "missing" the other six), never
specials, never episodes that haven't aired, never TMDB's placeholder
entries ("Episode 23" with no description — Growing Pains S2 has four),
and never seasons whose verification is switched off (exempt: Arrested
Development's remix, whose episodes TMDB doesn't list).

A gap is CONFIRMED only when the files either side of it are proven to
be what they claim (dialogue-verified, or proven by hand in
episode_proofs). An unproven neighbour may itself BE the "missing"
episode under the wrong number: DuckTales S1's rip file "E54" was
Launchpad's First Crash, so "E55 missing" sent the operator sourcing
an episode already there, while Jungle Duck was the real gap
(2026-10-03). Such a
gap is reported "unconfirmed", naming the neighbour to check first.
"""
from __future__ import annotations

import datetime
import re
from collections import defaultdict
from typing import Any, Dict, List, Optional, Set, Tuple

_PLACEHOLDER = re.compile(r"Episode \d+", re.IGNORECASE)


def _covered(conn, show_tag: Optional[str]) -> Dict[Tuple[str, int], Dict[str, Any]]:
    """(tag, tmdb_show_id) -> {"title": .., "seasons": {season: set(eps)}}."""
    sql = ("SELECT le.realpath, le.derived_tag, le.tmdb_show_id, "
           "le.season_number, le.episode_number, le.show_title "
           "FROM library_entries le WHERE le.category = 'shows' "
           "AND le.tmdb_show_id IS NOT NULL AND le.season_number IS NOT NULL "
           "AND le.episode_number IS NOT NULL")
    args: List[Any] = []
    if show_tag:
        sql += " AND le.derived_tag = ?"
        args.append(show_tag)
    try:
        segs: Dict[str, List[Tuple[int, int]]] = defaultdict(list)
        q = ("SELECT s.path, s.tmdb_season, s.tmdb_episode FROM "
             "episode_segments s")
        for p, s, e in conn.execute(q + " ORDER BY s.path, s.part"):
            segs[p].append((int(s), int(e)))
    except Exception:  # noqa: BLE001 — table not created yet
        segs = {}
    try:
        pins = {p: (int(s), int(e)) for p, s, e in conn.execute(
            "SELECT path, tmdb_season, tmdb_episode FROM episode_pins")}
    except Exception:  # noqa: BLE001
        pins = {}
    out: Dict[Tuple[str, int], Dict[str, Any]] = {}
    for rp, tag, sid, sn, en, title in conn.execute(sql, args):
        d = out.setdefault((tag, int(sid)), {"title": title or tag,
                                             "seasons": defaultdict(set)})
        for s, e in (segs.get(rp) or [pins.get(rp) or (int(sn), int(en))]):
            d["seasons"][s].add(e)
    return out


def _ensure_proofs(conn) -> None:
    conn.execute("CREATE TABLE IF NOT EXISTS episode_proofs ("
                 "  path TEXT PRIMARY KEY, how TEXT, proved_by TEXT,"
                 "  proved_at TEXT DEFAULT CURRENT_TIMESTAMP)")


def record_proof(conn, path: str, how: str, by: str = "hand") -> None:
    """A file proven by hand to be the episode it claims (plot check,
    an OpenSubtitles text match under its own number + title)."""
    _ensure_proofs(conn)
    conn.execute("INSERT INTO episode_proofs (path, how, proved_by) "
                 "VALUES (?,?,?) ON CONFLICT(path) DO UPDATE SET "
                 "how = excluded.how, proved_by = excluded.proved_by, "
                 "proved_at = CURRENT_TIMESTAMP", (path, how, by))


def _neighbours(conn, show_tag: Optional[str]
                ) -> Dict[Tuple[str, int, int], bool]:
    """(tag, season, slot) -> proven, for every slot a file occupies.

    A slot is proven only when EVERY file claiming it is (two files both
    labelled E54, one of them unproven, is the DuckTales shape — it used
    to depend on which row was read last), and a file that holds several
    episodes (episode_segments) occupies every one of them (review
    2026-10-03)."""
    try:
        proofs = {r[0] for r in conn.execute(
            "SELECT path FROM episode_proofs")}
    except Exception:  # noqa: BLE001 — table not created yet
        proofs = set()
    try:
        aligned = {r[0] for r in conn.execute(
            "SELECT path FROM content_verify WHERE verdict = 'aligned'")}
    except Exception:  # noqa: BLE001
        aligned = set()
    try:
        pins = {p: (int(s), int(e)) for p, s, e in conn.execute(
            "SELECT path, tmdb_season, tmdb_episode FROM episode_pins")}
    except Exception:  # noqa: BLE001
        pins = {}
    try:
        segs: Dict[str, List[Tuple[int, int]]] = defaultdict(list)
        for p, s, e in conn.execute(
                "SELECT path, tmdb_season, tmdb_episode FROM "
                "episode_segments ORDER BY path, part"):
            segs[p].append((int(s), int(e)))
    except Exception:  # noqa: BLE001
        segs = {}
    sql = ("SELECT realpath, derived_tag, season_number, episode_number "
           "FROM library_entries WHERE category = 'shows' AND "
           "season_number IS NOT NULL AND episode_number IS NOT NULL")
    args: List[Any] = []
    if show_tag:
        sql += " AND derived_tag = ?"
        args.append(show_tag)
    out: Dict[Tuple[str, int, int], bool] = {}
    for rp, tag, sn, en in conn.execute(sql, args):
        proven = rp in aligned or rp in proofs
        for s, e in (segs.get(rp) or [pins.get(rp) or (int(sn), int(en))]):
            out[(tag, s, e)] = out.get((tag, s, e), True) and proven
    return out


def _exempt(conn) -> Set[Tuple[str, int]]:
    try:
        return {(t, int(s)) for t, s in conn.execute(
            "SELECT derived_tag, season_number FROM content_verify_exempt")}
    except Exception:  # noqa: BLE001
        return set()


def missing(conn, show_tag: Optional[str] = None,
            fetch: bool = False) -> List[Dict[str, Any]]:
    """Missing episodes, sorted by show, season, episode.

    fetch=False reads only the cached TMDB season lists (instant — for
    page loads); fetch=True fills the cache from TMDB first (the
    nightly health pass does that, so pages stay fast)."""
    from krevon import content_verify as cv
    today = datetime.date.today().isoformat()
    exempt = _exempt(conn)
    slots = _neighbours(conn, show_tag)
    occupied: Dict[Tuple[str, int], List[int]] = defaultdict(list)
    for (t, s, e) in slots:
        occupied[(t, s)].append(e)
    for v in occupied.values():
        v.sort()
    out: List[Dict[str, Any]] = []
    for (tag, sid), d in sorted(_covered(conn, show_tag).items()):
        for season, have in sorted(d["seasons"].items()):
            if season <= 0 or (tag, season) in exempt:
                continue
            if fetch:
                try:
                    eps = cv._season_episodes(conn, sid, season)
                except Exception:  # noqa: BLE001 — TMDB down: try tomorrow
                    eps = None
            else:
                row = conn.execute(
                    "SELECT episodes_json FROM content_verify_seasons "
                    "WHERE tmdb_show_id = ? AND season = ?",
                    (sid, season)).fetchone()
                import json
                eps = json.loads(row[0]) if row else None
            for e in eps or []:
                n = e.get("episode")
                if n is None or int(n) in have:
                    continue
                name = (e.get("name") or "").strip()
                air = (e.get("air_date") or "")[:10]
                if not air or air > today:
                    continue            # unaired / unannounced
                if _PLACEHOLDER.fullmatch(name) and not (e.get("overview") or "").strip():
                    continue            # TMDB filler, not a real episode
                # The nearest FILE on each side, not just the next
                # number: in a run of gaps (E07 and E08 missing) the
                # file at E09 may be E07 under the wrong number, and
                # E07 never looked that far.
                doubt = []
                have_slots = occupied.get((tag, season), [])
                below = [k for k in have_slots if k < int(n)]
                above = [k for k in have_slots if k > int(n)]
                for k in ([below[-1]] if below else []) \
                        + ([above[0]] if above else []):
                    if not slots[(tag, season, k)]:
                        doubt.append(f"E{k:02d}")
                out.append({"show_tag": tag, "show_title": d["title"],
                            "season": season, "episode": int(n),
                            "name": name, "air_date": air,
                            "overview": e.get("overview") or "",
                            "confirmed": not doubt, "doubt": doubt})
    return out


def by_season(items: List[Dict[str, Any]]) -> Dict[int, List[Dict[str, Any]]]:
    g: Dict[int, List[Dict[str, Any]]] = defaultdict(list)
    for m in items:
        g[m["season"]].append({k: m[k] for k in
                               ("episode", "name", "air_date", "overview")})
    return dict(g)


def health_lines(items: List[Dict[str, Any]]) -> List[str]:
    """One finding per season: 'Miami Vice S02 (3): E12 Definitely
    Miami; E17 French Twist; E19 Payback'."""
    g: Dict[Tuple[str, int], List[Dict[str, Any]]] = defaultdict(list)
    for m in items:
        g[(m["show_title"], m["season"])].append(m)
    def one(m):
        line = f"E{m['episode']:02d} {m['name']}"
        if not m.get("confirmed", True):
            line += (" [unconfirmed — prove " + "/".join(m["doubt"])
                     + " first: it may be this episode]")
        return line
    return [f"{t} S{s:02d} ({len(ms)}): " + "; ".join(one(m) for m in ms)
            for (t, s), ms in sorted(g.items())]
