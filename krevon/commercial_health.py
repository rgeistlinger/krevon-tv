"""Commercial health — find the ads that were cut wrong.

2026-10-10: many commercials contained parts of other commercials or
were incomplete because they were cut wrong. Most of the vault
came out of compilation reels split at fade-to-black + silence
(commercial_ingest.split_into_clips); a missed or misplaced boundary
leaves:

  - several ads living as one clip ("Dragon Warrior Ad Etc", 194 s,
    a clean break every ~30 s);
  - a scrap of the neighbouring ad at the head or tail ("90s Commercials
    S02.E34": 3 s of the previous ad, a fade, then a full 30);
  - fragments too short to be an ad at all.

This module only FINDS and EXPLAINS — it never changes a file. Each
suspect gets a proposal; the operator decides on the Commercials page:

  split → the existing Split ingest (the splitter cuts at the same
          breaks this check found; pieces under 10 s — the scraps — are
          dropped), reviewed and landed like any ingest, the original
          soft-retired;
  cull  → commercial_ingest.cull_commercial (quarantine / drain);
  keep  → remembered for good: never flagged again while the file is
          unchanged. Some were cut short on purpose (the Slap Chop
          commercials end on one of the pitchman's zingers) — those are
          kept before they're ever shown (KEEP_PHRASES).

The break test is the splitter's own (its silence/black thresholds and
its "black, or a long silence" rule), so a proposed split is exactly the
split the ingest will make.
"""
from __future__ import annotations

import datetime
import json
import logging
import os
from typing import Any, Dict, List, Optional, Tuple

_log = logging.getLogger("Krevon.commercial_health")

# Broadcast spot lengths. A clip this long (± tolerance) is one ad cut
# right, whatever breaks it has inside (an end card's own fade).
SPOT_LENGTHS = (10, 15, 20, 30, 45, 60, 90, 120)
FRAGMENT_S = 8.0        # shorter than any spot: a leftover
EDGE_S = 1.0            # a break this close to an edge is the edge
EDGE_TOUCH_S = 0.3      # a gap reaching this close to an edge: lead-in
SCRAP_MIN_S = 0.75      # less sound than this before/after a break: none
LONG_S = 65.0           # longer, not a 90/120, nothing to cut at: a look

# Transcript phrases that mark a clip as cut on purpose (kept, never
# flagged). 2026-10-10.
KEEP_PHRASES = ("slap chop", "slapchop", "slap-chop")

_DDL = (
    "CREATE TABLE IF NOT EXISTS commercial_health ("
    "  realpath TEXT PRIMARY KEY, size INTEGER, mtime REAL,"
    "  duration REAL, checked_at TEXT,"
    "  verdict TEXT,"           # 'ok' | 'suspect'
    "  reasons TEXT,"           # JSON [{code, text}]
    "  proposal TEXT,"          # JSON {kind: split|cull|look, ...}
    "  breaks TEXT,"            # JSON [seconds]
    "  decision TEXT,"          # NULL | 'keep' | 'split' | 'cull'
    "  decided_by TEXT, decided_at TEXT, job_id INTEGER,"
    "  cross TEXT)")


def _conn():
    from krevon.db_util import connect_db
    from krevon.library_io import LibraryIO
    conn = connect_db(LibraryIO().db_path)
    conn.execute(_DDL)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(commercial_health)")}
    if "cross" not in cols:
        # The cross-check's answer (commercial_dupes): {reasons, proposal,
        # related} — duplicates, reels whose ads we already have.
        conn.execute("ALTER TABLE commercial_health ADD COLUMN cross TEXT")
    return conn


def _now() -> str:
    return datetime.datetime.now().isoformat(timespec="seconds")


def is_spot(seconds: float, tol: Optional[float] = None) -> bool:
    return any(abs(seconds - s) <= (tol if tol is not None
                                    else max(1.0, 0.04 * s))
               for s in SPOT_LENGTHS)


# ---------------------------------------------------------------------
# The check
# ---------------------------------------------------------------------

def gaps_in(silences: List[Tuple[float, float]],
            blacks: List[Tuple[float, float]],
            duration: float) -> List[Tuple[float, float]]:
    """Clean breaks inside the clip — the splitter's 'strong' boundaries
    (a silence that's black too, or a long one) as (start, end) spans.
    A gap that touches either edge is the clip's own lead-in / run-out
    (a second of black before the ad starts), not a break."""
    from krevon.commercial_ingest import _LONG_SILENCE_S

    def black(s, e):
        return any(min(e, be) > max(s, bs) for bs, be in blacks)
    out = sorted({(round(s, 2), round(e, 2)) for s, e in silences
                  if (e - s) >= _LONG_SILENCE_S or black(s, e)})
    return [(s, e) for s, e in out
            if s > EDGE_TOUCH_S and e < duration - EDGE_TOUCH_S
            and EDGE_S < (s + e) / 2 < duration - EDGE_S]


def assess(duration: float, gaps: List[Tuple[float, float]]) -> Dict[str, Any]:
    """Verdict for one clip from its length and clean breaks:
    {verdict, reasons:[{code,text}], proposal}."""
    from krevon.commercial_ingest import _CLIP_MIN_S
    d = float(duration)
    breaks = [round((s + e) / 2, 2) for s, e in gaps]
    if d < FRAGMENT_S:
        return {"verdict": "suspect",
                "reasons": [{"code": "fragment", "text":
                             f"only {d:.1f} s — a leftover, not an ad"}],
                "proposal": {"kind": "cull"}}
    edges = [0.0] + breaks + [d]
    pieces = [round(b - a, 1) for a, b in zip(edges, edges[1:])]
    ads = [p for p in pieces if p >= _CLIP_MIN_S]
    whole_spot = is_spot(d, tol=0.6)
    if len(ads) >= 2 and not (whole_spot and len(ads) == 2
                              and not all(is_spot(p) for p in ads)):
        return {"verdict": "suspect",
                "reasons": [{"code": "several", "text":
                             f"looks like {len(ads)} ads in one clip "
                             f"({', '.join(f'{p:g} s' for p in ads)})"}],
                "proposal": {"kind": "split", "breaks": breaks}}
    if len(ads) == 1 and gaps and not whole_spot:
        ad_i = pieces.index(ads[0])
        # A scrap is the SOUND before the first break / after the last.
        head = round(gaps[0][0], 1) if ad_i != 0 else 0.0
        tail = round(d - gaps[-1][1], 1) if ad_i != len(pieces) - 1 else 0.0
        bits = []
        if head >= SCRAP_MIN_S:
            bits.append(f"starts with a {head:g}-second scrap of another ad")
        if tail >= SCRAP_MIN_S:
            bits.append(f"ends with a {tail:g}-second scrap of another ad")
        if bits and is_spot(ads[0]):
            return {"verdict": "suspect",
                    "reasons": [{"code": "scrap", "text":
                                 " and ".join(bits) +
                                 f" (the ad itself is {ads[0]:g} s)"}],
                    "proposal": {"kind": "split", "breaks": breaks}}
    if d > LONG_S and not is_spot(d) and not breaks:
        return {"verdict": "suspect",
                "reasons": [{"code": "long", "text":
                             f"{d:.0f} s with no clean break — several ads "
                             "cut together, or one long one?"}],
                "proposal": {"kind": "look"}}
    return {"verdict": "ok", "reasons": [], "proposal": None}


def check_file(path: str, duration: float) -> Dict[str, Any]:
    """One decode pass (the splitter's detector) → assessment."""
    from krevon.commercial_ingest import (
        _detect_silence_and_black, _SILENCE_NOISE_DB, _SILENCE_MIN_S)
    sil, blk = _detect_silence_and_black(
        path, noise_db=_SILENCE_NOISE_DB, min_silence=_SILENCE_MIN_S)
    gaps = gaps_in(sil, blk, duration)
    out = assess(duration, gaps)
    out["breaks"] = [round((s + e) / 2, 2) for s, e in gaps]
    return out


# ---------------------------------------------------------------------
# Keeping
# ---------------------------------------------------------------------

def _transcript_text(conn, path: str) -> str:
    r = conn.execute("SELECT json_path FROM transcripts_index WHERE path = ? "
                     "AND status = 'ok'", (path,)).fetchone()
    if not r or not r[0]:
        return ""
    try:
        with open(r[0]) as fh:
            d = json.load(fh)
    except (OSError, ValueError):
        return ""
    segs = d.get("segments", []) if isinstance(d, dict) else d
    return " ".join(str(s.get("text", "")) for s in segs).lower()


def keep_marked(conn) -> int:
    """Clips whose transcript carries a KEEP_PHRASE are kept on purpose
    (decided before they can ever be listed). Returns newly kept."""
    n = 0
    rows = conn.execute(
        "SELECT le.realpath, le.file_size, le.mtime, le.duration "
        "FROM library_entries le JOIN transcripts_index t "
        "ON t.path = le.realpath WHERE le.category = 'commercials' "
        "AND t.status = 'ok'").fetchall()
    for rp, size, mtime, dur in rows:
        have = conn.execute("SELECT decision FROM commercial_health WHERE "
                            "realpath = ?", (rp,)).fetchone()
        if have and have[0] == "keep":
            continue
        text = _transcript_text(conn, rp)
        if not any(p in text for p in KEEP_PHRASES):
            continue
        conn.execute(
            "INSERT INTO commercial_health (realpath, size, mtime, duration, "
            "decision, decided_by, decided_at) VALUES (?,?,?,?,'keep',?,?) "
            "ON CONFLICT(realpath) DO UPDATE SET decision='keep', "
            "decided_by=excluded.decided_by, decided_at=excluded.decided_at",
            (rp, size, mtime, dur, "cut on purpose (Slap Chop zingers)", _now()))
        n += 1
    conn.commit()
    return n


# ---------------------------------------------------------------------
# Library pass
# ---------------------------------------------------------------------

def _pending(conn, limit: int) -> List[Tuple[str, float, Any, Any]]:
    """Commercials not yet checked, or changed since (size/mtime)."""
    return [tuple(r) for r in conn.execute(
        "SELECT le.realpath, le.duration, le.file_size, le.mtime "
        "FROM library_entries le LEFT JOIN commercial_health h "
        "ON h.realpath = le.realpath WHERE le.category = 'commercials' "
        "AND le.duration > 0 AND (h.realpath IS NULL OR h.checked_at IS NULL "
        "OR COALESCE(h.size, -1) != COALESCE(le.file_size, -1) "
        "OR COALESCE(h.mtime, -1) != COALESCE(le.mtime, -1)) "
        "ORDER BY le.realpath LIMIT ?", (limit,)).fetchall()]


def _check_row(row) -> Tuple[Any, ...]:
    path, dur, size, mtime = row
    try:
        if not os.path.isfile(path):
            return (path, dur, size, mtime, None)
        return (path, dur, size, mtime, check_file(path, float(dur)))
    except Exception as e:  # noqa: BLE001
        _log.info("commercial_health: %s: %s", os.path.basename(path), e)
        return (path, dur, size, mtime, None)


def scan(limit: int = 100000, workers: int = 1) -> Dict[str, int]:
    """Check every new or changed commercial. A file the operator
    decided on keeps its decision (unless the file itself changed).
    In the server process keep workers=1 (no fork of a threaded
    server); the CLI runs a first full pass in parallel."""
    conn = _conn()
    try:
        kept = keep_marked(conn)
        todo = _pending(conn, limit)
    finally:
        conn.close()
    out = {"checked": 0, "suspect": 0, "kept_on_purpose": kept}
    if not todo:
        results = []
    elif workers > 1 and len(todo) > 1:
        from multiprocessing import Pool
        with Pool(workers) as pool:
            results = pool.map(_check_row, todo, chunksize=4)
    else:
        results = [_check_row(r) for r in todo]
    conn = _conn()
    try:
        for path, dur, size, mtime, res in results:
            if res is None:
                continue
            prev = conn.execute(
                "SELECT size, mtime, decision FROM commercial_health "
                "WHERE realpath = ?", (path,)).fetchone()
            same_file = prev is not None and prev[0] == size and prev[1] == mtime
            decision = prev[2] if prev is not None and (
                same_file or prev[0] is None) else None
            conn.execute(
                "INSERT INTO commercial_health (realpath, size, mtime, "
                "duration, checked_at, verdict, reasons, proposal, breaks, "
                "decision) VALUES (?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(realpath) DO UPDATE SET size=excluded.size, "
                "mtime=excluded.mtime, duration=excluded.duration, "
                "checked_at=excluded.checked_at, verdict=excluded.verdict, "
                "reasons=excluded.reasons, proposal=excluded.proposal, "
                "breaks=excluded.breaks, decision=excluded.decision",
                (path, size, mtime, dur, _now(), res["verdict"],
                 json.dumps(res["reasons"]), json.dumps(res["proposal"]),
                 json.dumps(res["breaks"]), decision))
            out["checked"] += 1
            out["suspect"] += res["verdict"] == "suspect" and decision is None
        conn.commit()
    finally:
        conn.close()
    try:
        out.update(cross_check())
    except Exception as e:  # noqa: BLE001
        _log.warning("commercial_health: cross-check failed: %s", e)
    _log.info("commercial_health: %s", out)
    return out


def cross_check() -> Dict[str, int]:
    """Duplicates and reels whose ads we already have (commercial_dupes),
    over every active commercial — text first, audio to prove it."""
    from krevon import commercial_dupes
    from krevon.commercial_io import _said_texts
    from krevon.library_io import LibraryIO
    said = _said_texts(LibraryIO().db_path)
    conn = _conn()
    try:
        rows = conn.execute(
            "SELECT le.realpath, le.duration, le.file_size FROM "
            "library_entries le LEFT JOIN commercial_meta m ON m.realpath = "
            "le.realpath WHERE le.category = 'commercials' AND le.duration > 0 "
            "AND COALESCE(m.retired, 0) = 0").fetchall()
        clips = {rp: {"duration": d, "size": sz, "text": said.get(rp, "")}
                 for rp, d, sz in rows if os.path.isfile(rp)}
        protected = {r[0] for r in conn.execute(
            "SELECT realpath FROM commercial_health WHERE decision = 'keep'")}
        found = commercial_dupes.find(conn, clips, protected)
        conn.execute("UPDATE commercial_health SET cross = NULL")
        for rp, res in found.items():
            conn.execute(
                "INSERT INTO commercial_health (realpath, cross) VALUES (?, ?) "
                "ON CONFLICT(realpath) DO UPDATE SET cross = excluded.cross",
                (rp, json.dumps(res)))
        conn.commit()
    finally:
        conn.close()
    codes: Dict[str, int] = {}
    for res in found.values():
        c = res["reasons"][0]["code"]
        codes[c] = codes.get(c, 0) + 1
    return codes


def needs_a_look() -> List[Dict[str, Any]]:
    """Suspects nobody has decided on, for the Commercials page."""
    conn = _conn()
    try:
        rows = conn.execute(
            "SELECT h.realpath, le.duration, h.reasons, h.proposal, h.breaks, "
            "m.decade, h.cross, h.verdict FROM commercial_health h JOIN "
            "library_entries le ON le.realpath = h.realpath LEFT JOIN "
            "commercial_meta m ON m.realpath = h.realpath WHERE "
            "h.decision IS NULL AND COALESCE(m.retired, 0) = 0 "
            "ORDER BY h.realpath").fetchall()
    finally:
        conn.close()
    order = {"duplicate": 0, "already_have": 1, "several": 2,
             "holds_known": 2, "hard_cut": 3, "scrap": 4, "fragment": 5,
             "long": 6}
    try:
        from krevon import commercial_names
        named = commercial_names.names()
    except Exception:  # noqa: BLE001
        named = {}
    try:
        from krevon.commercial_io import _said_texts
        from krevon.library_io import LibraryIO
        said = _said_texts(LibraryIO().db_path)
    except Exception:  # noqa: BLE001
        said = {}
    out = []
    for rp, dur, reasons, proposal, breaks, decade, cross, verdict in rows:
        shape = json.loads(reasons or "[]") if verdict == "suspect" else []
        prop = json.loads(proposal or "null") if verdict == "suspect" else None
        x = json.loads(cross or "null") or {}
        # The cross-check speaks first (a duplicate is culled whatever
        # its shape); a reel that only partly repeats keeps its split.
        rs = list(x.get("reasons") or []) + shape
        nm = named.get(rp) or {}
        hard = None if (rs or not nm.get("separate")) else hard_cut(nm, dur)
        if hard:
            rs, prop = [hard["reason"]], hard["proposal"]
        if not rs:
            continue
        out.append({"realpath": rp, "name": os.path.basename(rp),
                    "ad_name": nm.get("name"),
                    "duration": dur, "decade": decade, "reasons": rs,
                    "proposal": x.get("proposal") or prop,
                    "related": x.get("related") or [],
                    "breaks": json.loads(breaks or "[]"),
                    "said": (said.get(rp) or "")[:160]})
    out.sort(key=lambda x: (order.get((x["reasons"] or [{}])[0].get("code"), 9),
                            x["name"]))
    return out


def hard_cut(named: Dict[str, Any], duration: float) -> Optional[Dict[str, Any]]:
    """Several ads cut together with no fade between them — what the
    transcript says (commercial_names: separate advertisers, confirmed by
    a second question) and the black/silence check can't see. Split cuts
    at the picture cut where the second one starts."""
    ads = named.get("ads") or []
    at = named.get("second_at")
    if at is None and len(ads) >= 2:
        at = ads[1].get("starts_at")
    try:
        at = float(at)
    except (TypeError, ValueError):
        return None
    if not (1.0 < at < float(duration or 0) - 1.0):
        return None
    who = [(a.get("brand") or a.get("product") or "").strip() for a in ads]
    who = [w for w in who if w]
    first = who[0] if who else "one ad"
    second = who[1] if len(who) > 1 else "another"
    return {"reason": {"code": "hard_cut", "text":
                       f"sounds like {max(2, len(ads))} ads cut together with "
                       f"no clean break — {first}, then {second} from about "
                       f"{at:.0f} s"},
            "proposal": {"kind": "split", "at": round(at, 1)}}


def summary() -> Dict[str, Any]:
    conn = _conn()
    try:
        total = conn.execute("SELECT COUNT(*) FROM library_entries WHERE "
                             "category = 'commercials'").fetchone()[0]
        checked = conn.execute("SELECT COUNT(*) FROM commercial_health "
                               "WHERE checked_at IS NOT NULL").fetchone()[0]
        kept = conn.execute("SELECT COUNT(*) FROM commercial_health WHERE "
                            "decision = 'keep'").fetchone()[0]
    finally:
        conn.close()
    return {"total": total, "checked": checked, "kept": kept,
            "needs_a_look": len(needs_a_look())}


def decide(realpath: str, action: str, user: str) -> Dict[str, Any]:
    """Carry out the operator's call on one suspect."""
    from krevon import commercial_ingest
    from krevon.commercial_io import CommercialIO
    if action not in ("keep", "split", "cull"):
        raise ValueError(f"unknown action {action!r}")
    cio = CommercialIO()
    if not cio.is_commercial_realpath(realpath):
        raise ValueError("not a commercial")
    out: Dict[str, Any] = {"ok": True, "action": action}
    job_id = None
    if action == "split":
        meta = cio.get_meta(realpath) or {}
        # Ads cut hard together: cut where the second one starts (the
        # picture cut nearest the line) — the splitter finds no break.
        points = None
        item = next((i for i in needs_a_look() if i["realpath"] == realpath),
                    None)
        at = ((item or {}).get("proposal") or {}).get("at")
        if at is not None:
            from krevon import commercial_names
            points = [commercial_names.cut_point(
                realpath, float(at),
                commercial_names.speech_before(realpath, float(at)))]
            out["cut_at"] = points[0]
        job_id = cio.enqueue_ingest("split", realpath,
                                    decade_hint=meta.get("decade"),
                                    requested_by=user, split_points=points)
        out["job_id"] = job_id
    elif action == "cull":
        res = commercial_ingest.cull_commercial(realpath)
        if not res.get("ok"):
            raise ValueError(res.get("error") or "cull failed")
        out["result"] = res.get("action")
    conn = _conn()
    try:
        conn.execute(
            "INSERT INTO commercial_health (realpath, decision, decided_by, "
            "decided_at, job_id) VALUES (?,?,?,?,?) ON CONFLICT(realpath) DO "
            "UPDATE SET decision=excluded.decision, decided_by=excluded."
            "decided_by, decided_at=excluded.decided_at, job_id=excluded.job_id",
            (realpath, action, user, _now(), job_id))
        conn.commit()
    finally:
        conn.close()
    return out


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="Check commercials for bad cuts.")
    ap.add_argument("--workers", type=int, default=8)
    print(scan(workers=ap.parse_args().workers))
