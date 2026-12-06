"""Commercial Vault — ingest worker + source adapters.

Background worker (mirrors ``transcode_worker``): a single daemon thread
that claims queued ``ingest_jobs``, runs the matching SOURCE ADAPTER to
download candidate commercials into a staging dir, then pushes each
through the LANDING PIPELINE — quality gate → dedup → move into the
commercials library root → tag its decade in ``commercial_meta``. After a
job lands files it kicks an incremental library scan so the new files get
``library_entries`` rows and become eligible for rotation.

Source adapters (dispatched by ``ingest_jobs.source_type``):
  * archive  — archive.org item identifier. The item's date metadata
               gives us the decade for free (no filename parsing).
               IMPLEMENTED.
  * youtube  — yt-dlp playlist/URL. (Step 3b — stubbed.)
  * split    — silencedetect-chop a local compilation; clips inherit the
               comp's decade. (Step 4 — stubbed.)

Master/standalone only; no-op on player roles (the vault lives on master).
"""

from __future__ import annotations

import datetime
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from typing import Callable, Optional, Tuple

from krevon.station_manager import StationManager
from krevon.commercial_io import CommercialIO
from krevon import commercial_era

_log = logging.getLogger("Krevon.commercial_ingest")

_IDLE_POLL_SECONDS = 3.0

# Quality gate. Commercials are short; reject anything with no video
# stream or a duration outside this window (a multi-minute file is almost
# certainly a compilation, which belongs to the split adapter, not the
# commercial pool).
_MIN_DURATION_S = 1.0
_MAX_DURATION_S = 900.0

# Auto-split: a downloaded/ingested file longer than this is treated as a
# RECORDING or COMPILATION (archive.org's commercial content skews toward
# long off-air captures), not a single ad — so we silencedetect-chop it
# into individual commercials, each inheriting the source's decade. Files
# at/under this are landed whole.
_SPLIT_THRESHOLD_S = 180.0

# silencedetect tuning + clip sanity bounds for the splitter. A commercial
# break gap is a short dip to near-silence; -22dB for >=0.3s catches the
# inter-ad gaps (vintage ads rarely hit true digital silence between
# spots) without chopping mid-ad on a quiet beat. Tuned 2026-06-04 against
# real comps (-22/0.3 gets the PSA comp to its true 5 ads; the old
# -30/0.35 under-segmented to 4). No global setting is perfect — gaps
# vary by source — so the preview-before-land step is the real backstop.
# Clips outside 5..125s are dropped (sub-5s = junk/sting, >125s = a missed
# gap merged two ads or it isn't really an ad).
_SILENCE_NOISE_DB = -22
_SILENCE_MIN_S = 0.3
# Min landed clip length. Raised 5.0 -> 10.0 (2026-06-05): real ads run
# 15/30/60s, so anything under 10s is almost always an over-split fragment
# or a sting — dropping them keeps the review list to real ads. (Genuine
# sub-10s spots are rare; lower this per-source if one gets cut.)
_CLIP_MIN_S = 10.0
_CLIP_MAX_S = 125.0

# Over-fragmentation fix (2026-06-05): silence ALONE chops ads at their
# internal quiet beats (a YouTube comp came out 45% sub-10s fragments). So
# a silence gap only counts as a real ad boundary when CONFIRMED by a
# strong signal: it coincides with a fade-to-black (comps almost always
# fade between spots), OR it's a long pause (>= _LONG_SILENCE_S — intra-ad
# pauses rarely run this long). Short silences with no black are rejected
# (that's the fragmentation source). If a source has NO black at all (raw
# PSA comp), fall back to silence-only so that case doesn't regress.
# blackdetect: a frame is "black" when >= _BLACK_PIC_TH of its pixels are
# below _BLACK_PIX_TH luminance, for >= _BLACK_MIN_S.
_LONG_SILENCE_S = 1.5
_BLACK_MIN_S = 0.05
_BLACK_PIC_TH = 0.98
_BLACK_PIX_TH = 0.10
_MAX_AD_S = 65.0   # a segment longer than this likely holds >1 ad → sub-split
# Trim this much off each INTERIOR cut edge (~3 frames @30fps). Absorbs the
# ±1-frame slop in boundary detection so a neighbor ad's frame can't bleed in.
# The trimmed edges are almost always the inter-ad fade/black/silence anyway.
# Not applied at the file's own start/end (no neighbor there).
_CLIP_EDGE_INSET_S = 0.10

_VIDEO_EXTS = {".mp4", ".avi", ".mkv", ".mpg", ".mpeg", ".mov",
               ".m4v", ".webm", ".flv", ".ogv", ".wmv"}

_worker_thread: Optional[threading.Thread] = None
_shutdown = threading.Event()


# ---------------------------------------------------------------------------
# Landing pipeline
# ---------------------------------------------------------------------------

def _probe(path: str) -> Tuple[bool, float]:
    """Return (has_video_stream, duration_seconds). (False, 0) on error."""
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-print_format", "json",
             "-show_format", "-show_streams", path],
            capture_output=True, text=True, errors="replace", timeout=60,
        )
        data = json.loads(out.stdout or "{}")
    except Exception as e:  # noqa: BLE001
        _log.warning("ffprobe failed on %s: %s", path, e)
        return (False, 0.0)
    has_video = any(s.get("codec_type") == "video" for s in data.get("streams", []))
    try:
        dur = float((data.get("format") or {}).get("duration") or 0.0)
    except (TypeError, ValueError):
        dur = 0.0
    return (has_video, dur)


def _has_audio(path: str) -> bool:
    """Whether the file carries an audio stream (ffprobe)."""
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "a",
             "-show_entries", "stream=index", "-of", "csv=p=0", path],
            capture_output=True, text=True, errors="replace", timeout=60,
        )
    except Exception:  # noqa: BLE001
        return True     # can't tell — let the splitter have a go
    return bool((out.stdout or "").strip())


def _sanitize_basename(name: str) -> str:
    """Filesystem-safe basename; collapse whitespace + odd chars."""
    stem, ext = os.path.splitext(os.path.basename(name))
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", stem).strip("_") or "commercial"
    ext = ext.lower() if ext.lower() in _VIDEO_EXTS else ".mp4"
    return stem + ext


def land_file(
    cio: CommercialIO,
    staged_path: str,
    *,
    decade: Optional[int],
    source: str,
    source_ref: Optional[str],
) -> str:
    """Push one downloaded file into the commercial library.

    Returns: 'added' | 'dup' | 'rejected'. Never raises — failures are
    logged and reported as 'rejected' so one bad file can't kill a batch.
    """
    try:
        ext = os.path.splitext(staged_path)[1].lower()
        if ext not in _VIDEO_EXTS:
            return "rejected"
        has_video, dur = _probe(staged_path)
        if not has_video or dur < _MIN_DURATION_S or dur > _MAX_DURATION_S:
            _log.info("quality gate rejected %s (video=%s dur=%.1fs)",
                      staged_path, has_video, dur)
            return "rejected"

        # Dedup by content fingerprint (head+tail+size sha1).
        from krevon.library_io import compute_partial_hash
        chash = compute_partial_hash(staged_path)
        if chash and cio.content_hash_exists(chash):
            return "dup"

        dest_dir = cio.landing_dir()
        if not dest_dir:
            _log.error("no commercials landing dir resolved; cannot land %s", staged_path)
            return "rejected"
        os.makedirs(dest_dir, exist_ok=True)

        base = _sanitize_basename(staged_path)
        dest = os.path.join(dest_dir, base)
        if os.path.exists(dest):
            # Name collides but the CONTENT is new (the hash dedup above
            # already passed) → a distinct ad that just shares a sanitized/
            # truncated name. Give it a unique suffix instead of dropping it.
            stem, ext = os.path.splitext(base)
            n = 1
            while os.path.exists(dest):
                dest = os.path.join(dest_dir, f"{stem}_{n}{ext}")
                n += 1

        # ATOMIC landing on NFS: staging is container-local, the
        # commercials root is the NFS media tree, so shutil.move
        # degrades to copy+unlink — a crash mid-copy left a TRUNCATED
        # file under its real name for the next scan to index (the
        # quality gate never re-runs on landed files). Copy to a
        # '.tmp.'-suffixed name (which the scanner ignores) and rename
        # into place — rename within one directory is atomic on NFS.
        stem, ext = os.path.splitext(os.path.basename(dest))
        tmp_dest = os.path.join(dest_dir, f"{stem}.tmp{ext}")
        try:
            shutil.copy2(staged_path, tmp_dest)
            os.replace(tmp_dest, dest)
        except Exception:
            try:
                if os.path.isfile(tmp_dest):
                    os.remove(tmp_dest)
            except OSError:
                pass
            raise
        try:
            os.remove(staged_path)
        except OSError:
            pass
        # Tag the era now (commercial_meta is keyed by realpath; the
        # library scan kicked after the job will create the matching
        # library_entries row).
        occasion = commercial_era.occasion_from_name(dest)
        cio.upsert_meta(dest, decade,
                        "explicit" if decade else "unknown",
                        source=source, source_ref=source_ref, content_hash=chash,
                        occasion=occasion)
        _log.info("landed commercial: %s (decade=%s, occasion=%s, source=%s)",
                  dest, decade, occasion, source)
        return "added"
    except Exception as e:  # noqa: BLE001
        _log.warning("land_file failed for %s: %s", staged_path, e)
        return "rejected"


# ---------------------------------------------------------------------------
# Splitter — chop a long recording/compilation into individual ads
# ---------------------------------------------------------------------------

def _clip_name_stem(input_path: str, decade: Optional[int]) -> str:
    """Build a portable, self-identifying name stem for split clips:
    ``{decade}s_{source}`` (e.g. ``1980s_5PublicServiceAnnouncements``) so
    the decade travels IN THE FILENAME — move the clip to any server and
    the era extractor re-derives the decade from the name, no DB needed.
    Drops a trailing resolution token + non-alnum chars; caps length. No
    decade → just the source stem (stays any-era)."""
    base = os.path.splitext(os.path.basename(input_path or ""))[0]
    base = re.sub(r"\d{3,4}p\d{2,3}$", "", base)          # strip trailing 480p30 etc
    base = re.sub(r"[^A-Za-z0-9]+", "_", base).strip("_") or "commercial"
    base = base[:60]
    return f"{int(decade)}s_{base}" if decade else base


def _detect_silence_and_black(input_path: str, *, noise_db, min_silence):
    """One ffmpeg decode pass: return (silences, blacks), each a list of
    (start, end) seconds. silencedetect (audio) + blackdetect (video) run
    together so we only decode the file once."""
    proc = subprocess.run(
        ["ffmpeg", "-hide_banner", "-nostats", "-i", input_path,
         "-vf", (f"blackdetect=d={_BLACK_MIN_S}:"
                 f"pic_th={_BLACK_PIC_TH}:pix_th={_BLACK_PIX_TH}"),
         "-af", f"silencedetect=noise={noise_db}dB:d={min_silence}",
         "-f", "null", "-"],
        capture_output=True, text=True, errors="replace", timeout=1800,
    )
    silences, blacks, cur = [], [], None
    for line in (proc.stderr or "").splitlines():
        m = re.search(r"silence_start:\s*(-?[0-9.]+)", line)
        if m:
            cur = max(float(m.group(1)), 0.0)
            continue
        m = re.search(r"silence_end:\s*([0-9.]+)", line)
        if m and cur is not None:
            silences.append((cur, float(m.group(1))))
            cur = None
            continue
        m = re.search(r"black_start:\s*([0-9.]+).*?black_end:\s*([0-9.]+)", line)
        if m:
            blacks.append((float(m.group(1)), float(m.group(2))))
    return silences, blacks


def _gated_boundaries(silences: list, blacks: list, dur: float) -> list:
    """Choose real ad-boundary cut points (midpoints of qualifying gaps).

    A silence gap qualifies as a boundary iff it coincides with a fade-to-
    black OR is >= _LONG_SILENCE_S (intra-ad pauses are short and not black,
    so they're rejected — that's the over-fragmentation fix). A gap-bounded
    segment longer than _MAX_AD_S (several hard-cut ads inside one fade-
    bounded block) is sub-split at the remaining weak silences. Falls back
    to all-silence midpoints when nothing strong qualifies (raw comp, no
    black + only short gaps — preserves the legacy behavior for that case)."""
    def hits_black(s, e):
        return any(min(e, be) > max(s, bs) for bs, be in blacks)
    strong = sorted({(s + e) / 2 for s, e in silences
                     if (e - s) >= _LONG_SILENCE_S or hits_black(s, e)})
    if not strong:
        return sorted((s + e) / 2 for s, e in silences)   # fallback: silence-only
    weak = sorted((s + e) / 2 for s, e in silences)
    out = list(strong)
    edges = [0.0] + strong + [dur]
    for a, b in zip(edges, edges[1:]):
        if (b - a) > _MAX_AD_S:
            out.extend(w for w in weak if a < w < b)
    return sorted(set(out))


def split_into_clips(input_path: str, staging_dir: str, *,
                     decade: Optional[int] = None,
                     noise_db: float = _SILENCE_NOISE_DB,
                     min_silence: float = _SILENCE_MIN_S,
                     min_clip: float = _CLIP_MIN_S,
                     max_clip: float = _CLIP_MAX_S,
                     cut_points: Optional[list] = None) -> list:
    """Chop ``input_path`` into individual commercial clips at REAL ad
    boundaries — fade-to-black + silence coincidence, with a long-silence
    rule and a silence-only fallback (see _gated_boundaries / the
    _LONG_SILENCE_S note). Re-encodes each clip (libx264 — portable, clean
    cuts at non-keyframe boundaries) into ``staging_dir``, named
    ``{decade}s_{source}_NN.mp4`` so the era travels in the filename.
    Tunable via noise_db/min_silence/min_clip/max_clip (per-job sensitivity).
    ``cut_points`` (seconds) replaces the detection: cut exactly there —
    ads cut hard together have no fade or silence to find (commercial
    health, 2026-10-10). Pieces shorter than min_clip are still left out.
    Never raises — returns [] on failure so one bad recording can't kill the
    worker."""
    try:
        has_video, dur = _probe(input_path)
        if not has_video or dur <= 0:
            return []
        if cut_points:
            silences, blacks = [], []
            boundaries = sorted({float(p) for p in cut_points
                                 if 0.0 < float(p) < dur})
        else:
            silences, blacks = _detect_silence_and_black(
                input_path, noise_db=noise_db, min_silence=min_silence)
            boundaries = _gated_boundaries(silences, blacks, dur)

        stem = _clip_name_stem(input_path, decade)
        clips, idx = [], 0
        cuts = [0.0] + boundaries + [dur]
        for s, e in zip(cuts, cuts[1:]):
            length = e - s
            if length < min_clip or length > max_clip:
                continue
            # Safety inset: pull each INTERIOR edge in a few frames so a
            # ±1-frame boundary-detection error can't bleed a neighbor ad's
            # frame into this clip. The file's own start (s==0) / end (e==dur)
            # have no neighbor, so they're left untouched.
            s_cut = s + (_CLIP_EDGE_INSET_S if s > 0 else 0.0)
            e_cut = e - (_CLIP_EDGE_INSET_S if e < dur else 0.0)
            len_cut = e_cut - s_cut
            if len_cut < min_clip:
                continue
            out = os.path.join(staging_dir, f"{stem}_{idx:02d}.mp4")
            idx += 1
            r = subprocess.run(
                ["ffmpeg", "-hide_banner", "-loglevel", "error",
                 "-ss", f"{s_cut:.3f}", "-i", input_path, "-t", f"{len_cut:.3f}",
                 "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
                 "-c:a", "aac", "-movflags", "+faststart", "-y", out],
                capture_output=True, text=True, timeout=300,
            )
            if r.returncode == 0 and os.path.exists(out) and os.path.getsize(out) > 0:
                clips.append(out)
        _log.info("split %s → %d clip(s) [%d silences, %d black gaps]",
                  os.path.basename(input_path), len(clips),
                  len(silences), len(blacks))
        return clips
    except Exception as e:  # noqa: BLE001
        _log.warning("split_into_clips failed for %s: %s", input_path, e)
        return []


# ---------------------------------------------------------------------------
# Source adapters
# ---------------------------------------------------------------------------

def _decade_from_archive_meta(meta: dict) -> Optional[int]:
    """Pull a decade from an archive.org item's metadata (date / year)."""
    for key in ("date", "year", "publicdate", "addeddate"):
        val = meta.get(key)
        if isinstance(val, list):
            val = val[0] if val else None
        if not val:
            continue
        m = re.search(r"(19[3-9]\d|20[0-2]\d)", str(val))
        if m:
            return commercial_era.year_to_decade(int(m.group(1)))
    return None


def fetch_archive(
    source_ref: str,
    decade_hint: Optional[int],
    on_file: Callable[[str, Optional[int]], None],
) -> int:
    """archive.org adapter. ``source_ref`` is an item identifier. Pulls
    the item's video files into a temp dir and hands each to ``on_file``
    with the resolved decade. Returns the count of video files found.

    Decade precedence: explicit decade_hint → item date metadata →
    per-file filename parse (handled downstream by land_file when decade
    is None... here we pass the item-level decade)."""
    # archive.org's public HTTP API directly — no client library. (The
    # `internetarchive` package this used is AGPL-3.0, which would have
    # put that licence on anyone redistributing a Krevon image; its two
    # calls were a metadata GET and file downloads.)
    import urllib.parse
    ident = (source_ref or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,100}", ident):
        raise ValueError(f"not an archive.org item identifier: {source_ref!r}")
    info = _ia_get_json(_IA_META_URL + urllib.parse.quote(ident))
    if not isinstance(info, dict) or not info.get("files"):
        raise ValueError(f"archive.org item not found: {source_ref!r}")
    item_metadata = info.get("metadata") or {}
    item_files = info.get("files") or []

    # Decade priority: explicit hint > FILENAME year > archive metadata date.
    # The metadata date is the archive UPLOAD date (e.g. a 2002 ad uploaded
    # in 2020 reads as 2020) — unreliable for the air year — so the filename
    # (which usually carries the real year, "2002_Snapple…") wins; metadata
    # date is only a last resort when the filename has no year.
    hint_decade = commercial_era.year_to_decade(int(decade_hint)) if decade_hint else None
    meta_decade = _decade_from_archive_meta(item_metadata)

    vids = [f for f in item_files
            if os.path.splitext(f.get("name", ""))[1].lower() in _VIDEO_EXTS]
    # Prefer ORIGINAL uploads — archive.org auto-generates derivative copies
    # (e.g. an .mp4 transcode of an .avi original). Grabbing both doubles the
    # download AND lands each ad twice (the two re-encodes hash differently, so
    # dedup misses them). Take originals only; fall back to all if an item
    # exposes no originals. Matches what search_archive counts/displays.
    originals = [f for f in vids if f.get("source") == "original"]
    if originals:
        vids = originals
    if not vids:
        _log.info("archive item %s has no video files", source_ref)
        return 0

    staging = tempfile.mkdtemp(prefix="krevon_ingest_")
    try:
        names = [f["name"] for f in vids]
        for name in names:
            _ia_download(ident, name,
                         os.path.join(staging, os.path.basename(name)))
        for name in names:
            p = os.path.join(staging, os.path.basename(name))
            if os.path.exists(p):
                if hint_decade:
                    d = hint_decade
                else:
                    d, _ = commercial_era.decade_from_name(name)  # filename year
                    if d is None:
                        d = meta_decade                            # last resort
                on_file(p, d)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return len(vids)


# ---------------------------------------------------------------------------
# archive.org POOL SEARCH — surface high-yield commercial sources (multi-file
# items + long single recordings) for the portal's "Search archive.org" panel,
# and hide one-off single short ads (low yield). See the portal Commercials page.
# ---------------------------------------------------------------------------

_IA_SEARCH_URL = "https://archive.org/advancedsearch.php"
_IA_META_URL = "https://archive.org/metadata/"
# Anchor a (possibly empty) user query to actual commercial video items so a
# bare "ford" search returns Ford *ads*, not every Ford movie on the archive.
_IA_COMMERCIAL_ANCHOR = (
    "(subject:(commercials) OR title:(commercial OR commercials OR ads OR advertisements))")


def _ia_get_json(url: str, timeout: float = 20.0) -> dict:
    import urllib.request
    req = urllib.request.Request(
        url, headers={"User-Agent": "krevon-commercial-scout/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


_IA_DOWNLOAD_URL = "https://archive.org/download/"


def _ia_download(ident: str, name: str, dest: str, retries: int = 3,
                 timeout: float = 60.0) -> bool:
    """Download one file of an archive.org item to ``dest``. Streams to a
    .part file and renames, so a dropped connection never leaves a
    truncated video behind. Returns False (after ``retries`` tries) if it
    could not be fetched — the caller simply has no file for that name."""
    import time as _time
    import urllib.parse
    import urllib.request
    url = (_IA_DOWNLOAD_URL + urllib.parse.quote(ident) + "/"
           + urllib.parse.quote(name))
    part = dest + ".part"
    for attempt in range(1, max(1, retries) + 1):
        try:
            req = urllib.request.Request(
                url, headers={"User-Agent": "krevon-commercial-scout/1.0"})
            with urllib.request.urlopen(req, timeout=timeout) as r, \
                    open(part, "wb") as out:
                shutil.copyfileobj(r, out, length=1024 * 1024)
            os.replace(part, dest)
            return True
        except Exception as e:  # noqa: BLE001
            _log.info("archive.org download %s/%s failed (try %d/%d): %s",
                      ident, name, attempt, retries, e)
            try:
                os.remove(part)
            except OSError:
                pass
            if attempt < retries:
                _time.sleep(2.0 * attempt)
    return False


def _ia_probe_item(doc: dict) -> Optional[dict]:
    """Probe one search hit's file list → count ORIGINAL video files (archive
    auto-generates derivatives; only ``source=='original'`` is a real distinct
    video) and sum their runtime, so the UI can rank pools. Returns an enriched
    candidate dict, or None on error / no video."""
    import urllib.parse
    ident = doc.get("identifier")
    if not ident:
        return None
    try:
        meta = _ia_get_json(_IA_META_URL + urllib.parse.quote(str(ident)), timeout=15.0)
    except Exception:
        return None
    origs = [f for f in (meta.get("files") or [])
             if f.get("source") == "original"
             and os.path.splitext(f.get("name", ""))[1].lower() in _VIDEO_EXTS]
    n = len(origs)
    if n == 0:
        return None
    minutes = 0.0
    for f in origs:
        try:
            minutes += float(f.get("length") or 0) / 60.0
        except (TypeError, ValueError):
            pass
    title = doc.get("title") or ident
    if isinstance(title, list):
        title = title[0] if title else ident
    return {
        "identifier": str(ident),
        "title": str(title)[:140],
        "year": doc.get("year"),
        "files": n,
        "minutes": round(minutes, 1),
        "size_gb": round((doc.get("item_size") or 0) / 1e9, 2),
        "downloads": doc.get("downloads") or 0,
        # multi-file item → land directly; long single → splitter; else low-yield
        "kind": "multi" if n > 1 else ("long" if minutes >= 10 else "single"),
    }


def search_archive(query: str, *, rows: int = 40, probe: int = 14) -> list:
    """Search archive.org for commercial POOLS, ranked by yield.

    Anchors the (optional) user ``query`` to commercial video items, pulls the
    top ``rows`` by popularity, then probes the biggest ``probe`` of them (in a
    thread pool) for their true original-video-file counts + durations, so the
    UI can show MULTI-file pools and LONG single comps and drop single short
    ads. Returns candidates sorted pool-first, longest-first. Never raises a
    bare network error past the caller's try."""
    import urllib.parse
    import concurrent.futures
    user = (query or "").strip()
    q = (f"({user}) AND {_IA_COMMERCIAL_ANCHOR} AND mediatype:movies"
         if user else f"{_IA_COMMERCIAL_ANCHOR} AND mediatype:movies")
    qs = ("q=" + urllib.parse.quote(q)
          + "".join("&fl[]=" + f for f in
                    ("identifier", "title", "year", "item_size", "downloads"))
          + "&sort[]=" + urllib.parse.quote("downloads desc")
          + f"&rows={int(rows)}&page=1&output=json")
    res = _ia_get_json(_IA_SEARCH_URL + "?" + qs, timeout=20.0)
    docs = (res.get("response") or {}).get("docs") or []
    docs.sort(key=lambda d: d.get("item_size") or 0, reverse=True)
    out = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        for r in ex.map(_ia_probe_item, docs[:max(1, int(probe))]):
            # Keep only real POOLS — multi-file items + long single recordings.
            # A lone short clip is one low-yield ad; drop it (that's the point).
            if r and r["kind"] != "single":
                out.append(r)
    rank = {"multi": 2, "long": 1}
    out.sort(key=lambda r: (rank.get(r["kind"], 0), r["minutes"], r["files"]),
             reverse=True)
    return out


# The addresses fetch_youtube takes, and the yt-dlp extractors (by name,
# as regular expressions) it may use for them.
_YOUTUBE_HOSTS = ("youtube.com", "youtu.be", "youtube-nocookie.com")
_YOUTUBE_EXTRACTORS = ("youtube", r"youtube:.+")


def fetch_youtube(
    source_ref: str,
    decade_hint: Optional[int],
    on_file: Callable[[str, Optional[int]], None],
) -> int:
    """YouTube adapter. ``source_ref`` is a video OR playlist URL. Downloads
    each video (yt-dlp, mp4) into a temp dir and hands it to the landing
    path. The video TITLE becomes the filename, so a title with a year
    (common for archived commercials) gives us the decade for free; an
    explicit decade_hint always wins. A long video (full-break recording)
    auto-splits downstream like any other source. Returns the count
    downloaded.

    Downloads are user-initiated (an operator pasted this URL in the
    portal) — the adapter itself just fulfils that request."""
    import ipaddress
    import socket
    import urllib.parse

    # SSRF guard FIRST (before any downloader import): yt-dlp's generic
    # extractor will happily fetch ANY URL, so an operator-capability
    # holder could point the master at internal services (cloud metadata
    # endpoints, LAN admin pages, file:// on older builds). Require
    # http(s) and a host that doesn't resolve to a private/loopback/
    # link-local address. Public video hosts are unaffected.
    parsed = urllib.parse.urlparse((source_ref or "").strip())
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError(
            f"youtube source must be an http(s) URL, got {source_ref!r}")
    host = parsed.hostname.lower().rstrip(".")
    if not any(host == d or host.endswith("." + d) for d in _YOUTUBE_HOSTS):
        raise ValueError(
            f"youtube source must be a YouTube address, got {parsed.hostname!r}")
    try:
        infos = socket.getaddrinfo(parsed.hostname, None)
        for info in infos:
            ip = ipaddress.ip_address(info[4][0])
            if (ip.is_private or ip.is_loopback or ip.is_link_local
                    or ip.is_reserved or ip.is_multicast):
                raise ValueError(
                    f"youtube source host resolves to a non-public "
                    f"address ({ip}) — refusing")
    except socket.gaierror as e:
        raise ValueError(f"cannot resolve youtube source host "
                         f"{parsed.hostname!r}: {e}") from e

    import yt_dlp

    staging = tempfile.mkdtemp(prefix="krevon_yt_")
    count = [0]
    try:
        opts = {
            # Title-named so decade AND holiday parsing have the year and
            # the occasion to work with; capped length keeps the filesystem
            # happy. 150, not 80: "…Aired During the Thanksgiving Parade"
            # was cut to "…the Thanksgiv" and 104 clips landed untagged
            # (2026-11-14).
            "outtmpl": os.path.join(staging, "%(title).150s.%(ext)s"),
            # Best mp4 VIDEO + m4a AUDIO, merged. The old "mp4/..." picked
            # the best single .mp4 — once YouTube dropped its combined
            # formats that was a VIDEO-ONLY stream (2026-11-14: every
            # Thanksgiving compilation came down silent → the splitter,
            # which cuts at black+silence, found 0 silences → 0 clips).
            "format": "bv*[ext=mp4]+ba[ext=m4a]/bv*+ba/b",
            "merge_output_format": "mp4",
            "noplaylist": False,       # a playlist URL pulls the whole list
            # Bound playlist expansion: an unbounded playlist URL could
            # enqueue hundreds of downloads on the single serial worker.
            "playlistend": 60,
            "ignoreerrors": True,      # skip a dud video, keep the batch
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
            # YouTube's own extractors only: the generic one fetches any
            # address, including one a redirect points at after the
            # check above.
            "allowed_extractors": list(_YOUTUBE_EXTRACTORS),
        }
        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.download([source_ref])
        silent = []
        for name in sorted(os.listdir(staging)):
            p = os.path.join(staging, name)
            if not os.path.isfile(p):
                continue
            if os.path.splitext(name)[1].lower() not in _VIDEO_EXTS:
                continue
            # No sound = no silences to cut at = "done, 0 clips" with no
            # clue why. Say so instead.
            if not _has_audio(p):
                silent.append(name)
                continue
            count[0] += 1
            d = decade_hint
            if d is None:
                d, _ = commercial_era.decade_from_name(name)
            on_file(p, d)
        if silent and not count[0]:
            raise ValueError(
                "downloaded without sound (" + ", ".join(silent[:3]) +
                ") — no audio means no breaks to split at")
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return count[0]


def fetch_split(
    source_ref: str,
    decade_hint: Optional[int],
    on_file: Callable[[str, Optional[int]], None],
) -> int:
    """split adapter — ``source_ref`` is a LOCAL file path (a recording or
    compilation already on disk, e.g. an existing library file). Hands the
    file to the landing path, which force-splits it into individual ads
    (each inheriting the decade). The source file is read-only — never
    moved or deleted."""
    if not os.path.isfile(source_ref):
        raise ValueError(f"split source file not found: {source_ref!r}")
    d = decade_hint
    if d is None:
        d, _ = commercial_era.decade_from_name(source_ref)
    on_file(source_ref, d)
    return 1


def _not_implemented(source_type: str):
    def _stub(source_ref, decade_hint, on_file):
        raise NotImplementedError(
            f"{source_type} ingest adapter not implemented yet")
    return _stub


_ADAPTERS = {
    "archive": fetch_archive,
    "youtube": fetch_youtube,
    "split": fetch_split,
}


# ---------------------------------------------------------------------------
# Worker
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Preview staging — split clips land in a staging area for operator review
# before they're committed into the rotation library. ('split' jobs only;
# archive/youtube land directly.)
# ---------------------------------------------------------------------------

STAGING_ROOT = "runtime/commercial_staging"


def _staging_dir(job_id: int) -> str:
    return os.path.join(STAGING_ROOT, str(int(job_id)))


def _stage_split(cio, job_id, path, decade, source, source_ref, counts,
                 cut_points: Optional[list] = None) -> None:
    """Split ``path`` and copy the clips into this job's staging dir for
    review (instead of landing them). A sidecar ``_meta.json`` records the
    decade/source so commit can tag correctly. Updates counts['staged']."""
    sdir = _staging_dir(job_id)
    os.makedirs(sdir, exist_ok=True)
    has_video, dur = _probe(path)
    produced = []
    if has_video and dur > 0:
        tmp = tempfile.mkdtemp(prefix="krevon_split_")
        try:
            for clip in split_into_clips(path, tmp, decade=decade,
                                         cut_points=cut_points):
                dest = os.path.join(sdir, os.path.basename(clip))
                shutil.move(clip, dest)
                produced.append(os.path.basename(dest))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    counts["staged"] = counts.get("staged", 0) + len(produced)
    # Persist tagging context for commit.
    meta = {"decade": decade, "source": source, "source_ref": source_ref}
    try:
        with open(os.path.join(sdir, "_meta.json"), "w") as f:
            json.dump(meta, f)
    except OSError:
        pass
    cio.update_job(job_id, found_count=counts.get("staged", 0))


def list_staged(job_id: int):
    """Return staged clips for review: [{name, duration, size}] + the
    job's decade/source meta. Empty list if nothing staged."""
    sdir = _staging_dir(job_id)
    if not os.path.isdir(sdir):
        return {"clips": [], "meta": {}}
    meta = {}
    mpath = os.path.join(sdir, "_meta.json")
    if os.path.exists(mpath):
        try:
            with open(mpath) as f:
                meta = json.load(f)
        except (OSError, ValueError):
            meta = {}
    clips = []
    for name in sorted(os.listdir(sdir)):
        if name == "_meta.json":
            continue
        p = os.path.join(sdir, name)
        if not os.path.isfile(p):
            continue
        _, dur = _probe(p)
        clips.append({"name": name, "duration": round(dur, 1),
                      "size": os.path.getsize(p)})
    return {"clips": clips, "meta": meta}


def staged_count(job_id: int) -> int:
    """How many clips are CURRENTLY staged for a job (cheap — no probe).
    0 once committed/discarded, so the UI only offers Review when there's
    actually something to review."""
    sdir = _staging_dir(job_id)
    if not os.path.isdir(sdir):
        return 0
    return sum(1 for n in os.listdir(sdir)
               if n != "_meta.json" and os.path.isfile(os.path.join(sdir, n)))


def staged_clip_path(job_id: int, name: str) -> Optional[str]:
    """Resolve a staged clip path safely (no path traversal)."""
    if not name or "/" in name or "\\" in name or name.startswith("."):
        return None
    p = os.path.join(_staging_dir(job_id), name)
    return p if os.path.isfile(p) else None


def commit_staged(job_id: int, names, *, decade_override: Optional[int] = None,
                  retire_source: bool = False, discard_rest: bool = False) -> dict:
    """Land the selected staged clips into the rotation library, tag their
    decade and kick a (background) commercials scan. The clips NOT selected
    stay staged for another look (2026-11-14: only the selected clips
    land; the rest are left behind) unless
    ``discard_rest`` — then the staging dir goes. When ``retire_source`` and
    at least one clip lands, SOFT-RETIRE the source comp (excluded from new
    plans, left on disk for existing baked plans until a reference-check
    confirms it's safe to quarantine). Returns {added, dup, rejected,
    retired_source, remaining}."""
    cio = CommercialIO()
    info = list_staged(job_id)
    meta = info.get("meta") or {}
    decade = decade_override if decade_override is not None else meta.get("decade")
    source = meta.get("source") or "split"
    source_ref = meta.get("source_ref")
    want = set(names or [])
    res = {"added": 0, "dup": 0, "rejected": 0, "retired_source": False,
           "remaining": 0}
    for clip in info.get("clips", []):
        if clip["name"] not in want:
            continue
        p = staged_clip_path(job_id, clip["name"])
        if not p:
            continue
        r = land_file(cio, p, decade=decade, source=source, source_ref=source_ref)
        res[r if r in res else "rejected"] += 1
        # land_file removes a clip it landed; a dup / rejected one goes too
        # — it was looked at and chosen, it isn't "left behind".
        try:
            if os.path.exists(p):
                os.remove(p)
        except OSError:
            pass
    if res["added"]:
        cio.update_job(job_id, added_count=res["added"], dup_count=res["dup"])
        _trigger_library_scan()
        # Retire the source comp only if it's a real local file we split
        # AND something actually landed (never orphan a break with nothing
        # to replace it).
        # Only retire a source that is a REAL library commercial — never an
        # arbitrary local recording (which cleanup_retired could later move).
        if retire_source and source_ref and cio.is_commercial_realpath(source_ref):
            cio.set_retired(source_ref, True)
            res["retired_source"] = True
            _log.info("soft-retired split source: %s", source_ref)
    left = (list_staged(job_id).get("clips") or [])
    if discard_rest or not left:
        discard_staged(job_id)
    else:
        res["remaining"] = len(left)
    return res


def _quarantine_file(rp: str) -> None:
    """Move a commercial out of rotation into a dated, recoverable
    .commercial_quarantine/ sibling."""
    qdir = os.path.join(os.path.dirname(rp), ".commercial_quarantine",
                        datetime.date.today().isoformat())
    os.makedirs(qdir, exist_ok=True)
    shutil.move(rp, os.path.join(qdir, os.path.basename(rp)))


def cull_commercial(realpath: str) -> dict:
    """Cull one commercial from the browse view. SAFE: if no schedule
    references it (e.g. a fresh pull), quarantine it now; if it's baked
    into existing plans, soft-retire it instead (drains as schedules
    regenerate, then the cleanup pass quarantines it). Never breaks a
    schedule. Returns {ok, action}."""
    cio = CommercialIO()
    if not cio.is_commercial_realpath(realpath):
        return {"ok": False, "error": "not a commercial"}
    cio.set_retired(realpath, True)
    if cio.plan_reference_count(realpath) == 0:
        try:
            if os.path.isfile(realpath):
                _quarantine_file(realpath)
            cio.delete_library_entry(realpath)
            cio.delete_meta(realpath)
            return {"ok": True, "action": "quarantined"}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": str(e)}
    return {"ok": True, "action": "retired_draining"}


def cleanup_retired(*, quarantine: bool = True) -> dict:
    """Quarantine retired commercials that NO scheduled block references
    anymore (their baked plans have all regenerated forward). Moves each
    unreferenced retired file to a dated `.commercial_quarantine/` sibling
    (recoverable), drops its commercial_meta row, and leaves the orphaned
    library_entries row for the next prune scan. Retired-but-still-
    referenced files are left in place. Returns a summary."""
    cio = CommercialIO()
    out = {"checked": 0, "quarantined": [], "still_referenced": 0, "errors": []}
    for row in cio.list_retired():
        rp = row["realpath"]
        out["checked"] += 1
        refs = cio.plan_reference_count(rp)
        if refs != 0:   # >0 referenced, or -1 (couldn't check) → leave it
            out["still_referenced"] += 1
            continue
        try:
            if os.path.isfile(rp):
                if quarantine:
                    _quarantine_file(rp)
                else:
                    os.remove(rp)
            cio.delete_library_entry(rp)   # out of the rotation pool
            cio.delete_meta(rp)
            out["quarantined"].append(rp)
            _log.info("quarantined unreferenced retired commercial: %s", rp)
        except Exception as e:  # noqa: BLE001
            out["errors"].append(f"{rp}: {e}")
    return out


def discard_staged(job_id: int) -> None:
    shutil.rmtree(_staging_dir(job_id), ignore_errors=True)


_scan_lock = threading.Lock()
_scan_again = threading.Event()
_scan_running = [False]


def _trigger_library_scan() -> None:
    """Index newly-landed commercials so they get library_entries rows
    (and thus become eligible for rotation) — the COMMERCIALS root only,
    in the background. It used to scan the whole library inside the Land
    request: minutes, so Cloudflare cut the request at ~100 s and the page
    sat on "Landing…" then showed "<!DOCTYPE … is not valid JSON"
    (2026-11-14). Back-to-back lands coalesce into one more pass.
    prune_orphans=False — ingest must never delete anything."""
    with _scan_lock:
        if _scan_running[0]:
            _scan_again.set()
            return
        _scan_running[0] = True

    def _run() -> None:
        try:
            while True:
                _scan_again.clear()
                try:
                    from krevon.library_scanner import LibraryScanner
                    LibraryScanner().scan(prune_orphans=False,
                                          categories=["commercials"])
                except Exception as e:  # noqa: BLE001
                    _log.warning("post-ingest library scan failed: %s", e)
                with _scan_lock:
                    if not _scan_again.is_set():
                        _scan_running[0] = False
                        return
        except BaseException:
            with _scan_lock:
                _scan_running[0] = False
            raise

    threading.Thread(target=_run, name="commercial-scan", daemon=True).start()


def _tally(cio, job_id, path, decade, source, source_ref, counts) -> None:
    """Land one candidate ad and update the job's running counts."""
    counts["found"] += 1
    result = land_file(cio, path, decade=decade, source=source, source_ref=source_ref)
    if result == "added":
        counts["added"] += 1
    elif result == "dup":
        counts["dup"] += 1
    cio.update_job(job_id, found_count=counts["found"],
                   added_count=counts["added"], dup_count=counts["dup"])


def _land_or_split(cio, job_id, path, decade, source, source_ref, counts,
                   force_split: bool) -> None:
    """Route one ingested file: a long recording/compilation (or an
    explicit split job) gets silencedetect-chopped into individual ads;
    anything else lands whole."""
    has_video, dur = _probe(path)
    if force_split or (has_video and dur > _SPLIT_THRESHOLD_S):
        staging = tempfile.mkdtemp(prefix="krevon_split_")
        try:
            for clip in split_into_clips(path, staging, decade=decade):
                _tally(cio, job_id, clip, decade, source, source_ref, counts)
        finally:
            shutil.rmtree(staging, ignore_errors=True)
    else:
        _tally(cio, job_id, path, decade, source, source_ref, counts)


def _run_one_job(cio: CommercialIO, job: dict) -> None:
    job_id = job["id"]
    source_type = job["source_type"]
    source_ref = job["source_ref"]
    decade_hint = job.get("decade_hint")
    adapter = _ADAPTERS.get(source_type)
    if adapter is None:
        cio.finish_job(job_id, "failed", error=f"unknown source_type {source_type!r}")
        return

    # ALL sources now preview-before-land (2026-06-05): a fetched-then-auto-
    # split YouTube/archive comp is exactly a split, so it stages its clips
    # for operator review instead of blind-landing (a bad auto-split used to
    # dump hundreds of fragments straight into rotation). Operator reviews +
    # commits the good cuts. Short single-ad fetches (<= split threshold)
    # stage as one clip — a one-click commit.
    counts = {"found": 0, "added": 0, "dup": 0, "staged": 0}
    try:
        cut_points = json.loads(job.get("split_points") or "null") or None
    except (TypeError, ValueError):
        cut_points = None

    def _on_file(path: str, decade: Optional[int]) -> None:
        _stage_split(cio, job_id, path, decade, source_type, source_ref, counts,
                     cut_points=cut_points)

    try:
        adapter(source_ref, decade_hint, _on_file)
        cio.finish_job(job_id, "done")
        # Since the all-sources-stage change, nothing LANDS during the
        # job — found/added/dup only move at commit time. The old log
        # printed 'found=0 added=0 dup=0' for every successful job,
        # which read as a failure during incident triage. (The library
        # scan is likewise triggered by commit_staged, not here.)
        _log.info("ingest job %s done: %d clip(s) staged for review",
                  job_id, counts["staged"])
    except Exception as e:  # noqa: BLE001
        _log.warning("ingest job %s failed: %s", job_id, e)
        cio.finish_job(job_id, "failed", error=str(e)[:500])


def _run_loop() -> None:
    cio = CommercialIO()
    while not _shutdown.is_set():
        try:
            job = cio.claim_next_ingest_job()
        except Exception as e:  # noqa: BLE001
            _log.warning("claim_next_ingest_job raised: %s", e)
            job = None
        if job is None:
            _shutdown.wait(_IDLE_POLL_SECONDS)
            continue
        _run_one_job(cio, job)


def start_worker() -> bool:
    """Idempotent. Master/standalone only. Returns True if it started a
    new thread."""
    global _worker_thread
    try:
        role = StationManager().server_conf.get("role")
    except Exception:
        role = None
    if role not in ("master", "standalone", None):
        _log.info("commercial ingest worker: skipping on role=%s", role)
        return False
    if _worker_thread and _worker_thread.is_alive():
        return False
    try:
        n = CommercialIO().reset_stale_running()
        if n:
            _log.info("reset %d stale running ingest job(s)", n)
    except Exception as e:  # noqa: BLE001
        _log.warning("reset_stale_running failed: %s", e)
    _shutdown.clear()
    _worker_thread = threading.Thread(
        target=_run_loop, name="commercial-ingest-worker", daemon=True)
    _worker_thread.start()
    _log.info("commercial ingest worker started")
    return True


def stop_worker() -> None:
    _shutdown.set()
