"""Centralized video-encoder selection for the master's transcode paths.

The encoder is a HOST-SPECIFIC hardware decision (does THIS box have an
NVENC-capable GPU?), not a synced user preference — so it is driven by the
`KREVON_VIDEO_ENCODER` environment variable, NOT main_config.json. The NAS
and player boxes never set it and stay on CPU `libx264` (zero behavior
change); a master with an NVIDIA GPU sets `KREVON_VIDEO_ENCODER=h264_nvenc`
in its compose env. This keeps the choice off the confs/DB sync path so a
player without a GPU never inherits an encoder it can't run.

If a non-CPU encoder is requested but isn't actually available in this
container's ffmpeg, we fall back to libx264 (logged at INFO — self-healing,
not a warning) so a misconfig degrades gracefully instead of breaking
transcode.

Usage (callers keep their own -vf/scale, -force_key_frames, audio args):

    from krevon import video_encoder as venc
    cmd = ["ffmpeg", ..., "-map", "0:v:0", "-map", amap,
           *venc.video_codec_args(preset=q.preset, crf=q.crf,
                                  maxrate_kbps=q.maxrate_kbps),
           "-vf", f"scale=-2:{q.height}", ...]
"""

from __future__ import annotations

import functools
import logging
import os
import subprocess
from typing import List, Optional

_log = logging.getLogger("Krevon.video_encoder")

CPU_ENCODER = "libx264"

# Encoders this helper knows how to build correct ffmpeg/mpv options for,
# by family: each speaks its own dialect for quality and speed. Anything
# else (Intel QSV, VAAPI, ...) would get libx264-style flags it doesn't
# understand, so an unknown value falls back to libx264 (logged) instead
# of producing a broken command. The Mac and Windows server apps added
# VideoToolbox (every Mac), AMD AMF and Windows' own Media Foundation
# encoder (2026-11-30); each dialect was tried on real hardware (an
# Apple Silicon Mac; a Radeon Pro 450 under Windows). QSV waits for an
# Intel machine to try it on.
_FAMILY = {
    CPU_ENCODER: "cpu",
    "h264_nvenc": "nvenc",
    "h264_videotoolbox": "videotoolbox",
    "h264_amf": "amf",
    "h264_mf": "mf",
}
_SUPPORTED_ENCODERS = set(_FAMILY)

# KREVON_VIDEO_ENCODER=auto (the server apps set it): the first of these
# that works on this machine, else libx264.
AUTO = "auto"
#
# On Windows only NVENC: trying AMF's test frame on a Radeon Pro 450
# under Boot Camp's driver hung the GPU for 20 s and Windows reset the
# driver (AMD's "driver timeout" dialog) at every server start, and the
# Media Foundation encoder goes through the same driver (2026-11-30).
# NVENC's test fails cleanly without an NVIDIA card. AMF and Media
# Foundation stay available by name (KREVON_VIDEO_ENCODER=h264_amf).
_AUTO_ORDER = {
    "darwin": ("h264_videotoolbox",),
    "win32": ("h264_nvenc",),
}

# A process that has resolved its encoder passes it on to the helpers it
# starts (screen renders, transcodes), so they don't test the hardware
# again each time.
_CHECKED_ENV = "KREVON_VIDEO_ENCODER_CHECKED"
# ... and whether VideoToolbox has a constant-quality mode here (1 / 0).
_VT_CQ_ENV = "KREVON_VIDEOTOOLBOX_CQ"

# The hardware test encodes one 1280x720 frame. Smaller frames false-fail:
# NVENC has a minimum frame size, and an Intel Mac's VideoToolbox encoder
# (Intel HD 530, macOS 15) refused 256x256 with -12903 "Cannot create
# compression session" while encoding 720p and 1080p fine (2026-12-02):
# every Intel Mac server fell back to libx264.
_PROBE_SOURCE = "testsrc=size=1280x720:rate=30:duration=0.2"


def _pass_on(enc: str) -> str:
    os.environ[_CHECKED_ENV] = enc
    return enc

# x264 speed preset → AMF's three-way quality/speed choice.
_X264_TO_AMF_QUALITY = {
    "ultrafast": "speed", "superfast": "speed", "veryfast": "speed",
    "faster": "speed", "fast": "balanced", "medium": "balanced",
    "slow": "quality", "slower": "quality", "veryslow": "quality",
}


def family(encoder: str) -> str:
    """"cpu", "nvenc", "videotoolbox", "amf" or "mf"; "cpu" for anything
    else (libx265 and the like keep the x264-style options)."""
    if encoder.endswith("_nvenc"):
        return "nvenc"
    return _FAMILY.get(encoder, "cpu")


def is_hardware(encoder: str) -> bool:
    return family(encoder) != "cpu"


def quality_0_100(crf: int) -> int:
    """An x264 CRF as the 0-100 quality VideoToolbox and Media Foundation
    take (higher is better): CRF 18 → 68, 20 → 64, 23 → 59, 28 → 50."""
    return max(1, min(100, round(100 - 1.8 * int(crf))))


# libx264 speed presets → NVENC p-state presets (p1 fastest … p7 slowest/best).
_X264_TO_NVENC_PRESET = {
    "ultrafast": "p1",
    "superfast": "p1",
    "veryfast": "p2",
    "faster": "p3",
    "fast": "p4",
    "medium": "p5",
    "slow": "p6",
    "slower": "p7",
    "veryslow": "p7",
}


def is_nvenc(encoder: str) -> bool:
    return encoder.endswith("_nvenc")


def x264_preset_to_nvenc(preset: str) -> str:
    """Map an x264 speed preset name to the nvenc p-state preset (p1..p7).
    Used by callers that build encoder options as a string (e.g. mpv
    `--ovcopts`) rather than an ffmpeg arg list."""
    return _X264_TO_NVENC_PRESET.get(preset, "p4")


@functools.lru_cache(maxsize=8)
def _encoder_available(name: str) -> bool:
    """True if `name` is a usable ffmpeg encoder. libx264 is assumed present
    (it's baked into the image); anything else is probed via `ffmpeg
    -encoders` once and cached."""
    if name == CPU_ENCODER:
        return True
    try:
        out = subprocess.run(
            ["ffmpeg", "-hide_banner", "-encoders"],
            capture_output=True, text=True, timeout=10,
        )
        for line in out.stdout.splitlines():
            parts = line.split()
            # ffmpeg -encoders rows look like: " V....D h264_nvenc  NVIDIA ..."
            if len(parts) >= 2 and parts[1] == name:
                return True
    except Exception as e:  # noqa: BLE001
        _log.info("ffmpeg encoder probe failed (%s); assuming %r unavailable",
                  e, name)
    return False


def _probe(name: str, extra: List[str]):
    """One test frame through `name`: (worked, ffmpeg's complaint)."""
    r = subprocess.run(
        ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
         "-f", "lavfi", "-i", _PROBE_SOURCE,
         "-frames:v", "1", "-c:v", name, *extra, "-f", "null", "-"],
        capture_output=True, text=True, timeout=20, stdin=subprocess.DEVNULL,
    )
    return r.returncode == 0, (r.stderr or "").strip().replace("\n", " ")[:200]


@functools.lru_cache(maxsize=4)
def _hw_encoder_functional(name: str) -> bool:
    """True if `name` can ACTUALLY encode on this box right now.

    `ffmpeg -encoders` (see `_encoder_available`) only proves the encoder is
    compiled in — NOT that the underlying hardware works. A GPU that's absent,
    or wedged (e.g. NVENC after the GSP firmware fails to boot on a warm
    reboot), still lists `h264_nvenc` but fails EVERY encode with "No capable
    devices"/-22. Trusting the listing alone produces broken transcodes instead
    of degrading to CPU. So we run a 1-frame test encode (_PROBE_SOURCE: big
    enough for every encoder's minimum) and only keep the hardware encoder if
    it actually succeeds. VideoToolbox is tried by bitrate, the mode every
    Mac's encoder has; constant quality is a separate question
    (videotoolbox_constant_quality).

    Cached for the process lifetime — a container recreate (the exact moment GPU
    state changes, e.g. after a reset) starts a fresh process that re-probes.
    libx264 is never probed (it's always present); only non-CPU encoders are."""
    extra = ["-b:v", "2000k"] if family(name) == "videotoolbox" else []
    try:
        ok, why = _probe(name, extra)
        if ok:
            return True
        _log.info("%s functional probe failed: %s — GPU not usable, will use %s",
                  name, why, CPU_ENCODER)
        return False
    except Exception as e:  # noqa: BLE001
        _log.info("%s functional probe error (%s); treating hardware encoder "
                  "as unavailable, will use %s", name, e, CPU_ENCODER)
        return False


def videotoolbox_constant_quality() -> bool:
    """Whether this Mac's VideoToolbox encoder takes a constant quality
    (-q:v). Apple silicon's does; an Intel Mac's doesn't ("-q:v qscale not
    available for encoder", Intel HD 530, 2026-12-02), and every encode
    asking for it failed, so there it encodes by bitrate
    (_crf_to_kbps). Tested once; the answer goes to the helpers the server
    starts with the encoder (_VT_CQ_ENV)."""
    known = (os.environ.get(_VT_CQ_ENV) or "").strip()
    if known in ("0", "1"):
        return known == "1"
    try:
        ok, why = _probe("h264_videotoolbox", ["-q:v", str(quality_0_100(20))])
    except Exception as e:  # noqa: BLE001
        ok, why = False, str(e)
    if not ok:
        _log.info("h264_videotoolbox has no constant-quality mode on this Mac "
                  "(%s); encoding by bitrate", why)
    os.environ[_VT_CQ_ENV] = "1" if ok else "0"
    return ok


def _crf_to_kbps(crf: int, height: Optional[int] = None) -> int:
    """A bitrate for an x264 CRF where the encoder only takes a bitrate:
    6 Mb/s at CRF 20 for a 1080p picture, half for every 6 CRF steps, as
    x264's own scale goes (CRF 18 → 7.6 Mb/s, 23 → 4.2, 28 → 2.4), and
    for another height by its pixel count to the power 0.75 (720p: 0.54 of
    1080p's). An unknown height counts as 1080p."""
    kbps = 6000 * 2 ** ((20 - int(crf)) / 6)
    if height:
        kbps *= ((int(height) / 1080) ** 2) ** 0.75
    return max(200, int(round(kbps)))


@functools.lru_cache(maxsize=1)
def configured_encoder() -> str:
    """The video encoder this process should use, resolved once.

    Reads `KREVON_VIDEO_ENCODER` (default `libx264`). If a non-CPU encoder is
    requested but unsupported, not compiled in, or non-functional on this box's
    hardware, falls back to libx264."""
    want = (os.environ.get("KREVON_VIDEO_ENCODER") or CPU_ENCODER).strip() or CPU_ENCODER
    if want == CPU_ENCODER:
        return CPU_ENCODER
    checked = (os.environ.get(_CHECKED_ENV) or "").strip()
    if checked in _SUPPORTED_ENCODERS:
        return checked
    if want == AUTO:
        import sys
        for cand in _AUTO_ORDER.get(sys.platform, ()):
            if _encoder_available(cand) and _hw_encoder_functional(cand):
                _log.info("video encoder: using hardware encoder %s", cand)
                if family(cand) == "videotoolbox":
                    videotoolbox_constant_quality()
                return _pass_on(cand)
        _log.info("video encoder: no hardware encoder works here; using %s",
                  CPU_ENCODER)
        return _pass_on(CPU_ENCODER)
    # Only use encoders we can emit correct options for; otherwise a repo
    # puller on different hardware who sets e.g. h264_qsv would get broken
    # libx264-style flags. Unsupported -> safe libx264 fallback (logged).
    if want not in _SUPPORTED_ENCODERS:
        _log.info("KREVON_VIDEO_ENCODER=%r is not a supported encoder "
                  "(supported: %s); using %s", want,
                  sorted(_SUPPORTED_ENCODERS), CPU_ENCODER)
        return CPU_ENCODER
    if not _encoder_available(want):
        _log.info("KREVON_VIDEO_ENCODER=%r not available in this ffmpeg; "
                  "falling back to %s", want, CPU_ENCODER)
        return _pass_on(CPU_ENCODER)
    # Compiled in, but is the GPU actually usable? A wedged/absent GPU lists the
    # encoder yet fails every encode — probe before committing so we degrade to
    # libx264 instead of emitting broken transcode commands.
    if not _hw_encoder_functional(want):
        return _pass_on(CPU_ENCODER)
    _log.info("video encoder: using hardware encoder %s", want)
    if family(want) == "videotoolbox":
        videotoolbox_constant_quality()
    return _pass_on(want)


def video_codec_args(
    *,
    crf: int,
    preset: str,
    maxrate_kbps: Optional[int] = None,
    profile: Optional[str] = "high",
    level: Optional[str] = "4.2",
    pix_fmt: Optional[str] = "yuv420p",
    encoder: Optional[str] = None,
    height: Optional[int] = None,
) -> List[str]:
    """Build the `-c:v …` argument slice for the configured (or given)
    encoder, translating the libx264-style (preset, crf) quality target into
    the right dialect.

    Quality model preserved across encoders: constant-quality with a VBR
    cap (maxrate/bufsize) — what we already used for libx264, and the closest
    NVENC equivalent (`-rc vbr -cq N -b:v 0` + maxrate). Callers append their
    own -vf/scale, -force_key_frames, and audio args. `height`, the output's
    height when the caller scales, sets the bitrate where an encoder has
    no constant quality (VideoToolbox on an Intel Mac).
    """
    enc = encoder or configured_encoder()
    args: List[str] = ["-c:v", enc]

    fam = family(enc)
    if fam == "nvenc":
        args += [
            "-preset", _X264_TO_NVENC_PRESET.get(preset, "p4"),
            "-rc", "vbr",
            "-cq", str(crf),
            # -b:v 0 lets -cq drive quality; maxrate (below) is the hard cap.
            "-b:v", "0",
        ]
    elif fam == "videotoolbox":
        if videotoolbox_constant_quality():
            # Constant quality (-q:v) with maxrate as the cap, like the rest.
            args += ["-q:v", str(quality_0_100(crf))]
        else:
            # An Intel Mac: by bitrate, under the cap when there is one.
            kbps = _crf_to_kbps(crf, height)
            if maxrate_kbps is not None:
                kbps = min(kbps, maxrate_kbps * 3 // 4)
            args += ["-b:v", f"{kbps}k"]
    elif fam == "amf":
        # Constant QP three above the CRF (at the CRF itself AMF's files
        # came out half again the size of libx264's, a Radeon Pro 450,
        # 2026-11-30); maxrate is ignored by CQP, so a capped call uses
        # peak-constrained VBR under the cap instead.
        args += ["-quality", _X264_TO_AMF_QUALITY.get(preset, "balanced")]
        if maxrate_kbps is not None:
            args += ["-rc", "vbr_peak", "-b:v", f"{maxrate_kbps * 3 // 4}k"]
        else:
            qp = str(min(51, int(crf) + 3))
            args += ["-rc", "cqp", "-qp_i", qp, "-qp_p", qp, "-qp_b", qp]
    elif fam == "mf":
        # Windows' own encoder takes no profile or level names and wants
        # NV12 frames from the hardware path ("format negotiation failed"
        # with yuv420p).
        args += ["-hw_encoding", "1"]
        if maxrate_kbps is not None:
            # Quality mode doesn't keep to maxrate: peak-constrained VBR.
            args += ["-rate_control", "pc_vbr", "-b:v", f"{maxrate_kbps * 3 // 4}k"]
        else:
            args += ["-rate_control", "quality", "-quality", str(quality_0_100(crf))]
        profile = level = None
        if pix_fmt is not None:
            pix_fmt = "nv12"
    else:  # libx264 / generic CPU
        args += ["-preset", preset, "-crf", str(crf)]

    if maxrate_kbps is not None:
        args += ["-maxrate", f"{maxrate_kbps}k", "-bufsize", f"{2 * maxrate_kbps}k"]
    if profile is not None:
        args += ["-profile:v", profile]
    if level is not None:
        args += ["-level", level]
    if pix_fmt is not None:
        args += ["-pix_fmt", pix_fmt]
    return args


def live_encoder() -> str:
    """The encoder for the Live TV broadcast: the configured one, except
    Windows' Media Foundation encoder, which needs NV12 frames that mpv's
    --ovcopts can't ask for — libx264 there."""
    enc = configured_encoder()
    return CPU_ENCODER if family(enc) == "mf" else enc


def live_ovcopts(encoder: str, *, preset: str, v_kbps: int, gop: int) -> str:
    """mpv --ovcopts for the Live TV broadcast: a steady rate with no
    lookahead (the HLS muxing is paced in real time). The libx264 and
    NVENC strings are the ones the broadcaster always used."""
    fam = family(encoder)
    if fam == "nvenc":
        return (f"preset={x264_preset_to_nvenc(preset)},tune=ull,rc=cbr,"
                f"b={v_kbps}000,maxrate={v_kbps}000,bufsize={v_kbps}000,"
                f"g={gop},profile=main,level=4.0")
    if fam == "videotoolbox":
        return (f"realtime=1,b={v_kbps}000,maxrate={v_kbps}000,"
                f"bufsize={v_kbps}000,g={gop},profile=main,level=4.0")
    if fam == "amf":
        return (f"usage=lowlatency,quality=speed,rc=cbr,b={v_kbps}000,"
                f"maxrate={v_kbps}000,bufsize={v_kbps}000,g={gop},"
                f"profile=main,level=4.0")
    return (f"preset={preset},tune=zerolatency,b={v_kbps}000,"
            f"maxrate={int(v_kbps * 1.2)}000,bufsize={v_kbps * 2}000,"
            f"g={gop},keyint_min={gop},profile=main,level=4.0")
