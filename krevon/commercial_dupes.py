"""Commercials that are already in the library — the cross-check half
of commercial_health.

Two clips that say the same thing (their transcripts) and are the same
length are the same ad saved twice — "Cinnamon Toast Crunch, crave those
crazy squares" was in the vault five times (2026-10-10). A long clip
whose every line is in other clips is a reel whose ads we already have
on their own ("Nintendo Warioland Ad etc" holds "Nintendo Warioland
Ad"): splitting it would only make more copies.

Text finds the candidates (cheap: 4-word shingles over every
transcript); audio proves them (audio_match's correlation, the method
that settled every duplicate-episode question) before anything is said.
Music-only ads (no transcript to compare) are paired by length and
checked by audio alone. Proven results are cached per file pair
(commercial_pairs), so a nightly pass only listens to what's new.

Nothing here changes a file: it returns, per clip, reasons and a
proposal (cull, keeping the best copy — media_quality) that
commercial_health lists on the Commercials page.
"""
from __future__ import annotations

import datetime
import itertools
import json
import logging
import os
import re
from collections import defaultdict
from typing import Any, Dict, List, Optional, Set, Tuple

_log = logging.getLogger("Krevon.commercial_dupes")

SHINGLE = 4             # words per shingle
MIN_WORDS = 12          # fewer: compared by audio only
SAME_TEXT = 0.6         # Jaccard of shingles: the same script
SAME_LEN = 0.2          # duplicate lengths within 20 %
CONTAINS = 0.8          # share of a short clip's shingles inside a long one
COVERED = 0.85          # share of a reel's shingles that other clips hold
FILLED = 0.8            # share of a reel's running time those clips fill
QUIET_LEN_S = 1.0       # music-only pairs: lengths within this
COMMON = 30             # a shingle in more clips than this is a slogan
WINDOW_S = 12.0         # audio window taken from the shorter clip

_PAIRS_DDL = (
    "CREATE TABLE IF NOT EXISTS commercial_pairs ("
    "  a TEXT, b TEXT, kind TEXT, a_size INTEGER, b_size INTEGER,"
    "  score REAL, same INTEGER, checked_at TEXT,"
    "  PRIMARY KEY (a, b, kind))")


def ensure_table(conn) -> None:
    """Create commercial_pairs when missing: at start (krevon/db_schema.py,
    release review 2026-11-28) and when a pass begins."""
    conn.execute(_PAIRS_DDL)


def _words(text: str) -> List[str]:
    return re.findall(r"[a-z0-9']+", (text or "").lower())


def _shingles(words: List[str]) -> Set[str]:
    return {" ".join(words[i:i + SHINGLE])
            for i in range(len(words) - SHINGLE + 1)}


# ---------------------------------------------------------------------
# Audio proof (cached)
# ---------------------------------------------------------------------

class _Ears:
    """PCM per file for one pass + the persistent pair verdicts."""

    def __init__(self, conn, sizes: Dict[str, int]):
        self.conn = conn
        self.sizes = sizes
        self._pcm: Dict[str, Any] = {}
        ensure_table(conn)

    def _audio(self, path: str):
        if path not in self._pcm:
            from krevon import audio_match
            self._pcm[path] = audio_match.pcm(path)
        return self._pcm[path]

    def inside(self, short: str, long_: str, kind: str) -> bool:
        """Does `short`'s soundtrack occur inside `long_`'s?"""
        sa, sb = self.sizes.get(short), self.sizes.get(long_)
        row = self.conn.execute(
            "SELECT same FROM commercial_pairs WHERE a=? AND b=? AND kind=? "
            "AND a_size IS ? AND b_size IS ?",
            (short, long_, kind, sa, sb)).fetchone()
        if row is not None:
            return bool(row[0])
        score, same = 0.0, False
        try:
            from krevon import audio_match
            a = self._audio(short)
            b = self._audio(long_)
            sr = audio_match.SR
            if a.size >= sr * 3 and b.size >= sr * 3:
                n = int(min(WINDOW_S * sr, a.size * 0.6))
                at = max(0, (a.size - n) // 2)
                res = audio_match.correlate([(at / sr, a[at:at + n])], b)
                score = float(res[0][0]) if res else 0.0
                same = score >= audio_match.MATCH
        except Exception as e:  # noqa: BLE001
            _log.info("commercial_dupes: audio %s vs %s: %s",
                      os.path.basename(short), os.path.basename(long_), e)
            return False
        self.conn.execute(
            "INSERT OR REPLACE INTO commercial_pairs VALUES (?,?,?,?,?,?,?,?)",
            (short, long_, kind, sa, sb, round(score, 3), int(same),
             datetime.datetime.now().isoformat(timespec="seconds")))
        return same


# ---------------------------------------------------------------------
# The pass
# ---------------------------------------------------------------------

def _best(paths: List[str], quality: Dict[str, Dict[str, Any]]) -> str:
    """The copy to keep: the one media_quality calls better than every
    other, else the most pixels / sharpest / longest."""
    from krevon import media_quality

    def key(p):
        q = quality.get(p) or {}
        return (q.get("pixels") or 0, q.get("sharpness") or 0,
                q.get("duration") or 0, -len(p))
    ranked = sorted(paths, key=key, reverse=True)
    top = ranked[0]
    for p in ranked[1:]:
        try:
            if media_quality.compare(quality[p], quality[top])["verdict"] \
                    == "better":
                top = p
        except Exception:  # noqa: BLE001
            pass
    return top


def _whole_spot(seconds: float) -> bool:
    """As long as a broadcast spot, give or take a capture's handles."""
    from krevon.commercial_health import SPOT_LENGTHS
    return any(abs(seconds - s) <= max(1.5, 0.08 * s) for s in SPOT_LENGTHS)


def _quality(paths: List[str]) -> Dict[str, Dict[str, Any]]:
    from krevon import media_quality
    out = {}
    for p in paths:
        try:
            out[p] = media_quality.measure(p)
        except Exception:  # noqa: BLE001
            out[p] = {}
    return out


def _res(q: Dict[str, Any]) -> str:
    return f"{q.get('width') or '?'}×{q.get('height') or '?'}"


def find(conn, clips: Dict[str, Dict[str, Any]],
         protected: Set[str]) -> Dict[str, Dict[str, Any]]:
    """clips: realpath → {duration, size, text}. protected: clips never
    proposed for culling (kept). Returns realpath → {reasons:[{code,
    text}], proposal, related:[paths]} for the clips that have an
    answer here."""
    words = {p: _words(c.get("text") or "") for p, c in clips.items()}
    sh = {p: _shingles(w) for p, w in words.items() if len(w) >= MIN_WORDS}
    dur = {p: float(c.get("duration") or 0) for p, c in clips.items()}
    ears = _Ears(conn, {p: c.get("size") for p, c in clips.items()})

    # Candidate pairs from shared shingles (slogans shared by dozens of
    # clips don't count — "call now" isn't evidence).
    inv: Dict[str, Set[str]] = defaultdict(set)
    for p, s in sh.items():
        for x in s:
            inv[x].add(p)
    shared: Dict[Tuple[str, str], int] = defaultdict(int)
    for x, ps in inv.items():
        if 1 < len(ps) <= COMMON:
            for a, b in itertools.combinations(sorted(ps), 2):
                shared[(a, b)] += 1

    # 1. Same ad twice: the same words, the same length, the same sound.
    parent = {p: p for p in clips}

    def root(p):
        while parent[p] != p:
            parent[p] = parent[parent[p]]
            p = parent[p]
        return p

    def same_len(a, b, tol):
        return dur[a] > 0 and dur[b] > 0 and \
            abs(dur[a] - dur[b]) <= tol

    for (a, b), n in shared.items():
        if n / len(sh[a] | sh[b]) < SAME_TEXT:
            continue
        if not same_len(a, b, SAME_LEN * max(dur[a], dur[b])):
            continue
        short, long_ = (a, b) if dur[a] <= dur[b] else (b, a)
        if ears.inside(short, long_, "same"):
            parent[root(a)] = root(b)
    quiet = sorted(p for p in clips if p not in sh and dur[p] > 0)
    for i, a in enumerate(quiet):
        for b in quiet[i + 1:]:
            if not same_len(a, b, QUIET_LEN_S):
                continue
            short, long_ = (a, b) if dur[a] <= dur[b] else (b, a)
            if ears.inside(short, long_, "same"):
                parent[root(a)] = root(b)
    groups: Dict[str, List[str]] = defaultdict(list)
    for p in clips:
        groups[root(p)].append(p)
    out: Dict[str, Dict[str, Any]] = {}
    for members in groups.values():
        if len(members) < 2:
            continue
        q = _quality(members)
        kept = [m for m in members if m in protected]
        keep = kept[0] if kept else _best(members, q)
        for m in members:
            if m == keep or m in protected:
                continue
            out[m] = {
                "reasons": [{"code": "duplicate", "text":
                             f"the same ad as {os.path.basename(keep)} — "
                             f"that copy is kept ({_res(q.get(keep, {}))} vs "
                             f"{_res(q.get(m, {}))})"}],
                "proposal": {"kind": "cull"}, "related": [keep]}

    # 2. Reels whose ads we already have: a long clip holding shorter
    #    clips, heard inside it.
    holds: Dict[str, List[str]] = defaultdict(list)
    for (a, b), n in shared.items():
        short, long_ = (a, b) if dur[a] <= dur[b] else (b, a)
        if root(short) == root(long_) or dur[long_] < dur[short] * 1.4:
            continue
        if n / len(sh[short]) < CONTAINS:
            continue
        if ears.inside(short, long_, "inside"):
            holds[long_].append(short)
    for reel, inner in holds.items():
        if reel in out or reel in protected:
            continue
        have = set().union(*(sh[i] for i in inner))
        covered = len(sh[reel] & have) / max(1, len(sh[reel]))
        # Words alone can't say a reel is spent: a whole 30 s ad holds
        # its own 12 s cutdowns word for word (Cinnamon Toast Crunch,
        # 2026-10-11). Only whole ads that fill its running time do.
        whole = [i for i in inner if _whole_spot(dur[i])]
        filled = sum(dur[i] for i in whole) / max(1.0, dur[reel])
        if covered >= COVERED and not whole:
            continue            # one ad, and shorter cuts of it
        names = ", ".join(os.path.basename(i) for i in sorted(inner)[:4]) + \
            (f" and {len(inner) - 4} more" if len(inner) > 4 else "")
        if covered >= COVERED and filled >= FILLED:
            out[reel] = {
                "reasons": [{"code": "already_have", "text":
                             "every ad in it is already in the library on "
                             f"its own ({names}) — splitting it would only "
                             "make copies"}],
                "proposal": {"kind": "cull"}, "related": sorted(inner)}
        else:
            out[reel] = {
                "reasons": [{"code": "holds_known", "text":
                             f"part of it is already in the library ({names})"
                             "; split it and the copies will show up here"}],
                "proposal": None, "related": sorted(inner)}
    conn.commit()
    return out
