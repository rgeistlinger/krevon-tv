"""Pydantic v2 schema for confs/main_config.json.

This is the single source of truth for every configuration key the
main_config file supports, its type, its default value, and any
validation rules. ``StationManager.load_main_config`` feeds the raw
JSON dict through ``MainConfig.model_validate()`` and then calls
``to_server_conf()`` to produce the ``server_conf`` dict the rest
of the codebase reads from.

Adding a new config key
-----------------------
1. Add a field to ``MainConfig`` with its type and default.
2. That's it. No whitelist to extend, no manual copy loop, no
   test to update. The field will automatically be accepted from
   the JSON file, validated, defaulted if absent, and passed
   through to ``server_conf``.

Unknown keys
------------
``model_config = ConfigDict(extra="allow")`` means unknown keys
in the JSON file do NOT cause a validation error — they are stored
in ``model_extra`` so we can log a WARNING about each one (same
behavior as the manual whitelist loop this replaces). Keys starting
with ``_`` are silently ignored (the README / pseudo-comment
convention).

Structured fields
-----------------
``title_patterns`` and ``day_parts`` have sub-models with their
own validators. ``to_server_conf()`` converts them into the shapes
downstream code expects (list-of-tuples for title_patterns,
dict-of-ranges for day_parts).
"""

from __future__ import annotations

import logging
import os
import re
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

_log = logging.getLogger("Krevon.config")


# -----------------------------------------------------------------------
# Sub-models
# -----------------------------------------------------------------------


class TitlePattern(BaseModel):
    """A custom regex pattern for normalizing video titles.

    The ``pattern`` field must be a valid Python regex. The ``group``
    field selects which capture group to extract as the title.
    """

    pattern: str
    group: int
    description: str = ""

    @field_validator("pattern")
    @classmethod
    def pattern_must_compile(cls, v: str) -> str:
        try:
            re.compile(v)
        except re.error as e:
            raise ValueError(f"Invalid regex: {e}") from e
        return v


class DayPart(BaseModel):
    """A named block of hours in the schedule day.

    ``start_hour`` and ``end_hour`` are 0-23. When ``end_hour`` is
    less than ``start_hour`` the range wraps through midnight (e.g.
    ``start_hour=22, end_hour=2`` covers hours 22, 23, 0, 1, 2).
    """

    start_hour: int
    end_hour: int

    @field_validator("start_hour", "end_hour")
    @classmethod
    def hour_in_range(cls, v: int) -> int:
        if not 0 <= v <= 23:
            raise ValueError(f"Hour must be 0-23, got {v}")
        return v

    def to_range(self) -> list:
        """Convert to the list-of-hours shape ``get_day_parts()`` returns.

        Always returns a list (not a range object) because day_parts
        is exposed via the /stations/server-info HTTP endpoint and
        Python range objects are not JSON-serializable — FastAPI's
        jsonable_encoder fails on them with "cannot convert dictionary
        update sequence element #0 to a sequence" + "vars() argument
        must have __dict__ attribute".

        Internal callers use day_parts only as `hour in day_parts[name]`
        which works identically for lists and ranges.
        """
        if self.end_hour > self.start_hour:
            return list(range(self.start_hour, self.end_hour))
        # Wraps midnight — build explicit list.
        hours: list[int] = []
        hour = self.start_hour
        while hour <= 23:
            hours.append(hour)
            hour += 1
        hour = 0
        while hour <= self.end_hour:
            hours.append(hour)
            hour += 1
        return hours


# -----------------------------------------------------------------------
# Main model
# -----------------------------------------------------------------------

def _default_date_time_format() -> str:
    """Read the KREVON_TS environment variable, falling back to ISO 8601."""
    return os.environ.get("KREVON_TS", "%Y-%m-%dT%H:%M:%S")


# Keys older versions wrote that nothing reads. They are not settings,
# so they are not fields — but a config that still carries one must
# load without an "unknown key" warning.
#   time_zone  — the setup wizard asked for a time zone and stored it
#                here; the zone that takes effect has always been the
#                TZ environment variable (the wizard now shows that).
#   kiosk_mode — the player wizard's "Kiosk mode + autostart" switch,
#                which the Linux player never acted on.
RETIRED_KEYS = frozenset({"time_zone", "kiosk_mode"})

# The built-in feature switches and what each is while the config never
# mentions it. Add-ons add their own (krevon/addons.py).
CORE_FEATURE_DEFAULTS = {
    "ppv": True, "games": True, "music": True, "tvshows": True,
    "loudness": True, "commercial_era_match": True, "legacy_grid": True,
    "studio": True,
}

_unknown_feature_keys_noted: set = set()


def _note_unknown_feature_keys(keys) -> None:
    """One INFO line per process for feature switches this install does
    not know. Not a warning: a config that outlives an add-on (or is
    shared with a box that has one) is a normal thing to have."""
    new = sorted(str(k) for k in keys
                 if not str(k).startswith("_")
                 and str(k) not in _unknown_feature_keys_noted)
    if not new:
        return
    _unknown_feature_keys_noted.update(new)
    _log.info("main_config.json: features has %s this install does not "
              "know (%s) — left as written and ignored. A switch like "
              "this usually belongs to an add-on that is not installed "
              "here.", "a switch" if len(new) == 1 else "switches",
              ", ".join(new))


class MainConfig(BaseModel):
    """Schema for confs/main_config.json.

    Every field has a sensible default so a completely empty file
    (or no file at all) produces a valid, runnable configuration.
    """

    model_config = ConfigDict(
        # Allow unknown keys so we can warn about them instead of
        # crashing. The extra keys land in self.model_extra.
        extra="allow",
        # Don't strip whitespace from strings — some fields like
        # date_time_format are format strings where spaces matter.
        str_strip_whitespace=False,
    )

    # -- Simple copy-through keys --

    channel_socket: str = "runtime/channel.socket"
    status_socket: str = "runtime/play_status.socket"
    # No reader today (the guide window that used it is gone); kept so
    # configs that carry it — "12h", "24h" or a strftime pattern — load.
    time_format: str = "24h"
    date_time_format: str = ""  # empty triggers env-var fallback in to_server_conf
    start_mpv: bool = True
    db_path: str = "runtime/krevon_fluid.db"
    server_host: str = "0.0.0.0"
    server_port: int = 7979
    normalize_titles: bool = True
    tmdb_api_key: str = ""
    # False skips TMDB enrichment even when a key is present (catalog +
    # library_enrich). Read since the first TMDB pass but never declared
    # here, so setting it false was ignored.
    tmdb_enabled: bool = True
    # TheTVDB key — legacy fallback for episode-title matching, like
    # tmdb_api_key. KREVON_TVDB_API_KEY or the key saved on the API Keys
    # page (runtime/secrets.json) wins.
    tvdb_api_key: str = ""
    # IMVDb (imvdb.com) app key for music-video info enrichment — director,
    # video year, canonical artist/song. Operator registers a free app key
    # and pastes it here. Empty = music-video enrichment falls back to
    # MusicBrainz-only (album/label/year, no director).
    imvdb_api_key: str = ""
    # Discogs (discogs.com) personal access token — PRIMARY album + label
    # source for music-video info enrichment (MusicBrainz is the fallback).
    # Operator registers a free token and pastes it via the portal. Empty =
    # album/label come from MusicBrainz only (lower coverage from the NAS).
    discogs_token: str = ""
    recall_last_channel: bool = True
    # No longer read: the agent it configured never ran on the server and
    # was removed (2026-11-28; Auto-Extend keeps schedules filled). Kept so
    # a main_config.json that still carries it loads without a warning.
    schedule_agent: Optional[Dict[str, Any]] = None
    # Subtitle fetch (OpenSubtitles). Operator supplies their own
    # account + Api-Key (their subscription governs the quota).
    # Shape: {enabled: bool, languages: [str],
    #         opensubtitles_username: str}. The Api-Key and password
    # are in runtime/secrets.json (secrets_store), not here.
    # Permissive dict — the /system/subtitles API validates.
    subtitles: Optional[Dict[str, Any]] = None
    video_seek_timeout: int = 10
    bonjour_name: Optional[str] = None
    # Hardware video decoding on a Linux player (libmpv's `hwdec`).
    # "no" = software (the default, as always); "auto-safe" lets mpv use
    # the GPU (VA-API on the Intel boxes — under Qt's render path that
    # is the vaapi-copy mode) and fall back to software for anything the
    # hardware can't do. Per box (2026-11-23, a Linux player first).
    player_hwdec: str = "no"
    # A Linux TV updates itself to its server's version at night (03:00-05:00)
    # unless this is false; Settings → Software Update has Update now and
    # this switch (krevon/player_update.py, 2026-11-30).
    player_auto_update: bool = True
    # The "your server has an update" card in this TV's Guide and Settings
    # (krevon/qt/server_notice.py, 2026-11-30); Settings → Software Update
    # has the switch.
    server_update_notices: bool = True
    bonjour_enabled: bool = True
    # Per-box kill switch for the cross-channel severe-weather
    # interrupt popup (master-driven NWS alerts). Default True =
    # fleet behaves as before. Set false in a single box's
    # confs/main_config.json to suppress the banner on that player
    # only — e.g. a TV with no remote yet, so the user can't dismiss
    # it. Read by player.py `_wx_alerts_enabled()`. Reversible.
    weather_alert_enabled: bool = True
    # Krevon Weather (Channel 2) config block — location, units, ticker,
    # provider settings. Read + written by krevon/server/api/weather.py
    # (cfg["weather"]). Permissive dict; that API owns its validation.
    # Declared here so schema validation doesn't warn "unknown key
    # 'weather'" on every StationManager load.
    weather: Optional[Dict[str, Any]] = None
    # Names besides IP addresses / .local names this install answers to —
    # a tunnel or reverse-proxy hostname like "tv.example.com". Requests
    # addressed to any other name are refused (krevon/request_trust.py).
    # Signing in at a name, or a paired TV using it, adds it automatically.
    trusted_hosts: List[str] = []
    # Master: TVs must be paired (approved on the Clients page) before
    # they may download the database, the configs or the library key.
    # Leave on. Off exists for upgrading a running household: turn it
    # off, pair every TV, turn it back on.
    require_paired_players: bool = True
    # Upgrade aid: log what the page-origin / host-name checks WOULD
    # refuse instead of refusing it (krevon/request_trust.py). Off = enforce.
    request_guard_report_only: bool = False
    # Adult Channels feature.
    # Empty string = feature OFF (no admin can access /static/adult.html
    # without first setting a PIN via the page's first-visit setup
    # form). Once set, every visit to /static/adult.html requires the
    # 4-digit PIN. See docs/Krevon-Adult-Channels-Kickoff.md.
    adult_pin: str = ""
    # Visibility toggle for adult-loop stations on the regular admin
    # surfaces (Stations admin page + on-TV channel guide). Default
    # OFF: adult-loop stations are hidden everywhere except the gated
    # /static/adult.html. Admin can flip on inside the gated page if
    # they want adult stations to show in the regular Stations admin
    # / channel-up-down nav. Direct-tune always works either way.
    adult_show_in_main_admin: bool = False
    standby_image: str = "runtime/standby.png"
    backup_retention_count: int = 5
    ppv_credits_per_week: int = 5
    ppv_refund_grace_seconds: int = 600
    # Toggle the credit ledger on/off. When false, try_purchase and
    # finalize_watch short-circuit without touching the DB — the user
    # can watch any PPV movie without debit. Admins flip this from the
    # PPV page header. Existing purchase rows are preserved so turning
    # credits back on restores the prior state.
    ppv_credits_enabled: bool = True

    # PPV browser-stream broadcaster config. Nested object — keys
    # managed by krevon/ppv_stream_config.py (admin form), shape read
    # by krevon/server/api/ppv.py::_broadcaster_config(). Schema is
    # validated lazily by ppv_stream_config.ALLOWED_KEYS; declaring
    # the field here just stops MainConfigSchema from logging it as
    # an "unknown key" on every boot.
    ppv_stream: Optional[Dict[str, Any]] = None

    # Local LLM optional modules (media_segments_and_local_ai plan).
    # Nested config blocks read by transcripts_agent (Whisper library
    # transcription) and break_judge_agent (LLM commercial-break
    # judgment) on every tick; the Features page toggles `enabled`
    # inside each, other tunables (batch/interval/model/endpoint) are
    # owned by the agents' defaults. Permissive dicts; declared here
    # so schema validation doesn't warn "unknown key" on every load.
    transcripts: Optional[Dict[str, Any]] = None
    break_judge: Optional[Dict[str, Any]] = None
    # subtitle_translate_agent (English subs for foreign-language shows).
    subtitle_translate: Optional[Dict[str, Any]] = None
    # content_verify_agent (transcript vs metadata episode check).
    content_verify: Optional[Dict[str, Any]] = None
    # incoming_agent (upload identification queue; see incoming.DEFAULTS).
    incoming: Optional[Dict[str, Any]] = None
    # library_health_agent (nightly audit + decode check; {"hour": 4}).
    library_health: Optional[Dict[str, Any]] = None
    # Four more agent blocks read straight from the file. They worked,
    # but were never declared here, so each one warned "unknown key" at
    # every start (release review 2026-11-28).
    # media_segments_agent (intro / credits detection).
    media_segments: Optional[Dict[str, Any]] = None
    # subtitle_ocr_agent (text from image-based subtitle tracks).
    subtitle_ocr: Optional[Dict[str, Any]] = None
    # tmdb_image_cache_agent (copies TMDB artwork to the master).
    tmdb_image_cache: Optional[Dict[str, Any]] = None
    # tmdb_refresh (fetches TMDB details again before they are six months
    # old, TMDB's limit; see tmdb_refresh.settings for the shape).
    tmdb_refresh: Optional[Dict[str, Any]] = None
    # music_video_enrich_agent (music-video details lookup).
    music_video_enrich: Optional[Dict[str, Any]] = None
    # Chapter detection after a library scan (library_agent). Today one
    # key: {"overnight_only": true} runs it only from 01:00 to 07:00
    # (krevon/overnight.py). KREVON_CHAPTER_AUTO_DETECT=0 still turns the
    # automatic pass off altogether.
    chapter_detection: Optional[Dict[str, Any]] = None
    # The host profile applied when this server was first set up
    # (krevon/host_profile.py): {"name": "light", "reasons": [...],
    # "settings": [...], "applied": "YYYY-MM-DD"}. Written once by the
    # setup wizard on a small server; a record, not a switch.
    profile: Optional[Dict[str, Any]] = None

    # Live TV (Browser channels) defaults. Independent of the PPV
    # broadcaster. See krevon/livetv_config.py for runtime use.
    # multi_aspect_default: when a Browser station has no per-station
    #   override, generate the multi-aspect (16:9 + 4:3) HLS variants
    #   instead of just 16:9.
    # subtitle_burn_in: hardcode subtitles into the encoded video for
    #   sources where the player can't render them on top.
    livetv_multi_aspect_default: bool = False
    livetv_subtitle_burn_in: bool = False
    # Encoded frame shape for stations with no livetv_aspect of their
    # own: "16_9" or "4_3". The broadcaster has always read this, but it
    # was not declared, so it never reached server_conf.
    livetv_default_aspect: str = "16_9"

    # Game Rentals credit ledger — separate pool from PPV (design
    # decision 2026-04-25). Same weekly-allowance + grace-window semantics;
    # default 10/week (vs PPV's 5).
    game_weekly_allowance: int = 10
    game_refund_grace_seconds: int = 600
    game_credits_enabled: bool = True

    # Game Rentals (M-GR-1+). Pre-allocated slot pool for the PPV-style
    # on-TV game rental flow. Defaults provision a Games browse channel
    # at ch 4 + 5 NES slots (401-405) + 5 SNES slots (406-410) on every
    # clean install — matches the Guide auto-bootstrap shape so users
    # never have to know rentals exist as a "feature flag." Add more
    # systems by extending the `systems` list in main_config.json (slot
    # bands assigned contiguously).
    #
    # Schema validated lazily by krevon/game_rentals_pool.py — bad
    # shapes log a warning + disable rather than crashing master.
    #
    # Keys:
    #   browse_channel        ch # for the "Games" web/browse channel
    #   slot_channel_base     first ch # in the rental slot pool
    #   max_slots_per_system  how many slots per system get pre-allocated
    #   systems               list of system slugs (nes, snes, …) to
    #                         provision slots for
    #
    # Total slots = len(systems) * max_slots_per_system. Last slot
    # must stay below ch 999 (sanity-checked at load).
    #
    # Always populated. Override individual keys in main_config.json
    # (e.g. systems list, channel numbers) to extend or relocate.
    # No opt-out via this field — turning rentals off is a future
    # admin-page toggle (decision deferred 2026-05-01); until that
    # ships, the system is on by default on every install.
    #
    # If an existing main_config.json has ``"games_rentals": null``
    # from a previous build (when this field was Optional), the
    # validator below replaces it with the default dict so the
    # bootstrap still runs.
    games_rentals: Dict[str, Any] = {
        "browse_channel": 4,
        "slot_channel_base": 401,
        "max_slots_per_system": 5,
        "systems": ["nes", "snes"],
    }

    @field_validator("games_rentals", mode="before")
    @classmethod
    def _games_rentals_default_on_null(cls, v: Any) -> Any:
        """Coerce explicit null + missing-key + non-dict shapes back
        to the populated default. Game rentals is always-on; users
        can't disable via main_config (deferred to a future admin
        toggle).
        """
        if v is None or not isinstance(v, dict):
            return {
                "browse_channel": 4,
                "slot_channel_base": 401,
                "max_slots_per_system": 5,
                "systems": ["nes", "snes"],
            }
        return v

    role: str = "standalone"  # "standalone" | "master" | "player"
    # When role == "player", master_url is the http(s) base URL of the
    # headless master server. Used to forward PPV credit writes and
    # any future player→master API calls.
    master_url: Optional[str] = None
    # When role == "player", master_db_path is the local filesystem
    # path to the master's authoritative SQLite DB (typically a
    # mounted NFS share). Used by /system/sync-from-master to
    # checkpoint master, copy this file, integrity-check, and swap
    # into place atomically. Default matches a Linux player's NFS mount
    # of the server's krevon/ share.
    master_db_path: str = "/mnt/krevon/runtime/krevon_fluid.db"
    # Minimum seconds between successful /system/sync-from-master
    # calls. Even with the per-call concurrency lock, doing rapid
    # back-to-back syncs while the player is actively reading the
    # live DB can leave its WAL/SHM state inconsistent and trigger
    # "database disk image is malformed" errors. This guard caps the
    # rate. 10 seconds is plenty for normal use (cron is hourly,
    # manual sync is occasional); raise it if your box is under
    # heavy read load.
    sync_min_interval_seconds: float = 10.0
    # Auto-sync interval (player only). When role == "player" and
    # master_url is set, the API process spins up an in-process
    # SyncAgent thread that calls /system/sync-from-master on this
    # cadence. 3600s (1 hour) matches the Linux players' cron entry and
    # the Mac player's SyncTimer. Set to 0 to disable auto-sync
    # (e.g. if you keep the cron entry instead). Minimum effective
    # interval is 60s; lower values are clamped up.
    sync_auto_interval_seconds: float = 3600.0

    # Master-Direct Media Streaming.
    #
    # Players resolve library paths to HTTP URLs against master's
    # `/media/stream/<path>` endpoint. mpv + the libretro pre-fetch
    # carry the shared-secret auth header `X-Krevon-Media-Auth`. There
    # is no local-mount fallback — masters are always reachable on
    # the LAN by definition (the whole player exists to consume them).
    #
    # NFS-mode was retired 2026-04-29: dual-mode complexity for a
    # path no one used in practice on the new build, see
    # `docs/Krevon-Master-Direct-Streaming-Kickoff.md` Phase 6.
    #
    # Cached shared secret fetched from master's /system/credentials/
    # media at startup. Persisted here so a master-down boot can still
    # play (the secret only rotates on demand). NEVER commit a real
    # secret to source control — it's bound to a specific master
    # instance and meaningless elsewhere.
    cached_media_secret: str = ""

    # First-Run Wizard project marker (decision 5 — strict-on-marker).
    # The wizard sets this to true when it writes the config so future
    # boots skip setup mode. krevon/setup_state.py auto-migrates existing
    # configs (with role + master_url present) to set this on first
    # encounter. Phase 4 of First-Run Wizard project, 2026-04-28.
    setup_complete: bool = False

    # Master-side feature toggles. Admin can disable a feature here to
    # hide it from the admin portal nav AND hide its associated channel(s)
    # from the channel guide on every player. The reserved channel slot
    # stays RESERVED (so no other station can claim that number); only
    # the per-station `hidden` flag flips. Re-enabling later restores the
    # channel + station state intact, no data loss.
    #
    # Default true for everything: existing installs upgrading shouldn't
    # silently lose features.
    #
    # Per-feature semantics:
    #   ppv     → channel 3 (PPV browse + active rentals)
    #   games   → channel 4 (Games browse) + the rental slot pool
    #   music   → all stations with network_type == "music"
    #   tvshows → channel 5 (TV Shows on-demand hub)
    #
    # When false, the corresponding bootstrap (or station_io load) marks
    # the relevant station(s) hidden=true. The guide builder, schedule
    # agents, programming overlay, and admin portal all skip hidden
    # stations — same code path that adult-loop stations already use
    # outside the gated /static/adult.html.
    features: Dict[str, bool] = Field(default={
        "ppv": True,
        "games": True,
        "music": True,
        # On-demand "system" channel (a web station the master provisions
        # at a reserved channel). Gating it hides its channel from the
        # guide + channel nav, same as ppv. Default on so upgrading
        # installs keep it.
        "tvshows": True,
        # Loudness leveling — gates the loudnorm audio filter on Live TV
        # browser channels + on-device TV players. Hides no channels.
        "loudness": True,
        # Era-matched commercials — house-wide default for the period-matched
        # ad picker (a 1985 show's breaks prefer 1980s ads). A station can
        # override with its own station_conf.commercial_era_match. Only affects
        # FUTURE generations; existing schedules keep their ads until they regen.
        "commercial_era_match": True,
        "legacy_grid": True,
        "studio": True,
        # Checked like a value from the file, so a config with no
        # "features" block also gets the switches of installed add-ons.
    }, validate_default=True)

    @field_validator("features", mode="before")
    @classmethod
    def _features_default_on_null(cls, v: Any) -> Any:
        """Coerce explicit null + missing-key + non-dict shapes back
        to the populated default. A switch an add-on registered is a
        known key like the built-in ones. Any other key is left out of
        the loaded settings (the file keeps it) and named once in the
        log at INFO — typically the switch of an add-on that is not
        installed on this box."""
        defaults = dict(CORE_FEATURE_DEFAULTS)
        try:
            from krevon import addons
            defaults.update(addons.registry().feature_defaults())
        except Exception:  # noqa: BLE001 — add-ons never stop a config load
            pass
        if v is None or not isinstance(v, dict):
            return defaults
        out = dict(defaults)
        for k in defaults:
            if k in v:
                out[k] = bool(v[k])
        _note_unknown_feature_keys(k for k in v if k not in defaults)
        return out

    # Live TV web-broadcast (Krevon master broadcaster, 2026-04-29).
    # When enabled, master serves per-channel HLS at /livetv/channel/{N}/
    # so any LAN client (browser, phone, tablet) can watch any channel
    # without that channel needing to be tuned on a physical TV.
    #
    # Architecture: on-demand ffmpeg per active channel. Encoder spawns
    # when the first viewer hits the manifest, stays alive while
    # viewers fetch, dies after `livetv_idle_timeout_seconds` of no
    # fetches. Filter graph normalizes every frame so the encoder
    # produces a continuous stream — show→commercial→show transitions
    # have ZERO HLS discontinuity tags, no glitches.
    #
    # Defaults tuned for the public-release baseline (Celeron J4125 /
    # similar, 4-core ~2GHz, no GPU). Bump higher on Xeon-class
    # masters; document recommended tiers in the install runbook.
    livetv_enabled: bool = True
    # Output resolution. 720p30 = ~30-40% of one core on J4125 for
    # libx264 ultrafast. 1080p30 ≈ 2x that cost. 540p30 ≈ half.
    livetv_video_width: int = 1280
    livetv_video_height: int = 720
    # 24fps default fits the retro-TV use case better than 30: most
    # film-sourced shows are 23.976 (clean fit), and 24 is a flat
    # 20% less encoder work than 30 (each frame is libx264's biggest
    # cost). Set this to 30 in main_config.json if you've got
    # NTSC-native (29.97) content where the decimation is more
    # noticeable than the CPU savings are useful.
    livetv_video_fps: int = 24
    livetv_video_bitrate_kbps: int = 2000
    livetv_audio_bitrate_kbps: int = 96
    # x264 preset trade-off (faster = more CPU savings, less
    # compression quality). "ultrafast" is the right pick for live
    # transcoding on weak boxes. Veryfast / faster / fast / medium
    # progressively trade CPU for quality if hardware permits.
    livetv_x264_preset: str = "ultrafast"
    # Encoder lingers this many seconds after the last viewer fetch
    # before SIGTERM. Lower = lower idle CPU but reconnects pay the
    # spin-up cost (~3-5s for the first segment to land).
    livetv_idle_timeout_seconds: int = 60
    # Master refuses to start the (N+1)th encoder past this cap.
    # Returns 503 "Too many active streams." Default 2 = J4125 budget.
    # Bump to 3-4 on Xeon D-class, 6+ on desktop-class CPUs.
    livetv_max_concurrent_channels: int = 2

    # Loudness leveling target. The on/off lives in the `features` dict
    # (features.loudness) so it's a house-wide flag alongside
    # ppv/games/music/disc; this is just the LUFS tuning knob. When the
    # feature is on, device players prepend a single-pass `loudnorm`
    # and the Live TV browser broadcaster a compressor + limiter with
    # its threshold 2 dB under this target (loudnorm mis-stamped audio
    # at file switches there — 2026-09-30), so a hot commercial is
    # pulled toward program loudness without clipping. The default
    # target -24 LUFS is the US broadcast / CALM Act (ATSC A/85)
    # standard. Non-destructive (playback-time filter; sources
    # untouched). See livetv_broadcaster.py.
    livetv_loudness_target_lufs: int = -24

    # Programming Overlay v1.5 — Universal Library
    #
    # Maps content category → directory to scan. The library scanner
    # walks each root, derives a tag from the immediate-subdirectory
    # name (e.g. shows root has Golden_Girls/, Cheers/ subdirs;
    # each subdir name becomes that subdir's items' derived_tag),
    # and writes one library_entries row per file. content_type is
    # determined by which root the file came from per the mapping
    # below.
    #
    # Standard stations consume from the library at schedule-
    # generation time when their `uses_library` flag is true. Web
    # stations are unaffected.
    #
    # Defaults match the legacy per-station catalog content_dir
    # conventions so existing installs don't have to reconfigure.
    library_roots: Dict[str, str] = {
        "shows":       "/app/media/shows",
        "movies":      "/app/media/movies",
        "commercials": "/app/media/commercials",
        "bumps":       "/app/media/bumps",
        "music":       "/app/media/music",
        # games/<system>/ (e.g. games/nes/) holds ROMs for emulator
        # channels. Synced to player boxes via the existing
        # contentMappings / library_roots merge so adding files on
        # master propagates everywhere without touching player configs.
        # Scanner doesn't index these (they're not video/audio
        # media); RetroArch enumerates its own ROM folder at launch.
        "games":       "/app/media/games",
        # Future categories land here. Adding a key automatically
        # picks them up — no scanner code change needed.
        # "specials":  "/app/media/specials",
    }

    # Library scanner settings dict (written by /library/settings). Today
    # just `partial_hash_enabled` (faster partial-hash dedup). Declared
    # here so the StationManager config-load doesn't emit an "unknown
    # key 'library'" warning on every boot.
    library: Dict[str, Any] = {}

    # -- Background-agent knobs --
    #
    # These were DOCUMENTED config keys that the agents read from
    # server_conf, but they were never declared here — and
    # to_server_conf() only copies DECLARED fields, so setting any of
    # them was silently ignored (the agent default always won) AND
    # warned "unknown key will be ignored" at every boot. Found in the
    # 2026-06-10 review. Defaults below MIRROR each agent's own
    # constant so unset behavior is unchanged.
    #
    # Daily DB auto-backup hour, 0-23 local; NEGATIVE disables backups
    # entirely (headless_server start; BackupAutoAgent).
    backup_auto_hour: int = 3
    # AirtimeCreditAgent tick (DEFAULT_INTERVAL_SECONDS = 60).
    airtime_credit_interval_seconds: int = 60
    # HousekeepingAgent tick (DEFAULT_INTERVAL_SECONDS = 60).
    housekeeping_interval_seconds: int = 60
    # LibraryRescanAgent tick (DEFAULT_INTERVAL_SECONDS = 3600).
    library_rescan_interval_seconds: int = 3600
    # First-scan TMDB budget for a fresh install's initial enrich pass
    # (library_agent reads this; the per-scan budget is the separate
    # library_live_tmdb_budget_per_scan field below).
    library_live_tmdb_first_scan_budget: int = 5000
    # Agent config blocks read raw via load_main_config (genre_backfill
    # + coming-up-bumper agents). Declared so they don't warn as
    # unknown keys at boot; shape is owned by each agent.
    genre_backfill: Dict[str, Any] = {}
    coming_up_bumper: Dict[str, Any] = {}
    # screens_agent: Krevon's own Station ID / Goodnight / Off-air /
    # Stand-by per station (release review 2026-11-28). Shape owned by
    # the agent: {"enabled": true, "interval_seconds": 120,
    # "per_tick_cap": 1, "startup_delay_seconds": 90}.
    screens: Dict[str, Any] = {}
    # mac_update_relay: what the Mac players are offered (decision
    # 2026-11-28). {"source": "auto" | "relay" | "local", "relay": true,
    # "channel": true} — channel: newer player fixes from Krevon's signed
    # player list (krevon/player_channel.py, 2026-12-03), set in both blocks.
    mac_updates: Dict[str, Any] = {}
    # windows_update_relay: the same for Windows TVs (2026-11-30).
    windows_updates: Dict[str, Any] = {}
    # db_maintenance housekeeping task: aired+credited liquid_blocks and
    # schedule_decisions older than this many days are pruned nightly.
    # 0/negative disables pruning (checkpoint/optimize still run).
    liquid_retention_days: int = 45

    # Library scanner live-TMDB policy. When true (default), the
    # LibraryScanner makes bounded /search/movie calls during a scan
    # for movie + special rows that have no NFO AND no cached TMDB
    # result. Each successful call warms the local tmdb_cache so
    # later scans + PPV editor reads see the same data without
    # another network round-trip. Bounded by `library_live_tmdb_
    # budget_per_scan` so a fresh install with hundreds of unenriched
    # movies doesn't pummel the TMDB API in one tick — leftovers roll
    # over to the next hourly library rescan tick.
    #
    # Set enabled=false to revert to the prior behavior where the
    # scanner only reads pre-existing cache entries and never makes
    # live calls.
    library_live_tmdb_enabled: bool = True
    library_live_tmdb_budget_per_scan: int = 25

    @field_validator("master_url")
    @classmethod
    def master_url_has_scheme(cls, v: Optional[str]) -> Optional[str]:
        """Validate master_url. Must be http://... or https://...

        Rejecting missing-scheme URLs at config-load time prevents the
        confusing "out of credits" error every time a player tries to
        rent a movie — a typo like "192.168.1.10:7979" instead of
        "http://192.168.1.10:7979" would otherwise surface as a
        requests.MissingSchema deep inside the forward path, get
        wrapped in InsufficientCredits, and look like a credit problem
        rather than a config problem.
        """
        if v is None or v == "":
            return v
        if not isinstance(v, str):
            raise ValueError(f"master_url must be a string, got {type(v).__name__}")
        # Strip trailing slash for consistency — the forwarder also
        # strips, but doing it here means logs/errors show one form.
        v = v.rstrip("/")
        if not (v.startswith("http://") or v.startswith("https://")):
            raise ValueError(
                f"master_url must start with http:// or https:// — got {v!r}"
            )
        return v

    @model_validator(mode="after")
    def player_role_requires_master_url(self) -> "MainConfig":
        """A box configured as role=player MUST also have master_url set.

        Without master_url the player would silently behave as a
        standalone box reading from a stale local DB — no forwarding,
        no central credit ledger, no admin gating. Catching this at
        config-load is much easier to diagnose than the resulting
        runtime weirdness.
        """
        if self.role == "player" and not self.master_url:
            raise ValueError(
                "role=player requires master_url to be set (e.g. "
                '"master_url": "http://192.168.1.10:7979"). '
                "Without it the player would silently use stale local data."
            )
        return self

    # Phase 6a — fallback content tag (KREVON_OVERRIDES_REDESIGN.md §11
    # LOCKED 2026-05-10). UUID of a global_tag whose pool fills any cell
    # the scheduler would otherwise emit as off-air without explicit
    # operator authoring. Per-station overrides live on station_conf;
    # this is the system-wide default. Optional — when None, off-air
    # remains the fallback (legacy / unconfigured-install behavior).
    fallback_tag_id: Optional[str] = None

    # -- Structured keys with sub-models --

    title_patterns: List[TitlePattern] = []
    day_parts: Optional[Dict[str, DayPart]] = None

    @model_validator(mode="before")
    @classmethod
    def filter_invalid_title_patterns(cls, data: Any) -> Any:
        """Pre-process title_patterns to skip invalid entries instead
        of rejecting the whole config.

        The old loader was lenient: a bad regex or missing field in one
        pattern just skipped that entry with a log warning. Pydantic's
        default is to reject the entire model if any list item fails.
        For a TV appliance that's too strict — one typo shouldn't
        brick the player. This validator filters the list down to only
        the entries that would pass TitlePattern validation, logging
        each rejection so the user knows what was dropped.
        """
        if not isinstance(data, dict):
            return data
        raw_patterns = data.get("title_patterns")
        if raw_patterns is None or not isinstance(raw_patterns, list):
            return data

        cleaned = []
        for i, entry in enumerate(raw_patterns):
            try:
                # Validate individually; if it passes, keep it.
                TitlePattern.model_validate(entry)
                cleaned.append(entry)
            except Exception as e:
                _log.warning(
                    "title_patterns[%s] skipped (invalid): %s", i, e
                )
        data = dict(data)  # don't mutate the original
        data["title_patterns"] = cleaned
        return data

    # ---------------------------------------------------------------
    # Conversion to the server_conf dict
    # ---------------------------------------------------------------

    def to_server_conf(self) -> dict:
        """Build the ``server_conf`` dict that the rest of the codebase
        reads from ``StationManager().server_conf``.

        This is the sole bridge between the typed pydantic world and
        the untyped dict world. Downstream code never imports this
        module — it keeps reading ``server_conf["key"]`` as before.
        """
        conf: dict = {}

        # Simple fields: dump every declared field that is NOT one of
        # the structured ones handled below.
        structured = {"title_patterns", "day_parts", "date_time_format"}
        # Pydantic v2 deprecates instance access to model_fields;
        # use class-level access for forward-compat with Pydantic 3.
        for name, field_info in type(self).model_fields.items():
            if name in structured:
                continue
            conf[name] = getattr(self, name)

        # date_time_format: if the user didn't set it in the JSON,
        # fall back to the KREVON_TS env var or the ISO default. We
        # can tell "not set" from "explicitly set to the same default"
        # by checking whether the raw input contained the key, but
        # that's more complexity than it's worth — the env var
        # fallback is cheap and idempotent.
        dtf = self.date_time_format
        if not dtf:
            dtf = _default_date_time_format()
        conf["date_time_format"] = dtf

        # title_patterns: downstream expects list[tuple(pattern, group)]
        conf["title_patterns"] = [
            (tp.pattern, tp.group) for tp in self.title_patterns
        ]

        # day_parts: downstream expects dict[str, range|list[int]]
        # with sensible defaults when the user doesn't configure any.
        if self.day_parts is not None:
            conf["day_parts"] = {
                name: dp.to_range() for name, dp in self.day_parts.items()
            }
        else:
            # Default day parts matching the previous hardcoded values
            # in StationManager.__init__. Lists (not range objects) so
            # the /stations/server-info JSON serializer can encode
            # them — see DayPart.to_range() for the same fix on the
            # explicitly-configured path.
            conf["day_parts"] = {
                "morning": list(range(6, 10)),
                "daytime": list(range(10, 18)),
                "prime": list(range(18, 23)),
                "late": [23, 0, 1, 2],
                "overnight": list(range(2, 6)),
            }

        return conf

    def warn_unknown_keys(self, logger: Optional[logging.Logger] = None) -> List[str]:
        """Log a WARNING for each unknown key in the JSON file.

        Keys starting with ``_`` are silently ignored (the
        README / pseudo-comment convention), and so are RETIRED_KEYS.
        Returns the list of warned key names so callers can test for
        them.
        """
        if logger is None:
            logger = _log
        warned: list[str] = []
        for key in (self.model_extra or {}):
            if key.startswith("_") or key in RETIRED_KEYS:
                continue
            logger.warning(
                "main_config.json: unknown key %r will be ignored. "
                "Check for typos or remove it.",
                key,
            )
            warned.append(key)
        return warned
