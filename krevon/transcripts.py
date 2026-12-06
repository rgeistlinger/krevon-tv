"""Library transcripts — Whisper on the server's GPU (Phase 2 of
backlog/media_segments_and_local_ai.md, 2026-09-28).

Substrate, not behavior: per-episode transcript JSON with segment +
word timestamps, feeding Phase 3's commercial-break judging (transcript
context around each break candidate) and whatever else wants text
(search, recap detection). Local-only — the library never leaves the
box, and everything degrades gracefully when the GPU/model is absent.

Storage:
  runtime/transcripts/<uuid>.json      (segments + words)
  transcripts_index (library DB)       realpath-keyed ledger, like
                                       chapter_points/media_segments —
                                       unindexed episode = todo.

Run shape: the agent (transcripts_agent.py) spawns THIS module as a
subprocess (`python3 -m krevon.transcripts --limit N`) per batch, so
the ~4GB of model VRAM is held only while a batch runs and the API
server process itself never touches CUDA.
"""
from __future__ import annotations

import argparse
import ctypes
import glob
import json
import logging
import os
import time

# Allocator experiment (2026-09-28, GPU-fault saga): the crash rate
# degrades with uptime and resets with a reboot — the signature of
# allocator-state decay, not a compute bug. ctranslate2's default
# caching allocator (cub) reuses freed blocks; the CUDA driver's
# async allocator is a different code path entirely. Must be set
# before ctranslate2 loads.
os.environ.setdefault("CT2_CUDA_ALLOCATOR", "cuda_malloc_async")
# The speech model comes from Hugging Face: no usage reports to it, and
# no warning that symlinks aren't available (Windows, below).
os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")
os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
from datetime import datetime
from typing import Any, Dict, List, Optional

_log = logging.getLogger("Krevon.transcripts")

TRANSCRIPTS_DIR = "runtime/transcripts"
MODELS_DIR = "runtime/whisper-models"
DEFAULT_MODEL = "large-v3-turbo"
#: large-v3 → large-v3-turbo + greedy decoding (2026-10-02). Benchmarked
#: on the GPU server over 7 episodes / 5.6 h of audio: 47x → 171x realtime, and
#: against real OpenSubtitles files the two models miss the same share of
#: words (MWC 9/8%, B5 7/7, MacGyver 19/19, Cheers 12/11, TOS 8/9); word
#: timings within 0.08 s — the transcript subtitles and the dialogue-gap
#: rule are unaffected.
#: Turbo is weaker outside English (Korean agreed only ~80%), so a show
#: whose transcripts say it is not English keeps the full model, and a
#: new show's first non-English detection is redone with it.
FOREIGN_MODEL = "large-v3"
DEFAULT_COMPUTE = "float32"
# float16 → float32 (2026-10-03): the worker crashes finally reproduced.
# Good Eats S14E20 aborted 7 runs out of 10 on an idle GPU ("device free
# failed: cudaErrorIllegalAddress", Xid 31) while its neighbour ran clean
# 5 of 5; the same file ran 8 of 8 with word timings off, 8 of 8 with
# the VAD filter off, and 8 of 8 in float32. The fault needs all three
# of word timings + VAD chunking + half precision, on particular audio —
# and the first two are features we rely on. float32 costs ~35% more
# time (131x → 98x realtime) and 4.3 GB instead of 2.5 GB of VRAM.
# int8_float16 → float16 (2026-09-28): the int8-quantized CUDA
# kernels are the prime suspect for the recurring illegal-memory-
# access worker crashes (Xid 31; rate scales with files processed,
# survived a reboot, zero transcripts lost thanks to per-episode
# writes + agent respawn). Pure FP16 costs ~1.5GB more VRAM and a
# little speed — cheap insurance if it kills the fault. Revert if
# it makes no difference.
DEFAULT_BATCH_SIZE = 4    # BatchedInferencePipeline internal batch
# 16 → 4 (2026-09-28, GPU-fault saga round 3): FP16 ran 51 clean
# minutes of short Archer episodes then crash-cycled the moment the
# queue reached Babylon 5's 42-minute DivX-era encodes — and the
# allocator swap changed nothing. The correlation is content-class,
# not uptime: the batched pipeline's variable-length chunk padding
# is the remaining suspect, so shrink the batch (fewer/tighter
# concurrent chunk shapes). If crashes persist through the B5
# region, the next step is dropping BatchedInferencePipeline
# entirely for sequential transcribe.


def _preload_cuda_libs() -> None:
    """ctranslate2 dlopens libcublas/libcudnn by soname but the pip
    nvidia wheels live off the loader path — preloading them with
    RTLD_GLOBAL (absolute paths) makes the sonames resolvable without
    LD_LIBRARY_PATH gymnastics."""
    import site
    roots = set(site.getsitepackages() + [site.getusersitepackages()])
    for root in roots:
        for pat in ("nvidia/cublas/lib/libcublas.so.*",
                    "nvidia/cudnn/lib/libcudnn.so.*"):
            for lib in sorted(glob.glob(os.path.join(root, pat))):
                try:
                    ctypes.CDLL(lib, mode=ctypes.RTLD_GLOBAL)
                except OSError:
                    pass


def _db_path() -> str:
    from krevon.library_io import LibraryIO
    return LibraryIO().db_path


def _conn():
    import sqlite3
    from krevon.db_util import connect_db
    conn = connect_db(_db_path())
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE IF NOT EXISTS transcripts_index ("
        "  path TEXT PRIMARY KEY,"
        "  uuid TEXT,"
        "  json_path TEXT,"
        "  model TEXT,"
        "  language TEXT,"
        "  duration_s REAL,"
        "  segment_count INTEGER,"
        "  word_count INTEGER,"
        "  status TEXT,"          # 'ok' | 'error'
        "  created_at TEXT)")
    return conn


#: What "still to do" means — ONE predicate for the queue and for the
#: count that decides whether a batch starts. The count used to ignore
#: the day-later retry of an errored file, so once the backlog drained
#: that retry never ran and the file waited for subtitles forever
#: (review 2026-10-03).
# What gets transcribed. Commercials joined 2026-10-10 (last in the
# queue): the commercial health check reads them for clips cut on
# purpose (the Slap Chop zingers) and, next, for ads that start or
# end mid-sentence. Every consumer that means "episodes" filters to
# shows/movies itself.
_CATEGORIES = "('shows', 'movies', 'commercials')"

_NOT_YET_TRANSCRIBED = (
    "realpath NOT IN (SELECT path FROM transcripts_index "
    "  WHERE NOT (status = 'error' AND created_at < "
    "  strftime('%Y-%m-%dT%H:%M:%S', 'now', 'localtime', '-1 day')))")


def pending_episodes(limit: int) -> List[Dict[str, Any]]:
    """Next episodes without a transcript, path order (stable +
    resumable). A file that errored is retried once, a day later — most
    errors are a passing GPU or NFS hiccup (2026-10-02: 2 of 4 decoded
    fine on a second look). A second failure is final ('failed')."""
    conn = _conn()
    # Movies included (2026-09-28): they air on span/marathon
    # stations WITH commercial breaks, so the judge needs their
    # transcripts too. Shows keep queue priority — movies trail.
    # Within shows, files whose names carry no episode title go first:
    # they're the ones only content verification can prove are numbered
    # right, and that verification reads these transcripts.
    from krevon.episode_title_match import filename_title
    rows = conn.execute(
        "SELECT realpath, uuid, duration, category FROM library_entries "
        "WHERE category IN " + _CATEGORIES + " AND uuid IS NOT NULL "
        "AND " + _NOT_YET_TRANSCRIBED
    ).fetchall()
    conn.close()
    # Operator-flagged shows jump the queue (main_config transcripts.
    # priority_shows) — e.g. a season whose labels are suspect and needs
    # the content verifier soon.
    priority = set()
    try:
        from krevon.station_io import StationIO
        cfg = (StationIO().load_main_config() or {}).get("transcripts") or {}
        priority = {str(t) for t in (cfg.get("priority_shows") or [])}
    except Exception:  # noqa: BLE001
        pass
    # New arrivals jump the queue (2026-10-01: every episode should be
    # fully enriched without a human): verification, the
    # dialogue check on subtitles, transcript subtitles and break
    # judging all wait on a transcript, and with ~8,500 queued a new
    # episode waited weeks. Order:
    #   1. files filed through incoming in the last 30 days,
    #   2. the rest of those files' seasons (verification needs a
    #      season's every file transcribed before it checks any),
    #   3. operator-flagged shows (priority_shows),
    #   4. anything else added to the library in the last 14 days,
    #   5. the rest, as before.
    conn2 = _conn()
    info = {r[0]: (r[1], r[2], r[3]) for r in conn2.execute(
        "SELECT realpath, derived_tag, season_number, "
        "created_at > datetime('now', '-14 days') FROM library_entries "
        "WHERE category IN ('shows', 'movies')")}
    try:
        filed = {r[0] for r in conn2.execute(
            "SELECT target_realpath FROM incoming_items WHERE status = "
            "'filed' AND filed_at > strftime('%s', 'now') - 30 * 86400 "
            "AND target_realpath IS NOT NULL")}
    except Exception:  # noqa: BLE001 — no incoming table yet
        filed = set()
    conn2.close()
    filed_seasons = {info[p][:2] for p in filed if p in info}

    commercials = {r["realpath"] for r in rows
                   if r["category"] == "commercials"}

    def tier(rp: str) -> int:
        if rp in commercials:
            return 5        # after every episode and movie
        tag, sn, fresh = info.get(rp, (None, None, 0))
        if rp in filed:
            return 0
        if (tag, sn) in filed_seasons:
            return 1
        if tag in priority:
            return 2
        if fresh:
            return 3
        return 4
    rows = sorted(
        (dict(r) for r in rows),
        key=lambda r: (tier(r["realpath"]),
                       r["category"] == "movies",
                       r["category"] == "shows"
                       and filename_title(r["realpath"]) is not None,
                       r["realpath"]))
    for r in rows:
        r.pop("category", None)
    return rows[:limit]


# -- crash guard ----------------------------------------------------------
# A GPU fault aborts the whole batch process, leaving no record of which
# file did it — so the next batch started on the same file. Good Eats
# S14E20 looped seven times in four minutes (2026-10-03), a warning and
# a driver fault each time. run_batch notes the file it is on; the agent
# reads that note when a batch dies, and a file that kills two batches
# is set aside like any other error (retried once, a day later).
INFLIGHT_NOTE = "runtime/transcripts_inflight.json"
CRASHES_BEFORE_SET_ASIDE = 2


def _write_note(note: Dict[str, Any]) -> None:
    tmp = INFLIGHT_NOTE + ".tmp"
    with open(tmp, "w", newline="\n") as f:
        json.dump(note, f)
    os.replace(tmp, INFLIGHT_NOTE)


def _read_note() -> Dict[str, Any]:
    try:
        with open(INFLIGHT_NOTE) as f:
            note = json.load(f)
        return note if isinstance(note, dict) else {}
    except (OSError, ValueError):
        return {}


def _note_batch_start() -> None:
    """A new batch process is up and is not on any file yet. The note
    keeps a file's crash count across batches, so a batch that dies
    before it reaches a file (the queue query hitting a locked
    database) must not be charged to the file the LAST batch was on."""
    try:
        note = _read_note()
        if note.get("path"):
            note["live"] = False
            _write_note(note)
    except OSError:
        pass


def _note_inflight(path: Optional[str]) -> None:
    try:
        if path is None:
            if os.path.exists(INFLIGHT_NOTE):
                os.remove(INFLIGHT_NOTE)
            return
        prev = _read_note()
        crashes = prev.get("crashes", 0) if prev.get("path") == path else 0
        _write_note({"path": path, "crashes": crashes, "live": True})
    except OSError:
        pass


def note_batch_crash() -> Optional[Dict[str, Any]]:
    """The batch process died. Returns {"path", "crashes", "set_aside"}
    for the file it was on, or None when it wasn't on one."""
    note = _read_note()
    path = note.get("path")
    if not path or not note.get("live", True):
        return None
    crashes = int(note.get("crashes") or 0) + 1
    set_aside = crashes >= CRASHES_BEFORE_SET_ASIDE
    if set_aside:
        conn = _conn()
        try:
            row = conn.execute("SELECT uuid FROM library_entries WHERE "
                               "realpath = ?", (path,)).fetchone()
            prior = conn.execute("SELECT status FROM transcripts_index "
                                 "WHERE path = ?", (path,)).fetchone()
            if prior and prior[0] == "ok":
                # It died after this file's transcript was written and
                # before the next file was noted: the transcript is
                # good — never overwrite it with an error.
                set_aside = False
            else:
                final = bool(prior and prior[0] == "error")
                _write_index(conn, path=path, uuid=(row[0] if row else ""),
                             json_path="", model=DEFAULT_MODEL, language="",
                             duration_s=0, segment_count=0, word_count=0,
                             status="failed" if final else "error")
        finally:
            conn.close()
        _note_inflight(None)
    else:
        try:
            _write_note({"path": path, "crashes": crashes, "live": True})
        except OSError:
            pass
    return {"path": path, "crashes": crashes, "set_aside": set_aside}


def pending_count() -> int:
    conn = _conn()
    n = conn.execute(
        "SELECT COUNT(*) FROM library_entries "
        "WHERE category IN " + _CATEGORIES + " AND uuid IS NOT NULL "
        "AND " + _NOT_YET_TRANSCRIBED
    ).fetchone()[0]
    conn.close()
    return n


class _YieldToEncoder(Exception):
    """An NVENC encode started while a file was being transcribed."""


def _is_nvenc_encoder(cmdline: bytes) -> bool:
    """An ffmpeg or mpv process encoding on NVENC. Live TV encodes with
    mpv (--ovc=h264_nvenc), not ffmpeg — missing it let Whisper batches
    start under a Live TV stream on 2026-09-30 and every one
    died with Xid 31 until the stream stopped."""
    argv = cmdline.split(b"\0")
    prog = os.path.basename(argv[0]) if argv else b""
    return prog in (b"ffmpeg", b"mpv") and b"_nvenc" in cmdline


def _nvenc_busy() -> bool:
    """True while any ffmpeg or mpv is encoding on NVENC (browser playback,
    Live TV, a transcode). NVENC work concurrent with our CUDA kernels
    faults the GPU (Xid 31/109, 2026-09-29: every overnight worker crash
    coincided with an NVENC bumper render), and those encodes are
    interactive, so transcription yields to them."""
    try:
        for pid in os.listdir("/proc"):
            if not pid.isdigit():
                continue
            try:
                with open(f"/proc/{pid}/cmdline", "rb") as fh:
                    cmd = fh.read()
            except OSError:
                continue
            if _is_nvenc_encoder(cmd):
                return True
    except OSError:
        pass
    return False


def _show_language(conn, path: str) -> Optional[str]:
    """The language this file's show is spoken in, once its transcripts
    say so (3+ episodes, 80%+ agreeing) — else None and Whisper detects.
    Detection only hears the first 30 seconds, so a cold open in another
    language (Brimstone 'Poem' in Chinese, Alias scenes in Russian and
    German) transcribed a whole English episode as foreign text."""
    try:
        rows = conn.execute(
            "SELECT ti.language, COUNT(*) FROM transcripts_index ti "
            "JOIN library_entries le ON le.realpath = ti.path "
            "WHERE ti.status = 'ok' AND ti.word_count > 50 "
            "AND le.derived_tag = (SELECT derived_tag FROM library_entries "
            "  WHERE realpath = ?) "
            "GROUP BY ti.language ORDER BY 2 DESC", (path,)).fetchall()
    except Exception:  # noqa: BLE001
        return None
    total = sum(r[1] for r in rows)
    if total >= 3 and rows[0][1] >= 0.8 * total and rows[0][0]:
        return rows[0][0]
    return None


def transcript_path(uuid: str) -> str:
    return os.path.join(TRANSCRIPTS_DIR, f"{uuid}.json")


def load_transcript(uuid: str) -> Optional[Dict[str, Any]]:
    try:
        with open(transcript_path(uuid)) as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return None


def _errored_before(conn, path: str) -> bool:
    """Is this the day-later retry of a file that failed once?"""
    try:
        r = conn.execute("SELECT status FROM transcripts_index WHERE "
                         "path = ?", (path,)).fetchone()
    except Exception:  # noqa: BLE001
        return False
    return bool(r and r[0] == "error")


def _write_index(conn, *, path: str, uuid: str, json_path: str,
                 model: str, language: str, duration_s: float,
                 segment_count: int, word_count: int,
                 status: str) -> None:
    conn.execute(
        "INSERT INTO transcripts_index (path, uuid, json_path, model, "
        "language, duration_s, segment_count, word_count, status, "
        "created_at) VALUES (?,?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(path) DO UPDATE SET uuid=excluded.uuid, "
        "json_path=excluded.json_path, model=excluded.model, "
        "language=excluded.language, duration_s=excluded.duration_s, "
        "segment_count=excluded.segment_count, "
        "word_count=excluded.word_count, status=excluded.status, "
        "created_at=excluded.created_at",
        (path, uuid, json_path, model, language, duration_s,
         segment_count, word_count, status,
         datetime.now().isoformat(timespec="seconds")))
    conn.commit()


def _beam_for(model_name: str) -> int:
    """Greedy for turbo (measured equal to beam 5 on English, 1.5x
    faster); faster-whisper's default beam 5 for the full model."""
    return 1 if "turbo" in model_name else 5


def _model_for(show_language: Optional[str], model_name: str) -> str:
    if show_language and show_language != "en":
        return FOREIGN_MODEL
    return model_name


def _subtitles_after(path: str) -> None:
    """A file OpenSubtitles was already asked about, still without a
    subtitle a player can use: its transcript's subtitle now. The
    fetcher writes that fallback only when its search comes back empty
    — a file transcribed AFTER that search waited for the fetcher's
    rotation to come round again, days (Hardcastle and McCormick S02,
    2026-10-04). A file not asked yet is left to the fetcher, which now
    has the transcript to fall back on."""
    try:
        from krevon import subtitle_fetch as sf
        from krevon import subtitle_fetch_agent as sfa
        from krevon import transcript_subs
        try:
            with open(sfa._STATE_PATH) as fh:
                asked = json.load(fh).get(path)
        except (OSError, ValueError):
            return
        if not isinstance(asked, dict) or sf.has_player_pickable_subtitle(path):
            return
        out = transcript_subs.write_for(path)
        if out:
            _log.info("transcripts: subtitles written from the new "
                      "transcript (OpenSubtitles had none): %s",
                      os.path.basename(out))
    except Exception as e:  # noqa: BLE001
        _log.info("transcripts: subtitles after %s: %s",
                  os.path.basename(path), e)


def _has_cuda() -> bool:
    """Is there an NVIDIA graphics card ctranslate2 can use?"""
    try:
        import ctranslate2
        return ctranslate2.get_cuda_device_count() > 0
    except Exception:  # noqa: BLE001
        return False


def _model_source(name: str) -> str:
    """What to give WhisperModel for `name`. On Windows the model goes
    into a plain folder of its own: Hugging Face's cache links its files
    with symlinks, which an ordinary Windows user can't make, and then
    keeps a second copy of the 1.6 GB model (2026-12-02, the Windows
    server app). Elsewhere: the name, cached in MODELS_DIR as before."""
    if os.name != "nt":
        return name
    import warnings
    try:
        from faster_whisper.utils import download_model
    except ImportError:   # an older faster-whisper, or a stand-in
        return name
    with warnings.catch_warnings():
        # faster-whisper still passes local_dir_use_symlinks, which
        # huggingface_hub now ignores and warns about.
        warnings.filterwarnings("ignore", message=".*local_dir_use_symlinks.*")
        return download_model(name, output_dir=os.path.join(MODELS_DIR, name))


def load_model(name: str, cuda: bool, compute_type: str = DEFAULT_COMPUTE):
    """The Whisper model `name`: on the NVIDIA card when there is one
    (the processor if that fails, with a warning), else on the processor
    — the Mac and most Windows PCs, where that is the plan and not a
    fault to warn about on every batch (2026-12-02)."""
    from faster_whisper import WhisperModel
    source = _model_source(name)
    if not cuda:
        _log.info("transcripts: no NVIDIA graphics card — "
                  "transcribing on the processor (int8)")
        return WhisperModel(source, device="cpu", compute_type="int8",
                            download_root=MODELS_DIR)
    try:
        return WhisperModel(source, device="cuda", compute_type=compute_type,
                            download_root=MODELS_DIR)
    except Exception as e:  # noqa: BLE001
        _log.warning("GPU model load failed (%s) — falling back "
                     "to CPU int8 (slow but correct)", e)
        return WhisperModel(source, device="cpu", compute_type="int8",
                            download_root=MODELS_DIR)


def run_batch(limit: int, *, model_name: str = DEFAULT_MODEL,
              compute_type: str = DEFAULT_COMPUTE) -> int:
    """Transcribe up to `limit` pending episodes. Loads the model
    once, releases everything on exit (this runs in a short-lived
    subprocess). Returns episodes completed."""
    _note_batch_start()
    todo = pending_episodes(limit)
    if not todo:
        return 0
    _preload_cuda_libs()
    from faster_whisper import WhisperModel
    # Hugging Face's library warns about unauthenticated downloads; the
    # model is public and that is how Krevon fetches it.
    logging.getLogger("huggingface_hub").setLevel(logging.ERROR)
    cuda = _has_cuda()
    models: Dict[str, Any] = {}

    def _model(name: str):
        # Loaded on first use: a batch with no foreign show never pays
        # for the second model.
        if name not in models:
            t0 = time.monotonic()
            models[name] = load_model(name, cuda, compute_type)
            _log.info("transcripts: model %s ready in %.0fs", name,
                      time.monotonic() - t0)
        return models[name]

    def _transcribe(name: str, path: str, language: Optional[str],
                    word_timings: bool = True):
        segs_iter, info = _model(name).transcribe(
            path, word_timestamps=word_timings, vad_filter=True,
            condition_on_previous_text=False, language=language,
            beam_size=_beam_for(name))
        segments = []
        words = 0
        checked = time.monotonic()
        for s in segs_iter:
            # An encode that starts mid-file (someone tunes Live TV)
            # must not share the GPU with us — stop and redo the
            # file once it's free.
            if time.monotonic() - checked >= 2:
                checked = time.monotonic()
                if _nvenc_busy():
                    raise _YieldToEncoder()
            seg: Dict[str, Any] = {
                "start": round(s.start, 2), "end": round(s.end, 2),
                "text": s.text.strip(),
                "avg_logprob": round(s.avg_logprob, 3),
                "no_speech_prob": round(s.no_speech_prob, 3),
            }
            if s.words:
                seg["words"] = [
                    {"w": w.word, "s": round(w.start, 2),
                     "e": round(w.end, 2)} for w in s.words]
                words += len(s.words)
            segments.append(seg)
        return segments, words, info
    # BatchedInferencePipeline retired (2026-09-28, GPU-fault
    # saga endgame): FP16, the allocator swap, and batch 16→4 each
    # failed to stop the illegal-memory-access worker deaths, and the
    # crash rate tracks file length — the batched pipeline's
    # variable-length chunk path is the last suspect standing.
    # Sequential transcribe is the stock, boring, stable path; it
    # trades ~2-3x throughput for zero crash churn.
    _log.info("transcripts: %d episode(s) this batch", len(todo))

    os.makedirs(TRANSCRIPTS_DIR, exist_ok=True)
    done = 0
    queue = list(todo)
    while queue:
        row = queue.pop(0)
        if _nvenc_busy():
            _log.info("transcripts: waiting for an NVENC encode to finish")
            while _nvenc_busy():
                time.sleep(5)
        path, uuid = row["realpath"], row["uuid"]
        _note_inflight(path)
        t1 = time.monotonic()
        conn = _conn()
        try:
            lang = _show_language(conn, path)
            used = _model_for(lang, model_name)
            # The second try is a DIFFERENT try: without per-word
            # timings. Word alignment is where a file fails for good —
            # Twin Peaks S03E09 ends its speech on a zero-length segment
            # and the aligner raises on it, identically, every time
            # (2026-10-04); repeating the same attempt a day later could
            # only fail again. Line-level timings are enough for the
            # checks, the subtitles and the break rules.
            word_timings = not _errored_before(conn, path)
            segments, words, info = _transcribe(used, path, lang,
                                                word_timings)
            if lang is None and info.language != "en" \
                    and used != FOREIGN_MODEL:
                # A show not yet known to be foreign: turbo's draft of a
                # non-English file is redone with the full model.
                used = FOREIGN_MODEL
                segments, words, info = _transcribe(used, path, None,
                                                    word_timings)
            jpath = transcript_path(uuid)
            with open(jpath, "w", newline="\n") as f:
                json.dump({"uuid": uuid, "path": path,
                           "model": used,
                           "language": info.language,
                           "duration_s": round(info.duration, 2),
                           "segments": segments}, f)
            _write_index(conn, path=path, uuid=uuid, json_path=jpath,
                         model=used, language=info.language,
                         duration_s=round(info.duration, 2),
                         segment_count=len(segments), word_count=words,
                         status="ok")
            done += 1
            _log.info("transcripts: %s → %d segs / %d words in %.0fs",
                      os.path.basename(path)[:50], len(segments),
                      words, time.monotonic() - t1)
            _subtitles_after(path)
        except _YieldToEncoder:
            _log.info("transcripts: yielding the GPU to an NVENC encode; "
                      "%s will be redone", os.path.basename(path)[:50])
            queue.insert(0, row)
        except Exception as e:  # noqa: BLE001
            prior = conn.execute(
                "SELECT status FROM transcripts_index WHERE path = ?",
                (path,)).fetchone()
            final = bool(prior and prior[0] == "error")
            _log.warning("transcripts: FAILED %s%s: %s", path,
                         " (again — giving up)" if final else
                         " (retried tomorrow)", e)
            _write_index(conn, path=path, uuid=uuid, json_path="",
                         model=model_name, language="", duration_s=0,
                         segment_count=0, word_count=0,
                         status="failed" if final else "error")
        finally:
            conn.close()
    _note_inflight(None)
    return done


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s:%(levelname)s:%(name)s:"
                               "%(message)s")
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=12)
    ap.add_argument("--model", default=DEFAULT_MODEL)
    args = ap.parse_args()
    n = run_batch(args.limit, model_name=args.model)
    print(f"batch done: {n} episode(s)")
