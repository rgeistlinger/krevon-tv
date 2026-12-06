"""Commercial Vault — admin API.

Endpoints (all admin-gated via the system.features capability, same as
the transcode/Convert tool):

  GET  /admin/commercials/buckets        decade bucket-health counts
  POST /admin/commercials/ingest         enqueue a sourcing job
  GET  /admin/commercials/ingest/jobs    recent ingest jobs (poll for progress)
  POST /admin/commercials/backfill       re-tag the library from filenames

The ingest worker (krevon.commercial_ingest) runs the queued jobs in a
background thread and lands era-tagged commercials in the commercials
library root.
"""

from __future__ import annotations

import logging
import threading
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel

from krevon.auth import require_capability
from krevon.commercial_io import CommercialIO, VALID_SOURCE_TYPES
from krevon import commercial_ingest

router = APIRouter()
_log = logging.getLogger("Krevon.commercials_api")


def _require_terminal(job_id: int) -> None:
    """Reject staging/job mutations while the worker is still on the job —
    commit/discard/delete on a queued/running split job would race the
    worker (ghost lands, re-created staging). 409 until it's terminal."""
    job = CommercialIO().get_job(job_id)
    if job and job.get("state") in ("queued", "running"):
        raise HTTPException(
            status_code=409,
            detail=f"job {job_id} is still {job['state']}; wait for it to finish")


class IngestBody(BaseModel):
    source_type: str            # 'archive' | 'youtube' | 'split'
    source_ref: str             # archive.org identifier / youtube URL / local comp path
    decade_hint: Optional[int] = None   # explicit decade for the whole batch
    requested_by: Optional[str] = None


@router.get(
    "/admin/commercials/buckets",
    dependencies=[Depends(require_capability("system.features"))],
)
def buckets() -> Dict[str, Any]:
    """Bucket-health: commercials per decade (+ any-era) AND per occasion
    (seasonal pools), plus the supported-occasion list for the UI dropdown."""
    from krevon.commercial_era import OCCASIONS
    cio = CommercialIO()
    counts = cio.decade_counts()           # year-round only
    occ = cio.occasion_counts()            # seasonal
    occ_by_decade = cio.occasion_decade_counts()   # seasonal, split by decade
    total = sum(counts.values()) + sum(occ.values())   # = Browse total
    return {"ok": True, "buckets": counts, "total": total,
            "occasions": occ, "occasions_by_decade": occ_by_decade,
            "occasions_available": list(OCCASIONS)}


@router.post(
    "/admin/commercials/ingest",
    dependencies=[Depends(require_capability("system.features"))],
)
def enqueue_ingest(body: IngestBody) -> Dict[str, Any]:
    """Queue a sourcing job. The background worker picks it up within a
    couple seconds."""
    if body.source_type not in VALID_SOURCE_TYPES:
        raise HTTPException(
            status_code=400,
            detail=f"source_type must be one of: {VALID_SOURCE_TYPES}")
    if not (body.source_ref or "").strip():
        raise HTTPException(status_code=400, detail="source_ref is required")
    dh = body.decade_hint
    if dh is not None and not (1930 <= int(dh) <= 2029):
        raise HTTPException(status_code=400, detail="decade_hint out of range")
    cio = CommercialIO()
    job_id = cio.enqueue_ingest(
        body.source_type, body.source_ref.strip(),
        decade_hint=dh, requested_by=body.requested_by)
    _log.info("ingest job %s enqueued: %s %s (decade_hint=%s)",
              job_id, body.source_type, body.source_ref, dh)
    return {"ok": True, "job_id": job_id}


@router.get(
    "/admin/commercials/archive-search",
    dependencies=[Depends(require_capability("system.features"))],
)
def archive_search(q: str = "", rows: int = 40) -> Dict[str, Any]:
    """Search archive.org for commercial POOLS (multi-file items + long
    recordings), ranked by yield — the portal's source-discovery panel. Each
    result is queueable as an 'archive' ingest job by its identifier. Single
    short ads are dropped (low yield)."""
    try:
        results = commercial_ingest.search_archive(
            q or "", rows=min(max(int(rows), 10), 60))
    except Exception as e:   # network / archive.org API hiccup → 502, not 500
        # Full detail stays in the server log; clients get a generic
        # message (don't echo internal exception text).
        _log.warning("archive.org search failed (q=%r): %s", q, e)
        raise HTTPException(
            status_code=502,
            detail="archive.org search failed — try again shortly")
    return {"ok": True, "results": results, "query": q}


@router.get(
    "/admin/commercials/ingest/jobs",
    dependencies=[Depends(require_capability("system.features"))],
)
def list_ingest_jobs(limit: int = 50) -> Dict[str, Any]:
    cio = CommercialIO()
    jobs = cio.list_jobs(limit=max(1, min(int(limit), 200)))
    # Live staged-clip count so the UI only offers Review when there's
    # actually something staged (found_count is stale after commit/discard).
    for j in jobs:
        j["staged"] = commercial_ingest.staged_count(j["id"])
    return {"ok": True, "jobs": jobs}


@router.delete(
    "/admin/commercials/ingest/jobs/{job_id}",
    dependencies=[Depends(require_capability("system.features"))],
)
def delete_ingest_job(job_id: int) -> Dict[str, Any]:
    """Remove a job from the list (and any leftover staging it owns)."""
    _require_terminal(job_id)
    commercial_ingest.discard_staged(job_id)
    CommercialIO().delete_job(job_id)
    return {"ok": True}


@router.post(
    "/admin/commercials/backfill",
    dependencies=[Depends(require_capability("system.features"))],
)
def backfill() -> Dict[str, Any]:
    """Re-tag every commercial from its filename (preserves manual
    overrides). Handy after a bulk import or a manual file drop."""
    cio = CommercialIO()
    summary = cio.backfill_from_library()
    return {"ok": True, "summary": summary}


# --- Preview-before-land: split jobs stage clips for review --------------

class CommitBody(BaseModel):
    job_id: int
    names: list           # staged clip filenames to LAND
    decade: Optional[int] = None   # override the inherited decade
    retire_source: bool = False    # soft-retire the split source comp
    discard_rest: bool = False     # also drop the clips NOT selected


@router.get(
    "/admin/commercials/staging/{job_id}",
    dependencies=[Depends(require_capability("system.features"))],
)
def staging_list(job_id: int) -> Dict[str, Any]:
    """Staged clips awaiting review for a split job."""
    return {"ok": True, **commercial_ingest.list_staged(job_id)}


@router.get(
    "/admin/commercials/staging/{job_id}/{name}",
    dependencies=[Depends(require_capability("system.features"))],
)
def staging_clip(job_id: int, name: str):
    """Serve one staged clip for in-browser preview playback."""
    p = commercial_ingest.staged_clip_path(job_id, name)
    if not p:
        raise HTTPException(status_code=404, detail="staged clip not found")
    return FileResponse(p, media_type="video/mp4")


@router.post(
    "/admin/commercials/commit",
    dependencies=[Depends(require_capability("system.features"))],
)
def commit(body: CommitBody) -> Dict[str, Any]:
    """Land the selected staged clips into rotation. The rest stay staged
    for another look unless discard_rest."""
    if body.decade is not None and not (1930 <= int(body.decade) <= 2029):
        raise HTTPException(status_code=400, detail="decade out of range")
    _require_terminal(body.job_id)
    res = commercial_ingest.commit_staged(
        body.job_id, body.names, decade_override=body.decade,
        retire_source=body.retire_source, discard_rest=body.discard_rest)
    return {"ok": True, "result": res}


@router.post(
    "/admin/commercials/discard/{job_id}",
    dependencies=[Depends(require_capability("system.features"))],
)
def discard(job_id: int) -> Dict[str, Any]:
    _require_terminal(job_id)
    commercial_ingest.discard_staged(job_id)
    return {"ok": True}


class CullBody(BaseModel):
    realpath: str


@router.get(
    "/admin/commercials/list",
    dependencies=[Depends(require_capability("system.features"))],
)
def list_commercials(decade: Optional[str] = None, occasion: Optional[str] = None,
                     limit: int = 60, offset: int = 0,
                     q: Optional[str] = None) -> Dict[str, Any]:
    """Browse the commercial pool. occasion (pool name) filters to that
    seasonal pool; else decade = a 4-digit decade, 'unknown', or all."""
    dec: Any = None
    if decade and decade != "all":
        if decade == "unknown":
            dec = "unknown"
        else:
            try:
                dec = int(decade)
            except (TypeError, ValueError):
                # 400, not an unhandled ValueError → 500.
                raise HTTPException(
                    status_code=400,
                    detail="decade must be a 4-digit decade, "
                           "'unknown', or 'all'")
    cio = CommercialIO()
    return {"ok": True, **cio.list_commercials(
        decade=dec, occasion=(occasion or None),
        limit=max(1, min(int(limit), 200)), offset=max(0, int(offset)),
        q=(q or None))}


@router.get(
    "/admin/commercials/preview",
    dependencies=[Depends(require_capability("system.features"))],
)
def preview_commercial(path: str):
    """Serve a landed commercial for in-browser preview. Validated against
    the library so an arbitrary file can't be reached."""
    import os
    if not CommercialIO().is_commercial_realpath(path) or not os.path.isfile(path):
        raise HTTPException(status_code=404, detail="commercial not found")
    return FileResponse(path, media_type="video/mp4")


@router.post(
    "/admin/commercials/cull",
    dependencies=[Depends(require_capability("system.features"))],
)
def cull(body: CullBody) -> Dict[str, Any]:
    """Cull a commercial: quarantine now if unreferenced, else soft-retire
    to drain. Never breaks a schedule."""
    res = commercial_ingest.cull_commercial(body.realpath)
    if not res.get("ok"):
        raise HTTPException(status_code=400, detail=res.get("error", "cull failed"))
    return res


class OccasionBody(BaseModel):
    realpath: str
    occasion: Optional[str] = None    # None/"" clears it (back to year-round)


@router.post(
    "/admin/commercials/occasion",
    dependencies=[Depends(require_capability("system.features"))],
)
def set_occasion(body: OccasionBody) -> Dict[str, Any]:
    """Tag a commercial into a seasonal pool (christmas, halloween, …), or
    clear it back to the year-round rotation. Takes effect on the next
    schedule generation (catalog rebuilds per pass)."""
    from krevon.commercial_era import OCCASIONS
    occ = (body.occasion or "").strip().lower() or None
    if occ is not None and occ not in OCCASIONS:
        raise HTTPException(status_code=400,
                            detail=f"occasion must be one of: {', '.join(OCCASIONS)}")
    cio = CommercialIO()
    if not cio.is_commercial_realpath(body.realpath):
        raise HTTPException(status_code=404, detail="commercial not found")
    cio.set_occasion(body.realpath, occ)
    return {"ok": True, "occasion": occ}


@router.get(
    "/admin/commercials/retired",
    dependencies=[Depends(require_capability("system.features"))],
)
def retired() -> Dict[str, Any]:
    """Retired comps + whether each is still referenced by any baked
    schedule (so the UI can show what's draining vs. ready to clean up)."""
    cio = CommercialIO()
    rows = []
    for r in cio.list_retired():
        refs = cio.plan_reference_count(r["realpath"])
        rows.append({**r, "plan_refs": refs})
    return {"ok": True, "retired": rows}


@router.post(
    "/admin/commercials/cleanup-retired",
    dependencies=[Depends(require_capability("system.features"))],
)
def cleanup_retired() -> Dict[str, Any]:
    """Quarantine retired comps that no scheduled block references anymore
    (recoverable — moved to a dated .commercial_quarantine/ sibling)."""
    return {"ok": True, "result": commercial_ingest.cleanup_retired()}


# ---------------------------------------------------------------------
# Health — commercials cut wrong (krevon.commercial_health)
# ---------------------------------------------------------------------

_health_lock = threading.Lock()


def _who(request: Request) -> str:
    from krevon.auth import current_user_from_request
    u = current_user_from_request(request)
    return getattr(u, "username", None) or "operator"


@router.get(
    "/admin/commercials/health",
    dependencies=[Depends(require_capability("system.features"))],
)
def health() -> Dict[str, Any]:
    """The 'Needs a look' list: clips that look cut wrong, each with the
    reason and the proposed fix, plus the check's coverage."""
    from krevon import commercial_health as ch
    return {"ok": True, "summary": ch.summary(),
            "checking": _health_lock.locked(),
            "items": ch.needs_a_look()}


@router.post(
    "/admin/commercials/health/scan",
    dependencies=[Depends(require_capability("system.features"))],
)
def health_scan() -> Dict[str, Any]:
    """Check new / changed commercials now (in the background)."""
    from krevon import commercial_health as ch
    if _health_lock.locked():
        return {"ok": True, "started": False, "checking": True}

    def _go():
        with _health_lock:
            try:
                ch.scan(workers=1)
            except Exception as e:  # noqa: BLE001
                _log.warning("commercial health scan failed: %s", e)
    threading.Thread(target=_go, name="commercial-health", daemon=True).start()
    return {"ok": True, "started": True, "checking": True}


class HealthDecideBody(BaseModel):
    realpath: str
    action: str                 # 'keep' | 'split' | 'cull'


@router.post(
    "/admin/commercials/health/decide",
    dependencies=[Depends(require_capability("system.features"))],
)
def health_decide(body: HealthDecideBody, request: Request) -> Dict[str, Any]:
    """Keep as is (remembered), Split it (a staged Split ingest to review
    and land), or Cull — the operator's call on one listed clip."""
    from krevon import commercial_health as ch
    try:
        return ch.decide(body.realpath, body.action, _who(request))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


# ---------------------------------------------------------------------
# Holiday commercials — which ads each holiday has, when they air, the
# likely ones not tagged yet (krevon.commercial_holidays).
# 2026-10-11: one place to see and change it all.
# ---------------------------------------------------------------------

@router.get(
    "/admin/commercials/holidays",
    dependencies=[Depends(require_capability("system.features"))],
)
def holidays() -> Dict[str, Any]:
    from krevon import commercial_holidays as ch
    return {"ok": True, "holidays": ch.overview()}


@router.get(
    "/admin/commercials/holidays/{occasion}/suggest",
    dependencies=[Depends(require_capability("system.features"))],
)
def holiday_suggest(occasion: str) -> Dict[str, Any]:
    from krevon import commercial_holidays as ch
    try:
        return {"ok": True, "items": ch.suggest(occasion)}
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


class HolidayWindowBody(BaseModel):
    start_month: int
    start_day: int
    end_month: int
    end_day: int
    enabled: bool = True
    share: Optional[int] = None    # % of ads during the window


@router.post(
    "/admin/commercials/holidays/{occasion}/window",
    dependencies=[Depends(require_capability("system.features"))],
)
def holiday_window(occasion: str, body: HolidayWindowBody) -> Dict[str, Any]:
    """When this holiday's ads air, every year (its Pool Calendar rule).
    Takes effect as schedules are rebuilt."""
    from krevon import commercial_holidays as ch
    from krevon.programming.pool_calendar_io import PoolCalendarValidationError
    try:
        rule = ch.set_window(occasion, body.start_month, body.start_day,
                             body.end_month, body.end_day, body.enabled,
                             share=body.share)
    except (ValueError, PoolCalendarValidationError) as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"ok": True, "rule": rule}


class OccasionBulkBody(BaseModel):
    realpaths: list
    occasion: Optional[str] = None      # None/"" = back to year-round


@router.post(
    "/admin/commercials/occasion/bulk",
    dependencies=[Depends(require_capability("system.features"))],
)
def set_occasion_bulk(body: OccasionBulkBody) -> Dict[str, Any]:
    """Tag several commercials into one holiday (or back to year-round)."""
    from krevon.commercial_era import OCCASIONS
    occ = (body.occasion or "").strip().lower() or None
    if occ is not None and occ not in OCCASIONS:
        raise HTTPException(status_code=400,
                            detail=f"occasion must be one of: {', '.join(OCCASIONS)}")
    cio = CommercialIO()
    done = 0
    for rp in body.realpaths or []:
        if isinstance(rp, str) and cio.is_commercial_realpath(rp):
            cio.set_occasion(rp, occ)
            done += 1
    return {"ok": True, "tagged": done, "occasion": occ}
