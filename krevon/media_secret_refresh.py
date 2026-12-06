"""Master-Direct Media Streaming — secret bootstrap (player side).

Every ``/media/stream/*`` request a player makes to master must
carry the shared-secret header ``X-Krevon-Media-Auth: <secret>``. The
secret is generated on master
(``krevon/secrets_store.py::get_media_access_secret``) and served via
``GET /system/credentials/media``.

NFS-mode was retired 2026-04-29 — players now ALWAYS stream via
master HTTP, so this refresh runs unconditionally on every player
boot when ``master_url`` is set.

This module:

  1. Loads any cached secret from ``runtime/media_secret.txt`` (so a
     master-down boot still plays).
  2. If master is reachable AND we're in HTTP mode, fetches the
     current secret and writes it to disk.
  3. Pushes the secret into ``server_conf["cached_media_secret"]`` so
     ``StationPlayer`` picks it up at MPV init.

Symmetric with master's own ``runtime/secrets.json`` — both sides
keep the secret out of the user's main config file. Idempotent: safe
to call from multiple entry points (krevon_player + headless API
worker) without racing.
"""
from __future__ import annotations

import logging
import os
from typing import Optional

_log = logging.getLogger("Krevon.media_secret")

DEFAULT_SECRET_PATH = "runtime/media_secret.txt"


def _normalize_master_url(url: str) -> str:
    """Lowercase + strip trailing slash so two equivalent forms of the
    same URL compare equal across boots. Avoids false-positive cache
    invalidation when main_config.json gets re-saved with a slightly
    different formatting."""
    return (url or "").strip().rstrip("/").lower()


def _load_cached(path: str = DEFAULT_SECRET_PATH) -> tuple[Optional[str], Optional[str]]:
    """Return (cached_master_url, cached_secret).

    File format (current):
        <master_url>\n<secret>
    File format (legacy, single line):
        <secret>
        Returned as (None, secret) — caller treats this as "secret of
        unknown provenance" and forces a refresh on the next boot.
    """
    try:
        with open(path, "r", encoding="utf-8") as fp:
            raw = fp.read()
    except FileNotFoundError:
        return None, None
    except OSError as e:
        _log.warning("media_secret: failed to read %s: %s", path, e)
        return None, None

    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    if not lines:
        return None, None
    if len(lines) == 1:
        # Legacy single-line cache from a build that didn't bind the
        # secret to its master_url. Treat as orphaned — we don't know
        # which master issued it, so we can't trust it across a master
        # change.
        return None, lines[0]
    return lines[0], lines[1]


def _persist(master_url: str, secret: str, path: str = DEFAULT_SECRET_PATH) -> None:
    """Write the cache file with both the issuing master_url and the
    secret, so a master change can be detected on the next boot."""
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        # Write atomically so a partial write doesn't corrupt the
        # cache (e.g. disk full mid-write would leave an empty file
        # otherwise, and the next boot would treat that as "no
        # cached secret" and 401 against master).
        tmp_path = path + ".tmp"
        with open(tmp_path, "w", encoding="utf-8", newline="\n") as fp:
            fp.write(f"{_normalize_master_url(master_url)}\n{secret}\n")
        os.replace(tmp_path, path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    except OSError as e:
        _log.warning("media_secret: failed to persist to %s: %s", path, e)


# True when the last fetch was refused because this TV isn't paired yet
# (an expected state while an admin approves it — not a fault to shout about).
_last_fetch_unpaired = False
_last_fetch_cf_blocked = False   # last fetch refused by Cloudflare Access


def _fetch_from_master(
    master_url: str,
    timeout: float = 4.0,
    retries: int = 3,
) -> Optional[str]:
    """Fetch /system/credentials/media with bounded retries.

    Used at boot when the player just came up and master may not be
    immediately reachable (LAN warming up, master container still
    starting, etc.). Without retries, a single transient failure
    means the player keeps using cached (potentially WRONG) secret
    until the next manual restart.
    """
    import time as _time
    import requests  # local import — only needed when actually fetching
    url = master_url.rstrip("/") + "/system/credentials/media"
    last_err: Optional[str] = None
    for attempt in range(1, max(retries, 1) + 1):
        try:
            r = requests.get(url, timeout=timeout)
            if r.status_code == 401:
                # Not paired with this master yet (krevon/master_pairing.py
                # is asking). Expected, not a fault — and retrying won't help.
                global _last_fetch_unpaired
                _last_fetch_unpaired = True
                _log.info("media_secret: the master won't hand out the "
                          "library key until this TV is paired")
                return None
            _last_fetch_unpaired = False
            if r.status_code == 403 and "Cloudflare Access" in (r.text or ""):
                # The server's address is behind Cloudflare Access and this
                # TV has no Access token: retrying won't help, and the
                # server is not "unreachable" (2026-11-30, a Windows TV
                # switched to the tunnel address logged two ERRORs).
                global _last_fetch_cf_blocked
                _last_fetch_cf_blocked = True
                _log.warning("media_secret: %s is behind Cloudflare Access and "
                             "this TV has no Access token (runtime/cf_access.json)",
                             master_url)
                return None
            _last_fetch_cf_blocked = False
            if r.status_code != 200:
                last_err = f"HTTP {r.status_code}"
                _log.warning(
                    "media_secret: %s from %s (attempt %d/%d)",
                    last_err, url, attempt, retries,
                )
            else:
                body = r.json()
                secret = (body or {}).get("secret")
                if isinstance(secret, str) and secret.strip():
                    return secret.strip()
                last_err = "response missing 'secret' field"
                _log.warning(
                    "media_secret: %s (attempt %d/%d)",
                    last_err, attempt, retries,
                )
        except Exception as e:
            last_err = str(e)
            _log.warning(
                "media_secret: fetch from %s failed (attempt %d/%d): %s",
                master_url, attempt, retries, e,
            )
        if attempt < retries:
            _time.sleep(min(2.0, 0.4 * attempt))  # 0.4s, 0.8s, 1.2s
    _log.error(
        "media_secret: GIVING UP after %d attempts to fetch from %s — last error: %s. "
        "Player will fall back to cached secret if available, but new-master "
        "scenarios will fail until the cache is refreshed.",
        retries, url, last_err,
    )
    return None


def refresh_into_server_conf(
    server_conf: dict,
    secret_path: str = DEFAULT_SECRET_PATH,
) -> Optional[str]:
    """Load + refresh the media-access secret, binding the cache to
    the master_url that issued it.

    Idempotent. Updates ``server_conf['cached_media_secret']`` in
    place when a usable secret is available. Returns the secret
    string (current value), or None if no usable secret could be
    obtained.

    Master-change safety: the cache file stores the master_url it
    was issued by. If the current master_url differs (user pointed
    the player at a new master, or the user wiped + reinstalled
    master), the cached secret is **discarded** rather than used —
    using a secret from a different master would 401 every request
    indefinitely with no UI signal that the player is stuck.

    Order of operations:
      1. If ``master_url`` isn't set, do nothing — return None
         (master itself doesn't fetch its own secret this way).
      2. Read cached (master_url, secret) from disk.
      3. If cached master_url matches current master_url, the cached
         secret is "bound" — usable as a fallback if master is
         momentarily unreachable.
      4. Try to fetch the live secret from master (with retries). On
         success: persist with the current master_url + use. On
         failure: fall back to the bound cache only — never a cache
         from a DIFFERENT master.
      5. Write the resolved secret into ``server_conf``. Log loudly
         when no secret could be obtained (every /media/stream/*
         request will 401 until this is fixed).
    """
    master_url = (server_conf.get("master_url") or "").strip()
    if not master_url:
        return None
    current_norm = _normalize_master_url(master_url)

    cached_url, cached_secret = _load_cached(secret_path)

    # Determine if cached secret is "bound" — issued by THIS master.
    cached_is_bound = (
        cached_secret is not None
        and cached_url is not None
        and _normalize_master_url(cached_url) == current_norm
    )
    if cached_secret and not cached_is_bound:
        # Either legacy single-line cache (no master_url stamp) or a
        # cache issued by a different master_url. Either way, can't
        # be trusted — log it so a "why are my streams 401ing"
        # diagnosis is one log line away.
        # Expected after this TV is pointed at another server address.
        _log.info(
            "media_secret: discarding cached secret — issued by %r, "
            "current master_url is %r. A fresh fetch is required.",
            cached_url or "<unknown>", master_url,
        )

    fetched = _fetch_from_master(master_url)
    if fetched:
        if fetched != cached_secret or not cached_is_bound:
            _persist(master_url, fetched, secret_path)
            _log.info(
                "media_secret: refreshed from %s and persisted (bound to that master_url)",
                master_url,
            )
        secret: Optional[str] = fetched
    elif cached_is_bound:
        _log.info(
            "media_secret: master fetch failed; falling back to bound cache for %s",
            master_url,
        )
        secret = cached_secret
    else:
        secret = None

    if secret:
        server_conf["cached_media_secret"] = secret
    elif _last_fetch_unpaired:
        _log.info("media_secret: none yet — waiting for this TV to be "
                  "paired with %s", master_url)
    elif _last_fetch_cf_blocked:
        pass                     # said once, as a warning, where it happened
    else:
        _log.error(
            "media_secret: NO USABLE SECRET — master at %s unreachable AND no "
            "cache bound to this master_url. /media/stream/* requests will "
            "401 until master comes back. Check master is running + reachable.",
            master_url,
        )
    return secret
