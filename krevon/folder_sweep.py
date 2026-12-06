"""Nightly folder sweep: media/ holds media and nothing else.

On 2026-10-01 a by-hand sweep moved 200 leftovers to .Trash: 189
.DS_Store files (Finder writes one into every folder browsed from a
Mac, so they keep coming back), torrent-site adverts ("Torrent
downloaded from Demonoid.com.txt", "KONTRAST.TOP.txt"), a torrent's
padding folder, a half-finished download (".temp.mp4" next to the
finished video) and 606 retired commercials that had sat in
.commercial_quarantine since June. This runs the same rules nightly,
after the health pass:

  * junk: .DS_Store, ._* (AppleDouble), Thumbs.db, desktop.ini;
  * torrent adverts: small .txt files that are only a site's plug;
  * torrent padding folders (.____padding_file*);
  * leftovers of interrupted work, once a day old — partial downloads
    (.part/.crdownload/.tmp), a '.temp' copy beside its finished file;
    a subtitle set aside by a recheck or repair that never came back is
    put back under its own name (never over another). "A day old" is the
    newer of mtime and ctime — rename() keeps mtime. A crashed renumber's
    temp-named video is never touched (it can be the only copy);
  * retired commercials 30 days after they were quarantined.

Everything goes to media/.Trash (same relative path), never deleted —
the admin empties the trash. Never touched: .Trash, Synology's @eaDir /
#recycle / #snapshot, media/incoming (uploads in progress) and the
transcode quarantine (it has its own 30-day sweep). Each run is
logged to runtime/folder_sweep_<date>.json.
"""
from __future__ import annotations

import datetime
import json
import logging
import os
import re
import time
from typing import Any, Dict, List

_log = logging.getLogger("Krevon.folder_sweep")

SKIP_DIRS = {".Trash", "@eaDir", "#recycle", "#snapshot", "incoming",
             ".transcode_quarantine"}
JUNK_NAMES = {".DS_Store", "Thumbs.db", "desktop.ini", ".localized"}
AD_MARKERS = ("torrent downloaded from", "kontrast", "1337x.to",
              "rarbg", "yts.mx", "eztv")
TEMP_RE = re.compile(r"(\.part|\.crdownload|\.tmp)$|\.subfix-\d+$",
                     re.IGNORECASE)
# A subtitle a crashed subtitle repair left staged ("X.en.srt.subrepair-3")
# goes back to its own name. A crashed renumber's ".renumber-PID-N.mkv"
# can be the ONLY copy of an episode — never swept; Health lists it for
# a person (review 2026-10-01).
SUBREPAIR_RE = re.compile(r"^(.*\.srt)\.subrepair-\d+$", re.IGNORECASE)
DAY = 86400
COMMERCIAL_DAYS = 30


def _is_ad(path: str) -> bool:
    try:
        if os.path.getsize(path) > 8192:
            return False
        with open(path, errors="ignore") as fh:
            head = fh.read(400).lower()
    except OSError:
        return False
    return any(m in head for m in AD_MARKERS)


def plan(root: str, now: float = None) -> Dict[str, List[str]]:
    now = now or time.time()
    out: Dict[str, List[str]] = {"junk": [], "ads": [], "padding": [],
                                 "leftovers": [], "restore": [],
                                 "commercials": []}
    for dp, dns, fns in os.walk(root):
        keep = []
        for d in dns:
            p = os.path.join(dp, d)
            if d in SKIP_DIRS:
                continue
            if d.startswith(".____padding_file"):
                out["padding"].append(p)
                continue
            if d == ".commercial_quarantine":
                for sub in sorted(os.listdir(p)):
                    sp = os.path.join(p, sub)
                    try:
                        day = datetime.datetime.strptime(sub, "%Y-%m-%d")
                    except ValueError:
                        continue
                    if now - day.timestamp() > COMMERCIAL_DAYS * DAY \
                            and os.path.isdir(sp):
                        out["commercials"].append(sp)
                continue
            keep.append(d)
        dns[:] = keep
        names = set(fns)
        for f in fns:
            p = os.path.join(dp, f)
            if f in JUNK_NAMES or f.startswith("._"):
                out["junk"].append(p)
                continue
            if f.lower().endswith(".txt") and _is_ad(p):
                out["ads"].append(p)
                continue
            try:
                # rename() keeps mtime: a file moved aside a second ago by
                # a job still running looks a day old by mtime alone.
                st = os.stat(p)
                old = now - max(st.st_mtime, st.st_ctime) > DAY
            except OSError:
                continue
            if not old:
                continue
            if f.endswith(".transcript") and f[:-len(".transcript")].endswith(".srt"):
                # A transcript subtitle set aside for an OpenSubtitles
                # recheck that never finished: back in place if empty.
                (out["leftovers"] if f[:-11] in names
                 else out["restore"]).append(p)
                continue
            m = SUBREPAIR_RE.match(f)
            if m:
                out["restore"].append(p)
                continue
            stem, ext = os.path.splitext(f)
            if stem.endswith(".temp") and stem[:-5] + ext in names:
                out["leftovers"].append(p)
                continue
            if TEMP_RE.search(f):
                out["leftovers"].append(p)
    return out


def run(root: str = None, apply: bool = True,
        now: float = None) -> Dict[str, Any]:
    """Sweep `root`, or every folder that keeps its own .Trash: the
    media folder, and on the Mac and Windows server apps each library
    folder outside it (2026-12-01: this walked a cwd-relative "media",
    which on the apps is a folder that does not exist, so it swept
    nothing)."""
    if root is None:
        from krevon.media_path import trash_folders
        roots = trash_folders()
    else:
        roots = [os.path.realpath(root)]
    counts: Dict[str, int] = {}
    moved: list = []
    for one in roots:
        c, m = _sweep(one, apply, now)
        for k, v in c.items():
            counts[k] = counts.get(k, 0) + v
        moved += m
    if not apply or not counts:
        return {**counts, "applied": False}
    path = os.path.join("runtime", f"folder_sweep_{datetime.date.today()}.json")
    try:
        with open(path, "w", newline="\n") as fh:
            json.dump(moved, fh, indent=1)
        os.chmod(path, 0o644)
    except OSError:
        pass
    _log.info("folder sweep: %s", counts)
    return {**counts, "applied": True}


def _sweep(root: str, apply: bool, now: float = None):
    """(counts, moved) for one folder; moves only when `apply`."""
    trash = os.path.join(root, ".Trash")
    p = plan(root, now)
    counts = {k: len(v) for k, v in p.items() if v}
    if not apply or not counts:
        return counts, []
    moved = []
    for kind, paths in p.items():
        for src in paths:
            try:
                if kind == "restore":
                    # A subtitle that arrived since plan() wins; the
                    # stale copy then counts as a leftover next night.
                    from krevon.safe_place import move_no_clobber
                    m = SUBREPAIR_RE.match(os.path.basename(src))
                    back = (os.path.join(os.path.dirname(src), m.group(1))
                            if m else src[:-len(".transcript")])
                    if move_no_clobber(src, back):
                        moved.append([src, back])
                    continue
                dest = os.path.join(trash, os.path.relpath(src, root))
                base, n = dest, 2
                while os.path.exists(dest):
                    dest = f"{base} ({n})"
                    n += 1
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                os.rename(src, dest)
                moved.append([src, dest])
            except OSError as e:
                _log.info("folder sweep: %s: %s", src, e)
    return counts, moved
