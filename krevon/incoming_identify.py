"""What is this uploaded file? — the decision half of the incoming queue.

2026-09-30: identifying files should not need a person. Most of that
day's hand work was identifying re-pulled episodes whose source numbered
or named them differently from TMDB (Clarissa, DuckTales S1E55, Lost
Girl "S01E112", Apothecary files named S02E25-48 when TMDB has no S2,
Zelda's swapped E12/E13). This module turns the same reasoning into
rules. Everything here is pure: callers pass in the parsed name, the
episode pools and what the library already holds, so the rules are
unit-tested offline against those real cases.

Doctrine (docs/Krevon-Library-Import-Kickoff.md):
  * Library files carry TMDB numbering; the source's SxxEyy is evidence.
  * A strong, unique title match beats the source's number.
  * Only a gap-filling file whose signals agree is filed without asking;
    anything that replaces, duplicates or contradicts asks.
"""
from __future__ import annotations

import difflib
import os
import re
from typing import Any, Dict, Iterable, List, Optional, Tuple

from krevon.episode_title_match import (
    SCORE_LOW, _PART_WORDS, _SE_RE, _clean_tail, filename_title, normalize,
    score_titles)

TITLE_OK = 0.90        # a title this close names the episode...
TITLE_MARGIN = 0.15    # ...when no other episode comes this close
SHOW_OK = 0.90

_SEASON_DIR = re.compile(r"^(?:(?:season|series|s|сезон)[ ._\-]*(\d{1,2})"
                         r"|(\d{1,2})[ ._\-]*сезон)$", re.I)
_MULTI_EP = re.compile(r"[Ss](\d{1,2})[ ._\-]?[Ee](\d{2,3})"
                       r"(?:[ ._\-]?[Ee-](\d{2,3}))+")
_NXM = re.compile(r"(?:^|[ ._\-])(\d{1,2})x(\d{2,3})(?=$|[ ._\-])")
_BARE_EP = re.compile(r"(?:^|[ ._\-])(?:e|ep|episode)[ ._]?(\d{1,3})(?=$|[ ._\-])"
                      r"|(?:^|\s)-\s(\d{1,3})\s-(?=\s)|^(\d{1,3})\s*[-.]\s", re.I)
# Russian names: "2 сезон 5 серия", "Сезон 2 Серия 5", "5 серия" (season /
# episode), as Russian sources write them (2026-11-21).
_RU_SE = (re.compile(r"(\d{1,2})\s*сезон\W{0,3}(\d{1,3})\s*сери[яи]", re.I),
          re.compile(r"сезон\s*(\d{1,2})\W{0,3}сери[яи]\s*(\d{1,3})", re.I))
_RU_EP = (re.compile(r"(\d{1,3})\s*сери[яи]", re.I),
          re.compile(r"сери[яи]\s*(\d{1,3})", re.I))
_JOINERS = re.compile(r"\s+(?:/|&|;|\+)\s+|\s*;\s*")


def _clean_show(s: str) -> str:
    s = re.sub(r"[._]+", " ", s or "")
    s = re.sub(r"[\[(]?\b(?:19|20)\d{2}\b[\])]?", " ", s)
    return re.sub(r"\s+", " ", s).strip(" -|｜–—:")


# Folders a downloader nests episodes in that say nothing about the show
# ("incoming/output/peacock/law and order svu/episodes/…",
# 2026-11-21). The show folder is the one nearest the file that isn't
# one of these or a season folder.
_GENERIC_DIRS = {
    "episodes", "episode", "eps", "output", "outputs", "download",
    "downloads", "downloaded", "complete", "completed", "done", "finished",
    "tv", "tv shows", "tvshows", "shows", "series", "video", "videos",
    "media", "incoming", "new", "specials", "extras", "featurettes",
    "peacock", "netflix", "hulu", "max", "hbo", "hbo max", "hbomax",
    "amazon", "prime", "prime video", "amazon prime", "disney",
    "disney plus", "disneyplus", "paramount", "paramount plus",
    "paramountplus", "apple tv", "appletv", "apple tv plus", "crunchyroll",
    "youtube", "tubi", "pluto", "pluto tv", "roku", "freevee", "plex",
    # Folders the operator makes for a second go (2026-11-23,
    # "Кухня/missing" read as TMDB's "Missing").
    "missing", "redownload", "redownloads", "re download", "re downloads",
    "redo", "retry", "fixed", "fixes", "replacement", "replacements",
    "repair", "repairs", "unsorted", "to sort", "misc", "temp", "tmp",
    "todo", "inbox",
}


def _generic_dir(d: str) -> bool:
    return bool(_SEASON_DIR.match(d.strip())) or \
        normalize(_clean_show(d)) in _GENERIC_DIRS


def show_folder(relpath: str) -> Optional[str]:
    """The upload's show folder, relative to the incoming root: the
    folder nearest the file that isn't a season or a downloader's
    generic folder ("output/peacock/law and order svu"). None for a
    file with no such folder (loose at the top, or only generic ones)."""
    dirs = [p for p in relpath.replace("\\", "/").split("/") if p][:-1]
    for i in range(len(dirs) - 1, -1, -1):
        if not _generic_dir(dirs[i]):
            return "/".join(dirs[:i + 1])
    return None


def parse_name(relpath: str) -> Dict[str, Any]:
    """Everything the path says about the file. `relpath` is relative to
    the incoming root ("Clarissa/S02/Clarissa_S02E09_Cool Hand.mp4")."""
    parts = [p for p in relpath.replace("\\", "/").split("/") if p]
    base = parts[-1]
    stem = os.path.splitext(base)[0]
    dirs = parts[:-1]
    sf = show_folder(relpath)
    out: Dict[str, Any] = {
        "folder_show": _clean_show(sf.rsplit("/", 1)[-1]) if sf else None,
        "name_show": None, "season": None, "episode": None,
        "episodes": [], "title": None, "season_from": None,
    }
    folder_season = None
    for d in dirs[len(sf.split("/")) if sf else 0:]:
        m = _SEASON_DIR.match(d.strip())
        if m:
            folder_season = int(m.group(1) or m.group(2))

    m = _SE_RE.search(stem)
    if m:
        out["season"], out["episode"] = int(m.group(1)), int(m.group(2))
        out["season_from"] = "name"
        out["name_show"] = _clean_show(stem[:m.start()]) or None
        out["title"] = filename_title(base)
        mm = _MULTI_EP.search(stem)
        if mm:
            nums = [int(x) for x in re.findall(r"(\d{2,3})",
                                               mm.group(0)[len(m.group(0)):])]
            out["episodes"] = [out["episode"]] + [n for n in nums
                                                  if n != out["episode"]]
    else:
        m2 = _NXM.search(stem) or next(
            (r.search(stem) for r in _RU_SE if r.search(stem)), None)
        if m2:
            out["season"], out["episode"] = int(m2.group(1)), int(m2.group(2))
            out["season_from"] = "name"
            out["name_show"] = _clean_show(stem[:m2.start()]) or None
            out["title"] = _clean_tail(stem[m2.end():])
        else:
            # "5 серия" beats a leading playlist position ("01 - … 5 серия").
            m3 = next((r.search(stem) for r in _RU_EP if r.search(stem)),
                      None) or _BARE_EP.search(stem)
            if re.fullmatch(r"\s*(\d{1,3})\s*", stem):
                # The name IS the number ("120.mp4").
                out["episode"] = int(stem.strip())
            elif m3:
                out["episode"] = int(next(g for g in m3.groups() if g))
                out["title"] = _clean_tail(stem[m3.end():])
                pre = _clean_show(stem[:m3.start()])
                out["name_show"] = pre or None
            else:
                out["title"] = _clean_tail(stem)
            if folder_season is not None:
                out["season"], out["season_from"] = folder_season, "folder"
    if out["episode"] is not None and not out["episodes"]:
        out["episodes"] = [out["episode"]]
    # A leading playlist position isn't part of the show's name
    # ("01 - Кухня - 2 сезон 5 серия"). Needs the spaces: "9-1-1" stays.
    if out["name_show"]:
        out["name_show"] = re.sub(r"^\d{1,3}(?:\s+-\s+|\.\s+)", "",
                                  out["name_show"]).strip() or None
    # A title that is just the show's own name carries nothing — the
    # file's or its folder's ("2 сезон/05 - Кухня.mp4").
    if out["title"] and normalize(out["title"]) in {
            normalize(n) for n in (out["name_show"], out["folder_show"])
            if n}:
        out["title"] = None
    return out


# ---------------------------------------------------------------------
# Show
# ---------------------------------------------------------------------

def _show_score(name: str, cand: str) -> float:
    """Stricter than score_titles: no containment rescue, so "Star
    Trek" never lands on "Star Trek The Next Generation"."""
    a = re.sub(r"^the ", "", normalize(name))
    b = re.sub(r"^the ", "", normalize(cand))
    if not a or not b:
        return 0.0
    if a == b or a.replace(" ", "") == b.replace(" ", ""):
        return 1.0
    return difflib.SequenceMatcher(None, a, b).ratio()


def resolve_show(parsed: Dict[str, Any], shows: Iterable[Dict[str, Any]]
                 ) -> Dict[str, Any]:
    """Match the folder / filename show name to a library show.
    shows: [{"tag", "title", "tmdb_show_id"}]. Returns {"tag", ...,
    "score", "ambiguous": [tags]} — tag None when nothing is close."""
    names = [n for n in (parsed.get("folder_show"), parsed.get("name_show"))
             if n]
    scored: List[Tuple[float, Dict[str, Any]]] = []
    for s in shows:
        cands = [s["tag"].replace("_", " ")] + ([s["title"]] if s.get("title")
                                               else [])
        best = max((_show_score(n, c) for n in names for c in cands),
                   default=0.0)
        scored.append((best, s))
    scored.sort(key=lambda x: -x[0])
    if not scored or scored[0][0] < SHOW_OK:
        return {"tag": None, "score": scored[0][0] if scored else 0.0,
                "names": names, "ambiguous": []}
    top = scored[0][0]
    tied = [s for sc, s in scored if sc >= top - 0.001]
    # A folder named exactly like the tag settles a tie (two shows can
    # share TMDB's title: Beauty and the Beast 1987 / 2012).
    if len(tied) > 1 and parsed.get("folder_show"):
        exact = [s for s in tied if normalize(s["tag"].replace("_", " "))
                 == normalize(parsed["folder_show"])]
        if len(exact) == 1:
            tied = exact
    out = dict(tied[0])
    out.update(score=round(top, 3), names=names,
               ambiguous=[s["tag"] for s in tied] if len(tied) > 1 else [])
    return out


# ---------------------------------------------------------------------
# Episode
# ---------------------------------------------------------------------

def _rank(title: str, pool: List[Dict[str, Any]], show_names: List[str]
          ) -> List[Tuple[float, Dict[str, Any]]]:
    """Every episode scored against the file title, best first. A
    title that still carries the show name as a prefix is also tried
    without it."""
    cands = [title]
    nt = normalize(title)
    for sn in show_names:
        ns = normalize(sn)
        if ns and nt.startswith(ns + " "):
            cands.append(nt[len(ns) + 1:])
    out = []
    for ep in pool:
        s = max(score_titles(c, ep.get("name") or "") * (1.0 - 0.02 * i)
                for i, c in enumerate(cands))
        out.append((s, ep))
    out.sort(key=lambda x: -x[0])
    return out


def _slot(ep: Optional[Dict[str, Any]]) -> Optional[Tuple[int, int]]:
    return (int(ep["season"]), int(ep["episode"])) if ep else None


def _by_title(title, pool, show_names):
    ranked = _rank(title, pool, show_names)
    if not ranked:
        return None, 0.0, 0.0
    best_s, best = ranked[0]
    runner = next((s for s, e in ranked[1:]
                   if _slot(e) != _slot(best)
                   and normalize(e.get("name") or "")
                   != normalize(best.get("name") or "")), 0.0)
    return best, best_s, best_s - runner


CLEAR_WIN = 0.85       # a title this close...
CLEAR_LEAD = 0.40      # ...that far ahead of every other episode
EXACT = 0.98


def _title_names_it(sc: float, margin: float, title_ok: float,
                    title_margin: float, file_title: str = "",
                    tmdb_name: str = "") -> bool:
    """Episode names are the source of truth (2026-10-01: a
    streaming rip's numbers are its own, its titles are right). Beyond
    "close and well ahead", two shapes are just as decisive:
      * the only exact match — "Say Cheese and Die" next to "Say
        Cheese and Die-Again!", "Night of the Living Dummy II" next to
        "…III (1)": the sequel's similarity is no doubt;
      * a clear winner — "It Came From Beneath the Kitchen Sink" is
        0.88 to TMDB's "…Beneath the Sink" and 0.39 to anything else —
        but only when the file ADDS words to TMDB's title. A file
        missing some of TMDB's words may be another episode entirely:
        "Say Cheese and Die" is 0.86 to "Say Cheese and Die-Again!"
        when the original isn't in the pool, "Once More" 0.85 to "Once
        More, with Feeling" (review 2026-10-01). Those ask."""
    if sc >= title_ok and margin >= title_margin:
        return True
    if sc >= EXACT and sc - margin < EXACT:
        return True
    # The score must be real similarity, not score_titles' 0.85 floor
    # for containment / same-words-reordered ("Dog Bites Man" vs "Man
    # Bites Dog") — review 2026-10-01.
    return (sc >= CLEAR_WIN and margin >= CLEAR_LEAD
            and _adds_only(file_title, tmdb_name)
            and difflib.SequenceMatcher(
                None, normalize(file_title),
                normalize(tmdb_name)).ratio() >= CLEAR_WIN)


def _adds_only(file_title: str, tmdb_name: str) -> bool:
    """Every word of TMDB's title is in the file's title."""
    fw = set(normalize(file_title).split())
    tw = set(normalize(tmdb_name).split())
    return bool(tw) and tw <= fw


def _split_title(title: str) -> List[str]:
    segs = [s.strip() for s in _JOINERS.split(title or "") if s.strip()]
    return segs if len(segs) >= 2 else []


def identify_episode(parsed: Dict[str, Any], pool: List[Dict[str, Any]],
                     *, alt_pools: Optional[Dict[str, List[Dict[str, Any]]]]
                     = None, show_names: Optional[List[str]] = None,
                     title_ok: float = TITLE_OK,
                     title_margin: float = TITLE_MARGIN) -> Dict[str, Any]:
    """Which TMDB episode(s) this file is. pool: TMDB episodes
    [{"season", "episode", "name", "runtime"?}]. alt_pools: TVmaze /
    TVDB lists in their own numbering, consulted by title only.

    Returns {"targets": [(s, e)], "confidence": high|medium|low,
    "reasons": [...], "candidates": [{"season","episode","name","why"}]}.
    """
    show_names = show_names or []
    by_slot = {_slot(e): e for e in pool}
    title = parsed.get("title")
    s, e = parsed.get("season"), parsed.get("episode")
    num_ep = by_slot.get((s, e)) if s is not None and e is not None else None
    reasons: List[str] = []
    cands: List[Dict[str, Any]] = []

    def cand(ep, why):
        if ep and all(_slot(ep) != (c["season"], c["episode"]) for c in cands):
            cands.append({"season": ep["season"], "episode": ep["episode"],
                          "name": ep.get("name") or "", "why": why})

    def result(targets, conf):
        return {"targets": targets, "confidence": conf,
                "reasons": reasons, "candidates": cands}

    # Two episodes in one file: "S01E01E02", or a title naming two.
    if len(parsed.get("episodes") or []) >= 2 and s is not None:
        slots = [(s, n) for n in parsed["episodes"] if (s, n) in by_slot]
        if len(slots) == len(parsed["episodes"]):
            for sl in slots:
                cand(by_slot[sl], "number")
            reasons.append(f"file holds {len(slots)} episodes by number")
            return result(slots, "medium")
    segs = _split_title(title) if title else []
    if segs:
        picks = []
        for seg in segs:
            best, sc, margin = _by_title(seg, pool, show_names)
            if best is None or sc < title_ok or margin < title_margin:
                picks = []
                break
            picks.append((best, sc))
        slots = [_slot(b) for b, _ in picks]
        if picks and len(set(slots)) == len(slots):
            for b, sc in picks:
                cand(b, f"title {sc:.2f}")
            reasons.append(f"title names {len(picks)} episodes")
            return result(slots, "medium")

    if title:
        best, sc, margin = _by_title(title, pool, show_names)
        # Two episodes share the name (S02E06 and S05E06 "Halloween"):
        # the title can't choose — the file's number can, else ask
        # (review 2026-10-01).
        if best is not None:
            nb = normalize(best.get("name") or "")
            twins = [e for e in pool if _slot(e) != _slot(best)
                     and normalize(e.get("name") or "") == nb]
            if twins:
                if num_ep is not None and _slot(num_ep) in (
                        [_slot(best)] + [_slot(t) for t in twins]):
                    best = num_ep
                else:
                    margin = 0.0
                    for t in twins:
                        cand(t, f"same title {sc:.2f}")
        if best is not None and _title_names_it(
                sc, margin, title_ok, title_margin, title,
                best.get("name") or ""):
            cand(best, f"title {sc:.2f}")
            reasons.append(f"title {sc:.2f} (next best {sc - margin:.2f})")
            if num_ep is None or _slot(num_ep) == _slot(best):
                if num_ep is not None:
                    reasons.append("number agrees")
                elif s is not None:
                    reasons.append(f"source said S{s:02d}E{e:02d}, "
                                   "which TMDB doesn't have")
                return result([_slot(best)], "high")
            cand(num_ep, "number")
            reasons.append(f"source numbered it S{s:02d}E{e:02d} "
                           f"({num_ep.get('name')!r}) — filed by title")
            return result([_slot(best)], "medium")
        # TMDB doesn't know this title — a second provider might, and
        # an episode of the same NAME in TMDB then settles the slot.
        for src, alt in (alt_pools or {}).items():
            ab, asc, am = _by_title(title, alt or [], show_names)
            if ab is None or not _title_names_it(
                    asc, am, title_ok, title_margin, title,
                    ab.get("name") or ""):
                continue
            tb, tsc, tm = _by_title(ab.get("name") or "", pool, [])
            if tb is not None and tsc >= 0.8:
                cand(tb, f"{src} title {asc:.2f}")
                reasons.append(f"{src} knows the title as {ab.get('name')!r}"
                               f" = TMDB S{tb['season']:02d}E"
                               f"{tb['episode']:02d}")
                agrees = num_ep is None or _slot(num_ep) == _slot(tb)
                return result([_slot(tb)], "high" if agrees and tsc >= title_ok
                              else "medium")
            if _slot(ab) not in by_slot:
                # TMDB doesn't list the episode at all (1989 Zelda: one
                # of 13) — the provider that does supplies the number.
                cand(ab, f"{src} title {asc:.2f}")
                reasons.append(f"TMDB doesn't list {ab.get('name')!r}; "
                               f"{src} has it as S{int(ab['season']):02d}"
                               f"E{int(ab['episode']):02d}")
                return result([_slot(ab)], "medium")
        if best is not None and sc >= SCORE_LOW:
            cand(best, f"title {sc:.2f}")
        if num_ep is not None:
            nsc = score_titles(title, num_ep.get("name") or "")
            cand(num_ep, f"number (title {nsc:.2f})")
            # The number's episode is the title's best match — or ties it
            # ("Santabarbaratown 2, Lethal Weapon 5" scores the same
            # against S06E16 "Santabarbaratown" and S07E01
            # "Santabarbaratown 2"; the file says S07E01).
            if nsc >= SCORE_LOW and (best is None or _slot(best) == _slot(num_ep)
                                     or nsc >= sc - 1e-6):
                reasons.append(f"number, title close ({nsc:.2f})")
                return result([_slot(num_ep)], "high" if nsc >= 0.8
                              else "medium")
            reasons.append(f"title {title!r} doesn't match S{s:02d}E{e:02d}"
                           f" ({num_ep.get('name')!r})")
            return result([], "low")
        reasons.append(f"title {title!r} matches no episode")

    if num_ep is not None and not title:
        cand(num_ep, "number")
        reasons.append("number only (no title in the filename)")
        return result([_slot(num_ep)], "high")

    # The number names a slot TMDB doesn't have: same episode number in
    # exactly one TMDB season (Apothecary S02E25 → S01E25), or the
    # season-less "Show - 12" form.
    if e is not None and num_ep is None:
        same = [ep for ep in pool if int(ep["episode"]) == int(e)
                and int(ep["season"]) > 0]
        if len(same) == 1:
            cand(same[0], "episode number")
            reasons.append(
                (f"source said S{s:02d}E{e:02d}; TMDB has no such episode —"
                 if s is not None else "no season in the name —")
                + f" only S{same[0]['season']:02d} has an E{e:02d}")
            return result([_slot(same[0])], "medium")
        # A running number across the show ("25" = S02E05 when seasons
        # run 20 each) — how playlist downloads number episodes
        # (2026-11-21, a Russian sitcom: "01 - …", "02 - …"). With a
        # season in the name too ("Сезон 2 ｜ Серия 21" — the source
        # counts episodes across the show, not within the season), the
        # two must agree: Серия 21 is S02E01, which IS season 2.
        regular = sorted((ep for ep in pool if int(ep["season"]) > 0),
                         key=lambda ep: (int(ep["season"]),
                                         int(ep["episode"])))
        hit = regular[int(e) - 1] if 1 <= int(e) <= len(regular) else None
        if hit is not None and s is None:
            cand(hit, "running number")
            reasons.append(
                f"no season in the name — running number {int(e)} is "
                f"S{int(hit['season']):02d}E{int(hit['episode']):02d} "
                "counting every season in order")
            return result([_slot(hit)], "medium")
        if hit is not None and int(hit["season"]) == int(s):
            cand(hit, "running number, season agrees")
            reasons.append(
                f"S{s:02d}E{e:02d} isn't on TMDB, but episode {int(e)} "
                f"counted across the show is S{int(hit['season']):02d}E"
                f"{int(hit['episode']):02d} — the season the name gives")
            return result([_slot(hit)], "high")
        for ep in same[:3]:
            cand(ep, "episode number")
        if s is not None:
            reasons.append(f"TMDB has no S{s:02d}E{e:02d}")
    if not reasons:
        reasons.append("no number or title to go on")
    return result([], "low")


_PART_RE = re.compile(
    r"\b(?:pt|part)\.?\s*(\d{1,2}|one|two|three|four|i{1,3}|iv)\b"
    r"|\((\d)\)\s*$", re.I)


def part_number(title: Optional[str]) -> Optional[int]:
    """"Psych: The Musical Pt. 2" / "Part Two" / "Sea Tunt (2)" → 2."""
    m = _PART_RE.search(title or "")
    if not m:
        return None
    v = (m.group(1) or m.group(2)).lower()
    v = _PART_WORDS.get(v, v)
    return int(v) if v.isdigit() else None


def _story(name: Optional[str]) -> str:
    """The title without its part number: "Final Appeal (1)" and
    "Final Appeal (2)" are one story."""
    return _PART_RE.sub("", name or "").strip(" -:,.").lower()


def parts_in_file(duration: Optional[float], target: Tuple[int, int],
                  by_slot: Dict[Tuple[int, int], Dict[str, Any]]
                  ) -> List[Tuple[int, int]]:
    """A file twice (three times…) an episode's length whose episode is
    one part of a story TMDB lists in parts: the parts that follow it
    are in the file too (The Outer Limits' 93-min "Final Appeal" =
    TMDB S06E21 "(1)" + S06E22 "(2)", 2026-10-04). Returns the extra
    slots, or [] when the length or the titles don't say so."""
    ep = by_slot.get(tuple(target)) or {}
    rt = ep.get("runtime")
    if not duration or not rt or part_number(ep.get("name")) is None:
        return []
    n = round(float(duration) / (float(rt) * 60))
    if n < 2 or float(duration) < 1.7 * float(rt) * 60:
        return []
    story, (s, e) = _story(ep.get("name")), target
    more = []
    for k in range(1, n):
        nxt = by_slot.get((s, e + k)) or {}
        if not story or _story(nxt.get("name")) != story \
                or part_number(nxt.get("name")) is None:
            return []
        more.append((s, e + k))
    return more


def runtime_note(duration: Optional[float], runtime_min: Optional[float],
                 n_targets: int = 1) -> Optional[str]:
    """A warning when the file's length doesn't fit the episode(s)."""
    if not duration or not runtime_min:
        return None
    expect = float(runtime_min) * 60 * max(1, n_targets)
    r = float(duration) / expect
    if r < 0.75:
        return f"only {duration / 60:.0f} of ~{expect / 60:.0f} min — cut?"
    if r > 1.7 and n_targets == 1:
        return (f"{duration / 60:.0f} min vs ~{expect / 60:.0f} — "
                "two episodes in one file?")
    return None
