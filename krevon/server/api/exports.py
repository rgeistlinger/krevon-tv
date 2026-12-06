"""Exports — downloadable artifacts generated from master state.

First inhabitant: the printable guide M1-M3 — `GET /export/tvguide`. See
`krevon/exports/tvguide.py` for the data pipeline and
`docs/Krevon-Print-Guide-Kickoff.md` for the v1 design spec.

Endpoints under /export:
  * GET /export/tvguide        — render the guide (html / json / pdf)
  * GET /export/tvguide/list   — inventory of cached PDFs
  * GET /export/tvguide/file/{filename} — download a cached PDF
  * DELETE /export/tvguide/file/{filename} — drop a cached PDF
"""
from __future__ import annotations

import datetime
import logging
import os
import threading
import time
import uuid
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import FileResponse, HTMLResponse, Response

from krevon.auth import require_capability
from krevon.exports import tvguide as _tvguide
from krevon.server.api.role_guard import require_master

_log = logging.getLogger("Krevon.server.api.exports")


# ---------------------------------------------------------------------------
# Async PDF render task registry. In-memory (single-process master);
# tasks expire after 1h. Mirrors the override-regen async pattern at
# `krevon/regen_progress.py` but trimmed because PDF renders aren't
# resumable — just need a way to surface "still running / done /
# error" to the admin page polling.
# ---------------------------------------------------------------------------

_pdf_tasks: Dict[str, Dict[str, Any]] = {}
_pdf_tasks_lock = threading.Lock()
_PDF_TASK_TTL_S = 3600


_PDF_ABANDONED_TTL_S = 1800  # 30 min — a printable Guide render shouldn't take longer


def _evict_old_pdf_tasks() -> None:
    """Drop completed and abandoned tasks.

    `done`/`error` tasks evict after `_PDF_TASK_TTL_S` from
    `finished_at_ts`. `running` tasks that haven't finished after
    `_PDF_ABANDONED_TTL_S` from `started_at_ts` are marked as
    `error` with "abandoned" — without this, a worker that died
    silently (OOM, SIGKILL, container restart mid-render) leaves
    its task entry stuck at `running` forever, blocking the
    in-flight-dedup helper from spawning a fresh render.
    (Code review 2026-05-13 P2 #39.)
    """
    now = time.time()
    done_cutoff = now - _PDF_TASK_TTL_S
    abandoned_cutoff = now - _PDF_ABANDONED_TTL_S
    with _pdf_tasks_lock:
        for tid, t in list(_pdf_tasks.items()):
            status = t.get("status")
            if status in ("done", "error"):
                if t.get("finished_at_ts", 0) < done_cutoff:
                    del _pdf_tasks[tid]
            elif status == "running":
                if t.get("started_at_ts", 0) < abandoned_cutoff:
                    t["status"] = "error"
                    t["error"] = "abandoned (worker died without finish)"
                    t["finished_at"] = datetime.datetime.now().isoformat(timespec="seconds")
                    t["finished_at_ts"] = now


def _pdf_task_start(params: Dict[str, Any]) -> str:
    _evict_old_pdf_tasks()
    task_id = uuid.uuid4().hex
    with _pdf_tasks_lock:
        _pdf_tasks[task_id] = {
            "task_id":       task_id,
            "status":        "running",
            "stage":         "preparing",
            "started_at":    datetime.datetime.now().isoformat(timespec="seconds"),
            "started_at_ts": time.time(),
            "params":        params,
            "filename":      None,
            "size_bytes":    0,
            "error":         None,
            "finished_at":   None,
            "finished_at_ts": 0,
        }
    return task_id


def _pdf_task_find_running_with_params(params: Dict[str, Any]) -> Optional[str]:
    """Return the task_id of an in-flight render with the same params,
    or None. Two operators double-clicking the same Generate button
    (or hitting it from two tabs) used to spawn two threads both
    rendering and both writing to the same cached_pdf_path — wasted
    CPU plus the loser's _pdf_task_finish reported a size for bytes
    that may have been overwritten. (Code review 2026-05-13 P1 #34.)

    Match key is the full params dict equality. Could narrow to the
    cache-key fields (start, days, mode, edition, volume, issue)
    but `params` is already exactly those + a few labels, so dict
    equality is fine.
    """
    with _pdf_tasks_lock:
        for tid, t in _pdf_tasks.items():
            if t.get("status") == "running" and t.get("params") == params:
                return tid
    return None


def _pdf_task_stage(task_id: str, stage: str) -> None:
    """Bump the stage label so the admin page's progress display
    can show 'Rendering HTML…' / 'WeasyPrint layout…' / 'Imposing
    booklet…' / 'Writing PDF…' instead of just 'running'."""
    with _pdf_tasks_lock:
        t = _pdf_tasks.get(task_id)
        if t is not None:
            t["stage"] = stage


def _pdf_task_finish(task_id: str, *, filename: Optional[str] = None,
                     size_bytes: int = 0, error: Optional[str] = None) -> None:
    with _pdf_tasks_lock:
        t = _pdf_tasks.get(task_id)
        if not t:
            return
        t["status"] = "error" if error else "done"
        t["filename"] = filename
        t["size_bytes"] = size_bytes
        t["error"] = error
        t["finished_at"] = datetime.datetime.now().isoformat(timespec="seconds")
        t["finished_at_ts"] = time.time()


def _pdf_task_get(task_id: str) -> Optional[Dict[str, Any]]:
    with _pdf_tasks_lock:
        t = _pdf_tasks.get(task_id)
        return dict(t) if t else None

# All export routes go under /export. Mirrors /library, /system,
# /programming etc. — admin-portal-aware. ROUTER-LEVEL capability
# gate via `require_capability("system.exports")` means a logged-in
# admin/member with the `system.exports` cap can hit these
# endpoints; anyone else (anonymous or insufficient caps) gets 403.
#
# Pre-2026-05-13 only `require_master()` was called per-handler,
# which is NOT a real auth gate — it only refuses player-role boxes,
# never checks a session or admin role. The DELETE endpoint was the
# most exposed: unauthenticated, destructive. Fixed by adding the
# capability dep + keeping require_master() in handlers as
# defense-in-depth. (Code review 2026-05-13 P1 #33.)
router = APIRouter(
    prefix="/export",
    tags=["exports"],
    dependencies=[Depends(require_capability("system.exports"))],
)


def _parse_start_date(raw: str | None) -> datetime.date:
    if not raw:
        return datetime.date.today()
    try:
        return datetime.date.fromisoformat(raw)
    except ValueError as e:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid 'start' date {raw!r}: {e}. Use YYYY-MM-DD.",
        )


def _parse_days(raw: str | None) -> int:
    if not raw:
        return 7
    try:
        n = int(raw)
    except ValueError:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid 'days' {raw!r} — must be an integer.",
        )
    if n < 1 or n > 31:
        raise HTTPException(
            status_code=400,
            detail="'days' must be between 1 and 31.",
        )
    return n


def _safe_filename(raw: str) -> str:
    """Path-traversal guard for the by-filename download/delete
    endpoints. Restrict to the known PDF naming pattern."""
    if "/" in raw or "\\" in raw or ".." in raw:
        raise HTTPException(status_code=400, detail="Bad filename.")
    if not raw.endswith(".pdf"):
        raise HTTPException(status_code=400, detail="Only .pdf files.")
    return raw


@router.get("/tvguide")
def export_tvguide(request: Request):
    """Printable guide — HTML preview / JSON shape / PDF download.

    Query params:
      * `start`   (YYYY-MM-DD, optional — defaults to today)
      * `days`    (1-31, optional — defaults to 7)
      * `mode`    (`single` | `booklet`, optional — defaults to single)
      * `edition` (string, optional — defaults to "Krevon Edition")
      * `format`  (`html` | `json` | `pdf`, optional — defaults to html)

    PDFs are written to ``runtime/exports/`` keyed by params so a
    re-fire of the same query overwrites instead of accumulating.
    Inventory + per-file download/delete live at /export/tvguide/list
    + /export/tvguide/file/{filename}.
    """
    require_master()
    qp = request.query_params
    start = _parse_start_date(qp.get("start"))
    days = _parse_days(qp.get("days"))
    fmt = (qp.get("format") or "html").lower()
    edition = (qp.get("edition") or _tvguide.DEFAULT_EDITION_NAME).strip() \
        or _tvguide.DEFAULT_EDITION_NAME
    volume = (qp.get("volume") or "").strip() or None
    issue  = (qp.get("issue")  or "").strip() or None
    mode = (qp.get("mode") or _tvguide.RENDER_MODE_SINGLE).lower()
    if mode not in _tvguide.VALID_RENDER_MODES:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Unsupported mode {mode!r}. "
                f"Use one of {sorted(_tvguide.VALID_RENDER_MODES)}."
            ),
        )

    # Schedule join + render run blocking. The function is `def`
    # (sync), not `async def` — FastAPI auto-dispatches sync handlers
    # to its threadpool. The earlier asyncio.to_thread variant
    # interacted poorly with weasyprint's signal-using internals
    # (PDFs that rendered in 9s standalone would hang 60+s under
    # asyncio.to_thread). Sync def threadpool dispatch sidesteps it.
    schedule = _tvguide.pull_schedule(start, days)

    if fmt == "json":
        return schedule.to_dict()
    if fmt == "html":
        # When the operator hit Re-render preview (force=true), kill
        # any cached PDF for these params so the next Generate PDF
        # actually re-renders instead of serving the stale file.
        force = (qp.get("force") or "").lower() in ("1", "true", "yes")
        if force:
            stale = _tvguide.cached_pdf_path(
                start, days, mode, edition, volume=volume, issue=issue,
            )
            try:
                os.remove(stale)
                _log.info("re-render preview invalidated PDF cache: %s", stale)
            except FileNotFoundError:
                pass
            except OSError as e:
                _log.warning("PDF cache invalidate failed for %s: %s", stale, e)
        html_doc = _tvguide.render_listings_html(
            schedule, edition, mode, volume=volume, issue=issue,
        )
        return HTMLResponse(html_doc)
    if fmt == "pdf":
        force = (qp.get("force") or "").lower() in ("1", "true", "yes")
        async_mode = (qp.get("async") or "").lower() in ("1", "true", "yes")
        os.makedirs(_tvguide.PDF_EXPORT_DIR, exist_ok=True)
        cached = _tvguide.cached_pdf_path(
            start, days, mode, edition, volume=volume, issue=issue,
        )

        # Async mode: kick a background thread that renders + writes
        # to the per-params cache path, return a task_id immediately.
        # Admin page polls /export/tvguide/status/<task_id> until
        # status=done, then downloads via /export/tvguide/file/<filename>.
        # Without this path a 7-day booklet on a busy prod can take
        # 3-10 minutes and any client timeout aborts the visible
        # progress.
        if async_mode:
            params_key = {
                "start": start.isoformat(), "days": days, "mode": mode,
                "edition": edition, "volume": volume, "issue": issue,
            }
            # Cache short-circuit even in async mode — if a fresh
            # render is on disk, return done immediately.
            if not force and _tvguide.cached_pdf_fresh(cached):
                tid = _pdf_task_start(params_key)
                _pdf_task_finish(tid, filename=os.path.basename(cached),
                                 size_bytes=os.path.getsize(cached))
                return {"task_id": tid, "status": "done",
                        "filename": os.path.basename(cached),
                        "size_bytes": os.path.getsize(cached),
                        "status_url": f"/export/tvguide/status/{tid}"}
            # In-flight de-dup: if another worker is already rendering
            # the same params, return its task_id with `deduped=true`
            # rather than spawning a second worker that would race
            # to write the same cached_path. (P1 #34.)
            existing_tid = _pdf_task_find_running_with_params(params_key)
            if existing_tid:
                return {
                    "task_id": existing_tid,
                    "status": "running",
                    "deduped": True,
                    "status_url": f"/export/tvguide/status/{existing_tid}",
                }
            task_id = _pdf_task_start(params_key)

            def _worker(tid: str, cached_path: str):
                # Split the render into named stages so the admin
                # page progress display can show what's happening.
                # WeasyPrint has no internal progress callback so we
                # can only report coarse phase transitions, but
                # those are still more informative than a bare
                # 'running' tag during a multi-minute render.
                try:
                    _pdf_task_stage(tid, "preparing")
                    sched = _tvguide.pull_schedule(start, days)

                    # Render the HTML first so we can move into the
                    # WeasyPrint stage with the doc text already
                    # materialized — gives the operator a clearer
                    # signal that the slow part is WeasyPrint itself.
                    _pdf_task_stage(tid, "rendering")
                    html_doc = _tvguide.render_listings_html(
                        sched, edition_name=edition, mode=mode,
                        volume=volume, issue=issue,
                    )

                    _pdf_task_stage(tid, "weasyprint")
                    from krevon import pango_libs
                    pango_libs.prepare()
                    from weasyprint import HTML  # type: ignore
                    digest_pdf = HTML(
                        string=html_doc, base_url=_tvguide.LOCAL_BASE,
                        url_fetcher=_tvguide._make_cached_url_fetcher(),
                    ).write_pdf()

                    if mode == _tvguide.RENDER_MODE_BOOKLET:
                        _pdf_task_stage(tid, "imposing")
                        try:
                            pdf_bytes = _tvguide._impose_booklet_pdf(digest_pdf)
                        except Exception as ie:
                            _log.warning("booklet imposition failed: %s", ie)
                            pdf_bytes = digest_pdf
                    else:
                        pdf_bytes = digest_pdf

                    _pdf_task_stage(tid, "writing")
                    tmp = cached_path + ".tmp"
                    with open(tmp, "wb") as fp:
                        fp.write(pdf_bytes)
                    os.replace(tmp, cached_path)
                    _pdf_task_finish(
                        tid, filename=os.path.basename(cached_path),
                        size_bytes=len(pdf_bytes),
                    )
                except Exception as e:
                    _log.exception("async PDF render failed: %s", e)
                    _pdf_task_finish(tid, error=repr(e))

            threading.Thread(
                target=_worker, args=(task_id, cached),
                name=f"krevon-tvguide-pdf-{task_id[:8]}", daemon=True,
            ).start()
            return {"task_id": task_id, "status": "running",
                    "status_url": f"/export/tvguide/status/{task_id}"}

        # Short-circuit: if the same params already produced a PDF,
        # return it. WeasyPrint font-subsetting is expensive (10-60s
        # per render even warm on modest hardware), and re-running
        # the same export shouldn't ever require re-rendering. Pass
        # ?force=true to bypass the cache and re-render.
        if not force and _tvguide.cached_pdf_fresh(cached):
            try:
                with open(cached, "rb") as fp:
                    pdf_bytes = fp.read()
                return Response(
                    content=pdf_bytes,
                    media_type="application/pdf",
                    headers={
                        "Content-Disposition": (
                            f'attachment; filename="{os.path.basename(cached)}"'
                        ),
                        "X-Krevon-Cache": "hit",
                    },
                )
            except OSError as e:
                _log.warning("PDF cache read of %s failed, re-rendering: %s",
                             cached, e)

        try:
            pdf_bytes = _tvguide.render_listings_pdf(
                schedule, edition, mode, volume=volume, issue=issue,
            )
        except RuntimeError as e:
            # weasyprint import failed — surface a usable error
            # instead of letting it crash inside the worker.
            _log.warning("PDF render failed: %s", e)
            raise HTTPException(status_code=500, detail=str(e))
        try:
            tmp = cached + ".tmp"
            with open(tmp, "wb") as fp:
                fp.write(pdf_bytes)
            os.replace(tmp, cached)
        except OSError as e:
            _log.warning("PDF cache write to %s failed: %s", cached, e)
        return Response(
            content=pdf_bytes,
            media_type="application/pdf",
            headers={
                "Content-Disposition": (
                    f'attachment; filename="{os.path.basename(cached)}"'
                ),
                "X-Krevon-Cache": "miss",
            },
        )
    raise HTTPException(
        status_code=400,
        detail=f"Unsupported format {fmt!r}. Use 'html', 'json', or 'pdf'.",
    )


@router.get("/tvguide/status/{task_id}")
def export_tvguide_status(task_id: str):
    """Async PDF render status. Returns the task snapshot or 404
    if the task_id isn't known (already evicted or never created)."""
    require_master()
    t = _pdf_task_get(task_id)
    if t is None:
        raise HTTPException(status_code=404, detail="Unknown task_id.")
    return t


@router.get("/tvguide/list")
def export_tvguide_list():
    """Inventory of cached PDFs for the admin page history list."""
    require_master()
    return {"files": _tvguide.list_cached_pdfs()}


@router.get("/tvguide/file/{filename}")
def export_tvguide_file(filename: str):
    """Re-download a previously generated PDF without re-rendering."""
    require_master()
    safe = _safe_filename(filename)
    path = os.path.join(_tvguide.PDF_EXPORT_DIR, safe)
    if not os.path.isfile(path):
        raise HTTPException(status_code=404, detail="File not found.")
    return FileResponse(
        path,
        media_type="application/pdf",
        filename=safe,
    )


@router.delete("/tvguide/file/{filename}", status_code=status.HTTP_200_OK)
def export_tvguide_delete(filename: str):
    """Drop a cached PDF (operator cleanup from the admin page)."""
    require_master()
    safe = _safe_filename(filename)
    path = os.path.join(_tvguide.PDF_EXPORT_DIR, safe)
    if not os.path.isfile(path):
        raise HTTPException(status_code=404, detail="File not found.")
    try:
        os.remove(path)
    except OSError as e:
        raise HTTPException(status_code=500, detail=f"Delete failed: {e}")
    return {"deleted": safe}
