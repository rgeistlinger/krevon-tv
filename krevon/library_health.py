"""Library health: the integrity checks that kept the TV library clean
on 2026-09-30, runnable by the nightly health agent as well as by hand
(tools/library_audit.py). Read-only — every check reports; nothing is
changed here.

audit() returns (info, findings): findings maps a check name to example
strings. A clean library has no findings except the "(info)" ones.
"""
from __future__ import annotations

import json
import subprocess
import os
import re
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from typing import Any, Dict, List, Optional, Tuple

from krevon.media_path import _under, local_path

VIDEO = {".mkv", ".mp4", ".avi", ".m4v", ".mov", ".wmv", ".mpg", ".mpeg",
         ".ts", ".webm", ".flv", ".divx", ".ogm"}
SIDE = (".nfo", ".srt", ".ass", ".ssa", ".sub", ".idx", ".vtt")
SHOWS_ROOT = "/app/media/TV Shows"   # the Docker image's; see _shows_root()


def _shows_root() -> str:
    """The TV Shows library folder: library_roots' 'shows' (on the Mac and
    Windows servers it is wherever the owner keeps it), else SHOWS_ROOT."""
    try:
        from krevon.station_manager import StationManager
        top = ((StationManager().server_conf or {}).get("library_roots")
               or {}).get("shows")
        if isinstance(top, str) and top:
            return os.path.normpath(top)
    except Exception:  # noqa: BLE001
        pass
    return SHOWS_ROOT
# Capitalised words that aren't names (sentence starts).
_NAME_STOP = set("""What This That There They Well When Where Your Come Just Maybe
Look Then Have Okay Yeah Please Thank Nothing Tell Know Right Because Here Listen
Sorry Never Good Hello Wait Stop With From About After Before Some Does Will Would
Could Should Those These Every Nobody Something Anything Everything Everyone
Somebody Really Thanks Great Gonna Gotta Mister Alright""".split())


def audit(show: Optional[str] = None
          ) -> Tuple[Dict[str, Any], Dict[str, List[str]]]:
    """Run every check (optionally for one show)."""
    from krevon.content_verify import _conn, _season_episodes
    from krevon.episode_order import broadcast_order, keep_start
    from krevon.episode_renumber import (_file_part, _locked_seasons,
                                         _multi_series_tags,
                                         embedded_title_confirms)
    from krevon.metadata.episode_parser import parse_episode_info

    c = _conn()
    shows = _shows_root()
    F: Dict[str, List[Any]] = defaultdict(list)
    info: Dict[str, Any] = {}

    where, args = "category='shows'", []
    if show:
        where += " AND derived_tag=?"
        args.append(show)
    rows = [dict(r) for r in c.execute(
        "SELECT id, realpath, path, derived_tag, tmdb_show_id, season_number, "
        "episode_number, episode_title, metadata_source, metadata_fetched_at "
        f"FROM library_entries WHERE {where}", args)]
    by_rp = {r["realpath"]: r for r in rows}
    info["rows"] = len(rows)
    locked_shows = {r[0] for r in c.execute(
        "SELECT derived_tag FROM episode_match_modes WHERE mode='filename'")}
    season_locks = _locked_seasons(c)
    multi = _multi_series_tags(c)
    pins = {r[0]: (r[1], r[2], r[3]) for r in c.execute(
        "SELECT path, tmdb_season, tmdb_episode, tmdb_show_id FROM episode_pins")}
    tm_cache: Dict[tuple, Dict[int, Dict[str, Any]]] = {}

    def tmdb(sid, sn):
        k = (int(sid), int(sn))
        if k not in tm_cache:
            try:
                tm_cache[k] = {int(e["episode"]): e for e in
                               (_season_episodes(c, *k) or [])
                               if e.get("episode") is not None}
            except Exception:  # noqa: BLE001
                tm_cache[k] = {}
        return tm_cache[k]

    # ── rows vs disk / filenames ────────────────────────────────────
    groups = defaultdict(list)
    for r in rows:
        rp, tag = r["realpath"], r["derived_tag"]
        name = os.path.basename(rp)
        if not os.path.exists(rp):
            F["row without a file"].append(rp)
            continue
        if r["path"] and not os.path.exists(
                local_path(r["path"])):
            F["relative path names a missing file (schedule plays it)"].append(
                f"{r['path']} (real: {rp})")
        if not r["metadata_fetched_at"]:
            F["never enriched (hidden from guide/pages)"].append(rp)
        elif r["tmdb_show_id"] is None:
            F["no TMDB match"].append(f"{tag}: {name}")
        sn, en = r["season_number"], r["episode_number"]
        if sn is None or en is None:
            if r["metadata_fetched_at"]:
                F["no season/episode number"].append(rp)
            continue
        p = parse_episode_info(rp)
        if p and p.season == sn and p.episode != en:
            F["stored number differs from filename"].append(
                f"{name}: stored E{en}")
        # A folder named for the stored season is the operator filing it
        # there on purpose (Crusade's 'S01E01' files in Babylon_5/S06).
        fm = re.search(r"(?:^|\b)(?:s|season\s*)(\d{1,2})$",
                       os.path.basename(os.path.dirname(rp)), re.IGNORECASE)
        if p and p.season is not None and p.season != sn and sn != 0 \
                and not (fm and int(fm.group(1)) == sn):
            F["stored season differs from filename"].append(
                f"{name}: stored S{sn}")
        if sn > 0:
            groups[(tag, r["tmdb_show_id"], sn, en)].append(name)
        # A filename title that names a different TMDB episode than
        # this file's identity (its pin, else its number).
        if r["tmdb_show_id"] and sn > 0:
            pin = pins.get(rp)
            ident = pin[1] if pin and pin[0] == sn else en
            eps = tmdb(r["tmdb_show_id"], sn)
            me = eps.get(int(ident))
            if eps and me and not embedded_title_confirms(rp, me["name"]):
                hits = [n for n, e in eps.items()
                        if embedded_title_confirms(rp, e["name"], exact=True)]
                if len(hits) == 1 and hits[0] != ident and not _file_part(rp):
                    F["filename title names another episode"].append(
                        f"{name}: is E{ident} '{me['name']}', title says "
                        f"E{hits[0]} '{eps[hits[0]]['name']}'")
            if eps and int(ident) not in eps and ident is not None:
                if (tag not in locked_shows and (tag, sn) not in season_locks
                        and not pin and r["metadata_source"] != "manual"):
                    F["number not in TMDB season (no pin)"].append(
                        f"{name}: E{ident}, TMDB has {len(eps)}")
        # Pin sanity.
        pin = pins.get(rp)
        if pin and r["tmdb_show_id"] and pin[2] and pin[2] != r["tmdb_show_id"]:
            F["pin for a different show (inert)"].append(rp)
        elif pin and r["tmdb_show_id"]:
            if pin[1] not in tmdb(r["tmdb_show_id"], pin[0]):
                F["pin to an episode TMDB doesn't list"].append(
                    f"{name}: S{pin[0]}E{pin[1]}")
        # .nfo agreement.
        nfo = os.path.splitext(rp)[0] + ".nfo"
        if os.path.exists(nfo):
            try:
                root = ET.parse(nfo).getroot()
            except (ET.ParseError, OSError):
                root = None
            if root is not None and root.tag == "episodedetails":
                def t(tag_):
                    el = root.find(tag_)
                    return (el.text or "").strip() if el is not None else ""
                if t("episode") and t("episode") != str(en):
                    F[".nfo episode number disagrees"].append(
                        f"{name}: nfo E{t('episode')}, db E{en}")
                if t("season") and t("season") != str(sn):
                    F[".nfo season disagrees"].append(
                        f"{name}: nfo S{t('season')}, db S{sn}")
                if t("title") and r["episode_title"] and \
                        t("title") != r["episode_title"]:
                    F[".nfo title disagrees"].append(
                        f"{name}: nfo '{t('title')}', db '{r['episode_title']}'")
    for (tag, sid, sn, en), names in groups.items():
        if len(names) > 1:
            F["shared episode number"].append(
                f"{tag} S{sn:02d}E{en:02d}: " + " | ".join(sorted(names)))

    # ── disk walk ───────────────────────────────────────────────────
    root = shows
    if show:
        ex = next(iter(rows), None)
        root = os.path.join(shows, show) if not ex else \
            os.path.join(shows, os.path.relpath(ex["realpath"], shows).split(os.sep)[0])
    stems = set()
    videos = []
    sidecars = []
    for d, dirs, files in os.walk(root):
        dirs[:] = [x for x in dirs if not x.startswith((".", "@", "#"))]
        for f in files:
            full = os.path.join(d, f)
            if f.startswith(".renumber-"):
                F["leftover temp file from a rename"].append(full)
                continue
            if f.startswith("."):
                continue
            ext = os.path.splitext(f)[1].lower()
            if ext in VIDEO:
                videos.append(full)
                stems.add(os.path.splitext(full)[0])
            elif ext in SIDE:
                sidecars.append(full)
    for s in sidecars:
        base = os.path.splitext(s)[0]
        # 'X.en.srt' / 'X.en.forced.srt' belong to 'X'.
        cands = {base, re.sub(r"(\.[A-Za-z]{2,3}(-[A-Za-z]{2,4})?)?(\.(forced|sdh|cc|default))*$", "", base)}
        b2 = base
        for _ in range(3):
            b2 = os.path.splitext(b2)[0]
            cands.add(b2)
        if not cands & stems and not os.path.basename(s).lower().startswith(("tvshow", "season")):
            F["sidecar without a video"].append(s)
    info["videos on disk"] = len(videos)
    for v in videos:
        if v not in by_rp:
            F["video on disk not in library"].append(v)
    sizes = defaultdict(list)
    for v in videos:
        try:
            sizes[(os.path.relpath(v, shows).split(os.sep)[0],
                   os.path.basename(v), os.path.getsize(v))].append(v)
        except OSError:
            pass
    for k, vs in sizes.items():
        if len(vs) > 1:
            F["same name + size twice in a show (duplicate?)"].append(" | ".join(vs))

    # ── sequences ───────────────────────────────────────────────────
    all_rows = {r[0]: {"realpath": r[0], "season_number": r[1],
                       "episode_number": r[2], "episode_air_date": r[3],
                       "tmdb_show_id": r[4], "derived_tag": r[5]}
                for r in c.execute(
                    "SELECT realpath, season_number, episode_number, "
                    "episode_air_date, tmdb_show_id, derived_tag "
                    "FROM library_entries WHERE category='shows'")}
    nseq = 0
    for sid, name, tag, cur in c.execute(
            "SELECT id, sequence_name, tag_path, current_index FROM named_sequence"):
        ents = [f for (f,) in c.execute(
            "SELECT fpath FROM sequence_entries WHERE named_sequence_id=? "
            "ORDER BY sequence_index", (sid,))]
        if not ents:
            continue
        # Not `shows`: that name holds the shows folder, which the
        # upcoming-schedule check below needs (2026-12-02: reusing it made
        # every nightly pass fail with "path should be string … not set").
        seq_shows = {all_rows[e]["derived_tag"] for e in ents if e in all_rows}
        if show and show not in seq_shows:
            continue
        nseq += 1
        label = f"{name} ({tag})"
        missing = [e for e in ents if not os.path.exists(e)]
        if missing:
            F["sequence entry file missing"].append(
                f"{label}: {len(missing)} e.g. {missing[0]}")
        if len(set(ents)) != len(ents):
            F["sequence lists a file twice"].append(label)
        if cur is None or cur < 0 or cur > len(ents):
            F["sequence cursor out of range"].append(f"{label}: {cur}/{len(ents)}")
        known = [all_rows[e] for e in ents if e in all_rows]
        if len(seq_shows) == 1 and len(known) == len(ents):
            # A deliberate mid-show start (Stargate from S5) is in order.
            want = keep_start(ents, [r["realpath"] for r in broadcast_order(known)])
            if want != ents:
                i = next(k for k, (x, y) in enumerate(zip(want, ents)) if x != y)
                F["sequence out of broadcast order"].append(
                    f"{label}: first at #{i}: has {os.path.basename(ents[i])}, "
                    f"expected {os.path.basename(want[i])}")
    info["sequences checked"] = nseq

    # ── upcoming schedule ───────────────────────────────────────────
    nblk = 0
    bad = defaultdict(int)
    for st, start, pj in c.execute(
            "SELECT station, start_time, plan_json FROM liquid_blocks "
            "WHERE end_time > datetime('now', 'localtime')"):
        nblk += 1
        try:
            plan = json.loads(pj or "[]")
        except ValueError:
            continue
        for e in plan if isinstance(plan, list) else []:
            p = (e or {}).get("path") or ""
            if not p or e.get("is_stream"):
                continue
            full = local_path(p)
            if _under(full, shows) is not None and not os.path.exists(full):
                if show and f"{os.sep}{show}{os.sep}" not in full:
                    continue
                bad[full] += 1
    info["upcoming blocks checked"] = nblk
    for p, n in bad.items():
        F["upcoming block plays a missing file"].append(f"{p} ({n} blocks)")

    # ── the hour rule (krevon/hour_rule_check.py) ───────────────────
    # A station-wide check, so only on the full nightly pass.
    if not show:
        try:
            from krevon import hour_rule_check
            for check, lines in hour_rule_check.findings(c).items():
                F[check] = lines
        except Exception as e:  # noqa: BLE001 — a check, never a failure
            info["hour rule check"] = f"skipped: {e}"

    # ── the same episode under two names (by dialogue) ──────────────
    # Sampled 5-word phrases shared by only a handful of files; two
    # files sharing most of theirs are one episode (Magnum's S07 folder
    # held Murder, She Wrote's 'Magnum on Ice'). A third or so shared is
    # a clip show reusing scenes — informational only.
    import zlib
    import itertools
    idx: Dict[int, List[str]] = defaultdict(list)
    nsh: Dict[str, int] = {}
    tsql = ("SELECT t.path, t.json_path FROM transcripts_index t JOIN "
            "library_entries le ON le.realpath = t.path WHERE "
            "le.category IN ('shows', 'movies') AND t.json_path IS NOT NULL")
    if show:
        tsql += " AND le.derived_tag = ?"
    for tp, jp in c.execute(tsql, args):
        try:
            with open(jp) as fh:
                d = json.load(fh)
        except (OSError, ValueError):
            continue
        segs = d.get("segments", []) if isinstance(d, dict) else d
        w = re.findall(r"[a-z']+", " ".join(
            x.get("text", "") for x in segs).lower())
        sh = {h for h in (zlib.crc32(" ".join(w[i:i + 5]).encode())
                          for i in range(len(w) - 4)) if h % 16 == 0}
        nsh[tp] = len(sh)
        for h in sh:
            idx[h].append(tp)
    shared: Dict[tuple, int] = defaultdict(int)
    for fs in idx.values():
        if 2 <= len(fs) <= 4:
            for x, y in itertools.combinations(sorted(fs), 2):
                shared[(x, y)] += 1
    for (x, y), n in shared.items():
        r = n / max(1, min(nsh[x], nsh[y]))
        if n >= 15 and r >= 0.25:
            key = ("same episode twice (dialogue)" if r >= 0.6 else
                   "shared scenes, likely a clip show (info)")
            F[key].append(f"{round(r * 100)}%: {x}  ==  {y}")
    info["transcripts compared"] = len(nsh)

    # ── subtitles that belong to another episode ────────────────────
    # A sidecar fetched by a file's OLD (wrong) number, or shipped with
    # a mislabeled rip, shares almost no 3-word phrases with the file's
    # own dialogue (right ones share 50-90%).
    import glob as _glob

    def tri(t):
        w = re.findall(r"[a-z']+", t.lower())
        return {" ".join(w[i:i + 3]) for i in range(len(w) - 2)}

    def dialogue_of(jp):
        try:
            with open(jp) as fh:
                d = json.load(fh)
        except (OSError, ValueError):
            return None
        segs = d.get("segments", []) if isinstance(d, dict) else d
        return " ".join(x.get("text", "") for x in segs)
    nsub = 0
    suspects = []   # (tag, video, sub, S, own, named)
    # English sidecars are judged against English transcripts only (as
    # subtitle_repair does): a French film's English subtitle shares no
    # phrases with its French dialogue and was listed at 0% (Vampire
    # humaniste cherche suicidaire consentant, 2026-10-05).
    lsql = tsql.replace("SELECT t.path, t.json_path FROM",
                        "SELECT t.path, t.json_path, t.language FROM")
    for tp, jp, tlang in c.execute(lsql, args):
        if tlang and tlang.lower() not in ("en", "eng", "english"):
            continue
        base = os.path.splitext(tp)[0]
        subs = [x for x in _glob.glob(_glob.escape(base) + "*.srt")
                if re.fullmatch(r"(\.(en|eng))?(\.(forced|sdh|cc))?\.srt",
                                x[len(base):], re.IGNORECASE)]
        if not subs:
            continue
        dialogue = dialogue_of(jp)
        try:
            with open(subs[0], errors="ignore") as fh:
                st = re.sub(r"\d+\s*\n\d\d:\d\d:\d\d[,.]\d+ --> .*\n", " ",
                            fh.read())
        except OSError:
            continue
        if dialogue is None:
            continue
        S, T = tri(st), tri(dialogue)
        if len(S) < 200 or len(T) < 200:
            continue
        nsub += 1
        own = len(S & T) / len(S)
        if own >= 0.2:
            continue
        # Phrasing alone misfires on translated/fan subs of the right
        # episode (Highlander S2: other words, same characters), so a
        # sub nobody else owns also needs its main names to be missing
        # from the dialogue ('The Bear' subs on Care Bears: Carmy,
        # Richie).
        top = [w for w, _ in Counter(
            w for w in re.findall(r"\b[A-Z][a-z]{3,}\b", st)
            if w not in _NAME_STOP).most_common(15)]
        low = dialogue.lower()
        named = sum(1 for w in top if w.lower() in low) / max(1, len(top))
        row = c.execute("SELECT derived_tag FROM library_entries WHERE "
                        "realpath = ?", (tp,)).fetchone()
        suspects.append((row[0] if row else None, tp, subs[0], S, own,
                         named))
    # The names test can't see a sub from the NEXT episode of a show
    # with a fixed cast (I Love Lucy S04, 2026-10-01: twenty sidecars
    # each one episode off, all Lucy/Ricky/Fred/Ethel). So a suspect's
    # dialogue is also looked for among the show's other files: one of
    # them owning it settles it.
    owners: Dict[str, tuple] = {}
    for tag in {t for t, *_ in suspects if t}:
        mine = [x for x in suspects if x[0] == tag]
        for tp2, jp2 in c.execute(
                "SELECT t.path, t.json_path FROM transcripts_index t JOIN "
                "library_entries le ON le.realpath = t.path WHERE "
                "le.derived_tag = ? AND t.json_path IS NOT NULL", (tag,)):
            dlg = dialogue_of(jp2)
            if not dlg:
                continue
            T2 = tri(dlg)
            for _, tp, sub, S, _o, _n in mine:
                if tp2 == tp:
                    continue
                r = len(S & T2) / len(S)
                if r >= 0.4 and r > owners.get(sub, (0,))[0]:
                    owners[sub] = (r, tp2)
    for _tag, tp, sub, S, own, named in suspects:
        if sub in owners:
            F["subtitles don't match the file's dialogue"].append(
                f"{round(100 * own)}%: {sub} (it's "
                f"{os.path.basename(owners[sub][1])}'s)")
        elif named < 0.5:
            F["subtitles don't match the file's dialogue"].append(
                f"{round(100 * own)}%: {sub}")
    info["subtitles checked"] = nsub
    # Timing: the nightly subtitle_sync pass retimes what it can; what's
    # left measured out of step is listed (normally nothing).
    from krevon import subtitle_sync
    for d in subtitle_sync.out_of_step(c):
        F["subtitles out of step with the speech"].append(d)

    # ── episodes missing from seasons the library holds ─────────────
    # Informational: a sourcing list, not something wrong with a file
    # (krevon/missing_episodes.py; the show page greys the same rows).
    try:
        from krevon import missing_episodes
        miss = missing_episodes.missing(c, show_tag=show, fetch=True)
        info["episodes missing"] = len(miss)
        lines = missing_episodes.health_lines(miss)
        if lines:
            F["episodes missing — to source (info)"] = lines
    except Exception as e:  # noqa: BLE001 — one check never sinks the pass
        info["episodes missing"] = f"check failed: {e}"

    c.close()
    return info, dict(F)


# ---------------------------------------------------------------------
# Decode check, incremental (what tools/decode_check.py does for the
# whole library, but only for files new or changed since last time)
# ---------------------------------------------------------------------

def _decode_table(conn) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS decode_checks ("
        "  realpath TEXT PRIMARY KEY, size INTEGER, mtime REAL,"
        "  ok INTEGER, verdict TEXT, detail TEXT, checked_at REAL)")


def _seed_from_tool(conn) -> int:
    """Take over tools/decode_check.py's results (the full 2026-09-30
    pass) so the first nightly run doesn't redo 18,000 files."""
    path = "runtime/decode_check.jsonl"
    if not os.path.exists(path) or conn.execute(
            "SELECT 1 FROM decode_checks LIMIT 1").fetchone():
        return 0
    import time
    n = 0
    with open(path) as fh:
        for ln in fh:
            try:
                r = json.loads(ln)
                st = os.stat(r["path"])
            except (ValueError, KeyError, OSError):
                continue
            conn.execute(
                "INSERT OR REPLACE INTO decode_checks VALUES (?,?,?,?,?,?,?)",
                (r["path"], st.st_size, st.st_mtime, 1 if r.get("ok") else 0,
                 "fine" if r.get("ok") else None, None, time.time()))
            n += 1
            if n % 500 == 0:
                conn.commit()
    conn.commit()
    return n


def decode_pass(conn, budget_seconds: float = 3 * 3600) -> Dict[str, int]:
    """Decode-check every show/movie file that's new or changed since
    its last check. Failures of the quick tail check get the full
    measurement (media_decode.classify)."""
    import time
    from concurrent.futures import ThreadPoolExecutor
    from krevon.media_decode import classify, tail_ok
    _decode_table(conn)
    conn.commit()
    _seed_from_tool(conn)
    # A check that timed out is asked again each night (a stalled NFS
    # read looks the same as a damaged file, once).
    known = {r[0]: (r[1], r[2]) for r in conn.execute(
        "SELECT realpath, size, mtime FROM decode_checks "
        "WHERE verdict IS NOT 'timeout'")}
    todo = []
    for rp, dur in conn.execute(
            "SELECT realpath, duration FROM library_entries WHERE category "
            "IN ('shows', 'movies') AND duration > 120"):
        try:
            st = os.stat(rp)
        except OSError:
            continue
        k = known.get(rp)
        if k and k[0] == st.st_size and abs((k[1] or 0) - st.st_mtime) < 1:
            continue
        todo.append((rp, float(dur), st.st_size, st.st_mtime))
    t0 = time.time()
    counts: Dict[str, int] = defaultdict(int)

    def one(x):
        rp, dur, size, mtime = x
        if time.time() - t0 > budget_seconds:
            return None
        t = tail_ok(rp, dur)
        if t["ok"]:
            return (rp, size, mtime, 1, "fine", None)
        # One file whose decode hangs must not take the night with it:
        # the timeout escaped through the pool and aborted the whole
        # pass — no findings recorded, no subtitle repair, no folder
        # sweep, and the agent re-ran the full audit every 10 minutes
        # until 7 am (review 2026-10-03).
        try:
            c = classify(rp, dur)
        except (subprocess.SubprocessError, OSError) as e:
            return (rp, size, mtime, 0, "timeout",
                    json.dumps({"error": str(e)[:200]}))
        return (rp, size, mtime, 1 if c["verdict"] == "fine" else 0,
                c["verdict"], json.dumps(c))

    with ThreadPoolExecutor(3) as ex:
        for res in ex.map(one, todo):
            if res is None:
                counts["deferred"] += 1
                continue
            # Commit each result: this pass runs for a long time and an
            # open write transaction locks the whole library database
            # (2026-09-30: ten minutes of "database is locked" across
            # every agent while a test pass held one).
            conn.execute("INSERT OR REPLACE INTO decode_checks VALUES "
                         "(?,?,?,?,?,?,?)", (*res, time.time()))
            conn.commit()
            counts[res[4]] += 1
    return dict(counts)


def decode_findings(conn) -> Dict[str, List[str]]:
    _decode_table(conn)
    out: Dict[str, List[str]] = defaultdict(list)
    names = {"BROKEN": "file stops early (re-copy it)",
             "black-end": "picture stops before the sound (info)",
             "length": "recorded length longer than the content",
             "timeout": "decode check timed out — asked again tonight (info)"}
    for rp, verdict, detail in conn.execute(
            "SELECT realpath, verdict, detail FROM decode_checks WHERE ok = 0"):
        if not os.path.exists(rp):
            continue
        d = json.loads(detail or "{}")
        if verdict == "timeout":
            out[names[verdict]].append(rp)
            continue
        out[names.get(verdict, f"decode: {verdict}")].append(
            f"{rp} (video to {d.get('video_end', '?')}s, audio to "
            f"{d.get('audio_end', '?')}s)")
    return dict(out)


# ---------------------------------------------------------------------
# Findings table (what the Health page shows)
# ---------------------------------------------------------------------

def _conn():
    import sqlite3
    from krevon.db_util import connect_db
    from krevon.library_io import LibraryIO
    conn = connect_db(LibraryIO().db_path)
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE IF NOT EXISTS library_health_findings ("
        "  id INTEGER PRIMARY KEY,"
        "  check_name TEXT NOT NULL, detail TEXT NOT NULL,"
        "  severity TEXT, first_seen REAL, last_seen REAL,"
        "  resolved_at REAL, acked_at REAL, acked_by TEXT,"
        "  UNIQUE (check_name, detail))")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS library_health_runs ("
        "  id INTEGER PRIMARY KEY, started_at REAL, finished_at REAL,"
        "  info_json TEXT, counts_json TEXT)")
    return conn


def severity(check: str) -> str:
    return "info" if "(info)" in check else "issue"


def record(conn, findings: Dict[str, List[str]], started: float) -> Dict[str, int]:
    """Upsert this run's findings; ones no longer reported resolve."""
    import time
    now = time.time()
    seen = 0
    for check, details in findings.items():
        for d in details:
            conn.execute(
                "INSERT INTO library_health_findings (check_name, detail, "
                "severity, first_seen, last_seen) VALUES (?,?,?,?,?) "
                "ON CONFLICT (check_name, detail) DO UPDATE SET last_seen = "
                "excluded.last_seen, resolved_at = NULL",
                (check, d, severity(check), now, now))
            seen += 1
    cur = conn.execute("UPDATE library_health_findings SET resolved_at = ? "
                       "WHERE resolved_at IS NULL AND last_seen < ?",
                       (now, started))
    conn.commit()
    return {"current": seen, "resolved": cur.rowcount}


def run(*, decode: bool = True) -> Dict[str, Any]:
    """The nightly pass: every audit check, then the incremental decode
    check; results land in library_health_findings."""
    import time
    started = time.time()
    info, F = audit()
    conn = _conn()
    try:
        out: Dict[str, Any] = {}
        if decode:
            # Whatever the decode pass does, the audit's findings and the
            # run row are still written.
            try:
                out["decode"] = decode_pass(conn)
            except Exception as e:  # noqa: BLE001
                out["decode"] = {"error": str(e)[:300]}
                info["decode check"] = f"stopped early: {e}"[:300]
        for k, v in decode_findings(conn).items():
            F.setdefault(k, []).extend(v)
        out.update(record(conn, F, started))
        counts = {k: len(v) for k, v in F.items()}
        conn.execute("INSERT INTO library_health_runs (started_at, "
                     "finished_at, info_json, counts_json) VALUES (?,?,?,?)",
                     (started, time.time(), json.dumps(info),
                      json.dumps(counts)))
        conn.commit()
        out["issues"] = sum(n for k, n in counts.items()
                            if severity(k) == "issue")
        return out
    finally:
        conn.close()


def summary() -> Dict[str, Any]:
    """Open findings grouped by check, plus the last run."""
    conn = _conn()
    try:
        groups: Dict[str, Dict[str, Any]] = {}
        for r in conn.execute(
                "SELECT * FROM library_health_findings WHERE resolved_at IS "
                "NULL ORDER BY check_name, detail"):
            g = groups.setdefault(r["check_name"], {
                "check": r["check_name"], "severity": r["severity"],
                "items": []})
            g["items"].append({"id": r["id"], "detail": r["detail"],
                               "first_seen": r["first_seen"],
                               "acked": bool(r["acked_at"]),
                               "acked_by": r["acked_by"]})
        last = conn.execute("SELECT * FROM library_health_runs ORDER BY id "
                            "DESC LIMIT 1").fetchone()
        return {"groups": sorted(groups.values(),
                                 key=lambda g: (g["severity"] != "issue",
                                                -len(g["items"]))),
                "last_run": dict(last) if last else None}
    finally:
        conn.close()


def ack(finding_id: int, user: str, undo: bool = False) -> None:
    import time
    conn = _conn()
    try:
        conn.execute("UPDATE library_health_findings SET acked_at = ?, "
                     "acked_by = ? WHERE id = ?",
                     (None if undo else time.time(), None if undo else user,
                      finding_id))
        conn.commit()
    finally:
        conn.close()
