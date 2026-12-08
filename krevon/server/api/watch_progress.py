"""Watch-progress (continue watching) — per-user resume position store
for the in-browser TV Shows / Movies / PPV web player.

Endpoints (all keyed by the authenticated portal user):

    GET    /watch-progress/continue          → Continue Watching cards
                                               (one per show: resume, or
                                               "up next" after a finish)
    GET    /watch-progress/{entry_uuid}      → position for this entry
    POST   /watch-progress                   → upsert {entry_uuid,...}
    DELETE /watch-progress/{entry_uuid}      → "mark as new"
    POST   /watch-progress/continue/remove   → take a show off Continue
                                               Watching (any card kind)
    POST   /watch-progress/bulk              → a whole show / season
                                               new or watched

Backed by the `watch_progress` table (library_io.py):

    (user_id, entry_uuid) PRIMARY KEY, position_seconds REAL,
    duration_seconds REAL, completed_at TIMESTAMP, updated_at TIMESTAMP

completed_at is set when position crosses 95% of duration — so a
finished episode falls off the Continue Watching rail and a rewatch
from < 95% clears the flag back to NULL (the user "un-completes" it).

Phase A.1 of the in-browser TV-Shows-on-demand feature.
2026-05-21.
"""
from __future__ import annotations

import datetime
import logging
import sqlite3
from typing import Optional

from fastapi import APIRouter, HTTPException, Request, status
from pydantic import BaseModel, Field

from krevon import auth as kauth
from krevon import db_util
from krevon.station_manager import StationManager

router = APIRouter(prefix="/watch-progress", tags=["watch-progress"])
_log = logging.getLogger("Krevon.watch_progress")

# Completion threshold: when (position / duration) crosses this, the
# episode is "done" — falls off Continue Watching, autoplay-next will
# advance past it. 95% matches Netflix/Plex convention (covers
# credits-roll skip-back; an unintentional pause near the end shouldn't
# permanently mark something done).
_COMPLETION_RATIO = 0.95

# A report this close to the saved spot is the same spot (a paused
# player re-reporting) — it doesn't count as watching just now.
_STILL_SECONDS = 2.0

# A show taken off Continue Watching stays off until it's watched again
# (any newer progress row). 2026-10-10: finish an episode, decide
# you're done with the show, and its "Up next" card could never be
# cleared — it has no progress row of its own to delete.
_DISMISS_DDL = (
    "CREATE TABLE IF NOT EXISTS continue_dismissed ("
    "  user_id TEXT NOT NULL, show_key TEXT NOT NULL,"
    "  dismissed_at TIMESTAMP NOT NULL,"
    "  PRIMARY KEY (user_id, show_key))")


def ensure_table(conn) -> None:
    """Create continue_dismissed when missing: at start
    (krevon/db_schema.py, release review 2026-11-28) and before a show
    is dismissed. Reading never creates it."""
    conn.execute(_DISMISS_DDL)


def _show_key(derived_tag: Optional[str], entry_uuid: str) -> str:
    """Continue Watching's per-show key: the show tag, or the entry
    itself for movies / unmatched entries."""
    return derived_tag or f"uuid:{entry_uuid}"


def _ts(value) -> Optional[datetime.datetime]:
    try:
        return datetime.datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


def _db_path() -> str:
    """Honor server_conf.db_path if set; fall back to the canonical
    location used elsewhere (now_showing.py uses the same helper)."""
    try:
        return (
            StationManager().server_conf.get("db_path")
            or "runtime/krevon_fluid.db"
        )
    except Exception:
        return "runtime/krevon_fluid.db"


def _require_user(request: Request) -> str:
    """Return the authenticated portal user's id, or 401.

    Family members logging into the portal get their own per-user
    resume. The on-TV web channel has no per-person login, so the
    player's own webview (loopback + this boot's webview token) resolves to
    the household user via current_user_or_player_local()."""
    try:
        user = kauth.current_user_or_player_local(request)
    except Exception:  # noqa: BLE001
        user = None
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Sign in required to track watch progress.",
        )
    return user.id


# ---------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------


class ProgressUpsertBody(BaseModel):
    """Client-throttled (~every 10s + on pause + on close). Last-write-
    wins on the server. duration_seconds is optional so a client that
    only has the current position can still update — completion logic
    just no-ops without a duration to compare against."""
    entry_uuid: str = Field(..., min_length=1)
    position_seconds: float = Field(..., ge=0)
    duration_seconds: Optional[float] = Field(default=None, ge=0)


# ---------------------------------------------------------------------
# Player → master forwarding (fleet-shared resume)
# ---------------------------------------------------------------------
# watch_progress is per-USER state, not per-box, so the single source of
# truth is the MASTER. On a player box we forward reads + writes to the
# master (authenticated by the shared media secret → household user via
# auth.current_user_or_player_local) instead of touching the local synced
# replica — that's what makes resume shared across every TV + the browser.
# On the master itself (is_player() False) these helpers no-op and the
# local-DB path runs as before.


def _is_player() -> bool:
    try:
        from krevon.server.api.role_guard import is_player
        return bool(is_player())
    except Exception:  # noqa: BLE001
        return False


def _master_base() -> Optional[str]:
    try:
        b = (StationManager().server_conf.get("master_url") or "").strip().rstrip("/")
        return b or None
    except Exception:  # noqa: BLE001
        return None


def _media_headers() -> dict:
    # Authenticate to the MASTER with the MASTER's secret, which the player
    # caches (server_conf['cached_media_secret'], persisted to
    # runtime/media_secret.txt) — NOT this box's OWN get_media_access_secret()
    # (a player has its own local secret too; they differ). Same resolution
    # the tuner uses to stream from the master (tuner.py ~1246).
    try:
        sec = (StationManager().server_conf.get("cached_media_secret") or "").strip()
        if not sec:
            from krevon.media_secret_refresh import _load_cached
            sec = (_load_cached()[1] or "").strip()
        return {"X-Krevon-Media-Auth": sec} if sec else {}
    except Exception:  # noqa: BLE001
        return {}


def _master_get(path: str) -> Optional[dict]:
    """GET `path` (e.g. '/watch-progress/continue?limit=12') from the master
    with the media secret. Returns parsed JSON, or None on any failure so
    the caller can fall back to the local replica."""
    base = _master_base()
    if not base:
        return None
    try:
        import requests
        r = requests.get(base + path, headers=_media_headers(), timeout=6)
        if r.status_code == 200:
            return r.json()
    except Exception as e:  # noqa: BLE001
        _log.debug("watch-progress master GET %s failed: %s", path, e)
    return None


def _master_post_progress(entry_uuid: str, position_seconds: float,
                          duration_seconds: Optional[float]):
    """POST a progress upsert to the master. Returns the completed_at the
    master computed on success, or the sentinel False on failure (so the
    caller knows the forward didn't land)."""
    base = _master_base()
    if not base:
        return False
    try:
        import requests
        body = {"entry_uuid": entry_uuid, "position_seconds": position_seconds}
        if duration_seconds is not None:
            body["duration_seconds"] = duration_seconds
        r = requests.post(base + "/watch-progress", json=body,
                          headers=_media_headers(), timeout=6)
        if r.status_code == 200:
            return (r.json() or {}).get("completed_at")
    except Exception as e:  # noqa: BLE001
        _log.debug("watch-progress master POST failed: %s", e)
    return False


def _master_delete(entry_uuid: str) -> bool:
    """DELETE the row for this entry on the master ("remove from Continue
    Watching" / "mark as new"). Returns True on success. A player must
    forward here — a local delete would just be re-synced back from the
    master on the next pull."""
    base = _master_base()
    if not base:
        return False
    try:
        import requests
        from urllib.parse import quote
        r = requests.delete(base + "/watch-progress/" + quote(entry_uuid, safe=""),
                            headers=_media_headers(), timeout=6)
        return r.status_code == 200
    except Exception as e:  # noqa: BLE001
        _log.debug("watch-progress master DELETE failed: %s", e)
    return False


def _master_remove_from_continue(entry_uuid: str) -> bool:
    """Forward "take this show off Continue Watching" to the master (the
    rail is shared fleet-wide). True on success."""
    base = _master_base()
    if not base:
        return False
    try:
        import requests
        r = requests.post(base + "/watch-progress/continue/remove",
                          json={"entry_uuid": entry_uuid},
                          headers=_media_headers(), timeout=6)
        return r.status_code == 200
    except Exception as e:  # noqa: BLE001
        _log.debug("watch-progress master continue/remove failed: %s", e)
    return False


# ---------------------------------------------------------------------
# Shared upsert (HTTP route + on-device player both write through this)
# ---------------------------------------------------------------------


def record_progress(db_path: str, user_id: str, entry_uuid: str,
                    position_seconds: float,
                    duration_seconds: Optional[float]) -> Optional[str]:
    """Upsert a watch-progress row outside the HTTP request path.

    The on-device player records native mpv playback position through
    this (the tuner can't carry a FastAPI Request) so on-TV viewing
    feeds the same Continue Watching / resume state the browser player
    writes via POST /watch-progress. Returns the completed_at timestamp
    if this write crossed the completion threshold, else None. Mirrors
    upsert_progress()'s completion logic exactly.

    On a PLAYER box this forwards to the master (single source of truth)
    so the write is shared fleet-wide; only on the master / standalone
    does it write the local DB."""
    if _is_player():
        result = _master_post_progress(entry_uuid, position_seconds,
                                       duration_seconds)
        # False = forward failed (master unreachable). Best-effort, like
        # the on-device recorder — drop it rather than silo a local write
        # the rest of the fleet would never see.
        return None if result is False else result
    now = datetime.datetime.now().isoformat(timespec="seconds")
    completed_at: Optional[str] = None
    if duration_seconds and duration_seconds > 0:
        if position_seconds >= _COMPLETION_RATIO * duration_seconds:
            completed_at = now
    with db_util.connect_db(db_path) as conn:
        cur = conn.cursor()
        # A paused player keeps reporting the same spot every ~10 s. That
        # isn't watching: stamping it fresh made a TV left paused in
        # another room the show's newest activity, so Resume / Continue
        # Watching went back to it after an evening of other episodes
        # elsewhere (2026-11-21: a frequent problem).
        old = cur.execute(
            "SELECT position_seconds, completed_at FROM watch_progress "
            "WHERE user_id = ? AND entry_uuid = ?",
            (user_id, entry_uuid)).fetchone()
        if old is not None and \
                abs(float(old[0] or 0) - position_seconds) < _STILL_SECONDS \
                and (old[1] is not None) == (completed_at is not None):
            cur.close()
            return old[1]
        cur.execute(
            """
            INSERT INTO watch_progress
                (user_id, entry_uuid, position_seconds,
                 duration_seconds, completed_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(user_id, entry_uuid) DO UPDATE SET
                position_seconds = excluded.position_seconds,
                duration_seconds = COALESCE(
                    excluded.duration_seconds, watch_progress.duration_seconds),
                completed_at     = excluded.completed_at,
                updated_at       = excluded.updated_at
            """,
            (user_id, entry_uuid, position_seconds,
             duration_seconds, completed_at, now),
        )
        conn.commit()
        cur.close()
    return completed_at


# ---------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------


@router.get("/continue")
def get_continue_watching(request: Request, limit: int = 20):
    """Return up to `limit` Continue Watching cards for the signed-in
    user, ONE per show, walking watch_progress newest-first:

      - most recent row for a show is IN PROGRESS → a `kind:"resume"`
        card for that episode (the classic behavior);
      - most recent row is COMPLETED → synthesize a `kind:"next"` card
        for the show's NEXT episode (position 0), so finishing an
        episode at the credits and leaving still gives a one-click way
        to keep going from the hub (2026-09-20). At the show's
        last episode the show just drops off the rail.

    Joined against library_entries so the client can render cards
    without further lookups. The per-show dedupe also means two
    in-progress episodes of one show no longer produce two cards —
    the most recently touched one wins."""
    user_id = _require_user(request)
    limit = max(1, min(int(limit or 20), 100))

    # Player: the rail comes from the MASTER (shared across all TVs).
    # Fall back to the local replica if the master is briefly unreachable.
    if _is_player():
        data = _master_get(f"/watch-progress/continue?limit={limit}")
        if data is not None:
            return data

    # Lazy import: web_playback imports helpers FROM this module, so a
    # top-level import here would be circular.
    from krevon.server.api.web_playback import _next_episode_for

    out = []
    with db_util.connect_db(_db_path()) as conn:
        conn.row_factory = sqlite3.Row   # _next_episode_for needs named access
        cur = conn.cursor()
        # The newest row of EACH show (or each movie / unmatched entry),
        # newest show first. It used to read the newest limit×8 rows and
        # dedupe — a binge trail plus the rows of shows taken off the rail
        # filled that window, so older shows never surfaced and the TV
        # (12 cards → 96 rows) and the web (5 → 40) disagreed
        # (2026-10-11: both showed only one show; two others on the TV only).
        cur.execute(
            """
            SELECT * FROM (
                SELECT wp.entry_uuid,
                       wp.position_seconds,
                       wp.duration_seconds,
                       wp.updated_at,
                       wp.completed_at,
                       le.show_title,
                       le.derived_tag,
                       le.season_number,
                       le.episode_number,
                       le.episode_title,
                       le.episode_still_path,
                       le.tmdb_show_id,
                       le.show_poster_url,
                       le.title,
                       le.duration AS entry_duration,
                       ROW_NUMBER() OVER (
                           PARTITION BY COALESCE(le.derived_tag,
                                                 'uuid:' || wp.entry_uuid)
                           ORDER BY wp.updated_at DESC) AS rn
                  FROM watch_progress wp
                  LEFT JOIN library_entries le ON le.uuid = wp.entry_uuid
                 WHERE wp.user_id = ?)
             WHERE rn = 1
             ORDER BY updated_at DESC
            """,
            (user_id,),
        )
        rows = cur.fetchall()
        # Read-only (release review 2026-11-28): every TV's home screen
        # asks this, and creating the table here made it wait for the
        # write lock a schedule build was holding. No table yet means
        # nothing was dismissed.
        try:
            dismissed = {
                k: _ts(v) for k, v in cur.execute(
                    "SELECT show_key, dismissed_at FROM continue_dismissed "
                    " WHERE user_id = ?", (user_id,))}
        except sqlite3.OperationalError as e:
            if "no such table" not in str(e):
                raise
            dismissed = {}

        seen_shows = set()
        for r in rows:
            if len(out) >= limit:
                break
            derived_tag = r["derived_tag"]
            # Non-show entries (movies, unmatched uuids) key by uuid so
            # they can't collide; shows dedupe by tag.
            show_key = _show_key(derived_tag, r["entry_uuid"])
            if show_key in seen_shows:
                continue
            seen_shows.add(show_key)
            # Taken off the rail, and nothing watched since → stays off.
            gone = dismissed.get(show_key)
            seen = _ts(r["updated_at"])
            if gone is not None and (seen is None or seen <= gone):
                continue

            dur = r["duration_seconds"]
            if dur is None:
                dur = r["entry_duration"]

            if r["completed_at"] is None:
                out.append({
                    "entry_uuid": r["entry_uuid"],
                    "kind": "resume",
                    "position_seconds": float(r["position_seconds"] or 0),
                    "duration_seconds": float(dur) if dur is not None else None,
                    "updated_at": r["updated_at"],
                    "show_title": r["show_title"],
                    "derived_tag": derived_tag,  # for /static/show.html?show=… links
                    "season_number": r["season_number"],
                    "episode_number": r["episode_number"],
                    "episode_title": r["episode_title"],
                    "episode_still_path": r["episode_still_path"],
                    "tmdb_show_id": r["tmdb_show_id"],
                    "show_poster_url": r["show_poster_url"],
                    "title": r["title"],
                })
                continue

            # Completed → "Up next" synthesis (shows only; a completed
            # movie / tagless entry simply drops off the rail).
            if (not derived_tag or r["season_number"] is None
                    or r["episode_number"] is None):
                continue
            nxt = _next_episode_for(conn, r)
            if nxt is None:
                continue    # finished the show's last episode
            # If the next episode has its own progress row: completed →
            # skip (rewatch-of-an-old-episode case — the fresher rows
            # already own this show's slot); in-progress → surface it as
            # a resume card at its saved spot rather than "from the top".
            cur.execute(
                "SELECT position_seconds, duration_seconds, completed_at "
                "  FROM watch_progress WHERE user_id = ? AND entry_uuid = ?",
                (user_id, nxt["uuid"]),
            )
            nrow = cur.fetchone()
            if nrow is not None and nrow["completed_at"] is not None:
                continue
            npos = float(nrow["position_seconds"] or 0) if nrow else 0.0
            ndur = nxt["duration_seconds"]
            if nrow is not None and nrow["duration_seconds"] is not None:
                ndur = float(nrow["duration_seconds"])
            out.append({
                "entry_uuid": nxt["uuid"],
                "kind": "resume" if npos > 0 else "next",
                "position_seconds": npos,
                "duration_seconds": ndur,
                "updated_at": r["updated_at"],   # recency of the finished watch
                "show_title": r["show_title"],
                "derived_tag": derived_tag,
                "season_number": nxt["season_number"],
                "episode_number": nxt["episode_number"],
                "episode_title": nxt["episode_title"],
                "episode_still_path": nxt["episode_still_path"],
                "tmdb_show_id": r["tmdb_show_id"],
                "show_poster_url": r["show_poster_url"],
                "title": nxt["episode_title"],
            })
        cur.close()

    return {"items": out, "generated_at":
            datetime.datetime.now().isoformat(timespec="seconds")}


@router.get("/by-show")
def get_progress_by_show(request: Request):
    """Per-show watch summary for the signed-in user, keyed by
    derived_tag. Powers the Watch hub's quick-resume hover cards +
    poster progress edges (TV Shows admin/watch split, 2026-06-11).

    For each show the user has touched:
      - the most recently updated IN-PROGRESS episode (resume target):
        entry uuid, SxxEyy label, minutes left, percent through
      - how many episodes of the show they've completed

    NOTE: this route must be registered before GET /{entry_uuid}
    below — FastAPI matches in declaration order and "by-show" would
    otherwise be swallowed as an entry uuid.
    """
    user_id = _require_user(request)
    if _is_player():
        data = _master_get("/watch-progress/by-show")
        if data is not None:
            return data
    with db_util.connect_db(_db_path()) as conn:
        cur = conn.cursor()
        # Latest in-progress row per show. SQLite's bare-column +
        # MAX() group semantics deliberately pick the row that owns
        # the max(updated_at).
        cur.execute(
            """
            SELECT le.derived_tag,
                   wp.entry_uuid,
                   wp.position_seconds,
                   COALESCE(wp.duration_seconds, le.duration),
                   le.season_number,
                   le.episode_number,
                   MAX(wp.updated_at)
              FROM watch_progress wp
              JOIN library_entries le ON le.uuid = wp.entry_uuid
             WHERE wp.user_id = ?
               AND wp.completed_at IS NULL
               AND le.derived_tag IS NOT NULL
             GROUP BY le.derived_tag
            """,
            (user_id,),
        )
        in_progress = cur.fetchall()
        cur.execute(
            """
            SELECT le.derived_tag, COUNT(*)
              FROM watch_progress wp
              JOIN library_entries le ON le.uuid = wp.entry_uuid
             WHERE wp.user_id = ?
               AND wp.completed_at IS NOT NULL
               AND le.derived_tag IS NOT NULL
             GROUP BY le.derived_tag
            """,
            (user_id,),
        )
        watched = dict(cur.fetchall())
        cur.close()

    shows = {}
    for tag, entry_uuid, pos, dur, season, episode, _updated in in_progress:
        pos = float(pos or 0)
        dur = float(dur) if dur else 0.0
        label = (
            f"S{int(season):02d}E{int(episode):02d}"
            if season is not None and episode is not None else ""
        )
        shows[tag] = {
            "entry_uuid": entry_uuid,
            "label": label,
            "minutes_left": max(0, round((dur - pos) / 60)) if dur > 0 else 0,
            "progress_pct": round(min(100.0, pos / dur * 100), 1) if dur > 0 else 0,
            "watched_count": int(watched.pop(tag, 0)),
        }
    # Shows with completed episodes but nothing currently in progress
    # still surface their watched count (no resume target).
    for tag, count in watched.items():
        shows[tag] = {
            "entry_uuid": None,
            "label": "",
            "minutes_left": 0,
            "progress_pct": 0,
            "watched_count": int(count),
        }
    return {"shows": shows}


@router.get("/{entry_uuid}")
def get_progress(entry_uuid: str, request: Request):
    """Return the saved position for this user+entry, or zero. The
    web player calls this on episode open to decide whether to show
    a "Resume at MM:SS / Start over" prompt (threshold ~30s)."""
    user_id = _require_user(request)
    if _is_player():
        from urllib.parse import quote
        data = _master_get("/watch-progress/" + quote(entry_uuid, safe=""))
        if data is not None:
            return data
    with db_util.connect_db(_db_path()) as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT position_seconds, duration_seconds, completed_at, "
            "  updated_at FROM watch_progress "
            "WHERE user_id = ? AND entry_uuid = ?",
            (user_id, entry_uuid),
        )
        row = cur.fetchone()
        cur.close()
    if row is None:
        return {
            "entry_uuid": entry_uuid,
            "position_seconds": 0.0,
            "duration_seconds": None,
            "completed_at": None,
            "updated_at": None,
        }
    pos, dur, completed_at, updated_at = row
    return {
        "entry_uuid": entry_uuid,
        "position_seconds": float(pos or 0),
        "duration_seconds": float(dur) if dur is not None else None,
        "completed_at": completed_at,
        "updated_at": updated_at,
    }


@router.post("")
def upsert_progress(body: ProgressUpsertBody, request: Request):
    """Upsert position for (user, entry_uuid). When the position
    crosses 95% of duration the row is marked completed (falls off
    Continue Watching). A rewatch that drops position back below
    95% clears the flag, so the show reappears in the rail."""
    user_id = _require_user(request)
    completed_at = record_progress(
        _db_path(), user_id, body.entry_uuid,
        body.position_seconds, body.duration_seconds,
    )
    return {
        "ok": True,
        "entry_uuid": body.entry_uuid,
        "position_seconds": body.position_seconds,
        "completed_at": completed_at,
    }


class ContinueRemoveBody(BaseModel):
    entry_uuid: str = Field(..., min_length=1)


def remove_from_continue(db_path: str, user_id: str, entry_uuid: str) -> dict:
    """Take the card's show off Continue Watching until it's watched
    again. An unfinished episode's saved spot is dropped too ("mark as
    new", what the × always did); finished episodes keep their
    watched mark."""
    with db_util.connect_db(db_path) as conn:
        cur = conn.cursor()
        ensure_table(cur)
        row = cur.execute("SELECT derived_tag FROM library_entries "
                          " WHERE uuid = ?", (entry_uuid,)).fetchone()
        key = _show_key(row[0] if row else None, entry_uuid)
        cur.execute("DELETE FROM watch_progress WHERE user_id = ? AND "
                    "entry_uuid = ? AND completed_at IS NULL",
                    (user_id, entry_uuid))
        cleared = cur.rowcount
        now = datetime.datetime.now().isoformat(timespec="seconds")
        cur.execute(
            "INSERT INTO continue_dismissed (user_id, show_key, dismissed_at) "
            "VALUES (?, ?, ?) ON CONFLICT(user_id, show_key) DO UPDATE SET "
            "dismissed_at = excluded.dismissed_at", (user_id, key, now))
        conn.commit()
        cur.close()
    return {"ok": True, "entry_uuid": entry_uuid, "show_key": key,
            "cleared_progress": cleared}


@router.post("/continue/remove")
def remove_continue_card(body: ContinueRemoveBody, request: Request):
    """The × on a Continue Watching card / Remove in the TV prompt —
    for a resume card AND an "Up next" one."""
    user_id = _require_user(request)
    if _is_player():
        if _master_remove_from_continue(body.entry_uuid):
            return {"ok": True, "entry_uuid": body.entry_uuid,
                    "forwarded": True}
    return remove_from_continue(_db_path(), user_id, body.entry_uuid)


class BulkMarkBody(BaseModel):
    derived_tag: str = Field(..., min_length=1)
    season: Optional[int] = None
    state: str = Field(..., pattern="^(new|watched)$")


def mark_show(db_path: str, user_id: str, derived_tag: str,
              season: Optional[int], state: str) -> dict:
    """Mark every episode of a show (or one season) new or watched in
    one go (2026-11-21: there was no way to do it other than episode
    by episode).

    new     → the rows are dropped, as "Mark as new" does per episode.
    watched → each episode is completed at its full length. Rows are
              stamped in episode order (the last one newest), so
              Continue Watching offers the episode AFTER what you
              marked ("Up next" S02E01 after marking Season 1) and a
              whole show marked watched drops off the rail."""
    where = "category = 'shows' AND derived_tag = ?"
    args: list = [derived_tag]
    if season is not None:
        where += " AND season_number = ?"
        args.append(int(season))
    with db_util.connect_db(db_path) as conn:
        cur = conn.cursor()
        eps = cur.execute(
            f"SELECT uuid, duration FROM library_entries WHERE {where} "
            "AND uuid IS NOT NULL ORDER BY season_number, episode_number, "
            "realpath", args).fetchall()
        uuids = [e[0] for e in eps]
        if not uuids:
            cur.close()
            return {"ok": True, "episodes": 0, "changed": 0}
        changed = 0
        if state == "new":
            for i in range(0, len(uuids), 500):
                chunk = uuids[i:i + 500]
                cur.execute(
                    "DELETE FROM watch_progress WHERE user_id = ? AND "
                    f"entry_uuid IN ({','.join('?' * len(chunk))})",
                    [user_id] + chunk)
                changed += cur.rowcount
        else:
            done = {r[0] for r in cur.execute(
                "SELECT entry_uuid FROM watch_progress WHERE user_id = ? "
                "AND completed_at IS NOT NULL", (user_id,))}
            todo = [(u, d) for u, d in eps if u not in done]
            base = datetime.datetime.now() - datetime.timedelta(
                seconds=len(todo))
            for i, (u, dur) in enumerate(todo):
                ts = (base + datetime.timedelta(seconds=i + 1)
                      ).isoformat(timespec="seconds")
                pos = float(dur or 0)
                cur.execute(
                    """
                    INSERT INTO watch_progress
                        (user_id, entry_uuid, position_seconds,
                         duration_seconds, completed_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(user_id, entry_uuid) DO UPDATE SET
                        position_seconds = excluded.position_seconds,
                        duration_seconds = COALESCE(
                            excluded.duration_seconds,
                            watch_progress.duration_seconds),
                        completed_at     = excluded.completed_at,
                        updated_at       = excluded.updated_at
                    """,
                    (user_id, u, pos, dur, ts, ts))
                changed += 1
        conn.commit()
        cur.close()
    return {"ok": True, "episodes": len(uuids), "changed": changed}


def _master_mark_show(body: "BulkMarkBody") -> Optional[dict]:
    base = _master_base()
    if not base:
        return None
    try:
        import requests
        r = requests.post(base + "/watch-progress/bulk",
                          json=body.model_dump(), headers=_media_headers(),
                          timeout=15)
        if r.status_code == 200:
            return r.json()
    except Exception as e:  # noqa: BLE001
        _log.debug("watch-progress master bulk failed: %s", e)
    return None


@router.post("/bulk")
def bulk_mark(body: BulkMarkBody, request: Request):
    """Mark all of a show (or one season) new / watched."""
    user_id = _require_user(request)
    if _is_player():
        res = _master_mark_show(body)
        if res is not None:
            return dict(res, forwarded=True)
        raise HTTPException(status_code=503,
                            detail="Couldn't reach the master to save that.")
    return mark_show(_db_path(), user_id, body.derived_tag, body.season,
                     body.state)


@router.delete("/{entry_uuid}")
def delete_progress(entry_uuid: str, request: Request):
    """Drop the row for (user, entry_uuid). Wired to the "Mark as new"
    button on episode cards + the Continue-Watching rail's per-row
    Remove affordance (the on-TV Resume/Start-over/Remove prompt)."""
    user_id = _require_user(request)
    # Player: the row lives on the MASTER (shared) — forward the delete
    # so it actually leaves Continue Watching on every TV + the browser.
    # A local-only delete would be re-synced back on the next pull. Fall
    # back to the local replica if the master is briefly unreachable.
    if _is_player():
        if _master_delete(entry_uuid):
            return {"ok": True, "entry_uuid": entry_uuid, "forwarded": True}
    with db_util.connect_db(_db_path()) as conn:
        cur = conn.cursor()
        cur.execute(
            "DELETE FROM watch_progress "
            "WHERE user_id = ? AND entry_uuid = ?",
            (user_id, entry_uuid),
        )
        deleted = cur.rowcount
        conn.commit()
        cur.close()
    return {"ok": True, "entry_uuid": entry_uuid, "deleted": deleted}
