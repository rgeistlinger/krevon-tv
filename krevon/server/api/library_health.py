"""Library health API — the nightly pass's findings
(krevon/library_health.py) for Library Admin → Health. Admin-only."""
from __future__ import annotations

import logging
import threading

from fastapi import APIRouter, Depends, Request

from krevon.auth import require_admin

_log = logging.getLogger("Krevon.api.library_health")

router = APIRouter(prefix="/library-health", tags=["library-health"])

_running = threading.Lock()


@router.get("", dependencies=[Depends(require_admin)])
def health_summary():
    from krevon import library_health
    out = library_health.summary()
    out["running"] = _running.locked()
    return out


@router.post("/run", dependencies=[Depends(require_admin)])
def health_run(decode: bool = False):
    """Run the checks now (decode checks are left to the nightly pass
    unless asked for — they can take a while)."""
    if _running.locked():
        return {"started": False, "running": True}

    def _go():
        with _running:
            try:
                from krevon import library_health
                _log.info("library health (manual): %s",
                          library_health.run(decode=decode))
            except Exception as e:  # noqa: BLE001
                _log.warning("library health run failed: %s", e)

    threading.Thread(target=_go, name="library-health-run",
                     daemon=True).start()
    return {"started": True}


def _user(request: Request) -> str:
    from krevon.auth import current_user_from_request
    u = current_user_from_request(request)
    return getattr(u, "username", None) or "operator"


@router.post("/{finding_id}/ack", dependencies=[Depends(require_admin)])
def health_ack(finding_id: int, request: Request, undo: bool = False):
    from krevon import library_health
    library_health.ack(finding_id, _user(request), undo=undo)
    return {"ok": True}
