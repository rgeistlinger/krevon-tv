"""Is this file a copy of that one? — audio cross-correlation.

On 2026-09-30 every duplicate question (Zelda, Salute Your Shorts,
Highlander, the Care Bears pairs) was settled by hand with this exact
method: take two 20-second windows of the new file's soundtrack, slide
each along the existing file's soundtrack, and see whether it lines up
somewhere. Titles and numbers can be wrong; the soundtrack can't. A
different encode, resolution or even edit of the same episode still
correlates strongly, and any two different episodes don't.

Mono 1 kHz PCM is plenty for dialogue/music structure and keeps a full
hour-long episode to ~14 MB.
"""
from __future__ import annotations

import logging
import subprocess
from typing import Any, Dict, Iterable, List, Optional, Tuple

_log = logging.getLogger("Krevon.audio_match")

SR = 1000
WINDOW_SECONDS = 20
FRACTIONS = (0.25, 0.75)
# Both windows at or above → same recording. Measured 2026-09-30:
# genuine copies 0.40 (VHS vs DVD) to 1.0 (same master); different
# episodes of the same show ≤ 0.28 even sharing a theme song.
MATCH = 0.35
# PAL releases run 25/23.976 = 4.3% fast. Over a 20 s window that's
# almost a second of drift, which smears the correlation of a genuine
# copy down to ~0.4 (Salute Your Shorts PAL DVD vs NTSC VHS). Each
# window is also tried re-timed by these factors.
SPEEDS = (1.0, 25 / 23.976, 23.976 / 25)


def pcm(path: str, ss: Optional[float] = None,
        t: Optional[float] = None):
    """Normalised mono PCM (numpy float32), empty when undecodable."""
    import numpy as np
    from krevon.low_priority import nice_prefix
    cmd = nice_prefix(15) + ["ffmpeg", "-v", "error"]
    if ss is not None:
        cmd += ["-ss", f"{max(0.0, ss):.2f}"]
    if t:
        cmd += ["-t", str(t)]
    cmd += ["-i", path, "-map", "0:a:0?", "-ac", "1", "-ar", str(SR),
            "-f", "s16le", "-"]
    try:
        raw = subprocess.run(cmd, capture_output=True, timeout=600).stdout
    except subprocess.TimeoutExpired:
        return np.zeros(0, dtype=np.float32)
    x = np.frombuffer(raw, dtype=np.int16).astype(np.float32)
    if x.size == 0:
        return x
    return (x - x.mean()) / (x.std() + 1e-9)


def windows(path: str, duration: float) -> List[Tuple[float, Any]]:
    """The sample windows taken from a file, as (start second, pcm)."""
    out = []
    for f in FRACTIONS:
        at = float(duration) * f
        w = pcm(path, at, WINDOW_SECONDS)
        if w.size >= SR * 5:
            out.append((round(at, 1), w))
    return out


def _retime(w, factor: float):
    """The window as it would sound played `factor` times faster."""
    import numpy as np
    if factor == 1.0:
        return w
    n = int(round(w.size / factor))
    return np.interp(np.arange(n) * factor, np.arange(w.size),
                     w).astype(np.float32)


def correlate(wins: List[Tuple[float, Any]], ref) -> List[Tuple[float, float]]:
    """(peak correlation 0..1, offset seconds in ref) per window, best
    over the SPEEDS re-timings."""
    import numpy as np
    if ref is None or ref.size == 0 or not wins:
        return [(0.0, 0.0) for _ in wins]
    variants = [[_retime(w, f) for f in SPEEDS] for _, w in wins]
    longest = max(v.size for vs in variants for v in vs)
    n = 1 << int(np.ceil(np.log2(ref.size + longest)))
    fr = np.fft.rfft(ref, n)
    # Running energy of ref, so each alignment is normalised by the
    # loudness of the stretch it lines up with (a raw dot product lets
    # a loud scene score over 1 and a quiet copy score low).
    energy = np.concatenate(([0.0], np.cumsum(ref.astype(np.float64) ** 2)))
    out = []
    for vs in variants:
        best = (0.0, 0.0)
        for w in vs:
            L = w.size
            if ref.size <= L:
                continue
            cc = np.fft.irfft(fr * np.conj(np.fft.rfft(w, n)), n)
            cc = cc[:ref.size - L]
            local = np.sqrt(np.maximum(energy[L:ref.size] - energy[:ref.size - L],
                                       1e-9))
            ncc = cc / (local * np.sqrt(float((w.astype(np.float64) ** 2).sum()))
                        + 1e-9)
            # Near-silent stretches make the ratio meaningless.
            ncc[local < 0.05 * np.sqrt(L)] = 0.0
            i = int(ncc.argmax())
            if ncc[i] > best[0]:
                best = (float(ncc[i]), i / SR)
        out.append(best)
    return out


def compare(new_wins: List[Tuple[float, Any]], ref_path: str
            ) -> Dict[str, Any]:
    """How well `new_wins` line up inside `ref_path`. `score` is the
    weaker window; `same` needs both windows over MATCH at offsets that
    keep their spacing (within 10% — PAL speed-up is 4%)."""
    res = correlate(new_wins, pcm(ref_path))
    corrs = [round(c, 3) for c, _ in res]
    offs = [round(o, 1) for _, o in res]
    score = min(corrs) if corrs else 0.0
    consistent = True
    if len(res) == 2:
        want = new_wins[1][0] - new_wins[0][0]
        got = offs[1] - offs[0]
        consistent = want > 0 and abs(got - want) <= 0.1 * want + 2
    return {"path": ref_path, "score": score, "corrs": corrs,
            "offsets": offs, "same": bool(corrs) and score >= MATCH
            and consistent}


def find_copy(new_path: str, duration: float, candidates: Iterable[str],
              *, stop_at: float = 0.8) -> Dict[str, Any]:
    """Search `candidates` (in the given order — likeliest first) for
    the file `new_path` is a copy of. Returns {"best": compare-dict or
    None, "checked": n}. Stops early on a clear hit."""
    wins = windows(new_path, duration)
    best, runner, n = None, 0.0, 0
    if not wins:
        return {"best": None, "checked": 0, "error": "no audio"}
    for ref in candidates:
        n += 1
        try:
            r = compare(wins, ref)
        except Exception as e:  # noqa: BLE001
            _log.info("audio compare %s vs %s failed: %s", new_path, ref, e)
            continue
        if best is None or r["score"] > best["score"]:
            runner = best["score"] if best else runner
            best = r
        else:
            runner = max(runner, r["score"])
        if r["same"] and r["score"] >= stop_at:
            break
    return {"best": best, "runner_up": round(runner, 3), "checked": n}


def find_copy_apart(new_path: str, duration: float, candidates: Iterable[str],
                    *, stop_at: float = 0.8) -> Dict[str, Any]:
    """find_copy in a child Python process, at low priority.

    Its FFTs hold the interpreter lock for long stretches; run inside the
    server they froze it for seconds while Incoming identified a new
    episode, and the TVs showed "server unreachable" (2026-12-04 22:54,
    py-spy 2026-12-05). In a child the server never waits for them. If
    the child can't run, the match happens here as before."""
    import json
    import os
    import sys
    from krevon.low_priority import nice_prefix
    from krevon.media_path import code_dir
    job = json.dumps({"new_path": new_path, "duration": float(duration),
                      "candidates": list(candidates), "stop_at": stop_at})
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(p for p in (code_dir(), env.get("PYTHONPATH")) if p)
    kw: Dict[str, Any] = {}
    if os.name == "nt":
        kw["creationflags"] = 0x08000000          # CREATE_NO_WINDOW
    try:
        r = subprocess.run(nice_prefix(15) + [sys.executable, "-m", "krevon.audio_match"],
                           input=job, capture_output=True, text=True,
                           timeout=1800, env=env, **kw)
        if r.returncode == 0 and r.stdout.strip():
            return json.loads(r.stdout.strip().splitlines()[-1])
        _log.info("audio match in a child process failed (exit %s): %s; matching here",
                  r.returncode, (r.stderr or "").strip()[-300:])
    except Exception as e:  # noqa: BLE001
        _log.info("audio match in a child process failed (%s); matching here", e)
    return find_copy(new_path, duration, candidates, stop_at=stop_at)


if __name__ == "__main__":       # the child of find_copy_apart
    import json as _json
    import sys as _sys
    _job = _json.loads(_sys.stdin.read())
    print(_json.dumps(find_copy(_job["new_path"], float(_job["duration"]),
                                _job["candidates"], stop_at=float(_job["stop_at"]))))
