"""Fetch subtitles from OpenSubtitles and drop them next to the
video as a player-ready sidecar.

Design notes / why it works regardless of how messy filenames are:

  * We NAME the sidecar from the VIDEO file, never from the
    downloaded subtitle: ``<video-base>.<lang>.srt`` in the video's
    own directory. That's exactly the shape media.py's
    `stream_sidecar_subs` recognizes, so the player picks it up with
    zero player changes.
  * We MATCH by strong keys, not the filename: the OpenSubtitles
    moviehash (a hash of the video bytes — exact cut, frame-accurate
    sync) plus the TMDB id (+ season/episode for TV) we already have
    in the library DB. Filename variance never enters the matching.

Gate (rule): only fetch when the file has NO subtitle at
all — neither a sidecar (any SUBTITLE_EXTENSIONS file matching the
basename) nor an embedded subtitle stream. Never overwrite an
existing sidecar.

OpenSubtitles REST (api.opensubtitles.com/api/v1): Krevon's own Api-Key
(APP_API_KEY, or the owner's own key if they entered one) and the
owner's own OpenSubtitles account (its tier governs the download quota). Login → Bearer token (cached) → /subtitles search →
/download → fetch link. Requires a custom User-Agent (default UAs
are rejected). This module is pure logic — the library API layer
owns config + the DB lookups + the endpoints, mirroring
episode_still_gen.
"""
from __future__ import annotations

import logging
import os
import struct
import subprocess
import threading
import time
from typing import Any, Dict, List, Optional, Set

from krevon import __version__ as _KREVON_VERSION

_log = logging.getLogger("Krevon.subtitle_fetch")

# Mirror media.py SUBTITLE_EXTENSIONS so "already has a sidecar"
# means the same thing the player's sidecar matcher means.
_SIDECAR_EXTS = (".srt", ".vtt", ".ass", ".ssa", ".sub")
_OS_BASE = "https://api.opensubtitles.com/api/v1"
# "<app> v<version>", the form OpenSubtitles' API guide asks for.
_UA = f"Krevon v{_KREVON_VERSION}"

# Krevon's own OpenSubtitles API key (2026-12-03). OpenSubtitles' terms for
# integrators: one key per application, an application must not make its
# users create a key, and each household signs in with its own OpenSubtitles
# account (a free one is enough; downloads count against that account). On
# a free key the credit "Subtitles provided by OpenSubtitles.com" is shown
# where subtitles are fetched. An application key is meant to ship inside
# the application; it identifies Krevon, not anyone's account.
APP_API_KEY = "SW9YiMmvBjZis9GkKcGWhXUgVkwNO9h4"


def api_key_for(own_key: str) -> str:
    """The Api-Key to send: the owner's own key if they entered one (a key
    a person made for their own use is allowed), else Krevon's."""
    return (own_key or "").strip() or APP_API_KEY


# ---- OpenSubtitles moviehash (OSDb) ----------------------------------

def osdb_hash(path: str) -> Optional[str]:
    """64-bit OpenSubtitles moviehash: filesize + first/last 64 KiB
    summed as little-endian int64s. None if the file is too small or
    unreadable."""
    try:
        fmt = "<q"
        bs = struct.calcsize(fmt)
        size = os.path.getsize(path)
        if size < 65536 * 2:
            return None
        h = size
        with open(path, "rb") as f:
            for _ in range(65536 // bs):
                (val,) = struct.unpack(fmt, f.read(bs))
                h = (h + val) & 0xFFFFFFFFFFFFFFFF
            f.seek(max(0, size - 65536), 0)
            for _ in range(65536 // bs):
                (val,) = struct.unpack(fmt, f.read(bs))
                h = (h + val) & 0xFFFFFFFFFFFFFFFF
        return f"{h:016x}"
    except Exception as e:  # noqa: BLE001
        _log.debug("osdb_hash failed for %s: %s", path, e)
        return None


# ---- "already has subtitles?" detection ------------------------------

def _sidecar_present(realpath: str) -> bool:
    """True if a subtitle sidecar matching the video basename exists
    (exact `Foo.srt` or lang-tagged `Foo.en.srt`)."""
    directory = os.path.dirname(realpath)
    base = os.path.splitext(os.path.basename(realpath))[0]
    try:
        for entry in os.listdir(directory):
            if entry.startswith("."):
                continue
            eb, ext = os.path.splitext(entry)
            if ext.lower() not in _SIDECAR_EXTS:
                continue
            if not os.path.isfile(os.path.join(directory, entry)):
                continue
            if eb == base or eb.startswith(base + "."):
                return True
    except OSError:
        pass
    return False


def _embedded_sub_present(realpath: str) -> bool:
    """True if ffprobe reports at least one subtitle stream (any kind,
    including image-based PGS/VOBSUB). Legacy semantics — kept for
    callers that want "literally any sub stream"."""
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "s",
             "-show_entries", "stream=index", "-of", "csv=p=0",
             realpath],
            capture_output=True, text=True, timeout=30)
        return bool((r.stdout or "").strip())
    except Exception as e:  # noqa: BLE001
        _log.debug("ffprobe subtitle probe failed for %s: %s",
                   realpath, e)
        return False


# Text-based subtitle codecs ffmpeg/the player can use directly.
# Image-based subs (PGS, VOBSUB, DVB) are NOT in this set — they
# require OCR to surface, so for the purposes of "does this file
# need an online fetch?" we treat them as no-subs.
_TEXT_SUB_CODECS = frozenset({
    "subrip", "srt", "ass", "ssa", "mov_text", "webvtt", "text",
})


def _embedded_text_sub_present(realpath: str) -> bool:
    """True if ffprobe finds a TEXT-based subtitle stream (mov_text,
    SRT in mkv, ASS, etc.). Image-only streams (PGS/VOBSUB) return
    False — they're not player-pickable without OCR."""
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "s",
             "-show_entries", "stream=codec_name",
             "-of", "default=noprint_wrappers=1:nokey=1", realpath],
            capture_output=True, text=True, timeout=30)
        if r.returncode != 0:
            return False
        for line in (r.stdout or "").splitlines():
            if line.strip().lower() in _TEXT_SUB_CODECS:
                return True
        return False
    except Exception as e:  # noqa: BLE001
        _log.debug("ffprobe text-sub probe failed for %s: %s",
                   realpath, e)
        return False


def has_any_subtitle(realpath: str) -> bool:
    """Legacy gate: skip if the file already has subtitles in ANY
    form (sidecar OR embedded stream of any kind). Kept for callers
    that intentionally want the broadest definition (UI badges,
    operator-triggered single-file fetches that just want to confirm
    'no subs anywhere')."""
    return _sidecar_present(realpath) or _embedded_sub_present(realpath)


def has_player_pickable_subtitle(realpath: str) -> bool:
    """Tighter gate used by the auto-fetch agent: True only when the
    file has subs the player can render WITHOUT OCR — sidecar or
    text-embedded. Image-only-sub files (PGS, VOBSUB) return False
    so the fetch agent attempts OpenSubtitles for them; text subs
    from OpenSubtitles are higher quality than what OCR can produce,
    so we want fetch to try first. OCR is the fallback when
    OpenSubtitles has no match."""
    return _sidecar_present(realpath) or _embedded_text_sub_present(realpath)


def sidecar_present_cached(realpath: str, dir_cache: Dict[str, list]) -> bool:
    """Fast sidecar check for list views: one os.listdir per
    directory, cached in `dir_cache` (pass the same dict across a
    whole show/library so each season folder is scanned once).
    No ffprobe — sidecar-only (the kind we fetch/upload)."""
    directory = os.path.dirname(realpath)
    base = os.path.splitext(os.path.basename(realpath))[0]
    if directory not in dir_cache:
        try:
            dir_cache[directory] = os.listdir(directory)
        except OSError:
            dir_cache[directory] = []
    for entry in dir_cache[directory]:
        if entry.startswith("."):
            continue
        eb, ext = os.path.splitext(entry)
        if ext.lower() not in _SIDECAR_EXTS:
            continue
        if eb == base or eb.startswith(base + "."):
            return True
    return False


def subtitle_status(realpath: str) -> Dict[str, Any]:
    """Per-file truth for the modal: sidecar filenames + whether an
    embedded subtitle stream exists (one ffprobe — fine for a single
    file)."""
    directory = os.path.dirname(realpath)
    base = os.path.splitext(os.path.basename(realpath))[0]
    sidecars = []
    try:
        for entry in os.listdir(directory):
            if entry.startswith("."):
                continue
            eb, ext = os.path.splitext(entry)
            if ext.lower() not in _SIDECAR_EXTS:
                continue
            if not os.path.isfile(os.path.join(directory, entry)):
                continue
            if eb == base or eb.startswith(base + "."):
                sidecars.append(entry)
    except OSError:
        pass
    embedded = _embedded_sub_present(realpath)
    return {"sidecars": sidecars, "embedded": embedded,
            "has_any": bool(sidecars) or embedded}


# ---- OpenSubtitles client --------------------------------------------

class OpenSubtitlesError(Exception):
    pass


class OpenSubtitlesQuotaError(OpenSubtitlesError):
    """The account's daily download quota is used up (HTTP 406)."""


class OpenSubtitlesRateLimited(OpenSubtitlesError):
    """The /login limiter is hot. `fresh` = this attempt actually hit
    the API and CREATED the cooldown; False = we bounced off our own
    persisted cooldown without touching the network (the agent logs
    those quietly — one warning per incident, not one per tick)."""

    def __init__(self, msg: str, fresh: bool = True):
        super().__init__(msg)
        self.fresh = fresh


class OpenSubtitlesConfigError(OpenSubtitlesError):
    """OpenSubtitles refuses this configuration (bad API key or
    credentials). Retrying can't help until the operator changes the
    settings, so callers stop and the Features page shows the reason."""


_REJECT_CACHE = "runtime/opensubtitles_rejected.json"


def _key_fp(*parts: str) -> str:
    import hashlib
    return hashlib.sha256("|".join((p or "").strip() for p in parts)
                          .encode()).hexdigest()[:12]


def config_problem(api_key: str, username: str = "",
                   password: str = "") -> Optional[str]:
    """Why OpenSubtitles is currently refusing these settings, or None.
    A refusal is remembered against a fingerprint of the credentials:
    one with an expiry (a 403, which has also been OpenSubtitles-side
    trouble for long-working accounts) lapses so login is retried; one
    without (a 401, wrong password) holds until the settings change."""
    import json
    try:
        with open(_REJECT_CACHE, "r", encoding="utf-8") as f:
            rej = json.load(f) or {}
    except (OSError, ValueError):
        return None
    if rej.get("key_fp") != _key_fp(api_key, username, password):
        return None
    until = rej.get("until")
    if until is not None and time.time() >= float(until):
        return None
    return rej.get("message")


def _remember_rejection(creds: tuple, message: str,
                        until: Optional[float] = None) -> None:
    import json
    try:
        os.makedirs(os.path.dirname(_REJECT_CACHE) or ".", exist_ok=True)
        with open(_REJECT_CACHE, "w", encoding="utf-8", newline="\n") as f:
            json.dump({"key_fp": _key_fp(*creds), "message": message,
                       "at": time.time(), "until": until}, f)
    except OSError:
        pass


def _clear_rejection() -> None:
    try:
        os.remove(_REJECT_CACHE)
    except OSError:
        pass


class OpenSubtitlesClient:
    """Minimal opensubtitles.com REST client. One instance per
    fetch pass — caches the login token."""

    def __init__(self, api_key: str, username: str, password: str):
        self.api_key = (api_key or "").strip()
        self.username = (username or "").strip()
        self.password = (password or "").strip()
        self._token: Optional[str] = None
        self._token_at = 0.0
        # VIP accounts get a faster endpoint back from /login
        # (vip-api.opensubtitles.com) with higher rate limits — use
        # it for search/download once login tells us.
        self._base = _OS_BASE

    def _headers(self, auth: bool = False) -> Dict[str, str]:
        h = {
            "Api-Key": self.api_key,
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": _UA,
        }
        if auth and self._token:
            h["Authorization"] = f"Bearer {self._token}"
        return h

    # OpenSubtitles tokens last ~24h. Every fetch creates a fresh
    # client (new request/thread), so logging in per-fetch hammers
    # the /login limiter (429 "rate-limited on login") long before
    # the download quota matters — esp. during a bulk pass. Persist
    # the token + VIP base to disk and reuse it for ~23h; only
    # re-login when missing/expired/rejected.
    _TOKEN_CACHE = "runtime/opensubtitles_token.json"
    _TOKEN_TTL = 23 * 60 * 60

    # Login-limiter backoff (2026-09-28). The token cache only helps
    # once a login SUCCEEDS — if the very first logins 429, the agent
    # used to retry every 10-20 minutes, which re-heats a limiter
    # that needs a longer cooldown, so it could stay stuck for a
    # whole day (it did). On a 429 we persist an escalating cooldown
    # (45m, 90m, 3h, capped 6h) and refuse to touch /login until it
    # expires; a successful login clears it.
    _BACKOFF_CACHE = "runtime/opensubtitles_login_backoff.json"
    _BACKOFF_BASE_S = 45 * 60
    _BACKOFF_MAX_S = 6 * 60 * 60

    def _read_backoff(self) -> dict:
        import json
        try:
            with open(self._BACKOFF_CACHE, "r", encoding="utf-8") as f:
                return json.load(f) or {}
        except (OSError, ValueError):
            return {}

    def _write_backoff(self, count: int, until: float) -> None:
        import json
        import os as _os
        try:
            _os.makedirs(_os.path.dirname(self._BACKOFF_CACHE) or ".",
                         exist_ok=True)
            with open(self._BACKOFF_CACHE, "w", encoding="utf-8", newline="\n") as f:
                json.dump({"count": count, "until": until}, f)
        except OSError:
            pass

    def _clear_backoff(self) -> None:
        import os as _os
        try:
            _os.remove(self._BACKOFF_CACHE)
        except OSError:
            pass

    def _load_cached_token(self) -> bool:
        import json
        try:
            with open(self._TOKEN_CACHE, "r", encoding="utf-8") as f:
                c = json.load(f)
        except (OSError, ValueError):
            return False
        if c.get("user") != self.username:
            return False
        if (time.time() - float(c.get("at") or 0)) >= self._TOKEN_TTL:
            return False
        self._token = c.get("token") or None
        if c.get("base"):
            self._base = c["base"]
        return bool(self._token)

    def _save_cached_token(self) -> None:
        import json
        import os as _os
        import tempfile
        try:
            _os.makedirs(_os.path.dirname(self._TOKEN_CACHE) or ".",
                         exist_ok=True)
            fd, tmp = tempfile.mkstemp(
                dir=_os.path.dirname(self._TOKEN_CACHE) or ".")
            with _os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
                json.dump({"user": self.username, "token": self._token,
                           "base": self._base, "at": time.time()}, f)
            _os.replace(tmp, self._TOKEN_CACHE)
            try:
                _os.chmod(self._TOKEN_CACHE, 0o600)
            except OSError:
                pass
        except OSError as e:
            _log.debug("could not cache OS token: %s", e)

    def invalidate_token(self) -> None:
        """Drop the cached token (call on a 401 from search/download
        so the next call re-logs-in once)."""
        self._token = None
        try:
            import os as _os
            _os.remove(self._TOKEN_CACHE)
        except OSError:
            pass

    def login(self) -> None:
        if not (self.api_key and self.username and self.password):
            raise OpenSubtitlesError(
                "OpenSubtitles not configured (need api_key + username "
                "+ password in the Subtitles settings).")
        if self._token and (time.time() - self._token_at) < self._TOKEN_TTL:
            return
        # A key that can't work never reaches the network — hammering
        # /login with it is what trips the per-second limiter.
        problem = config_problem(self.api_key, self.username,
                                 self.password)
        if problem:
            raise OpenSubtitlesConfigError(problem)
        # Reuse a disk-cached token across processes/requests so we
        # don't hit the login rate limiter.
        if self._load_cached_token():
            self._token_at = time.time()
            return
        # Respect our own persisted cooldown BEFORE touching /login —
        # retrying into a hot limiter is what keeps it hot.
        bo = self._read_backoff()
        now = time.time()
        if float(bo.get("until") or 0) > now:
            until_s = time.strftime(
                "%H:%M", time.localtime(float(bo["until"])))
            raise OpenSubtitlesRateLimited(
                f"OpenSubtitles login cooling down until {until_s} "
                f"(limiter attempt #{int(bo.get('count') or 1)}); "
                "no request sent.", fresh=False)
        import requests as _rq
        r = _rq.post(_OS_BASE + "/login",
                     json={"username": self.username,
                           "password": self.password},
                     headers=self._headers(), timeout=15)
        if r.status_code == 401:
            msg = "OpenSubtitles rejected the username or password."
            _remember_rejection(
                (self.api_key, self.username, self.password), msg)
            raise OpenSubtitlesConfigError(msg)
        if r.status_code == 403:
            count = int(bo.get("count") or 0) + 1
            until = now + min(self._BACKOFF_BASE_S * (2 ** (count - 1)),
                              self._BACKOFF_MAX_S)
            self._write_backoff(count, until)
            msg = ("OpenSubtitles is refusing this API key (\"You cannot "
                   "consume this service\"); retrying at "
                   + time.strftime("%H:%M", time.localtime(until))
                   + ". If it persists, check the API consumer on "
                   "opensubtitles.com.")
            _remember_rejection(
                (self.api_key, self.username, self.password), msg, until)
            raise OpenSubtitlesConfigError(msg)
        if r.status_code == 429:
            count = int(bo.get("count") or 0) + 1
            delay = min(self._BACKOFF_BASE_S * (2 ** (count - 1)),
                        self._BACKOFF_MAX_S)
            until = now + delay
            self._write_backoff(count, until)
            until_s = time.strftime("%H:%M", time.localtime(until))
            raise OpenSubtitlesRateLimited(
                "OpenSubtitles rate-limited on login (attempt "
                f"#{count}) — backing off until {until_s} so the "
                "limiter can actually cool; a successful login then "
                "caches its token for ~23h.", fresh=True)
        r.raise_for_status()
        body = r.json() or {}
        self._token = body.get("token")
        self._token_at = time.time()
        if not self._token:
            raise OpenSubtitlesError("OpenSubtitles login returned no token.")
        self._clear_backoff()
        _clear_rejection()
        # VIP/preferred endpoint, e.g. "vip-api.opensubtitles.com".
        bu = (body.get("base_url") or "").strip()
        if bu:
            host = bu.replace("https://", "").replace("http://", "").strip("/")
            if host:
                self._base = f"https://{host}/api/v1"
        self._save_cached_token()

    def _do_search(self, params: Dict[str, Any],
                   _retried: bool = False) -> List[Dict[str, Any]]:
        import requests as _rq
        # Send the Bearer token on search too: the VIP endpoint
        # (vip-api.opensubtitles.com, handed back by /login) rejects
        # an Api-Key-only search with 401. caller did login() first.
        for attempt in range(4):
            r = _rq.get(self._base + "/subtitles", params=params,
                        headers=self._headers(auth=True), timeout=20)
            if r.status_code != 429 or attempt == 3:
                break
            time.sleep(self._retry_after(r))
        if r.status_code in (401, 403):
            # A cached token can go stale before TTL — drop it and
            # re-login ONCE, then retry. Prevents a poisoned cache
            # from failing every fetch.
            if not _retried:
                self.invalidate_token()
                self.login()
                return self._do_search(params, _retried=True)
            raise OpenSubtitlesError(
                "OpenSubtitles rejected the search (401/403). The "
                "Api-Key or account token was not accepted.")
        if r.status_code == 429:
            raise OpenSubtitlesError("OpenSubtitles search rate-limited.")
        r.raise_for_status()
        return (r.json() or {}).get("data") or []

    def search(self, *, language: str, moviehash: Optional[str],
               tmdb_id: Optional[int], parent_tmdb_id: Optional[int],
               season: Optional[int], episode: Optional[int],
               is_movie: bool, query: Optional[str] = None,
               year: Optional[int] = None) -> List[Dict[str, Any]]:
        """Primary match: moviehash + ids (best sync). Fallback: title
        query (+ year for movies, + S/E for episodes). Movies have no
        tmdb id in our DB, so without the query fallback a fresh rip
        whose exact hash isn't on OpenSubtitles returns NOTHING even
        though subs exist (the Dracula 2025 case)."""
        kind = "movie" if is_movie else "episode"

        # 1) Strong-key search (hash / ids) if we have any.
        primary: Dict[str, Any] = {"languages": language, "type": kind}
        if moviehash:
            primary["moviehash"] = moviehash
        if is_movie and tmdb_id:
            primary["tmdb_id"] = tmdb_id
        if not is_movie:
            if parent_tmdb_id:
                primary["parent_tmdb_id"] = parent_tmdb_id
            if season is not None:
                primary["season_number"] = season
            if episode is not None:
                primary["episode_number"] = episode
        has_strong = bool(moviehash or tmdb_id or parent_tmdb_id)
        results: List[Dict[str, Any]] = []
        if has_strong:
            results = self._do_search(primary)
        if results:
            return results

        # 2) Title fallback — only if the strong search found nothing.
        q = (query or "").strip()
        if not q:
            return results
        fb: Dict[str, Any] = {"languages": language, "type": kind,
                              "query": q}
        # NOTE: deliberately do NOT send `year` as a filter for
        # movies. OpenSubtitles' year often disagrees with TMDB's by
        # one (festival vs wide release, region) — e.g. Heathers is
        # 1988 on OS, 1989 on TMDB — and a hard year filter returns
        # ZERO. We instead rank by year-proximity in _pick so a
        # ±1 mismatch still matches but a wrong same-named remake
        # doesn't win.
        if not is_movie:
            if season is not None:
                fb["season_number"] = season
            if episode is not None:
                fb["episode_number"] = episode
        # A title search matches loosely: 'Care Bears' S2E7 came back as
        # 'The Bear' S2E7 and Care Bears aired with kitchen-drama subs.
        # Only results that ARE this show/movie count.
        return [r for r in self._do_search(fb) if _same_title(r, q)]

    @staticmethod
    def _rank(results: List[Dict[str, Any]],
              prefer_year: Optional[int] = None
              ) -> List[Dict[str, Any]]:
        """Candidates that have a downloadable file_id, best first:
        exact moviehash match, then (when we know the title's year) a
        feature year within ±1, then most downloaded, then highest
        rated. Returns the whole ordered list so the caller can fall
        through to the next one when a download yields an empty body
        (the most-popular upload is sometimes dead — the NeverEnding
        Story II case)."""
        def score(item):
            a = item.get("attributes") or {}
            yr_ok = 0
            if prefer_year:
                try:
                    fy = int((a.get("feature_details") or {}).get("year") or 0)
                    yr_ok = 1 if fy and abs(fy - prefer_year) <= 1 else 0
                except (TypeError, ValueError):
                    yr_ok = 0
            return (
                1 if a.get("moviehash_match") else 0,
                yr_ok,
                a.get("download_count") or 0,
                a.get("ratings") or 0,
            )
        ranked = sorted(results, key=score, reverse=True)
        return [
            it for it in ranked
            if ((it.get("attributes") or {}).get("files") or [{}])[0]
            .get("file_id")
        ]

    @classmethod
    def _pick(cls, results: List[Dict[str, Any]],
              prefer_year: Optional[int] = None
              ) -> Optional[Dict[str, Any]]:
        ranked = cls._rank(results, prefer_year)
        return ranked[0] if ranked else None

    @staticmethod
    def _retry_after(r) -> float:
        """Seconds OpenSubtitles asks us to wait after a 429."""
        for h in ("Retry-After", "ratelimit-reset", "X-RateLimit-Reset"):
            try:
                v = float(r.headers.get(h) or 0)
            except (TypeError, ValueError):
                v = 0
            if v > 0:
                return min(15.0, v)
        return 2.0

    def download_link(self, file_id: int,
                      _retried: bool = False) -> Dict[str, Any]:
        """A download link for one subtitle file.

        2026-10-01: every 406 AND 429 used to read as "quota reached",
        and a cached token OpenSubtitles had revoked was reused for up
        to 23 h — so a VIP account (1,000 downloads/day, 990 left) sat
        "out of quota" all day and 146 verified episodes were never
        tried. Now: a 429 (too many requests per second) waits as
        asked and retries; a rejected token re-logs-in once; only 406
        is the daily quota."""
        import requests as _rq
        self.login()
        for attempt in range(4):
            r = _rq.post(self._base + "/download",
                         json={"file_id": file_id},
                         headers=self._headers(auth=True), timeout=20)
            if r.status_code != 429 or attempt == 3:
                break
            time.sleep(self._retry_after(r))
        if r.status_code in (401, 403) and not _retried:
            self.invalidate_token()
            self.login()
            return self.download_link(file_id, _retried=True)
        if r.status_code == 406:
            raise OpenSubtitlesQuotaError(
                "OpenSubtitles daily download quota reached for this "
                "account — it resets at midnight UTC.")
        if r.status_code == 429:
            raise OpenSubtitlesError(
                "OpenSubtitles is rate-limiting downloads (too many "
                "requests per second) — not the daily quota; try again "
                "shortly.")
        r.raise_for_status()
        return r.json() or {}

    def fetch_bytes(self, url: str) -> bytes:
        import requests as _rq
        r = _rq.get(url, headers={"User-Agent": _UA}, timeout=30)
        r.raise_for_status()
        return r.content


def _norm_title(t: Optional[str]) -> str:
    import re as _re
    t = (t or "").lower().replace("&", "and")
    t = _re.sub(r"[^a-z0-9]+", " ", t).strip()
    return _re.sub(r"^(the|a|an) ", "", t)


def _same_title(item: Dict[str, Any], query: str) -> bool:
    """The search result is the show/movie we asked for (its title, or
    its title before a ':' subtitle, equals the query)."""
    fd = ((item.get("attributes") or {}).get("feature_details") or {})
    want = _norm_title(query)
    for t in (fd.get("parent_title"), fd.get("title"), fd.get("movie_name")):
        if t and want in (_norm_title(t), _norm_title(str(t).split(":")[0])):
            return True
    return False


def _episode_title_of(item: Dict[str, Any]) -> Optional[str]:
    """The episode title OpenSubtitles files this upload under, or None
    when it has none worth comparing ("Episode #1.10", bare numbers)."""
    import re as _re
    fd = ((item.get("attributes") or {}).get("feature_details") or {})
    t = (fd.get("title") or "").strip()
    if not t or _re.fullmatch(r"(episode|ep)?\s*#?\s*[\d.\s]*", t, _re.I):
        return None
    return t


_PART_NUMBER = {"i": "1", "ii": "2", "iii": "3", "iv": "4", "v": "5",
                "vi": "6", "vii": "7", "viii": "8", "ix": "9", "x": "10",
                "one": "1", "two": "2", "three": "3", "four": "4",
                "five": "5", "six": "6", "seven": "7", "eight": "8",
                "nine": "9", "ten": "10"}


def _titles_match(a: Optional[str], b: Optional[str]) -> bool:
    """Same episode title, forgiving punctuation / 'Part 2' vs '(2)' /
    tiny spelling drift — never a mere containment (a part number is a
    different episode)."""
    import difflib as _dl
    import re as _re

    def norm(t):
        # "Part II", "Part Two", "Pt. 2", a trailing "II" and "(2)" all
        # become the bare number, so the part numbers are COMPARED: on
        # letters alone "Chain of Command, Part I" is 97% the same as
        # "Part II" and passed as spelling drift, while TMDB's "(1)"
        # never matched IMDb's "Part I" at all (review 2026-10-03).
        t = _norm_title(t)
        t = _re.sub(r"\b(?:part|pt)\s+(\w+)",
                    lambda m: _PART_NUMBER.get(m.group(1), m.group(1)), t)
        t = _re.sub(r"\s(i{1,3}|iv|vi{0,3}|ix|x)$",
                    lambda m: " " + _PART_NUMBER[m.group(1)], t)
        return _re.sub(r"\s+", " ", t).strip()
    na, nb = norm(a), norm(b)
    if not na or not nb:
        return False
    if na == nb:
        return True
    if _re.findall(r"\d+", na) != _re.findall(r"\d+", nb):
        return False
    return _dl.SequenceMatcher(None, na, nb).ratio() >= 0.9


def _trusted_without_dialogue(cand: Dict[str, Any],
                              want: Optional[str]) -> bool:
    """May this upload be used when the dialogue check can't run (no
    transcript, a transcript in another language, too little speech)?
    Only when OpenSubtitles synced it to this exact file, or files it
    under our episode's own title."""
    if (cand.get("attributes") or {}).get("moviehash_match"):
        return True
    return bool(want) and _titles_match(_episode_title_of(cand), want)


def _file_size(realpath: str) -> int:
    try:
        return int(os.path.getsize(realpath))
    except OSError:
        return 0


def _rejects_conn():
    from krevon.content_verify import _conn
    conn = _conn()
    conn.execute(
        "CREATE TABLE IF NOT EXISTS subtitle_rejects ("
        " path TEXT NOT NULL, language TEXT NOT NULL, "
        " file_id INTEGER NOT NULL, size INTEGER NOT NULL DEFAULT 0, "
        " PRIMARY KEY (path, language, file_id))")
    return conn


def rejected_file_ids(realpath: str, lang: str) -> set:
    """Uploads already downloaded for this file and found to be another
    episode's. Without the memory, the monthly recheck of a transcript-
    written subtitle downloaded the same three wrong uploads every month
    (review 2026-10-03). Tied to the file's size: a replaced file starts
    clean."""
    try:
        conn = _rejects_conn()
        try:
            return {int(r[0]) for r in conn.execute(
                "SELECT file_id FROM subtitle_rejects WHERE path = ? AND "
                "language = ? AND size = ?",
                (realpath, lang, _file_size(realpath)))}
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 — no store: nothing remembered
        return set()


def note_rejected(realpath: str, lang: str, file_id: int) -> None:
    try:
        conn = _rejects_conn()
        try:
            conn.execute(
                "INSERT OR REPLACE INTO subtitle_rejects "
                "(path, language, file_id, size) VALUES (?, ?, ?, ?)",
                (realpath, lang, int(file_id), _file_size(realpath)))
            conn.commit()
        finally:
            conn.close()
    except Exception:  # noqa: BLE001
        pass


def _library_episode_title(realpath: str) -> Optional[str]:
    try:
        from krevon.content_verify import _conn
        conn = _conn()
        try:
            r = conn.execute("SELECT episode_title FROM library_entries "
                             "WHERE realpath = ?", (realpath,)).fetchone()
        finally:
            conn.close()
    except Exception:  # noqa: BLE001
        return None
    t = (r[0] if r else None) or None
    if t and _episode_title_of({"attributes": {"feature_details": {"title": t}}}):
        return t
    return None


#: Season-wide title lookup reads at most this many result pages.
TITLE_SEARCH_PAGES = 5


def _title_guard(client, ranked: List[Dict[str, Any]], want: Optional[str],
                 *, language: str, parent_tmdb_id: Optional[int],
                 season: Optional[int]) -> List[Dict[str, Any]]:
    """Keep only uploads OpenSubtitles files under OUR episode's title —
    decided from the search results, before a download is spent.
    OpenSubtitles numbers some seasons the IMDb way (Stargate SG-1 S1,
    Sanford and Son S6: a different episode sits at the same S/E), so
    when the S/E search's titled results are all another episode, the
    season is searched for ours by title. Results without titles keep
    today's path (the dialogue check after download still applies);
    titled results that never match mean: don't download at all."""
    if not want or not ranked:
        return ranked
    titled = [c for c in ranked if _episode_title_of(c)]
    if not titled:
        return ranked
    # An upload synced to THIS exact file (moviehash) is trusted whatever
    # title it's filed under.
    same = [c for c in ranked
            if (c.get("attributes") or {}).get("moviehash_match")
            or _titles_match(_episode_title_of(c), want)]
    if same:
        return same
    if not parent_tmdb_id or season is None:
        return []
    found: List[Dict[str, Any]] = []
    for page in range(1, TITLE_SEARCH_PAGES + 1):
        data = client._do_search({
            "languages": language, "type": "episode",
            "parent_tmdb_id": parent_tmdb_id, "season_number": season,
            "page": page})
        if not data:
            break
        found += [c for c in data
                  if _titles_match(_episode_title_of(c), want)]
        if found:
            break
    if found:
        _log.info("subtitle fetch: '%s' is filed under another number on "
                  "OpenSubtitles — matched it by title", want)
    return client._rank(found)


_NAME_STOP = set("""What This That There They Well When Where Your Come Just Maybe
Look Then Have Okay Yeah Please Thank Nothing Tell Know Right Because Here Listen
Sorry Never Good Hello Wait Stop With From About After Before Some Does Will Would
Could Should Those These Every Nobody Something Anything Everything Everyone
Somebody Really Thanks Great Gonna Gotta Mister Alright""".split())


_LANG3 = {"eng": "en", "fre": "fr", "fra": "fr", "ger": "de", "deu": "de",
          "spa": "es", "ita": "it", "por": "pt", "jpn": "ja", "dut": "nl",
          "nld": "nl", "swe": "sv", "rus": "ru", "chi": "zh", "zho": "zh"}


def lang2(code: Optional[str]) -> str:
    """'eng' / 'en' / 'EN' → 'en' — one form to compare languages in."""
    c = (code or "").strip().lower()
    return _LANG3.get(c, c[:2])


def matches_dialogue(realpath: str, blob: bytes,
                     lang: Optional[str] = None) -> Optional[bool]:
    """Does a downloaded .srt belong to this file? Checked against the
    file's own Whisper transcript when there is one (None when there
    isn't — nothing to check against). Right subtitles share most
    3-word phrases with the dialogue; a translated/fan subtitle of the
    right episode may not, but names the same characters. Subtitles for
    another episode or show (MSW 'Magnum on Ice' got a different
    episode's; Care Bears got 'The Bear') do neither."""
    import json as _json
    import re as _re
    from collections import Counter as _Counter
    try:
        from krevon.content_verify import _conn
        conn = _conn()
        try:
            r = conn.execute(
                "SELECT json_path, language FROM transcripts_index WHERE "
                "path = ? AND status = 'ok'", (realpath,)).fetchone()
            if not r or not r[0]:
                return None
            # An English subtitle can't be judged against a French
            # transcript (a French film, a dub on the first audio
            # track): every right subtitle would look like another
            # episode's (review 2026-10-01).
            if lang and r[1] and lang2(lang) != lang2(r[1]):
                return None
            siblings = conn.execute(
                "SELECT t.json_path FROM transcripts_index t JOIN "
                "library_entries le ON le.realpath = t.path WHERE "
                "t.status = 'ok' AND t.path != ? AND le.derived_tag = "
                "(SELECT derived_tag FROM library_entries WHERE realpath "
                "= ?) AND (t.language IS NULL OR t.language = ?)",
                (realpath, realpath, r[1])).fetchall()
        finally:
            conn.close()
        with open(r[0]) as fh:
            d = _json.load(fh)
    except Exception:  # noqa: BLE001 — no transcript store: can't tell
        return None
    segs = d.get("segments", []) if isinstance(d, dict) else d
    dialogue = " ".join(x.get("text", "") for x in segs)
    text = _re.sub(r"\d+\s*\n\d\d:\d\d:\d\d[,.]\d+ --> .*\n", " ",
                   blob.decode("utf-8", errors="ignore"))

    def tri(t):
        w = _re.findall(r"[a-z']+", t.lower())
        return {" ".join(w[i:i + 3]) for i in range(len(w) - 2)}
    S, T = tri(text), tri(dialogue)
    if len(S) < 200 or len(T) < 200:
        return None
    share = len(S & T) / len(S)
    # Another episode of the same show clearly owns it: the nightly
    # repair would move it there and the fetcher would download it back
    # here the next day, for ever. Same bands as subtitle_repair
    # (suspect under 0.30, owned at 0.40+).
    if share < 0.30 and _owned_elsewhere(S, share, siblings):
        return False
    if share >= 0.2:
        return True
    # Next to no shared phrasing is another episode, whatever names it
    # mentions: a show's regulars are in every episode's subtitles (I
    # Love Lucy, Married with Children, Cheers kept getting the episode
    # next door, 1-4% shared). Right-episode fan wording shares 11-30%.
    if share < 0.10:
        return False
    top = [w for w, _ in _Counter(
        w for w in _re.findall(r"\b[A-Z][a-z]{3,}\b", text)
        if w not in _NAME_STOP).most_common(15)]
    low = dialogue.lower()
    return sum(1 for w in top if w.lower() in low) / max(1, len(top)) >= 0.5


def _owned_elsewhere(S: set, own: float, siblings) -> bool:
    import json as _json
    import re as _re
    for (jp,) in siblings:
        try:
            with open(jp) as fh:
                d = _json.load(fh)
        except (OSError, ValueError):
            continue
        segs = d.get("segments", []) if isinstance(d, dict) else d
        w = _re.findall(r"[a-z']+", " ".join(
            x.get("text", "") for x in segs).lower())
        T = {" ".join(w[i:i + 3]) for i in range(len(w) - 2)}
        r = len(S & T) / len(S)
        if r >= 0.40 and r > own:
            return True
    return False


# ---- High-level: fetch one file's subtitles --------------------------

def sidecar_path(realpath: str, lang: str) -> str:
    """`<video-base>.<lang>.srt` in the video's directory — the exact
    shape media.py's sidecar matcher recognizes."""
    directory = os.path.dirname(realpath)
    base = os.path.splitext(os.path.basename(realpath))[0]
    return os.path.join(directory, f"{base}.{lang}.srt")


def fetch_for(realpath: str, *, languages: List[str],
              tmdb_id: Optional[int], parent_tmdb_id: Optional[int],
              season: Optional[int], episode: Optional[int],
              is_movie: bool,
              client: OpenSubtitlesClient,
              query: Optional[str] = None,
              year: Optional[int] = None,
              episode_title: Optional[str] = None) -> Dict[str, Any]:
    """Fetch + write a sidecar per language. Returns a per-language
    result dict. Skips a language whose sidecar already exists (never
    overwrites). An episode's upload must carry its title on
    OpenSubtitles when the results carry titles (_title_guard)."""
    out: Dict[str, Any] = {"realpath": realpath, "results": {}}
    mh = osdb_hash(realpath)
    if not is_movie and episode_title is None:
        episode_title = _library_episode_title(realpath)
    client.login()
    for lang in languages:
        dest = sidecar_path(realpath, lang)
        if os.path.exists(dest):
            out["results"][lang] = "exists"
            continue
        timing = None
        try:
            results = client.search(
                language=lang, moviehash=mh, tmdb_id=tmdb_id,
                parent_tmdb_id=parent_tmdb_id, season=season,
                episode=episode, is_movie=is_movie,
                query=query, year=year)
            ranked = client._rank(
                results, prefer_year=year if is_movie else None)
            if not is_movie:
                ranked = _title_guard(
                    client, ranked, episode_title, language=lang,
                    parent_tmdb_id=parent_tmdb_id, season=season)
            if not ranked:
                out["results"][lang] = "not_found"
                continue
            # The top-ranked (most-downloaded) upload is sometimes a
            # dead entry whose /download link returns 0 bytes. Each
            # /download call costs a quota slot, so cap the fall-
            # through at 3 candidates.
            data = b""
            last = "not_found"
            # Uploads this file already proved wrong are not downloaded
            # again.
            known_wrong = rejected_file_ids(realpath, lang)

            def _fid(c):
                return ((c.get("attributes") or {})
                        .get("files") or [{}])[0].get("file_id")
            if known_wrong:
                kept = [c for c in ranked if _fid(c) not in known_wrong]
                if not kept:
                    out["results"][lang] = "wrong_episode"
                    continue
                ranked = kept
            for cand in ranked[:3]:
                file_id = _fid(cand)
                dl = client.download_link(int(file_id))
                link = dl.get("link")
                if not link:
                    last = "no_link"
                    continue
                blob = client.fetch_bytes(link)
                if blob and len(blob) >= 32:
                    verdict = matches_dialogue(realpath, blob, lang)
                    if verdict is False:
                        last = "wrong_episode"
                        note_rejected(realpath, lang, int(file_id))
                        continue
                    # No dialogue check possible (the transcript failed,
                    # is in another language, or is nearly wordless): an
                    # EPISODE's subtitle is then only taken on other
                    # proof — synced to this file, or filed under our
                    # title. Otherwise an uploader's shifted pack goes
                    # on unchecked (the golden rule; review 2026-10-03).
                    if verdict is None and not is_movie \
                            and not _trusted_without_dialogue(
                                cand, episode_title):
                        last = "unverified"
                        continue
                    # The right episode — and in step with THIS file?
                    # A clean shift or frame-rate stretch is retimed
                    # before it's placed; one whose lines don't sit on
                    # a line (another cut) is passed over like a wrong
                    # episode (subtitle_sync, 2026-10-04).
                    from krevon import subtitle_sync
                    if timing is None:
                        timing = subtitle_sync.timing_for(realpath, lang)
                    sync, fixed = subtitle_sync.check_blob(blob, *timing)
                    if sync == "bad":
                        last = "out_of_step"
                        note_rejected(realpath, lang, int(file_id))
                        continue
                    data = fixed if fixed else blob
                    break
                last = "empty"
            if not data:
                out["results"][lang] = last
                continue
            # Placed without overwriting: the "no sidecar yet" check was
            # made before the searches and downloads, and a subtitle that
            # arrived meanwhile (an upload, OCR, a manual fetch) wins.
            import tempfile
            from krevon.safe_place import move_no_clobber
            fd, tmp = tempfile.mkstemp(
                dir=os.path.dirname(dest) or ".",
                prefix=".krevon-sub-", suffix=".part")
            try:
                with os.fdopen(fd, "wb") as f:
                    f.write(data)
                os.chmod(tmp, 0o644)
                placed = move_no_clobber(tmp, dest)
            finally:
                if os.path.exists(tmp):
                    os.remove(tmp)
            out["results"][lang] = "fetched" if placed else "exists"
        except OpenSubtitlesError as e:
            out["results"][lang] = f"error:{e}"
            out["fatal"] = str(e)  # quota/rate — caller may stop
            break
        except Exception as e:  # noqa: BLE001
            # A read timeout / dropped connection to OpenSubtitles is
            # transient: the agent backs this file off 24h and retries,
            # so it's not a warning. Anything else still is.
            import requests
            transient = isinstance(e, (requests.exceptions.Timeout,
                                       requests.exceptions.ConnectionError))
            if isinstance(e, requests.exceptions.HTTPError):
                # A 5xx from the search, or a dead download link (404 /
                # 410): the same passing trouble, same 24 h backoff.
                code = getattr(getattr(e, "response", None),
                               "status_code", 0) or 0
                transient = code >= 500 or code in (404, 410)
            (_log.info if transient else _log.warning)(
                "subtitle fetch %s [%s] failed%s: %s", realpath, lang,
                " (network; retried in 24h)" if transient else "", e)
            out["results"][lang] = f"error:{e}"
    return out


# ---- Bulk per-show progress (mirror episode_still_gen) ---------------

class _Progress:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._s: Dict[str, Any] = {
            "state": "idle", "tag": "",
            "total": 0, "done": 0, "fetched": 0,
            "skipped": 0, "failed": 0, "current": "", "error": "",
        }

    def start(self, tag: str, total: int) -> bool:
        with self._lock:
            if self._s["state"] == "running":
                return False
            self._s.update({"state": "running", "tag": tag,
                            "total": total, "done": 0, "fetched": 0,
                            "skipped": 0, "failed": 0,
                            "current": "", "error": ""})
            return True

    def tick(self, *, current: str = "", fetched: int = 0,
             skipped: bool = False, failed: bool = False) -> None:
        with self._lock:
            self._s["done"] += 1
            self._s["fetched"] += fetched
            if skipped:
                self._s["skipped"] += 1
            if failed:
                self._s["failed"] += 1
            if current:
                self._s["current"] = current

    def finish(self, error: str = "") -> None:
        with self._lock:
            self._s["state"] = "error" if error else "done"
            self._s["error"] = error
            self._s["current"] = ""

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            return dict(self._s)

    def is_running(self) -> bool:
        with self._lock:
            return self._s["state"] == "running"


progress = _Progress()
