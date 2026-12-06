"""Cloudflare Access service-token injection for player→master HTTP.

When a player reaches the master over the public Cloudflare tunnel
(the server's public address), the master's sensitive sync endpoints (``/system/db/dump``,
``/system/credentials/media``, ``/system/confs/*``) sit behind a Cloudflare
Access application with a Service-Auth policy. A player authenticates by
sending two headers on EVERY request to the master:

    CF-Access-Client-Id:     <client id>
    CF-Access-Client-Secret: <client secret>

The token is read from a local, per-box config file that is NEVER committed
and NEVER synced from the master, so it doesn't ship in the image/app:

    runtime/cf_access.json   =   {"client_id": "...", "client_secret": "..."}

If the file is absent — LAN players on the direct IP, or the
master itself — no CF headers are added.

The same hook also carries the player's PAIRING token
(``X-Krevon-Player-Token``, see krevon/master_pairing.py): once the master
has approved this TV, every request to the master host sends it. The token
is re-read when its file changes, so pairing takes effect without a restart
in both the player process and its API server.

``install_for_player(master_url)`` monkeypatches BOTH ``requests``
(``Session.request``) and ``urllib.request`` (a global opener) to inject the
headers for requests whose host matches the master. That covers every call
site in the player, its in-process agents, and the spawned local proxy server
without having to edit each one (a missed site = broken sync under
enforcement). Idempotent and safe to call from multiple entry points; a no-op
when there's no token file or no master host.
"""
from __future__ import annotations

import json
import logging
import os
import threading
from typing import Dict, Optional
from urllib.parse import urlparse

_log = logging.getLogger("Krevon.cf_access")

_LOCK = threading.Lock()
_INSTALLED = False
_TOKEN: Optional[Dict[str, str]] = None
_MASTER_HOST: Optional[str] = None

# Per-box, not committed, not synced. Resolved against CWD like the rest of
# runtime/ (players run from their repo root).
CONFIG_PATH = os.path.join("runtime", "cf_access.json")


def _host_of(url: str) -> str:
    try:
        return (urlparse(url).hostname or "").lower()
    except Exception:  # noqa: BLE001
        return ""


def _load_token() -> Optional[Dict[str, str]]:
    """Read the per-box token file → {header: value} or None."""
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            d = json.load(f)
    except FileNotFoundError:
        return None
    except Exception as e:  # noqa: BLE001
        _log.warning("cf_access: could not read %s: %s", CONFIG_PATH, e)
        return None
    try:
        cid = (d.get("client_id") or "").strip()
        csec = (d.get("client_secret") or "").strip()
    except AttributeError:
        return None
    if cid and csec:
        return {"CF-Access-Client-Id": cid, "CF-Access-Client-Secret": csec}
    return None


def _master_headers() -> Dict[str, str]:
    """Everything a request to the master should carry right now: the
    CF-Access service token (if this box has one) and the pairing token
    (once paired)."""
    out: Dict[str, str] = dict(_TOKEN) if _TOKEN else {}
    try:
        from krevon import master_pairing  # noqa: PLC0415
        out.update(master_pairing.auth_headers())
    except Exception:  # noqa: BLE001
        pass
    return out


def headers_for(url: str) -> Dict[str, str]:
    """Return the headers for the master (CF-Access token, pairing token)
    if `url`'s host is the master, else {}. Useful for any explicit call
    site that wants to merge them without relying on the global patches."""
    if _MASTER_HOST and _host_of(url) == _MASTER_HOST:
        return _master_headers()
    return {}


def install_for_player(master_url: str) -> bool:
    """Install global header injection for requests to the master host:
    the pairing token always (it appears once the TV is paired), plus the
    CF-Access service token when this box has one. No-op without a master
    host, or if already installed. Returns True when CF-Access is active."""
    global _INSTALLED, _TOKEN, _MASTER_HOST
    with _LOCK:
        if _INSTALLED:
            return _TOKEN is not None
        host = _host_of(master_url or "")
        if not host:
            _INSTALLED = True  # don't re-scan on every call
            _TOKEN = None
            return False
        _TOKEN = _load_token()
        _MASTER_HOST = host
        _patch_requests()
        _patch_urllib()
        _INSTALLED = True
        if _TOKEN:
            _log.info(
                "cf_access: CF-Access service-token headers active for master "
                "host '%s'", host,
            )
        return _TOKEN is not None


def _patch_requests() -> None:
    """Patch requests.Session.request (the method every requests.get/post/…
    funnels through) to add the headers for master-host URLs."""
    try:
        import requests  # noqa: PLC0415
    except Exception:  # noqa: BLE001
        return
    Session = requests.sessions.Session
    if getattr(Session.request, "_cf_access_patched", False):
        return
    _orig = Session.request

    def _patched(self, method, url, **kwargs):  # noqa: ANN001
        try:
            if _host_of(url) == _MASTER_HOST:
                extra = _master_headers()
                if extra:
                    hdrs = dict(kwargs.get("headers") or {})
                    hdrs.update(extra)
                    kwargs["headers"] = hdrs
        except Exception:  # noqa: BLE001
            pass
        return _orig(self, method, url, **kwargs)

    _patched._cf_access_patched = True  # type: ignore[attr-defined]
    Session.request = _patched  # type: ignore[method-assign]


def _patch_urllib() -> None:
    """Install a global urllib opener that adds the headers for master-host
    requests (covers urllib.request.urlopen / Request call sites)."""
    import urllib.request as _u  # noqa: PLC0415

    class _CFAccessHandler(_u.BaseHandler):
        # Run late so the destination host is final.
        handler_order = 900

        def _inject(self, req):  # noqa: ANN001
            try:
                if _host_of(req.full_url) == _MASTER_HOST:
                    for k, v in _master_headers().items():
                        if not req.has_header(k):
                            req.add_header(k, v)
            except Exception:  # noqa: BLE001
                pass
            return req

        def http_request(self, req):  # noqa: ANN001
            return self._inject(req)

        https_request = http_request

    opener = _u.build_opener(_CFAccessHandler())
    _u.install_opener(opener)
