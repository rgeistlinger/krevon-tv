"""Generate an episode still by grabbing a representative frame from
the video file itself.

The escape hatch for the long tail of classic TV that NO metadata
provider has stills for (TMDB, TVmaze, TheTVDB are all thin on old
shows — e.g. Cagney & Lacey: 125 eps, 0 stills anywhere). We always
have the media file, so a frame grab gives 100% coverage.

`grab_frame` is a pure ffmpeg helper (no DB / API deps) so the
library layer can own storage + the DB write and call this for the
pixels. `Progress` is a tiny in-memory singleton for the bulk
per-show pass (mirrors chapter_progress) so the detail page can poll
a status line — bulk runs one ffmpeg at a time in a daemon thread
(same don't-thrash-the-Synology posture as the transcode worker).
"""
from __future__ import annotations

import logging
import os
import shutil
import subprocess
import threading
from typing import Any, Dict, Optional

_log = logging.getLogger("Krevon.episode_still_gen")


def grab_frame(realpath: str, duration: Optional[float],
               dest_path: str, *, timeout: float = 90.0) -> bool:
    """Write one representative JPEG frame of `realpath` to
    `dest_path` (atomic). Returns True on success.

    Heuristic: input-seek (fast) to ~30% of the runtime — past
    cold opens / titles, before end credits — then let ffmpeg's
    `thumbnail` filter pick the most representative frame in that
    window. ~30% with no duration falls back to a blind 120s.
    """
    if shutil.which("ffmpeg") is None:
        _log.warning("grab_frame: ffmpeg not found")
        return False
    if not os.path.isfile(realpath):
        _log.warning("grab_frame: source missing %s", realpath)
        return False

    try:
        d = float(duration) if duration else 0.0
    except (TypeError, ValueError):
        d = 0.0
    if d > 40:
        ts = min(max(d * 0.30, 15.0), d - 20.0)
    else:
        ts = 120.0  # unknown/short — blind guess, still better than none

    os.makedirs(os.path.dirname(dest_path) or ".", exist_ok=True)
    # Temp MUST keep an image extension — ffmpeg's image2 muxer
    # infers the codec from the output suffix; a bare ".tmp" makes
    # it fail to pick a format. `-update 1` is required on ffmpeg
    # 7.x to write a single fixed-name image (else it warns/wants a
    # %d pattern). `-f image2` pins the muxer regardless of suffix.
    tmp = dest_path + ".part.jpg"
    cmd = [
        "ffmpeg", "-nostdin", "-y",
        "-ss", f"{ts:.3f}", "-i", realpath,
        "-vf", "thumbnail,scale='min(1280,iw)':-2",
        "-frames:v", "1", "-q:v", "3",
        "-f", "image2", "-update", "1",
        tmp,
    ]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True,
                            timeout=timeout)
    except subprocess.TimeoutExpired:
        _log.warning("grab_frame: ffmpeg timed out for %s", realpath)
        _safe_unlink(tmp)
        return False
    except Exception as e:  # noqa: BLE001
        _log.warning("grab_frame: ffmpeg failed to launch: %s", e)
        return False

    if r.returncode != 0 or not os.path.isfile(tmp) \
            or os.path.getsize(tmp) < 1024:
        _log.warning("grab_frame: ffmpeg rc=%s for %s — %s",
                     r.returncode, realpath,
                     (r.stderr or "")[-300:])
        _safe_unlink(tmp)
        return False
    try:
        os.chmod(tmp, 0o644)
    except OSError:
        pass
    os.replace(tmp, dest_path)
    return True


def _safe_unlink(p: str) -> None:
    try:
        os.unlink(p)
    except OSError:
        pass


# ---- Bulk per-show progress (in-memory, single pass at a time) -------

class _Progress:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._s: Dict[str, Any] = {
            "state": "idle",   # idle | running | done | error
            "tag": "",
            "total": 0, "done": 0, "filled": 0, "failed": 0,
            "current": "", "error": "",
        }

    def start(self, tag: str, total: int) -> bool:
        with self._lock:
            if self._s["state"] == "running":
                return False
            self._s.update({"state": "running", "tag": tag,
                            "total": total, "done": 0, "filled": 0,
                            "failed": 0, "current": "", "error": ""})
            return True

    def tick(self, *, current: str = "", filled: bool = False,
             failed: bool = False) -> None:
        with self._lock:
            self._s["done"] += 1
            if filled:
                self._s["filled"] += 1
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
