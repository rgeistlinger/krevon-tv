"""Break judgment — Phase 3 rung 1 of media_segments_and_local_ai.md.

A local instruct model (Ollama on the GPU server's 4090, Qwen 2.5 14B by
default) reads the Whisper transcript around each candidate
commercial-break boundary and classifies the cut:

  ACT_BREAK   — a dramatic beat lands and the story pauses; the show
                was built to cut away here.
  SCENE_SEAM  — the scene changes but narrative momentum carries
                through; a break is tolerable, not designed.
  MID_SCENE   — the cut interrupts an ongoing scene or conversation;
                a break here is jarring.
  NO_DIALOGUE — nothing spoken within the window; the transcript has
                no opinion (stored without an LLM call).

Verdicts cache per (path, boundary second, model) in break_judgments
(library DB, beside media_segments and transcripts_index). Nothing
consumes them yet — the plan is A/B by eye on a few problem shows
first; scheduler wiring comes later and flag-gated. The whole rung is
OPTIONAL: no Ollama endpoint → judge_episode raises, callers log and
move on, Krevon runs exactly as before.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import time
import urllib.error
import urllib.request
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional

_log = logging.getLogger("Krevon.break_judge")

OLLAMA_URL = os.environ.get("KREVON_OLLAMA_URL",
                            "http://127.0.0.1:11434")
MODEL = os.environ.get("KREVON_BREAK_JUDGE_MODEL",
                       "qwen2.5:14b-instruct-q4_K_M")
# Resident for good. Each unload makes Ollama re-probe the GPU in a new
# process; when the judge has just yielded to Whisper, that unload lands
# mid-transcription and the two collide (2026-10-07 14:04: Xid 31, a
# Whisper batch aborted). Idle, the model only holds ~8.7 GB of 24 —
# no compute. A runner gone bad is still unloaded by the canary.
KEEP_ALIVE = -1
# An answer is ~45-60 tokens. Now and then (prompt-cache dependent, not
# reproducible on a fresh ask) qwen2.5 runs on for 1,000-7,000 tokens
# and the request dies at the 180 s timeout — 14 warnings in 2 h on
# 2026-10-05, the same episodes retried over and over. The cap ends a
# runaway in ~3 s; _first_json still reads a JSON object that came
# before the ramble.
MAX_ANSWER_TOKENS = 256
                            # the VRAM quickly — even an IDLE resident
                            # model destabilizes the 4090 alongside
                            # ctranslate2 (Whisper kept crashing while
                            # the judge merely held its 9GB)
WINDOW_S = 60.0             # transcript context each side of the cut
EDGE_GUARD_S = 60.0         # mirrors liquid_blocks.EDGE_GUARD_SECONDS
                            # — the scheduler never uses these, so we
                            # never spend tokens on them
MAX_WINDOW_CHARS = 2600
VERDICTS = ("ACT_BREAK", "SCENE_SEAM", "MID_SCENE")

SYSTEM_PROMPT = (
    "You judge whether a specific moment in a TV episode is a good "
    "place to insert a commercial break, using only the dialogue "
    "transcript around that moment. Timestamps are seconds relative "
    "to the proposed cut (negative = before it).\n"
    "Classify the cut as exactly one of:\n"
    "ACT_BREAK — a dramatic or comedic beat has just landed and the "
    "story pauses: a revelation, a cliffhanger line, a punchline that "
    "ends the scene, characters exiting. The episode was built to cut "
    "away here.\n"
    "SCENE_SEAM — the scene or location changes across the cut, but "
    "narrative momentum continues; a break is tolerable, not "
    "designed.\n"
    "MID_SCENE — the cut lands inside an ongoing scene or "
    "conversation; a break here would be jarring.\n"
    "A silence gap across the cut suggests a scene boundary but does "
    "not by itself prove an act break.\n"
    'Respond with JSON only: {"verdict": "ACT_BREAK|SCENE_SEAM|'
    'MID_SCENE", "confidence": 0.0-1.0, "reason": "<one sentence>"}'
)


# ---------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------

def _conn():
    from krevon.library_io import LibraryIO
    from krevon.db_util import connect_db
    conn = connect_db(LibraryIO().db_path)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS break_judgments ("
        "  path TEXT NOT NULL, point_s REAL NOT NULL,"
        "  verdict TEXT NOT NULL, confidence REAL, reason TEXT,"
        "  model TEXT, created_at TEXT,"
        "  PRIMARY KEY (path, point_s))")
    # Agent ledger: which episodes the background judge has fully
    # visited (a row even when the file had zero candidates, so it
    # isn't re-examined every tick).
    conn.execute(
        "CREATE TABLE IF NOT EXISTS break_judge_ledger ("
        "  path TEXT PRIMARY KEY, done_at TEXT, candidates INTEGER)")
    return conn


def pending_paths(limit: int) -> List[str]:
    """Next transcribed episodes the agent hasn't judged, path order
    (stable + resumable, same contract as transcripts)."""
    conn = _conn()
    rows = conn.execute(
        "SELECT realpath FROM library_entries "
        "WHERE category IN ('shows', 'movies') AND uuid IS NOT NULL "
        "AND realpath IN (SELECT path FROM transcripts_index "
        "                 WHERE status='ok') "
        "AND realpath NOT IN (SELECT path FROM break_judge_ledger) "
        "ORDER BY (category = 'movies'), realpath LIMIT ?",
        (limit,)).fetchall()
    conn.close()
    return [r[0] for r in rows]


def pending_count() -> int:
    conn = _conn()
    n = conn.execute(
        "SELECT COUNT(*) FROM library_entries "
        "WHERE category IN ('shows', 'movies') AND uuid IS NOT NULL "
        "AND realpath IN (SELECT path FROM transcripts_index "
        "                 WHERE status='ok') "
        "AND realpath NOT IN (SELECT path FROM break_judge_ledger)"
    ).fetchone()[0]
    conn.close()
    return n


def mark_done(realpath: str, candidates: int) -> None:
    conn = _conn()
    conn.execute(
        "INSERT INTO break_judge_ledger (path, done_at, candidates) "
        "VALUES (?,?,?) ON CONFLICT(path) DO UPDATE SET "
        "done_at=excluded.done_at, candidates=excluded.candidates",
        (realpath, datetime.now().isoformat(timespec="seconds"),
         candidates))
    conn.commit()
    conn.close()


def judgments_for_path(realpath: str) -> List[Dict[str, Any]]:
    conn = _conn()
    rows = conn.execute(
        "SELECT point_s, verdict, confidence, reason, model "
        "FROM break_judgments WHERE path=? ORDER BY point_s",
        (realpath,)).fetchall()
    conn.close()
    return [{"point_s": r[0], "verdict": r[1], "confidence": r[2],
             "reason": r[3], "model": r[4]} for r in rows]


# ---------------------------------------------------------------------
# Inputs: candidates + transcript
# ---------------------------------------------------------------------

def _candidates(realpath: str, duration: float) -> List[float]:
    """Interior chapter boundaries the scheduler could actually pick
    (edge-guarded, deduped, ascending)."""
    from krevon.fluid_builder import FluidBuilder
    points = FluidBuilder().get_chapters(realpath) or []
    out: List[float] = []
    for bp in points:
        try:
            t = float(bp["chapter_start"])
        except (KeyError, TypeError, ValueError):
            continue
        if t < EDGE_GUARD_S or t > duration - EDGE_GUARD_S:
            continue
        if out and abs(t - out[-1]) < 1.0:
            continue
        out.append(t)
    return out


def _transcript_segments(uuid: str) -> Optional[List[Dict[str, Any]]]:
    from krevon.transcripts import transcript_path
    p = transcript_path(uuid)
    if not os.path.exists(p):
        return None
    try:
        with open(p, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    segs = data.get("segments") or []
    # Whisper hallucinates on music/silence ("Thank you for
    # watching") — no_speech_prob is the tell.
    return [s for s in segs
            if float(s.get("no_speech_prob") or 0.0) < 0.6]


def _dialogue_window(segs: List[Dict[str, Any]], cut_s: float) -> str:
    """Transcript lines within ±WINDOW_S of the cut, timestamped
    relative to it, with the silence gap across the cut called out.
    Empty string when nothing is spoken in the window."""
    lines: List[str] = []
    last_before = None
    first_after = None
    for s in segs:
        s0, s1 = float(s["start"]), float(s["end"])
        if s1 < cut_s - WINDOW_S or s0 > cut_s + WINDOW_S:
            continue
        text = " ".join(str(s.get("text") or "").split())
        if not text:
            continue
        rel = s0 - cut_s
        lines.append(f"[{rel:+7.1f}s] {text}")
        if s1 <= cut_s:
            last_before = s1
        elif first_after is None and s0 >= cut_s:
            first_after = s0
    if not lines:
        return ""
    body = "\n".join(lines)
    if len(body) > MAX_WINDOW_CHARS:
        # Keep the material nearest the cut — trim outer lines evenly.
        while lines and len("\n".join(lines)) > MAX_WINDOW_CHARS:
            if len(lines[0]) >= len(lines[-1]):
                lines.pop(0)
            else:
                lines.pop()
        body = "\n".join(lines)
    gap_bits = []
    if last_before is not None:
        gap_bits.append(f"last line ends {last_before - cut_s:+.1f}s")
    if first_after is not None:
        gap_bits.append(f"next line starts {first_after - cut_s:+.1f}s")
    if gap_bits:
        body += "\n(silence across the cut: " + ", ".join(gap_bits) + ")"
    return body


# ---------------------------------------------------------------------
# The model call
# ---------------------------------------------------------------------

def _first_json(text: str) -> Dict[str, Any]:
    """The first {...} object in a free-text answer (a model may wrap it
    in a sentence or a ```json fence). ValueError when there's none."""
    import re
    dec = json.JSONDecoder()
    for m in re.finditer(r"\{", text or ""):
        try:
            obj, _end = dec.raw_decode(text, m.start())
        except ValueError:
            continue
        if isinstance(obj, dict):
            return obj
    raise ValueError(f"no JSON object in the answer: {(text or '')[:80]!r}")


def _ask(window: str, cut_s: float, title: str, duration: float,
         model: str, endpoint: str, retry: bool = True) -> Dict[str, Any]:
    mm, ss = divmod(int(cut_s), 60)
    user = (f"Episode: {title}\n"
            f"Duration: {duration / 60:.0f} minutes. Proposed "
            f"commercial-break cut at {mm}:{ss:02d} (=0.0s below).\n\n"
            f"{window}\n\nClassify the cut at 0.0s.")
    payload = {
        "model": model,
        "messages": [{"role": "system", "content": SYSTEM_PROMPT},
                     {"role": "user", "content": user}],
        "stream": False,
        # No "format": "json". Ollama 0.34's grammar-constrained decoding
        # broke the whole server after an hour or so of steady judging —
        # "Unexpected empty grammar stack", then every request (with a
        # format or without) answered empty or 500 until krevon-llm was
        # restarted; unloading the model didn't clear it (2026-10-05).
        # The prompt already asks for JSON only; _first_json reads it.
        "keep_alive": KEEP_ALIVE,
        "options": {"temperature": 0.0, "num_ctx": 4096,
                    "num_predict": MAX_ANSWER_TOKENS},
    }
    req = urllib.request.Request(
        endpoint.rstrip("/") + "/api/chat",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"})
    # One retry on a 5xx: the 4090 occasionally throws an MMU fault
    # (Xid 31) under GPU contention, Ollama's runner core-dumps and
    # respawns in seconds — the retry lands on the fresh runner.
    try:
        with urllib.request.urlopen(req, timeout=180) as resp:
            raw = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        if e.code < 500 or not retry:
            raise
        time.sleep(8)
        with urllib.request.urlopen(req, timeout=180) as resp:
            raw = json.loads(resp.read().decode("utf-8"))
    parsed = _first_json(raw["message"]["content"])
    verdict = str(parsed.get("verdict", "")).strip().upper()
    if verdict not in VERDICTS:
        raise ValueError(f"model returned verdict {verdict!r}")
    try:
        conf = max(0.0, min(1.0, float(parsed.get("confidence", 0.0))))
    except (TypeError, ValueError):
        conf = 0.0
    reason = " ".join(str(parsed.get("reason") or "").split())[:300]
    return {"verdict": verdict, "confidence": conf, "reason": reason}


# ---------------------------------------------------------------------
# Per-episode driver
# ---------------------------------------------------------------------

class GPUBusy(RuntimeError):
    """Another job took the GPU mid-episode (judge_episode's yield_if):
    stop asking; the verdicts so far are saved and the episode resumes
    from them next time."""


class ModelNotAnswering(RuntimeError):
    """The endpoint is up but its model answers nothing — not even the
    canary. On 2026-10-05 Ollama's runner went bad after six days up and
    every question came back empty or as HTTP 500; a restart of the
    krevon-llm container fixed it."""


_CANARY_WINDOW = ("[  -6.0s] And that's the last we'll see of him.\n"
                  "[  -3.5s] For tonight, anyway.\n"
                  "(silence across the cut: last line ends -2.0s, next "
                  "line starts +4.0s)\n"
                  "[   +4.0s] Good morning, everybody.")


def _canary(model: str, endpoint: str) -> bool:
    try:
        v = _ask(_CANARY_WINDOW, 600.0, "Canary", 1800.0, model, endpoint,
                 retry=False)
        return v["verdict"] in VERDICTS
    except Exception:  # noqa: BLE001
        return False


def _unload(model: str, endpoint: str) -> None:
    """Ask Ollama to drop the model; the next request loads it into a
    fresh runner — what restarting krevon-llm did on 2026-10-05."""
    req = urllib.request.Request(
        endpoint.rstrip("/") + "/api/generate",
        data=json.dumps({"model": model, "keep_alive": 0}).encode("utf-8"),
        headers={"Content-Type": "application/json"})
    try:
        urllib.request.urlopen(req, timeout=60).read()
    except Exception as e:  # noqa: BLE001
        _log.info("break_judge: unloading %s failed: %s", model, e)


def llm_settings(cfg: Optional[dict] = None) -> "tuple[str, str]":
    """(Ollama address, model) as this server uses them: main_config's
    break_judge block (set on Server -> Features -> Local LLM), else the
    environment's defaults. Every local-LLM job asks here."""
    if cfg is None:
        try:
            from krevon.station_io import StationIO
            cfg = StationIO().load_main_config() or {}
        except Exception:  # noqa: BLE001
            cfg = {}
    blk = cfg.get("break_judge") if isinstance(cfg, dict) else None
    blk = blk if isinstance(blk, dict) else {}
    return (str(blk.get("endpoint") or OLLAMA_URL).strip(),
            str(blk.get("model") or MODEL).strip())


def model_answers(model: str = MODEL, endpoint: str = OLLAMA_URL) -> bool:
    """The canary: a fixed, plain break question in the judge's own shape
    that a healthy model always answers. A runner that has gone bad (six
    days up, 2026-10-05: every question empty or HTTP 500) fails it; the
    model is then unloaded — the next request starts a fresh runner — and
    asked once more."""
    if _canary(model, endpoint):
        return True
    _log.info("break_judge: %s fails the canary — reloading it", model)
    _unload(model, endpoint)
    return _canary(model, endpoint)


FAULT_RETRIES = 2
FAULT_WAIT_S = 15.0


def _ask_through_faults(window: str, cut_s: float, title: str,
                        duration: float, model: str,
                        endpoint: str) -> Dict[str, Any]:
    """_ask, riding out a GPU fault. The server's 4090 throws an Xid 31 MMU
    fault in llama-server every few minutes of steady judging
    (2026-10-05: with flash attention off, CUDA graphs off, cuBLAS
    forced, CUDA 12 or 13, memory clock halved — no setting stopped
    it). Each fault kills only the runner; Ollama starts a new one in
    seconds, and the question answers fine on the next try."""
    err: Optional[Exception] = None
    for attempt in range(FAULT_RETRIES + 1):
        if attempt:
            time.sleep(FAULT_WAIT_S)
        try:
            return _ask(window, cut_s, title, duration, model, endpoint)
        except urllib.error.HTTPError as e:
            if e.code < 500:
                raise
            err = e
        except (ValueError, TimeoutError) as e:
            err = e
    raise err  # type: ignore[misc]


def _unjudged(realpath: str, t: float, err: Exception) -> Dict[str, Any]:
    """A cut the model can't answer while it still answers the canary —
    THIS input, not the model: stored as UNJUDGED, confidence 0 (not a
    verdict, like NO_DIALOGUE, so the break picker ignores it), and the
    episode finishes instead of staying first in line and failing every
    pass. (2026-10-05: 478 warnings overnight were the whole model
    answering nothing — ModelNotAnswering — not five bad prompts.)"""
    _log.info("break_judge: %s at %.0fs not judged (%s)",
              os.path.basename(realpath), t, str(err)[:120])
    return {"verdict": "UNJUDGED", "confidence": 0.0,
            "reason": f"model could not answer: {str(err)[:200]}"}


def judge_episode(realpath: str, model: str = MODEL,
                  endpoint: str = OLLAMA_URL,
                  refresh: bool = False,
                  yield_if: Optional[Callable[[], bool]] = None
                  ) -> Dict[str, int]:
    """Judge every schedulable boundary of one episode. Cached
    verdicts (same model) are skipped unless refresh. Returns stats;
    raises if the transcript is missing or the endpoint is down, and
    GPUBusy when `yield_if()` turns true before a question (an episode
    is a few minutes of questions — checking only between episodes kept
    the model running for minutes into a Live TV stream, 2026-10-06)."""
    conn = _conn()
    row = conn.execute(
        "SELECT uuid, duration, COALESCE(show_title, title), "
        "episode_title, derived_tag "
        "FROM library_entries WHERE realpath=?",
        (realpath,)).fetchone()
    if not row or not row[0]:
        conn.close()
        raise ValueError(f"not in library: {realpath}")
    uuid, duration = row[0], float(row[1] or 0)
    title = " — ".join(x for x in (row[2] or row[4], row[3]) if x) \
        or os.path.basename(realpath)
    segs = _transcript_segments(uuid)
    if segs is None:
        conn.close()
        raise ValueError(f"no transcript yet: {realpath}")
    done = {r[0] for r in conn.execute(
        "SELECT point_s FROM break_judgments WHERE path=? AND model=?",
        (realpath, model)).fetchall()} if not refresh else set()
    now = datetime.now().isoformat(timespec="seconds")
    stats = {"candidates": 0, "judged": 0, "cached": 0,
             "no_dialogue": 0, "unjudged": 0}
    healthy: Optional[bool] = None
    for t in _candidates(realpath, duration):
        stats["candidates"] += 1
        if t in done:
            stats["cached"] += 1
            continue
        window = _dialogue_window(segs, t)
        if not window:
            v = {"verdict": "NO_DIALOGUE", "confidence": 0.0,
                 "reason": "no speech within the window"}
            stats["no_dialogue"] += 1
        else:
            if yield_if is not None and yield_if():
                conn.close()
                raise GPUBusy(f"GPU in use — {realpath} resumes later")
            try:
                v = _ask_through_faults(window, t, title, duration, model,
                                        endpoint)
                stats["judged"] += 1
            except (urllib.error.HTTPError, ValueError, TimeoutError) as e:
                if isinstance(e, urllib.error.HTTPError) and e.code < 500:
                    raise                       # a config problem (no model)
                # This question, or the model? Only a model that still
                # answers the canary makes it this question's fault.
                if healthy is None:
                    healthy = model_answers(model, endpoint)
                if not healthy:
                    conn.close()
                    raise ModelNotAnswering(
                        f"{model} at {endpoint} answers nothing ({e})")
                v = _unjudged(realpath, t, e)
                stats["unjudged"] += 1
        conn.execute(
            "INSERT INTO break_judgments (path, point_s, verdict, "
            "confidence, reason, model, created_at) "
            "VALUES (?,?,?,?,?,?,?) ON CONFLICT(path, point_s) DO "
            "UPDATE SET verdict=excluded.verdict, confidence="
            "excluded.confidence, reason=excluded.reason, "
            "model=excluded.model, created_at=excluded.created_at",
            (realpath, round(t, 2), v["verdict"], v["confidence"],
             v["reason"], model, now))
        conn.commit()
    conn.close()
    return stats


# ---------------------------------------------------------------------
# CLI — the A/B lab
# ---------------------------------------------------------------------

def _cli() -> None:
    ap = argparse.ArgumentParser(
        description="Judge commercial-break candidates via local LLM")
    ap.add_argument("--show", required=True, help="derived_tag")
    ap.add_argument("--season", type=int, default=None)
    ap.add_argument("--limit", type=int, default=None)
    ap.add_argument("--model", default=MODEL)
    ap.add_argument("--endpoint", default=OLLAMA_URL)
    ap.add_argument("--refresh", action="store_true",
                    help="re-judge cached boundaries")
    args = ap.parse_args()

    conn = _conn()
    q = ("SELECT realpath, episode_number, season_number FROM "
         "library_entries WHERE category='shows' AND derived_tag=?")
    params: List[Any] = [args.show]
    if args.season is not None:
        q += " AND season_number=?"
        params.append(args.season)
    q += " ORDER BY realpath"
    rows = conn.execute(q, params).fetchall()
    conn.close()
    if args.limit:
        rows = rows[:args.limit]
    for realpath, ep, sn in rows:
        label = f"S{sn:02d}E{ep:02d}" if sn and ep else \
            os.path.basename(realpath)
        try:
            stats = judge_episode(realpath, model=args.model,
                                  endpoint=args.endpoint,
                                  refresh=args.refresh)
        except Exception as e:  # noqa: BLE001
            print(f"{label}: SKIP ({e})")
            continue
        print(f"{label}: {stats['candidates']} candidates, "
              f"{stats['judged']} judged, {stats['cached']} cached, "
              f"{stats['no_dialogue']} silent")
        for j in judgments_for_path(realpath):
            mm, ss = divmod(int(j["point_s"]), 60)
            print(f"    {mm:3d}:{ss:02d}  {j['verdict']:<11} "
                  f"{(j['confidence'] or 0):.2f}  {j['reason'] or ''}")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    _cli()
