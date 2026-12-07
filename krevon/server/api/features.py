"""Master-side feature toggle API.

GET  /system/features        — read current feature state, plus (read-
                               only) the host this server runs on
PUT  /system/features        — update one or more feature flags
GET  /system/background      — the background jobs a small server feels
PUT  /system/background      — run them the standard way, or limited

Body shape for PUT:
    {"ppv": false, "games": true, "music": true, "tvshows": false}

Any subset is accepted; missing keys keep their current value. Invalid
values (non-bool) are rejected with 400.

When a flag changes, main_config.json is rewritten atomically and
StationManager reloads so the per-station `hidden` overrides applied
in `_apply_feature_hidden_overrides` take effect immediately. No
server restart needed.

Reserved channel NUMBERS stay reserved either way — only the runtime
hidden flag flips. Re-enabling a feature later restores its channel
in the guide on the next config reload.
"""

from __future__ import annotations

import json as _json
import logging
import os as _os
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict

from krevon.auth import require_capability
from krevon.station_io import StationIO
from krevon.station_manager import StationManager


router = APIRouter(prefix="/system", tags=["system"])
_log = logging.getLogger("Krevon.features_api")


def _addon_registry():
    from krevon import addons
    return addons.registry()


def _defaults() -> Dict[str, bool]:
    """Every feature switch this install has — the built-in ones and
    any an add-on registered — with its value while unset."""
    from krevon.main_config_schema import CORE_FEATURE_DEFAULTS
    out = dict(CORE_FEATURE_DEFAULTS)
    try:
        out.update(_addon_registry().feature_defaults())
    except Exception:  # noqa: BLE001
        pass
    return out


class FeaturesUpdate(BaseModel):
    """Loose body — every field optional. Only fields with a real bool
    value get applied; null / missing / wrong-type values are ignored.
    Keys beyond the built-in ones are accepted, so an installed
    add-on's switch can be set; a key this install does not know is
    ignored (forward-compat: a future feature can be added without
    older clients failing)."""
    model_config = ConfigDict(extra="allow")

    ppv: bool | None = None
    games: bool | None = None
    music: bool | None = None
    # TV Shows (ch 5) — the on-demand library hub. Off → the channel is
    # hidden from the guide + channel nav (its reserved number stays
    # claimed); on → it reappears intact.
    tvshows: bool | None = None
    # Loudness leveling (broadcast-style audio normalization on Live TV
    # browser channels + the on-device TV players). Unlike the others
    # this hides no channels — it just gates the loudnorm audio filter.
    loudness: bool | None = None
    # Era-matched commercials — house-wide default for the period-matched
    # ad picker. Hides no channels; gates commercial selection at generation.
    commercial_era_match: bool | None = None
    # Legacy grid editor (2026-09-25, post-fleet-graduation): the old
    # drag-drop schedule grid. Off hides the Grid tab from the Schedule
    # cluster and the page gates itself; Lineup is the scheduler. Hides
    # no channels and changes nothing on air.
    legacy_grid: bool | None = None
    # Studio channel (ch 99) — the on-TV, PIN-gated station manager.
    # Off hides it from the guide; the reserved number stays claimed.
    studio: bool | None = None


def _current_features() -> Dict[str, bool]:
    """Read features dict out of main_config, applying defaults for
    missing keys. Always returns the full set of known flags."""
    sio = StationIO()
    cfg = sio.load_main_config() or {}
    raw = cfg.get("features") if isinstance(cfg, dict) else None
    out = _defaults()
    if isinstance(raw, dict):
        for k in list(out):
            if k in raw:
                out[k] = bool(raw[k])
    return out


def _addon_cards() -> list:
    """Cards for the switches add-ons registered (the built-in cards
    are written in features.html). Empty without add-ons."""
    try:
        return _addon_registry().feature_cards()
    except Exception:  # noqa: BLE001
        return []


def _host_section() -> Dict[str, Any]:
    """What this server runs on (read once per process; read-only) and
    the profile its first setup applied, if any (krevon/host_profile.py)."""
    from krevon import host_profile
    try:
        host = dict(host_profile.current())
    except Exception as e:  # noqa: BLE001
        _log.info("host profile unavailable: %s", e)
        host = {}
    try:
        cfg = StationIO().load_main_config() or {}
    except Exception:  # noqa: BLE001
        cfg = {}
    host["profile"] = host_profile.recorded(cfg)
    return host


@router.get("/features")
def get_features() -> Dict[str, Any]:
    return {"ok": True, "features": _current_features(),
            "cards": _addon_cards(), "host": _host_section()}


# ----------------------------------------------------------------------
# Background work (2026-11-28, the light profile). The jobs a small
# server feels: Live TV re-encoding, subtitle OCR and the three that
# read whole files (intros/credits, episode check, chapter detection).
# Each card's switch is ON when the job runs the standard way: Live TV
# at 2 channels / 720p, OCR on, the others any time. A small server's
# first setup starts them off or limited (krevon/host_profile.py); the
# card then says why, and switching it is the owner's choice — from
# then on the card no longer says it.
# ----------------------------------------------------------------------

_BACKGROUND = {
    "livetv": ("limited", ("livetv_max_concurrent_channels",
                           "livetv_video_width", "livetv_video_height")),
    "subtitle_ocr": ("off", ("subtitle_ocr.enabled",)),
    "media_segments": ("overnight", ("media_segments.overnight_only",)),
    "content_verify": ("overnight", ("content_verify.overnight_only",)),
    "chapter_detection": ("overnight", ("chapter_detection.overnight_only",)),
}


def _block(cfg: Dict[str, Any], name: str) -> Dict[str, Any]:
    b = cfg.get(name) if isinstance(cfg, dict) else None
    return dict(b) if isinstance(b, dict) else {}


def background_status(cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Each background job: on (runs the standard way), a short line of
    what it does now, and the profile's note when the profile limited
    it and the owner has not changed it since."""
    from krevon import host_profile, livetv_config, overnight
    if cfg is None:
        cfg = StationIO().load_main_config() or {}
    out: Dict[str, Any] = {}
    for key, (kind, paths) in _BACKGROUND.items():
        if key == "livetv":
            lt = livetv_config.load()
            light = all(lt.get(k) == v for k, v in
                        host_profile.LIGHT_LIVETV.items())
            n = lt.get("livetv_max_concurrent_channels")
            now = (f"{n} channel{'' if n == 1 else 's'} at a time, "
                   f"{lt.get('livetv_video_width')}x"
                   f"{lt.get('livetv_video_height')}")
            on = not light
        elif key == "subtitle_ocr":
            on = _block(cfg, key).get("enabled", True) is not False
            now = "On" if on else "Off"
            if on:
                # Switched on but unable to run: say why. Off is just off.
                from krevon import subtitle_ocr
                why = subtitle_ocr.unavailable_reason()
                if why:
                    now = f"Not available: {why}"
        else:
            window = overnight.describe(_block(cfg, key))
            on = window is None
            now = "Any time" if on else f"Overnight only, {window}"
        out[key] = {"on": on, "now": now,
                    "profile_note": None if on else
                    host_profile.note(cfg, kind, paths)}
    return out


class BackgroundUpdate(BaseModel):
    livetv: bool | None = None
    subtitle_ocr: bool | None = None
    media_segments: bool | None = None
    content_verify: bool | None = None
    chapter_detection: bool | None = None


@router.get("/background")
def get_background() -> Dict[str, Any]:
    return {"ok": True, "background": background_status()}


@router.put(
    "/background",
    dependencies=[Depends(require_capability("system.features"))],
)
def put_background(body: BackgroundUpdate) -> Dict[str, Any]:
    from krevon import host_profile, livetv_config
    upd = body.model_dump(exclude_none=True)
    if not upd:
        return {"ok": True, "background": background_status(),
                "changed": []}
    # Live TV goes through its own settings writer: it checks the values
    # and reloads the broadcaster's settings.
    if "livetv" in upd:
        try:
            livetv_config.save(dict(host_profile.STANDARD_LIVETV
                                    if upd["livetv"]
                                    else host_profile.LIGHT_LIVETV))
        except (OSError, ValueError) as e:
            raise HTTPException(status_code=500,
                                detail=f"failed to save Live TV settings: {e}")

    def _apply(cfg: Dict[str, Any]) -> None:
        for key, on in upd.items():
            if key == "subtitle_ocr":
                blk = _block(cfg, key)
                blk["enabled"] = bool(on)
                cfg[key] = blk
            elif key != "livetv":
                blk = _block(cfg, key)
                blk["overnight_only"] = not on
                cfg[key] = blk
            host_profile.forget(cfg, _BACKGROUND[key][1])

    try:
        StationIO().update_main_config(_apply)
    except OSError as e:
        raise HTTPException(status_code=500,
                            detail=f"failed to write main_config.json: {e}")
    _log.info("background work settings updated: %s", upd)
    return {"ok": True, "background": background_status(),
            "changed": sorted(upd)}


@router.put("/features",
            dependencies=[Depends(require_capability("system.features"))])
async def put_features(body: FeaturesUpdate) -> Dict[str, Any]:
    # Merge: start from current, apply only the fields the user set.
    current = _current_features()
    update_payload = body.model_dump(exclude_none=True)
    if not update_payload:
        return {"ok": True, "features": current, "changed": []}

    new = dict(current)
    changed = []
    for k, v in update_payload.items():
        if k in current and isinstance(v, bool) and current.get(k) != v:
            new[k] = v
            changed.append(k)

    if not changed:
        return {"ok": True, "features": current, "changed": []}

    # Atomic write to main_config.json via the shared
    # update_main_config helper — process-wide lock + tempfile.mkstemp
    # so concurrent writers from other endpoints (weather, adult,
    # library, etc.) can't clobber each other. Replaces the open-coded
    # `.tmp` clobber pattern that was originally introduced for this
    # endpoint and that review P2-02 (4150bdd) only partially fixed.
    # (Code review 2026-05-13 P1 #27.)
    sio = StationIO()
    try:
        def _apply(cfg: Dict[str, Any]) -> None:
            # Keys in the file that this install does not know (an
            # add-on's switch on a box without the add-on) stay as
            # written; only the known ones are rewritten.
            kept = cfg.get("features")
            merged = dict(kept) if isinstance(kept, dict) else {}
            merged.update(new)
            cfg["features"] = merged
        sio.update_main_config(_apply)
    except OSError as e:
        raise HTTPException(
            status_code=500,
            detail=f"failed to write main_config.json: {e}",
        )

    # Reload so the per-station hidden overrides take effect right
    # away — no server restart required. Off the event loop so a
    # heavy reload (hundreds of stations) doesn't stall every other
    # in-flight HTTP request.
    import asyncio as _asyncio
    try:
        await _asyncio.to_thread(StationManager()._reload_stations)
    except Exception as e:  # noqa: BLE001
        _log.warning("StationManager reload after features save failed: %s", e)

    _log.info("features updated: %s", changed)
    return {"ok": True, "features": new, "changed": changed}


# ----------------------------------------------------------------------
# Scheduling system settings (Phase 6a §11 LOCKED 2026-05-10).
# Currently exposes the global fallback content tag UUID. Per-station
# overrides live on station_conf and are configured via the Station
# edit page (separate API).
# ----------------------------------------------------------------------


class SchedulingUpdate(BaseModel):
    """Patch shape — every field optional. Setting fallback_tag_id to
    the empty string clears the global fallback (off-air becomes the
    fallback again, legacy behavior)."""
    fallback_tag_id: str | None = None


@router.get("/scheduling")
def get_scheduling() -> Dict[str, Any]:
    """Return the global scheduling settings. Today: just
    fallback_tag_id (the system-wide default fallback content tag
    used by the V2 generator when a cell would otherwise emit
    unauthored off-air)."""
    sio = StationIO()
    cfg = sio.load_main_config() or {}
    fb = cfg.get("fallback_tag_id") if isinstance(cfg, dict) else None
    return {
        "ok": True,
        "scheduling": {
            "fallback_tag_id": fb if isinstance(fb, str) and fb else None,
        },
    }


@router.put(
    "/scheduling",
    dependencies=[Depends(require_capability("system.features"))],
)
async def put_scheduling(body: SchedulingUpdate) -> Dict[str, Any]:
    """Update global scheduling settings. Only fields explicitly
    present in the body are touched. Atomic write to
    main_config.json + StationManager reload so the next regen
    sees the new value without a server restart.
    """
    sio = StationIO()
    payload = body.model_dump(exclude_unset=True)
    changed: list = []
    final_fallback: Any = None

    def _apply(cfg: Dict[str, Any]) -> None:
        nonlocal final_fallback
        if "fallback_tag_id" in payload:
            v = payload["fallback_tag_id"]
            # Treat empty string / null both as "clear the setting".
            if v in (None, ""):
                if "fallback_tag_id" in cfg:
                    del cfg["fallback_tag_id"]
                    changed.append("fallback_tag_id")
            else:
                v = str(v).strip()
                if cfg.get("fallback_tag_id") != v:
                    cfg["fallback_tag_id"] = v
                    changed.append("fallback_tag_id")
        final_fallback = cfg.get("fallback_tag_id")

    # Route through StationIO.update_main_config — process-wide
    # RLock + tempfile.mkstemp + atomic os.replace. Closes the
    # open-coded .tmp clobber pattern this endpoint had (second
    # review 2026-05-13).
    try:
        sio.update_main_config(_apply)
    except OSError as e:
        raise HTTPException(
            status_code=500,
            detail=f"failed to write main_config.json: {e}",
        )

    if not changed:
        return {
            "ok": True,
            "scheduling": {
                "fallback_tag_id": final_fallback,
            },
            "changed": [],
        }

    import asyncio as _asyncio
    try:
        await _asyncio.to_thread(StationManager()._reload_stations)
    except Exception as e:  # noqa: BLE001
        _log.warning(
            "StationManager reload after scheduling save failed: %s", e,
        )

    _log.info("scheduling settings updated: %s", changed)
    return {
        "ok": True,
        "scheduling": {
            "fallback_tag_id": final_fallback,
        },
        "changed": changed,
    }


# ----------------------------------------------------------------------
# Subtitle fetch settings (OpenSubtitles). The owner signs in with their
# own OpenSubtitles account (its tier governs the download quota); the
# Api-Key is Krevon's (subtitle_fetch.APP_API_KEY) unless they entered
# their own. "opensubtitles_api_key" in the loaded config is the key to
# send; "own_api_key" is what the owner entered.
# enabled / languages / username live in main_config["subtitles"]; the
# Api-Key and password live in runtime/secrets.json (secrets_store) and
# are write-only over the API: GET reports whether each is set, never
# the value. Values left in main_config by an older version are moved
# across the first time they are read.
# ----------------------------------------------------------------------

_SUB_DEFAULTS: Dict[str, Any] = {
    "enabled": False,
    "languages": ["en"],
    "opensubtitles_api_key": "",
    "opensubtitles_username": "",
    "opensubtitles_password": "",
}


def load_subtitles_config() -> Dict[str, Any]:
    """Effective subtitles config block (defaults merged). Internal —
    includes the secrets so the fetch endpoints can use them."""
    sio = StationIO()
    cfg = sio.load_main_config() or {}
    raw = cfg.get("subtitles") if isinstance(cfg, dict) else None
    out = dict(_SUB_DEFAULTS)
    if isinstance(raw, dict):
        if isinstance(raw.get("languages"), list):
            langs = [str(x).strip() for x in raw["languages"]
                     if str(x).strip()]
            out["languages"] = langs or ["en"]
        out["enabled"] = bool(raw.get("enabled", False))
        if isinstance(raw.get("opensubtitles_username"), str):
            out["opensubtitles_username"] = raw["opensubtitles_username"]
    from krevon import secrets_store
    legacy = {k: raw[k] for k in ("opensubtitles_api_key", "opensubtitles_password")
              if isinstance(raw, dict) and isinstance(raw.get(k), str) and raw[k].strip()}
    if legacy:
        # One-time move out of main_config (secrets win if both exist).
        try:
            have = secrets_store.get_opensubtitles_secrets()
            secrets_store.set_opensubtitles_secrets(
                api_key=None if have["api_key"] else legacy.get("opensubtitles_api_key"),
                password=None if have["password"] else legacy.get("opensubtitles_password"))

            def _strip(cfg):
                block = cfg.get("subtitles")
                if isinstance(block, dict):
                    block.pop("opensubtitles_api_key", None)
                    block.pop("opensubtitles_password", None)
            sio.update_main_config(_strip)
            _log.info("OpenSubtitles Api-Key/password moved from "
                      "main_config.json to the secrets store")
        except Exception as e:  # noqa: BLE001
            # Couldn't move them: keep working from the old place.
            _log.info("could not move OpenSubtitles secrets: %s", e)
            return _with_api_key(out, legacy.get("opensubtitles_api_key", ""),
                                 legacy.get("opensubtitles_password", ""))
    stored = secrets_store.get_opensubtitles_secrets()
    return _with_api_key(out, stored["api_key"], stored["password"])


def _with_api_key(out: Dict[str, Any], own_key: str, password: str) -> Dict[str, Any]:
    from krevon.subtitle_fetch import api_key_for
    out["own_api_key"] = own_key or ""
    out["opensubtitles_api_key"] = api_key_for(own_key)
    out["opensubtitles_password"] = password or ""
    return out


def _app_key_built_in() -> bool:
    from krevon.subtitle_fetch import APP_API_KEY
    return bool(APP_API_KEY)


class SubtitlesUpdate(BaseModel):
    enabled: bool | None = None
    languages: list[str] | None = None
    opensubtitles_api_key: str | None = None
    opensubtitles_username: str | None = None
    opensubtitles_password: str | None = None


def _subtitles_problem(c: Dict[str, Any]) -> Optional[str]:
    from krevon.subtitle_fetch import config_problem
    try:
        return config_problem(c.get("opensubtitles_api_key") or "",
                              c.get("opensubtitles_username") or "",
                              c.get("opensubtitles_password") or "")
    except Exception:  # noqa: BLE001
        return None


@router.get("/subtitles")
def get_subtitles() -> Dict[str, Any]:
    c = load_subtitles_config()
    return {
        "ok": True,
        "subtitles": {
            "enabled": c["enabled"],
            "languages": c["languages"],
            "opensubtitles_username": c["opensubtitles_username"],
            # Never echo secrets — just whether they're set.
            "api_key_set": bool(c["own_api_key"]),
            "app_key": _app_key_built_in(),
            "password_set": bool(c["opensubtitles_password"]),
            "problem": _subtitles_problem(c),
        },
    }


@router.put(
    "/subtitles",
    dependencies=[Depends(require_capability("system.features"))],
)
def put_subtitles(body: SubtitlesUpdate) -> Dict[str, Any]:
    cur = load_subtitles_config()
    upd = body.model_dump(exclude_none=True)
    new = dict(cur)
    if "enabled" in upd:
        new["enabled"] = bool(upd["enabled"])
    if "languages" in upd:
        langs = [str(x).strip() for x in (upd["languages"] or [])
                 if str(x).strip()]
        # Constrain to clean lang tags (same shape the sidecar
        # matcher accepts: alphanum/_/-, e.g. en, es, pt-BR).
        import re as _re
        for lg in langs:
            if not _re.match(r"^[a-zA-Z0-9_-]{1,16}$", lg):
                raise HTTPException(status_code=400,
                                    detail=f"bad language tag {lg!r}")
        new["languages"] = langs or ["en"]
    for k in ("opensubtitles_api_key", "opensubtitles_username",
              "opensubtitles_password"):
        if k in upd:
            new[k] = str(upd[k]).strip()
    if "opensubtitles_api_key" in upd:
        _with_api_key(new, new["opensubtitles_api_key"], new["opensubtitles_password"])

    sio = StationIO()
    try:
        from krevon import secrets_store
        secrets_store.set_opensubtitles_secrets(
            api_key=new["own_api_key"] if "opensubtitles_api_key" in upd else None,
            password=new["opensubtitles_password"] if "opensubtitles_password" in upd else None)
        # Only the non-secret settings go into main_config.
        public = {"enabled": new["enabled"], "languages": new["languages"],
                  "opensubtitles_username": new["opensubtitles_username"]}
        sio.update_main_config(
            lambda cfg: cfg.__setitem__("subtitles", public))
    except OSError as e:
        raise HTTPException(
            status_code=500,
            detail=f"failed to write main_config.json: {e}")
    _log.info("subtitles settings updated (enabled=%s langs=%s)",
              new["enabled"], new["languages"])
    return {
        "ok": True,
        "subtitles": {
            "enabled": new["enabled"],
            "languages": new["languages"],
            "opensubtitles_username": new["opensubtitles_username"],
            "api_key_set": bool(new["own_api_key"]),
            "app_key": _app_key_built_in(),
            "password_set": bool(new["opensubtitles_password"]),
            "problem": _subtitles_problem(new),
        },
    }


# ----------------------------------------------------------------------
# Local LLM optional modules (2026-09-28) — Whisper transcription +
# LLM break judgment. Tiering doctrine: chromaprint fingerprinting is
# CORE; these are optional layers (the LLM depends on transcripts).
# The agents re-read main_config every tick, so a toggle takes effect
# within ~30s with no restart. GET also reports live status so the
# card can show progress and whether the pieces are actually present
# (faster-whisper installed / Ollama endpoint reachable).
# ----------------------------------------------------------------------


class LocalAIUpdate(BaseModel):
    transcripts_enabled: bool | None = None
    break_judge_enabled: bool | None = None
    # The Ollama address and model every local-LLM job uses ("" = the
    # default). Set here so the Mac and Windows server apps never need
    # main_config.json edited by hand (2026-12-02).
    llm_endpoint: str | None = None
    llm_model: str | None = None


class LocalAITest(BaseModel):
    endpoint: str | None = None
    model: str | None = None


def _ollama_check(endpoint: str, model: str) -> Dict[str, Any]:
    """Does Ollama answer at `endpoint`, and does it have `model`?"""
    import json as _json
    import urllib.request as _ur
    out = {"endpoint": endpoint, "model": model, "endpoint_up": False,
           "model_present": False, "version": None, "models": []}
    base = endpoint.rstrip("/")

    class _NoRedirect(_ur.HTTPRedirectHandler):
        # Ollama answers in place; a redirect elsewhere is not followed.
        def redirect_request(self, *args, **kwargs):  # noqa: D401
            return None

    opener = _ur.build_opener(_NoRedirect)
    try:
        with opener.open(base + "/api/version", timeout=3) as resp:
            out["version"] = _json.loads(resp.read().decode("utf-8")).get("version")
        out["endpoint_up"] = True
        with opener.open(base + "/api/tags", timeout=5) as resp:
            names = [m.get("name") for m in
                     (_json.loads(resp.read().decode("utf-8")).get("models") or [])]
        out["models"] = [n for n in names if n]
        want = model if ":" in model else model + ":latest"
        out["model_present"] = model in out["models"] or want in out["models"]
    except Exception:  # noqa: BLE001
        pass
    return out


# Addresses a test of a typed Ollama address never reaches: cloud
# metadata services (they hand out credentials) and link-local ranges.
_METADATA_HOSTS = frozenset({
    "metadata", "metadata.google.internal", "instance-data",
    "instance-data.ec2.internal",
})
_METADATA_IPS = frozenset({"169.254.169.254", "fd00:ec2::254", "100.64.0.1"})


def _host_addresses(host: str, port: Optional[int]) -> list:
    """The IP addresses `host` stands for (itself when it is one); [] when
    it does not resolve."""
    import ipaddress
    import socket
    try:
        return [ipaddress.ip_address(host)]
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(host, port or 80, proto=socket.IPPROTO_TCP)
    except (OSError, UnicodeError):
        return []
    out = []
    for info in infos:
        try:
            out.append(ipaddress.ip_address(str(info[4][0]).split("%", 1)[0]))
        except ValueError:
            continue
    return out


def _is_loopback_endpoint(endpoint: str) -> bool:
    """Is `endpoint` (an http address) on this computer?"""
    from urllib.parse import urlsplit
    try:
        parts = urlsplit(endpoint or "")
        host = (parts.hostname or "").lower()
        port = parts.port
    except ValueError:
        return False
    if not host:
        return False
    if host == "localhost":
        return True
    addrs = _host_addresses(host, port)
    return bool(addrs) and all(a.is_loopback for a in addrs)


def _llm_test_refusal(endpoint: str, in_use: str) -> Optional[str]:
    """Why a typed Ollama address may not be tried, or None. Only http(s);
    never a link-local or cloud-metadata address; this computer's own
    loopback only when the address in use is on this computer too."""
    from urllib.parse import urlsplit
    need_http = ("The Ollama address starts with http:// "
                 "(for example http://127.0.0.1:11434).")
    try:
        parts = urlsplit(endpoint)
        port = parts.port
    except ValueError:
        return need_http
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        return need_http
    host = parts.hostname.lower().rstrip(".")
    not_ai = "That address cannot be a local LLM server."
    if host in _METADATA_HOSTS:
        return not_ai
    for ip in _host_addresses(host, port):
        mapped = getattr(ip, "ipv4_mapped", None)
        if mapped is not None:
            ip = mapped
        if (ip.is_link_local or ip.is_unspecified or ip.is_multicast
                or str(ip) in _METADATA_IPS):
            return not_ai
        if ip.is_loopback and not _is_loopback_endpoint(in_use):
            return ("Only the local LLM address already in use may be on "
                    "this computer.")
    return None


def _localai_status() -> Dict[str, Any]:
    import importlib.util
    import json as _json
    import urllib.request as _ur

    sio = StationIO()
    cfg = sio.load_main_config() or {}
    tr = cfg.get("transcripts") if isinstance(cfg, dict) else None
    bj = cfg.get("break_judge") if isinstance(cfg, dict) else None
    tr = tr if isinstance(tr, dict) else {}
    bj = bj if isinstance(bj, dict) else {}

    whisper_installed = (
        importlib.util.find_spec("faster_whisper") is not None)

    transcribed = pending = judged = verdicts = 0
    try:
        from krevon.db_util import connect_db
        from krevon.library_io import LibraryIO
        conn = connect_db(LibraryIO().db_path)
        try:
            transcribed = conn.execute(
                "SELECT COUNT(*) FROM transcripts_index "
                "WHERE status='ok'").fetchone()[0]
            pending = conn.execute(
                "SELECT COUNT(*) FROM library_entries WHERE "
                "category='shows' AND uuid IS NOT NULL AND realpath "
                "NOT IN (SELECT path FROM transcripts_index)"
            ).fetchone()[0]
        except Exception:  # noqa: BLE001 — fresh install, no table yet
            pass
        try:
            judged = conn.execute(
                "SELECT COUNT(*) FROM break_judge_ledger").fetchone()[0]
            verdicts = conn.execute(
                "SELECT COUNT(*) FROM break_judgments").fetchone()[0]
        except Exception:  # noqa: BLE001
            pass
        conn.close()
    except Exception:  # noqa: BLE001
        pass

    from krevon import break_judge as _bjm
    endpoint, model = _bjm.llm_settings(cfg if isinstance(cfg, dict) else {})
    check = _ollama_check(endpoint, model)
    endpoint_up = check["endpoint_up"]

    try:
        from krevon import queue_watch
        standing_still = queue_watch.stalled()
    except Exception:  # noqa: BLE001
        standing_still = []

    from krevon import host_profile
    return {
        "standing_still": standing_still,
        "transcripts": {
            "enabled": bool(tr.get("enabled", True)),
            "installed": whisper_installed,
            "transcribed": transcribed,
            "pending": pending,
            # Set when a small server's first setup switched them off.
            "profile_note": host_profile.note(
                cfg if isinstance(cfg, dict) else {}, "off",
                ("transcripts.enabled",)),
        },
        "break_judge": {
            "enabled": bool(bj.get("enabled", True)),
            "endpoint": endpoint,
            "endpoint_up": endpoint_up,
            "model": model,
            "model_present": check["model_present"],
            # What is set in main_config ("" = the default), for the form.
            "endpoint_set": str(bj.get("endpoint") or ""),
            "model_set": str(bj.get("model") or ""),
            "default_endpoint": _bjm.OLLAMA_URL,
            "default_model": _bjm.MODEL,
            "judged_episodes": judged,
            "verdicts": verdicts,
        },
    }


@router.post(
    "/localai/test",
    dependencies=[Depends(require_capability("system.features"))],
)
def test_localai(body: LocalAITest) -> Dict[str, Any]:
    """Try an Ollama address and model before saving them (empty: the
    ones in use)."""
    from krevon import break_judge as _bjm
    in_use, model = _bjm.llm_settings()
    typed = (body.endpoint or "").strip()
    if typed:
        refusal = _llm_test_refusal(typed, in_use)
        if refusal:
            raise HTTPException(status_code=400, detail=refusal)
    endpoint = typed or in_use
    model = (body.model or "").strip() or model
    return {"ok": True, "check": _ollama_check(endpoint, model)}


@router.get("/localai")
def get_localai() -> Dict[str, Any]:
    return {"ok": True, "localai": _localai_status()}


@router.put(
    "/localai",
    dependencies=[Depends(require_capability("system.features"))],
)
def put_localai(body: LocalAIUpdate) -> Dict[str, Any]:
    upd = body.model_dump(exclude_none=True)
    changed = []
    ep = (upd.get("llm_endpoint") or "").strip()
    if ep and not ep.lower().startswith(("http://", "https://")):
        raise HTTPException(status_code=400,
                            detail="The Ollama address starts with http:// "
                                   "(for example http://127.0.0.1:11434).")

    def _apply(cfg: Dict[str, Any]) -> None:
        if "transcripts_enabled" in upd:
            blk = cfg.get("transcripts")
            blk = blk if isinstance(blk, dict) else {}
            blk["enabled"] = bool(upd["transcripts_enabled"])
            cfg["transcripts"] = blk
            from krevon import host_profile
            host_profile.forget(cfg, ("transcripts.enabled",))
        if "break_judge_enabled" in upd:
            blk = cfg.get("break_judge")
            blk = blk if isinstance(blk, dict) else {}
            blk["enabled"] = bool(upd["break_judge_enabled"])
            cfg["break_judge"] = blk
        for field, key in (("llm_endpoint", "endpoint"), ("llm_model", "model")):
            if field in upd:
                blk = cfg.get("break_judge")
                blk = blk if isinstance(blk, dict) else {}
                value = upd[field].strip()
                if value:
                    blk[key] = value
                else:
                    blk.pop(key, None)
                cfg["break_judge"] = blk

    if upd:
        sio = StationIO()
        try:
            sio.update_main_config(_apply)
        except OSError as e:
            raise HTTPException(
                status_code=500,
                detail=f"failed to write main_config.json: {e}")
        changed = sorted(upd.keys())
        _log.info("local LLM settings updated: %s", upd)

    return {"ok": True, "localai": _localai_status(),
            "changed": changed}
