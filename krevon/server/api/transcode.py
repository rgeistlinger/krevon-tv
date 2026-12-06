"""Transcode admin — enqueue, list, cancel, requeue media-conversion jobs.

Built for the Krevon "Convert" admin tool. A queued job is picked up
by ``krevon.transcode_worker`` (background thread) which runs ffmpeg
serially (one at a time) to avoid CPU thrash on the Synology.

Endpoints all behind the ``system.features`` capability — operator
only, not exposed to viewer players.
"""

from __future__ import annotations

import logging
import os
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from krevon.auth import require_capability
from krevon.library_io import LibraryIO
from krevon.transcode_io import TranscodeIO, VALID_FORMATS

router = APIRouter()
_log = logging.getLogger("Krevon.api.transcode")


# -------- request bodies --------

class TranscodeEnqueue(BaseModel):
    src_path: str = Field(..., description="Absolute path of the source media file (must exist on master)")
    target_format: str = Field("mkv", description="Output container: 'mkv' or 'mp4'")
    video_codec: str = Field("libx264", description="ffmpeg video encoder")
    audio_codec: str = Field("aac", description="ffmpeg audio encoder")
    crf: int = Field(20, ge=0, le=51, description="Constant Rate Factor (x264/x265; lower=better)")
    preset: str = Field("medium", description="x264/x265 preset (ultrafast..veryslow)")
    threads: int = Field(0, ge=0, le=64, description="ffmpeg -threads cap. 0 = unlimited.")
    nice_level: int = Field(19, ge=0, le=19, description="nice level applied to the ffmpeg process.")
    swap_after_done: bool = Field(False, description="If true: replace the source in the library on success and quarantine original.")
    requested_by: Optional[str] = None


class TranscodeBatchBody(BaseModel):
    """Wraps the raw list-of-paths body so FastAPI treats it as a JSON
    request body rather than a repeating query parameter."""
    src_paths: List[str]
    threads: int = 0
    nice_level: int = 19
    swap_after_done: bool = False


# -------- helpers --------

_VALID_PRESETS = {
    "ultrafast", "superfast", "veryfast", "faster", "fast",
    "medium", "slow", "slower", "veryslow",
}


def _validate_enqueue(body: TranscodeEnqueue) -> None:
    if body.target_format not in VALID_FORMATS:
        raise HTTPException(status_code=400, detail=f"target_format must be one of: {VALID_FORMATS}")
    if body.preset not in _VALID_PRESETS:
        raise HTTPException(status_code=400, detail=f"preset must be one of: {sorted(_VALID_PRESETS)}")
    if not os.path.isabs(body.src_path):
        raise HTTPException(status_code=400, detail="src_path must be absolute")
    if not os.path.isfile(body.src_path):
        raise HTTPException(status_code=404, detail=f"src_path does not exist: {body.src_path}")


# -------- endpoints --------

@router.post(
    "/admin/transcode/jobs",
    dependencies=[Depends(require_capability("system.features"))],
)
def enqueue_job(body: TranscodeEnqueue) -> Dict[str, Any]:
    _validate_enqueue(body)
    io = TranscodeIO()
    dup = io.active_for_src(body.src_path)
    if dup:
        raise HTTPException(
            status_code=409,
            detail=f"already queued or running as job {dup['id']}",
        )
    job = io.enqueue(
        body.src_path,
        body.target_format,
        video_codec=body.video_codec,
        audio_codec=body.audio_codec,
        crf=body.crf,
        preset=body.preset,
        threads=body.threads,
        nice_level=body.nice_level,
        swap_after_done=body.swap_after_done,
        requested_by=body.requested_by,
    )
    _log.info("transcode job %s enqueued: %s -> %s", job["id"], body.src_path, body.target_format)
    return {"ok": True, "job": job}


@router.post(
    "/admin/transcode/jobs/batch",
    dependencies=[Depends(require_capability("system.features"))],
)
def enqueue_batch(
    body: TranscodeBatchBody,
    target_format: str = "mkv",
    video_codec: str = "libx264",
    audio_codec: str = "aac",
    crf: int = 20,
    preset: str = "medium",
    requested_by: Optional[str] = None,
) -> Dict[str, Any]:
    """Batch enqueue for "convert this whole folder" or "all 45 Punky
    Brewster episodes." Validates each path; rejects the whole batch on
    first invalid entry (so partial state isn't surprising).
    """
    if target_format not in VALID_FORMATS:
        raise HTTPException(status_code=400, detail=f"target_format must be one of: {VALID_FORMATS}")
    if preset not in _VALID_PRESETS:
        raise HTTPException(status_code=400, detail=f"preset must be one of: {sorted(_VALID_PRESETS)}")
    src_paths = body.src_paths
    if not src_paths:
        raise HTTPException(status_code=400, detail="src_paths cannot be empty")
    if len(src_paths) > 500:
        raise HTTPException(status_code=400, detail="batch size cap: 500")
    bad: List[str] = []
    for p in src_paths:
        if not os.path.isabs(p) or not os.path.isfile(p):
            bad.append(p)
    if bad:
        raise HTTPException(status_code=400, detail={"missing_or_non_absolute": bad[:10], "total_bad": len(bad)})

    io = TranscodeIO()
    enqueued: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []
    for p in src_paths:
        dup = io.active_for_src(p)
        if dup:
            skipped.append({"src_path": p, "existing_job_id": dup["id"]})
            continue
        try:
            j = io.enqueue(
                p, target_format,
                video_codec=video_codec, audio_codec=audio_codec,
                crf=crf, preset=preset,
                threads=body.threads,
                nice_level=body.nice_level,
                swap_after_done=body.swap_after_done,
                requested_by=requested_by,
            )
            enqueued.append(j)
        except ValueError as e:
            skipped.append({"src_path": p, "error": str(e)})
    _log.info("transcode batch: %d enqueued, %d skipped (format=%s)",
              len(enqueued), len(skipped), target_format)
    return {"ok": True, "enqueued_count": len(enqueued), "skipped_count": len(skipped),
            "enqueued": enqueued, "skipped": skipped}


@router.get(
    "/admin/transcode/encoders",
    dependencies=[Depends(require_capability("system.features"))],
)
def encoders() -> Dict[str, Any]:
    """Which video encoder the Convert tool should offer by default.

    ``gpu`` is true only when this server is set to use a hardware
    encoder AND it actually works here (video_encoder probes it). The
    page preselected the NVIDIA encoder for everyone, so on a box with
    no GPU the default choice simply failed."""
    from krevon import video_encoder
    enc = video_encoder.configured_encoder()
    return {"ok": True, "default": enc, "gpu": video_encoder.is_hardware(enc)}


@router.get(
    "/admin/transcode/source-formats",
    dependencies=[Depends(require_capability("system.features"))],
)
def source_formats() -> Dict[str, Any]:
    """Container-format distribution across the video library.

    Powers the Convert tool's "find by source format" picker — the
    operator picks e.g. AVI and gets every legacy-container file without
    hunting paths. Returns ``{formats: [{ext, count}, ...]}`` most-common
    first.
    """
    return {"ok": True, "formats": LibraryIO().video_format_counts()}


@router.get(
    "/admin/transcode/source-files",
    dependencies=[Depends(require_capability("system.features"))],
)
def source_files(
    ext: str = Query(..., description="Container extension, e.g. 'avi' (dot optional)"),
) -> Dict[str, Any]:
    """All video files of one container format, grouped by show.

    Returns ``{ext, total, shows: [{tag, category, count, paths:[...]}]}``
    where ``paths`` are absolute realpaths ready to feed straight into
    ``POST /admin/transcode/jobs/batch``.
    """
    shows = LibraryIO().video_entries_by_extension(ext)
    total = sum(g["count"] for g in shows)
    return {
        "ok": True,
        "ext": (ext or "").strip().lower().lstrip("."),
        "total": total,
        "shows": shows,
    }


@router.get(
    "/admin/transcode/jobs",
    dependencies=[Depends(require_capability("system.features"))],
)
def list_jobs(
    state: Optional[str] = Query(None, description="Filter by single state OR comma-separated states"),
    limit: int = Query(200, ge=1, le=1000),
) -> Dict[str, Any]:
    io = TranscodeIO()
    states = None
    if state:
        states = [s.strip() for s in state.split(",") if s.strip()]
    jobs = io.list_jobs(states=states, limit=limit)
    return {
        "ok": True,
        "jobs": jobs,
        "summary": io.state_summary(),
    }


@router.get(
    "/admin/transcode/jobs/{job_id}",
    dependencies=[Depends(require_capability("system.features"))],
)
def get_job(job_id: int) -> Dict[str, Any]:
    io = TranscodeIO()
    job = io.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="job not found")
    return {"ok": True, "job": job}


@router.post(
    "/admin/transcode/jobs/{job_id}/cancel",
    dependencies=[Depends(require_capability("system.features"))],
)
def cancel_job(job_id: int) -> Dict[str, Any]:
    io = TranscodeIO()
    if not io.get(job_id):
        raise HTTPException(status_code=404, detail="job not found")
    changed = io.cancel(job_id)
    return {"ok": True, "cancelled": changed, "job": io.get(job_id)}


@router.post(
    "/admin/transcode/jobs/{job_id}/retry",
    dependencies=[Depends(require_capability("system.features"))],
)
def retry_job(job_id: int) -> Dict[str, Any]:
    io = TranscodeIO()
    if not io.get(job_id):
        raise HTTPException(status_code=404, detail="job not found")
    changed = io.requeue(job_id)
    return {"ok": True, "requeued": changed, "job": io.get(job_id)}


@router.post(
    "/admin/transcode/jobs/{job_id}/retry-discard",
    dependencies=[Depends(require_capability("system.features"))],
)
def retry_job_discard(job_id: int) -> Dict[str, Any]:
    """Retry, deleting the existing .converted.<fmt> first. For jobs
    that failed 'output already exists' because a deploy interrupted
    the encode and left a partial — a plain Retry would just re-fail.
    Explicit + separate from /retry so a genuine prior conversion is
    never auto-deleted."""
    io = TranscodeIO()
    if not io.get(job_id):
        raise HTTPException(status_code=404, detail="job not found")
    changed = io.requeue_discarding_output(job_id)
    return {"ok": True, "requeued": changed, "job": io.get(job_id)}


@router.post(
    "/admin/transcode/jobs/clear",
    dependencies=[Depends(require_capability("system.features"))],
)
def clear_jobs(
    states: str = Query("done",
                        description="comma-separated terminal states "
                                    "to delete (done/failed/cancelled)"),
) -> Dict[str, Any]:
    """Delete finished history rows. Default clears completed ('done')
    jobs; pass states=done,failed,cancelled to clear more. Never
    touches queued/running."""
    wanted = [s.strip() for s in states.split(",") if s.strip()]
    deleted = TranscodeIO().clear_jobs(wanted)
    return {"ok": True, "deleted": deleted,
            "summary": TranscodeIO().state_summary()}
