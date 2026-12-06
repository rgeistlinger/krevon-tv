"""Phase 2 of KREVON_GLOBAL_TAGS rollout — REST API for global tags.

Endpoints (matching design doc §7):

  GET    /tags                             list (filters: scope, is_genre, is_system, search)
  GET    /tags/{id}                        read one tag (with rules)
  POST   /tags                             create
  PUT    /tags/{id}                        update metadata
  DELETE /tags/{id}                        delete (refuses if in use)
  GET    /tags/{id}/references             list references (Q1 surfacing)
  GET    /tags/{id}/expanded-content       resolve to current item list
  POST   /tags/{id}/rules                  add membership rule (idempotent + cycle-checked)
  DELETE /tags/{id}/rules/{rule_id}        remove rule

Locked Phase 0 semantics enforced here:
  Q1 — DELETE /tags/{id} returns HTTP 409 + `{ "references": {...} }`
       if the tag is still in use. Operator clears refs before retrying.
  Q4 — POST /tags/{id}/rules with a tag_ref that would create a cycle
       returns HTTP 409 + `{ "cycle_path": [...] }`.
  Q5 — POST /tags/{id}/rules is idempotent on (rule_type, ref_value).
       Returns 201 on new insert, 200 on dedup hit (with the existing
       rule id).
  Q9 — Both admin and member roles can hit every endpoint here. Auth
       is gated upstream by the auth middleware; we use require_master()
       to require master-mode and let the permission middleware do its
       thing.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Request

from krevon.auth import require_admin
from krevon.server.api.role_guard import require_master
from krevon.server.api._adult_tag_filter import (
    caller_has_adult_access,
    compute_adult_flagged_tag_ids,
    filter_adult_items,
)
from krevon.tags_io import (
    TagsIO,
    TagCycleError,
    TagInUseError,
    VALID_RULE_TYPES,
)


_log = logging.getLogger("Krevon.api.tags")

router = APIRouter(prefix="/tags", tags=["tags"])


# ----------------------------------------------------------------------
# List + read
# ----------------------------------------------------------------------


@router.get("")
async def list_tags(
    request: Request,
    scope: Optional[str] = None,        # "global" | "<station>" | None=any
    is_genre: Optional[bool] = None,
    is_system: Optional[bool] = None,
    search: Optional[str] = None,
    include_rules: bool = False,
):
    """List tags. Filter by scope (global / station / any), is_genre,
    is_system, search. Default returns all tags. Adult-flagged tags
    (any expansion touches `library_entries.category='adult'`) are
    hidden unless the caller has the `library.adult.manage`
    capability or sends a valid X-Adult-Token header (§13.7)."""
    require_master()
    io = TagsIO()
    station_filter: Optional[str]
    if scope is None:
        station_filter = None
    elif scope == "global":
        station_filter = ""  # IO module sentinel for IS NULL
    else:
        station_filter = scope
    rows = io.list_tags(
        station_name=station_filter,
        is_genre=is_genre,
        is_system=is_system,
        search=search,
        include_rules=include_rules,
    )
    if not caller_has_adult_access(request):
        flagged = compute_adult_flagged_tag_ids(io.db_path)
        rows = [t for t in rows if t.get("id") not in flagged]
    return {"tags": rows, "total": len(rows)}


@router.get("/{tag_id}")
async def get_tag(tag_id: str, request: Request):
    """Read one tag by id, with its membership rules. Returns 404
    if the tag is adult-flagged and the caller lacks adult access
    — same response as a missing tag so we don't leak existence."""
    require_master()
    io = TagsIO()
    tag = io.get_tag(tag_id)
    if tag is None:
        raise HTTPException(status_code=404, detail="tag not found")
    if not caller_has_adult_access(request):
        flagged = compute_adult_flagged_tag_ids(io.db_path)
        if tag_id in flagged:
            raise HTTPException(status_code=404, detail="tag not found")
    return tag


@router.get("/{tag_id}/references")
async def get_tag_references(tag_id: str, request: Request):
    """List references to this tag — used by the Tags page UI to show
    a "where is this used" panel before delete (Q1 surfacing).
    Returns 404 for adult-flagged tags when caller lacks access."""
    require_master()
    io = TagsIO()
    if io.get_tag(tag_id) is None:
        raise HTTPException(status_code=404, detail="tag not found")
    if not caller_has_adult_access(request):
        flagged = compute_adult_flagged_tag_ids(io.db_path)
        if tag_id in flagged:
            raise HTTPException(status_code=404, detail="tag not found")
    return io.get_tag_references(tag_id)


@router.get("/{tag_id}/expanded-content")
async def expanded_content(tag_id: str,
                            request: Request,
                            station_name: Optional[str] = None,
                            limit: int = 200):
    """Resolve tag to its current content list. Caps at `limit` items
    by default — UI badge counts use count-only path; full lists may
    page when consumed at scheduler time. Returns dicts of
    library_entries shape.

    For non-permitted callers: 404 if the tag is adult-flagged;
    otherwise individual adult-category items are stripped from the
    returned list (mixed-pool hygiene)."""
    require_master()
    io = TagsIO()
    if io.get_tag(tag_id) is None:
        raise HTTPException(status_code=404, detail="tag not found")
    has_access = caller_has_adult_access(request)
    if not has_access:
        flagged = compute_adult_flagged_tag_ids(io.db_path)
        if tag_id in flagged:
            raise HTTPException(status_code=404, detail="tag not found")
    items = io.resolve_tag_to_items(
        tag_id, station_name=station_name, max_items=max(1, int(limit)),
    )
    items = filter_adult_items(items, has_access=has_access)
    # Trim to a small projection to keep response small. Full row
    # available via /library/entries/{id} if needed.
    out = []
    for e in items:
        out.append({
            "id": e.get("id"),
            "uuid": e.get("uuid"),
            "title": e.get("title"),
            "realpath": e.get("realpath"),
            "duration": e.get("duration"),
            "category": e.get("category"),
            "derived_tag": e.get("derived_tag"),
            "show_title": e.get("show_title"),
        })
    return {"items": out, "total": len(out), "limited_to": limit}


# ----------------------------------------------------------------------
# Create / update / delete
# ----------------------------------------------------------------------


@router.post("", dependencies=[Depends(require_admin)])
async def create_tag(request: Request):
    """Create a tag. Body:
        {
          "name": "Friday Night Movie",
          "description": "...",        # optional
          "color": "#aabbcc",          # optional
          "is_genre": false,           # optional, default false
          "station_name": null         # optional, null = global
        }
    Returns the created tag (with empty rules array).
    """
    require_master()
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="body must be JSON")
    name = (body.get("name") or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="name is required")
    io = TagsIO()
    try:
        tag_id = io.create_tag(
            name=name,
            description=body.get("description") or None,
            color=body.get("color") or None,
            is_genre=bool(body.get("is_genre")),
            station_name=body.get("station_name") or None,
        )
    except Exception as e:  # likely IntegrityError on duplicate name+scope
        if "UNIQUE" in str(e) or "unique" in str(e).lower():
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "duplicate_name",
                    "message": f"a tag named {name!r} already exists in this scope",
                },
            )
        raise
    return io.get_tag(tag_id)


@router.put("/{tag_id}", dependencies=[Depends(require_admin)])
async def update_tag(tag_id: str, request: Request):
    """Update tag metadata. Body fields are optional; only provided
    fields update. is_system is intentionally NOT editable via this
    endpoint."""
    require_master()
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="body must be JSON")
    io = TagsIO()
    if io.get_tag(tag_id) is None:
        raise HTTPException(status_code=404, detail="tag not found")
    kwargs: Dict[str, Any] = {}
    for f in ("name", "description", "color", "station_name"):
        if f in body:
            kwargs[f] = body[f]
    if "is_genre" in body:
        kwargs["is_genre"] = bool(body["is_genre"])
    try:
        io.update_tag(tag_id, **kwargs)
    except Exception as e:
        if "UNIQUE" in str(e) or "unique" in str(e).lower():
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "duplicate_name",
                    "message": "a tag with this name already exists in the requested scope",
                },
            )
        raise
    return io.get_tag(tag_id)


@router.delete("/{tag_id}", dependencies=[Depends(require_admin)])
async def delete_tag(tag_id: str):
    """Delete a tag. Returns HTTP 409 with structured references if
    the tag is still in use anywhere (Q1)."""
    require_master()
    io = TagsIO()
    if io.get_tag(tag_id) is None:
        raise HTTPException(status_code=404, detail="tag not found")
    try:
        ok = io.delete_tag(tag_id)
    except TagInUseError as e:
        raise HTTPException(
            status_code=409,
            detail={
                "error": "tag_in_use",
                "message": "tag is referenced; clear references before deleting",
                "references": e.references,
            },
        )
    return {"deleted": ok}


# ----------------------------------------------------------------------
# Membership rules
# ----------------------------------------------------------------------


@router.post("/{tag_id}/rules", dependencies=[Depends(require_admin)])
async def add_rule(tag_id: str, request: Request):
    """Add a membership rule to a tag. Body:
        {
          "rule_type": "static_item" | "show_ref" | "folder_ref" | "tag_ref",
          "ref_value": "<UUID-string>"
        }
    Idempotent on (rule_type, ref_value) per Q5.
    Returns HTTP 409 + cycle_path if a tag_ref would create a cycle (Q4).
    """
    require_master()
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="body must be JSON")
    rule_type = body.get("rule_type")
    ref_value = body.get("ref_value")
    if rule_type not in VALID_RULE_TYPES:
        raise HTTPException(
            status_code=400,
            detail=f"rule_type must be one of {list(VALID_RULE_TYPES)}",
        )
    if not ref_value or not isinstance(ref_value, str):
        raise HTTPException(
            status_code=400,
            detail="ref_value (string) is required",
        )
    io = TagsIO()
    if io.get_tag(tag_id) is None:
        raise HTTPException(status_code=404, detail="tag not found")
    try:
        rule_id = io.add_rule(
            tag_id, rule_type=rule_type, ref_value=ref_value,
        )
    except TagCycleError as e:
        raise HTTPException(
            status_code=409,
            detail={
                "error": "tag_ref_cycle",
                "message": "adding this rule would create a cycle",
                "cycle_path": e.cycle_path,
            },
        )
    return {"rule_id": rule_id, "tag": io.get_tag(tag_id)}


@router.delete("/{tag_id}/rules/{rule_id}", dependencies=[Depends(require_admin)])
async def remove_rule(tag_id: str, rule_id: str):
    """Remove a membership rule. tag_id is required so a stale UI
    can't accidentally drop a rule that's been moved to a different
    tag."""
    require_master()
    io = TagsIO()
    removed = io.remove_rule(tag_id, rule_id)
    if not removed:
        raise HTTPException(
            status_code=404,
            detail="rule not found (or doesn't belong to this tag)",
        )
    return {"removed": True, "tag": io.get_tag(tag_id)}
