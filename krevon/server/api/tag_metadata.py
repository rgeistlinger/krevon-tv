"""Tag metadata admin API — per-tag `normal_duration_minutes`.

Phase 8 of Scheduler V2. Operator-set field captured per tag string,
shared across two UI surfaces:

- show detail page  (`/static/tv_show_detail.html`) — writes the
  derived_tag's metadata (e.g. tag=`Ab_Fab` for "Absolutely Fabulous")
- genres page       (`/static/genres.html`) — writes per-genre
  metadata (tag=genre name, e.g. `cartoons`)

Both surfaces hit the SAME endpoint: `PUT /tags/metadata/{tag}`.
Single namespace by design — V2 (Phase 10) reads from one place
regardless of which UI authored the value.

See KREVON_TAG_METADATA.md for the canonical spec.

Endpoints
---------

- GET    /tags/metadata           — list all rows
- GET    /tags/metadata/{tag}     — fetch one
- PUT    /tags/metadata/{tag}     — set / update
- DELETE /tags/metadata/{tag}     — clear (next lookup will be "not set")

Master-only via `role_guard.require_master()`.
"""

from __future__ import annotations

import logging
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from krevon.auth import require_admin
from krevon.server.api.role_guard import require_master
from krevon.tag_metadata_io import TagMetadataIO, ALLOWED_TIERS


router = APIRouter(prefix="/tags/metadata", tags=["tag_metadata"])
_log = logging.getLogger("Krevon.tag_metadata_api")


class TagMetadataPut(BaseModel):
    """Body for PUT /tags/metadata/{tag}.

    `notes` is optional. Tier values outside ALLOWED_TIERS are
    rejected here (the UI dropdowns enforce the same set), but the
    storage layer accepts any positive int so a future tier
    addition (e.g. 45-min) is a UI-only change.
    """

    normal_duration_minutes: int = Field(..., gt=0)
    notes: Optional[str] = None


@router.get("")
def list_tag_metadata() -> dict:
    """Every metadata row, sorted by tag.

    Read endpoint — no role guard. Used by the show detail page,
    genres page, and (Phase 10) the V2 generator.
    """
    io = TagMetadataIO()
    rows = io.list_all()
    return {
        "ok": True,
        "tags": rows,
        "total": len(rows),
        "allowed_tiers": list(ALLOWED_TIERS),
    }


@router.get("/{tag}")
def get_tag_metadata(tag: str) -> dict:
    """One tag's metadata. 404 if no row (i.e. "not set").

    Phase 3.5 (2026-05-10): `tag` may be either the legacy NAME
    or a global_tags UUID. Routes through TagMetadataIO.get_either
    which dispatches based on shape. UUID inputs that don't map
    to any global_tags row fall back to a name lookup."""
    io = TagMetadataIO()
    row = io.get_either(tag)
    if row is None:
        raise HTTPException(
            status_code=404,
            detail=f"no metadata set for tag {tag!r}",
        )
    return {"ok": True, **row}


@router.put("/{tag}", dependencies=[Depends(require_admin)])
def put_tag_metadata(tag: str, body: TagMetadataPut) -> dict:
    """Set or update a tag's metadata.

    Tier validation: reject values outside ALLOWED_TIERS at the API
    boundary so client bugs don't silently store odd values that the
    V2 picker would have to snap. UIs must offer only the allowed set.
    """
    require_master()

    if body.normal_duration_minutes == 15:
        # Phase 11 / §17: 15-min tier was removed when cell-keyed
        # authoring locked the schedule_increment at 30 min. Surface
        # a clear deprecation message rather than a generic
        # "not in allowed set" error.
        raise HTTPException(
            status_code=400,
            detail=(
                "15-min tier was removed in §17 (cell-keyed authoring). "
                "Cells are 30 min everywhere; choose 30 (or stack two "
                "shorter eps in a 30-min cell at gen time)."
            ),
        )
    if body.normal_duration_minutes not in ALLOWED_TIERS:
        raise HTTPException(
            status_code=400,
            detail=(
                f"normal_duration_minutes must be one of "
                f"{list(ALLOWED_TIERS)}; got {body.normal_duration_minutes}"
            ),
        )

    if not tag or not tag.strip():
        raise HTTPException(status_code=400, detail="tag must be non-empty")

    # Phase 3.5: accept UUID inputs in the URL path. The IO layer's
    # PK is still tag NAME for the dual-read transition, so resolve
    # before writing. Unknown UUIDs (well-shaped but not in
    # global_tags) → 404 to match the read-side existence semantics.
    from krevon.tag_resolver import is_uuid, to_name
    if is_uuid(tag):
        resolved = to_name(tag)
        if not resolved:
            raise HTTPException(
                status_code=404,
                detail=f"tag {tag!r} (UUID) not found in global_tags",
            )
        tag = resolved

    io = TagMetadataIO()
    try:
        row = io.put(
            tag=tag,
            normal_duration_minutes=body.normal_duration_minutes,
            notes=body.notes,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    return {"ok": True, **row}


@router.delete("/{tag}", dependencies=[Depends(require_admin)])
def delete_tag_metadata(tag: str) -> dict:
    """Remove a tag's metadata. Subsequent lookups behave as "not set".

    Idempotent — deleting a missing row returns ok=True, deleted=False.
    Phase 3.5: accepts UUID inputs (resolved to name before delete)."""
    require_master()
    from krevon.tag_resolver import is_uuid, to_name
    if is_uuid(tag):
        resolved = to_name(tag)
        if resolved:
            tag = resolved
    io = TagMetadataIO()
    deleted = io.delete(tag)
    return {"ok": True, "tag": tag, "deleted": deleted}
