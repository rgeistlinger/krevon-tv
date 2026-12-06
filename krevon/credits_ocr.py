"""End credits found by READING them — for shows whose credits the audio
matcher can't hear.

media_segments finds credits as end music SHARED between episodes. That
misses two common endings (2026-10-06: 4,169 episodes, 29%, had no
credits): a tag scene playing under the credits (Friends, Good Eats,
Mad About You — dialogue to the last seconds) and a different song every
week (The Sopranos, Treme, True Detective). The credits are on screen
all the same: this samples a frame every FRAME_STEP_S over the last
TAIL_S, OCRs it, and calls the credits the final stretch where frames
carry text and credit vocabulary ("Produced by", "Directed by", …).

Store: media_segments rows segment_type='credits', source='ocr-credits'
— only for episodes with no credits row (the audio match, when it has
one, stays). Ledger: media_segments_scan.ocr_credits_at.
"""
from __future__ import annotations

import glob
import logging
import os
import re
import shutil
import subprocess
import tempfile
from datetime import datetime
from typing import List, Optional, Tuple

_log = logging.getLogger("Krevon.credits_ocr")

TAIL_S = 180.0
FRAME_STEP_S = 2.0
MAX_CREDITS_S = 170.0     # a run starting at the window's edge is not credits
END_SLACK_S = 25.0        # the run must reach this close to the end
GAP_FRAMES = 3            # textless frames tolerated inside the run
MIN_KEY_FRAMES = 2        # frames that name a credit role
TEXTY_WORDS = 6

_KEY = re.compile(
    r"(produc|direct|written|teleplay|story by|executive|starring|"
    r"guest|casting|editor|photograph|music by|composer|created by|"
    r"co-star|costume|designer|supervis|cinematograph|developed by)",
    re.I)


def _frames(path: str, duration: float, out_dir: str) -> List[str]:
    start = max(0.0, duration - TAIL_S)
    subprocess.run(
        ["ffmpeg", "-v", "error", "-ss", f"{start:.2f}", "-i", path,
         "-vf", f"fps=1/{FRAME_STEP_S:g},scale=960:-2,format=gray",
         os.path.join(out_dir, "f%04d.png")],
        check=True, timeout=300)
    return sorted(glob.glob(os.path.join(out_dir, "f*.png")))


def _read(frame: str) -> Tuple[int, int]:
    """(credit keywords, words) on one frame."""
    r = subprocess.run(["tesseract", frame, "-", "--psm", "11"],
                       capture_output=True, text=True, timeout=60)
    txt = r.stdout or ""
    return len(_KEY.findall(txt)), len(re.findall(r"[A-Za-z]{3,}", txt))


TYPICAL_SLACK_S = 12.0    # "as long as this show's credits usually are"
TEXTY_WORDS_KNOWN = 3     # … and then a card with a name or two counts
GAP_FRAMES_KNOWN = 5      # … with a few unread cards tolerated


def credits_start(samples: List[Tuple[float, int, int]],
                  duration: float,
                  typical_s: Optional[float] = None) -> Optional[float]:
    """samples: (time_s, keywords, words) in time order. The credits are
    the LAST run of text frames (≤ GAP_FRAMES textless frames inside it)
    that reaches within END_SLACK_S of the end, names credit roles on at
    least MIN_KEY_FRAMES frames, and isn't longer than MAX_CREDITS_S.
    One role frame is enough when the run is as long as the show's
    other episodes' credits (`typical_s`, ±TYPICAL_SLACK_S): Designing
    Women S01E09's 26 s of credits read "Produced by" on one sampled
    frame only (2026-10-06: the episode does have credits).
    Returns its start or None."""
    # A show whose other episodes' credits we know gets a looser read:
    # older shows' cards carry a name or two ("Produced by / JOHN
    # SMITH" — Growing Pains, The A-Team, Sanford and Son, Hardcastle;
    # 2026-10-06: all have credits) and OCR misses a few cards.
    words_min = TEXTY_WORDS if typical_s is None else TEXTY_WORDS_KNOWN
    gap_frames = GAP_FRAMES if typical_s is None else GAP_FRAMES_KNOWN
    texty = [(t, k) for t, k, w in samples if k or w >= words_min]
    if not texty or duration - texty[-1][0] > END_SLACK_S:
        return None
    run_start = texty[-1][0]
    prev = texty[-1][0]
    for t, k in reversed(texty):
        if prev - t > FRAME_STEP_S * (gap_frames + 1):
            break
        run_start, prev = t, t
    if typical_s is not None:
        # a sign or a newspaper in the last scene can't pull the start
        # far ahead of how long this show's credits run
        run_start = max(run_start, duration - typical_s - TYPICAL_SLACK_S)
    keys = sum(1 for t, k in texty if t >= run_start and k)
    if keys < MIN_KEY_FRAMES:
        like_the_show = (typical_s is not None and keys >= 1 and abs(
            (duration - run_start) - typical_s) <= TYPICAL_SLACK_S)
        if not like_the_show:
            return None
    if duration - run_start > MAX_CREDITS_S:
        return None   # text through the whole window: hard subs, a sign
    return run_start


def detect(path: str, duration: float,
           typical_s: Optional[float] = None) -> Optional[float]:
    """Credits start (seconds into the file) or None."""
    if duration <= TAIL_S or shutil.which("tesseract") is None:
        return None
    d = tempfile.mkdtemp(prefix="credocr-")
    try:
        frames = _frames(path, duration, d)
        base = max(0.0, duration - TAIL_S)
        samples = [(base + i * FRAME_STEP_S, *_read(f))
                   for i, f in enumerate(frames)]
        return credits_start(samples, duration, typical_s)
    finally:
        shutil.rmtree(d, ignore_errors=True)


# ---------------------------------------------------------------------
# Library pass
# ---------------------------------------------------------------------

def _ledger(conn) -> None:
    cols = {r[1] for r in conn.execute(
        "PRAGMA table_info(media_segments_scan)").fetchall()}
    if "ocr_credits_at" not in cols:
        conn.execute("ALTER TABLE media_segments_scan "
                     "ADD COLUMN ocr_credits_at TEXT")


_PENDING = (
    "FROM library_entries le JOIN media_segments_scan ms "
    "ON ms.path = le.realpath WHERE le.category = 'shows' "
    "AND le.duration > 300 AND ms.ocr_credits_at IS NULL "
    "AND NOT EXISTS (SELECT 1 FROM media_segments m WHERE "
    "m.path = le.realpath AND m.segment_type = 'credits')")


def pending(limit: int = 20) -> List[Tuple[str, float]]:
    from krevon.media_segments import _conn
    conn = _conn()
    try:
        _ledger(conn)
        return [(r[0], float(r[1])) for r in conn.execute(
            "SELECT le.realpath, le.duration " + _PENDING +
            " ORDER BY le.realpath LIMIT ?", (limit,)).fetchall()]
    finally:
        conn.close()


def typical_credits_s(conn, path: str) -> Optional[float]:
    """Median credits length of the show's other episodes (at least
    three of them), or None."""
    try:
        row = conn.execute("SELECT derived_tag FROM library_entries "
                           "WHERE realpath = ?", (path,)).fetchone()
        if not row or not row[0]:
            return None
        lens = sorted(float(r[0]) for r in conn.execute(
            "SELECT m.end_s - m.start_s FROM media_segments m JOIN "
            "library_entries le ON le.realpath = m.path WHERE "
            "le.derived_tag = ? AND m.segment_type = 'credits' AND "
            "m.path != ? AND m.end_s > m.start_s", (row[0], path)))
    except Exception:  # noqa: BLE001
        return None
    if len(lens) < 3:
        return None
    return lens[len(lens) // 2]


def scan_one(path: str, duration: float) -> Optional[float]:
    """OCR one episode and record the verdict. Returns credits start."""
    from krevon.media_segments import _conn
    try:
        _c = _conn()
        try:
            typical = typical_credits_s(_c, path)
        finally:
            _c.close()
        start = detect(path, duration, typical)
    except (OSError, subprocess.SubprocessError) as e:
        _log.info("credits_ocr: %s: %s", os.path.basename(path), e)
        start = None
    now = datetime.now().isoformat(timespec="seconds")
    conn = _conn()
    try:
        _ledger(conn)
        if start is not None:
            conn.execute(
                "INSERT OR IGNORE INTO media_segments (path, segment_type, "
                "start_s, end_s, confidence, source, created_at) "
                "VALUES (?, 'credits', ?, ?, 0.6, 'ocr-credits', ?)",
                (path, round(start, 2), round(duration, 2), now))
            conn.execute("UPDATE media_segments_scan SET found_credits = 1 "
                         "WHERE path = ?", (path,))
        conn.execute("UPDATE media_segments_scan SET ocr_credits_at = ? "
                     "WHERE path = ?", (now, path))
        conn.commit()
    finally:
        conn.close()
    return start
