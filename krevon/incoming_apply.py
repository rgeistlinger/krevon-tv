"""Carrying out incoming-queue decisions (M-IN-2).

An item is filed in two steps, so the page answers instantly and a
file that's on air never blocks anything:

  decide()        the operator's (or the auto-file rule's) choice is
                  recorded: status → approved.
  file_pending()  approved items are carried out — add, replace or
                  skip — then ONE TV-shows scan + enrichment picks the
                  new files up and they join their show's sequences.
                  A replacement whose old copy is on air waits for the
                  next pass.

Every filed item keeps an undo record; undo() puts the files back where
they were and returns the item to the page (it never auto-files again).
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from typing import Any, Dict, List, Optional

from krevon import incoming, library_retire as lr

_log = logging.getLogger("Krevon.incoming_apply")

CHOICES = ("accept", "use_new", "keep_existing", "discard", "episode")


class DecisionError(ValueError):
    pass


def _item(conn, item_id: int) -> Dict[str, Any]:
    r = conn.execute("SELECT * FROM incoming_items WHERE id = ?",
                     (item_id,)).fetchone()
    if not r:
        raise DecisionError("no such item")
    return dict(r)


def _set(conn, item_id: int, **cols) -> None:
    cols["updated_at"] = time.time()
    conn.execute("UPDATE incoming_items SET "
                 + ", ".join(f"{k} = ?" for k in cols) + " WHERE id = ?",
                 (*cols.values(), item_id))


def plan_episode(conn, item: Dict[str, Any], season: int, episode: int,
                 last_episode: Optional[int] = None) -> Dict[str, Any]:
    """The operator picked the episode (or, for a file holding several,
    the first and last of a run in one season): where would it go?"""
    tag, sid = item.get("show_tag"), item.get("tmdb_show_id")
    if not tag or not sid:
        raise DecisionError("this file has no show yet")
    ctx = incoming._Context(conn, incoming.config())
    pool = ctx.pool(int(sid))
    last = episode if last_episode is None else int(last_episode)
    if last < episode or last - episode > 5:
        raise DecisionError("pick a later episode of the same season "
                            "(up to six in one file)")
    slots = [(season, e) for e in range(episode, last + 1)]
    by_slot = {(int(e["season"]), int(e["episode"])): e for e in pool}
    known = any(s["tag"] == tag for s in ctx.shows)
    rows = ctx.rows(tag) if known else []
    for slot in slots:
        taken = [r for r in rows if tuple(r["slot"]) == slot]
        if taken:
            raise DecisionError(
                f"S{slot[0]:02d}E{slot[1]:02d} is already in the library "
                f"({os.path.basename(taken[0]['realpath'])})")
    title = incoming.multi_title([by_slot.get(t) or {} for t in slots])
    show_title = next((s.get("title") for s in ctx.shows if s["tag"] == tag),
                      None) or tag.replace("_", " ")
    target = incoming.target_path(
        os.path.join(incoming._shows_root(), tag), rows, season, episode,
        title, os.path.splitext(item["realpath"])[1].lower(), show_title,
        last_episode=last if len(slots) > 1 else None)
    return {"action": "multi" if len(slots) > 1 else "add",
            "target_season": season, "target_episode": episode,
            "target_episodes_json": json.dumps([list(t) for t in slots]),
            "target_title": title, "target_realpath": target,
            "replaces_realpath": None}


def decide(item_id: int, choice: str, *, user: str,
           season: Optional[int] = None,
           episode: Optional[int] = None,
           last_episode: Optional[int] = None) -> Dict[str, Any]:
    """Record a decision. Returns the item's new state."""
    if choice not in CHOICES:
        raise DecisionError(f"unknown choice {choice!r}")
    conn = incoming._conn()
    try:
        it = _item(conn, item_id)
        if it["status"] not in ("proposed", "needs_review", "damaged"):
            raise DecisionError(f"item is {it['status']}")
        upd: Dict[str, Any] = {}
        if it["status"] == "damaged" and choice != "discard":
            raise DecisionError("damaged files can only be discarded")
        if choice == "accept":
            if it["action"] not in ("add", "replace", "skip", "multi"):
                raise DecisionError("nothing to accept — pick what to do")
        elif choice == "use_new":
            if not it["replaces_realpath"]:
                raise DecisionError("this file doesn't duplicate a library "
                                    "file")
            upd["action"] = "replace"
            upd["target_realpath"] = incoming._replacement_path(
                it["replaces_realpath"],
                os.path.splitext(it["realpath"])[1].lower())
        elif choice in ("keep_existing", "discard"):
            upd["action"] = "skip"
        elif choice == "episode":
            if season is None or episode is None:
                raise DecisionError("season and episode are required")
            upd.update(plan_episode(conn, it, int(season), int(episode),
                                    last_episode))
        if (upd.get("action") or it["action"]) in ("add", "multi"):
            tgt = upd.get("target_realpath") or it["target_realpath"]
            if not tgt:
                raise DecisionError("no destination worked out")
            if os.path.exists(tgt):
                raise DecisionError(f"{tgt} already exists")
        _set(conn, item_id, status="approved", decided_by=user,
             decided_at=time.time(), error=None, **upd)
        conn.commit()
        return _item(conn, item_id)
    finally:
        conn.close()


# ---------------------------------------------------------------------
# Carrying out
# ---------------------------------------------------------------------

def _file_one(conn, it: Dict[str, Any]) -> Dict[str, Any]:
    src = it["realpath"]
    if not os.path.isfile(src):
        raise FileNotFoundError(f"upload is gone: {src}")
    action = it["action"]
    if action == "skip":
        dest = lr.trash_path(src)
        moves = lr.move_with_sidecars(src, dest)
        return {"kind": "skip", "moves": moves}
    if action in ("add", "multi"):
        tgt = it["target_realpath"]
        new_show = not os.path.isdir(os.path.join(incoming._shows_root(),
                                                  it["show_tag"]))
        moves = lr.move_with_sidecars(src, tgt)
        if new_show and it.get("tmdb_show_id"):
            # The folder name came from TMDB; pin it so enrichment can't
            # wander to a same-named show.
            from krevon.catalog_api import CatalogAPI
            show_dir = os.path.join(incoming._shows_root(), it["show_tag"])
            sig = json.loads(it.get("signals_json") or "{}")
            CatalogAPI.put_path_tmdb_override(
                show_dir, int(it["tmdb_show_id"]),
                ((sig.get("show") or {}).get("new") or {}).get("title"))
        out = {"kind": "add", "moves": moves, "show_tag": it["show_tag"],
               "target": tgt, "new_show": new_show}
        part = (json.loads(it.get("signals_json") or "{}") or {}).get("part")
        if part:
            out["part"] = part
        if action == "multi":
            out["segments"] = json.loads(it["target_episodes_json"] or "[]")
            out["tmdb_show_id"] = it.get("tmdb_show_id")
        return out
    if action == "replace":
        return lr.replace(it["replaces_realpath"], src,
                          it["target_realpath"])
    raise DecisionError(f"can't file action {action!r} yet")


def _after_moves(added: List[Dict[str, Any]],
                 replaced: List[str]) -> Dict[str, Any]:
    """One scan + enrichment for everything filed, then sequences."""
    out: Dict[str, Any] = {}
    if not added and not replaced:
        return out
    from krevon.library_agent import LibraryRescanAgent
    from krevon.library_scanner import LibraryScanner
    summary = LibraryScanner().scan(categories=["shows"],
                                    progress_trigger="incoming")
    out["scan"] = {k: summary.get(k) for k in ("added", "updated",
                                               "orphans_deleted")}
    try:
        LibraryRescanAgent._enrich_tv_after_scan(summary)
    except Exception as e:  # noqa: BLE001
        _log.info("incoming: enrichment after filing failed: %s", e)
    out["enrich_rest"] = _enrich_unfinished(added)
    # A new show gets its slot duration from its episodes (an
    # operator's value is never touched).
    try:
        from krevon import show_duration
        tags = sorted({a["show_tag"] for a in added if a.get("show_tag")})
        if tags:
            out["durations"] = show_duration.fill_missing(tags)
    except Exception as e:  # noqa: BLE001
        _log.info("incoming: slot durations failed: %s", e)
    _chapters_for([a["target"] for a in added] + list(replaced))
    if added:
        conn = incoming._conn()
        try:
            n = 0
            for a in added:
                n += lr.add_to_sequences(conn, a["show_tag"], a["target"])
            conn.commit()
            out["sequences"] = n
        finally:
            conn.close()
        for a in added:
            if a.get("segments"):
                out.setdefault("segments", []).append(_apply_segments(a))
            if a.get("part"):
                out.setdefault("parts", []).append(_apply_part(a))
    return out


def _enrich_unfinished(added: List[Dict[str, Any]]) -> Dict[str, int]:
    """Every filed episode leaves with its TMDB data. Goosebumps
    (2026-10-01, 62 files of a new show): the post-scan pass enriched 25
    and the other 37 sat with no season, no title and no TMDB id, so the
    show page called the show unmatched and the 25 good rows "tagged for
    another show". Whatever the scan timing, the filed shows' own
    unenriched rows are enriched here, show by show."""
    tags = sorted({a["show_tag"] for a in added if a.get("show_tag")})
    if not tags:
        return {}
    from krevon.library_enrich import enrich_library
    from krevon.library_io import LibraryIO
    io = LibraryIO()
    out: Dict[str, int] = {}
    for tag in tags:
        try:
            if not io.list_unenriched_features(category="shows",
                                               derived_tag=tag):
                continue
            r = enrich_library(category="shows", derived_tag=tag,
                               trigger="incoming")
            out[tag] = int(r.get("enriched") or 0)
            _log.info("incoming: %s — enriched %d episode(s) the scan "
                      "pass left behind", tag, out[tag])
        except Exception as e:  # noqa: BLE001
            _log.info("incoming: enriching %s failed: %s", tag, e)
    return out


def _apply_part(a: Dict[str, Any]) -> Dict[str, Any]:
    """One part of a split TMDB episode: pin it to that episode and give
    it the "(Part N)" title + the episode's overview, kept by an .nfo."""
    from krevon import episode_nfo
    from krevon.episode_pins import pin
    p = a["part"]
    try:
        conn = incoming._conn()
        try:
            pin(a["target"], int(p["pin"][0]), int(p["pin"][1]),
                "incoming-part", conn=conn)
            conn.execute(
                "UPDATE library_entries SET episode_title = ?, "
                "episode_overview = COALESCE(?, episode_overview), "
                "episode_air_date = COALESCE(?, episode_air_date), "
                "metadata_source = 'manual' WHERE realpath = ?",
                (p["title"], p.get("overview"), p.get("air_date"),
                 a["target"]))
            conn.commit()
        finally:
            conn.close()
        return {"title": p["title"], "nfo": episode_nfo.sync(
            realpath=a["target"])}
    except Exception as e:  # noqa: BLE001
        _log.info("incoming: part metadata for %s failed: %s", a["target"], e)
        return {"error": str(e)}


def _apply_segments(a: Dict[str, Any]) -> Dict[str, Any]:
    """A multi-episode file: record which TMDB episodes it holds, then
    title/overview/pin/.nfo follow from that (episode_segments)."""
    from krevon import episode_segments as es
    from krevon.episode_title_match import fetch_episode_pool
    try:
        conn = es._conn()
        try:
            es.set_segments(conn, a["target"],
                            [tuple(t) for t in a["segments"]])
            conn.commit()
        finally:
            conn.close()
        pool = fetch_episode_pool(int(a["tmdb_show_id"]))
        return es.apply(a["target"], pool, a.get("tmdb_show_id"))
    except Exception as e:  # noqa: BLE001
        _log.info("incoming: segments for %s failed: %s", a["target"], e)
        return {"error": str(e)}


def _chapters_for(paths: List[str]) -> None:
    """Break points for exactly the files just filed, in the background.
    A library-wide pass missed them two ways (2026-10-01, Highlander
    S05E09's replacement): it only looks at rows ADDED since the scan —
    a replacement keeps its row — and it doesn't start at all while
    another pass is running (one was busy with Beyond Belief)."""
    if not paths:
        return

    def _go():
        from krevon import chapter_worker
        for p in paths:
            try:
                chapter_worker.derive_one(p)
            except Exception as e:  # noqa: BLE001
                _log.info("incoming: chapters for %s failed: %s", p, e)

    threading.Thread(target=_go, name="incoming-chapters",
                     daemon=True).start()


def file_pending(limit: int = 200, recheck: bool = True) -> Dict[str, Any]:
    """Carry out approved items. Safe to run from the agent and the API
    at once: each item is claimed before it's touched."""
    conn = incoming._conn()
    counts: Dict[str, int] = {}
    added: List[Dict[str, Any]] = []
    replaced: List[str] = []
    try:
        tried: set = set()

        def _next_ids():
            # Re-read each round: decisions made while this pass runs
            # are picked up by it.
            return [r[0] for r in conn.execute(
                "SELECT id FROM incoming_items WHERE status = 'approved' "
                "ORDER BY relpath LIMIT ?", (limit,)) if r[0] not in tried]

        while True:
            ids = _next_ids()
            if not ids:
                break
            for item_id in ids:
                tried.add(item_id)
                _file_claimed(conn, item_id, counts, added, replaced)
    finally:
        conn.close()
    if added or replaced:
        counts["after"] = _after_moves(added, replaced)
    new_shows = {a["show_tag"] for a in added if a.get("new_show")}
    if new_shows and recheck:
        counts["rechecked"] = _recheck_new_show_siblings(new_shows)
    return counts


def _recheck_new_show_siblings(tags) -> Dict[str, Any]:
    """The operator confirmed a new show by filing its first episode;
    the show is in the library now, so the rest of its uploads are
    identified again — the ones whose signals agree file themselves
    (docs/Krevon-Library-Import-Kickoff.md: "confirm the new show once")."""
    conn = incoming._conn()
    try:
        n = 0
        for tag in tags:
            cur = conn.execute(
                "UPDATE incoming_items SET status = 'new', updated_at = ? "
                "WHERE show_tag = ? AND status IN ('needs_review', "
                "'proposed') AND (decided_by IS NULL OR decided_by = 'auto')",
                (time.time(), tag))
            n += cur.rowcount
        conn.commit()
    finally:
        conn.close()
    if not n:
        return {"reset": 0}
    _log.info("incoming: %s confirmed — re-checking %d more upload(s)",
              ", ".join(sorted(tags)), n)
    res = incoming.run_once(recheck=False)
    return {"reset": n, "run": res}


def _file_claimed(conn, item_id: int, counts: Dict[str, int],
                  added: List[Dict[str, Any]], replaced: List[str]) -> None:
    cur = conn.execute("UPDATE incoming_items SET status = 'filing' "
                       "WHERE id = ? AND status = 'approved'", (item_id,))
    conn.commit()
    if cur.rowcount != 1:
        return
    it = _item(conn, item_id)
    try:
        undo = _file_one(conn, it)
    except lr.Airing as e:
        _set(conn, item_id, status="approved", error=f"waiting: {e}")
        counts["waiting"] = counts.get("waiting", 0) + 1
        conn.commit()
        return
    except Exception as e:  # noqa: BLE001
        _log.info("incoming: filing %s failed: %s", it["relpath"], e)
        _set(conn, item_id, status="needs_review",
             error=f"filing failed: {e}")
        counts["failed"] = counts.get("failed", 0) + 1
        conn.commit()
        return
    status = "skipped" if undo["kind"] == "skip" else "filed"
    _set(conn, item_id, status=status, filed_at=time.time(),
         undo_json=json.dumps(undo), error=None)
    conn.commit()
    counts[status] = counts.get(status, 0) + 1
    if undo["kind"] == "add":
        added.append(undo)
    elif undo["kind"] == "replace":
        replaced.append(undo["final"])
    _log.info("incoming: %s %s → %s", status, it["relpath"],
              it.get("target_realpath") if status == "filed" else "trash")


# ---------------------------------------------------------------------
# Undo
# ---------------------------------------------------------------------

def undo(item_id: int, *, user: str) -> Dict[str, Any]:
    """Put a filed/skipped item's files back and return it to the page."""
    conn = incoming._conn()
    try:
        it = _item(conn, item_id)
        if it["status"] not in ("filed", "skipped"):
            raise DecisionError(f"item is {it['status']}")
        u = json.loads(it["undo_json"] or "{}")
        cur = conn.execute("UPDATE incoming_items SET status = 'undoing' "
                           "WHERE id = ? AND status = ?",
                           (item_id, it["status"]))
        conn.commit()
        if cur.rowcount != 1:
            raise DecisionError("someone else is changing this item")
    finally:
        conn.close()
    try:
        kind = u.get("kind")
        rescan = False
        if kind == "skip":
            problems = lr.undo_moves([tuple(m) for m in u["moves"]])
            if problems:
                raise RuntimeError("; ".join(problems))
        elif kind == "add":
            res = lr.retire(u["target"], dest=it["realpath"],
                            reason="incoming filing undone")
            u["retire"] = res
            if u.get("new_show"):
                _forget_new_show(it["show_tag"])
        elif kind == "replace":
            lr.undo_replace(u)
            rescan = True
        else:
            raise DecisionError("nothing to undo")
    except Exception as e:
        conn = incoming._conn()
        try:
            _set(conn, item_id, status=it["status"],
                 error=f"undo failed: {e}")
            conn.commit()
        finally:
            conn.close()
        raise
    conn = incoming._conn()
    try:
        _set(conn, item_id, status="needs_review", decided_by=f"undone by {user}",
             decided_at=time.time(), filed_at=None, undo_json=None,
             summary=(it.get("summary") or "") + f"\nfiling undone by {user}",
             error=None)
        conn.commit()
    finally:
        conn.close()
    if rescan:
        from krevon.library_scanner import LibraryScanner
        LibraryScanner().scan(categories=["shows"],
                              progress_trigger="incoming")
    return {"undone": kind}


def _forget_new_show(show_tag: str) -> None:
    """Undoing a brand-new show's only filing: its (now empty) folders
    and the TMDB pin made for it go too."""
    show_dir = os.path.join(incoming._shows_root(), show_tag)
    for dirpath, _dirs, _files in os.walk(show_dir, topdown=False):
        try:
            os.rmdir(dirpath)       # only succeeds when empty
        except OSError:
            pass
    if not os.path.isdir(show_dir):
        from krevon.catalog_api import CatalogAPI
        CatalogAPI.delete_path_tmdb_override(show_dir)


def auto_approve(cfg: Optional[Dict[str, Any]] = None) -> int:
    """The auto-file rule: every `proposed` item (signals agree, fills a
    gap) is approved without asking."""
    cfg = cfg or incoming.config()
    if not cfg.get("auto_file"):
        return 0
    conn = incoming._conn()
    try:
        cur = conn.execute(
            "UPDATE incoming_items SET status = 'approved', decided_by = "
            "'auto', decided_at = ?, updated_at = ? WHERE status = "
            "'proposed' AND action = 'add'", (time.time(), time.time()))
        conn.commit()
        return cur.rowcount
    finally:
        conn.close()


def episode_choices(item_id: int) -> Dict[str, Any]:
    """The show's TMDB episodes for the page's episode picker, each
    marked with whether the library already has it."""
    conn = incoming._conn()
    try:
        it = _item(conn, item_id)
        if not it.get("tmdb_show_id"):
            raise DecisionError("this file has no show yet")
        ctx = incoming._Context(conn, incoming.config())
        pool = ctx.pool(int(it["tmdb_show_id"]))
        known = any(s["tag"] == it["show_tag"] for s in ctx.shows)
        have = {tuple(r["slot"]) for r in ctx.rows(it["show_tag"])} \
            if known else set()
        eps = [{"season": int(e["season"]), "episode": int(e["episode"]),
                "name": e.get("name") or "",
                "in_library": (int(e["season"]), int(e["episode"])) in have}
               for e in pool]
        eps.sort(key=lambda e: (e["season"] == 0, e["season"], e["episode"]))
        return {"show_tag": it["show_tag"], "episodes": eps}
    finally:
        conn.close()
