"""On-demand HLS segmenter for in-browser library playback.

Different model from `ppv_stream_broadcaster`:

  - No long-running ffmpeg process per session.
  - Playlist is generated up-front from the file's known duration —
    N segments of fixed length.
  - Each segment is encoded JIT on its first GET request, then cached
    on disk for the session's lifetime so subsequent re-plays / seeks
    back to a watched region are instant.
  - User can seek anywhere instantly; hls.js fetches the segment for
    the new position and we transcode the matching window on the spot.

Why not the PPV broadcaster model?
  The PPV pipeline runs one ffmpeg from t=0 forward as fast as it can.
  Seek-forward only works up to the encode head — clicking the
  middle of a 90-minute movie 10 seconds after pressing play waits
  for the encoder to catch up. For VOD content with arbitrary
  scrubbing we need random-access encoding.

Trade-offs vs. live ffmpeg pipeline:
  - Per-segment spawn overhead (~150-300ms ffmpeg startup). Mitigated
    by hls.js prefetching the next 2-3 segments and by on-disk caching
    of any segment we've already encoded.
  - Segment boundaries don't align to source keyframes. We re-encode
    each segment with `-force_key_frames "expr:gte(t,0)"` so each .ts
    starts with a fresh IDR — segments are independently decodable.

Concurrency: a global semaphore (`_ENCODE_SEMAPHORE`) caps simultaneous
ffmpeg encodes across all sessions so a busy household can't melt the
NAS. Default cap matches `BroadcasterConfig.max_concurrent` so the
operator's existing tuning carries over.

Phase C.2.1 of the in-browser playback project. 2026-05-21.
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from krevon.video_encoder import video_codec_args as _video_codec_args


_log = logging.getLogger("Krevon.web_hls")


# All session work dirs land under here. Sits next to PPV's so the
# Docker volume mount catches both, log/janitor scripts find them
# uniformly, and disk-pressure monitoring is centralised.
_SESSION_ROOT = "runtime/web_hls"


# Idle reaper interval — sessions that haven't seen a playlist/segment
# request in this many seconds get torn down. Matches PPV.
_IDLE_TIMEOUT_SECONDS = 300

# Defends against the spawn-race where a session born with the same
# token_id as a just-reaped one would be killed moments after birth.
_MIN_SESSION_AGE_BEFORE_REAP_SECONDS = 10.0

# Per-segment encode timeout. veryfast preset on a 6s window should
# never take this long even on the NAS — if ffmpeg hangs, kill it so
# the slot frees up.
_SEGMENT_ENCODE_TIMEOUT_SECONDS = 60

# --- Read-ahead prefetch -------------------------------------------------
# The on-demand model encodes a segment only when hls.js asks for it, and
# each encode is a cold ffmpeg spawn (open+seek+encoder-init+encode) that
# on the NAS takes nearly as long as the segment plays. So the playback
# buffer rides the realtime cliff and any variance => a visible stall.
#
# Fix: when a segment is served, eagerly encode the next few segments in
# the BACKGROUND so they're warm on disk before the player asks. A small
# worker pool pipelines the cold starts, so the buffer fills several times
# faster than realtime, then idles once it's full. The window slides with
# the playhead and re-centres on a seek. Self-limiting: it only ever stays
# _PREFETCH_AHEAD segments ahead, so it can't run away to end-of-file.
_PREFETCH_AHEAD = 6          # segments to keep warm ahead of the playhead (~36s)
_PREFETCH_WORKERS = 3        # parallel background encodes per session

# --- Cache eviction / free-space protection -------------------------------
# Segments used to be cached for the SESSION's lifetime across every rung
# touched — a 2-3h movie at a high rung alone approaches the 12g tmpfs, and
# when the mount fills EVERY session's encodes start failing with opaque
# write errors. Two layers of protection:
#   * sliding window: on each segment request, delete segments more than
#     _EVICT_BEHIND behind the furthest point requested (all rungs — they
#     share the timeline). 18 segs ≈ 108s of instant-rewind buffer (absorbs
#     the +6 prefetch lead); rewinding further simply re-encodes on demand,
#     which segment-on-demand already supports.
#   * hard floor: refuse to start an encode with less than _MIN_FREE_BYTES
#     free on the cache volume (after an emergency evict attempt), so one
#     runaway session degrades ITSELF instead of every session.
_EVICT_BEHIND = 18           # segments kept behind the furthest-requested point
_MIN_FREE_BYTES = 1 << 30    # 1 GiB floor on the web_hls cache volume

# nice(1) level applied to every web_hls ffmpeg child. This is the
# "peg the CPU but never starve the TVs" knob: on an idle box a niced
# process still gets ~100% of spare CPU (so prefetch pegs as hard as it
# likes), but the instant the master needs CPU to serve a local TV
# (file streaming, Live TV, the API — all at nice 0) that work preempts
# the transcode. nice is free when idle, protective only under contention.
_FFMPEG_NICE = 10

# Cap on simultaneous ffmpeg encodes process-wide. Initialised lazily
# from BroadcasterConfig.max_concurrent on first use.
_ENCODE_SEMAPHORE: Optional[threading.BoundedSemaphore] = None

# Cap on simultaneous PREFETCH (background read-ahead) encodes process-wide,
# sized one BELOW the encode cap so a foreground segment the player is
# actively waiting on can never be fully starved by prefetch workers —
# at least one encode slot always stays reachable by an on-demand request.
# Prefetch acquires this gate BEFORE the global encode semaphore.
_PREFETCH_SEMAPHORE: Optional[threading.BoundedSemaphore] = None


def _nice_prefix() -> List[str]:
    """`["nice", "-n", "<level>"]` if the nice binary is available, else
    []. Lets the transcode soak up idle CPU while always yielding to the
    higher-priority work that serves the local TVs."""
    from krevon.low_priority import nice_prefix
    return nice_prefix(_FFMPEG_NICE)
_ENCODE_SEM_LOCK = threading.Lock()


def _discover_sidecar_tracks(realpath: str,
                             start_idx: int = 0) -> List[SubtitleTrack]:
    """Scan the video file's directory for sidecar subtitle files
    matching its basename. Mirrors the matching rule in
    krevon.server.api.media.stream_sidecar_subs so the in-browser
    player sees the same sidecars the TV-side mpv would.

    Naming patterns matched:
      - Video.srt          → no lang tag
      - Video.en.srt       → lang='en'
      - Video.eng.srt      → lang='eng'
      - Video.english.srt  → lang='english'
    """
    out: List[SubtitleTrack] = []
    try:
        directory = os.path.dirname(realpath)
        video_base = os.path.splitext(os.path.basename(realpath))[0]
        if not os.path.isdir(directory):
            return out
        import re as _re
        lang_re = _re.compile(r"^[a-zA-Z0-9_-]{1,16}$")
        for entry in sorted(os.listdir(directory)):
            if entry.startswith("."):
                continue
            entry_base, ext = os.path.splitext(entry)
            ext_l = ext.lower()
            if ext_l not in _SIDECAR_EXTS:
                continue
            full = os.path.join(directory, entry)
            if not os.path.isfile(full):
                continue
            if entry_base == video_base:
                lang = ""
            elif entry_base.startswith(video_base + "."):
                cand = entry_base[len(video_base) + 1:]
                if not lang_re.match(cand):
                    continue
                lang = cand
            else:
                continue
            label = _label_for_lang(lang) or "Subtitle"
            out.append(SubtitleTrack(
                idx=start_idx + len(out),
                label=label,
                lang=lang,
                source="sidecar",
                sidecar_path=full,
            ))
    except OSError as e:
        _log.debug("sidecar scan failed for %s: %s", realpath, e)
    return out


def _discover_embedded_tracks(realpath: str,
                              start_idx: int = 0) -> List[SubtitleTrack]:
    """ffprobe `realpath` for subtitle streams and return a track per
    text-based one (`_TEXT_SUB_CODECS`). Image-based subs are skipped
    at v1 (would need OCR or burn-in)."""
    out: List[SubtitleTrack] = []
    cmd = [
        "ffprobe", "-v", "error",
        "-select_streams", "s",
        "-show_entries", "stream=index,codec_name:stream_tags=language,title",
        "-of", "default=noprint_wrappers=1",
        realpath,
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
    except subprocess.TimeoutExpired:
        _log.debug("ffprobe subs timed out for %s", realpath)
        return out
    if proc.returncode != 0:
        return out
    # Output is per-stream, blank-line-separated; each block has
    # key=value lines. Codec_name maps to ffmpeg's `0:s:i` ordinal
    # (the i-th subtitle stream).
    blocks: List[Dict[str, str]] = []
    cur: Dict[str, str] = {}
    for line in (proc.stdout or "").splitlines():
        if not line.strip():
            if cur:
                blocks.append(cur); cur = {}
            continue
        if "=" not in line:
            continue
        k, v = line.split("=", 1)
        cur[k.strip()] = v.strip()
    if cur:
        blocks.append(cur)
    sub_ordinal = 0
    for b in blocks:
        codec = (b.get("codec_name") or "").lower()
        if codec not in _TEXT_SUB_CODECS:
            sub_ordinal += 1
            continue
        lang = (b.get("TAG:language") or b.get("tags.language") or "").lower()
        title = (b.get("TAG:title") or b.get("tags.title") or "").strip()
        label = title or _label_for_lang(lang) or f"Track {sub_ordinal + 1}"
        out.append(SubtitleTrack(
            idx=start_idx + len(out),
            label=label,
            lang=lang,
            source="embedded",
            stream_index=sub_ordinal,
        ))
        sub_ordinal += 1
    return out


_LANG_LABEL_MAP = {
    "en": "English", "eng": "English", "english": "English",
    "es": "Spanish", "spa": "Spanish", "spanish": "Spanish",
    "fr": "French", "fre": "French", "fra": "French",
    "de": "German", "ger": "German", "deu": "German",
    "it": "Italian", "ita": "Italian",
    "pt": "Portuguese", "por": "Portuguese",
    "ja": "Japanese", "jpn": "Japanese",
    "ko": "Korean", "kor": "Korean",
    "zh": "Chinese", "chi": "Chinese", "zho": "Chinese",
    "ru": "Russian", "rus": "Russian",
    "ar": "Arabic", "ara": "Arabic",
}


def _label_for_lang(lang: str) -> Optional[str]:
    """Map a language tag to a human-readable label. Returns None for
    unknown tags so the caller can fall back to title/track-number."""
    if not lang:
        return None
    return _LANG_LABEL_MAP.get(lang.lower())


def probe_video_dims(realpath: str) -> Tuple[Optional[int], Optional[int]]:
    """ffprobe the first video stream's (width, height). Returns
    (None, None) on probe failure — callers fall back to advertising
    the full ladder + relying on -vf scale to do the right thing."""
    cmd = [
        "ffprobe", "-v", "error",
        "-select_streams", "v:0",
        "-show_entries", "stream=width,height",
        "-of", "csv=p=0:s=x",
        realpath,
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
    except subprocess.TimeoutExpired:
        return None, None
    if proc.returncode != 0:
        return None, None
    out = (proc.stdout or "").strip()
    # ffprobe csv format with separator 'x' yields "1920x1080".
    try:
        w_s, _, h_s = out.partition("x")
        w = int(w_s) or None
        h = int(h_s) or None
        return w, h
    except (ValueError, AttributeError):
        return None, None


def probe_video_height(realpath: str) -> Optional[int]:
    """Back-compat shim — returns only the height. Existing callers
    that don't yet need width keep working unchanged."""
    _, h = probe_video_dims(realpath)
    return h


def probe_duration_seconds(realpath: str) -> float:
    """ffprobe a media file and return its duration in seconds. Raises
    RuntimeError on probe failure or unparseable output. Used by
    callers (e.g. PPV stream_start) that don't have a precomputed
    duration to pass into WebHlsRegistry.start()."""
    cmd = [
        "ffprobe", "-v", "error",
        "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1",
        realpath,
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
    except subprocess.TimeoutExpired as e:
        raise RuntimeError("ffprobe timed out") from e
    if proc.returncode != 0:
        stderr_tail = (proc.stderr or "").strip().splitlines()[-3:]
        raise RuntimeError(
            f"ffprobe failed (rc={proc.returncode}): {' | '.join(stderr_tail)}"
        )
    try:
        return float((proc.stdout or "").strip())
    except ValueError as e:
        raise RuntimeError(f"ffprobe returned unparseable duration: {proc.stdout!r}") from e


# Language aliases so a stored "eng"/"jpn" matches files tagged with
# any common variant of the same language.
_LANG_ALIASES = {
    "eng": {"eng", "en", "english"},
    "en": {"eng", "en", "english"},
    "english": {"eng", "en", "english"},
    "jpn": {"jpn", "ja", "jp", "jpn", "japanese"},
    "ja": {"jpn", "ja", "jp", "japanese"},
    "jp": {"jpn", "ja", "jp", "japanese"},
    "japanese": {"jpn", "ja", "jp", "japanese"},
    "spa": {"spa", "es", "spanish"},
    "fra": {"fra", "fre", "fr", "french"},
}


def _lang_alias_set(lang: str) -> set:
    w = (lang or "").lower().strip()
    return _LANG_ALIASES.get(w, {w}) if w else set()


def probe_audio_index_for_lang(realpath: str, lang: str) -> Optional[int]:
    """Return the AUDIO-relative stream index (for ffmpeg ``0:a:N``) of
    the first audio stream whose language tag matches `lang` (with
    common aliases), or None if there's no match / no preference. Used
    to select the right audio track on multi-audio files."""
    aliases = _lang_alias_set(lang)
    if not aliases:
        return None
    cmd = [
        "ffprobe", "-v", "error", "-select_streams", "a",
        "-show_entries", "stream_tags=language",
        "-of", "json", realpath,
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
        if proc.returncode != 0:
            return None
        streams = (json.loads(proc.stdout or "{}").get("streams")) or []
    except Exception:  # noqa: BLE001
        return None
    for a_idx, s in enumerate(streams):
        tag = ((s.get("tags") or {}).get("language") or "").lower().strip()
        if tag in aliases:
            return a_idx
    return None


# Segment requests run on their OWN threads. A sync FastAPI route sits in
# the server's shared worker pool (40 threads) while it waits its turn
# for an encode slot; a browser seek fires requests at every quality
# and at the old position too, and those waits filled the pool — the
# portal and every TV's API calls queued behind them ("no connection to
# server", 2026-10-06, House in the browser). Here a pile-up only
# queues on this small pool.
SEGMENT_THREADS = 8
_SEGMENT_POOL = None
_SEGMENT_POOL_LOCK = threading.Lock()


def segment_pool():
    global _SEGMENT_POOL
    if _SEGMENT_POOL is None:
        with _SEGMENT_POOL_LOCK:
            if _SEGMENT_POOL is None:
                from concurrent.futures import ThreadPoolExecutor
                _SEGMENT_POOL = ThreadPoolExecutor(
                    max_workers=SEGMENT_THREADS,
                    thread_name_prefix="krevon-hls-seg")
    return _SEGMENT_POOL


async def run_segment_work(fn, *args):
    """Run a segment route's blocking body on the segment pool."""
    import asyncio
    return await asyncio.get_running_loop().run_in_executor(
        segment_pool(), fn, *args)


def _get_encode_semaphore(max_concurrent: int) -> threading.BoundedSemaphore:
    """Singleton encode semaphore. Created on first call with the
    operator's configured cap; subsequent calls reuse the existing
    semaphore even if the cap changes (we'd need a restart to lower
    it safely). max_concurrent must be ≥ 1."""
    global _ENCODE_SEMAPHORE
    with _ENCODE_SEM_LOCK:
        if _ENCODE_SEMAPHORE is None:
            _ENCODE_SEMAPHORE = threading.BoundedSemaphore(max(1, int(max_concurrent)))
        return _ENCODE_SEMAPHORE


def _get_prefetch_semaphore(max_concurrent: int) -> threading.BoundedSemaphore:
    """Singleton prefetch gate, sized one below the encode cap (min 1) so
    background read-ahead can never hold every encode slot — a foreground
    segment the player is waiting on always has a reachable slot. Acquired
    BEFORE the global encode semaphore, so total prefetch encodes in flight
    process-wide stay ≤ max_concurrent-1."""
    global _PREFETCH_SEMAPHORE
    with _ENCODE_SEM_LOCK:
        if _PREFETCH_SEMAPHORE is None:
            _PREFETCH_SEMAPHORE = threading.BoundedSemaphore(max(1, int(max_concurrent) - 1))
        return _PREFETCH_SEMAPHORE


# ----------------------------------------------------------------------
# Quality ladder. Standard ABR rungs used by every modern streaming
# service. Each rung gets its own segment cache under q/<name>/ — when
# the user (or hls.js's auto-quality logic) switches mid-playback the
# new segments encode fresh; previously-watched rungs stay cached on
# disk for the session lifetime so going back to a level is instant.
#
# Bitrates target visually-good output at the chosen height on the
# `veryfast` preset (which we use everywhere for NAS-friendly encode
# speed). Lower rungs use less audio bandwidth too — at 360p nobody
# notices 96kbps AAC.
# ----------------------------------------------------------------------


@dataclass(frozen=True)
class QualityLevel:
    name: str            # display label and URL slug ("720p", "1080p", …)
    height: int          # output height in pixels — width derived to keep source aspect
    crf: int             # x264 constant rate factor; lower = higher quality
    maxrate_kbps: int    # VBR cap — bitrate floats up to this for hard scenes
    preset: str          # x264 preset — slower = better quality at same CRF
    audio_kbps: int      # audio bitrate (per-rung; 360p doesn't need 192kbps audio)

    @property
    def bitrate_kbps(self) -> int:
        """Approximate steady-state bitrate for master-playlist
        BANDWIDTH advertising. With CRF it varies; this is the rough
        average we expect on typical content (live action). Hard
        sources (high-motion sports, anime gradients) will run higher
        toward maxrate."""
        # ~60% of maxrate is a reasonable VBR average target across
        # typical content for CRF 20 at h.264 main/high.
        return int(self.maxrate_kbps * 0.6)


# Highest first so the master playlist lists the best rung first
# (HLS best practice — players prefer higher rungs if bandwidth allows).
#
# CRF 20 is "visually transparent to source" at 720p+; CRF 22 at lower
# resolutions where artifacts are less visible anyway. maxrate caps
# pathological scenes so a single chaotic shot doesn't balloon disk +
# network use. Presets slow down as resolution climbs because the
# quality-per-bit improvement matters more at higher pixel counts and
# the per-segment ffmpeg cost still finishes inside our user-visible
# latency budget on a NAS box.
_STANDARD_LADDER = (
    QualityLevel("2160p", 2160, 20, 40000, "medium",   192),
    QualityLevel("1440p", 1440, 20, 20000, "fast",     192),
    QualityLevel("1080p", 1080, 20, 12000, "fast",     192),
    QualityLevel( "720p",  720, 20,  6000, "fast",     128),
    QualityLevel( "480p",  480, 22,  2500, "veryfast", 128),
    QualityLevel( "360p",  360, 22,  1500, "veryfast",  96),
)


def _rung_min_source_dim(rung: QualityLevel) -> int:
    """Smallest source max-dimension that qualifies for this rung.
    Cinematic content (2.35:1, 2:1) ships as 1920×800 or 1920×960
    but is still "1080p" by industry convention — what matters is
    the LARGER dimension matching the rung's class. So 1080p needs
    source max-dim ≥ 1920; 720p needs ≥ 1280; etc."""
    # 16:9 width for the rung's height — rounded to keep integer math
    return (rung.height * 16 // 9 // 2) * 2


def _build_ladder(source_width: Optional[int],
                  source_height: Optional[int],
                  ceiling_height: int) -> List[QualityLevel]:
    """Filter the standard ladder to rungs the source can fill AND
    the operator allows.

    Source-compat: rung qualifies when max(source_w, source_h) ≥ the
    rung's 16:9-equivalent max-dim. Lets cinematic 1920×960 sources
    legitimately show up at the 1080p rung (max-dim 1920 ≥ 1920) —
    something a naive `source_height ≥ 1080` check rejects.

    Operator ceiling stays height-named: video_height=1080 means
    "no rung above 1080p". A 4K source on a 720p-ceiling household
    only sees 720p/480p/360p.

    Always include at least the lowest rung so streams play even when
    the probe fails — a 1500kbps 360p fallback is better than nothing.
    """
    src_max_dim = max(source_width or 0, source_height or 0) or 99999
    rungs: List[QualityLevel] = []
    for q in _STANDARD_LADDER:
        if q.height > (ceiling_height or 99999):
            continue
        if src_max_dim < _rung_min_source_dim(q):
            continue
        rungs.append(q)
    if not rungs:
        rungs = [_STANDARD_LADDER[-1]]  # 360p baseline
    return rungs


def _pick_default_quality(rungs: List[QualityLevel],
                          target_height: int) -> QualityLevel:
    """Pick the ladder rung whose height is closest to (but not above)
    the operator's preferred default. The result is what hls.js
    auto-selects as the starting variant, and what segment endpoints
    fall back to when called without an explicit quality."""
    eligible = [r for r in rungs if r.height <= target_height]
    if eligible:
        return max(eligible, key=lambda r: r.height)
    # target below the lowest available rung — give the lowest we have
    return min(rungs, key=lambda r: r.height)


# Sidecar subtitle extensions we'll discover next to the video file.
# Mirrors krevon.server.api.media.SUBTITLE_EXTENSIONS so the player
# sees what the player-box mpv subs-auto sees. `.vtt` is web-native;
# everything else gets converted via ffmpeg at session start.
_SIDECAR_EXTS = (".vtt", ".srt", ".ass", ".ssa", ".sub")

# Embedded subtitle codecs ffmpeg can losslessly convert to WebVTT.
# Image-based subs (hdmv_pgs_subtitle, dvb_subtitle, dvd_subtitle)
# can't be — they'd need OCR or burn-in; skipped at v1.
_TEXT_SUB_CODECS = frozenset({
    "subrip", "srt", "ass", "ssa", "mov_text", "webvtt", "text",
})


@dataclass
class SubtitleTrack:
    """A single subtitle source available for a session — either a
    sidecar file next to the video, or an embedded text stream we
    can ffmpeg-extract to WebVTT.

    `vtt_path` is filled in lazily by ensure_vtt(); start_session
    only DISCOVERS tracks (cheap), the actual extraction runs on
    first /subs/{idx}/subs.vtt fetch (~100-500ms)."""
    idx: int
    label: str
    lang: str                              # ISO 639-1/2 if known, else ""
    source: str                            # "sidecar" | "embedded"
    sidecar_path: Optional[str] = None     # source: sidecar
    stream_index: Optional[int] = None     # source: embedded (ffmpeg 0:s:N)
    vtt_path: Optional[str] = None         # cached output path


@dataclass
class BroadcasterConfig:
    """Operator-tunable encoder + session settings, mirrored from
    main_config.json's `ppv_stream` block. Originally defined in
    ppv_stream_broadcaster (Phase A); kept here as the surviving home
    after C.5 deleted that module. The shape is preserved for
    operator-config back-compat: same keys, same defaults."""
    enabled: bool = True
    subtitle_burn_in: bool = False     # legacy, unused by web_hls
    video_height: int = 720
    video_fps: int = 30                # legacy, unused by web_hls
    video_bitrate_kbps: int = 3000
    audio_bitrate_kbps: int = 128
    x264_preset: str = "veryfast"
    hls_segment_seconds: int = 6
    max_concurrent: int = 4
    idle_timeout_seconds: int = 300


@dataclass
class _WebHlsConfig:
    """Subset of BroadcasterConfig actually used by the on-demand path.
    Built from BroadcasterConfig at session start so a config tweak in
    main_config.json carries over without code changes."""
    video_height: int = 720
    video_bitrate_kbps: int = 3000
    audio_bitrate_kbps: int = 128
    x264_preset: str = "veryfast"
    hls_segment_seconds: int = 6
    max_concurrent: int = 4


def _config_from_broadcaster(bc) -> _WebHlsConfig:
    """Mirror the fields off BroadcasterConfig that affect output
    quality + cadence. Anything PPV-specific (subtitle burn-in,
    enabled gate, idle timeout) we ignore here."""
    return _WebHlsConfig(
        video_height=int(getattr(bc, "video_height", 720)),
        video_bitrate_kbps=int(getattr(bc, "video_bitrate_kbps", 3000)),
        audio_bitrate_kbps=int(getattr(bc, "audio_bitrate_kbps", 128)),
        x264_preset=str(getattr(bc, "x264_preset", "veryfast") or "veryfast"),
        hls_segment_seconds=int(getattr(bc, "hls_segment_seconds", 6) or 6),
        max_concurrent=int(getattr(bc, "max_concurrent", 4) or 4),
    )


class WebHlsSession:
    """Per-session state for the on-demand HLS pipeline.

    A session ties together:
      * the source file's realpath
      * the per-session work dir (where playlist + cached segments live)
      * per-segment locks (so two concurrent fetches for the same
        segment don't double-encode)
      * a `last_touch_at` timestamp for the idle reaper
    """

    def __init__(self, *, token_id: str, entry_uuid: str,
                 source_realpath: str, duration_seconds: float,
                 config: _WebHlsConfig, preferred_audio_lang: Optional[str] = None,
                 preferred_subtitle_lang: Optional[str] = None):
        if duration_seconds <= 0:
            raise ValueError("duration_seconds must be > 0")
        self.token_id = token_id
        self.entry_uuid = entry_uuid
        self.source_realpath = source_realpath
        self.duration_seconds = float(duration_seconds)
        self.config = config
        self.preferred_audio_lang = (preferred_audio_lang or "").strip() or None
        self.preferred_subtitle_lang = (preferred_subtitle_lang or "").strip() or None
        # idx of the subtitle track to default-ON (DEFAULT=YES in the
        # master playlist), or -1 = all off. Resolved in start() once
        # subtitle_tracks are discovered, from preferred_subtitle_lang.
        self.default_subtitle_idx = -1
        # ffmpeg audio map argument. Defaults to the first audio track;
        # overridden to the language-matched track in the registry's
        # start() once we've probed the source's audio streams.
        self.audio_map_arg = "0:a:0?"
        self.created_at = time.monotonic()
        self.last_touch_at = self.created_at
        self.output_dir = os.path.join(_SESSION_ROOT, token_id)
        # Master playlist is now ALWAYS the entry URL (no separate
        # "media playlist only" mode). It references one media playlist
        # per quality variant + per subtitle track. hls.js handles
        # variant selection automatically + supports user override via
        # hls.currentLevel.
        self.master_path = os.path.join(self.output_dir, "master.m3u8")
        # Quality ladder filled in by the registry's start() right
        # after construction — depends on source resolution probe.
        self.qualities: List[QualityLevel] = []
        self.default_quality: Optional[QualityLevel] = None
        # Per-(quality_name, segment_idx) locks so two concurrent
        # fetches for the same segment-at-same-quality don't double-
        # encode. Different qualities of the same segment can encode
        # in parallel (subject to the global encode semaphore).
        self._segment_locks: Dict[Tuple[str, int], threading.Lock] = {}
        self._locks_lock = threading.Lock()
        # Subtitle tracks discovered at session start (sidecar +
        # embedded text streams). Extraction to WebVTT happens lazily
        # in subtitle_vtt_path() — see the WebVTT-cache section below.
        self.subtitle_tracks: List[SubtitleTrack] = []
        self._subtitle_locks: Dict[int, threading.Lock] = {}
        # Read-ahead prefetch: a small background pool that keeps the next
        # _PREFETCH_AHEAD segments warm on disk so the player never blocks
        # on a cold encode. Created lazily on first segment request so a
        # session that never streams costs nothing. `_prefetch_inflight`
        # dedupes against in-progress jobs; `_closed` stops scheduling
        # once the session is being torn down.
        self._prefetch_executor: Optional[ThreadPoolExecutor] = None
        self._prefetch_inflight: set = set()
        # Where the player last asked (quality, segment): queued read-
        # ahead for any other quality, or from before a seek, is dropped
        # before it encodes — a seek plus two ABR switches used to queue
        # ~18 encodes nobody would watch (2026-10-06).
        self._prefetch_target: Optional[Tuple[str, int]] = None
        self._prefetch_lock = threading.Lock()
        self._closed = False
        # Sliding-window eviction state: furthest segment index requested
        # so far (all rungs share the timeline). See _EVICT_BEHIND.
        self._evict_head = 0
        self._evict_lock = threading.Lock()

    @property
    def segment_count(self) -> int:
        """Number of segments in the static playlist. Uses ceil so the
        last segment captures any tail under hls_segment_seconds."""
        seg = self.config.hls_segment_seconds
        if seg <= 0:
            seg = 6
        return max(1, int((self.duration_seconds + seg - 1) // seg))

    def touch(self) -> None:
        self.last_touch_at = time.monotonic()

    # ------------------------------------------------------------------
    # Playlist generation. Static — one shot at session start.
    # ------------------------------------------------------------------

    def write_playlist(self) -> None:
        """Generate all playlists for the session:

          - one media playlist per quality variant under q/<name>/playlist.m3u8
          - one media playlist per subtitle track under subs/<idx>/playlist.m3u8
          - the master playlist at master.m3u8 referencing all of them

        Called once at session start + lazily on cache-miss if any of
        the playlist files vanished (e.g. external janitor wiped them)."""
        os.makedirs(self.output_dir, exist_ok=True)
        # ---- Per-quality media playlists ----
        for q in self.qualities:
            self._write_quality_media_playlist(q)
        # ---- Subtitle media playlists ----
        for tr in self.subtitle_tracks:
            self._write_subtitle_media_playlist(tr)
        # ---- Master playlist ----
        self._write_master_playlist()

    def _write_quality_media_playlist(self, q: QualityLevel) -> None:
        """One media playlist per quality rung. Same segment count +
        durations regardless of rung — only the bytes-on-the-wire
        differ between rungs."""
        sub_dir = os.path.join(self.output_dir, "q", q.name)
        os.makedirs(sub_dir, exist_ok=True)
        path = os.path.join(sub_dir, "playlist.m3u8")
        seg = self.config.hls_segment_seconds
        count = self.segment_count
        total = self.duration_seconds
        lines = [
            "#EXTM3U",
            "#EXT-X-VERSION:3",
            f"#EXT-X-TARGETDURATION:{seg}",
            "#EXT-X-PLAYLIST-TYPE:VOD",
            "#EXT-X-MEDIA-SEQUENCE:0",
        ]
        for i in range(count):
            start = i * seg
            length = min(seg, total - start)
            if length <= 0:
                break
            lines.append(f"#EXTINF:{length:.3f},")
            lines.append(f"seg_{i}.ts")
        lines.append("#EXT-X-ENDLIST")
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
            fh.write("\n".join(lines) + "\n")
        os.replace(tmp, path)

    def _write_subtitle_media_playlist(self, tr: SubtitleTrack) -> None:
        """Per-track subtitle 'playlist' — single segment covering the
        whole timeline, pointing at subs.vtt. hls.js fetches the .vtt
        lazily when the user enables the track."""
        sub_dir = os.path.join(self.output_dir, "subs", str(tr.idx))
        os.makedirs(sub_dir, exist_ok=True)
        path = os.path.join(sub_dir, "playlist.m3u8")
        # Some players reject EXT-X-TARGETDURATION values that are
        # smaller than the EXTINF — keep it >= length.
        total = int(self.duration_seconds) + 1
        lines = [
            "#EXTM3U",
            "#EXT-X-VERSION:3",
            f"#EXT-X-TARGETDURATION:{total}",
            "#EXT-X-PLAYLIST-TYPE:VOD",
            "#EXT-X-MEDIA-SEQUENCE:0",
            f"#EXTINF:{self.duration_seconds:.3f},",
            "subs.vtt",
            "#EXT-X-ENDLIST",
        ]
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
            fh.write("\n".join(lines) + "\n")
        os.replace(tmp, path)

    def _write_master_playlist(self) -> None:
        """Master playlist referencing every quality variant + every
        subtitle track. hls.js exposes the qualities via hls.levels
        for the picker UI; the subtitle tracks via hls.subtitleTracks.

        Subtitles: DEFAULT=NO + AUTOSELECT=NO on every track UNLESS the
        show set a `preferred_subtitle_lang` — in which case the
        matching track is marked DEFAULT=YES+AUTOSELECT=YES so hls.js
        (and Safari native HLS) auto-enable it. With no preference,
        subs stay off until the viewer picks one via the player's
        subtitle menu (auto-enable was surprising otherwise)."""
        lines = ["#EXTM3U", "#EXT-X-VERSION:3"]
        default_idx = self.default_subtitle_idx
        # Subtitle media declarations come first per HLS spec
        # convention.
        for tr in self.subtitle_tracks:
            name = (tr.label or f"Track {tr.idx + 1}").replace('"', "'")
            lang_attr = f',LANGUAGE="{tr.lang}"' if tr.lang else ""
            is_default = (tr.idx == default_idx)
            flags = ("DEFAULT=YES,AUTOSELECT=YES,FORCED=NO,"
                     if is_default else "DEFAULT=NO,AUTOSELECT=NO,FORCED=NO,")
            lines.append(
                '#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="subs",'
                f'NAME="{name}"{lang_attr},'
                f'{flags}'
                f'URI="subs/{tr.idx}/playlist.m3u8"'
            )
        # One STREAM-INF entry per quality variant. hls.js auto-
        # selects the highest variant the connection can sustain, and
        # the player UI exposes a manual override via hls.levels +
        # hls.currentLevel. BANDWIDTH is required by HLS spec —
        # video bitrate + audio bitrate + ~10% overhead margin.
        # RESOLUTION is advisory (hls.js uses it to label the level
        # for the user); actual scaling happens in -vf scale during
        # encode and preserves source aspect. NAME is what the picker
        # shows ("720p" / "1080p" / etc).
        subs_attr = ',SUBTITLES="subs"' if self.subtitle_tracks else ''
        for q in self.qualities:
            bw_bps = (q.bitrate_kbps + q.audio_kbps) * 1000
            bw_bps = int(bw_bps * 1.1)  # ~10% packetization overhead
            # Approximate 16:9 width for the RESOLUTION attribute.
            # Actual frame width comes from ffmpeg scale=-2:HEIGHT
            # which preserves source aspect; this is a hint for the UI.
            approx_w = ((q.height * 16 // 9) // 2) * 2
            lines.append(
                f'#EXT-X-STREAM-INF:BANDWIDTH={bw_bps},'
                f'RESOLUTION={approx_w}x{q.height},'
                f'NAME="{q.name}"{subs_attr}'
            )
            lines.append(f"q/{q.name}/playlist.m3u8")
        tmp = self.master_path + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
            fh.write("\n".join(lines) + "\n")
        os.replace(tmp, self.master_path)

    def find_quality(self, name: str) -> Optional[QualityLevel]:
        """Look up a quality rung by its display name. Returns None
        when the requested name isn't in this session's ladder —
        callers (segment endpoint) translate that into 404."""
        for q in self.qualities:
            if q.name == name:
                return q
        return None

    def _resolve_default_subtitle_idx(self) -> int:
        """idx of the subtitle track to auto-enable (DEFAULT=YES), or -1
        when none. Driven by the per-show `preferred_subtitle_lang`:
        when set, pick the matching-language track (sidecar preferred
        over embedded); when unset, subtitles stay OFF by default
        (-1) — the historical behavior."""
        pref = (self.preferred_subtitle_lang or "").strip()
        if not pref:
            return -1
        aliases = _lang_alias_set(pref)
        matches = [t for t in self.subtitle_tracks
                   if (t.lang or "").lower().strip() in aliases]
        if not matches:
            return -1
        sidecar = [t for t in matches if t.source == "sidecar"]
        return (sidecar or matches)[0].idx

    # ------------------------------------------------------------------
    # WebVTT extraction (lazy — runs on first /subs/{idx}/subs.vtt fetch).
    # ------------------------------------------------------------------

    def _subtitle_lock(self, idx: int) -> threading.Lock:
        with self._locks_lock:
            lk = self._subtitle_locks.get(idx)
            if lk is None:
                lk = threading.Lock()
                self._subtitle_locks[idx] = lk
            return lk

    def subtitle_vtt_path(self, track_idx: int) -> str:
        """Return the on-disk path to a track's WebVTT file, extracting
        it on first call. Raises FileNotFoundError if `track_idx` isn't
        a known track, RuntimeError on extraction failure."""
        track = None
        for t in self.subtitle_tracks:
            if t.idx == track_idx:
                track = t
                break
        if track is None:
            raise FileNotFoundError(f"subtitle track {track_idx} not found")
        out_path = os.path.join(
            self.output_dir, "subs", str(track_idx), "subs.vtt",
        )
        if os.path.isfile(out_path) and os.path.getsize(out_path) > 0:
            return out_path
        lock = self._subtitle_lock(track_idx)
        with lock:
            if os.path.isfile(out_path) and os.path.getsize(out_path) > 0:
                return out_path
            sem = _get_encode_semaphore(self.config.max_concurrent)
            with sem:
                self._extract_subtitle(track, out_path)
        track.vtt_path = out_path
        return out_path

    def _extract_subtitle(self, track: SubtitleTrack, out_path: str) -> None:
        """Run ffmpeg to convert a sidecar file or extract an embedded
        text stream into a WebVTT file at `out_path`. Atomic via
        .tmp rename."""
        os.makedirs(os.path.dirname(out_path), exist_ok=True)
        tmp = out_path + ".tmp.vtt"
        if track.source == "sidecar":
            # Sidecar → WebVTT. ffmpeg can read every extension in
            # _SIDECAR_EXTS and emit WebVTT directly. `.vtt` source
            # still benefits — normalizes line endings + ensures the
            # WEBVTT signature is present.
            cmd = [
                "ffmpeg", "-y", "-nostdin", "-loglevel", "error",
                "-i", track.sidecar_path,
                "-c:s", "webvtt",
                "-f", "webvtt",
                tmp,
            ]
        else:
            # Embedded stream → WebVTT. stream_index is the
            # subtitle-only ordinal we computed during discovery,
            # so `0:s:<n>` selects the right stream.
            cmd = [
                "ffmpeg", "-y", "-nostdin", "-loglevel", "error",
                "-i", self.source_realpath,
                "-map", f"0:s:{int(track.stream_index)}",
                "-c:s", "webvtt",
                "-f", "webvtt",
                tmp,
            ]
        t0 = time.monotonic()
        try:
            proc = subprocess.run(
                cmd, capture_output=True, text=True,
                timeout=_SEGMENT_ENCODE_TIMEOUT_SECONDS,
            )
        except subprocess.TimeoutExpired as e:
            try: os.remove(tmp)
            except FileNotFoundError: pass
            raise RuntimeError(
                f"subtitle extract timed out for track {track.idx}",
            ) from e
        elapsed = time.monotonic() - t0
        if proc.returncode != 0 or not os.path.isfile(tmp) \
                or os.path.getsize(tmp) == 0:
            stderr_tail = (proc.stderr or "").strip().splitlines()[-5:]
            try: os.remove(tmp)
            except FileNotFoundError: pass
            raise RuntimeError(
                f"ffmpeg subtitle extract failed (rc={proc.returncode}): "
                f"{' | '.join(stderr_tail)}"
            )
        os.replace(tmp, out_path)
        _log.info("web_hls %s sub %d (%s) extracted in %.2fs",
                  self.token_id, track.idx, track.label, elapsed)

    # ------------------------------------------------------------------
    # Segment encoding. Each segment is a fresh ffmpeg run.
    # ------------------------------------------------------------------

    def _segment_lock(self, quality_name: str, idx: int) -> threading.Lock:
        key = (quality_name, idx)
        with self._locks_lock:
            lk = self._segment_locks.get(key)
            if lk is None:
                lk = threading.Lock()
                self._segment_locks[key] = lk
            return lk

    # ------------------------------------------------------------------
    # Cache eviction (see the _EVICT_BEHIND block at the top of the file).
    # ------------------------------------------------------------------

    def _note_request_and_evict(self, idx: int) -> None:
        """Track the playhead and drop segments that have fallen out of
        the sliding window. Called from segment_path for FOREGROUND
        requests only (prefetch must not move the head — a stale queued
        prefetch landing after a rewind would snap the window forward
        and evict what the player is actually consuming).

        The head advances with playback, and RE-CENTERS on a rewind
        beyond the window so a seek-back never evicts its own segments.
        Forward segments left over after a re-center stay timeline-valid
        and are reused, then evicted as the head passes them again.
        Cheap: a couple of listdirs per request."""
        with self._evict_lock:
            if idx > self._evict_head:
                self._evict_head = idx
            elif idx < self._evict_head - _EVICT_BEHIND:
                self._evict_head = idx          # rewind — re-center
            cutoff = self._evict_head - _EVICT_BEHIND
        if cutoff > 0:
            self._evict_segments_below(cutoff)

    def _evict_segments_below(self, cutoff: int) -> None:
        """Delete seg_N.ts with N < cutoff under every rung dir.
        Unlinking a file a response is currently streaming is safe on
        Linux (the open fd stays valid); a far-behind segment can't be
        mid-encode (per-segment locks + the window's distance)."""
        qroot = os.path.join(self.output_dir, "q")
        try:
            rungs = os.listdir(qroot)
        except OSError:
            return
        for rung in rungs:
            rdir = os.path.join(qroot, rung)
            try:
                names = os.listdir(rdir)
            except OSError:
                continue
            for nm in names:
                if not (nm.startswith("seg_") and nm.endswith(".ts")):
                    continue
                try:
                    n = int(nm[4:-3])
                except ValueError:
                    continue
                if n < cutoff:
                    try:
                        os.remove(os.path.join(rdir, nm))
                    except OSError:
                        pass

    def _ensure_cache_headroom(self) -> None:
        """Hard floor: refuse to start an encode when the cache volume
        is nearly full. Tries an emergency evict (keep only ±2 segments
        around this session's head) before giving up, so one runaway
        session degrades itself rather than failing every session with
        opaque ENOSPC mid-write."""
        def _free() -> Optional[int]:
            try:
                # shutil's free is statvfs' f_bavail * f_frsize where
                # there is statvfs; it also answers on Windows.
                return shutil.disk_usage(self.output_dir).free
            except OSError:
                return None
        free = _free()
        if free is None or free >= _MIN_FREE_BYTES:
            return
        _log.warning(
            "web_hls cache volume low (%.0f MB free) — emergency-evicting "
            "session %s's window", free / 1e6, self.token_id[:8])
        with self._evict_lock:
            head = self._evict_head
        self._evict_segments_below(max(0, head - 2))
        free = _free()
        if free is not None and free < _MIN_FREE_BYTES:
            raise RuntimeError(
                f"web_hls cache volume nearly full ({free / 1e6:.0f} MB "
                f"free < {_MIN_FREE_BYTES / 1e6:.0f} MB floor) — refusing "
                f"to encode; close idle sessions or raise the tmpfs size")

    def segment_path(self, quality_name: str, idx: int,
                     _from_prefetch: bool = False) -> str:
        """Return the on-disk path for segment `idx` at the named
        quality rung, encoding it if necessary. Synchronous — the
        caller blocks until the segment is ready (or raises on
        encode failure).

        Concurrent requests for the SAME (quality, segment) serialise
        on the per-pair lock; different (quality, segment) pairs may
        both proceed up to the global encode semaphore cap.

        Raises FileNotFoundError if quality unknown or idx out of
        range, RuntimeError on ffmpeg failure.
        """
        quality = self.find_quality(quality_name)
        if quality is None:
            raise FileNotFoundError(f"unknown quality {quality_name!r}")
        if idx < 0 or idx >= self.segment_count:
            raise FileNotFoundError(f"segment {idx} out of range")
        if not _from_prefetch:
            self._note_request_and_evict(idx)
        out_path = os.path.join(self.output_dir, "q", quality.name,
                                f"seg_{idx}.ts")
        if os.path.isfile(out_path) and os.path.getsize(out_path) > 0:
            return out_path

        lock = self._segment_lock(quality.name, idx)
        with lock:
            # Double-check after acquiring the lock — another thread
            # may have produced the file while we were waiting.
            if os.path.isfile(out_path) and os.path.getsize(out_path) > 0:
                return out_path
            self._ensure_cache_headroom()
            sem = _get_encode_semaphore(self.config.max_concurrent)
            with sem:
                self._encode_segment(quality, idx, out_path)
        return out_path

    # ------------------------------------------------------------------
    # Read-ahead prefetch.
    # ------------------------------------------------------------------

    def prefetch_ahead(self, quality_name: str, current_idx: int) -> None:
        """Eagerly encode the next _PREFETCH_AHEAD segments (at the same
        quality) in the background so they're warm before the player asks.

        Non-blocking: schedules jobs and returns immediately. Idempotent —
        segments already on disk or already in-flight are skipped, so the
        warm window simply slides forward as `current_idx` advances and
        never extends past _PREFETCH_AHEAD ahead of the playhead. Must NOT
        be called from inside segment_path()/_encode_segment() — only from
        the request boundary — or prefetch would recursively re-arm itself
        and run away to end-of-file."""
        if self._closed:
            return
        # With only one encode slot, background prefetch competes for the
        # SAME permit a foreground (player-blocking) segment needs — a seek
        # or cold segment could visibly stall behind read-ahead. The
        # prefetch gate is max(1, max_concurrent-1), which is still 1 at
        # max_concurrent=1, so the only real protection is to not schedule
        # prefetch at all on a single-slot box. (Review pass 2, #10.)
        if int(getattr(self.config, "max_concurrent", 4) or 4) <= 1:
            return
        quality = self.find_quality(quality_name)
        if quality is None:
            return
        with self._prefetch_lock:
            self._prefetch_target = (quality.name, int(current_idx))
        executor = self._ensure_prefetch_executor()
        if executor is None:
            return
        for k in range(1, _PREFETCH_AHEAD + 1):
            idx = current_idx + k
            if idx >= self.segment_count:
                break
            key = (quality.name, idx)
            out_path = os.path.join(self.output_dir, "q", quality.name,
                                    f"seg_{idx}.ts")
            with self._prefetch_lock:
                if self._closed:
                    return
                if key in self._prefetch_inflight:
                    continue
                if os.path.isfile(out_path) and os.path.getsize(out_path) > 0:
                    continue
                self._prefetch_inflight.add(key)
            try:
                executor.submit(self._prefetch_one, quality.name, idx, key)
            except RuntimeError:
                # Executor already shut down (session tearing down).
                with self._prefetch_lock:
                    self._prefetch_inflight.discard(key)
                return

    def _ensure_prefetch_executor(self) -> Optional[ThreadPoolExecutor]:
        if self._closed:
            return None
        ex = self._prefetch_executor
        if ex is not None:
            return ex
        with self._prefetch_lock:
            if self._closed:
                return None
            if self._prefetch_executor is None:
                self._prefetch_executor = ThreadPoolExecutor(
                    max_workers=_PREFETCH_WORKERS,
                    thread_name_prefix=f"hls-prefetch-{self.token_id[:8]}",
                )
            return self._prefetch_executor

    def _prefetch_stale(self, quality_name: str, idx: int) -> bool:
        """Read-ahead the player has moved away from: another quality,
        or outside the window ahead of where it last asked."""
        with self._prefetch_lock:
            target = self._prefetch_target
        if target is None:
            return False
        q, at = target
        return q != quality_name or not (at < idx <= at + _PREFETCH_AHEAD)

    def _prefetch_one(self, quality_name: str, idx: int, key) -> None:
        try:
            if self._closed:
                return
            # Prefetch gate (sized max_concurrent-1) caps total background
            # encodes process-wide one below the encode cap, so a foreground
            # request the player is waiting on always has a reachable slot.
            # Acquired OUTSIDE segment_path's global encode semaphore →
            # ordering is prefetch-sem → segment-lock → encode-sem (acyclic,
            # no deadlock; foreground never touches the prefetch gate).
            if self._prefetch_stale(quality_name, idx):
                return
            with _get_prefetch_semaphore(self.config.max_concurrent):
                if self._closed or self._prefetch_stale(quality_name, idx):
                    return
                # Reuses segment_path → per-segment lock + global semaphore,
                # so a prefetch and an on-demand request for the same segment
                # dedupe naturally rather than double-encoding.
                # _from_prefetch: prefetch must NOT move the eviction head
                # (a stale queued prefetch after a rewind would snap the
                # window forward and evict in-use segments).
                self.segment_path(quality_name, idx, _from_prefetch=True)
        except Exception as e:  # noqa: BLE001
            _log.debug("web_hls %s prefetch seg %d failed: %s",
                       self.token_id, idx, e)
        finally:
            with self._prefetch_lock:
                self._prefetch_inflight.discard(key)

    def _encode_segment(self, quality: QualityLevel,
                        idx: int, out_path: str) -> None:
        cfg = self.config
        seg = cfg.hls_segment_seconds
        start = idx * seg
        length = min(seg, self.duration_seconds - start)
        if length <= 0:
            raise RuntimeError(f"segment {idx} has non-positive length")

        # `-ss <start>` BEFORE `-i <source>` does fast input seek to
        # the nearest preceding keyframe — ~instant on any container
        # that has an index. `-t <length>` caps the output duration.
        # `-force_key_frames "expr:gte(t,0)"` forces an IDR at the
        # very start of the output so every .ts is independently
        # decodable by hls.js.
        #
        # CRITICAL: each segment's TIMESTAMPS must reflect its
        # absolute position on the timeline. Within a single HLS
        # playlist (no EXT-X-DISCONTINUITY markers between segments)
        # hls.js expects monotonic PTS across the whole playlist —
        # seg_0 starts at PTS=0, seg_100 starts at PTS=600 (at 6s/seg).
        # If we leave PTS at zero in every segment, hls.js sees the
        # seek as 'restart from the beginning' and jumps back to t=0
        # — which is the bug from the C.2.1 first cut.
        #
        # ffmpeg behavior with `-ss` before `-i`: input timestamps are
        # rebased to 0 at the seek point. We restore them to absolute
        # via `-output_ts_offset <start>` so the output .ts carries
        # PTS values starting at the segment's true timeline position.
        # Per-quality params come off the QualityLevel; the operator's
        # max_concurrent + hls_segment_seconds still come from cfg.
        #
        # CRF + maxrate (VBR with a cap) — gives quality close to the
        # source on average, with a hard ceiling so a single hard
        # scene can't blow up disk + bandwidth. This is what Netflix
        # / YouTube / Plex use; fixed-bitrate CBR (which we used in
        # the first cut) under-spends on easy scenes and over-
        # compresses hard ones, producing visible artifacts even at
        # nominally "high" bitrates.
        #
        # -profile:v high -level 4.2 — 4.2 supports up to 1080p60 +
        # higher reference frames + slightly larger DPB than 4.1.
        # Still in the universally-supported H.264 envelope.
        cmd = [
            *_nice_prefix(),
            "ffmpeg", "-y", "-nostdin", "-loglevel", "error",
            "-ss", f"{start:.3f}",
            "-i", self.source_realpath,
            "-t", f"{length:.3f}",
            "-map", "0:v:0", "-map", self.audio_map_arg,
            # Video codec args come from the central encoder helper so the
            # GPU master can emit h264_nvenc (env KREVON_VIDEO_ENCODER) while
            # the NAS/players stay on libx264. Quality model preserved:
            # constant-quality (crf/cq) with a VBR cap (maxrate/bufsize),
            # profile high / level 4.2 / yuv420p. -vf scale stays here.
            *_video_codec_args(
                crf=quality.crf, preset=quality.preset,
                maxrate_kbps=quality.maxrate_kbps, height=quality.height,
            ),
            "-vf", f"scale=-2:{quality.height}",
            "-force_key_frames", "expr:gte(t,0)",
            "-c:a", "aac",
            "-b:a", f"{quality.audio_kbps}k",
            "-ac", "2",
            # Trim mux delays so the .ts starts cleanly without the
            # default 0.7s pre-roll padding hls.js doesn't need.
            "-muxdelay", "0",
            "-muxpreload", "0",
            # Shift output PTS so the .ts carries absolute timeline
            # timestamps. Without this, seg_100 would have the same
            # timestamps as seg_0 → seeking forward jumps back to 0.
            "-output_ts_offset", f"{start:.3f}",
            "-f", "mpegts",
            out_path + ".tmp",
        ]
        _log.debug("web_hls %s seg %d: %s", self.token_id, idx, " ".join(cmd))
        t0 = time.monotonic()
        try:
            proc = subprocess.run(
                cmd, capture_output=True, text=True,
                timeout=_SEGMENT_ENCODE_TIMEOUT_SECONDS,
            )
        except subprocess.TimeoutExpired as e:
            try: os.remove(out_path + ".tmp")
            except FileNotFoundError: pass
            raise RuntimeError(f"segment {idx} encode timed out") from e
        elapsed = time.monotonic() - t0
        if proc.returncode != 0:
            stderr_tail = (proc.stderr or "").strip().splitlines()[-5:]
            try: os.remove(out_path + ".tmp")
            except FileNotFoundError: pass
            raise RuntimeError(
                f"ffmpeg failed for segment {idx} (rc={proc.returncode}): "
                f"{' | '.join(stderr_tail)}"
            )
        # Atomic rename so a half-written .ts never gets served.
        os.replace(out_path + ".tmp", out_path)
        _log.info("web_hls %s seg %d@%s ready in %.2fs",
                  self.token_id, idx, quality.name, elapsed)

    # ------------------------------------------------------------------
    # Teardown.
    # ------------------------------------------------------------------

    def cleanup(self) -> None:
        """Remove the per-session work dir. Safe to call repeatedly."""
        # Stop scheduling prefetch and tear the pool down first so no
        # background encode races the work-dir removal below.
        self._closed = True
        executor = None
        with self._prefetch_lock:
            executor = self._prefetch_executor
            self._prefetch_executor = None
        if executor is not None:
            executor.shutdown(wait=False, cancel_futures=True)
        try:
            shutil.rmtree(self.output_dir)
        except FileNotFoundError:
            pass
        except Exception as e:  # noqa: BLE001
            _log.warning("web_hls %s cleanup failed: %s", self.token_id, e)


class WebHlsRegistry:
    """Process-wide singleton holding active sessions. Handles the
    idle reaper. acquire()/get()/release() mirror the PPV pattern so
    the surrounding code reads the same."""

    def __init__(self):
        self._sessions: Dict[str, WebHlsSession] = {}
        self._lock = threading.Lock()
        os.makedirs(_SESSION_ROOT, exist_ok=True)
        self._reaper_stop = threading.Event()
        self._reaper_thread = threading.Thread(
            target=self._reaper_loop, name="web-hls-reaper", daemon=True,
        )
        self._reaper_thread.start()

    def start(self, *, token_id: str, entry_uuid: str,
              source_realpath: str, duration_seconds: float,
              broadcaster_config,
              preferred_audio_lang: Optional[str] = None,
              preferred_subtitle_lang: Optional[str] = None) -> WebHlsSession:
        cfg = _config_from_broadcaster(broadcaster_config)
        with self._lock:
            existing = self._sessions.get(token_id)
            if existing is not None:
                existing.touch()
                return existing
            sess = WebHlsSession(
                token_id=token_id,
                entry_uuid=entry_uuid,
                source_realpath=source_realpath,
                duration_seconds=duration_seconds,
                config=cfg,
                preferred_audio_lang=preferred_audio_lang,
                preferred_subtitle_lang=preferred_subtitle_lang,
            )
            # Resolve the preferred audio track once (probe is cheap).
            # Falls back to the first track when there's no preference
            # or no language match — never goes silent.
            if sess.preferred_audio_lang:
                try:
                    a_idx = probe_audio_index_for_lang(
                        source_realpath, sess.preferred_audio_lang)
                    if a_idx is not None:
                        sess.audio_map_arg = f"0:a:{a_idx}?"
                        _log.info("web_hls %s: audio lang %r -> track a:%d",
                                  token_id, sess.preferred_audio_lang, a_idx)
                except Exception as e:  # noqa: BLE001
                    _log.debug("web_hls audio lang probe failed: %s", e)
            # Build the quality ladder. Probe both source dimensions
            # — cinematic content (2.35:1, 2:1) is 1080p-class even
            # when its encoded height is below 1080 (e.g. 1920×960).
            # _build_ladder uses max(w,h) to compare against the rung's
            # 16:9-equivalent threshold so those sources legitimately
            # offer 1080p. Probe is cheap (~50 ms); fall back to the
            # full ladder filtered by ceiling only if it fails.
            src_w, src_h = probe_video_dims(source_realpath)
            sess.qualities = _build_ladder(src_w, src_h, cfg.video_height)
            sess.default_quality = _pick_default_quality(
                sess.qualities, cfg.video_height,
            )
            # Discover subtitle tracks before writing the playlist —
            # the master playlist references them up front. Discovery
            # is cheap (one os.listdir + one ffprobe); extraction to
            # WebVTT is deferred until /subs/N/subs.vtt is fetched.
            try:
                sess.subtitle_tracks = list(
                    _discover_sidecar_tracks(source_realpath)
                )
                sess.subtitle_tracks.extend(
                    _discover_embedded_tracks(
                        source_realpath,
                        start_idx=len(sess.subtitle_tracks),
                    )
                )
            except Exception as e:  # noqa: BLE001
                _log.debug("subtitle discovery failed for %s: %s",
                           source_realpath, e)
                sess.subtitle_tracks = []
            # Resolve which subtitle track (if any) to auto-enable from
            # the show's preferred_subtitle_lang, now that tracks exist.
            sess.default_subtitle_idx = sess._resolve_default_subtitle_idx()
            if sess.default_subtitle_idx >= 0:
                _log.info("web_hls %s: subtitle lang %r -> default track %d",
                          token_id, sess.preferred_subtitle_lang,
                          sess.default_subtitle_idx)
            sess.write_playlist()
            self._sessions[token_id] = sess
            _log.info(
                "web_hls %s started: uuid=%s segs=%d dur=%.1fs "
                "qualities=%s default=%s subs=%d",
                token_id, entry_uuid, sess.segment_count,
                duration_seconds,
                [q.name for q in sess.qualities],
                sess.default_quality.name if sess.default_quality else "?",
                len(sess.subtitle_tracks),
            )
            return sess

    def get(self, token_id: str) -> Optional[WebHlsSession]:
        with self._lock:
            return self._sessions.get(token_id)

    def release(self, token_id: str, *, reason: str = "explicit") -> None:
        with self._lock:
            sess = self._sessions.pop(token_id, None)
        if sess is not None:
            _log.info("web_hls %s stopping (%s)", token_id, reason)
            sess.cleanup()

    def active_count(self) -> int:
        with self._lock:
            return len(self._sessions)

    def active(self):
        """Snapshot for admin/status endpoints. Mirrors the shape PPV's
        old broadcaster registry returned so the admin page can show
        both PPV and library sessions in one list."""
        now = time.monotonic()
        out = []
        with self._lock:
            for sess in self._sessions.values():
                # Segments live under q/<rung>/seg_N.ts — the old
                # root-level listdir never matched, so the admin page
                # always claimed 0 cached segments. Count across rungs.
                cached = 0
                qroot = os.path.join(sess.output_dir, "q")
                try:
                    for rung in os.listdir(qroot):
                        try:
                            cached += sum(
                                1 for f in os.listdir(os.path.join(qroot, rung))
                                if f.startswith("seg_") and f.endswith(".ts")
                            )
                        except OSError:
                            pass
                except OSError:
                    pass
                out.append({
                    "token_id": sess.token_id,
                    "source": os.path.basename(sess.source_realpath),
                    "uptime_seconds": round(now - sess.created_at, 1),
                    "idle_seconds": round(now - sess.last_touch_at, 1),
                    "alive": True,
                    "segments_ready": cached,
                    "segments_total": sess.segment_count,
                })
        return out

    def _reaper_loop(self) -> None:
        while not self._reaper_stop.wait(30):
            now = time.monotonic()
            to_reap = []
            with self._lock:
                for tid, sess in self._sessions.items():
                    age = now - sess.created_at
                    idle = now - sess.last_touch_at
                    if age < _MIN_SESSION_AGE_BEFORE_REAP_SECONDS:
                        continue
                    if idle >= _IDLE_TIMEOUT_SECONDS:
                        to_reap.append(tid)
            for tid in to_reap:
                self.release(tid, reason="idle_reaped")


_REGISTRY: Optional[WebHlsRegistry] = None
_REGISTRY_LOCK = threading.Lock()


def get_registry() -> WebHlsRegistry:
    global _REGISTRY
    with _REGISTRY_LOCK:
        if _REGISTRY is None:
            _REGISTRY = WebHlsRegistry()
        return _REGISTRY
