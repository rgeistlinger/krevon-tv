"""Nightly subtitle repair: every subtitle belongs to the file whose
dialogue it is.

On 2026-10-01 this was done by hand twice: 84 sidecars across I Love
Lucy, the Jetsons, Miami Vice, Married with Children and others were
another episode's (fetched by a number that later proved wrong, or
before the file had a transcript to check against). The health pass
found them; nothing fixed them. Now, after the nightly health pass:

  * a sidecar sharing < 30% of its 3-word phrases with its file's
    dialogue is a suspect;
  * if another file of the same show owns it (>= 40%), it moves there
    — unless that file already has its own right subtitle, then it's a
    spare copy and goes to .Trash;
  * if nobody owns it and it shares < 10% (right-episode fan
    translations share 11-30% and stay), it goes to .Trash;
  * every file left without a subtitle is handed back to the subtitle
    fetcher (OpenSubtitles first, then the transcript fallback).

Subtitles Krevon wrote from a transcript are never suspects (they are
that dialogue). Moves go through temporary names so swaps can't
collide. Every action is logged to runtime/subtitle_repair_<date>.json.
"""
from __future__ import annotations

import datetime
import glob
import json
import logging
import os
import re
from collections import defaultdict
from typing import Any, Dict, List, Optional, Set, Tuple

_log = logging.getLogger("Krevon.subtitle_repair")

OWN_MIN = 0.30       # below this, the sidecar is a suspect
OWNER_MIN = 0.40     # another file this close owns it
NOBODY_TRASH = 0.10  # an unowned sidecar this far off is junk
_SUB_RE = r"(\.(en|eng))?(\.(forced|sdh|cc))?\.srt"


def _tri(text: str) -> Set[str]:
    w = re.findall(r"[a-z']+", text.lower())
    return {" ".join(w[i:i + 3]) for i in range(len(w) - 2)}


def _srt_text(path: str) -> str:
    with open(path, errors="ignore") as fh:
        return re.sub(r"\d+\s*\n\d\d:\d\d:\d\d[,.]\d+ --> .*\n", " ",
                      fh.read())


def _dialogue(json_path: str) -> Optional[str]:
    try:
        with open(json_path) as fh:
            d = json.load(fh)
    except (OSError, ValueError):
        return None
    segs = d.get("segments", []) if isinstance(d, dict) else d
    return " ".join(x.get("text", "") for x in segs)


def _sidecars(video: str) -> List[str]:
    base = os.path.splitext(video)[0]
    return [x for x in glob.glob(glob.escape(base) + "*.srt")
            if re.fullmatch(_SUB_RE, x[len(base):], re.IGNORECASE)]


def _sub_lang(video: str, sub: str) -> str:
    """'Show S01E01.eng.forced.srt' → 'en'; a bare .srt counts as 'en'."""
    from krevon.subtitle_fetch import lang2
    m = re.match(r"\.([a-z]{2,3})(?:\.|$)",
                 sub[len(os.path.splitext(video)[0]):], re.IGNORECASE)
    return lang2(m.group(1)) if m and m.group(1).lower() not in (
        "srt", "sdh", "cc") else "en"


def plan(conn) -> Dict[str, Any]:
    """What would change: {"moves": [(sub, dest)], "trash": [sub],
    "videos": set(videos touched)}."""
    try:
        generated = {r[0] for r in conn.execute(
            "SELECT path FROM transcript_subtitles")}
    except Exception:  # noqa: BLE001
        generated = set()
    from krevon.subtitle_fetch import lang2
    rows = conn.execute(
        "SELECT t.path, t.json_path, le.derived_tag, t.language "
        "FROM transcripts_index t "
        "JOIN library_entries le ON le.realpath = t.path WHERE t.status = "
        "'ok' AND le.category IN ('shows', 'movies')").fetchall()
    by_tag: Dict[str, List[Tuple[str, str, str]]] = defaultdict(list)
    suspects: List[Dict[str, Any]] = []
    for video, jp, tag, tlang in rows:
        tlang = lang2(tlang) if tlang else ""
        by_tag[tag].append((video, jp, tlang))
        subs = _sidecars(video)
        if video in generated:
            # Krevon's own transcript subtitle is that dialogue; a real
            # one put in its place since is judged like any other.
            from krevon.transcript_subs import owns
            subs = [x for x in subs if not owns(conn, video, x)]
        if not subs:
            continue
        dlg = _dialogue(jp)
        if not dlg:
            continue
        T = _tri(dlg)
        for sub in subs:
            # Only a subtitle in the transcript's language can be judged
            # by it: a French film's correct .en.srt shares ~0% with its
            # French transcript (review 2026-10-01).
            if tlang and _sub_lang(video, sub) != tlang:
                continue
            try:
                S = _tri(_srt_text(sub))
            except OSError:
                continue
            if len(S) < 200 or len(T) < 200:
                continue
            own = len(S & T) / len(S)
            if own < OWN_MIN:
                suspects.append({"tag": tag, "video": video, "sub": sub,
                                 "S": S, "own": own, "lang": tlang})
    # Owners: only the shows that have suspects are read again.
    for tag in {s["tag"] for s in suspects}:
        mine = [s for s in suspects if s["tag"] == tag]
        for video, jp, olang in by_tag[tag]:
            dlg = _dialogue(jp)
            if not dlg:
                continue
            T = _tri(dlg)
            for s in mine:
                if video == s["video"] or (olang and s["lang"]
                                           and olang != s["lang"]):
                    continue
                r = len(s["S"] & T) / len(s["S"])
                if r >= OWNER_MIN and r > s.get("owner_score", 0):
                    s["owner"], s["owner_score"] = video, r
    bad_videos = {s["video"] for s in suspects}
    moves, trash = [], []
    for s in suspects:
        owner = s.get("owner")
        if owner:
            if owner in bad_videos or not _sidecars(owner) or \
                    owner in generated:
                suffix = s["sub"][len(os.path.splitext(s["video"])[0]):]
                moves.append((s["sub"], os.path.splitext(owner)[0] + suffix,
                              owner))
            else:
                trash.append(s["sub"])
        elif s["own"] < NOBODY_TRASH:
            trash.append(s["sub"])
    # A move into a slot something else still holds after the plan's own
    # sidecars have left is skipped (never overwrite) — except a
    # subtitle Krevon wrote from a transcript, which a real one replaces.
    leaving = {m[0] for m in moves} | set(trash)
    moves = [m for m in moves
             if not (os.path.exists(m[1]) and m[1] not in leaving
                     and m[2] not in generated)]
    return {"moves": moves, "trash": trash, "generated": generated,
            "videos": bad_videos | {s.get("owner") for s in suspects
                                    if s.get("owner")}}


def _apply(conn, p: Dict[str, Any], log: Dict[str, Any], lr) -> None:
    """Moves go through temporary names so swaps can't collide. Nothing
    is ever overwritten: a move lands on top of a subtitle only when
    that one is Krevon's own transcript-written copy; anything else
    found there (a subtitle fetched since the plan) keeps its place and
    the moving one goes back. If anything fails part way, every staged
    subtitle returns to its own name — no episode is left bare (review 2026-10-01)."""
    from krevon.safe_place import move_no_clobber
    staged: List[Tuple[str, str, str, str]] = []
    try:
        for i, (src, dest, owner) in enumerate(p["moves"]):
            tmp = f"{src}.subrepair-{i}"
            if not move_no_clobber(src, tmp):
                continue
            staged.append((tmp, src, dest, owner))
        for sub in p["trash"]:
            dest = lr.trash_path(sub)
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            os.rename(sub, dest)
            log["trashed"].append([sub, dest])
        while staged:
            tmp, src, dest, owner = staged[0]
            # Still Krevon's own transcript-written copy right now (not
            # just when the plan ran)? Only then may it be replaced.
            if os.path.exists(dest) and _still_generated(conn, owner, dest):
                gone = lr.trash_path(dest)
                os.makedirs(os.path.dirname(gone), exist_ok=True)
                os.rename(dest, gone)
                log["trashed"].append([dest, gone])
                conn.execute("DELETE FROM transcript_subtitles WHERE "
                             "path = ?", (owner,))
            if move_no_clobber(tmp, dest):
                log["moves"].append([src, dest])
            else:
                move_no_clobber(tmp, src)
                log.setdefault("skipped", []).append(
                    [src, dest, "a subtitle arrived there since the plan"])
            staged.pop(0)
    except Exception:
        for tmp, src, _dest, _owner in staged:
            try:
                if not move_no_clobber(tmp, src):
                    _log.warning("subtitle repair: %s could not go back "
                                 "(left as %s)", src, tmp)
            except OSError as e:
                _log.warning("subtitle repair: restoring %s failed: %s",
                             src, e)
        raise


def _still_generated(conn, video: str, sub: str) -> bool:
    from krevon.transcript_subs import owns
    return owns(conn, video, sub)


def run(conn=None, apply: bool = True) -> Dict[str, Any]:
    from krevon import library_retire as lr
    own = conn is None
    if own:
        from krevon.db_util import connect_db
        from krevon.library_io import LibraryIO
        conn = connect_db(LibraryIO().db_path)
    try:
        p = plan(conn)
        out = {"moved": len(p["moves"]), "trashed": len(p["trash"])}
        if not apply or not (p["moves"] or p["trash"]):
            return {**out, "applied": False}
        log: Dict[str, Any] = {"at": datetime.datetime.now().isoformat(
            timespec="seconds"), "moves": [], "trashed": []}
        _apply(conn, p, log, lr)
        conn.commit()
        bare = sorted(v for v in p["videos"] if v and not _sidecars(v))
        from krevon import subtitle_fetch_agent
        subtitle_fetch_agent.request_retry(bare)
        log["refetch"] = bare
        path = f"runtime/subtitle_repair_{datetime.date.today()}.json"
        with open(path, "w", newline="\n") as fh:
            json.dump(log, fh, indent=1)
        os.chmod(path, 0o644)
        _log.info("subtitle repair: %d moved, %d trashed, %d to refetch",
                  len(log["moves"]), len(log["trashed"]), len(bare))
        return {**out, "applied": True, "refetch": len(bare)}
    finally:
        if own:
            conn.close()
