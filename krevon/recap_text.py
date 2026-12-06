"""Recaps found by WORDS — the fallback when the audio matcher can't.

Some shows re-mix their "Previously on…" recaps: a music bed under the
clips, narration over them. Chucky's recap audio differs from the
original scenes in 11 of 32 fingerprint bits (random audio: 16), so
media_segments' chromaprint matcher finds nothing — yet Whisper hears
every line, and each one was said, word for word, in an earlier
episode. That is the test here: the head's lines that re-occur in the
episodes before it, clustered from the start (2026-10-05:
Chucky S01E03 has a sizeable "previously on" recap).

A recap must open within RECAP_START_WITHIN_S and either be announced
("Previously on…") or be a solid run of lines from the start — a cold
open that merely echoes an old line or two is not a recap.
"""
from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Optional, Set, Tuple

NGRAM = 4
MIN_LINE_WORDS = 4         # shorter lines ("What?") prove nothing
LINE_MATCH_SHARE = 0.5     # of a line's 4-grams found in prior episodes
MAX_GAP_S = 10.0           # silence/unmatched stretch that ends a recap
MAX_UNMATCHED_RUN = 1      # consecutive unmatched long lines tolerated
MAX_UNMATCHED_RUN_ANNOUNCED = 2  # …after "Previously on" (Whisper words
                           # a clip line differently — Chucky S01E02);
                           # the recap still ENDS at its last matched
                           # line, so this can't run it into the episode
RECAP_START_WITHIN_S = 90.0
UNANNOUNCED_START_WITHIN_S = 30.0
MIN_MATCHED_ANNOUNCED = 2
MIN_MATCHED_UNANNOUNCED = 4
RECAP_MIN_S = 8.0
RECAP_MAX_S = 150.0
HEAD_MAX_S = 420.0
# An unannounced recap must quote earlier episodes' BODIES: a show's
# fixed opening narration (The Twilight Zone's "There is a fifth
# dimension…") sits in every episode's head and would otherwise read as
# a recap of the one before — and a sung theme (The Facts of Life) in
# its closing credits too, so the body stops short of the end.
BODY_FROM_S = 150.0
BODY_TO_END_S = 150.0

_ANNOUNCE = re.compile(
    r"\b(previously|last (time|week|season|episode)) on\b"
    r"|\bon the last episode of\b|\bpreviously\b\W*$", re.I)


def _words(text: str) -> List[str]:
    return re.findall(r"[a-z0-9']+", (text or "").lower().replace("’", "'"))


def _grams(words: List[str]) -> List[Tuple[str, ...]]:
    return [tuple(words[i:i + NGRAM])
            for i in range(len(words) - NGRAM + 1)]


def _lines(tr: Dict[str, Any]) -> List[Tuple[float, float, str]]:
    out = []
    for s in tr.get("segments") or []:
        ws = s.get("words") or []
        start = float(ws[0]["s"]) if ws else float(s.get("start") or 0)
        end = float(ws[-1]["e"]) if ws else float(s.get("end") or start)
        out.append((start, end, s.get("text") or ""))
    return out


def pool_grams(transcripts: List[Dict[str, Any]], body: bool = False
               ) -> Set[Tuple[str, ...]]:
    """4-grams of the transcripts' lines — with body=True only those
    between BODY_FROM_S and BODY_TO_END_S before the last line."""
    g: Set[Tuple[str, ...]] = set()
    for tr in transcripts:
        lines = _lines(tr)
        lo, hi = 0.0, float("inf")
        if body and lines:
            lo, hi = BODY_FROM_S, lines[-1][1] - BODY_TO_END_S
        for s, _e, text in lines:
            if lo <= s <= hi:
                g.update(_grams(_words(text)))
    return g


def find_recap(tr: Dict[str, Any], prior: Set[Tuple[str, ...]],
               head_end_s: Optional[float] = None,
               prior_body: Optional[Set[Tuple[str, ...]]] = None
               ) -> Optional[Tuple[float, float, float]]:
    """(start_s, end_s, conf) of the recap opening `tr`, or None.
    prior = pool_grams() of the episodes before it; prior_body = the
    same from BODY_FROM_S on (an unannounced recap is judged against
    it; default: prior)."""
    if not prior:
        return None
    if not any(start <= RECAP_START_WITHIN_S and _ANNOUNCE.search(text)
               for start, _end, text in _lines(tr)):
        prior = prior if prior_body is None else prior_body
    head_end = min(HEAD_MAX_S, head_end_s if head_end_s is not None
                   else HEAD_MAX_S)
    announced_at: Optional[float] = None
    first: Optional[float] = None
    last_end = 0.0      # end of the last MATCHED line (the recap's end)
    last_spoken = 0.0   # end of the last line of any kind (the gap test)
    matched = 0
    unmatched_run = 0
    for start, end, text in _lines(tr):
        if start >= head_end:
            break
        words = _words(text)
        if first is None and announced_at is None and \
                start <= RECAP_START_WITHIN_S and _ANNOUNCE.search(text):
            announced_at = start
            last_end = last_spoken = end
            continue
        anchor = announced_at if announced_at is not None else first
        if anchor is not None and start - last_spoken > MAX_GAP_S:
            break
        last_spoken = end
        if len(words) < MIN_LINE_WORDS:
            continue
        grams = _grams(words)
        hit = sum(1 for g in grams if g in prior) >= \
            max(1, LINE_MATCH_SHARE * len(grams))
        if hit:
            if first is None:
                if start > RECAP_START_WITHIN_S:
                    return None
                first = start
            matched += 1
            unmatched_run = 0
            last_end = end
        elif anchor is not None:
            unmatched_run += 1
            if unmatched_run > (MAX_UNMATCHED_RUN if announced_at is None
                                else MAX_UNMATCHED_RUN_ANNOUNCED):
                break
        elif start > RECAP_START_WITHIN_S:
            return None
    if first is None:
        return None
    if announced_at is not None:
        if matched < MIN_MATCHED_ANNOUNCED:
            return None
        s0, conf = announced_at, 0.8
    else:
        if matched < MIN_MATCHED_UNANNOUNCED or \
                first > UNANNOUNCED_START_WITHIN_S:
            return None
        s0, conf = first, 0.6
    s0 = 0.0 if s0 <= 5.0 else s0 - 0.5
    s1 = min(head_end, last_end + 0.5)
    if not (RECAP_MIN_S <= s1 - s0 <= RECAP_MAX_S):
        return None
    return (round(s0, 2), round(s1, 2), conf)


def load_for(conn, paths: List[str]) -> Dict[str, Dict[str, Any]]:
    """{realpath: transcript} for the paths with an ok transcript."""
    out: Dict[str, Dict[str, Any]] = {}
    for p in paths:
        row = conn.execute(
            "SELECT json_path FROM transcripts_index WHERE path=? AND "
            "status='ok'", (p,)).fetchone()
        if not row or not row[0]:
            continue
        try:
            with open(row[0]) as f:
                out[p] = json.load(f)
        except (OSError, ValueError):
            continue
    return out


def detect(conn, paths: List[str], earlier: List[str],
           intro_starts: Dict[str, float],
           only: Optional[Set[str]] = None
           ) -> Dict[str, Optional[Tuple[float, float, float]]]:
    """Transcript recaps for one season (paths in episode order).
    earlier = every episode of the show's earlier seasons — recaps
    quote the whole run (Supernatural S11E13's "Then…" reaches back to
    a season-4 Samhain episode), and words are cheap to pool. only =
    the paths to judge (default all)."""
    trs = load_for(conn, list(earlier) + list(paths))
    out: Dict[str, Optional[Tuple[float, float, float]]] = {}
    done = [trs[q] for q in earlier if q in trs]
    pool = pool_grams(done)
    body = pool_grams(done, body=True)
    for p in paths:
        if (only is None or p in only) and p in trs:
            out[p] = find_recap(trs[p], pool, intro_starts.get(p), body)
        if p in trs:
            pool |= pool_grams([trs[p]])
            body |= pool_grams([trs[p]], body=True)
    return out
