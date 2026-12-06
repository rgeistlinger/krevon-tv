"""Per-install secrets store for Krevon.

This module is the single source of truth for reading and writing
the ``runtime/secrets.json`` file that holds the user's TMDB API
key and any future per-install secrets that should not live in
``confs/main_config.json``.

Why a separate file
-------------------
``confs/main_config.json`` gets edited by hand, pasted into chat
when debugging, and occasionally copied between installs. Keeping
secrets inside it has burned the user multiple times already (three
accidental pastes of the same TMDB key in one session). A separate
file that is:

- Never checked into git (added to .gitignore)
- Never copied between installs
- Created with 0600 permissions (owner read/write only)
- Written atomically via tempfile + os.replace
- Managed only through a purpose-built API / UI

...makes accidental leaks much less likely. The file is NOT encrypted
at rest - if someone has root on the box or physical access to the
disk they can read it. For a single-user bedroom appliance that is
an acceptable trust model. If you ever run Krevon multi-user, either
gate the secrets API behind real auth or move the key to a kernel
keyring / systemd-creds.

Value precedence
----------------
The tmdb_api_key used at runtime is the highest-priority value
across these three sources, in order:

1. ``KREVON_TMDB_API_KEY`` environment variable (highest)
2. ``runtime/secrets.json`` managed by this module
3. ``tmdb_api_key`` in ``confs/main_config.json`` (legacy fallback)

StationManager.load_main_config consults all three and sets
``server_conf["tmdb_api_key"]`` to the effective value, with a log
line naming the source.

Backup note
-----------
The krevon.backup_manager backup subsystem snapshots the SQLite
database only. Secrets are intentionally NOT part of a backup.
Restoring a database from a backup does not affect the TMDB key.
This is intentional: the secret follows the install, not the data.
"""

from __future__ import annotations

import json
import logging
import os
import stat
import tempfile
from typing import Optional

DEFAULT_SECRETS_PATH = "runtime/secrets.json"
TMDB_KEY = "tmdb_api_key"
IMVDB_KEY = "imvdb_api_key"
PPV_PIN_KEY = "ppv_pin"
IGDB_CLIENT_ID_KEY = "igdb_client_id"
IGDB_CLIENT_SECRET_KEY = "igdb_client_secret"
# Cached IGDB OAuth token. IGDB requires a Twitch app access token
# minted from client_id+client_secret; tokens last ~60 days. Caching
# avoids minting on every fetch. Shape: {"access_token": str,
# "expires_at": iso8601 utc}.
IGDB_TOKEN_CACHE_KEY = "igdb_token_cache"

_log = logging.getLogger("Krevon.secrets")


# -----------------------------------------------------------------------
# Low level: atomic read / write with 0600 mode
# -----------------------------------------------------------------------


class SecretsUnreadable(RuntimeError):
    """secrets.json exists but couldn't be read — never overwrite it."""


class _Unreadable(dict):
    """An empty view of a secrets file that exists but couldn't be read.
    Readers see "no keys" (startup stays safe); save_secrets refuses to
    write it back, so a setter or a generated secret can never replace
    the real file with one key (wide review 2026-10-01: a read error
    made get_media_access_secret mint a new secret and save a file with
    ONLY that key — TMDB/IGDB keys and both PINs gone, every TV
    401 until rebooted)."""


def load_secrets(path: str = DEFAULT_SECRETS_PATH) -> dict:
    """Return the current secrets dict.

    Missing file -> {}. Unreadable / corrupt / not an object -> an empty
    dict that save_secrets will refuse to write back. Never raises: the
    module stays safe at startup even when the file has been hand-edited
    into uselessness.
    """
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return data
        _log.warning("Secrets file %s is not a JSON object - ignoring", path)
    except (OSError, json.JSONDecodeError) as e:
        _log.warning("Could not read secrets file %s: %s", path, e)
    return _Unreadable()


def save_secrets(data: dict, path: str = DEFAULT_SECRETS_PATH) -> None:
    """Write the secrets dict atomically with 0600 permissions.

    Uses mkstemp + os.replace so a crash or power loss mid-write
    cannot leave the live file in a partial state. The temp file is
    created with the same mode as the final file (0600), and
    os.replace is atomic on the same filesystem.
    """
    if isinstance(data, _Unreadable):
        raise SecretsUnreadable(
            f"{path} exists but couldn't be read — not overwriting it")
    if not isinstance(data, dict):
        raise ValueError("secrets payload must be a dict")

    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)

    fd, tmp_path = tempfile.mkstemp(
        prefix=".secrets_", suffix=".json", dir=directory
    )
    try:
        # Force 0600 on the temp file BEFORE writing, so the key is
        # never briefly world-readable between file creation and the
        # later chmod. mkstemp already uses 0600 on POSIX but we pin
        # it explicitly to survive any future umask weirdness.
        os.chmod(tmp_path, stat.S_IRUSR | stat.S_IWUSR)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            json.dump(data, f, indent=2, sort_keys=True)
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
        os.replace(tmp_path, path)
        # The replaced file inherits the tmp file's mode, so we don't
        # need a second chmod here. Some filesystems preserve the
        # existing file's mode instead of the source's; re-apply just
        # in case.
        try:
            os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
        except OSError as e:
            _log.debug("Could not re-chmod %s: %s", path, e)
    except Exception:
        try:
            os.remove(tmp_path)
        except OSError:
            pass
        raise


# -----------------------------------------------------------------------
# TMDB key helpers (main public API today)
# -----------------------------------------------------------------------


def get_tmdb_key(path: str = DEFAULT_SECRETS_PATH) -> Optional[str]:
    """Return the stored TMDB key, or None if nothing has been set."""
    value = load_secrets(path).get(TMDB_KEY)
    if not isinstance(value, str) or not value.strip():
        return None
    return value.strip()


def set_tmdb_key(key: str, path: str = DEFAULT_SECRETS_PATH) -> None:
    """Persist a new TMDB key to the secrets file.

    Empty / whitespace input is rejected. Call ``clear_tmdb_key`` to
    remove a stored key.
    """
    if not isinstance(key, str) or not key.strip():
        raise ValueError("TMDB key must be a non-empty string")
    data = load_secrets(path)
    data[TMDB_KEY] = key.strip()
    save_secrets(data, path)
    _log.info("TMDB API key updated in %s", path)


def clear_tmdb_key(path: str = DEFAULT_SECRETS_PATH) -> None:
    """Remove any stored TMDB key. Missing key is a no-op."""
    data = load_secrets(path)
    if TMDB_KEY in data:
        del data[TMDB_KEY]
        save_secrets(data, path)
        _log.info("TMDB API key cleared from %s", path)


# -----------------------------------------------------------------------
# IMVDb (music-video info enrichment) app key — same precedence-managed
# model as TMDB: env > secrets.json > main_config.
# -----------------------------------------------------------------------


def get_imvdb_key(path: str = DEFAULT_SECRETS_PATH) -> Optional[str]:
    """Return the stored IMVDb app key, or None if nothing has been set."""
    value = load_secrets(path).get(IMVDB_KEY)
    if not isinstance(value, str) or not value.strip():
        return None
    return value.strip()


def set_imvdb_key(key: str, path: str = DEFAULT_SECRETS_PATH) -> None:
    """Persist a new IMVDb app key to the secrets file. Empty input is
    rejected; call ``clear_imvdb_key`` to remove."""
    if not isinstance(key, str) or not key.strip():
        raise ValueError("IMVDb key must be a non-empty string")
    data = load_secrets(path)
    data[IMVDB_KEY] = key.strip()
    save_secrets(data, path)
    _log.info("IMVDb API key updated in %s", path)


def clear_imvdb_key(path: str = DEFAULT_SECRETS_PATH) -> None:
    """Remove any stored IMVDb key. Missing key is a no-op."""
    data = load_secrets(path)
    if IMVDB_KEY in data:
        del data[IMVDB_KEY]
        save_secrets(data, path)
        _log.info("IMVDb API key cleared from %s", path)


# -----------------------------------------------------------------------
# TheTVDB v4 API key — same precedence-managed model. Third opinion in
# the episode title-match escalation (TMDB → TVmaze → TVDB): most
# rippers name files from TVDB, so it resolves episode titles the other
# providers never carried (krevon/episode_title_match.py).
# -----------------------------------------------------------------------

TVDB_KEY = "tvdb_api_key"


def get_tvdb_key(path: str = DEFAULT_SECRETS_PATH) -> Optional[str]:
    """Return the stored TVDB API key, or None if nothing has been set."""
    value = load_secrets(path).get(TVDB_KEY)
    if not isinstance(value, str) or not value.strip():
        return None
    return value.strip()


def set_tvdb_key(key: str, path: str = DEFAULT_SECRETS_PATH) -> None:
    """Persist a new TVDB API key to the secrets file. Empty input is
    rejected; call ``clear_tvdb_key`` to remove."""
    if not isinstance(key, str) or not key.strip():
        raise ValueError("TVDB key must be a non-empty string")
    data = load_secrets(path)
    data[TVDB_KEY] = key.strip()
    save_secrets(data, path)
    _log.info("TVDB API key updated in %s", path)


def clear_tvdb_key(path: str = DEFAULT_SECRETS_PATH) -> None:
    """Remove any stored TVDB key. Missing key is a no-op."""
    data = load_secrets(path)
    if TVDB_KEY in data:
        del data[TVDB_KEY]
        save_secrets(data, path)
        _log.info("TVDB API key cleared from %s", path)


# -----------------------------------------------------------------------
# Discogs (music-video album + label enrichment) personal access token —
# same precedence-managed model as TMDB/IMVDb: env > secrets.json >
# main_config. Discogs is the PRIMARY album/label source (MusicBrainz is
# the fallback): one fast authenticated call, far better coverage of
# commercial releases + original-pressing data than MB-from-the-NAS.
# -----------------------------------------------------------------------

DISCOGS_KEY = "discogs_token"


def get_discogs_token(path: str = DEFAULT_SECRETS_PATH) -> Optional[str]:
    """Return the stored Discogs personal access token, or None."""
    value = load_secrets(path).get(DISCOGS_KEY)
    if not isinstance(value, str) or not value.strip():
        return None
    return value.strip()


def set_discogs_token(key: str, path: str = DEFAULT_SECRETS_PATH) -> None:
    """Persist a new Discogs personal access token. Empty input rejected;
    call ``clear_discogs_token`` to remove."""
    if not isinstance(key, str) or not key.strip():
        raise ValueError("Discogs token must be a non-empty string")
    data = load_secrets(path)
    data[DISCOGS_KEY] = key.strip()
    save_secrets(data, path)
    _log.info("Discogs token updated in %s", path)


def clear_discogs_token(path: str = DEFAULT_SECRETS_PATH) -> None:
    """Remove any stored Discogs token. Missing key is a no-op."""
    data = load_secrets(path)
    if DISCOGS_KEY in data:
        del data[DISCOGS_KEY]
        save_secrets(data, path)
        _log.info("Discogs token cleared from %s", path)


def has_ppv_pin(path: str = DEFAULT_SECRETS_PATH) -> bool:
    """True if a PPV admin PIN has been set. Used for first-time-setup UX."""
    return get_ppv_pin(path) is not None


def get_ppv_pin(path: str = DEFAULT_SECRETS_PATH) -> Optional[str]:
    """Return the stored PPV admin PIN, or None if not configured."""
    value = load_secrets(path).get(PPV_PIN_KEY)
    if not isinstance(value, str) or not value.strip():
        return None
    return value.strip()


def set_ppv_pin(pin: str, path: str = DEFAULT_SECRETS_PATH) -> None:
    """Persist a new 4-digit PPV admin PIN.

    Stored plain-text in the 0600 secrets file — acceptable for a
    single-household appliance. If you ever need stronger auth, hash
    here and compare on verify.
    """
    if not isinstance(pin, str) or len(pin) != 4 or not pin.isdigit():
        raise ValueError("PPV PIN must be exactly 4 digits")
    data = load_secrets(path)
    data[PPV_PIN_KEY] = pin
    save_secrets(data, path)
    _log.info("PPV admin PIN updated in %s", path)


def verify_ppv_pin(pin: str, path: str = DEFAULT_SECRETS_PATH) -> bool:
    """Return True if the supplied PIN matches the stored one.

    Uses constant-time comparison via hmac.compare_digest — Python's
    `==` on strings short-circuits on first mismatch, leaking the
    correct PIN one digit at a time via response-time differences.
    Combined with the API-layer rate-limit this is defense in depth;
    on a noisy LAN the timing channel is effectively unusable but
    constant-time costs nothing.
    """
    import hmac
    stored = get_ppv_pin(path)
    if stored is None or not isinstance(pin, str):
        return False
    return hmac.compare_digest(pin, stored)


# ---------------------------------------------------------------------
# Adult PIN — same store as PPV PIN. Previously stored plaintext in
# main_config.json, which leaks into operator backups + git pastes
# + any read of the 644 main_config. Moved here 2026-05-03 after
# code review flagged the discrepancy.
# ---------------------------------------------------------------------

ADULT_PIN_KEY = "adult_pin"
STUDIO_PIN_KEY = "studio_pin"


def has_studio_pin(path: str = DEFAULT_SECRETS_PATH) -> bool:
    return get_studio_pin(path) is not None


def get_studio_pin(path: str = DEFAULT_SECRETS_PATH) -> "Optional[str]":
    value = load_secrets(path).get(STUDIO_PIN_KEY)
    if not isinstance(value, str) or not value.strip():
        return None
    return value.strip()


def set_studio_pin(pin: str, path: str = DEFAULT_SECRETS_PATH) -> None:
    """Persist the 4-digit Studio (couch admin) PIN. Same trust model
    as the adult PIN (plaintext in the 0600 secrets file)."""
    if not isinstance(pin, str) or len(pin) != 4 or not pin.isdigit():
        raise ValueError("Studio PIN must be exactly 4 digits")
    data = load_secrets(path)
    data[STUDIO_PIN_KEY] = pin
    save_secrets(data, path)




def has_adult_pin(path: str = DEFAULT_SECRETS_PATH) -> bool:
    return get_adult_pin(path) is not None


def get_adult_pin(path: str = DEFAULT_SECRETS_PATH) -> Optional[str]:
    value = load_secrets(path).get(ADULT_PIN_KEY)
    if not isinstance(value, str) or not value.strip():
        return None
    return value.strip()


def set_adult_pin(pin: str, path: str = DEFAULT_SECRETS_PATH) -> None:
    """Persist a new 4-digit adult-management PIN. Same trust model
    as set_ppv_pin (plaintext in the 0600 file)."""
    if not isinstance(pin, str) or len(pin) != 4 or not pin.isdigit():
        raise ValueError("Adult PIN must be exactly 4 digits")
    data = load_secrets(path)
    data[ADULT_PIN_KEY] = pin
    save_secrets(data, path)
    _log.info("Adult PIN updated in %s", path)


def verify_adult_pin(pin: str, path: str = DEFAULT_SECRETS_PATH) -> bool:
    import hmac
    stored = get_adult_pin(path)
    if stored is None or not isinstance(pin, str):
        return False
    return hmac.compare_digest(pin, stored)


def migrate_adult_pin_from_main_config(main_config_path: str,
                                       secrets_path: str = DEFAULT_SECRETS_PATH) -> bool:
    """If main_config.json still has an `adult_pin` field AND the
    secrets store doesn't, copy it across and (caller decides) drop
    the main_config field. Returns True if anything moved.

    Safe to call repeatedly; no-op once the migration is done."""
    import json as _json
    if has_adult_pin(secrets_path):
        return False
    try:
        with open(main_config_path, "r", encoding="utf-8") as f:
            cfg = _json.load(f)
    except Exception:
        return False
    legacy = (cfg.get("adult_pin") or "").strip() if isinstance(cfg, dict) else ""
    if not legacy:
        return False
    try:
        set_adult_pin(legacy, secrets_path)
    except ValueError:
        return False
    # Strip from main_config so backups + git pastes stop leaking it.
    try:
        cfg.pop("adult_pin", None)
        with open(main_config_path, "w", encoding="utf-8", newline="\n") as f:
            _json.dump(cfg, f, indent=2, sort_keys=True)
    except Exception as e:
        _log.warning("adult_pin: secrets migrated but main_config strip failed: %s", e)
    _log.info("adult_pin migrated from main_config.json to secrets store")
    return True


def mask_key(key: Optional[str], visible_tail: int = 4) -> Optional[str]:
    """Return a masked preview of an API key for display in the UI.

    - None / empty -> None (callers show "not set")
    - 4 chars or fewer -> all dots, same length
    - longer -> dots covering everything except the last ``visible_tail`` chars

    We never return the leading characters of the key - only the
    tail - because a common copy/paste mistake is to paste half a key
    and the tail is the part most likely to differ between attempts.
    """
    if not key:
        return None
    k = str(key)
    if len(k) <= visible_tail:
        return "●" * len(k)
    return ("●" * (len(k) - visible_tail)) + k[-visible_tail:]


# -----------------------------------------------------------------------
# IGDB credentials (Twitch dev app: Client ID + Client Secret)
# -----------------------------------------------------------------------

def get_igdb_credentials(path: str = DEFAULT_SECRETS_PATH):
    """Return (client_id, client_secret) tuple, or None if either is unset."""
    data = load_secrets(path)
    cid = data.get(IGDB_CLIENT_ID_KEY)
    sec = data.get(IGDB_CLIENT_SECRET_KEY)
    if not (isinstance(cid, str) and cid.strip()):
        return None
    if not (isinstance(sec, str) and sec.strip()):
        return None
    return cid.strip(), sec.strip()


def set_igdb_credentials(client_id: str, client_secret: str,
                         path: str = DEFAULT_SECRETS_PATH) -> None:
    """Persist IGDB Twitch app credentials. Both required (non-empty)."""
    if not isinstance(client_id, str) or not client_id.strip():
        raise ValueError("IGDB client_id must be a non-empty string")
    if not isinstance(client_secret, str) or not client_secret.strip():
        raise ValueError("IGDB client_secret must be a non-empty string")
    data = load_secrets(path)
    data[IGDB_CLIENT_ID_KEY] = client_id.strip()
    data[IGDB_CLIENT_SECRET_KEY] = client_secret.strip()
    save_secrets(data, path)


def clear_igdb_credentials(path: str = DEFAULT_SECRETS_PATH) -> None:
    """Remove IGDB credentials + cached token. Used when rotating keys."""
    data = load_secrets(path)
    changed = False
    for k in (IGDB_CLIENT_ID_KEY, IGDB_CLIENT_SECRET_KEY, IGDB_TOKEN_CACHE_KEY):
        if k in data:
            del data[k]
            changed = True
    if changed:
        save_secrets(data, path)


def get_igdb_token_cache(path: str = DEFAULT_SECRETS_PATH):
    """Return the cached IGDB access token dict, or None if unset/expired.
    Caller is responsible for re-minting if this returns None.
    Shape: {"access_token": str, "expires_at": iso8601 utc string}.
    """
    data = load_secrets(path).get(IGDB_TOKEN_CACHE_KEY)
    if not isinstance(data, dict):
        return None
    tok = data.get("access_token")
    exp = data.get("expires_at")
    if not isinstance(tok, str) or not tok.strip():
        return None
    if not isinstance(exp, str):
        return None
    return {"access_token": tok.strip(), "expires_at": exp}


def set_igdb_token_cache(access_token: str, expires_at_iso: str,
                         path: str = DEFAULT_SECRETS_PATH) -> None:
    """Persist a freshly-minted IGDB access token + its expiry."""
    if not isinstance(access_token, str) or not access_token.strip():
        raise ValueError("access_token must be a non-empty string")
    data = load_secrets(path)
    data[IGDB_TOKEN_CACHE_KEY] = {
        "access_token": access_token.strip(),
        "expires_at": expires_at_iso,
    }
    save_secrets(data, path)


def clear_igdb_token_cache(path: str = DEFAULT_SECRETS_PATH) -> None:
    """Wipe just the cached OAuth token, leaving client_id /
    client_secret in place. Used after a credential rotation to
    force a re-mint on the next IGDB call (the cached token is
    still valid for hours otherwise — bound to the OLD secret —
    which masks whether the rotation actually took effect)."""
    data = load_secrets(path)
    if IGDB_TOKEN_CACHE_KEY in data:
        del data[IGDB_TOKEN_CACHE_KEY]
        save_secrets(data, path)


# =====================================================================
# Media access secret — auth for HTTP-streaming media from master to
# players (Krevon Master-Direct Streaming, Phase 1, 2026-04-26).
#
# Auto-generated on first call (32 bytes URL-safe base64), persisted
# in runtime/secrets.json. Players pull it via /system/credentials/media
# and pass it in the X-Krevon-Media-Auth header on every /media/* request.
#
# LAN-trust model: anyone on the network who can hit master can also
# pull this secret — same threat surface as the Synology share itself.
# Strong enough for personal-use; revisit if the model changes (public
# internet exposure, multi-tenant, etc.).
# =====================================================================

MEDIA_ACCESS_SECRET_KEY = "media_access_secret"

# PPV browser-stream signing key. Separate from media_access_secret
# so we can rotate browser-stream tokens without breaking player-box
# media access. Used to mint short-lived signed tokens that grant
# read access to a SPECIFIC rented movie for the lifetime of the
# rental. Auto-generated on first call.
PPV_STREAM_SECRET_KEY = "ppv_stream_secret"


def get_ppv_stream_secret(path: str = DEFAULT_SECRETS_PATH) -> str:
    """Return the PPV browser-stream signing secret, generating +
    persisting one on first call. Stable across master restarts.

    Used to HMAC-sign tokens of the form
        <rental_id>|<realpath>|<expires_at>|<sig>
    that the browser presents on /ppv/stream/<token>/* requests.
    Compromise blast radius: anyone with the secret could mint
    rental tokens for any movie. Same LAN-trust assumption as the
    media-access secret — strong enough for home use.
    """
    data = load_secrets(path)
    secret = data.get(PPV_STREAM_SECRET_KEY)
    if isinstance(secret, str) and secret.strip():
        return secret.strip()
    import secrets as _stdsecrets
    new = _stdsecrets.token_urlsafe(32)
    data[PPV_STREAM_SECRET_KEY] = new
    save_secrets(data, path)
    _log.info("Generated new PPV stream signing secret in %s", path)
    return new


def get_media_access_secret(path: str = DEFAULT_SECRETS_PATH) -> str:
    """Return the media-access shared secret, generating + persisting
    one on first call. Stable across master restarts."""
    data = load_secrets(path)
    secret = data.get(MEDIA_ACCESS_SECRET_KEY)
    if isinstance(secret, str) and secret.strip():
        return secret.strip()
    # Generate fresh.
    import secrets as _stdsecrets
    new = _stdsecrets.token_urlsafe(32)
    data[MEDIA_ACCESS_SECRET_KEY] = new
    save_secrets(data, path)
    _log.info("Generated new media-access secret in %s", path)
    return new


def rotate_media_access_secret(path: str = DEFAULT_SECRETS_PATH) -> str:
    """Force-generate a new media-access secret. Players will need to
    re-pull via /system/credentials/media to keep streaming. Use when
    the existing secret may have been compromised."""
    import secrets as _stdsecrets
    data = load_secrets(path)
    new = _stdsecrets.token_urlsafe(32)
    data[MEDIA_ACCESS_SECRET_KEY] = new
    save_secrets(data, path)
    _log.info("Rotated media-access secret in %s", path)
    return new


# ---------------------------------------------------------------------
# OpenSubtitles account — the Api-Key and password the owner supplies for
# subtitle downloads. They used to sit in main_config.json ("subtitles"
# block) in the clear, the one file people paste when asking for help;
# they live here now (release review 2026-11-28). The username and the
# on/off + language settings stay in main_config.
# ---------------------------------------------------------------------

OPENSUBTITLES_API_KEY_KEY = "opensubtitles_api_key"
OPENSUBTITLES_PASSWORD_KEY = "opensubtitles_password"


def get_opensubtitles_secrets(path: str = DEFAULT_SECRETS_PATH) -> dict:
    """{"api_key": str, "password": str} — empty strings when unset."""
    data = load_secrets(path)
    out = {}
    for name, key in (("api_key", OPENSUBTITLES_API_KEY_KEY),
                      ("password", OPENSUBTITLES_PASSWORD_KEY)):
        value = data.get(key)
        out[name] = value.strip() if isinstance(value, str) else ""
    return out


def set_opensubtitles_secrets(api_key: "Optional[str]" = None,
                              password: "Optional[str]" = None,
                              path: str = DEFAULT_SECRETS_PATH) -> None:
    """Store whichever of the two is given (None = leave as is; an empty
    string clears it)."""
    data = load_secrets(path)
    changed = False
    for value, key in ((api_key, OPENSUBTITLES_API_KEY_KEY),
                       (password, OPENSUBTITLES_PASSWORD_KEY)):
        if value is None:
            continue
        value = str(value).strip()
        if value:
            if data.get(key) != value:
                data[key] = value
                changed = True
        elif key in data:
            del data[key]
            changed = True
    if changed:
        save_secrets(data, path)
