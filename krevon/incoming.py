"""The incoming queue: uploads land in media/incoming, get identified,
and wait for filing (docs/Krevon-Library-Import-Kickoff.md).

2026-09-30: the incoming folder should not need someone watching
it. This module keeps `incoming_items` in step with the folder and
works out, for every settled file, what it is and what should happen to
it — using what was done by hand that day: title/number matching
(incoming_identify), a copy check against the library by soundtrack
(audio_match), a better-copy verdict (media_quality) and a decode check
(media_decode). M-IN-1 is read-only: nothing here moves a file.

Statuses: settling → new → proposed | needs_review | damaged | error.
`proposed` means the rules would file it without asking; everything
else waits for the operator on the Incoming page.
"""
from __future__ import annotations

import collections
import json
import logging
import os
import re
import sqlite3
import time
from typing import Any, Dict, List, Optional, Tuple

from krevon import incoming_identify as ii

_log = logging.getLogger("Krevon.incoming")

DEFAULTS: Dict[str, Any] = {
    "enabled": True,
    "root": None,           # <media folder>/incoming (config())
    "interval_seconds": 300,
    "startup_delay_seconds": 120,
    "tick_budget_seconds": 600,
    "auto_file": True,
    "auto_file_title_over_number": True,
    "title_threshold": ii.TITLE_OK,
    "title_margin": ii.TITLE_MARGIN,
    "audio_candidates": 40,
}
_VIDEO_EXTS = {".mp4", ".m4v", ".mkv", ".mov", ".avi", ".webm", ".wmv",
               ".flv", ".mpg", ".mpeg", ".ts"}
_SKIP_DIRS = {"@eaDir", "#recycle", ".Trash", "__MACOSX"}
_OPEN = ("settling", "new", "proposed", "needs_review", "damaged", "error")
ERROR_RETRY_SECONDS = 3600


def _server_app() -> bool:
    try:
        from krevon import install_kind
        return install_kind.is_server_app()
    except Exception:  # noqa: BLE001
        return False


def set_folder(path: str) -> str:
    """Choose (or, with "", clear) the folder uploads are filed from.
    It must exist on this computer and be no library folder: filing
    moves files out of it into the library. Returns the folder saved."""
    path = (path or "").strip()
    if path:
        path = os.path.abspath(os.path.expanduser(path))
        if not os.path.isdir(path):
            raise ValueError("That folder doesn't exist on the server's computer.")
        from krevon.media_path import _root_pairs, _under
        for _base, root, real in _root_pairs():
            for r in (root, real):
                if _under(path, r) is not None or _under(r, path) is not None:
                    raise ValueError("Choose a folder outside your library "
                                     "folders: uploads are moved into them.")
    from krevon.station_io import StationIO

    def _apply(mc):
        block = mc.get("incoming")
        block = dict(block) if isinstance(block, dict) else {}
        if path:
            block["root"] = path
            block["enabled"] = True
        else:
            block.pop("root", None)
            if _server_app():
                block.pop("enabled", None)
        mc["incoming"] = block
    StationIO().update_main_config(_apply)
    return path


def config() -> Dict[str, Any]:
    cfg = dict(DEFAULTS)
    try:
        from krevon.station_io import StationIO
        mc = StationIO().load_main_config() or {}
        block = mc.get("incoming") if isinstance(mc, dict) else None
        if isinstance(block, dict):
            cfg.update(block)
        lib = mc.get("library") if isinstance(mc, dict) else None
        if isinstance(lib, dict) and "settle_seconds" in lib:
            cfg.setdefault("settle_seconds", lib["settle_seconds"])
    except Exception:  # noqa: BLE001
        pass
    from krevon.library_scanner import SETTLE_SECONDS_DEFAULT
    cfg.setdefault("settle_seconds", SETTLE_SECONDS_DEFAULT)
    if not cfg.get("root"):
        from krevon import install_kind
        if install_kind.is_server_app():
            # The Mac and Windows server apps file uploads only from a
            # folder chosen for it (incoming.root): their media can be any
            # folder, and one that happens to hold an "incoming" folder may
            # be another server's (2026-11-30, a test server on the
            # household's Synology share).
            cfg["enabled"] = False
            cfg["root"] = ""
        else:
            # /app/media/incoming in the Docker image.
            from krevon.media_path import media_dir
            cfg["root"] = os.path.join(media_dir(), "incoming")
    return cfg


_DDL = (
    "CREATE TABLE IF NOT EXISTS incoming_items ("
    "  id INTEGER PRIMARY KEY,"
    "  realpath TEXT UNIQUE NOT NULL,"
    "  relpath TEXT,"
    "  size INTEGER, mtime REAL,"
    "  status TEXT NOT NULL,"
    "  show_tag TEXT, tmdb_show_id INTEGER,"
    "  action TEXT,"
    "  target_season INTEGER, target_episode INTEGER,"
    "  target_episodes_json TEXT,"
    "  target_title TEXT,"
    "  target_realpath TEXT,"
    "  replaces_realpath TEXT,"
    "  confidence TEXT,"
    "  summary TEXT,"
    "  signals_json TEXT,"
    "  decided_by TEXT, decided_at REAL, filed_at REAL,"
    "  undo_json TEXT,"
    "  error TEXT,"
    "  created_at REAL, updated_at REAL)")


# The operator's word on which show a folder is (Incoming page → "Set
# show"). 2026-10-01: 'twilight zone classic series' matched
# nothing, and the operator had no way to say which show it was.
_DDL_SHOWS = (
    "CREATE TABLE IF NOT EXISTS incoming_show_overrides ("
    "  folder TEXT PRIMARY KEY,"
    "  tmdb_show_id INTEGER NOT NULL,"
    "  title TEXT, first_air_date TEXT,"
    "  set_by TEXT, set_at REAL)")


def ensure_table(conn) -> None:
    conn.execute(_DDL)
    conn.execute(_DDL_SHOWS)


def folder_of(relpath: str) -> str:
    """The folder an upload sits in under media/incoming (its show
    folder); a file at the top level is its own 'folder'. Nested
    downloader layouts ("output/peacock/law and order svu/episodes/…")
    key on the show's own folder, so Set show never claims a whole
    downloader tree."""
    return ii.show_folder(relpath) or relpath


def _reopen_folder(conn, folder: str) -> int:
    """Send the folder's undecided items back to be identified again."""
    n = 0
    for (iid,) in conn.execute(
            "SELECT id FROM incoming_items WHERE (relpath = ? OR "
            "substr(relpath, 1, ?) = ?) AND status IN (%s)"
            % ",".join("?" * len(_OPEN)),
            (folder, len(folder) + 1, folder + "/", *_OPEN)).fetchall():
        _reset(conn, iid, "new")
        n += 1
    return n


def set_folder_show(folder: str, tmdb_show_id: int, title: str,
                    first_air_date: Optional[str], user: str) -> int:
    """Every file in `folder` is this show from now on — a library show
    (matched by its TMDB id) or a new one, which counts as confirmed.
    Returns how many waiting files will be identified again."""
    conn = _conn()
    try:
        conn.execute(
            "INSERT OR REPLACE INTO incoming_show_overrides VALUES "
            "(?, ?, ?, ?, ?, ?)",
            (folder, int(tmdb_show_id), title, first_air_date, user,
             time.time()))
        n = _reopen_folder(conn, folder)
        conn.commit()
        return n
    finally:
        conn.close()


def clear_folder_show(folder: str) -> int:
    conn = _conn()
    try:
        conn.execute("DELETE FROM incoming_show_overrides WHERE folder = ?",
                     (folder,))
        n = _reopen_folder(conn, folder)
        conn.commit()
        return n
    finally:
        conn.close()


def search_shows(q: str) -> Dict[str, Any]:
    """Shows to pick from: library shows whose name contains the words,
    then TMDB's matches (title, year, a line of overview) — every
    'The Twilight Zone' (1959, 1985, 2002, 2019) listed, not one guess."""
    q = (q or "").strip()
    out: Dict[str, Any] = {"library": [], "tmdb": []}
    if len(q) < 2:
        return out
    conn = _conn()
    try:
        words = [w for w in re.findall(r"[a-z0-9']+", q.lower()) if w]
        seen = set()
        for tag, title, sid, n in conn.execute(
                "SELECT derived_tag, MAX(show_title), MAX(tmdb_show_id), "
                "COUNT(*) FROM library_entries WHERE category = 'shows' "
                "AND derived_tag IS NOT NULL GROUP BY derived_tag"):
            hay = f"{tag} {title or ''}".lower().replace("_", " ")
            if all(w in hay for w in words) and tag not in seen:
                seen.add(tag)
                out["library"].append({"tag": tag, "title": title or tag,
                                       "tmdb_show_id": sid, "files": n})
    finally:
        conn.close()
    try:
        from krevon.metadata.tmdb_client import (
            make_tmdb_client_from_server_conf)
        from krevon.station_manager import StationManager
        tmdb = make_tmdb_client_from_server_conf(
            StationManager().server_conf or {})
        for m in tmdb.search_shows(q, limit=10):
            out["tmdb"].append({
                "tmdb_show_id": m.tmdb_id, "title": m.name,
                "year": (m.first_air_date or "")[:4],
                "first_air_date": m.first_air_date,
                "overview": (m.overview or "")[:180],
                "in_library": any(x["tmdb_show_id"] == m.tmdb_id
                                  for x in out["library"])})
    except Exception as e:  # noqa: BLE001
        out["error"] = f"TMDB search failed: {e}"
    return out


def _conn():
    from krevon.db_util import connect_db
    from krevon.library_io import LibraryIO
    conn = connect_db(LibraryIO().db_path)
    conn.row_factory = sqlite3.Row
    ensure_table(conn)
    return conn


# ---------------------------------------------------------------------
# Folder ↔ table
# ---------------------------------------------------------------------

_YTDLP_TEMP = re.compile(r"\.temp\.[^.]+$", re.I)
_YTDLP_FORMAT = re.compile(r"(?:\.f\d{2,4})?\.[^.]+$", re.I)
_YTDLP_PIECE = re.compile(r"\.f\d{2,4}\.[^.]+$", re.I)


def ytdlp_unfinished(name: str, siblings) -> bool:
    """A yt-dlp download still in progress: its merge file (….temp.webm)
    or a piece (….f616.mp4) while the download's .part / .ytdl files are
    still beside it (2026-11-21: a playlist landing straight in
    incoming). A video-only piece left after a FAILED merge has no .part
    beside it — it's listed, and the no-sound check catches it."""
    if _YTDLP_TEMP.search(name):
        return True
    key = _YTDLP_FORMAT.sub("", name) + "."
    piece = _YTDLP_PIECE.search(name) is not None
    return any(s != name and s.startswith(key)
               and (s.endswith((".part", ".ytdl")) or ".part-Frag" in s
                    # A piece while yt-dlp merges the halves: the sound
                    # half was filed as the episode before the merge took
                    # it (2026-11-22, The Kitchen S04E02/S06E16).
                    or (piece and _YTDLP_TEMP.search(s) is not None))
               for s in siblings)


def _walk(root: str):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames
                       if d not in _SKIP_DIRS and not d.startswith(".")]
        for f in filenames:
            if f.startswith(".") or \
                    os.path.splitext(f)[1].lower() not in _VIDEO_EXTS:
                continue
            if ytdlp_unfinished(f, filenames):
                continue
            yield os.path.join(dirpath, f)


def sync(conn, cfg: Optional[Dict[str, Any]] = None) -> Dict[str, int]:
    """Bring incoming_items in line with the folder. New or changed
    files start over; files still being written stay `settling`."""
    from krevon.library_scanner import still_being_written
    cfg = cfg or config()
    root = cfg["root"]
    counts = collections.Counter()
    if not os.path.isdir(root):
        return dict(counts)
    now = time.time()
    rows = {r["realpath"]: r for r in conn.execute(
        "SELECT id, realpath, size, mtime, status FROM incoming_items")}
    seen = set()
    for path in _walk(root):
        seen.add(path)
        try:
            st = os.stat(path)
        except OSError:
            continue
        settling = still_being_written(path, float(cfg["settle_seconds"]),
                                       now=now)
        r = rows.get(path)
        rel = os.path.relpath(path, root).replace(os.sep, "/")
        if r is None:
            conn.execute(
                "INSERT INTO incoming_items (realpath, relpath, size, mtime,"
                " status, created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
                (path, rel, st.st_size, st.st_mtime,
                 "settling" if settling else "new", now, now))
            counts["added"] += 1
        elif r["status"] in _OPEN and (r["size"] != st.st_size
                                       or abs((r["mtime"] or 0)
                                              - st.st_mtime) > 1e-3):
            _reset(conn, r["id"], "settling" if settling else "new",
                   size=st.st_size, mtime=st.st_mtime)
            counts["changed"] += 1
        elif r["status"] == "settling" and not settling:
            _reset(conn, r["id"], "new")
            counts["settled"] += 1
        elif r["status"] in ("skipped", "filed") and (
                r["size"] != st.st_size
                or abs((r["mtime"] or 0) - st.st_mtime) > 1e-3):
            # A NEW file at a closed item's name: the copy discarded or
            # filed earlier left that name free and a fresh download
            # took it (2026-11-21, The Kitchen E3: the damaged
            # copy discarded, the re-download sat unseen). Starts over.
            _reset(conn, r["id"], "settling" if settling else "new",
                   size=st.st_size, mtime=st.st_mtime, decided_by=None,
                   decided_at=None, filed_at=None, undo_json=None)
            counts["reopened"] += 1
    for path, r in rows.items():
        if path not in seen and r["status"] in _OPEN:
            conn.execute("DELETE FROM incoming_items WHERE id = ?", (r["id"],))
            counts["gone"] += 1
    conn.commit()
    tidied = tidy_empty_folders(root, now=now)
    if tidied:
        counts["folders_tidied"] = tidied
    return dict(counts)


EMPTY_FOLDER_DAYS = 1.0


def tidy_empty_folders(root: str, now: Optional[float] = None,
                       days: float = EMPTY_FOLDER_DAYS) -> int:
    """Remove folders under `root` that are empty (Synology's @eaDir
    doesn't count) and haven't been touched for `days`. A folder an
    upload is still writing into is touched by every new file, so it is
    never old enough. `root` itself always stays."""
    import shutil
    now = now if now is not None else time.time()
    # Ages as they were before we started: removing an empty child
    # touches its parent, which must not make the parent look in use.
    ages = {}
    for dirpath, _d, _f in os.walk(root):
        try:
            ages[dirpath] = now - os.stat(dirpath).st_mtime
        except OSError:
            pass
    n = 0
    for dirpath, dirnames, filenames in os.walk(root, topdown=False):
        if os.path.normpath(dirpath) == os.path.normpath(root):
            continue
        name = os.path.basename(dirpath)
        if name in _SKIP_DIRS or name.startswith("."):
            continue
        try:
            entries = [e for e in os.listdir(dirpath) if e != "@eaDir"]
            if entries:
                continue
            if ages.get(dirpath, 0) < days * 86400:
                continue
            ea = os.path.join(dirpath, "@eaDir")
            if os.path.isdir(ea):
                shutil.rmtree(ea, ignore_errors=True)
            os.rmdir(dirpath)
            n += 1
        except OSError:
            continue
    return n


def _reset(conn, item_id: int, status: str, **extra) -> None:
    cols = {"status": status, "show_tag": None, "tmdb_show_id": None,
            "action": None, "target_season": None, "target_episode": None,
            "target_episodes_json": None, "target_title": None,
            "target_realpath": None, "replaces_realpath": None,
            "confidence": None, "summary": None, "signals_json": None,
            "error": None, "updated_at": time.time()}
    cols.update(extra)
    conn.execute(
        "UPDATE incoming_items SET " + ", ".join(f"{k} = ?" for k in cols)
        + " WHERE id = ?", (*cols.values(), item_id))


# ---------------------------------------------------------------------
# Library context (one per tick — shows, pools, per-show rows)
# ---------------------------------------------------------------------

class _Context:
    def __init__(self, conn, cfg):
        self.conn = conn
        self.cfg = cfg
        self._pools: Dict[int, List[Dict[str, Any]]] = {}
        self._alt: Dict[Tuple[str, str], Any] = {}
        self._rows: Dict[str, List[Dict[str, Any]]] = {}
        self._tmdb = None
        self._tmdb_found: Dict[str, Any] = {}
        by_tag: Dict[str, Dict[str, Any]] = {}
        ids: Dict[str, collections.Counter] = collections.defaultdict(
            collections.Counter)
        for r in conn.execute(
                "SELECT derived_tag, show_title, tmdb_show_id FROM "
                "library_entries WHERE category = 'shows' AND derived_tag "
                "IS NOT NULL"):
            d = by_tag.setdefault(r["derived_tag"], {
                "tag": r["derived_tag"], "title": None, "tmdb_show_id": None})
            if r["show_title"] and not d["title"]:
                d["title"] = r["show_title"]
            if r["tmdb_show_id"]:
                ids[r["derived_tag"]][r["tmdb_show_id"]] += 1
        for tag, c in ids.items():
            by_tag[tag]["tmdb_show_id"] = c.most_common(1)[0][0]
        self.shows = list(by_tag.values())
        self.overrides = {r["folder"]: dict(r) for r in conn.execute(
            "SELECT * FROM incoming_show_overrides")}
        try:
            from krevon.episode_title_match import get_filename_mode_tags
            self.locked = set(get_filename_mode_tags())
        except Exception:  # noqa: BLE001
            self.locked = set()

    def pool(self, tmdb_show_id: int) -> List[Dict[str, Any]]:
        if tmdb_show_id not in self._pools:
            from krevon.episode_title_match import fetch_episode_pool
            self._pools[tmdb_show_id] = fetch_episode_pool(tmdb_show_id)
        return self._pools[tmdb_show_id]

    def alt_pools(self, title: str) -> Dict[str, Any]:
        from krevon.episode_title_match import (
            fetch_tvdb_pool, fetch_tvmaze_pool)
        out = {}
        for name, fn in (("TVmaze", fetch_tvmaze_pool),
                         ("TVDB", fetch_tvdb_pool)):
            key = (name, title)
            if key not in self._alt:
                self._alt[key] = fn(title)
            if self._alt[key]:
                out[name] = self._alt[key]
        return out

    def rows(self, tag: str) -> List[Dict[str, Any]]:
        """The show's library files with the TMDB slot each stands for
        (its pin when pinned, else its own numbers)."""
        if tag not in self._rows:
            out = []
            for r in self.conn.execute(
                    "SELECT l.realpath, l.season_number, l.episode_number, "
                    "       l.episode_title, l.duration, "
                    "       p.tmdb_season, p.tmdb_episode "
                    "  FROM library_entries l LEFT JOIN episode_pins p "
                    "    ON p.path = l.realpath "
                    " WHERE l.derived_tag = ? AND l.category = 'shows'",
                    (tag,)):
                d = dict(r)
                d["slot"] = ((d["tmdb_season"], d["tmdb_episode"])
                             if d["tmdb_season"] is not None
                             else (d["season_number"], d["episode_number"]))
                out.append(d)
            self._rows[tag] = out
        return self._rows[tag]

    def find_new_show(self, names: List[str]) -> Optional[Dict[str, Any]]:
        """A TMDB show whose name matches the folder/file name exactly
        enough to trust (same bar as a library show). A name that leads
        to a show the library already has wins over an earlier one that
        doesn't: "Кухня/missing/…Кухня…" is The Kitchen, not TMDB's
        "Missing" (2026-11-23, a re-download folder)."""
        found = [m for m in (self._find_one(n) for n in names) if m]
        have = {x.get("tmdb_show_id") for x in self.shows}
        return next((m for m in found if m["tmdb_show_id"] in have),
                    found[0] if found else None)

    def _find_one(self, n: str) -> Optional[Dict[str, Any]]:
        if self._tmdb is None:
            from krevon.metadata.tmdb_client import (
                make_tmdb_client_from_server_conf)
            from krevon.station_manager import StationManager
            self._tmdb = make_tmdb_client_from_server_conf(
                StationManager().server_conf or {})
        if n not in self._tmdb_found:
            m = self._tmdb.find_show(n)
            ok = m and max(ii._show_score(n, m.name),
                           ii._show_score(n, m.original_name or "")) >= ii.SHOW_OK
            self._tmdb_found[n] = ({"tmdb_show_id": m.tmdb_id,
                                    "title": m.name,
                                    "first_air_date": m.first_air_date}
                                   if ok else None)
        return self._tmdb_found[n]


# ---------------------------------------------------------------------
# Where a filed episode goes
# ---------------------------------------------------------------------

def _shows_root() -> str:
    from krevon.media_path import media_dir
    fallback = os.path.join(media_dir(), "TV Shows")
    try:
        from krevon.station_manager import StationManager
        return (StationManager().server_conf or {}).get(
            "library_roots", {}).get("shows") or fallback
    except Exception:  # noqa: BLE001
        return fallback


def multi_title(eps: List[Dict[str, Any]]) -> Optional[str]:
    """One episode's name, or the file's combined title: "A / B", or
    "X (Parts 1 & 2)" for a story's parts (episode_segments.combine —
    the same title the show page gets once the file is filed)."""
    if len(eps) == 1:
        return eps[0].get("name") or None
    from krevon.episode_segments import combine
    return combine(eps)["episode_title"]


def target_path(show_dir: str, rows: List[Dict[str, Any]], season: int,
                episode: int, title: Optional[str], ext: str,
                show_title: str, last_episode: Optional[int] = None) -> str:
    """Name a new episode the way the show's existing files are named:
    same season-folder style ("S01" / "Season 1" / none) and the same
    "<prefix>SxxEyy<sep>Title" filename shape."""
    from krevon.episode_rename import _safe_title
    from krevon.episode_title_match import _SE_RE
    dirs: Dict[int, collections.Counter] = collections.defaultdict(
        collections.Counter)
    styles = collections.Counter()
    for r in rows:
        rel = os.path.relpath(os.path.dirname(r["realpath"]), show_dir)
        if r["season_number"] is not None:
            dirs[r["season_number"]][rel] += 1
        m = re.fullmatch(r"(S|Season |Season|Series )(\d+)", rel, re.I)
        styles[(m.group(1), len(m.group(2))) if m
               else ("", 0) if rel == "." else None] += 1
    if dirs.get(season):
        sub = dirs[season].most_common(1)[0][0]
    else:
        style = next((s for s, _ in styles.most_common() if s is not None),
                     ("Season ", 1))
        sub = "." if style == ("", 0) else \
            f"{style[0]}{season:0{style[1]}d}"
    # The show title is a filename here, not a path: "Nip/Tuck" filed
    # Season 1 into a stray "Season 1/Nip/" folder as "Tuck - S01E01…",
    # and every later season copied the "Tuck - " shape (2026-10-02).
    prefix, sep = f"{_safe_title(show_title)} - ", " - "
    shapes = collections.Counter()
    for r in rows:
        stem = os.path.splitext(os.path.basename(r["realpath"]))[0]
        m = _SE_RE.search(stem)
        if not m:
            continue
        tail = re.match(r"[ ._\-]+", stem[m.end():])
        shapes[(stem[:m.start()], tail.group(0) if tail else None)] += 1
    if shapes:
        (prefix, s2), _ = shapes.most_common(1)[0]
        sep = s2 or next((t for (p, t), _ in shapes.most_common()
                          if t), " - ")
    token = f"S{season:02d}E{episode:02d}"
    if last_episode and last_episode == episode + 1:
        token += f"-E{last_episode:02d}"     # the standard two-part name
    name = prefix + token
    if title:
        name += sep + _safe_title(title)
    return os.path.normpath(os.path.join(show_dir, sub, name + ext))


# ---------------------------------------------------------------------
# Identify one file
# ---------------------------------------------------------------------

def _new_show_tag(ctx: "_Context", new_show: Dict[str, Any]) -> str:
    """Folder/tag for a show new to the library. A library show already
    using that name for a DIFFERENT TMDB series (The Twilight Zone 2019
    vs 1959) gets the year added, so the new show's episodes never file
    into the other one's folder (review 2026-10-01)."""
    tag = re.sub(r"[^\w]+", "_", new_show["title"]).strip("_")
    taken = {s["tag"]: s.get("tmdb_show_id") for s in ctx.shows}
    tid = new_show.get("tmdb_show_id")
    if tag in taken and taken[tag] not in (None, tid):
        year = (new_show.get("first_air_date") or "")[:4]
        tag = f"{tag}_{year}" if year else f"{tag}_{tid}"
    return tag


def identify(item: Dict[str, Any], ctx: _Context) -> Dict[str, Any]:
    """Everything the page shows about one file, plus the row update."""
    from krevon import audio_match, media_decode, media_quality
    cfg = ctx.cfg
    path, rel = item["realpath"], item["relpath"]
    parsed = ii.parse_name(rel)
    sig: Dict[str, Any] = {"parsed": parsed}
    upd: Dict[str, Any] = {}
    why: List[str] = []

    q_new = media_quality.probe(path)
    sig["probe"] = q_new
    if not q_new.get("duration"):
        return _done(upd, sig, "damaged", ["ffprobe can't read a duration"])
    dec = media_decode.verdict(path, q_new["duration"])
    sig["decode"] = {k: v for k, v in dec.items() if k != "tail"}
    if dec["verdict"] == "BROKEN":
        return _done(upd, sig, "damaged",
                     [f"content stops at {dec.get('video_end', 0) / 60:.0f}"
                      f" of {q_new['duration'] / 60:.0f} min — re-copy it"])
    audio = media_decode.audio_problem(path)
    if audio:
        sig["audio_problem"] = audio
        return _done(upd, sig, "needs_review", [audio])
    if not media_decode.has_audio(path):
        sig["audio_problem"] = "no audio track"
        return _done(upd, sig, "needs_review", [
            "this file has no sound at all — a YouTube download named "
            "….f137.mp4 / ….f399.mp4 is the video-only half (its sound is "
            "a separate ….f140.m4a); re-download it with the audio merged"])
    if not media_decode.has_video(path):
        sig["video_problem"] = "no video track"
        return _done(upd, sig, "needs_review", [
            "this file is sound only — a YouTube download named "
            "….f251.webm / ….f140.m4a is the audio half (its picture is a "
            "separate ….f616.mp4 / ….f137.mp4); re-download it with the "
            "picture merged"])

    # --- show -------------------------------------------------------
    new_show = None
    ov = ctx.overrides.get(folder_of(rel))
    if ov:
        # The operator said which show this folder is: no name guessing.
        lib = next((x for x in ctx.shows
                    if x.get("tmdb_show_id") == ov["tmdb_show_id"]), None)
        year = (ov.get("first_air_date") or "")[:4]
        if lib:
            show = dict(lib, score=1.0, names=[ov.get("title")],
                        ambiguous=[])
            why.append(f"show set by you: {lib.get('title') or lib['tag']}")
        else:
            new_show = {"tmdb_show_id": ov["tmdb_show_id"],
                        "title": ov.get("title") or "",
                        "first_air_date": ov.get("first_air_date"),
                        "confirmed": True}
            show = {"tag": None, "score": 1.0, "ambiguous": [],
                    "names": [ov.get("title")]}
        sig["show"] = {k: show.get(k) for k in ("tag", "score", "ambiguous",
                                                 "names")}
        sig["show"]["set_by"] = ov.get("set_by")
    else:
        show = ii.resolve_show(parsed, ctx.shows)
        sig["show"] = {k: show.get(k) for k in ("tag", "score", "ambiguous",
                                                 "names")}
        if show.get("ambiguous"):
            return _done(upd, sig, "needs_review",
                         ["which show? " + " or ".join(show["ambiguous"])])
    if new_show and not show.get("tag"):
        tag = _new_show_tag(ctx, new_show)
        show = {"tag": tag, "title": new_show["title"],
                "tmdb_show_id": new_show["tmdb_show_id"]}
        sig["show"]["new"] = new_show
        why.append(f"show set by you: TMDB {new_show['title']!r} "
                   f"({(new_show.get('first_air_date') or '')[:4]}), new "
                   "to the library")
    elif not show.get("tag"):
        new_show = ctx.find_new_show(show.get("names") or [])
        if not new_show:
            return _done(upd, sig, "needs_review",
                         [f"no show called {show.get('names')} in the "
                          "library or on TMDB — use Set show to say "
                          "which it is"])
        # TMDB's answer is a show the library already has — named
        # differently in the file ("Кухня" for The Kitchen): that show,
        # not a new one to confirm on every episode (2026-11-21).
        lib = next((x for x in ctx.shows if x.get("tmdb_show_id")
                    == new_show["tmdb_show_id"]), None)
        if lib:
            show = dict(lib, score=1.0, names=show.get("names"),
                        ambiguous=[])
            sig["show"] = {k: show.get(k) for k in ("tag", "score",
                                                     "ambiguous", "names")}
            new_show = None
            why.append(f"show: {lib.get('title') or lib['tag']} "
                       f"(TMDB {lib['tmdb_show_id']}, by its other name)")
    if new_show and not show.get("tag"):
        tag = _new_show_tag(ctx, new_show)
        show = {"tag": tag, "title": new_show["title"],
                "tmdb_show_id": new_show["tmdb_show_id"]}
        sig["show"]["new"] = new_show
        why.append(f"new show: TMDB {new_show['title']!r} "
                   f"({(new_show.get('first_air_date') or '')[:4]})")
    tag = show["tag"]
    upd["show_tag"] = tag
    upd["tmdb_show_id"] = show.get("tmdb_show_id")
    if not show.get("tmdb_show_id"):
        return _done(upd, sig, "needs_review",
                     [f"{tag} has no TMDB id — set one on the show page"])

    # --- episode ----------------------------------------------------
    pool = ctx.pool(int(show["tmdb_show_id"]))
    names = [n for n in (show.get("title"), tag.replace("_", " ")) if n]
    kw = dict(show_names=names, title_ok=float(cfg["title_threshold"]),
              title_margin=float(cfg["title_margin"]))
    ident = ii.identify_episode(parsed, pool, **kw)
    if ident["confidence"] == "low" and parsed.get("title"):
        alt = ctx.alt_pools(show.get("title") or names[0])
        if alt:
            ident = ii.identify_episode(parsed, pool, alt_pools=alt, **kw)
    sig["identify"] = ident
    why += ident["reasons"]
    targets = [tuple(t) for t in ident["targets"]]
    upd["confidence"] = ident["confidence"]
    if not targets:
        return _done(upd, sig, "needs_review", why)
    by_slot = {(int(e["season"]), int(e["episode"])): e for e in pool}
    if len(targets) == 1:
        more = ii.parts_in_file(q_new["duration"], targets[0], by_slot)
        if more:
            targets += more
            why.append(f"{q_new['duration'] / 60:.0f} min — every part of "
                       f"\"{by_slot[targets[0]].get('name')}\" is in this "
                       "file")
    names_t = [(by_slot.get(t) or next(
        (c for c in ident["candidates"]
         if (c["season"], c["episode"]) == t), {})).get("name") or ""
        for t in targets]
    upd["target_season"], upd["target_episode"] = targets[0]
    upd["target_episodes_json"] = json.dumps(targets)
    upd["target_title"] = multi_title(
        [by_slot.get(t) or {"name": n} for t, n in zip(targets, names_t)])
    rt = next((by_slot[t].get("runtime") for t in targets
               if by_slot.get(t) and by_slot[t].get("runtime")), None)
    note = ii.runtime_note(q_new["duration"], rt, len(targets))
    if note:
        why.append(note)
    # A source that splits one TMDB episode into parts ("Psych: The
    # Musical Pt 1 / Pt 2" — TMDB has one 86-min S07E15; the files are
    # S07E15 and S07E16, 43 min each): each part keeps its own number,
    # is titled "(Part N)" and is pinned to the TMDB episode — the
    # library's split-numbering convention.
    part = ii.part_number(parsed.get("title"))
    src_slot = ((int(parsed["season"]), int(parsed["episode"]))
                if parsed.get("season") is not None
                and parsed.get("episode") is not None else None)
    # Only for a source that split ONE TMDB episode into parts (Psych's
    # Musical): TMDB's own title has no part number, and the source's
    # number isn't some other TMDB episode. A streaming rip's "(Pt 1)"
    # matching TMDB's "(1)" is an ordinary episode — filed by the normal
    # path, never under the source's number (review 2026-10-01).
    if (part and len(targets) == 1 and rt and src_slot
            and q_new["duration"] < 0.75 * float(rt) * 60
            and ii.part_number((by_slot.get(targets[0]) or {}).get("name"))
            is None
            and (src_slot == targets[0] or src_slot not in by_slot)):
        return _identify_part(upd, sig, why, ctx, tag, show, new_show,
                              parsed, part, targets[0], by_slot, rt, path,
                              ident["confidence"])
    if len(targets) > 1:
        upd["action"] = "multi"
        rows = [] if new_show else ctx.rows(tag)
        have = [t for t in targets
                if any(tuple(r["slot"]) == t for r in rows)]
        if have:
            return _done(upd, sig, "needs_review", why + [
                "the library already has " + ", ".join(
                    f"S{s:02d}E{e:02d}" for s, e in have)
                + " — pick what to keep"])
        same_season = len({t[0] for t in targets}) == 1
        upd["target_realpath"] = target_path(
            os.path.join(_shows_root(), tag), rows, targets[0][0],
            targets[0][1], upd["target_title"],
            os.path.splitext(path)[1].lower(),
            show.get("title") or tag.replace("_", " "),
            last_episode=targets[-1][1] if same_season else None)
        return _done(upd, sig, "needs_review", why + [
            f"one file holding {len(targets)} episodes — filed once, "
            "listed as all of them"])

    # --- what the library already has --------------------------------
    rows = [] if new_show else ctx.rows(tag)
    locked = tag in ctx.locked
    target = targets[0]
    at_slot = [r for r in rows if tuple(r["slot"]) == target]
    if locked and not at_slot:
        return _done(upd, sig, "needs_review", why + [
            f"{tag} keeps its own episode numbering; no file there maps "
            f"to TMDB S{target[0]:02d}E{target[1]:02d}"])
    season_rows = [r for r in rows if r["slot"][0] == target[0]
                   and r not in at_slot and os.path.exists(r["realpath"])]
    season_rows.sort(key=lambda r: abs((r["slot"][1] or 0) - target[1]))
    cands = [r["realpath"] for r in at_slot if os.path.exists(r["realpath"])]
    cands += [r["realpath"] for r in season_rows][:int(cfg["audio_candidates"])]
    copy_of = None
    if cands:
        fc = audio_match.find_copy_apart(path, q_new["duration"], cands)
        best = fc.get("best")
        sig["audio"] = {"best": best, "runner_up": fc.get("runner_up"),
                        "checked": fc.get("checked")}
        if best and best["same"]:
            copy_of = next(r for r in rows if r["realpath"] == best["path"])

    show_dir = os.path.join(_shows_root(), tag)
    ext = os.path.splitext(path)[1].lower()
    if copy_of is not None:
        slot = tuple(copy_of["slot"])
        a = sig["audio"]["best"]
        why.append(f"same recording as the library's "
                   f"S{slot[0]:02d}E{slot[1]:02d} "
                   f"(audio {min(a['corrs']):.2f})")
        if slot != target:
            labelled = (by_slot.get(target) or {}).get("name")
            why.append(f"— but it's labelled as S{target[0]:02d}E"
                       f"{target[1]:02d}"
                       + (f" \"{labelled}\"" if labelled else "")
                       + " (its source numbers the show differently, or "
                       "it's mislabelled)")
            upd["target_season"], upd["target_episode"] = slot
            upd["target_episodes_json"] = json.dumps([slot])
            upd["target_title"] = (by_slot.get(slot) or {}).get(
                "name") or copy_of.get("episode_title")
        upd["replaces_realpath"] = copy_of["realpath"]
        if _identical(path, copy_of["realpath"]):
            upd["action"] = "skip"
            why.append("the very same file is already in the library")
            return _done(upd, sig, "needs_review", why)
        q_old = media_quality.measure(copy_of["realpath"])
        q_new_full = media_quality.measure(path)
        cmp = media_quality.compare(q_new_full, q_old)
        sig["quality"] = {"new": q_new_full, "existing": q_old, **cmp}
        why.append("new copy is " + {"better": "better", "worse": "worse",
                                     "tie": "about the same"}[cmp["verdict"]]
                   + ": " + "; ".join(cmp["reasons"]))
        if cmp["verdict"] == "better":
            upd["action"] = "replace"
            upd["target_realpath"] = _replacement_path(copy_of["realpath"],
                                                       ext)
        elif cmp["verdict"] == "worse":
            upd["action"] = "skip"
        else:
            upd["action"] = None
        return _done(upd, sig, "needs_review", why)

    if at_slot:
        ex = at_slot[0]
        return _done(upd, sig, "needs_review", why + [
            f"the library already has S{target[0]:02d}E{target[1]:02d} "
            f"({os.path.basename(ex['realpath'])}) and it's a different "
            "recording — one of the two is mislabelled"])

    upd["action"] = "add"
    upd["target_realpath"] = target_path(
        show_dir, rows, target[0], target[1], upd["target_title"], ext,
        show.get("title") or tag.replace("_", " "))
    if new_show and not new_show.get("confirmed"):
        return _done(upd, sig, "needs_review",
                     why + ["confirm the new show once, then its episodes "
                            "file themselves"])
    if note:
        return _done(upd, sig, "needs_review", why)
    ok = ident["confidence"] == "high" or (
        ident["confidence"] == "medium"
        and any("filed by title" in r for r in ident["reasons"])
        and cfg.get("auto_file_title_over_number")) or (
        ident["confidence"] == "medium"
        and any("running number" in r for r in ident["reasons"]))
    return _done(upd, sig, "proposed" if ok else "needs_review", why)


def _identical(a: str, b: str) -> bool:
    """Same bytes: a hard link, or equal size and equal head/tail."""
    try:
        if os.path.samefile(a, b):
            return True
        if os.path.getsize(a) != os.path.getsize(b):
            return False
        with open(a, "rb") as fa, open(b, "rb") as fb:
            if fa.read(1 << 20) != fb.read(1 << 20):
                return False
            fa.seek(-(1 << 20), os.SEEK_END)
            fb.seek(-(1 << 20), os.SEEK_END)
            return fa.read() == fb.read()
    except OSError:
        return False


def _identify_part(upd, sig, why, ctx, tag, show, new_show, parsed, part,
                   tmdb_slot, by_slot, runtime_min, path, confidence):
    lib_slot = (int(parsed["season"]), int(parsed["episode"]))
    ep = by_slot.get(tuple(tmdb_slot)) or {}
    name = ep.get("name") or upd.get("target_title") or ""
    title = f"{name} (Part {part})" if name else f"Part {part}"
    rows = [] if new_show else ctx.rows(tag)
    why = [w for w in why if "cut?" not in w and "doesn't have" not in w]
    why.append(f"part {part} of TMDB S{tmdb_slot[0]:02d}E{tmdb_slot[1]:02d} "
               f"{name!r} ({runtime_min} min) — filed as "
               f"S{lib_slot[0]:02d}E{lib_slot[1]:02d}, pinned to it")
    upd.update(action="add", target_season=lib_slot[0],
               target_episode=lib_slot[1],
               target_episodes_json=json.dumps([lib_slot]),
               target_title=title)
    sig["part"] = {"pin": list(tmdb_slot), "title": title,
                   "overview": ep.get("overview") or None,
                   "air_date": ep.get("air_date") or None}
    taken = [r for r in rows
             if (r["season_number"], r["episode_number"]) == lib_slot]
    if taken:
        return _done(upd, sig, "needs_review", why + [
            f"the library already has S{lib_slot[0]:02d}E{lib_slot[1]:02d} "
            f"({os.path.basename(taken[0]['realpath'])})"])
    upd["target_realpath"] = target_path(
        os.path.join(_shows_root(), tag), rows, lib_slot[0], lib_slot[1],
        title, os.path.splitext(path)[1].lower(),
        show.get("title") or tag.replace("_", " "))
    ok = confidence in ("high", "medium") and not (
        new_show and not new_show.get("confirmed"))
    return _done(upd, sig, "proposed" if ok else "needs_review", why)


def _replacement_path(old_realpath: str, ext: str) -> str:
    """The new copy takes the old one's name (and its own extension)."""
    return os.path.splitext(old_realpath)[0] + ext


def _done(upd, sig, status, why):
    upd["status"] = status
    upd["summary"] = "\n".join(why)
    upd["signals_json"] = json.dumps(sig, default=str)
    return upd


def _collisions(conn) -> None:
    """Two incoming files proposed for the same episode: neither files
    without the operator."""
    dup = conn.execute(
        "SELECT show_tag, target_season, target_episode FROM incoming_items "
        " WHERE status = 'proposed' GROUP BY 1, 2, 3 HAVING COUNT(*) > 1"
    ).fetchall()
    for tag, s, e in dup:
        conn.execute(
            "UPDATE incoming_items SET status = 'needs_review', summary = "
            "COALESCE(summary, '') || ? WHERE status = 'proposed' AND show_tag = ? AND "
            "target_season = ? AND target_episode = ?",
            (f"\nanother incoming file is also S{s:02d}E{e:02d}", tag, s, e))


def identify_pending(conn, cfg: Optional[Dict[str, Any]] = None,
                     *, budget_seconds: Optional[float] = None
                     ) -> Dict[str, int]:
    cfg = cfg or config()
    budget = float(budget_seconds or cfg["tick_budget_seconds"])
    t0 = time.time()
    todo = [dict(r) for r in conn.execute(
        "SELECT * FROM incoming_items WHERE status = 'new' OR (status = "
        "'error' AND updated_at < ?) ORDER BY relpath",
        (t0 - ERROR_RETRY_SECONDS,))]
    counts = collections.Counter()
    if not todo:
        return {}
    ctx = _Context(conn, cfg)
    for item in todo:
        if time.time() - t0 > budget:
            counts["deferred"] += 1
            continue
        # Claim it — the API process (Refresh) and the agent may both
        # be running a pass.
        claim = time.time()
        cur = conn.execute(
            "UPDATE incoming_items SET status = 'identifying', updated_at "
            "= ? WHERE id = ? AND status = ?",
            (claim, item["id"], item["status"]))
        conn.commit()
        if cur.rowcount != 1:
            continue
        # A Set show made since this pass began applies to this file.
        ctx.overrides = {r["folder"]: dict(r) for r in conn.execute(
            "SELECT * FROM incoming_show_overrides")}
        try:
            upd = identify(item, ctx)
        except Exception as e:  # noqa: BLE001
            _log.info("incoming: identify %s failed: %s", item["relpath"], e)
            upd = {"status": "error", "error": str(e)[:500]}
        # The file may have been replaced while we looked at it.
        try:
            st = os.stat(item["realpath"])
            if st.st_size != item["size"]:
                upd = {"status": "settling"}
        except OSError:
            upd = {"status": "error", "error": "file vanished"}
        # Still our claim? An identify slower than the abandoned-claim
        # window was handed to another pass, which may have filed it
        # since — a stale result must not overwrite that (review
        # 2026-10-01).
        mine = conn.execute(
            "SELECT 1 FROM incoming_items WHERE id = ? AND status = "
            "'identifying' AND updated_at = ?", (item["id"], claim)
        ).fetchone()
        if not mine:
            _log.info("incoming: %s — result dropped, the file moved on "
                      "while it was being identified", item["relpath"])
            continue
        _reset(conn, item["id"], upd.pop("status"), **upd)
        conn.commit()
        counts[conn.execute("SELECT status FROM incoming_items WHERE id = ?",
                            (item["id"],)).fetchone()[0]] += 1
        _log.info("incoming: %s → %s", item["relpath"],
                  (upd.get("summary") or upd.get("error") or "").split(
                      "\n")[0][:160])
    _collisions(conn)
    conn.commit()
    return dict(counts)


IDENTIFY_ABANDONED_SECONDS = 900


def run_once(cfg: Optional[Dict[str, Any]] = None, *,
             recheck: bool = True) -> Dict[str, Any]:
    cfg = cfg or config()
    conn = _conn()
    try:
        # A crash or restart mid-identify leaves 'identifying' rows —
        # start them over once they're clearly abandoned. One file takes
        # seconds to a couple of minutes; an hour's wait left two Twilight
        # Zone episodes sitting after a restart (2026-10-01).
        conn.execute("UPDATE incoming_items SET status = 'new' WHERE "
                     "status = 'identifying' AND updated_at < ?",
                     (time.time() - IDENTIFY_ABANDONED_SECONDS,))
        # Interrupted mid-filing/undo: files may be half-moved, so a
        # person looks (the undo record, if any, is kept).
        conn.execute("UPDATE incoming_items SET status = 'needs_review', "
                     "error = 'filing was interrupted — check the file is "
                     "where it should be' WHERE status IN ('filing', "
                     "'undoing') AND updated_at < ?", (time.time() - 3600,))
        s = sync(conn, cfg)
        i = identify_pending(conn, cfg)
    finally:
        conn.close()
    from krevon import incoming_apply
    out = {"sync": s, "identify": i}
    auto = incoming_apply.auto_approve(cfg)
    if auto:
        out["auto_approved"] = auto
    f = incoming_apply.file_pending(recheck=recheck)
    if f:
        out["filed"] = f
    return out


RECENT_SECONDS = 7 * 86400


def list_items(include_closed: bool = False) -> Dict[str, Any]:
    """Open items, plus what was filed or skipped in the last week (so
    it can be undone)."""
    conn = _conn()
    try:
        live = _OPEN + ("identifying", "approved", "filing", "undoing")
        where = "" if include_closed else \
            " WHERE status IN (%s) OR (status IN ('filed', 'skipped') " \
            "AND filed_at > ?)" % ",".join("?" * len(live))
        args = () if include_closed else live + (time.time() - RECENT_SECONDS,)
        items = []
        for r in conn.execute("SELECT * FROM incoming_items" + where
                              + " ORDER BY relpath", args):
            d = dict(r)
            d["target_episodes"] = json.loads(
                d.pop("target_episodes_json") or "null")
            d.pop("undo_json", None)
            # A week of filing is hundreds of rows a day: closed items
            # go out without their identification detail (the page
            # lists them one line each).
            sig = d.pop("signals_json")
            if d["status"] in ("filed", "skipped"):
                d.pop("summary", None)
                p = (json.loads(sig or "null") or {}).get("probe") or {}
                d["signals"] = {"probe": {"duration": p.get("duration")}}
            else:
                d["signals"] = json.loads(sig or "null")
            d["folder"] = folder_of(d["relpath"])
            items.append(d)
        counts = collections.Counter(i["status"] for i in items)
        shows = {r["folder"]: {k: r[k] for k in ("tmdb_show_id", "title",
                                                 "first_air_date", "set_by")}
                 for r in conn.execute("SELECT * FROM incoming_show_overrides")}
        return {"items": items, "counts": dict(counts),
                "root": config()["root"], "folder_shows": shows,
                # The Mac and Windows server apps file uploads only from a
                # folder the owner chose (set on the Incoming page).
                "choose_folder": _server_app()}
    finally:
        conn.close()
