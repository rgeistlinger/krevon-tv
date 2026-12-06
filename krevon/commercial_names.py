"""What each commercial IS — brand and product, from its transcript — and
whether a clip holds several ads cut hard together.

2026-10-10: most of the vault is named after the reel it came from
("2000s_Iconic_2000_s_Commercials_fixed_audio_109.mp4"), so finding the
couple to remove meant playing them one by one. The transcript says
what the ad is; the break judge's model (krevon-llm, qwen2.5) reads it
and answers, per DIFFERENT ad in the clip, the advertiser and product
and the second it starts. That gives:

  - a name for every speaking ad ("Slap Chop — food chopper"), shown on
    the Commercials page and searchable;
  - "several ads, no clean break" — two brands back to back with no
    fade between them, which the black/silence check (commercial_health)
    can't see.

Music-only ads (no transcript) keep their filename. Nothing here changes
a file. The model shares the 4090 politely: like the break judge it
stops when a transcription batch or an NVENC encode is running.
"""
from __future__ import annotations

import datetime
import json
import logging
import os
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Dict, List, Optional

_log = logging.getLogger("Krevon.commercial_names")

MIN_WORDS = 6           # fewer: nothing to name it by
MAX_LINES = 60          # a long reel's transcript, trimmed for the prompt
MAX_ANSWER_TOKENS = 300

SYSTEM_PROMPT = (
    "You identify TV commercials from a transcript of the audio. The clip "
    "may hold ONE commercial or SEVERAL different commercials cut together "
    "(and promos for TV shows or public service announcements). Each line "
    "is '[seconds] words'.\n"
    "Answer with JSON only, no other text:\n"
    '{"ads": [{"brand": "...", "product": "...", "starts_at": 0.0}]}\n'
    "- One entry per DIFFERENT commercial, in order. Two lines about the "
    "same product are the same commercial.\n"
    "- brand: the advertiser (company, store, network for a TV promo, "
    "organization for a PSA). product: what is advertised, in a few words "
    "(for a TV promo, the show). Use \"\" when the transcript doesn't say "
    "— never guess a brand that isn't named or unmistakable.\n"
    "- starts_at: the [seconds] of the first line of that commercial.")

VERIFY_PROMPT = (
    "You check one clip cut from a recording of TV commercials. Read the "
    "transcript ('[seconds] words') and decide: is it ONE commercial — "
    "which may mention other companies, competitors, several products of "
    "one advertiser, or a co-promotion — or does it clearly contain TWO "
    "OR MORE SEPARATE commercials or promos one after another (for "
    "example an ad followed by a TV station's promo, or the start of the "
    "next ad)?\n"
    "Answer with JSON only: {\"separate\": true or false, \"second_starts_at\": "
    "seconds or null}")

_DDL = (
    "CREATE TABLE IF NOT EXISTS commercial_names ("
    "  realpath TEXT PRIMARY KEY, size INTEGER, mtime REAL,"
    "  name TEXT, ads TEXT, model TEXT, checked_at TEXT,"
    "  separate INTEGER, second_at REAL)")


def _conn():
    from krevon.db_util import connect_db
    from krevon.library_io import LibraryIO
    conn = connect_db(LibraryIO().db_path)
    conn.execute(_DDL)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(commercial_names)")}
    for col, typ in (("separate", "INTEGER"), ("second_at", "REAL")):
        if col not in cols:
            conn.execute(f"ALTER TABLE commercial_names ADD COLUMN {col} {typ}")
    return conn


def _segments(conn, path: str) -> Optional[List[Dict[str, Any]]]:
    r = conn.execute("SELECT json_path FROM transcripts_index WHERE path = ? "
                     "AND status = 'ok'", (path,)).fetchone()
    if not r or not r[0]:
        return None
    try:
        with open(r[0]) as fh:
            d = json.load(fh)
    except (OSError, ValueError):
        return None
    return d.get("segments", []) if isinstance(d, dict) else d


def transcript_lines(segments: List[Dict[str, Any]]) -> str:
    lines = [f"[{float(s.get('start') or 0):.1f}] "
             f"{' '.join(str(s.get('text', '')).split())}"
             for s in segments if str(s.get("text", "")).strip()]
    if len(lines) > MAX_LINES:
        lines = lines[:MAX_LINES] + ["[…]"]
    return "\n".join(lines)


def name_of(ads: List[Dict[str, Any]]) -> Optional[str]:
    """'Slap Chop — food chopper'; several: 'Tang / Crush Cups / …'."""
    def one(a):
        b = (a.get("brand") or "").strip()
        p = (a.get("product") or "").strip()
        if b and p and p.lower() not in b.lower():
            return f"{b} — {p}"
        return b or p
    parts = [n for n in (one(a) for a in ads) if n]
    if not parts:
        return None
    if len(parts) == 1:
        return parts[0]
    brands: List[str] = []
    for a in ads:
        b = (a.get("brand") or a.get("product") or "").strip()
        if b and b.lower() not in (x.lower() for x in brands):
            brands.append(b)
    if len(brands) == 1:
        # One advertiser, several spots: 'Keebler — Townhouse / Stone Creek'
        prods = [(a.get("product") or "").strip() for a in ads]
        return f"{brands[0]} — " + " / ".join(p for p in prods if p)
    return " / ".join(brands)


def clean(answer: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The model's ads list, tidied: merged back-to-back repeats of one
    brand+product (the model sometimes splits one ad at a new line)."""
    out: List[Dict[str, Any]] = []
    for a in answer.get("ads") or []:
        if not isinstance(a, dict):
            continue
        ad = {"brand": str(a.get("brand") or "").strip()[:60],
              "product": str(a.get("product") or "").strip()[:80]}
        try:
            ad["starts_at"] = round(float(a.get("starts_at") or 0), 1)
        except (TypeError, ValueError):
            ad["starts_at"] = 0.0
        if not (ad["brand"] or ad["product"]):
            continue
        if out and (out[-1]["brand"].lower(), out[-1]["product"].lower()) \
                == (ad["brand"].lower(), ad["product"].lower()):
            continue
        out.append(ad)
    return out


def ask(lines: str, duration: float, model: Optional[str] = None,
        endpoint: Optional[str] = None,
        system: str = SYSTEM_PROMPT) -> Dict[str, Any]:
    from krevon import break_judge as bj
    conf_endpoint, conf_model = bj.llm_settings()
    model = model or conf_model
    endpoint = endpoint or conf_endpoint
    payload = {
        "model": model,
        "messages": [{"role": "system", "content": system},
                     {"role": "user", "content":
                      f"Clip length: {duration:.0f} seconds.\n\n{lines}"}],
        "stream": False,
        # No "format": grammar-constrained decoding wedged Ollama 0.34
        # (break_judge, 2026-10-05); _first_json reads plain JSON.
        "keep_alive": bj.KEEP_ALIVE,
        "options": {"temperature": 0.0, "num_ctx": 4096,
                    "num_predict": MAX_ANSWER_TOKENS},
    }
    req = urllib.request.Request(
        endpoint.rstrip("/") + "/api/chat",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            raw = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        if e.code < 500:
            raise
        time.sleep(8)       # a runner fault respawns in seconds
        with urllib.request.urlopen(req, timeout=120) as resp:
            raw = json.loads(resp.read().decode("utf-8"))
    return bj._first_json(raw["message"]["content"])


def several_brands(ads: List[Dict[str, Any]]) -> bool:
    """Two or more different advertisers named in one clip."""
    return len({(a.get("brand") or a.get("product") or "").strip().lower()
                for a in ads} - {""}) >= 2


def verify(lines: str, duration: float,
           asker: Callable[..., Dict[str, Any]] = None) -> tuple:
    """Second look at a clip naming several advertisers: really separate
    commercials, or one ad mentioning others (Shatner's Commodore ad
    names Atari)? → (separate: bool, second_starts_at or None)."""
    a = (asker or ask)(lines, duration, system=VERIFY_PROMPT)
    sep = a.get("separate")
    sep = sep is True or str(sep).lower() == "true"
    try:
        at = float(a.get("second_starts_at")) if sep and \
            a.get("second_starts_at") is not None else None
    except (TypeError, ValueError):
        at = None
    return sep, at


def pending(conn, limit: int) -> List[tuple]:
    """Transcribed commercials without an answer, or changed since."""
    return [tuple(r) for r in conn.execute(
        "SELECT le.realpath, le.duration, le.file_size, le.mtime FROM "
        "library_entries le JOIN transcripts_index t ON t.path = le.realpath "
        "AND t.status = 'ok' LEFT JOIN commercial_names n ON n.realpath = "
        "le.realpath WHERE le.category = 'commercials' AND le.duration > 0 "
        "AND (n.realpath IS NULL OR COALESCE(n.size, -1) != "
        "COALESCE(le.file_size, -1) OR COALESCE(n.mtime, -1) != "
        "COALESCE(le.mtime, -1)) ORDER BY le.realpath LIMIT ?",
        (limit,)).fetchall()]


def run(limit: int = 100000,
        yield_if: Optional[Callable[[], bool]] = None,
        asker: Callable[..., Dict[str, Any]] = ask) -> Dict[str, int]:
    """Name every transcribed commercial not yet named. Stops (to be
    resumed next pass) while the GPU is busy with something people are
    waiting on — `yield_if`, the break judge's guard by default."""
    if yield_if is None:
        from krevon.break_judge_agent import _gpu_shared
        yield_if = _gpu_shared
    from krevon import break_judge as bj
    conn = _conn()
    out = {"named": 0, "several": 0, "quiet": 0, "failed": 0}
    try:
        for path, dur, size, mtime in pending(conn, limit):
            segs = _segments(conn, path) or []
            words = sum(len(str(s.get("text", "")).split()) for s in segs)
            ads: List[Dict[str, Any]] = []
            separate, second_at = None, None
            if words >= MIN_WORDS:
                if yield_if():
                    out["yielded"] = 1
                    break
                try:
                    lines = transcript_lines(segs)
                    ads = clean(asker(lines, float(dur)))
                    if several_brands(ads):
                        separate, second_at = verify(lines, float(dur), asker)
                except Exception as e:  # noqa: BLE001
                    _log.info("commercial_names: %s: %s",
                              os.path.basename(path), e)
                    out["failed"] += 1
                    continue
            else:
                out["quiet"] += 1
            name = name_of(ads)
            conn.execute(
                "INSERT OR REPLACE INTO commercial_names (realpath, size, "
                "mtime, name, ads, model, checked_at, separate, second_at) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (path, size, mtime, name, json.dumps(ads), bj.llm_settings()[1],
                 datetime.datetime.now().isoformat(timespec="seconds"),
                 None if separate is None else int(separate), second_at))
            conn.commit()
            out["named"] += bool(name)
            out["several"] += bool(separate)
        # Named before the second question existed (or it failed): ask it
        # now for every clip naming several advertisers.
        if not out.get("yielded"):
            for path, ads, dur in conn.execute(
                    "SELECT n.realpath, n.ads, le.duration FROM "
                    "commercial_names n JOIN library_entries le ON "
                    "le.realpath = n.realpath WHERE n.separate IS NULL "
                    "LIMIT ?", (limit,)).fetchall():
                ads = json.loads(ads or "[]")
                if not several_brands(ads):
                    continue
                if yield_if():
                    out["yielded"] = 1
                    break
                try:
                    sep, at = verify(transcript_lines(
                        _segments(conn, path) or []), float(dur or 0), asker)
                except Exception as e:  # noqa: BLE001
                    _log.info("commercial_names: verify %s: %s",
                              os.path.basename(path), e)
                    out["failed"] += 1
                    continue
                conn.execute("UPDATE commercial_names SET separate = ?, "
                             "second_at = ? WHERE realpath = ?",
                             (int(sep), at, path))
                conn.commit()
                out["several"] += bool(sep)
    finally:
        conn.close()
    _log.info("commercial_names: %s", out)
    return out


def scene_changes(path: str, start: float, length: float) -> List[float]:
    """Hard picture cuts (scene score > 0.25) in [start, start+length)."""
    import re
    import subprocess
    p = subprocess.run(
        ["ffmpeg", "-hide_banner", "-nostats", "-ss", f"{max(0.0, start):.2f}",
         "-t", f"{length:.2f}", "-i", path, "-an",
         "-vf", "select='gt(scene,0.25)',showinfo", "-f", "null", "-"],
        capture_output=True, text=True, errors="replace", timeout=120)
    return [round(max(0.0, start) + float(m.group(1)), 2) for m in
            re.finditer(r"pts_time:\s*([0-9.]+)", p.stderr or "")]


def speech_before(path: str, at: float) -> Optional[float]:
    """When the first ad stops talking: the end of the last line that
    starts before the second ad's first line at `at`."""
    conn = _conn()
    try:
        segs = _segments(conn, path) or []
    finally:
        conn.close()
    ends = [float(s["end"]) for s in segs
            if s.get("end") is not None and float(s.get("start") or 0) < at - 0.5]
    return max(ends) if ends else None


def cut_point(path: str, at: float, after: Optional[float] = None) -> float:
    """Where to cut for an ad that starts speaking at `at`: the picture
    cut just before it (the new ad's first frame) — but never before the
    first ad's last words end (`after`): a 4 s look-back used to land on
    a shot change inside the first ad and clip its tagline (2026-10-11).
    No picture cut there: the middle of the quiet between them, else a
    hair before the line."""
    lo = after if after is not None and after < at else at - 1.0
    lo, hi = max(lo - 0.1, at - 4.0), at + 0.2
    try:
        cuts = [c for c in scene_changes(path, lo, hi - lo + 0.05)
                if lo <= c <= hi]
    except Exception:  # noqa: BLE001
        cuts = []
    if cuts:
        return min(cuts, key=lambda c: abs(c - at))
    if after is not None and at - after > 0.6:
        return round((after + at) / 2, 2)
    return round(max(0.0, at - 0.3), 2)


def names() -> Dict[str, Dict[str, Any]]:
    """realpath → {name, ads} for every answered commercial."""
    conn = _conn()
    try:
        return {rp: {"name": n, "ads": json.loads(a or "[]"),
                     "separate": sep, "second_at": at}
                for rp, n, a, sep, at in conn.execute(
                    "SELECT realpath, name, ads, separate, second_at "
                    "FROM commercial_names")}
    finally:
        conn.close()


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="Name commercials from their transcripts.")
    ap.add_argument("--limit", type=int, default=100000)
    print(run(limit=ap.parse_args().limit))
