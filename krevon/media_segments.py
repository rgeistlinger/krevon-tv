"""Media segments — intro / credits detection via audio fingerprints.

Phase 1 of backlog/media_segments_and_local_ai.md (2026-09-27).
The Jellyfin/Plex trick, no LLM required: every episode of a season
carries the same theme music, so the audio segment two sibling
episodes SHARE is the intro (start-anchored) or the credits theme
(end-anchored). We fingerprint with ffmpeg's built-in chromaprint
muxer (no fpcalc dependency), cross-correlate pairs by exact-hash
offset voting, then extract the longest near-matching run.

Storage (library DB, keyed by realpath like chapter_points):
  media_segments      (path, segment_type, start_s, end_s,
                       confidence, source, created_at)
  media_segments_scan (path, scanned_at, found_intro, found_credits)
                       — the work ledger; segments hold only real hits.

Consumers: the TV players (skip-intro button, credits-timed Up Next
card — Phase 1b) and, later, the scheduler's post-intro break
candidates. Recap detection (prior-episode audio before the intro)
is a deliberate v1 TODO — intro + credits first, solidly.
"""
from __future__ import annotations

import logging
import subprocess
from collections import defaultdict
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

_log = logging.getLogger("Krevon.media_segments")

# Scan windows. Intros live in the first few minutes; credits themes
# in the last few. 420s head covers long-cold-open shows (Buffy's
# teaser can run past 4 minutes — a 330s window clipped its intro
# into low-confidence partial matches).
INTRO_SCAN_S = 420
TAIL_SCAN_S = 240

# A stored segment is a promise to the player (skip-intro jumps over
# it) — weak matches stay out of the table entirely.
MIN_WRITE_CONF = 0.45

# Recap detection ("Previously on…", 2026-09-28). A recap is CHOPPED
# reuse of prior-episode audio — 2-8s clips, EACH at its own offset
# into the prior episode — so neither the intro's single-offset run
# matcher nor naive exact-hash density works (exact equality across
# two different encodes only holds for ~12% of items; identical audio
# still flips low chromaprint bits). Instead, the proven primitive
# per clip: offset VOTING finds each clip's alignment, hamming-
# tolerant run extraction confirms it, and the union of matched spans
# in the episode's pre-intro head is the recap.
RECAP_MIN_S = 8.0
RECAP_MAX_S = 150.0
RECAP_HEAD_MAX_S = 420.0
RECAP_START_WITHIN_S = 90.0
RECAP_CLIP_VOTES = 5       # a ~4-6s clip yields ~4-7 exact votes
RECAP_CLIP_MIN_S = 2.0     # tolerant run floor per clip
RECAP_TOP_OFFSETS = 24     # alignments examined per prior episode
RECAP_SPAN_GAP_S = 6.0     # spans this close cluster into one recap
RECAP_POOL_HEAD_EXCLUDE_S = 20.0  # priors' first seconds are bumper/
                           # recap territory, never recap EVIDENCE — a
                           # fixed opening sting (Archer's 10.6s, FX
                           # bumpers) matches itself in every prior and
                           # fakes a season of "recaps"; a real recap's
                           # clips match the priors' BODIES.
RECAP_CHAIN_MIN_S = 25.0   # …EXCEPT remixed recaps (narration + music
                           # bed over the clips — Alias E03-E09) which
                           # match nothing but the PREVIOUS episode's
                           # recap, in its head. Second-chance pass:
                           # immediate prior's head allowed as
                           # evidence, but only for windows longer
                           # than any bumper we have ever seen (≤17s).

# Match quality gates.
MIN_INTRO_S = 12       # a "shared segment" shorter than this is a sting
MAX_INTRO_S = 180
MIN_CREDITS_S = 15
MIN_VOTES = 15         # exact-hash alignment votes to trust an offset
TOL_BITS = 8           # per-item hamming tolerance inside a run
MAX_GAP_ITEMS = 10     # ~1.2s of mismatch allowed inside a run
COMMON_HASH_CAP = 12   # ignore hashes that appear more often (noise)
# A long CONTINUOUS near-match proves shared audio even when few hashes
# match exactly: old mono / low-bitrate encodes flip the low chromaprint
# bits (The Munsters: 9-10 exact votes on a 60 s theme, so 0 of 38
# intros; with this gate 31 of 38, every one 43-64 s — 2026-10-02).
LOW_VOTES = 8
LOW_VOTES_MIN_RUN_S = 30.0

_POPCNT = np.array([bin(i).count("1") for i in range(65536)],
                   dtype=np.uint8)


def _popcount32(x: np.ndarray) -> np.ndarray:
    return _POPCNT[x & 0xFFFF] + _POPCNT[(x >> 16) & 0xFFFF]


def fingerprint_timeout(dur_s: float) -> float:
    """Seconds a fingerprint of a `dur_s`-second window may take."""
    try:
        return max(120.0, float(dur_s) / 4.0)
    except (TypeError, ValueError):
        return 120.0


def fingerprint(path: str, start_s: float, dur_s: float
                ) -> Optional[Tuple[np.ndarray, float]]:
    """Chromaprint raw fingerprint of one audio window.
    Returns (uint32 array, items_per_second) or None on failure.
    Rate is measured per call (≈8/s) rather than assumed, so time
    conversion stays honest across ffmpeg/chromaprint versions."""
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error",
           "-ss", f"{max(0.0, start_s):.2f}", "-t", f"{dur_s:.2f}",
           "-i", path, "-vn", "-sn", "-dn", "-map", "0:a:0",
           "-ac", "1", "-ar", "11025",
           "-f", "chromaprint", "-fp_format", "raw", "pipe:1"]
    try:
        # Reading a whole episode's audio off a network share takes
        # longer than 2 minutes on a slower computer (2026-11-30, the
        # Windows server reading the Synology): a quarter of the window's
        # length, at least 2 minutes.
        out = subprocess.run(cmd, capture_output=True,
                             timeout=fingerprint_timeout(dur_s)).stdout
    except Exception as e:  # noqa: BLE001
        _log.warning("fingerprint failed for %s: %s", path, e)
        return None
    if not out or len(out) < 64:
        return None
    fp = np.frombuffer(out, dtype="<u4")
    return fp, len(fp) / dur_s


def _offset_votes(a: np.ndarray, b: np.ndarray) -> Dict[int, int]:
    """Exact-hash offset votes: votes[off] counts a[j + off] == b[j]."""
    pos: Dict[int, List[int]] = defaultdict(list)
    for i, h in enumerate(a.tolist()):
        pos[h].append(i)
    votes: Dict[int, int] = defaultdict(int)
    for j, h in enumerate(b.tolist()):
        ps = pos.get(h)
        if not ps or len(ps) > COMMON_HASH_CAP:
            continue
        for i in ps:
            votes[i - j] += 1
    return votes


def _best_offset(a: np.ndarray, b: np.ndarray) -> Tuple[int, int]:
    """Alignment of b against a by exact-hash offset voting.
    Returns (offset, votes): a[j + offset] pairs with b[j]."""
    votes = _offset_votes(a, b)
    if not votes:
        return 0, 0
    off, v = max(votes.items(), key=lambda kv: kv[1])
    return off, v


def _longest_run(a: np.ndarray, b: np.ndarray, off: int
                 ) -> Optional[Tuple[int, int]]:
    """Longest near-matching aligned run (b indexes) at `off`,
    tolerating TOL_BITS noise per item and short gaps."""
    lo = max(0, -off)
    hi = min(len(b), len(a) - off)
    if hi - lo < 8:
        return None
    d = _popcount32(np.bitwise_xor(a[lo + off:hi + off], b[lo:hi]))
    ok = d <= TOL_BITS
    runs: List[Tuple[int, int]] = []
    start = None
    gap = 0
    last_ok = None
    for k, good in enumerate(ok.tolist()):
        if good:
            if start is None:
                start = k
            last_ok = k
            gap = 0
        elif start is not None:
            gap += 1
            if gap > MAX_GAP_ITEMS:
                runs.append((start, last_ok))
                start = None
                gap = 0
    if start is not None:
        runs.append((start, last_ok))
    if not runs:
        return None
    s, e = max(runs, key=lambda r: r[1] - r[0])
    return lo + s, lo + e


def _common_window(fp_a, fp_b) -> Optional[Dict[str, float]]:
    """The audio window files A and B share, in each file's own
    seconds. None when alignment or run quality is too weak."""
    (a, rate_a), (b, rate_b) = fp_a, fp_b
    off, votes = _best_offset(a, b)
    if votes < LOW_VOTES:
        return None
    run = _longest_run(a, b, off)
    if run is None:
        return None
    j0, j1 = run
    if votes < MIN_VOTES and (j1 - j0) / rate_b < LOW_VOTES_MIN_RUN_S:
        return None
    return {
        "a_start": (j0 + off) / rate_a, "a_end": (j1 + off) / rate_a,
        "b_start": j0 / rate_b, "b_end": j1 / rate_b,
        "len_s": (j1 - j0) / rate_b, "votes": votes,
    }


def _common_windows(fp_a, fp_b, top: int = 4) -> List[Dict[str, float]]:
    """Every shared window at the `top` best-voted DISTINCT alignments
    (_common_window keeps only the single best one). Two episodes can
    share two separate pieces at two different offsets: SVU opens every
    episode with the same 20 s narration, then plays its 47 s title
    sequence after a cold open of a different length each week."""
    (a, rate_a), (b, rate_b) = fp_a, fp_b
    votes = _offset_votes(a, b)
    picked: List[Tuple[int, int]] = []
    for off, v in sorted(votes.items(), key=lambda kv: -kv[1]):
        if v < LOW_VOTES or len(picked) >= top:
            break
        if any(abs(off - o) <= 3 * rate_b for o, _v in picked):
            continue
        picked.append((off, v))
    out: List[Dict[str, float]] = []
    for off, v in picked:
        run = _longest_run(a, b, off)
        if run is None:
            continue
        j0, j1 = run
        if v < MIN_VOTES and (j1 - j0) / rate_b < LOW_VOTES_MIN_RUN_S:
            continue
        out.append({"a_start": (j0 + off) / rate_a,
                    "a_end": (j1 + off) / rate_a,
                    "b_start": j0 / rate_b, "b_end": j1 / rate_b,
                    "len_s": (j1 - j0) / rate_b, "votes": v})
    return out


# The title sequence after a long cold open (2026-11-26: half of
# SVU S24 had no Skip Intro). The first pass hears only the first
# INTRO_SCAN_S seconds and keeps one alignment per pair, so a season
# whose episodes all open with the same short narration ("In the
# criminal justice system…") and then play the real title sequence
# 3-9 minutes in got the narration as its "intro" on some episodes and
# nothing, or a cut-off title, on others. This pass listens further in
# and lets a LONGER piece that DISTANT episodes share take over.
LATE_INTRO_SCAN_S = 600
LATE_INTRO_MIN_S = 25.0      # a title sequence, not a sting or narration
LATE_INTRO_GAP_S = 30.0      # it comes after the opening piece, not in it


def _late_intro_pass(paths: List[str], out: Dict[str, Dict],
                     proven_intro: set) -> None:
    def _wants(it) -> bool:
        return (it is None
                or (it[0] < 30 and it[1] - it[0] < LATE_INTRO_MIN_S)
                or it[1] >= INTRO_SCAN_S - 3)      # cut off by the window
    cands = [i for i, p in enumerate(paths) if _wants(out[p]["intro"])]
    if not cands or len(paths) < 4:
        return
    heads: Dict[str, Any] = {}

    def _head(p: str):
        if p not in heads:
            heads[p] = fingerprint(p, 0, LATE_INTRO_SCAN_S)
        return heads[p]

    for i in cands:
        p = paths[i]
        it = out[p]["intro"]
        if it is None:
            after, floor = 0.0, LATE_INTRO_MIN_S
        elif it[1] >= INTRO_SCAN_S - 3:            # same piece, heard whole
            after, floor = max(0.0, it[0] - 10), (it[1] - it[0]) + 3
        else:                                      # a short opening piece
            after, floor = it[1] + LATE_INTRO_GAP_S, LATE_INTRO_MIN_S
        # Distant partners only: a title sequence is in every episode, a
        # "previously on" recap only in its neighbours.
        far = sorted((j for j in range(len(paths)) if abs(j - i) >= 3),
                     key=lambda j: abs(j - i))
        tries = far[:3] + [j for j in far[-3:] if j not in far[:3]]
        hp = _head(p)
        wins = []
        for j in tries:
            hq = _head(paths[j])
            if not (hp and hq):
                continue
            ok = [w for w in _common_windows(hp, hq)
                  if floor <= w["len_s"] <= MAX_INTRO_S
                  and w["a_start"] >= after
                  and w["a_start"] < LATE_INTRO_SCAN_S - 30]
            if ok:
                w = max(ok, key=lambda w: w["len_s"])
                wins.append((w["a_start"], w["a_end"], w["len_s"],
                             w["votes"]))
        if len(wins) >= 2 and any(_strong(w) for w in wins):
            found = _consensus(wins)
            if found:
                out[p]["intro"] = found
                proven_intro.add(p)


# The scheduler places a break at an intro's end from this confidence
# up (liquid_blocks._intro_for).
UNPROVEN_INTRO_CONF = 0.6


def _strong(w: Tuple[float, float, float, int]) -> bool:
    """A continuous agreement long and dense enough to be near-proof on
    its own (see _consensus)."""
    return w[2] >= 25 and w[3] >= 25


def _consensus(windows: List[Tuple[float, float, float, int]]
               ) -> Optional[Tuple[float, float, float]]:
    """Median (start, end) across sibling agreements + a confidence
    from match QUALITY, not neighbor-count. A single 50-second
    CONTINUOUS audio match between two episodes is near-proof (a
    chopped-up recap can't produce a continuous run), so one strong
    agreement clears the write gate on its own — that's how a two-
    file odd-source cluster (Buffy S3 E01+E02, different encode
    batch than their siblings) still gets its intro.
    windows = [(start_s, end_s, len_s, votes), …]."""
    if not windows:
        return None
    weight = 0.0
    for w in windows:
        weight += 1.0 if _strong(w) else 0.5
    conf = min(1.0, 0.25 + 0.35 * weight)
    if conf < MIN_WRITE_CONF:
        return None
    starts = sorted(w[0] for w in windows)
    ends = sorted(w[1] for w in windows)
    mid = len(windows) // 2
    return starts[mid], ends[mid], round(conf, 3)


def detect_season(files: List[Dict[str, Any]],
                  siblings_per_file: int = 3) -> Dict[str, Dict]:
    """Intro + credits windows for one season.
    files = [{"realpath":…, "duration": seconds}, …] sorted by path.
    Returns {realpath: {"intro": (s,e,conf)|None,
                        "credits": (s,e,conf)|None}}."""
    heads: Dict[str, Any] = {}
    tails: Dict[str, Any] = {}
    for f in files:
        heads[f["realpath"]] = fingerprint(f["realpath"], 0, INTRO_SCAN_S)
        dur = float(f.get("duration") or 0)
        if dur > TAIL_SCAN_S + 30:
            tails[f["realpath"]] = (
                fingerprint(f["realpath"], dur - TAIL_SCAN_S, TAIL_SCAN_S),
                dur)
        else:
            tails[f["realpath"]] = (None, dur)

    def _intro_win(p: str, q: str):
        if not (heads.get(p) and heads.get(q)):
            return None
        w = _common_window(heads[p], heads[q])
        if w and MIN_INTRO_S <= w["len_s"] <= MAX_INTRO_S \
                and w["a_start"] < INTRO_SCAN_S - 30:
            return (w["a_start"], w["a_end"], w["len_s"], w["votes"])
        return None

    def _credit_win(p: str, q: str):
        tp, dur_p = tails.get(p, (None, 0))
        tq, _dq = tails.get(q, (None, 0))
        if not (tp and tq):
            return None
        w = _common_window(tp, tq)
        if w and w["len_s"] >= MIN_CREDITS_S:
            abs_start = dur_p - TAIL_SCAN_S + w["a_start"]
            abs_end = dur_p - TAIL_SCAN_S + w["a_end"]
            # end-anchored: the shared tail must reach near the
            # file's end to be credits, not a cold-close scene
            # shared by a two-parter.
            if abs_end >= dur_p - 45:
                return (abs_start, abs_end, w["len_s"], w["votes"])
        return None

    out: Dict[str, Dict] = {}
    paths = [f["realpath"] for f in files]
    strong_intro: set = set()      # matched a sibling with a strong run
    proven_intro: set = set()      # confirmed by a distant episode
    for idx, p in enumerate(paths):
        sibs = [q for q in
                paths[max(0, idx - siblings_per_file):
                      idx + siblings_per_file + 1] if q != p][
                          :siblings_per_file + 1]
        intro_wins = [w for q in sibs if (w := _intro_win(p, q))]
        credit_wins = [w for q in sibs if (w := _credit_win(p, q))]
        if any(_strong(w) for w in intro_wins):
            strong_intro.add(p)
        out[p] = {"intro": _consensus(intro_wins),
                  "credits": _consensus(credit_wins),
                  "_sibs": set(sibs)}

    # Straggler pass: a file its NEIGHBORS can't place gets compared
    # against the whole season (capped) — odd-source clusters (two
    # episodes from a different encode batch) sit anywhere in the
    # season, not necessarily adjacent.
    for idx, p in enumerate(paths):
        for kind, finder in (("intro", _intro_win),
                             ("credits", _credit_win)):
            if out[p][kind] is not None:
                continue
            tried = out[p]["_sibs"]
            rest = [q for q in paths if q != p and q not in tried][:12]
            wins = [w for q in rest if (w := finder(p, q))]
            if wins:
                out[p][kind] = _consensus(wins)
                if kind == "intro" and any(_strong(w) for w in wins):
                    strong_intro.add(p)

    # Far-pair intro validation. Serialized shows chain "previously
    # on" recaps — adjacent episodes share 30-45s of identical audio
    # (same sting, overlapping clip chains), and the neighbor-pair
    # pass mistakes that for an intro (Alias S01: E10-E22 "intros" at
    # 0-44s ARE the recaps; the real title card sits minutes in). A
    # REAL intro is the same audio in EVERY episode, so two DISTANT
    # episodes must share it too. Group detections into length
    # classes; a class with far pairs must have one that matches, or
    # it dies. A class too small to test (odd-source pairs — Buffy S3
    # E01+E02) survives via a validated similar-length class, or
    # unchallenged when the season produced nothing testable at all.
    detected = [(i, p) for i, p in enumerate(paths)
                if out[p]["intro"] is not None]
    if len(detected) >= 3:
        classes: List[List[Tuple[int, str]]] = []
        for item in detected:
            ln = (out[item[1]]["intro"][1] - out[item[1]]["intro"][0])
            for cl in classes:
                ref = (out[cl[0][1]]["intro"][1]
                       - out[cl[0][1]]["intro"][0])
                if abs(ln - ref) <= max(5.0, 0.2 * ref):
                    cl.append(item)
                    break
            else:
                classes.append([item])

        def _span_fp(p: str):
            fp, rate = heads[p]
            s, e, _c = out[p]["intro"]
            i0 = max(0, int((s - 2.0) * rate))
            i1 = min(len(fp), int((e + 2.0) * rate))
            return fp[i0:i1], rate

        # A season can change its opening part-way (Attack on Titan S1:
        # E01-13 one song, E14-25 another — same length, one class), so
        # the season's two most distant episodes needn't share it. Each
        # member proves itself against a far member instead: the
        # nearest few at >=3 apart (same opening, if any) plus the
        # farthest few (the old test). A class where no member proves
        # out dies whole, as before; within a proven class, a member
        # that matched no far partner but has one goes too.
        valid_lens: List[float] = []
        untested: List[List[Tuple[int, str]]] = []
        doomed: List[List[Tuple[int, str]]] = []
        for cl in classes:
            if not any(abs(a[0] - b[0]) >= 3 for a in cl for b in cl):
                untested.append(cl)
                continue
            ref = (out[cl[0][1]]["intro"][1]
                   - out[cl[0][1]]["intro"][0])
            need = min(8.0, 0.5 * ref)
            proven: Dict[str, bool] = {}
            for a in cl:
                far = sorted((b for b in cl if abs(a[0] - b[0]) >= 3),
                             key=lambda b: abs(a[0] - b[0]))
                if not far:
                    continue
                tries = far[:3] + [b for b in far[-3:] if b not in far[:3]]
                ok = False
                for b in tries:
                    w = _common_window(_span_fp(a[1]), _span_fp(b[1]))
                    if w and w["len_s"] >= need:
                        ok = True
                        break
                proven[a[1]] = ok
            if not any(proven.values()):
                doomed.append(cl)
                continue
            proven_intro.update(m for m, ok in proven.items() if ok)
            valid_lens.append(ref)
            doomed.append([m for m in cl if proven.get(m[1]) is False])
        for cl in untested:
            ref = (out[cl[0][1]]["intro"][1]
                   - out[cl[0][1]]["intro"][0])
            corroborated = any(
                abs(ref - vl) <= max(5.0, 0.2 * vl)
                for vl in valid_lens)
            if valid_lens and not corroborated:
                doomed.append(cl)
            elif corroborated:
                proven_intro.update(m for _i, m in cl)
        for cl in doomed:
            for _i, p in cl:
                out[p]["intro"] = None

    _late_intro_pass(paths, out, proven_intro)

    # An intro nothing distant confirmed (a season of three or fewer
    # episodes has no pair three apart to test) that rests on weak
    # matches alone: two short agreements already score 0.6, enough for
    # the scheduler to put a break at its end — mid-scene when the
    # "intro" was a shared sting (review 2026-10-03 B10). Keep it as
    # data, below the scheduler's bar; a strong continuous match keeps
    # its confidence.
    for p in paths:
        it = out[p]["intro"]
        if it and p not in proven_intro and p not in strong_intro \
                and it[2] >= UNPROVEN_INTRO_CONF:
            out[p]["intro"] = (it[0], it[1], UNPROVEN_INTRO_CONF - 0.05)

    for p in paths:
        out[p].pop("_sibs", None)
    return out


def _recap_spans(head: np.ndarray, head_rate: float,
                 prior: np.ndarray, prior_rate: float,
                 prior_exclude: List[Tuple[float, float]]
                 ) -> List[Tuple[float, float]]:
    """Head-time spans whose audio re-appears ANYWHERE in `prior`
    (each recap clip at its own offset). prior_exclude = time ranges
    in the prior episode whose matches don't count as recap evidence
    (its intro and credits — shared theme music proves nothing)."""
    pos: Dict[int, List[int]] = defaultdict(list)
    for i, h in enumerate(prior.tolist()):
        pos[h].append(i)
    votes: Dict[int, int] = defaultdict(int)
    # Tolerant voting (recap clips are SHORT): exact equality across
    # two encodes only holds for ~13% of items, starving a 3s clip of
    # votes — probing each hash's 32 one-bit variants roughly triples
    # the hit rate while random noise stays near zero (≈33/2^32 per
    # pair over ~70M pairs ≈ half a vote per comparison, total).
    for j, h in enumerate(head.tolist()):
        for hv in (h, *(h ^ (1 << b) for b in range(32))):
            ps = pos.get(hv)
            if not ps or len(ps) > COMMON_HASH_CAP:
                continue
            for i in ps:
                votes[i - j] += 1
    if not votes:
        return []
    top = sorted(votes.items(), key=lambda kv: -kv[1])[:RECAP_TOP_OFFSETS]
    excl = [(int(a * prior_rate), int(b * prior_rate))
            for a, b in prior_exclude]
    spans: List[Tuple[float, float]] = []
    min_items = int(RECAP_CLIP_MIN_S * head_rate)
    for off, v in top:
        if v < RECAP_CLIP_VOTES:
            break
        run = _longest_run(prior, head, off)
        if run is None:
            continue
        j0, j1 = run
        if j1 - j0 < min_items:
            continue
        # Where does this clip live in the PRIOR episode? Skip spans
        # that are just its intro/credits theme.
        p_mid = (j0 + j1) // 2 + off
        if any(a <= p_mid <= b for a, b in excl):
            continue
        spans.append((j0 / head_rate, j1 / head_rate))
    return spans


def detect_recaps(files: List[Dict[str, Any]],
                  intro_starts: Dict[str, float],
                  prev_tail: Optional[List[Dict[str, Any]]] = None,
                  intro_ends: Optional[Dict[str, float]] = None
                  ) -> Dict[str, Any]:
    """Recap windows for one season. files = [{"realpath", "duration"}]
    sorted by path; intro_starts maps realpath → its detected intro
    start (the recap must END by then, and bounding the scanned head
    at the intro keeps the theme from matching itself in the prior
    episode). Episodes without a known intro scan a capped head and
    exclude the prior episodes' intro regions from the match pool.
    intro_ends (same keys) lets a theme-at-zero season blanket-exclude
    the theme zone from EVERY pool episode: intro detection is exact-
    hash and misses odd encodes, but this matcher is bit-tolerant, so
    an unexcluded theme in ONE undetected prior is enough to fake a
    97-second "recap" (A-Team S03).
    Returns {realpath: (start_s, end_s, conf) | None}."""
    # One FULL fingerprint per episode, reused as both "this episode's
    # head" (a slice) and "prior episode's pool".
    fps: Dict[str, Any] = {}
    for f in files:
        dur = float(f.get("duration") or 0)
        if dur > 60:
            fps[f["realpath"]] = fingerprint(f["realpath"], 0, dur)

    # Season premieres recap the PREVIOUS season — the caller hands us
    # its last few episodes so the premiere isn't a permanent miss.
    tail_paths: List[str] = []
    if prev_tail:
        for f in prev_tail:
            dur = float(f.get("duration") or 0)
            if dur > 60:
                fps[f["realpath"]] = fingerprint(f["realpath"], 0, dur)
                tail_paths.append(f["realpath"])

    out: Dict[str, Any] = {}
    paths = [f["realpath"] for f in files]
    durs = {f["realpath"]: float(f.get("duration") or 0) for f in files}
    if prev_tail:
        for f in prev_tail:
            durs[f["realpath"]] = float(f.get("duration") or 0)

    # Theme-at-zero seasons (A-Team, Beauty & the Beast '87 open COLD
    # on the title sequence): nothing can precede an intro that starts
    # at 0, and the theme zone must be dead as evidence in every pool
    # episode — including the ones intro detection missed.
    zero_theme_end = 0.0
    for k, v in intro_starts.items():
        if v is not None and v <= 2.0:
            zero_theme_end = max(zero_theme_end,
                                 float((intro_ends or {}).get(k, 0.0))
                                 + 10.0)
    # …unless the season ALSO has a validated intro at a late
    # position: then the zero-start rows are boilerplate (Alias's
    # "My name is Sydney Bristow" monologue), not the theme — the
    # real theme is excluded per episode where detected, and
    # blanketing the pool's heads would bury the chain evidence the
    # remixed early-season recaps depend on.
    if any(v is not None and v >= 60.0 for v in intro_starts.values()):
        zero_theme_end = 0.0

    for idx, p in enumerate(paths):
        out[p] = None
        if not fps.get(p):
            continue
        if idx == 0 and not tail_paths:
            continue   # premiere with no prior season on hand
        fp, rate = fps[p]
        own_intro = intro_starts.get(p)
        # NOT `or`: an intro at exactly 0.0 is falsy but very real —
        # it means there is no pre-intro head at all.
        head_end_s = (own_intro if own_intro is not None
                      else min(RECAP_HEAD_MAX_S, durs[p]))
        head_n = int(head_end_s * rate)
        head = fp[:head_n]
        if len(head) < int(RECAP_MIN_S * rate):
            continue

        # Matched clip spans against EVERY prior episode of the season
        # (serialized recaps sample the whole arc — the Nurse Jackie
        # S02E12 recap pulls from well before E10/E11), with
        # each prior's intro/credits zones excluded as evidence
        # (shared theme music proves nothing). Two passes: STRICT
        # excludes every prior's head (bumper territory). When it
        # misses, the CHAIN pass re-admits the priors' heads — a
        # remixed recap (narration and music laid over the clips,
        # Alias E03-E09) matches nothing except earlier episodes'
        # recaps, which repeat the same arc beats all season — gated
        # at 25s, longer than any bumper (≤17s), with the theme zone
        # still dead.
        pool_paths = paths[:idx] if idx > 0 else tail_paths

        def _pool_excludes(q: str) -> List[Tuple[float, float]]:
            base: List[Tuple[float, float]] = []
            if zero_theme_end:
                base.append((0.0, zero_theme_end))
            qi = intro_starts.get(q)
            if qi is not None:
                base.append((qi, qi + 200.0))
            if durs.get(q, 0) > TAIL_SCAN_S:
                base.append((durs[q] - TAIL_SCAN_S, durs[q]))
            return base

        spans: List[Tuple[float, float]] = []
        for q in pool_paths:
            if not fps.get(q):
                continue
            qfp, qrate = fps[q]
            spans += _recap_spans(
                head, rate, qfp, qrate,
                _pool_excludes(q) + [(0.0, RECAP_POOL_HEAD_EXCLUDE_S)])
        hit = _pick_recap(spans, head_end_s)
        if hit is None:
            spans = []
            for q in pool_paths:
                if not fps.get(q):
                    continue
                qfp, qrate = fps[q]
                spans += _recap_spans(head, rate, qfp, qrate,
                                      _pool_excludes(q))
            hit = _pick_recap(spans, head_end_s,
                              min_len=RECAP_CHAIN_MIN_S)
        out[p] = hit
    return out


def _pick_recap(spans: List[Tuple[float, float]], head_end_s: float,
                min_len: float = RECAP_MIN_S
                ) -> Optional[Tuple[float, float, float]]:
    """Cluster matched spans (gap ≤ RECAP_SPAN_GAP_S); the earliest
    qualifying cluster decides — hit or miss."""
    if not spans:
        return None
    spans = sorted(spans)
    clusters: List[List[Tuple[float, float]]] = [[spans[0]]]
    for sp in spans[1:]:
        if sp[0] - clusters[-1][-1][1] <= RECAP_SPAN_GAP_S:
            clusters[-1].append(sp)
        else:
            clusters.append([sp])
    for cl in clusters:
        s0 = cl[0][0]
        s1 = cl[-1][1]
        length = s1 - s0
        covered = sum(b - a for a, b in cl)
        if not (max(RECAP_MIN_S, min_len) <= length <= RECAP_MAX_S):
            continue
        if s0 > RECAP_START_WITHIN_S:
            continue
        coverage = covered / max(1.0, length)
        # ≥2 clips or one long continuous match; thin single blips
        # are teaser reuse or coincidence, not a recap.
        if len(cl) < 2 and covered < 6.0:
            continue
        conf = round(min(1.0, 0.35 + 0.4 * coverage
                         + 0.05 * len(cl)), 3)
        if conf >= MIN_WRITE_CONF:
            return (max(0.0, s0 - 1.0),
                    min(head_end_s, s1 + 1.0), conf)
        return None   # earliest cluster decides — hit or miss
    return None


# ---------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------

def _conn():
    from krevon.library_io import LibraryIO
    from krevon.db_util import connect_db
    conn = connect_db(LibraryIO().db_path)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS media_segments ("
        "  path TEXT NOT NULL, segment_type TEXT NOT NULL,"
        "  start_s REAL NOT NULL, end_s REAL NOT NULL,"
        "  confidence REAL, source TEXT, created_at TEXT,"
        "  PRIMARY KEY (path, segment_type))")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS media_segments_scan ("
        "  path TEXT PRIMARY KEY, scanned_at TEXT,"
        "  found_intro INTEGER, found_credits INTEGER)")
    # Recap pass ledger (2026-09-28): NULL = recap detection hasn't
    # run for this row yet (the intro/credits sweep predates recaps).
    cols = {r[1] for r in conn.execute(
        "PRAGMA table_info(media_segments_scan)").fetchall()}
    if "found_recap" not in cols:
        conn.execute("ALTER TABLE media_segments_scan "
                     "ADD COLUMN found_recap INTEGER")
    # Transcript recap pass ledger (2026-10-05): when an episode with
    # a transcript and no recap was last judged by its words.
    if "text_recap_at" not in cols:
        conn.execute("ALTER TABLE media_segments_scan "
                     "ADD COLUMN text_recap_at TEXT")
    return conn


def scan_group(derived_tag: str, season_number: int) -> Dict[str, int]:
    """Detect + persist segments for one (show, season). Idempotent —
    re-running replaces that group's rows."""
    from krevon.db_util import connect_db  # noqa: F401  (via _conn)
    conn = _conn()
    rows = conn.execute(
        "SELECT realpath, duration FROM library_entries "
        "WHERE category='shows' AND derived_tag=? AND season_number=? "
        "ORDER BY realpath", (derived_tag, season_number)).fetchall()
    files = [{"realpath": r[0], "duration": r[1]} for r in rows]
    now = datetime.now().isoformat(timespec="seconds")
    stats = {"episodes": len(files), "intro": 0, "credits": 0}
    if len(files) >= 2:
        res = detect_season(files)
    else:
        res = {f["realpath"]: {"intro": None, "credits": None}
               for f in files}
    # A rescan replaces the group's verdict wholesale — rows a new
    # pass no longer endorses (e.g. after a threshold change) must
    # not linger as stale promises to the player.
    for f in files:
        conn.execute("DELETE FROM media_segments WHERE path = ?",
                     (f["realpath"],))
    for p, seg in res.items():
        for kind in ("intro", "credits"):
            hit = seg.get(kind)
            if hit and hit[2] >= MIN_WRITE_CONF:
                s, e, conf = hit
                conn.execute(
                    "INSERT INTO media_segments (path, segment_type, "
                    "start_s, end_s, confidence, source, created_at) "
                    "VALUES (?,?,?,?,?,?,?) ON CONFLICT(path, "
                    "segment_type) DO UPDATE SET start_s=excluded."
                    "start_s, end_s=excluded.end_s, confidence="
                    "excluded.confidence, source=excluded.source, "
                    "created_at=excluded.created_at",
                    (p, kind, round(s, 2), round(e, 2), conf,
                     "chromaprint", now))
                stats[kind] += 1
        conn.execute(
            "INSERT INTO media_segments_scan (path, scanned_at, "
            "found_intro, found_credits) VALUES (?,?,?,?) "
            "ON CONFLICT(path) DO UPDATE SET scanned_at=excluded."
            "scanned_at, found_intro=excluded.found_intro, "
            "found_credits=excluded.found_credits",
            (p, now, 1 if seg.get("intro") else 0,
             1 if seg.get("credits") else 0))
    conn.commit()
    conn.close()
    _log.info("media_segments: %s S%s → %d eps, %d intros, %d credits",
              derived_tag, season_number, stats["episodes"],
              stats["intro"], stats["credits"])
    # Recap pass rides every fresh season scan (it wants the intro
    # rows written above, so it runs after them).
    try:
        stats["recaps"] = scan_group_recaps(
            derived_tag, season_number)["recaps"]
    except Exception as e:  # noqa: BLE001
        _log.warning("recap pass failed for %s S%s: %s",
                     derived_tag, season_number, e)
    return stats


def scan_group_recaps(derived_tag: str, season_number: int
                      ) -> Dict[str, int]:
    """Recap pass for one (show, season): match each episode's pre-
    intro head against its predecessors, store segment_type='recap'
    rows, stamp found_recap on the ledger. Idempotent."""
    conn = _conn()
    rows = conn.execute(
        "SELECT realpath, duration FROM library_entries "
        "WHERE category='shows' AND derived_tag=? AND season_number=? "
        "ORDER BY realpath", (derived_tag, season_number)).fetchall()
    files = [{"realpath": r[0], "duration": r[1]} for r in rows]
    intro_starts: Dict[str, float] = {}
    intro_ends: Dict[str, float] = {}
    for f in files:
        seg = conn.execute(
            "SELECT start_s, end_s FROM media_segments WHERE path=? "
            "AND segment_type='intro'", (f["realpath"],)).fetchone()
        if seg:
            intro_starts[f["realpath"]] = float(seg[0])
            intro_ends[f["realpath"]] = float(seg[1])
    # Previous season's last episodes — the premiere's recap pool.
    prev_sn = conn.execute(
        "SELECT MAX(season_number) FROM library_entries WHERE "
        "category='shows' AND derived_tag=? AND season_number < ?",
        (derived_tag, season_number)).fetchone()[0]
    prev_tail = None
    if prev_sn is not None:
        tail_rows = conn.execute(
            "SELECT realpath, duration FROM library_entries WHERE "
            "category='shows' AND derived_tag=? AND season_number=? "
            "ORDER BY realpath DESC LIMIT 3",
            (derived_tag, prev_sn)).fetchall()
        prev_tail = [{"realpath": r[0], "duration": r[1]}
                     for r in tail_rows]
        for f in prev_tail:
            seg = conn.execute(
                "SELECT start_s, end_s FROM media_segments WHERE "
                "path=? AND segment_type='intro'",
                (f["realpath"],)).fetchone()
            if seg:
                intro_starts[f["realpath"]] = float(seg[0])
                intro_ends[f["realpath"]] = float(seg[1])
    if len(files) >= 2 or (files and prev_tail):
        res = detect_recaps(files, intro_starts, prev_tail=prev_tail,
                            intro_ends=intro_ends)
    else:
        res = {f["realpath"]: None for f in files}
    now = datetime.now().isoformat(timespec="seconds")
    n_found = 0
    for p, hit in res.items():
        conn.execute("DELETE FROM media_segments WHERE path=? AND "
                     "segment_type='recap'", (p,))
        if hit:
            s0, s1, conf = hit
            conn.execute(
                "INSERT INTO media_segments (path, segment_type, "
                "start_s, end_s, confidence, source, created_at) "
                "VALUES (?,?,?,?,?,?,?)",
                (p, "recap", round(s0, 2), round(s1, 2), conf,
                 "chromaprint-recap", now))
            n_found += 1
        conn.execute(
            "INSERT INTO media_segments_scan (path, scanned_at, "
            "found_intro, found_credits, found_recap) "
            "VALUES (?,?,0,0,?) ON CONFLICT(path) DO UPDATE SET "
            "found_recap=excluded.found_recap, text_recap_at=NULL",
            (p, now, 1 if hit else 0))
    conn.commit()
    conn.close()
    _log.info("media_segments: %s S%s recap pass → %d/%d episodes",
              derived_tag, season_number, n_found, len(files))
    return {"episodes": len(files), "recaps": n_found}


def next_unscanned_group() -> Optional[Tuple[str, int]]:
    """One (show, season) that still has unscanned episodes."""
    conn = _conn()
    row = conn.execute(
        "SELECT derived_tag, season_number FROM library_entries "
        "WHERE category='shows' AND derived_tag IS NOT NULL "
        "AND season_number IS NOT NULL AND realpath NOT IN "
        "(SELECT path FROM media_segments_scan) "
        "GROUP BY derived_tag, season_number "
        "ORDER BY derived_tag, season_number LIMIT 1").fetchone()
    conn.close()
    return (row[0], row[1]) if row else None


def next_recap_pending_group() -> Optional[Tuple[str, int]]:
    """One fully-scanned (show, season) the RECAP pass hasn't visited
    (found_recap NULL = scanned before recaps existed)."""
    conn = _conn()
    row = conn.execute(
        "SELECT le.derived_tag, le.season_number FROM library_entries "
        "le JOIN media_segments_scan ms ON ms.path = le.realpath "
        "WHERE le.category='shows' AND le.derived_tag IS NOT NULL "
        "AND le.season_number IS NOT NULL AND ms.found_recap IS NULL "
        "GROUP BY le.derived_tag, le.season_number "
        "ORDER BY le.derived_tag, le.season_number LIMIT 1").fetchone()
    conn.close()
    return (row[0], row[1]) if row else None


_TEXT_PENDING = (
    "FROM library_entries le JOIN media_segments_scan ms "
    "ON ms.path = le.realpath JOIN transcripts_index t "
    "ON t.path = le.realpath AND t.status = 'ok' "
    "WHERE le.category='shows' AND le.derived_tag IS NOT NULL "
    "AND le.season_number IS NOT NULL AND ms.found_recap IS NOT NULL "
    "AND ms.text_recap_at IS NULL AND NOT EXISTS (SELECT 1 FROM "
    "media_segments m WHERE m.path = le.realpath "
    "AND m.segment_type = 'recap')")


def next_text_recap_group() -> Optional[Tuple[str, int]]:
    """One (show, season) holding an episode the audio recap pass
    found nothing in, that has a transcript the words pass hasn't
    read yet (Whisper often lands after the audio pass)."""
    conn = _conn()
    row = conn.execute(
        "SELECT le.derived_tag, le.season_number " + _TEXT_PENDING +
        " GROUP BY 1, 2 ORDER BY 1, 2 LIMIT 1").fetchone()
    conn.close()
    return (row[0], row[1]) if row else None


def scan_group_text_recaps(derived_tag: str, season_number: int
                           ) -> Dict[str, int]:
    """Words pass for one (show, season): recaps the audio matcher
    missed because they are re-mixed (krevon/recap_text.py). Only
    fills episodes with no recap row; never replaces one."""
    from krevon import recap_text
    conn = _conn()
    try:
        paths = [r[0] for r in conn.execute(
            "SELECT realpath FROM library_entries WHERE category='shows' "
            "AND derived_tag=? AND season_number=? ORDER BY realpath",
            (derived_tag, season_number)).fetchall()]
        todo = {r[0] for r in conn.execute(
            "SELECT le.realpath " + _TEXT_PENDING +
            " AND le.derived_tag=? AND le.season_number=?",
            (derived_tag, season_number)).fetchall()}
        earlier = [r[0] for r in conn.execute(
            "SELECT realpath FROM library_entries WHERE category='shows' "
            "AND derived_tag=? AND season_number < ? "
            "ORDER BY season_number, realpath",
            (derived_tag, season_number)).fetchall()]
        intro_starts = {r[0]: float(r[1]) for r in conn.execute(
            "SELECT m.path, m.start_s FROM media_segments m JOIN "
            "library_entries le ON le.realpath = m.path WHERE "
            "m.segment_type='intro' AND le.derived_tag=? AND "
            "le.season_number=?", (derived_tag, season_number))}
        res = recap_text.detect(conn, paths, earlier, intro_starts,
                                only=todo)
        now = datetime.now().isoformat(timespec="seconds")
        n_found = 0
        for p in todo:
            hit = res.get(p)
            if hit:
                s0, s1, conf = hit
                conn.execute(
                    "INSERT OR IGNORE INTO media_segments (path, "
                    "segment_type, start_s, end_s, confidence, source, "
                    "created_at) VALUES (?,?,?,?,?,?,?)",
                    (p, "recap", s0, s1, conf, "transcript-recap", now))
                n_found += 1
            conn.execute(
                "UPDATE media_segments_scan SET text_recap_at=?, "
                "found_recap=CASE WHEN ? THEN 1 ELSE found_recap END "
                "WHERE path=?", (now, 1 if hit else 0, p))
        conn.commit()
    finally:
        conn.close()
    if n_found:
        _log.info("media_segments: %s S%s words recap pass → %d/%d "
                  "episodes", derived_tag, season_number, n_found,
                  len(todo))
    return {"episodes": len(todo), "recaps": n_found}


def segments_for_path(realpath: str) -> List[Dict[str, Any]]:
    conn = _conn()
    rows = conn.execute(
        "SELECT segment_type, start_s, end_s, confidence, source "
        "FROM media_segments WHERE path=?", (realpath,)).fetchall()
    conn.close()
    return [{"type": r[0], "start_s": r[1], "end_s": r[2],
             "confidence": r[3], "source": r[4]} for r in rows]
