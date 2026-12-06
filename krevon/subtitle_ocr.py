"""OCR image-based subtitle streams into a .srt sidecar.

Why this exists
---------------
The in-browser player's subtitle picker (A.5) supports text-based
subs only — image formats (PGS, VOBSUB) need OCR or burn-in. Burn-in
is explicitly ruled out (commits to one language, kills the
toggle), so OCR is the path. The pipeline drops a .srt next to the
source; the existing sidecar discovery in web_hls picks it up and
the picker lights up naturally.

Scope
-----
PGS only at v1. PGS is the modern Blu-ray subtitle format, OCRs
cleanly (Tesseract gets ~95% accuracy on clean white-on-black
Blu-ray text), and `pgsrip` reads a PGS track (taken out with ffmpeg) with Tesseract.

VOBSUB (DVD) is deliberately deferred — pgsrip is PGS-only, no
mature Python lib does VOBSUB cleanly, and the long tail of
modern user libraries skews PGS. Marked `unsupported` in the
agent's state file so VOBSUB files don't get re-scanned every
tick. Will revisit when the wild-user data shows real demand.

Phase D.2 of in-browser playback. 2026-05-21.
"""
from __future__ import annotations

import logging
import os
import shutil
from typing import List, Optional, Tuple

_log = logging.getLogger("Krevon.subtitle_ocr")


# Codecs we can OCR vs ones we explicitly skip. Mirrors the buckets
# in scripts/find_image_subs.py.
PGS_CODECS = frozenset({"hdmv_pgs_subtitle", "pgssub"})
VOBSUB_CODECS = frozenset({"dvd_subtitle", "dvb_subtitle"})


def list_image_sub_codecs(realpath: str) -> List[str]:
    """ffprobe `realpath` and return the codec names of every
    image-based subtitle stream (PGS, VOBSUB, DVB). Empty list when
    there are none or probe fails."""
    cmd = [
        "ffprobe", "-v", "error",
        "-select_streams", "s",
        "-show_entries", "stream=codec_name",
        "-of", "default=noprint_wrappers=1:nokey=1",
        realpath,
    ]
    try:
        import subprocess
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
    except Exception:  # noqa: BLE001
        return []
    if proc.returncode != 0:
        return []
    codecs = [
        ln.strip().lower()
        for ln in (proc.stdout or "").splitlines()
        if ln.strip()
    ]
    return [c for c in codecs
            if c in PGS_CODECS or c in VOBSUB_CODECS]


def has_text_or_sidecar_subs(realpath: str) -> bool:
    """True when the file already has some kind of player-pickable
    subs — text-based embedded streams OR a sidecar next to it. We
    skip OCR for these (the existing pipeline handles them) so the
    agent only spends CPU on files that actually need it."""
    # Sidecar?
    try:
        from krevon import web_hls
        if web_hls._discover_sidecar_tracks(realpath):
            return True
    except Exception:
        pass
    # Embedded text?
    cmd = [
        "ffprobe", "-v", "error",
        "-select_streams", "s",
        "-show_entries", "stream=codec_name",
        "-of", "default=noprint_wrappers=1:nokey=1",
        realpath,
    ]
    try:
        import subprocess
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
    except Exception:  # noqa: BLE001
        return False
    if proc.returncode != 0:
        return False
    from krevon.web_hls import _TEXT_SUB_CODECS
    for ln in (proc.stdout or "").splitlines():
        if ln.strip().lower() in _TEXT_SUB_CODECS:
            return True
    return False


def classify(realpath: str) -> str:
    """Return one of:
      'no_image_subs' — nothing to OCR (no image subs, or text/sidecar already)
      'pgs'           — has PGS streams we can OCR
      'vobsub'        — image subs but VOBSUB only (v1 unsupported)
    """
    if has_text_or_sidecar_subs(realpath):
        return "no_image_subs"
    codecs = list_image_sub_codecs(realpath)
    if not codecs:
        return "no_image_subs"
    if any(c in PGS_CODECS for c in codecs):
        return "pgs"
    if any(c in VOBSUB_CODECS for c in codecs):
        return "vobsub"
    return "no_image_subs"


# ----------------------------------------------------------------------
# OCR drivers
# ----------------------------------------------------------------------


def unavailable_reason() -> Optional[str]:
    """Why this server can't read picture subtitles, or None when it
    can: it needs tesseract and the pgsrip package (ffmpeg takes the
    track out)."""
    missing = [name for name in ("tesseract",)
               if shutil.which(name) is None]
    try:
        import importlib.util
        if importlib.util.find_spec("pgsrip") is None:
            missing.append("pgsrip")
    except (ImportError, ValueError):
        missing.append("pgsrip")
    if not missing:
        return None
    try:
        from krevon import install_kind
        if install_kind.is_server_app():
            return ("not in the Mac and Windows server apps yet; "
                    "a Docker server has it")
    except Exception:  # noqa: BLE001
        pass
    return "this server lacks " + ", ".join(missing)


def pgs_streams(realpath: str) -> List[Tuple[int, str]]:
    """[(stream index, language tag or "")] for each PGS subtitle stream
    in the file, in file order."""
    cmd = ["ffprobe", "-v", "error", "-select_streams", "s",
           "-show_entries", "stream=index,codec_name:stream_tags=language",
           "-of", "json", realpath]
    try:
        import json
        import subprocess
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
        data = json.loads(proc.stdout or "{}") if proc.returncode == 0 else {}
    except Exception:  # noqa: BLE001
        return []
    out = []
    for st in data.get("streams") or []:
        if (st.get("codec_name") or "").lower() in PGS_CODECS:
            lang = ((st.get("tags") or {}).get("language") or "").lower()
            out.append((int(st.get("index", 0)), lang))
    return out


def _streams_for(streams: List[Tuple[int, str]], langs: List[str]
                 ) -> List[Tuple[int, str]]:
    """The PGS streams to read, one per wanted language: the first one
    tagged with it; a file whose PGS streams carry no language at all
    gives its first one to the first wanted language."""
    picked = []
    for lang in langs:
        for idx, tag in streams:
            if tag == lang:
                picked.append((idx, lang))
                break
    if not picked and streams and not any(tag for _i, tag in streams):
        picked.append((streams[0][0], langs[0]))
    return picked


def ocr_pgs_to_sidecar(realpath: str,
                      languages: Optional[List[str]] = None
                      ) -> Tuple[bool, Optional[str]]:
    """OCR the file's PGS subtitles into `<basename>.<lang>.srt` beside
    it, one per requested language that has a PGS track.

    The track is taken out with ffmpeg into a temporary .sup and pgsrip
    reads that (2026-12-02: it used mkvextract, from MKVToolNix, which
    the Mac and Windows server apps don't carry and only .mkv files
    have). A sidecar already there is never replaced.

    Returns (success, error_or_None). `success=True` means at least
    one sidecar was written. We treat 'pgsrip ran clean but didn't
    produce a file' as a failure — the file probably has only
    non-text-recognizable bitmaps (rare, but happens).

    languages: ISO 639-3 codes (e.g. ['eng']). Default ['eng'].
    """
    if not os.path.isfile(realpath):
        return False, f"source not found: {realpath}"
    if shutil.which("tesseract") is None:
        return False, "tesseract binary not installed"

    langs = [l.lower() for l in (languages or ["eng"])]
    picked = _streams_for(pgs_streams(realpath), langs)
    if not picked:
        return False, "no PGS track in the requested languages"

    import subprocess
    import sys as _sys
    import tempfile
    from krevon.low_priority import nice_prefix
    directory = os.path.dirname(realpath)
    video_base = os.path.splitext(os.path.basename(realpath))[0]
    produced: List[str] = []
    errors: List[str] = []
    with tempfile.TemporaryDirectory(prefix="krevon-pgs-") as tmp:
        for idx, lang in picked:
            # pgsrip reads the language from the name: <base>.<lang>.sup
            sup = os.path.join(tmp, f"{video_base}.{lang}.sup")
            try:
                proc = subprocess.run(
                    ["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", realpath,
                     "-map", f"0:{idx}", "-c", "copy", sup],
                    capture_output=True, text=True, timeout=600)
            except Exception as e:  # noqa: BLE001
                errors.append(f"ffmpeg could not take out track {idx}: {e}")
                continue
            if proc.returncode != 0 or not os.path.isfile(sup) \
                    or os.path.getsize(sup) == 0:
                tail = " | ".join((proc.stderr or "").strip().splitlines()[-3:])
                errors.append(f"ffmpeg could not take out track {idx}: {tail}")
                continue
            # Run pgsrip in a CHILD process so we can run it niced —
            # otherwise Tesseract burns every core it can get and starves
            # the FastAPI event loop on a small NAS. The healthcheck went
            # unhealthy mid-OCR on first prod run for exactly this reason.
            # `nice -n 15` puts the process at low priority so the kernel
            # always preempts it for foreground work. OMP_THREAD_LIMIT=1
            # plus OMP_NUM_THREADS=1 keeps Tesseract single-threaded so
            # one rip can't saturate all four cores.
            code = (
                "import sys; "
                "from pgsrip import pgsrip, Sup, Options; "
                "from babelfish import Language; "
                "opts = Options(languages={Language(sys.argv[2])}, overwrite=False); "
                "print('PGSRIP_RESULT=' + repr(pgsrip.rip(Sup(sys.argv[1]), opts)))"
            )
            cmd = nice_prefix(15) + [_sys.executable, "-c", code, sup, lang]
            env = dict(os.environ)
            env.setdefault("OMP_THREAD_LIMIT", "1")
            env.setdefault("OMP_NUM_THREADS", "1")
            try:
                # Cap at 30 min per track — a 2hr Blu-ray on a NAS with
                # single-threaded Tesseract lands well under this.
                proc = subprocess.run(cmd, capture_output=True, text=True,
                                      env=env, timeout=1800)
            except subprocess.TimeoutExpired:
                errors.append("pgsrip timed out after 30 minutes")
                continue
            except Exception as e:  # noqa: BLE001
                errors.append(f"pgsrip subprocess launch failed: {e}")
                continue
            if proc.returncode != 0:
                tail = " | ".join((proc.stderr or "").strip().splitlines()[-5:])
                errors.append(f"pgsrip subprocess exit {proc.returncode}: "
                              f"{tail or '(no stderr)'}")
                continue
            # pgsrip names its output with the alpha-2 code
            # (<base>.en.srt), beside the .sup.
            for entry in os.listdir(tmp):
                if not (entry.lower().endswith(".srt")
                        and entry.startswith(video_base + ".")):
                    continue
                src = os.path.join(tmp, entry)
                dst = os.path.join(directory, entry)
                if os.path.getsize(src) == 0 or os.path.exists(dst):
                    continue
                try:
                    shutil.copyfile(src, dst + ".part")
                    os.replace(dst + ".part", dst)
                    produced.append(dst)
                except OSError as e:
                    errors.append(f"could not write {dst}: {e}")
                os.remove(src)
    if not produced:
        return False, ("; ".join(errors) or
                       "pgsrip completed but produced no .srt sidecars")
    _log.info("OCR'd %d PGS sidecar(s) for %s: %s",
              len(produced), realpath, [os.path.basename(p) for p in produced])
    return True, None
