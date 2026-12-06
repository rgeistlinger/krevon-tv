"""Files the web pages and TVs fetch from the master.

The first four routes serve the custom guide, which takes everything from
the install folder: its music folder (/media/list, then the /media/file
links that come back), its message carousel (/media/json) and its
background videos (/media/list_videos). Library media for the TVs goes
through /media/stream further down.
"""
import os
import mimetypes
import logging
from pathlib import PurePath
from urllib.parse import quote
from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from fastapi.responses import FileResponse, Response, StreamingResponse

from krevon import media_path
from krevon.auth import require_user_or_player
from krevon.secrets_store import get_media_access_secret

router = APIRouter(prefix="/media", tags=["media"])
logger = logging.getLogger("media_api")

# The install folder (this file is krevon/server/api/media.py). Not
# resolved through links: paths are checked against it as written.
PROJECT_ROOT = str(PurePath(os.path.abspath(__file__)).parents[3])

GUIDE_VIDEOS_DIR = os.path.join(PROJECT_ROOT, "runtime", "guide_videos")

# Extensions the guide may list or play, compared in lower case.
_SOUND_TYPES = frozenset((".aac", ".flac", ".m4a", ".mp3", ".ogg", ".opus", ".wav"))
_MOVING_TYPES = frozenset((".avi", ".m4v", ".mkv", ".mov", ".mp4", ".webm"))
_LISTABLE = {
    "audio": _SOUND_TYPES,
    "video": _MOVING_TYPES,
    "any": _SOUND_TYPES | _MOVING_TYPES,
}

# /media/json never serves anything from these: they hold the secrets,
# sessions, accounts and server config, and the guide is reachable without
# signing in. Refused with the same 403 whether or not the file exists.
_NO_JSON_FROM = (
    os.path.join(PROJECT_ROOT, "runtime"),
    os.path.join(PROJECT_ROOT, "confs"),
)


def _is_within(path, folder):
    # Whole path components only: a separator after the folder's name, so
    # /srv/krevon-old does not count as inside /srv/krevon.
    return path == folder or path.startswith(folder + os.sep)


def _refuse(code, why):
    raise HTTPException(status_code=code, detail=why)


def safe_resolve(relative_path):
    """Where `relative_path` really is inside the install folder, or a 400.

    A leading slash still means "from the install folder", and links are
    followed before judging, so neither ../ nor a link leads outside.
    """
    trimmed = relative_path.lstrip("/").lstrip("\\")
    real = os.path.realpath(os.path.join(PROJECT_ROOT, trimmed))
    if not _is_within(real, PROJECT_ROOT):
        _refuse(400, "invalid path")
    return real


def _existing_file(real):
    if not os.path.exists(real):
        _refuse(404, "file not found")
    if not os.path.isfile(real):
        _refuse(400, "path is not a file")


def _files_with(folder, extensions):
    """Names of the files (not folders) in `folder` with one of the
    extensions, sorted."""
    try:
        names = os.listdir(folder)
    except PermissionError:
        _refuse(403, "permission denied")
    return sorted(
        name for name in names
        if os.path.splitext(name)[1].lower() in extensions
        and os.path.isfile(os.path.join(folder, name)))


@router.get("/list", dependencies=[Depends(require_user_or_player)])
def list_media(path: str, type: str = "audio"):
    """The playable files in one folder, as /media/file links. `type` is
    audio (also the answer to anything unknown), video or any."""
    folder = safe_resolve(path)
    if not os.path.exists(folder):
        _refuse(404, f"path not found: {path}")
    if not os.path.isdir(folder):
        _refuse(400, "path is not a directory")
    names = _files_with(folder, _LISTABLE.get(type, _SOUND_TYPES))
    # The links repeat the caller's own spelling of the folder, as given
    # (not URL-encoded), minus any trailing separator.
    prefix = path.rstrip("/").rstrip("\\")
    return {"path": path, "files": [f"/media/file?path={prefix}/{n}" for n in names]}


@router.get("/file", dependencies=[Depends(require_user_or_player)])
def serve_file(path: str):
    """One sound or video file from the install folder."""
    real = safe_resolve(path)
    _existing_file(real)
    if os.path.splitext(real)[1].lower() not in _LISTABLE["any"]:
        _refuse(400, "unsupported file type")
    guessed = mimetypes.guess_type(real)[0]
    return FileResponse(real, media_type=guessed or "application/octet-stream")


@router.get("/json", dependencies=[Depends(require_user_or_player)])
def serve_json(path: str):
    """One .json file from the install folder, outside runtime/ and confs/."""
    real = safe_resolve(path)
    if any(_is_within(real, folder) for folder in _NO_JSON_FROM):
        _refuse(403, "forbidden")
    _existing_file(real)
    if os.path.splitext(real)[1].lower() != ".json":
        _refuse(400, "unsupported file type")
    return FileResponse(real, media_type="application/json")


@router.get("/list_videos")
def list_videos():
    """The guide's background videos, as /guide_videos links (the folder is
    mounted there). No folder yet means no videos."""
    if not os.path.isdir(GUIDE_VIDEOS_DIR):
        return {"files": []}
    names = _files_with(GUIDE_VIDEOS_DIR, _MOVING_TYPES)
    return {"files": [f"/guide_videos/{n}" for n in names]}

# =====================================================================
# Master-Direct Media Streaming — Phase 1 (2026-04-26)
#
# Single byte-range endpoint that lets player boxes consume library
# media (movies, shows, music, PPV, ROMs) over HTTP from master, so
# they don't need NFS/SMB filesystem mounts of the Synology share.
#
# Auth: shared secret in X-Krevon-Media-Auth header. The secret lives
# in runtime/secrets.json (auto-generated on first call); players
# pull it via /system/credentials/media. LAN-trust model — anyone
# who can reach master could already mount the underlying share.
#
# Path resolution reuses krevon.media_path.resolve_library_path() so
# wire-form paths like "movies/Foo.mp4" or "/app/media/movies/Foo.mp4"
# both work the same way they do for PPV.
#
# IMPORTANT: this {path:path} catch-all is registered LAST so the
# more-specific routes above (/list, /file, /json, /list_videos) match
# first. FastAPI uses registration order.
# =====================================================================

def _verify_stream_auth(provided):
    import hmac
    expected = get_media_access_secret()
    # Constant-time compare so byte-by-byte timing attacks can't
    # brute-force the secret over a long-running connection. Practical
    # risk on a home LAN is near zero, but the cost of doing it right
    # is also near zero so we just do it.
    if not provided or not hmac.compare_digest(str(provided), str(expected)):
        # Don't leak whether the secret was missing vs wrong — both 401.
        raise HTTPException(status_code=401, detail="Media auth required.")


def _resolve_stream_path(path):
    try:
        local = media_path.resolve_library_path(path)
    except Exception as e:
        logger.warning("Path resolution failed for %r: %s", path, e)
        raise HTTPException(status_code=400, detail="Bad media path.")
    # On-demand "Coming Up Next" bumper render: if a player requests a
    # bumper the agent hasn't materialized yet, render it now so the
    # player never 404s on a reserved slot. Cached file → no-op.
    if (not local or not os.path.exists(local)):
        try:
            from krevon import coming_up_bumper as _cub
            if _cub.is_bumper_path(path):
                produced = _cub.ensure_bumper_rendered(path)
                if produced:
                    local = produced
        except Exception as e:  # noqa: BLE001
            logger.debug("bumper on-demand render failed for %r: %s", path, e)
    if not local or not os.path.exists(local):
        raise HTTPException(status_code=404, detail=f"File not found: {path}")
    if not os.path.isfile(local):
        raise HTTPException(status_code=400, detail="Not a file.")
    if not media_path.inside_library(local):
        raise HTTPException(status_code=404, detail=f"File not found: {path}")
    return local


SUBTITLE_EXTENSIONS = ('.srt', '.vtt', '.ass', '.ssa', '.sub')

# Constrain lang tags to alphanum/underscore/hyphen so junk like
# `Foo.mp4.backup.srt` doesn't match `Foo.mp4` and produce a sub
# track labeled `lang=mp4.backup`. ISO 639 codes + a few common
# free-form tags ("english", "forced") all fit.
import re as _re
_LANG_TAG_RE = _re.compile(r'^[a-zA-Z0-9_-]{1,16}$')


@router.get("/subs/{path:path}")
def stream_sidecar_subs(path: str,
                              x_krevon_media_auth: str = Header(None, alias="X-Krevon-Media-Auth")):
    """List subtitle sidecar files matching a video path.

    Master-direct streaming gives players a single video URL with no
    way to discover same-folder subtitle files (mpv's --sub-auto only
    works against on-disk paths). This endpoint plugs that gap: the
    player passes the same video path it's about to load; we resolve
    it, scan the directory for sidecars whose basename matches the
    video's basename (with any extension in SUBTITLE_EXTENSIONS,
    optionally a language tag suffix like `.en` or `.eng`), and
    return them as ready-to-`sub-add` stream URLs.

    Response shape:
        {"subs": [
            {"url": "/media/stream/...", "lang": "en", "ext": ".srt"},
            ...
        ]}
    Empty `subs` list means no sidecars present (or video not found —
    we don't 404 on the latter to keep the player's optional-ness
    simple; player always treats this as "best effort").
    """
    _verify_stream_auth(x_krevon_media_auth)
    try:
        local = _resolve_stream_path(path)
    except HTTPException:
        return {"subs": []}

    # Realpath the directory so we audit the actual on-disk location,
    # not whatever symlinked path got us here. Library-roots check
    # below uses the realpath form. Without this, a symlink in the
    # library pointing outside library_roots would expose any
    # adjacent .srt to the player — sidecar URLs would re-resolve
    # via the same symlink and stream files outside the sandbox.
    directory = os.path.realpath(os.path.dirname(local))
    video_base = os.path.splitext(os.path.basename(local))[0]
    if not os.path.isdir(directory):
        return {"subs": []}

    # Defense in depth: confirm the realpath directory still resolves
    # back to a path inside library_roots. media_path.resolve_library_path
    # already vetted `local`, but we want to refuse listing a directory
    # that escapes the sandbox via symlink chain.
    try:
        from krevon.station_manager import StationManager
        roots = (StationManager().server_conf or {}).get("library_roots") or {}
        allowed_roots = [os.path.realpath(r) for r in roots.values() if r]
        if allowed_roots and not any(
            directory == r or directory.startswith(r + os.sep)
            for r in allowed_roots
        ):
            logger.warning("subs listing refused: %s outside library_roots", directory)
            return {"subs": []}
    except Exception as e:
        # If config can't resolve library_roots, fall back to the
        # earlier (pre-realpath) directory check rather than crashing.
        logger.debug("library_roots check skipped: %s", e)

    subs = []
    try:
        for entry in os.listdir(directory):
            # Skip dotfiles (e.g. macOS `.DS_Store`, vim swap files).
            if entry.startswith("."):
                continue
            entry_base, ext = os.path.splitext(entry)
            ext_lower = ext.lower()
            if ext_lower not in SUBTITLE_EXTENSIONS:
                continue
            # Skip entries that are subdirectories named like `Foo.srt`.
            entry_full = os.path.join(directory, entry)
            if not os.path.isfile(entry_full):
                continue
            # Match either exact basename ("Foo.srt") or basename +
            # language suffix ("Foo.en.srt"). The language suffix is
            # whatever sits between the video basename and the ext —
            # constrained to alphanum/_/- so junk filenames like
            # `Foo.mp4.backup.srt` don't get matched as lang tags.
            if entry_base == video_base:
                lang = None
            elif entry_base.startswith(video_base + "."):
                candidate = entry_base[len(video_base) + 1:]
                if not _LANG_TAG_RE.match(candidate):
                    continue
                lang = candidate
            else:
                continue
            # Build the stream URL by appending the sidecar filename
            # to the same directory portion of the requested path.
            # Player will fetch via the same auth header it's already
            # set on mpv.
            dir_segments = path.rsplit("/", 1)[0] if "/" in path else ""
            sub_path = (dir_segments + "/" + entry) if dir_segments else entry
            sub_segments = [
                seg if seg == "" else quote(seg, safe="")
                for seg in sub_path.split("/")
            ]
            subs.append({
                "url": "/media/stream/" + "/".join(sub_segments),
                "lang": lang,
                "ext": ext_lower,
            })
    except OSError as e:
        logger.warning("subs listing failed for %s: %s", directory, e)
        return {"subs": []}

    # Sort by url so multi-language sidecars land in mpv's track list
    # in a deterministic order — otherwise toggleSubtitles' "first
    # track" pick varies run-to-run (os.listdir is unordered).
    subs.sort(key=lambda s: s.get("url", ""))
    return {"subs": subs}


@router.head("/stream/{path:path}")
async def stream_head(path: str,
                      x_krevon_media_auth: str = Header(None, alias="X-Krevon-Media-Auth")):
    """HEAD probe — returns Content-Length + Accept-Ranges so a client
    can size up a file before issuing a Range GET. Same auth as GET."""
    _verify_stream_auth(x_krevon_media_auth)
    local = _resolve_stream_path(path)
    return Response(status_code=200, headers={
        "Content-Length": str(os.path.getsize(local)),
        "Accept-Ranges": "bytes",
    })


@router.get("/stream/{path:path}")
def stream_media(request: Request,
                       path: str,
                       x_krevon_media_auth: str = Header(None, alias="X-Krevon-Media-Auth")):
    """Serve a library file with HTTP Range support.

    Starlette's FileResponse does NOT honor Range requests — it
    sends the whole file regardless. Without proper Range support
    mpv can't seek over HTTP (PPV movies, master-direct streaming),
    so we parse Range manually and emit a 206 Partial Content with
    the requested byte slice.

    No range header → full-file FileResponse (sendfile() fast path).
    Range header → 206 with chunked stream of just the requested bytes.
    """
    _verify_stream_auth(x_krevon_media_auth)
    local = _resolve_stream_path(path)
    media_type, _ = mimetypes.guess_type(local)
    media_type = media_type or "application/octet-stream"

    range_header = request.headers.get("range")
    if not range_header:
        return FileResponse(local, media_type=media_type)

    file_size = os.path.getsize(local)
    try:
        units, _, range_spec = range_header.partition("=")
        if units.strip().lower() != "bytes":
            raise ValueError("only byte ranges supported")
        # Multi-range (e.g. "0-100,200-300") is allowed by spec but
        # rarely used; we don't bother — collapse to the first range.
        first_range = range_spec.split(",", 1)[0].strip()
        start_str, _, end_str = first_range.partition("-")
        if not start_str and end_str:
            # Suffix form per RFC 7233 §2.1: `bytes=-N` means "last N
            # bytes." mpv doesn't issue these but ffmpeg / browsers
            # do. Without this the parser would treat `bytes=-500` as
            # "first 501 bytes" and silently serve the wrong data.
            suffix_len = int(end_str)
            if suffix_len <= 0:
                raise ValueError("suffix length must be positive")
            start = max(0, file_size - suffix_len)
            end = file_size - 1
        else:
            start = int(start_str) if start_str else 0
            end = int(end_str) if end_str else file_size - 1
            # RFC 7233 §4.1 says servers SHOULD truncate an out-of-
            # range end rather than 416. Some clients (ffmpeg, browsers)
            # treat 416 as fatal; clamping lets them recover gracefully
            # while staying compliant.
            if end >= file_size:
                end = file_size - 1
        if start < 0 or start >= file_size or start > end:
            raise ValueError("range out of bounds")
    except (ValueError, TypeError):
        return Response(
            status_code=status.HTTP_416_REQUESTED_RANGE_NOT_SATISFIABLE,
            headers={"Content-Range": f"bytes */{file_size}"},
        )

    length = end - start + 1
    chunk_size = 64 * 1024

    def file_iter():
        # Sync I/O inside an async generator runs on the worker
        # thread — uvicorn's anyio thread pool handles it. For one
        # PPV viewer this is fine; if we ever serve dozens of
        # parallel range streams we can switch to aiofiles.
        with open(local, "rb") as f:
            f.seek(start)
            remaining = length
            while remaining > 0:
                data = f.read(min(chunk_size, remaining))
                if not data:
                    break
                remaining -= len(data)
                yield data

    return StreamingResponse(
        file_iter(),
        status_code=status.HTTP_206_PARTIAL_CONTENT,
        media_type=media_type,
        headers={
            "Content-Range": f"bytes {start}-{end}/{file_size}",
            "Content-Length": str(length),
            "Accept-Ranges": "bytes",
        },
    )
