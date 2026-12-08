"""Channel-logo storage for the on-screen info banner.

Each station's ``channel_logo`` config field stores a master-relative
path to an image used as the banner's left-side artwork. This module
exposes a portal-friendly upload flow so admins don't have to scp
files into ``runtime/channel_logos/`` by hand.

Path convention
---------------
Logos live at ``runtime/channel_logos/<sanitized-filename>``. The
directory is auto-created on first upload (and on master boot via
``server.py``'s mkdir block) so a fresh install is one upload away
from a working logo.

Endpoints
---------
* ``GET    /system/channel_logos``                  list existing logos
* ``POST   /system/channel_logos/upload``           upload a new logo
* ``DELETE /system/channel_logos/{filename}``       put one in .Trash (refused while
  another station uses it)

Files in this directory are served by the existing
``/runtime/<...>`` static handler that already serves
``runtime/music_art/``, ``runtime/system_art/``, etc. — no extra
mount needed here.
"""
from __future__ import annotations

import logging
import os
import re

from fastapi import APIRouter, Depends, HTTPException, Request, status

from krevon.auth import require_admin

router = APIRouter(prefix="/system/channel_logos", tags=["channel_logos"])
_log = logging.getLogger("Krevon.channel_logos")

# Where logos live on disk. Resolved against the master's CWD (which
# matches the rest of the runtime/ paths).
LOGOS_DIR = os.path.join("runtime", "channel_logos")

# Master-relative URL prefix the station_conf.channel_logo field
# stores. Mirrors what the file-picker writes when the user picks a
# file in this directory.
LOGOS_URL_PREFIX = "runtime/channel_logos"

# Image extensions accepted by the upload endpoint. Same set the
# /static/station_form.js Browse picker filters on.
ALLOWED_EXTENSIONS = (".png", ".jpg", ".jpeg", ".webp", ".gif")

# Per-file size cap. Channel logos at 1280x720 PNG sit well under
# 1 MB; 5 MB gives plenty of headroom for high-res sources without
# letting a malicious upload OOM the container.
MAX_BYTES = 5 * 1024 * 1024


# Filename sanitizer — strip path traversal, collapse unusual
# characters to underscores, preserve the case of the recognizable
# letter+number+space+dash+dot+underscore set so the user's
# "TestNBC.png" doesn't come back as "testnbc-7.png". Empty after
# stripping = reject (caller surfaces 400).
_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._\- ]+")


def _sanitize_filename(name: str) -> str:
    base = os.path.basename(name or "").strip()
    if not base:
        return ""
    # Collapse runs of unsafe chars to a single underscore so
    # "Movie (2024).png" becomes "Movie_2024.png" (not "Movie__2024_.png").
    cleaned = _SAFE_NAME_RE.sub("_", base)
    cleaned = re.sub(r"_+", "_", cleaned).strip("._ ")
    return cleaned


@router.get("")
def list_logos():
    """Return the set of logo filenames currently stored. Used by the
    station-form's logo picker to populate a thumbnail gallery."""
    if not os.path.isdir(LOGOS_DIR):
        return {"logos": []}
    out = []
    try:
        for entry in sorted(os.listdir(LOGOS_DIR)):
            if entry.startswith("."):
                continue
            full = os.path.join(LOGOS_DIR, entry)
            if not os.path.isfile(full):
                continue
            ext = os.path.splitext(entry)[1].lower()
            if ext not in ALLOWED_EXTENSIONS:
                continue
            try:
                size = os.path.getsize(full)
            except OSError:
                size = 0
            out.append({
                "filename": entry,
                "path": f"{LOGOS_URL_PREFIX}/{entry}",
                "size_bytes": size,
            })
    except OSError as e:
        _log.warning("listing channel logos failed: %s", e)
    return {"logos": out}


@router.post("/upload", dependencies=[Depends(require_admin)])
async def upload_logo(request: Request):
    """Accept a multipart upload (field name ``file``), save into
    ``runtime/channel_logos/`` with a sanitized version of the
    original filename, and return the master-relative path the
    station_conf.channel_logo field should be set to.

    Conflict policy: a second upload with the same sanitized name
    OVERWRITES the existing file. That matches the user mental model
    of "drag a new logo in by the same name to update it"; if the
    operator wants to keep both, they can rename before uploading.
    """
    from krevon.server.api.role_guard import require_master
    require_master()

    try:
        form = await request.form()
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"could not parse upload: {e}")
    upload = form.get("file")
    if upload is None or not hasattr(upload, "filename"):
        raise HTTPException(
            status_code=400,
            detail="No file uploaded (expected 'file' form field)",
        )

    raw_name = upload.filename or ""
    safe_name = _sanitize_filename(raw_name)
    if not safe_name:
        raise HTTPException(status_code=400, detail="filename invalid after sanitization")
    ext = os.path.splitext(safe_name)[1].lower()
    if ext not in ALLOWED_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail=f"Only {', '.join(ALLOWED_EXTENSIONS)} accepted",
        )

    os.makedirs(LOGOS_DIR, exist_ok=True)
    dst = os.path.join(LOGOS_DIR, safe_name)
    tmp = dst + ".tmp"

    # Stream-with-cap: read in 64 KB chunks straight to a temp file
    # so a malicious-large upload doesn't get fully buffered in
    # memory before the size check.
    CHUNK = 64 * 1024
    bytes_written = 0
    try:
        with open(tmp, "wb") as fh:
            while True:
                chunk = await upload.read(CHUNK)
                if not chunk:
                    break
                bytes_written += len(chunk)
                if bytes_written > MAX_BYTES:
                    raise HTTPException(
                        status_code=400,
                        detail=f"image exceeds {MAX_BYTES // (1024 * 1024)} MB limit",
                    )
                fh.write(chunk)
        os.replace(tmp, dst)
    except HTTPException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    except Exception as e:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        _log.exception("logo upload failed: %s", e)
        raise HTTPException(
            status_code=500,
            detail="failed to save upload (see master logs)",
        )

    _log.info("channel logo saved: %s (%d bytes)", dst, bytes_written)
    return {
        "ok": True,
        "filename": safe_name,
        "path": f"{LOGOS_URL_PREFIX}/{safe_name}",
        "size_bytes": bytes_written,
    }


def stations_using(filename: str, except_station: str = "") -> list:
    """The stations whose channel_logo is this uploaded logo (by its file
    name under channel_logos/), other than ``except_station``."""
    from krevon.station_manager import StationManager
    names = []
    for st in StationManager().stations:
        logo = (st.get("channel_logo") or "").strip().replace("\\", "/").rstrip("/")
        name = st.get("network_name") or ""
        if name and name == except_station:
            continue
        if logo.endswith(f"channel_logos/{filename}"):
            names.append(name or "?")
    return sorted(names)


TRASH_DIR = os.path.join(LOGOS_DIR, ".Trash")


@router.delete("/{filename}", dependencies=[Depends(require_admin)])
def delete_logo(filename: str, except_station: str = ""):
    """Put an uploaded logo away (the station form's Delete). Refused
    while another station uses it (409, naming them); ``except_station``
    is the station being edited, whose field the form clears. The file
    goes to runtime/channel_logos/.Trash/ rather than being erased (the
    list skips dot-folders), so a mistaken delete can be undone by hand."""
    from krevon.server.api.role_guard import require_master
    require_master()
    safe_name = _sanitize_filename(filename)
    if not safe_name:
        raise HTTPException(status_code=400, detail="invalid filename")
    path = os.path.join(LOGOS_DIR, safe_name)
    if not os.path.isfile(path):
        raise HTTPException(status_code=404, detail="logo not found")
    users = stations_using(safe_name, except_station)
    if users:
        raise HTTPException(
            status_code=409,
            detail={"in_use": users,
                    "message": "Still the logo of " + ", ".join(users)
                               + " — pick another logo there first."},
        )
    try:
        os.makedirs(TRASH_DIR, exist_ok=True)
        dest = os.path.join(TRASH_DIR, safe_name)
        if os.path.exists(dest):
            stem, ext = os.path.splitext(safe_name)
            n = 2
            while os.path.exists(os.path.join(TRASH_DIR, f"{stem}-{n}{ext}")):
                n += 1
            dest = os.path.join(TRASH_DIR, f"{stem}-{n}{ext}")
        os.replace(path, dest)
    except OSError as e:
        _log.warning("logo delete failed: %s", e)
        raise HTTPException(
            status_code=500,
            detail="failed to delete (see master logs)",
        )
    _log.info("channel logo %s moved to %s", safe_name, dest)
    return {"ok": True, "filename": safe_name,
            "trashed": dest.replace(os.sep, "/")}
