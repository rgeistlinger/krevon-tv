"""What Krevon keeps from TMDB is fetched again before it is six months old
(release review 2026-11-28).

TMDB's API terms say an application must not "cache, for longer than 6
months, any information obtained through or from TMDB". Krevon kept all of
it for good: the details in the library, the answers saved under runtime/,
and the posters and stills copied to the master. This module is the piece
that fetches them again, a little at a time.

What counts as one item
-----------------------
  show:<id>            one request, /tv/<id>: name, description, poster
  season:<id>:<n>      one request, /tv/<id>/season/<n>: every episode's
                       title, description, air date and still, and the
                       season poster
  movie:<saved file>   one request, /movie/<id>: title, description, year,
                       poster, backdrop, genres
  still:<file> and poster:<id>
                       one image request each, for the copies under
                       runtime/episode_stills and runtime/show_posters

Where the fetch times live
--------------------------
In runtime/tmdb_refresh.json on the master, NOT in the database. The
database is what TVs sync, block by block (krevon/db_delta.py); a time
written on 20,000 rows every 150 days would make every TV download those
rows again for nothing. An item that is not in the file yet (a library
from before this existed, or the file was lost) goes by the oldest time
its rows or saved answers carry, so it is refreshed early, never late.

What a refresh may write
------------------------
The answers saved under runtime/ are replaced. A library row is written
only when TMDB's answer changed AND the row still holds what TMDB said
last time (the saved answer is compared before it is replaced). Anything
else in that field was put there by a person or by another source, and it
stays. Rows marked 'manual' are never written at all. A refresh that finds
nothing new writes nothing to the database.

When a refresh is not possible
------------------------------
No key, TMDB switched off, TMDB unreachable, a 401 or a 429: nothing is
removed. The old details stay and the refresh tries again later. Removing
them is a person's decision: clear_tmdb_data(), the button on the API Keys
page.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
import tempfile
import threading
import time
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple
from krevon.text_repair import repair

_log = logging.getLogger("Krevon.tmdb_refresh")

API_BASE = "https://api.themoviedb.org/3"
IMAGE_HOST = "https://image.tmdb.org/t/p/"
IMAGE_BASE = IMAGE_HOST + "w500"        # the size the local copies are made at

# TMDB's limit is six months (about 182 days). The default leaves a month
# for a slow first pass or a long outage; a setting above the ceiling would
# not keep the promise in the notices, so it is cut back to it.
DEFAULT_MAX_AGE_DAYS = 150
MAX_AGE_CEILING_DAYS = 170
# Requests to TMDB, API and images together. TMDB asks for no more than
# about 40 a SECOND; 200 an hour is under a five-hundredth of that.
DEFAULT_REQUESTS_PER_RUN = 20
DEFAULT_REQUESTS_PER_HOUR = 200

_HOUR = 3600.0
_DAY = 86400.0
_WAIT_AFTER_429 = _HOUR
_WAIT_AFTER_401 = 6 * _HOUR
_WAIT_UNREACHABLE = _HOUR
_SWEEP_EVERY = _DAY
_MIN_IMAGE_BYTES = 1024             # as tmdb_image_cache: smaller is a placeholder
_MAX_IMAGE_BYTES = 10 * 1024 * 1024
_STILL_EXTS = (".jpg", ".jpeg", ".png", ".webp", ".gif")
_LOCAL_STILL = "/library/episode-still?"
_LOCAL_POSTER = "/library/show-poster?"
# metadata_source values that mean "TMDB wrote this row".
_TMDB_SOURCES = ("tmdb", "tmdb_show_only", "tmdb_no_match")


@dataclass
class Places:
    """Where everything is. Tests point these at a scratch folder."""
    db_path: str
    ledger: str = "runtime/tmdb_refresh.json"
    client_cache: str = "runtime/tmdb_cache"            # metadata/tmdb_client.py
    movie_cache: str = "runtime/.tmdb_cache"            # server/api/tmdb_helper.py
    poster_paths: str = "runtime/show_poster_cache.json"    # show_poster_cache.py
    show_posters: str = "runtime/show_posters"          # tmdb_image_cache.py
    tmdb_images: str = "runtime/tmdb_images"            # tmdb_image_cache.py (movies)
    episode_stills: str = "runtime/episode_stills"      # shared with uploads
    cast_cache: str = "runtime/tvguide_cache/cast"      # exports/tvguide.py
    squeeze_cache: str = "runtime/livetv_squeeze"       # livetv_squeeze.py


def default_places() -> Places:
    from krevon.station_manager import StationManager
    return Places(db_path=StationManager().server_conf["db_path"])


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

def settings(block: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """The ``tmdb_refresh`` block of main_config.json, with defaults."""
    if block is None:
        try:
            from krevon.station_io import StationIO
            mc = StationIO().load_main_config() or {}
            block = (mc.get("tmdb_refresh") or {}) if isinstance(mc, dict) else {}
        except Exception:  # noqa: BLE001
            block = {}
    if not isinstance(block, dict):
        block = {}

    def number(key: str, default: int, low: int, high: int) -> int:
        try:
            return max(low, min(high, int(block.get(key, default))))
        except (TypeError, ValueError):
            return default

    return {
        "enabled": block.get("enabled", True) is not False,
        "max_age_days": number("max_age_days", DEFAULT_MAX_AGE_DAYS, 1, MAX_AGE_CEILING_DAYS),
        "requests_per_run": number("requests_per_run", DEFAULT_REQUESTS_PER_RUN, 1, 500),
        "requests_per_hour": number("requests_per_hour", DEFAULT_REQUESTS_PER_HOUR, 1, 5000),
    }


def _key_in_use() -> Optional[str]:
    """The TMDB key, or None when there is none or TMDB is switched off."""
    try:
        from krevon.station_manager import StationManager
        conf = StationManager().server_conf or {}
    except Exception:  # noqa: BLE001
        return None
    if conf.get("tmdb_enabled") is False:
        return None
    return conf.get("tmdb_api_key") or None


def _master_is_busy() -> bool:
    """The same question a deploy asks (/system/busy): a schedule build,
    a transcode, an import or a chapter pass is running. A library scan
    and an enrichment run count too. The refresh waits for all of them."""
    try:
        from krevon.server.api.system_health import system_busy
        if system_busy().get("busy"):
            return True
    except Exception:  # noqa: BLE001
        pass
    for module in ("enrich_progress", "scan_progress", "regen_progress"):
        try:
            import importlib
            progress = importlib.import_module(f"krevon.{module}").get()
            if progress.snapshot().get("state") == "running":
                return True
        except Exception:  # noqa: BLE001
            pass
    return False


# ---------------------------------------------------------------------------
# Talking to TMDB
# ---------------------------------------------------------------------------

class Stop(Exception):
    """TMDB said no (401: the key is not accepted; 429: too many
    requests). The run ends at once."""

    def __init__(self, status: int, retry_after: Optional[str] = None):
        super().__init__(f"HTTP {status}")
        self.status = status
        self.retry_after = retry_after


class Unreachable(Exception):
    """No answer, or a server error. The run ends; nothing is removed."""


class Tmdb:
    """The two requests a refresh makes. Tests hand in their own."""

    def __init__(self, api_key: str, session=None):
        import requests
        self._key = api_key
        self._session = session or requests.Session()
        self._errors = (requests.exceptions.RequestException,)

    def _get(self, url: str, **kw):
        try:
            r = self._session.get(url, timeout=10, **kw)
        except self._errors as e:
            raise Unreachable(type(e).__name__)
        if r.status_code in (401, 429):
            raise Stop(r.status_code, r.headers.get("Retry-After"))
        if r.status_code == 404:
            return None
        if r.status_code != 200:
            raise Unreachable(f"HTTP {r.status_code}")
        return r

    def get(self, path: str) -> Optional[dict]:
        """A TMDB API answer; None when TMDB has no such thing (404)."""
        r = self._get(API_BASE + path, params={"api_key": self._key, "language": "en-US"})
        if r is None:
            return None
        try:
            return repair(r.json()) or {}
        except ValueError:
            raise Unreachable("not JSON")

    def image(self, tmdb_path: str) -> Optional[bytes]:
        """An image's bytes; None when TMDB no longer has it."""
        r = self._get(IMAGE_BASE + tmdb_path)
        if r is None:
            return None
        data = r.content
        if not (_MIN_IMAGE_BYTES <= len(data) <= _MAX_IMAGE_BYTES):
            return None
        return data


# ---------------------------------------------------------------------------
# The file of fetch times
# ---------------------------------------------------------------------------

_lock = threading.RLock()
# Raised by clear_tmdb_data(): a run that started before it must not write
# back what it had in memory.
_generation = 0


def _read_json(path: str) -> Optional[dict]:
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _write_json(path: str, data: dict) -> None:
    """Replace a file in one step: a reader sees the old one or the new."""
    folder = os.path.dirname(path) or "."
    os.makedirs(folder, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tmdb-refresh-", suffix=".tmp", dir=folder)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            json.dump(data, f)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _load_ledger(places: Places) -> dict:
    data = _read_json(places.ledger) or {}
    for key, empty in (("items", {}), ("images", {}), ("posters", {}), ("spent", [])):
        if not isinstance(data.get(key), type(empty)):
            data[key] = empty
    return data


def _save_ledger(places: Places, ledger: dict) -> None:
    _write_json(places.ledger, ledger)


def _still_key(realpath: str) -> str:
    """The name tmdb_image_cache and the upload routes give a still."""
    return hashlib.sha1(realpath.encode("utf-8")).hexdigest()[:16]


def _sha1_of(path: str) -> Optional[str]:
    try:
        with open(path, "rb") as f:
            return hashlib.sha1(f.read()).hexdigest()
    except OSError:
        return None


def _file_mark(path: str) -> Optional[Dict[str, Any]]:
    """What a file looked like when it was noted as TMDB's."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    return {"size": st.st_size, "mtime_ns": st.st_mtime_ns, "sha1": _sha1_of(path)}


def _is_the_noted_file(entry: dict, path: str) -> bool:
    """Is the file still the copy that was noted? Size and time say so
    cheaply; when only the time differs (runtime/ was copied to another
    disk, restored from a backup) the contents decide."""
    try:
        st = os.stat(path)
    except OSError:
        return False
    if entry.get("size") != st.st_size:
        return False
    if entry.get("mtime_ns") == st.st_mtime_ns:
        return True
    return bool(entry.get("sha1")) and entry["sha1"] == _sha1_of(path)


def note_image(kind: str, name: str, tmdb_path: str, file_path: str,
               places: Optional[Places] = None) -> None:
    """tmdb_image_cache calls this after it copied an image from TMDB.

    Stills share their folder and their names with stills a person
    uploaded and frames Krevon cut from the video. This note is how a
    later refresh — and the clear action — knows a file is TMDB's: the
    file's size and time are kept with it, so a file replaced since is
    recognised as somebody else's and left alone."""
    try:
        places = places or default_places()
        mark = _file_mark(file_path)
        if not mark or not tmdb_path:
            return
        with _lock:
            ledger = _load_ledger(places)
            ledger["images"][f"{kind}:{name}"] = {"path": tmdb_path, "at": time.time(), **mark}
            _save_ledger(places, ledger)
    except Exception as e:  # noqa: BLE001
        _log.debug("image note not written for %s:%s: %s", kind, name, e)


def rename_image_notes(kind: str, pairs, drop=(), places: Optional[Places] = None) -> int:
    """Images that moved to a new name (an episode still follows its file
    when the file is renamed or converted): their notes move with them, so
    a refresh still knows them as TMDB's. ``pairs`` is (old name, new name);
    ``drop`` names images that were removed. Returns how many notes changed."""
    places = places or default_places()
    n = 0
    with _lock:
        ledger = _load_ledger(places)
        images = ledger["images"]
        for old, new in pairs:
            note = images.pop(f"{kind}:{old}", None)
            if note is not None:
                images[f"{kind}:{new}"] = note
                n += 1
        for old in drop:
            if images.pop(f"{kind}:{old}", None) is not None:
                n += 1
        if n:
            _save_ledger(places, ledger)
    return n


def tmdb_path_of(url: Optional[str]) -> Optional[str]:
    """'/abc.jpg' from 'https://image.tmdb.org/t/p/w500/abc.jpg'; None
    for anything that is not an address on TMDB's image host."""
    if not url or not url.startswith(IMAGE_HOST):
        return None
    rest = url[len(IMAGE_HOST):]
    slash = rest.find("/")
    return rest[slash:] if slash > 0 and len(rest) > slash + 1 else None


def _same_host_url(url: str, new_path: str) -> str:
    """The same address with another image path (keeps the size part)."""
    rest = url[len(IMAGE_HOST):]
    return IMAGE_HOST + rest[:rest.find("/")] + new_path


def _is_bare_tmdb_path(value: Optional[str]) -> bool:
    """'/abc.jpg': how enrichment stores a still it has not copied yet.
    Local addresses have more to them ('/library/episode-still?...')."""
    return bool(value) and value.startswith("/") and "/" not in value[1:] and "?" not in value


def _poster_is_tmdbs_own(url: str, named_before: Optional[str]) -> bool:
    """Is this poster address the one Krevon wrote from TMDB's answer,
    and not one somebody pasted in? When the refresh knows which poster
    TMDB named last time, only that one counts. Before the first refresh
    there is nothing to compare with, and what counts is the exact form
    enrichment writes (the w500 size)."""
    path = tmdb_path_of(url)
    if not path:
        return False
    if named_before:
        return path == named_before
    return url.startswith(IMAGE_BASE + "/")


# ---------------------------------------------------------------------------
# The saved answers (the files the TMDB clients keep under runtime/)
# ---------------------------------------------------------------------------

class _Saved:
    """Reads and replaces the answers TMDBClient saves, by its own
    naming, so the refresh and the client agree on every file."""

    def __init__(self, places: Places):
        from krevon.metadata.tmdb_client import TMDBClient
        self._client = TMDBClient(api_key=None, cache_dir=places.client_cache)

    def path(self, kind: str, key: str) -> Optional[str]:
        p = self._client._cache_path(kind, key)
        return str(p) if p is not None else None

    def load(self, kind: str, key: str) -> Optional[dict]:
        return self._client._cache_load(kind, key)

    def save(self, kind: str, key: str, data: dict) -> None:
        p = self.path(kind, key)
        if p:
            _write_json(p, data)

    def exists(self, kind: str, key: str) -> bool:
        p = self.path(kind, key)
        return bool(p) and os.path.isfile(p)


def movie_cache_name(base_name: str) -> str:
    """The file TMDBHelper saves a movie lookup under (its
    _get_cache_path, without needing a helper or a key)."""
    safe = "".join(c if c.isalnum() or c in (" ", "_", "-") else "_" for c in base_name)
    return f"{safe}.json"


def _base_name(path: Optional[str]) -> Optional[str]:
    if not path:
        return None
    return os.path.basename(os.path.splitext(path)[0])


# ---------------------------------------------------------------------------
# What is there, and how old
# ---------------------------------------------------------------------------

def _epoch(stamp: Any) -> float:
    """metadata_fetched_at as seconds; 0 (the oldest there is) for a
    missing or unreadable one, so the item is refreshed first."""
    if stamp is None or stamp == "":
        return 0.0
    if isinstance(stamp, (int, float)):
        return float(stamp)
    try:
        return datetime.fromisoformat(str(stamp).replace("Z", "+00:00")).timestamp()
    except (ValueError, OverflowError, OSError):
        return 0.0


def _table_has(conn, table: str, *columns: str) -> bool:
    try:
        have = {r[1] for r in conn.execute(f'PRAGMA table_info("{table}")')}
    except sqlite3.Error:
        return False
    return bool(have) and all(c in have for c in columns)


def _connect(db_path: str):
    from krevon.db_util import connect_db
    return connect_db(db_path)


def survey(places: Places) -> Dict[str, Dict[str, Any]]:
    """Every show, season and movie the library holds TMDB details for:
    {item: {"since": oldest time its details carry, ...}}. Read-only."""
    found: Dict[str, Dict[str, Any]] = {}

    def see(item: str, since: float, **more) -> None:
        have = found.get(item)
        if have is None:
            found[item] = {"since": since, **more}
        else:
            have["since"] = min(have["since"], since)

    movie_files: Dict[str, float] = {}
    try:
        with os.scandir(places.movie_cache) as it:
            for entry in it:
                if entry.name.endswith(".json") and entry.is_file():
                    movie_files[entry.name] = entry.stat().st_mtime
    except OSError:
        pass

    with _connect(places.db_path) as conn:
        for table in ("library_entries", "catalog_entries"):
            if not _table_has(conn, table, "tmdb_show_id", "season_number", "metadata_fetched_at"):
                continue
            rows = conn.execute(
                f"SELECT tmdb_show_id, season_number, MIN(COALESCE(metadata_fetched_at, '')) "
                f"FROM {table} WHERE tmdb_show_id IS NOT NULL "
                f"GROUP BY tmdb_show_id, season_number").fetchall()
            for show_id, season, stamp in rows:
                since = _epoch(stamp)
                see(f"show:{int(show_id)}", since)
                if season is not None:
                    see(f"season:{int(show_id)}:{int(season)}", since)
        # A pinned file is another episode than its numbers say; that
        # episode's season is in use even when no file is numbered in it.
        if _table_has(conn, "episode_pins", "path", "tmdb_season", "tmdb_show_id"):
            for show_id, season in conn.execute(
                    "SELECT DISTINCT tmdb_show_id, tmdb_season FROM episode_pins "
                    "WHERE tmdb_show_id IS NOT NULL").fetchall():
                see(f"season:{int(show_id)}:{int(season)}", 0.0)
        if movie_files and _table_has(conn, "library_entries", "realpath", "path",
                                      "tmdb_show_id", "media_type"):
            for row_id, realpath, path in conn.execute(
                    "SELECT id, realpath, path FROM library_entries "
                    "WHERE tmdb_show_id IS NULL AND media_type = 'video'").fetchall():
                for name in {movie_cache_name(b) for b in (_base_name(realpath), _base_name(path)) if b}:
                    if name in movie_files:
                        see(f"movie:{name}", movie_files[name], rows=[])
                        found[f"movie:{name}"]["rows"].append(int(row_id))
    return found


def _due(found: Dict[str, Dict[str, Any]], ledger: dict, now: float,
         max_age: float) -> List[str]:
    """Items whose details are older than the limit, oldest first."""
    aged: List[Tuple[float, str]] = []
    for item, info in found.items():
        since = ledger["items"].get(item)
        if not isinstance(since, (int, float)):
            since = info["since"]
        if now - since >= max_age:
            aged.append((since, item))
    return [item for _since, item in sorted(aged)]


def _image_is_due(entry: dict, now: float, max_age: float) -> bool:
    if entry.get("kept"):
        return False
    if entry.get("unproven"):
        return bool(entry.get("want"))
    if entry.get("want") and entry.get("want") != entry.get("path"):
        return True
    return now - float(entry.get("at") or 0) >= max_age


def _due_images(ledger: dict, now: float, max_age: float) -> List[str]:
    aged = [(float(e.get("at") or 0), name) for name, e in ledger["images"].items()
            if isinstance(e, dict) and _image_is_due(e, now, max_age)]
    return [name for _at, name in sorted(aged)]


# ---------------------------------------------------------------------------
# Writing a row only when TMDB's own value changed
# ---------------------------------------------------------------------------

def _text(value: Any) -> str:
    return "" if value is None else str(value)


def _replace_where_it_was(conn, table: str, column: str, was: Any, now_is: Any,
                          where: str, args: Iterable[Any]) -> int:
    """Rows that still hold what TMDB said last time (``was``) get what it
    says now. A row holding anything else — an edit, another source's
    text — does not match and is not written. Rows marked 'manual' are
    skipped whatever they hold."""
    if not _text(was) or not _text(now_is) or _text(was) == _text(now_is):
        return 0
    stamp = ", updated_at = CURRENT_TIMESTAMP" if _table_has(conn, table, "updated_at") else ""
    cur = conn.execute(
        f"UPDATE {table} SET {column} = ?{stamp} WHERE {where} AND {column} = ? "
        f"AND COALESCE(metadata_source, '') != 'manual'",
        (now_is, *args, was))
    return cur.rowcount or 0


def _episode_changes(row: Dict[str, Any], was: Optional[Dict[str, Any]],
                     now_is: Dict[str, Any], *, title_is_the_files: bool,
                     may_assume_tmdb: bool) -> Dict[str, Any]:
    """What to write on one episode row. ``was`` is what TMDB said last
    time (None when no saved answer survives), ``now_is`` what it says
    today.

    With a saved answer: a field changes only if the row still holds that
    answer. Without one, only a row TMDB enrichment wrote
    (metadata_source 'tmdb') is brought up to date, and never its title
    when the show takes its titles from the file names."""
    source = row.get("metadata_source")
    if source == "manual":
        return {}
    wrote_by_tmdb = source == "tmdb"
    out: Dict[str, Any] = {}

    def consider(column: str, key: str, *, fill: bool, unknown_ok: bool = True) -> None:
        new = _text(now_is.get(key))
        cur = _text(row.get(column))
        if not new or cur == new:
            return
        if not cur:
            if fill and wrote_by_tmdb:
                out[column] = new
        elif was is not None:
            if cur == _text(was.get(key)):
                out[column] = new
        elif wrote_by_tmdb and may_assume_tmdb and unknown_ok:
            out[column] = new

    consider("episode_title", "name", fill=False, unknown_ok=not title_is_the_files)
    if "episode_title" in out and _text(row.get("title")) == _text(row.get("episode_title")):
        out["title"] = out["episode_title"]      # the guide reads `title`
    consider("episode_overview", "overview", fill=True)
    consider("episode_air_date", "air_date", fill=True)

    # A still address that is TMDB's by its form follows TMDB's path. A
    # local copy is the image step's business.
    still, new_still = _text(row.get("episode_still_path")), _text(now_is.get("still_path"))
    if new_still and still:
        path = still if _is_bare_tmdb_path(still) else tmdb_path_of(still)
        if path and path != new_still and (was is None or path == _text(was.get("still_path"))):
            out["episode_still_path"] = (new_still if _is_bare_tmdb_path(still)
                                         else _same_host_url(still, new_still))
    return out


def _apply_row(conn, table: str, row: Dict[str, Any], changes: Dict[str, Any]) -> int:
    """Write ``changes`` if the row is still as it was read."""
    if not changes:
        return 0
    cols = list(changes)
    stamp = ", updated_at = CURRENT_TIMESTAMP" if _table_has(conn, table, "updated_at") else ""
    cur = conn.execute(
        f"UPDATE {table} SET " + ", ".join(f"{c} = ?" for c in cols) + stamp
        + " WHERE id = ? AND " + " AND ".join(f"{c} IS ?" for c in cols),
        [changes[c] for c in cols] + [row["id"]] + [row.get(c) for c in cols])
    return cur.rowcount or 0


# ---------------------------------------------------------------------------
# One item
# ---------------------------------------------------------------------------

class _Run:
    """One pass: the places, the saved answers, the ledger and a count
    of what was done."""

    def __init__(self, places: Places, tmdb, ledger: dict, now: float, max_age: float):
        self.places, self.tmdb, self.ledger = places, tmdb, ledger
        self.now, self.max_age = now, max_age
        self.generation = _generation
        self.saved = _Saved(places)
        self.requests = 0
        self.items = 0
        self.images = 0
        self.rows_changed = 0
        self.titles_changed = 0
        self._after: List[Callable[[], None]] = []

    # The order inside one item: ask TMDB, write the database, and only
    # when that worked replace the saved answers and the notes. The saved
    # answer is what the rows are compared with; replaced first, a
    # database that was locked for a moment would leave rows holding the
    # old text with nothing left to recognise it by.

    def _later(self, step: Callable[[], None]) -> None:
        self._after.append(step)

    def _database_done(self) -> None:
        steps, self._after = self._after, []
        for step in steps:
            step()

    def spend(self) -> None:
        self.requests += 1
        self.ledger["spent"].append(self.now)

    def cleared_meanwhile(self) -> bool:
        """The clear action ran while TMDB was answering: what came back
        must not be written."""
        return self.generation != _generation

    # ---- a show -----------------------------------------------------------

    def show(self, show_id: int) -> None:
        self.spend()
        raw = self.tmdb.get(f"/tv/{show_id}")
        if raw is None or self.cleared_meanwhile():
            return                      # TMDB no longer has it: keep what there is
        was = self.saved.load("show", f"by_id|{show_id}")
        if was is not None and was.get("_not_found"):
            was = None
        from krevon.metadata.tmdb_client import ShowMatch
        match = ShowMatch(
            tmdb_id=int(raw.get("id") or show_id), name=raw.get("name") or "",
            original_name=raw.get("original_name"),
            first_air_date=raw.get("first_air_date") or None,
            popularity=raw.get("popularity"), overview=raw.get("overview") or None)
        poster = raw.get("poster_path") or None
        from krevon import show_poster_cache
        poster_was = (self.ledger["posters"].get(f"show:{show_id}")
                      or show_poster_cache.known(show_id, self.places.poster_paths))
        self._after = []

        with _connect(self.places.db_path) as conn:
            for table in ("library_entries", "catalog_entries"):
                if not _table_has(conn, table, "tmdb_show_id", "show_title", "metadata_source"):
                    continue
                if was is not None:
                    self.rows_changed += _replace_where_it_was(
                        conn, table, "show_title", was.get("name"), match.name,
                        "tmdb_show_id = ?", (show_id,))
                    if _table_has(conn, table, "description"):
                        self.rows_changed += _replace_where_it_was(
                            conn, table, "description", was.get("overview"), match.overview,
                            "tmdb_show_id = ?", (show_id,))
            local_poster = False
            if poster and _table_has(conn, "library_entries", "show_poster_url"):
                for (url,) in conn.execute(
                        "SELECT DISTINCT show_poster_url FROM library_entries "
                        "WHERE tmdb_show_id = ? AND show_poster_url IS NOT NULL",
                        (show_id,)).fetchall():
                    if url.startswith(_LOCAL_POSTER):
                        local_poster = True
                    elif _poster_is_tmdbs_own(url, poster_was) and tmdb_path_of(url) != poster:
                        self.rows_changed += _replace_where_it_was(
                            conn, "library_entries", "show_poster_url", url,
                            _same_host_url(url, poster), "tmdb_show_id = ?", (show_id,))
        self.saved.save("show", f"by_id|{show_id}", asdict(match))
        show_poster_cache.replace_known(show_id, poster, self.places.poster_paths)
        if poster:
            self.ledger["posters"][f"show:{show_id}"] = poster
        if local_poster and poster:
            self._want_poster(show_id, poster, poster_was)

    def _want_poster(self, show_id: int, poster: str, poster_was: Optional[str]) -> None:
        """runtime/show_posters holds nothing but copies from TMDB, so a
        file there from before the notes existed is taken as one."""
        name = f"poster:{show_id}"
        entry = self.ledger["images"].get(name)
        if not isinstance(entry, dict):
            mark = _file_mark(os.path.join(self.places.show_posters, f"{show_id}.jpg"))
            if not mark:
                return
            entry = {"path": poster_was, "at": mark["mtime_ns"] / 1e9, **mark}
            self.ledger["images"][name] = entry
        if entry.get("path") != poster:
            entry["want"] = poster

    # ---- a season ---------------------------------------------------------

    def season(self, show_id: int, season: int) -> None:
        self.spend()
        raw = self.tmdb.get(f"/tv/{show_id}/season/{season}")
        if raw is None or self.cleared_meanwhile():
            return
        from krevon.metadata.tmdb_client import EpisodeData, TMDBClient
        episodes: Dict[int, EpisodeData] = {}
        for ep in raw.get("episodes") or []:
            try:
                number = int(ep.get("episode_number") or 0)
            except (TypeError, ValueError):
                continue
            episodes[number] = EpisodeData(
                tmdb_show_id=show_id, season_number=int(ep.get("season_number") or season),
                episode_number=number, name=ep.get("name") or None,
                overview=ep.get("overview") or None, air_date=ep.get("air_date") or None,
                still_path=ep.get("still_path") or None, runtime=ep.get("runtime") or None,
                vote_average=ep.get("vote_average") or None, raw=ep)

        # What TMDB said last time, read before it is replaced: the
        # answer saved for the single episode, else the saved season.
        season_key = f"{show_id}|{season}|all"
        old_season = {}
        for ep in ((self.saved.load("season", season_key) or {}).get("episodes") or []):
            if isinstance(ep, dict) and ep.get("episode_number") is not None:
                old_season[int(ep["episode_number"])] = ep

        def said_before(number: int) -> Optional[dict]:
            one = self.saved.load("episode", f"{show_id}|{season}|{number}")
            if one is not None and not one.get("_not_found"):
                return one
            return old_season.get(number)

        before = {n: said_before(n) for n in set(episodes) | set(old_season)}
        poster = raw.get("poster_path") or None
        self._after = []
        with _connect(self.places.db_path) as conn:
            conn.row_factory = sqlite3.Row
            self._season_rows(conn, show_id, season, episodes, before, poster)

        self.saved.save("season", season_key, {"episodes": [asdict(e) for e in episodes.values()]})
        for number, ep in episodes.items():
            if self.saved.exists("episode", f"{show_id}|{season}|{number}"):
                self.saved.save("episode", f"{show_id}|{season}|{number}",
                                TMDBClient._encode_episode_data(ep))
        self._database_done()

    def _season_rows(self, conn, show_id: int, season: int, episodes: Dict[int, Any],
                     before: Dict[int, Optional[dict]], poster: Optional[str]) -> None:
        pins: Dict[str, Tuple[int, int]] = {}
        if _table_has(conn, "episode_pins", "path", "tmdb_season", "tmdb_episode"):
            for path, s, e in conn.execute(
                    "SELECT p.path, p.tmdb_season, p.tmdb_episode FROM episode_pins p "
                    "JOIN library_entries le ON le.realpath = p.path "
                    "WHERE le.tmdb_show_id = ?", (show_id,)).fetchall():
                pins[path] = (int(s), int(e))
        own_titles: set = set()
        if _table_has(conn, "episode_match_modes", "derived_tag", "mode"):
            own_titles = {r[0] for r in conn.execute(
                "SELECT derived_tag FROM episode_match_modes "
                "WHERE mode IN ('title', 'filename')").fetchall()}

        for table in ("library_entries", "catalog_entries"):
            if not _table_has(conn, table, "tmdb_show_id", "season_number", "episode_number",
                              "episode_title", "metadata_source"):
                continue
            library = table == "library_entries"
            rows = [dict(r) for r in conn.execute(
                f"SELECT * FROM {table} WHERE tmdb_show_id = ?", (show_id,)).fetchall()]
            for row in rows:
                pinned = pins.get(row.get("realpath")) if library else None
                at = pinned or (row.get("season_number"), row.get("episode_number"))
                if at[0] is None or at[1] is None or int(at[0]) != season:
                    continue
                ep = episodes.get(int(at[1]))
                if ep is None:
                    continue
                now_is = {"name": ep.name, "overview": ep.overview,
                          "air_date": ep.air_date, "still_path": ep.still_path}
                changes = _episode_changes(
                    row, before.get(int(at[1])), now_is,
                    title_is_the_files=row.get("derived_tag") in own_titles,
                    may_assume_tmdb=library)
                if _apply_row(conn, table, row, changes):
                    self.rows_changed += 1
                    if "episode_title" in changes:
                        self.titles_changed += 1
                if library:
                    self._want_still(row, ep.still_path,
                                     (before.get(int(at[1])) or {}).get("still_path"))

        if poster and _table_has(conn, "library_entries", "season_poster_url"):
            named_before = self.ledger["posters"].get(f"season:{show_id}:{season}")
            for (url,) in conn.execute(
                    "SELECT DISTINCT season_poster_url FROM library_entries "
                    "WHERE tmdb_show_id = ? AND season_number = ? "
                    "AND season_poster_url IS NOT NULL", (show_id, season)).fetchall():
                if _poster_is_tmdbs_own(url, named_before) and tmdb_path_of(url) != poster:
                    self.rows_changed += _replace_where_it_was(
                        conn, "library_entries", "season_poster_url", url,
                        _same_host_url(url, poster),
                        "tmdb_show_id = ? AND season_number = ?", (show_id, season))
            self._later(lambda: self.ledger["posters"].__setitem__(
                f"season:{show_id}:{season}", poster))

    def _still_file(self, key: str) -> Optional[str]:
        for ext in _STILL_EXTS:
            p = os.path.join(self.places.episode_stills, key + ext)
            if os.path.isfile(p):
                return p
        return None

    def _want_still(self, row: Dict[str, Any], tmdb_still: Optional[str],
                    still_before: Optional[str] = None) -> None:
        """Note which image TMDB has for a row whose still is a local
        file. A file with no note is from before notes were kept: it may
        be TMDB's, an upload, or a frame from the video, and the image
        step finds out by comparing it with TMDB's (the image TMDB named
        when the copy would have been made, when that is known)."""
        if not tmdb_still or not _text(row.get("episode_still_path")).startswith(_LOCAL_STILL):
            return
        if row.get("metadata_source") == "manual" or not row.get("realpath"):
            return
        name = "still:" + _still_key(row["realpath"])
        entry = self.ledger["images"].get(name)
        if not isinstance(entry, dict):
            if self._still_file(name[len("still:"):]):
                note = {"unproven": True, "want": tmdb_still, "was": still_before or None, "at": 0}
                self._later(lambda: self.ledger["images"].__setitem__(name, note))
        elif not entry.get("kept") and entry.get("path") != tmdb_still:
            self._later(lambda: entry.__setitem__("want", tmdb_still))

    # ---- a movie ----------------------------------------------------------

    def movie(self, file_name: str, row_ids: List[int]) -> None:
        path = os.path.join(self.places.movie_cache, file_name)
        was = _read_json(path)
        if not was or not was.get("tmdb_id"):
            return                      # nothing to ask TMDB by; left as it is
        self.spend()
        raw = self.tmdb.get(f"/movie/{int(was['tmdb_id'])}")
        if raw is None or self.cleared_meanwhile():
            return
        poster, backdrop = raw.get("poster_path") or None, raw.get("backdrop_path") or None
        now_is = dict(was)
        now_is.update({
            "tmdb_id": raw.get("id") or was["tmdb_id"],
            "title": raw.get("title"),
            "original_title": raw.get("original_title"),
            "overview": raw.get("overview") or "",
            "release_date": raw.get("release_date") or "",
            "poster_path": poster,
            "poster_url": f"{IMAGE_BASE}{poster}" if poster else None,
            "backdrop_path": backdrop,
            "genre_ids": [g.get("id") for g in (raw.get("genres") or []) if isinstance(g, dict)],
            "vote_average": raw.get("vote_average"),
            "popularity": raw.get("popularity"),
        })
        if not row_ids:
            _write_json(path, now_is)
            return

        from krevon import tmdb_genres

        def genres(data: dict) -> str:
            names = tmdb_genres.genre_names_for_ids(data.get("genre_ids") or [], kind="movie")
            return json.dumps(names) if names else ""

        def backdrop_url(data: dict) -> str:
            return f"{IMAGE_BASE}{data['backdrop_path']}" if data.get("backdrop_path") else ""

        fields = (
            ("title", was.get("title"), now_is.get("title")),
            ("description", was.get("overview"), now_is.get("overview")),
            ("release_year", _text(was.get("release_date"))[:4], _text(now_is.get("release_date"))[:4]),
            ("image_url", was.get("poster_url"), now_is.get("poster_url")),
            ("movie_backdrop_path", backdrop_url(was), backdrop_url(now_is)),
            ("genres", genres(was), genres(now_is)),
        )
        marks = ",".join("?" * len(row_ids))
        with _connect(self.places.db_path) as conn:
            for column, old, new in fields:
                if _table_has(conn, "library_entries", column):
                    self.rows_changed += _replace_where_it_was(
                        conn, "library_entries", column, old, new, f"id IN ({marks})", row_ids)
        _write_json(path, now_is)

    # ---- an image ---------------------------------------------------------

    def image(self, name: str) -> None:
        entry = self.ledger["images"].get(name)
        if not isinstance(entry, dict):
            return
        kind, _, key = name.partition(":")
        if kind == "poster":
            file_path = os.path.join(self.places.show_posters, f"{key}.jpg")
            if not os.path.isfile(file_path):
                file_path = None
        else:
            file_path = self._still_file(key)
        if file_path is None:
            del self.ledger["images"][name]         # the copy is gone
            return
        mark = _file_mark(file_path)
        proven = not entry.get("unproven")
        if proven and entry.get("size") is not None and not _is_the_noted_file(entry, file_path):
            # Replaced since TMDB's copy was made (an upload, a generated
            # frame): it is the user's now and is never touched again.
            self.ledger["images"][name] = {"kept": True, "at": self.now}
            return
        target = entry.get("want") or entry.get("path")
        if not target:
            entry["at"] = self.now
            return
        if not proven:
            # One request: is the file the image TMDB serves? The same
            # bytes mean it is TMDB's copy, and it has just been fetched
            # again. Anything else is somebody's own and is left alone
            # for good. If TMDB has moved on to another image, that one
            # is fetched on a later turn, inside the same limits.
            made_from = entry.get("was") or target
            self.spend()
            data = self.tmdb.image(made_from)
            if self.cleared_meanwhile():
                return
            if data is None or not self._file_holds(file_path, data):
                self.ledger["images"][name] = {"kept": True, "at": self.now}
                return
            entry = {"path": made_from, "at": self.now, **mark}
            if target != made_from:
                entry["want"] = target
            self.ledger["images"][name] = entry
            self.images += 1
            return
        self.spend()
        data = self.tmdb.image(target)
        if self.cleared_meanwhile():
            return
        if data is None:
            # TMDB no longer has this image. The copy stays: a show is
            # never left without artwork because a refresh failed.
            entry.pop("want", None)
            entry["at"] = self.now
            return
        if not self._file_holds(file_path, data):
            self._replace_file(file_path, data)
        self.ledger["images"][name] = {"path": target, "at": self.now, **(_file_mark(file_path) or {})}
        self.images += 1

    @staticmethod
    def _file_holds(file_path: str, data: bytes) -> bool:
        try:
            with open(file_path, "rb") as f:
                return f.read() == data
        except OSError:
            return False

    @staticmethod
    def _replace_file(file_path: str, data: bytes) -> None:
        fd, tmp = tempfile.mkstemp(prefix=".tmdb-img-", suffix=".part",
                                   dir=os.path.dirname(file_path) or ".")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            try:
                os.chmod(tmp, 0o644)
            except OSError:
                pass
            os.replace(tmp, file_path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise


# ---------------------------------------------------------------------------
# One run
# ---------------------------------------------------------------------------

_said: Dict[str, Any] = {"no_key": False, "backlog": None}


def run_once(*, places: Optional[Places] = None, tmdb=None, now: Optional[float] = None,
             conf: Optional[Dict[str, Any]] = None, busy: Optional[Callable[[], bool]] = None,
             should_stop: Optional[Callable[[], bool]] = None) -> Dict[str, Any]:
    """Refresh a few of the oldest items. Called by tmdb_image_cache_agent
    every few minutes; quiet and cheap when nothing is due.

    ``tmdb`` is the object requests go through; without one, the saved
    key decides: no key (or TMDB switched off) means nothing is fetched
    and nothing is removed."""
    result: Dict[str, Any] = {"ran": False, "why": "", "requests": 0, "items": 0,
                              "images": 0, "rows_changed": 0, "waiting": 0}
    conf = conf or settings()
    if not conf["enabled"]:
        result["why"] = "off"
        return result
    key = None
    if tmdb is None:
        key = _key_in_use()
        if not key:
            if not _said["no_key"]:
                _said["no_key"] = True
                _log.info("TMDB refresh: no key set (or TMDB is switched off). Details "
                          "already in the library stay as they are and are not refreshed.")
            result["why"] = "no key"
            return result
        tmdb = Tmdb(key)
    _said["no_key"] = False
    if (busy or _master_is_busy)():
        result["why"] = "busy"
        return result

    places = places or default_places()
    now = time.time() if now is None else now
    max_age = conf["max_age_days"] * _DAY
    generation = _generation
    with _lock:
        ledger = _load_ledger(places)
    # A wait belongs to the key it happened with: after a 401, a new key
    # on the API Keys page is tried on the next pass, not hours later.
    key_mark = hashlib.sha1(key.encode("utf-8")).hexdigest()[:8] if key else None
    if now < float(ledger.get("wait_until") or 0) and ledger.get("wait_key") == key_mark:
        result["why"] = "waiting: " + str(ledger.get("wait_why") or "")
        return result
    ledger["spent"] = [t for t in ledger["spent"] if isinstance(t, (int, float)) and now - t < _HOUR]
    budget = min(conf["requests_per_run"], conf["requests_per_hour"] - len(ledger["spent"]))

    found = survey(places)
    todo = _due(found, ledger, now, max_age)
    todo_images = _due_images(ledger, now, max_age)
    result["waiting"] = len(todo) + len(todo_images)
    if not todo and not todo_images:
        if _said["backlog"]:
            _said["backlog"] = None
            _log.info("TMDB refresh: everything is younger than %d days again.", conf["max_age_days"])
        _sweep(places, ledger, found, now, max_age)
        return result
    if budget <= 0:
        result["why"] = "hourly limit"
        return result
    if _said["backlog"] is None:
        _said["backlog"] = result["waiting"]
        _log.info("TMDB refresh: %d item(s) hold details older than %d days. Fetching them "
                  "again, at most %d request(s) an hour.", result["waiting"],
                  conf["max_age_days"], conf["requests_per_hour"])

    run = _Run(places, tmdb, ledger, now, max_age)
    result["ran"] = True
    stopped: Optional[Tuple[float, str]] = None
    try:
        for item in todo:
            if run.requests >= budget or (should_stop and should_stop()) or generation != _generation:
                break
            kind, _, rest = item.partition(":")
            if kind == "show":
                run.show(int(rest))
            elif kind == "season":
                show_id, _, season = rest.partition(":")
                run.season(int(show_id), int(season))
            else:
                run.movie(rest, found[item].get("rows") or [])
            ledger["items"][item] = now
            run.items += 1
        # Images after the details: a season's answer is what says which
        # image a still should be.
        for name in _due_images(ledger, now, max_age):
            if run.requests >= budget or (should_stop and should_stop()) or generation != _generation:
                break
            run.image(name)
    except Stop as e:
        if e.status == 401:
            stopped = (_WAIT_AFTER_401, "TMDB did not accept the key (HTTP 401)")
        else:
            try:
                wait = max(60.0, min(float(e.retry_after), _DAY))
            except (TypeError, ValueError):
                wait = _WAIT_AFTER_429
            stopped = (wait, "TMDB asked for fewer requests (HTTP 429)")
    except Unreachable as e:
        stopped = (_WAIT_UNREACHABLE, f"TMDB could not be reached ({e})")
    except sqlite3.OperationalError as e:
        # Something else holds the database (a schedule build that began
        # after this run did). It goes first; the item is left exactly as
        # it was and comes round again on the next pass.
        _log.debug("TMDB refresh: database busy (%s); this item waits for the next pass", e)

    if stopped:
        wait, why = stopped
        if ledger.get("wait_why") != why:
            _log.info("TMDB refresh: %s. Nothing is removed; trying again in %d minute(s).",
                      why, int(wait // 60))
        ledger["wait_until"], ledger["wait_why"], ledger["wait_key"] = now + wait, why, key_mark
        result["why"] = "waiting: " + why
    else:
        for part in ("wait_until", "wait_why", "wait_key"):
            ledger.pop(part, None)

    if run.titles_changed:
        # Upcoming guide entries show the episode title; one UPDATE that
        # only touches blocks whose title differs. Not a schedule build.
        try:
            from krevon.block_titles import refresh_future_titles
            refresh_future_titles()
        except Exception as e:  # noqa: BLE001
            _log.debug("guide titles not refreshed: %s", e)

    result.update(requests=run.requests, items=run.items, images=run.images,
                  rows_changed=run.rows_changed)
    ledger["last_run"] = {"at": now, **{k: result[k] for k in ("requests", "items", "images", "rows_changed")}}
    with _lock:
        if generation == _generation:
            _save_ledger(places, ledger)
    _log.debug("TMDB refresh: %d request(s), %d item(s), %d image(s), %d row(s) changed",
               run.requests, run.items, run.images, run.rows_changed)
    return result


# ---------------------------------------------------------------------------
# Saved answers nothing in the library uses any more
# ---------------------------------------------------------------------------

def _sweep(places: Places, ledger: dict, found: Dict[str, Dict[str, Any]],
           now: float, max_age: float) -> int:
    """Once a day, and only when nothing is waiting to be refreshed (so
    every answer the library uses has just been replaced and is young):
    delete saved TMDB answers older than the limit. What is left that old
    is a search result, an episode list for a show that is gone, a cast
    list for a guide printed long ago. With a key set they are fetched
    again when asked for. Never runs without a key."""
    if now - float(ledger.get("swept_at") or 0) < _SWEEP_EVERY:
        return 0
    removed = 0
    for folder, wanted in ((places.client_cache, lambda n: n.endswith(".json")),
                           (places.movie_cache, lambda n: n.endswith(".json")),
                           (places.cast_cache, lambda n: n.endswith(".json")),
                           (places.squeeze_cache, lambda n: n.startswith("still_"))):
        try:
            entries = list(os.scandir(folder))
        except OSError:
            continue
        for entry in entries:
            try:
                if entry.is_file() and wanted(entry.name) and now - entry.stat().st_mtime >= max_age:
                    os.remove(entry.path)
                    removed += 1
            except OSError:
                pass
    try:
        from krevon import show_poster_cache
        shows = {int(i.split(":")[1]) for i in found if i.startswith("show:")}
        removed += show_poster_cache.keep_only(shows, places.poster_paths)
    except Exception as e:  # noqa: BLE001
        _log.debug("poster path sweep skipped: %s", e)
    try:
        with _connect(places.db_path) as conn:
            if _table_has(conn, "content_verify_seasons", "fetched_at"):
                # Episode lists the content check saved; it stops using
                # one after 30 days and fetches it again when it needs it.
                removed += conn.execute(
                    "DELETE FROM content_verify_seasons WHERE fetched_at < ?",
                    (now - max_age,)).rowcount or 0
    except sqlite3.Error as e:
        _log.debug("content_verify_seasons sweep skipped: %s", e)
    # Notes about images whose file is gone, and times for shows and
    # movies the library no longer has.
    for name in list(ledger["images"]):
        kind, _, key = name.partition(":")
        if kind == "poster":
            there = os.path.isfile(os.path.join(places.show_posters, f"{key}.jpg"))
        else:
            there = any(os.path.isfile(os.path.join(places.episode_stills, key + ext))
                        for ext in _STILL_EXTS)
        if not there:
            del ledger["images"][name]
    for part in ("items", "posters"):
        for item in [i for i in ledger[part] if i not in found]:
            del ledger[part][item]
    ledger["swept_at"] = now
    with _lock:
        _save_ledger(places, ledger)
    if removed:
        _log.info("TMDB refresh: removed %d saved TMDB answer(s) older than %d days "
                  "that nothing in the library uses.", removed, int(max_age // _DAY))
    return removed


# ---------------------------------------------------------------------------
# For the API Keys page
# ---------------------------------------------------------------------------

def status(places: Optional[Places] = None, now: Optional[float] = None) -> Dict[str, Any]:
    """Numbers for the page: how much is kept, how old the oldest is."""
    places = places or default_places()
    now = time.time() if now is None else now
    conf = settings()
    with _lock:
        ledger = _load_ledger(places)
    found = survey(places)
    max_age = conf["max_age_days"] * _DAY
    since = [ledger["items"][i] if isinstance(ledger["items"].get(i), (int, float))
             else info["since"] for i, info in found.items()]
    known = [s for s in since if s > 0]
    images = [e for e in ledger["images"].values() if isinstance(e, dict) and not e.get("kept")]
    waiting = float(ledger.get("wait_until") or 0)
    return {
        "key_set": bool(_key_in_use()),
        "enabled": conf["enabled"],
        "max_age_days": conf["max_age_days"],
        "items": len(found),
        "images": len(images),
        "due": len(_due(found, ledger, now, max_age)) + len(_due_images(ledger, now, max_age)),
        "oldest_days": int((now - min(known)) // _DAY) if known else None,
        "age_unknown": len(since) - len(known),
        "waiting_until": waiting if waiting > now else None,
        "waiting_why": ledger.get("wait_why") if waiting > now else None,
        "last_run": ledger.get("last_run"),
    }


# ---------------------------------------------------------------------------
# Remove what came from TMDB
# ---------------------------------------------------------------------------

def _empty_folder(folder: str, wanted: Callable[[str], bool]) -> int:
    n = 0
    try:
        entries = list(os.scandir(folder))
    except OSError:
        return 0
    for entry in entries:
        try:
            if entry.is_file() and wanted(entry.name):
                os.remove(entry.path)
                n += 1
        except OSError:
            pass
    return n


def clear_tmdb_data(places: Optional[Places] = None) -> Dict[str, int]:
    """Remove the details and artwork Krevon got from TMDB.

    Removed: the answers saved under runtime/, the poster and still
    copies made from TMDB, and — on library rows TMDB enrichment wrote —
    episode titles, descriptions, air dates and TMDB image addresses.
    Show and movie titles, descriptions, years and genres are removed
    only where the row still holds exactly what TMDB's saved answer says,
    because a title typed on the show page looks no different in the
    database.

    Not touched: media files and anything beside them (.nfo files,
    posters); rows marked 'manual' or named from their files; uploaded
    and generated artwork; show identities (the TMDB id, season and
    episode numbers), pins and overrides; schedules.

    With a key still set, the next library pass fetches the details
    again: remove the key first to keep them gone."""
    global _generation
    places = places or default_places()
    out = {"rows": 0, "files": 0, "images": 0}
    with _lock:
        _generation += 1
        ledger = _load_ledger(places)

        # What TMDB said, read before the files go: the proof a show or
        # movie field is TMDB's and not somebody's edit.
        shows: Dict[int, List[dict]] = {}
        try:
            saved_shows = [e.path for e in os.scandir(places.client_cache)
                           if e.name.startswith("show_") and e.name.endswith(".json")]
        except OSError:
            saved_shows = []
        for path in saved_shows:
            data = _read_json(path) or {}
            try:
                shows.setdefault(int(data["tmdb_id"]), []).append(data)
            except (KeyError, ValueError, TypeError):
                pass
        found = survey(places)
        movies = []
        for item, info in found.items():
            if item.startswith("movie:"):
                data = _read_json(os.path.join(places.movie_cache, item[len("movie:"):]))
                if data and info.get("rows"):
                    movies.append((data, info["rows"]))

        # Stills this module can show came from TMDB and are unchanged.
        tmdb_stills: Dict[str, str] = {}
        for name, entry in ledger["images"].items():
            if name.startswith("still:") and isinstance(entry, dict) and entry.get("size") is not None:
                key = name[len("still:"):]
                for ext in _STILL_EXTS:
                    p = os.path.join(places.episode_stills, key + ext)
                    if _is_the_noted_file(entry, p):
                        tmdb_stills[key] = p

        with _connect(places.db_path) as conn:
            conn.row_factory = sqlite3.Row
            out["rows"] = _clear_rows(conn, shows, movies, set(tmdb_stills))
            if _table_has(conn, "content_verify_seasons", "fetched_at"):
                conn.execute("DELETE FROM content_verify_seasons")
            if _table_has(conn, "genre_signals", "tmdb"):
                conn.execute("UPDATE genre_signals SET tmdb = NULL WHERE tmdb IS NOT NULL")

        for path in tmdb_stills.values():
            try:
                os.remove(path)
                out["images"] += 1
            except OSError:
                pass
        out["images"] += _empty_folder(places.show_posters, lambda n: not n.startswith("."))
        out["images"] += _empty_folder(places.tmdb_images, lambda n: not n.startswith("."))
        out["files"] += _empty_folder(places.client_cache, lambda n: n.endswith(".json"))
        out["files"] += _empty_folder(places.movie_cache, lambda n: n.endswith(".json"))
        out["files"] += _empty_folder(places.cast_cache, lambda n: n.endswith(".json"))
        out["files"] += _empty_folder(places.squeeze_cache, lambda n: n.startswith("still_"))
        try:
            from krevon import show_poster_cache
            out["files"] += show_poster_cache.keep_only(set(), places.poster_paths)
        except Exception as e:  # noqa: BLE001
            _log.debug("poster paths not cleared: %s", e)
        try:
            os.remove(places.ledger)
        except OSError:
            pass
    _said["backlog"] = None
    _log.info("TMDB data cleared on request: %d library row(s), %d saved answer(s), "
              "%d image(s). Media files and schedules were not touched.",
              out["rows"], out["files"], out["images"])
    return out


def _clear_rows(conn, shows: Dict[int, List[dict]], movies: List[Tuple[dict, List[int]]],
                tmdb_stills: set) -> int:
    changed: set = set()
    not_manual = "COALESCE(metadata_source, '') != 'manual'"

    def run(table: str, sets: str, where: str, set_args: Iterable[Any] = (),
            where_args: Iterable[Any] = ()) -> None:
        where_args = tuple(where_args)
        ids = [r[0] for r in conn.execute(
            f"SELECT id FROM {table} WHERE {where}", where_args).fetchall()]
        if not ids:
            return
        stamp = ", updated_at = CURRENT_TIMESTAMP" if _table_has(conn, table, "updated_at") else ""
        conn.execute(f"UPDATE {table} SET {sets}{stamp} WHERE {where}",
                     (*tuple(set_args), *where_args))
        changed.update((table, i) for i in ids)

    for table in ("library_entries", "catalog_entries"):
        if not _table_has(conn, table, "tmdb_show_id", "episode_title", "metadata_source"):
            continue
        library = table == "library_entries"

        # Show names and descriptions, where the row holds TMDB's own.
        for show_id, answers in shows.items():
            for answer in answers:
                for column, key in (("show_title", "name"), ("description", "overview")):
                    if answer.get(key) and _table_has(conn, table, column):
                        run(table, f"{column} = NULL",
                            f"tmdb_show_id = ? AND {column} = ? AND {not_manual}",
                            where_args=(show_id, answer[key]))

        # Image addresses that are TMDB's by their form, and the local
        # addresses of the copies about to be deleted.
        image_columns = ["episode_still_path"]
        if library:
            image_columns += ["season_poster_url", "show_poster_url", "image_url",
                              "movie_backdrop_path"]
        for column in image_columns:
            if _table_has(conn, table, column):
                run(table, f"{column} = NULL", f"{column} LIKE ? AND {not_manual}",
                    where_args=(IMAGE_HOST + "%",))
        run(table, "episode_still_path = NULL",          # a bare TMDB path: '/abc.jpg'
            "substr(episode_still_path, 1, 1) = '/' "
            "AND instr(substr(episode_still_path, 2), '/') = 0 "
            f"AND instr(episode_still_path, '?') = 0 AND {not_manual}")
        if library:
            if _table_has(conn, table, "show_poster_url"):
                run(table, "show_poster_url = NULL", f"show_poster_url LIKE ? AND {not_manual}",
                    where_args=(_LOCAL_POSTER + "%",))
            for row_id, realpath in conn.execute(
                    f"SELECT id, realpath FROM {table} WHERE episode_still_path LIKE ? "
                    f"AND {not_manual}", (_LOCAL_STILL + "%",)).fetchall():
                if realpath and _still_key(realpath) in tmdb_stills:
                    run(table, "episode_still_path = NULL", "id = ?", where_args=(row_id,))

        # Episode details on rows TMDB enrichment wrote. The row's title
        # goes back to the file's name when it was the episode title.
        marks = ",".join("?" * len(_TMDB_SOURCES))
        for row in conn.execute(
                f"SELECT id, realpath, title, episode_title FROM {table} "
                f"WHERE metadata_source IN ({marks})", _TMDB_SOURCES).fetchall():
            sets = ("episode_title = NULL, episode_overview = NULL, episode_air_date = NULL, "
                    "metadata_source = NULL, metadata_fetched_at = NULL")
            args: List[Any] = []
            if row["episode_title"] and row["title"] == row["episode_title"] and row["realpath"]:
                sets += ", title = ?"
                args.append(_base_name(row["realpath"]))
            run(table, sets, "id = ?", set_args=args, where_args=(row["id"],))

    if movies and _table_has(conn, "library_entries", "description", "release_year"):
        from krevon import tmdb_genres
        for answer, row_ids in movies:
            names = tmdb_genres.genre_names_for_ids(answer.get("genre_ids") or [], kind="movie")
            marks = ",".join("?" * len(row_ids))
            for column, value in (("description", answer.get("overview")),
                                  ("release_year", _text(answer.get("release_date"))[:4]),
                                  ("genres", json.dumps(names) if names else "")):
                if value and _table_has(conn, "library_entries", column):
                    run("library_entries", f"{column} = NULL",
                        f"id IN ({marks}) AND {column} = ? AND {not_manual}",
                        where_args=(*row_ids, value))
            if answer.get("title"):
                # `title` may not be empty: back to the file's name.
                for row_id, realpath in conn.execute(
                        f"SELECT id, realpath FROM library_entries WHERE id IN ({marks}) "
                        f"AND title = ? AND {not_manual}", (*row_ids, answer["title"])).fetchall():
                    name = _base_name(realpath)
                    if name and name != answer["title"]:
                        run("library_entries", "title = ?", "id = ?",
                            set_args=(name,), where_args=(row_id,))
    return len(changed)
