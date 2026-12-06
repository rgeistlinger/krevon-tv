"""Write verified episode titles into title-less filenames.

2026-09-28: a future reset of Krevon should be able to bring the
media back in cleanly. A file named
"Show S03E16.mkv" depends on the database to know what it is; once its
content has been PROVEN to be a particular episode, the title belongs
in the name: "Show S03E16 - Grab That Dough.mkv". Then a fresh install,
the title-match audit, and any other tool all read the truth off disk.

Rules (same night):
  * Only rename once the file is DEFINITELY that episode — a content
    verdict of aligned, with at least DEFINITE_NAMES of the episode's
    distinctive names heard and a lead of DEFINITE_LEAD over any other
    episode. "Nothing contradicts it" is not enough.
  * The episode NUMBER in the name never changes (files are the
    numbering truth); only the title is appended.
  * No manual confirmation step: definite files are
    renamed automatically by the content-verify agent as their seasons
    are proven. Every rename is appended to RENAME_LOG (old → new) so
    any of them can be reversed.

Sidecars sharing the video's stem (subtitles, .nfo, poster images)
are renamed with it, and every per-file database record follows via
library_io.migrate_path_keyed_rows.
"""
from __future__ import annotations

import json
import logging
import os
import re
from typing import Any, Dict, List, Optional

_log = logging.getLogger("Krevon.episode_rename")

RENAME_LOG = "runtime/episode_renames.jsonl"

DEFINITE_NAMES = 3
DEFINITE_LEAD = 2


def _safe_title(title: str) -> str:
    t = (title or "").strip()
    t = t.replace(":", " -").replace("/", "-").replace("\\", "-")
    t = re.sub(r'[*?"<>|]', "", t)
    t = re.sub(r"\s+", " ", t).strip(" .")
    return t


def _sidecars(realpath: str) -> List[str]:
    """Files that travel with this video: subtitles, .nfo, chapters…
    Never another VIDEO with the same stem ("S01E05.mkv" beside
    "S01E05.avi" is a duplicate copy, not a sidecar — retiring one
    trashed both; review 2026-10-01) nor a conversion/partial of it."""
    from krevon.library_scanner import _VIDEO_EXTENSIONS
    d = os.path.dirname(realpath)
    stem = os.path.splitext(os.path.basename(realpath))[0]
    out = []
    try:
        for name in os.listdir(d):
            full = os.path.join(d, name)
            ext = os.path.splitext(name)[1].lower()
            if (full != realpath and name.startswith(stem + ".")
                    and ext not in _VIDEO_EXTENSIONS
                    and ext not in (".part", ".tmp", ".crdownload")
                    and ".converted." not in name
                    and os.path.isfile(full)):
                out.append(full)
    except OSError:
        pass
    return sorted(out)


def _definite(claimed_score: int, evidence: str) -> bool:
    try:
        ru = json.loads(evidence or "{}").get("runner_up") or []
    except ValueError:
        ru = []
    top = max([int(s) for _, s in ru] or [0])
    return (claimed_score >= DEFINITE_NAMES
            and claimed_score - top >= DEFINITE_LEAD)


def preview(show_tag: str) -> Dict[str, Any]:
    """Every title-less file in the show, with what would happen to it.
    status: 'ready' (definite, name computed, no collision) or the
    reason it isn't: 'unverified' (season not transcribed yet),
    'not_definite', 'mismatch', 'collision', 'no_title'."""
    from krevon.content_verify import _conn
    from krevon.episode_title_match import filename_title, normalize
    conn = _conn()
    rows = conn.execute(
        "SELECT le.realpath, le.season_number, le.episode_number, "
        "le.episode_title, cv.verdict, cv.claimed_score, cv.evidence, "
        "cv.stored_title FROM library_entries le "
        "LEFT JOIN content_verify cv ON cv.path = le.realpath "
        "WHERE le.derived_tag = ? AND le.category = 'shows' "
        "ORDER BY le.season_number, le.episode_number, le.realpath",
        (show_tag,)).fetchall()
    conn.close()
    out = []
    for r in rows:
        rp = r["realpath"]
        if filename_title(rp) is not None:
            continue
        item = {"realpath": rp, "file": os.path.basename(rp),
                "season": r["season_number"],
                "episode": r["episode_number"],
                "title": r["episode_title"], "to": None,
                "sidecars": [os.path.basename(s) for s in _sidecars(rp)]}
        fresh = (r["verdict"] is not None
                 and (r["stored_title"] or "") == (r["episode_title"] or ""))
        if not r["episode_title"]:
            item["status"] = "no_title"
        elif not fresh:
            item["status"] = "unverified"
        elif r["verdict"] == "mismatch":
            item["status"] = "mismatch"
        elif r["verdict"] != "aligned" or not _definite(
                int(r["claimed_score"] or 0), r["evidence"]):
            item["status"] = "not_definite"
        else:
            stem, ext = os.path.splitext(os.path.basename(rp))
            new_name = f"{stem} - {_safe_title(r['episode_title'])}{ext}"
            new_rp = os.path.join(os.path.dirname(rp), new_name)
            # The new name must read back as this title, or the
            # title-match audit would flag the file we just fixed.
            back = filename_title(new_rp)
            if not back or normalize(back) != normalize(r["episode_title"]):
                item["status"] = "not_definite"
            elif os.path.exists(new_rp):
                item["status"] = "collision"
            else:
                item["status"] = "ready"
                item["to"] = new_name
        out.append(item)
    counts: Dict[str, int] = {}
    for i in out:
        counts[i["status"]] = counts.get(i["status"], 0) + 1
    return {"derived_tag": show_tag, "rows": out, "summary": counts}


def _log_rename(old_rp: str, new_rp: str, sidecars: List[str],
                new_stem: str, old_stem: str) -> None:
    from datetime import datetime, timezone
    try:
        os.makedirs(os.path.dirname(RENAME_LOG) or ".", exist_ok=True)
        with open(RENAME_LOG, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "at": datetime.now(timezone.utc).isoformat(
                    timespec="seconds"),
                "old": old_rp, "new": new_rp,
                "sidecars": [[s, new_stem + s[len(old_stem):]]
                             for s in sidecars],
            }) + "\n")
    except OSError as e:
        _log.warning("episode_rename: log write failed: %s", e)


def _rename_one(conn, rp: str, item: Dict[str, Any],
                n: int) -> Optional[Dict[str, str]]:
    """Rename one video and its sidecars and move its records, journaled.
    None when the new name is taken by now (nothing is touched)."""
    import time as _time
    from krevon.episode_renumber import (_COMMITS_DDL, _drop_journal,
                                         _undo_renames, _write_journal)
    from krevon.library_io import migrate_path_keyed_rows, moved_relpath
    d = os.path.dirname(rp)
    new_rp = os.path.join(d, item["to"])
    old_stem = os.path.splitext(os.path.basename(rp))[0]
    new_stem = os.path.splitext(item["to"])[0]
    # Checked again at the move: preview() may be minutes old, and on
    # Linux and macOS a rename silently replaces a file already there.
    if os.path.lexists(new_rp):
        _log.info("episode_rename: %s skipped — %s exists now",
                  os.path.basename(rp), item["to"])
        return None
    sidecars = [name for name in item["sidecars"]
                if os.path.lexists(os.path.join(d, name))
                and not os.path.lexists(
                    os.path.join(d, new_stem + name[len(old_stem):]))]
    # The journal's form is the renumber's ([dir, [[orig, tmp, final]]]);
    # a single rename has no temporary name, so tmp is the final name.
    finals = [(os.path.basename(rp), item["to"])] + [
        (name, new_stem + name[len(old_stem):]) for name in sidecars]
    staged_plan = [[d, [[o, f, f] for o, f in finals]]]
    jid = f"rename-{os.getpid()}-{int(_time.time() * 1000)}-{n}"
    _write_journal(jid, staged_plan)
    try:
        for o, f in finals:
            os.rename(os.path.join(d, o), os.path.join(d, f))
        row = conn.execute(
            "SELECT path FROM library_entries WHERE realpath = ?",
            (rp,)).fetchone()
        old_rel = row[0] if row else None
        new_rel = moved_relpath(rp, new_rp, old_rel)
        cur = conn.cursor()
        cur.execute(
            "UPDATE library_entries SET realpath = ?, "
            "path = COALESCE(?, path), "
            "updated_at = CURRENT_TIMESTAMP, last_seen_at = "
            "CURRENT_TIMESTAMP WHERE realpath = ?",
            (new_rp, new_rel, rp))
        migrate_path_keyed_rows(cur, rp, new_rp, old_rel, new_rel)
        # Commits WITH the move: a restart reads it to know whether the
        # renames stand (committed) or go back (not).
        cur.execute(_COMMITS_DDL)
        cur.execute("INSERT INTO renumber_commits VALUES (?, "
                    "CURRENT_TIMESTAMP)", (jid,))
        conn.commit()
    except BaseException:
        try:
            conn.rollback()
        except Exception:  # noqa: BLE001
            pass
        stuck = _undo_renames(staged_plan)
        if stuck:
            _log.warning("episode_rename: %d file(s) could not be put back "
                         "(journal %s kept): %s", len(stuck), jid,
                         "; ".join(stuck))
        else:
            _drop_journal(jid)
        raise
    _drop_journal(jid)
    _log_rename(rp, new_rp, sidecars, new_stem, old_stem)
    return {"old_realpath": rp, "new_realpath": new_rp,
            "old_path": old_rel, "new_path": new_rel}


def apply_ready(show_tag: Optional[str] = None) -> Dict[str, int]:
    """Rename every definite file — one show, or every show that has
    any title-less file with a verdict."""
    from krevon.content_verify import _conn
    if show_tag:
        tags = [show_tag]
    else:
        conn = _conn()
        try:
            tags = [r[0] for r in conn.execute(
                "SELECT DISTINCT show_tag FROM content_verify "
                "WHERE verdict = 'aligned'")]
        finally:
            conn.close()
    out: Dict[str, int] = {}
    for tag in tags:
        ready = [i["realpath"] for i in preview(tag)["rows"]
                 if i["status"] == "ready"]
        if ready:
            res = apply(tag, ready)
            if res["renamed"]:
                out[tag] = res["renamed"]
    return out


def apply(show_tag: str, paths: List[str]) -> Dict[str, Any]:
    """Rename the given files (each must still be 'ready' in a fresh
    preview) plus their sidecars, and carry every per-file record.

    Crash-safe like a renumber (episode_renumber): a journal is written
    before the first file moves, the database change commits together
    with the journal's id, and any failure puts the files back — so a
    failed or interrupted database write never leaves files under names
    the library doesn't know (recover_interrupted settles a crash at the
    next start)."""
    from krevon.db_util import connect_db
    from krevon.library_io import LibraryIO
    ready = {i["realpath"]: i for i in preview(show_tag)["rows"]
             if i["status"] == "ready"}
    done: List[Dict[str, str]] = []
    skipped: List[str] = []
    conn = connect_db(LibraryIO().db_path)
    try:
        for n, rp in enumerate(paths):
            item = ready.get(rp)
            if not item:
                skipped.append(rp)
                continue
            try:
                moved = _rename_one(conn, rp, item, n)
            except Exception as e:  # noqa: BLE001
                _log.warning("episode_rename: %s not renamed: %s",
                             os.path.basename(rp), e)
                moved = None
            if moved is None:
                skipped.append(rp)
                continue
            done.append(moved)
            _log.info("episode_rename: %s -> %s", os.path.basename(rp),
                      item["to"])
    finally:
        conn.close()
    if done:
        try:
            from krevon.library_post_scan import (
                rebuild_plans_for_relinked_paths)
            rebuild_plans_for_relinked_paths(done)
        except Exception as e:  # noqa: BLE001
            _log.warning("episode_rename: plan rewrite failed: %s", e)
    return {"renamed": len(done), "skipped": skipped,
            "files": [os.path.basename(x["new_realpath"]) for x in done]}
