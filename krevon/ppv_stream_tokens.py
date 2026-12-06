"""Signed tokens for PPV browser streaming.

Browser PPV needs a per-rental, expiring credential that authorizes
streaming a specific movie file. We can't reuse the master/player
shared media-access secret (X-Krevon-Media-Auth) because (1) handing
that to a browser leaks it to anyone who inspects HTML / dev tools,
and (2) one shared secret has no way to scope authority to a single
movie or a single rental.

This module mints + verifies short-lived HMAC-signed tokens of the
form:

    <rental_basename>|<expires_at_iso>|<base64_sig>

(URL-safe base64 over the whole thing for transport.)

The browser receives a token at rent-time, presents it on every
/ppv/stream/<token>/... request. The server validates the signature,
checks expiry, and confirms the rental is still active. Tokens can
also be revoked early (e.g. the operator wants to kill a session)
by stamping a `revoked_at` row in the optional revocation table.

For an MVP we keep it simple: no revocation list, expiry is the only
hard limit. Stop-streaming on rental-end is enforced at the endpoint
layer by re-checking PPVCreditIO.rented_filenames_this_week() per
request.

Token shape rationale:
- basename, not full realpath: matches the existing ppv_purchases
  schema which is basename-keyed. Saves a path-resolution step.
- iso8601 expires_at: human-readable in logs, easy to debug.
- HMAC-SHA256 signature over both fields: prevents tampering. Constant-
  time compare on verify.

Format chosen for grep-friendliness in logs and minimum encoding
overhead — no JSON, no base64 of the whole struct, just pipe-delimited
fields with a base64 sig at the end.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
from datetime import datetime, timedelta, timezone
from typing import NamedTuple, Optional

from krevon.secrets_store import get_ppv_stream_secret


_log = logging.getLogger("Krevon.ppv_stream_tokens")


# Default rental token lifetime. Rentals are weekly in the existing
# credit ledger; tokens get the same upper bound. Browsers reload the
# page eventually anyway, so we don't try to extend in-flight; just
# mint a fresh token if/when the user navigates back.
_DEFAULT_TTL_DAYS = 7


class StreamToken(NamedTuple):
    """Verified token contents."""
    basename: str
    expires_at: datetime  # UTC, tz-aware


class TokenError(Exception):
    """Raised when a token fails to mint or verify."""


def mint_token(basename: str,
               *,
               ttl_seconds: Optional[int] = None) -> str:
    """Generate a signed token for a rented movie basename.

    `ttl_seconds`: how long the token is valid for. Defaults to one
    week (matches PPV rental window). Smaller values cap the
    revocation window if a token leaks.
    """
    if not basename or not isinstance(basename, str):
        raise TokenError("basename required")
    if ttl_seconds is None:
        ttl_seconds = _DEFAULT_TTL_DAYS * 24 * 3600
    expires_at = datetime.now(timezone.utc) + timedelta(seconds=int(ttl_seconds))
    payload = f"{basename}|{expires_at.isoformat(timespec='seconds')}"
    sig = _hmac_sign(payload)
    raw = f"{payload}|{sig}".encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def verify_token(token: str) -> StreamToken:
    """Verify a token. Returns the parsed payload on success.

    Raises TokenError on:
      - malformed encoding
      - bad signature
      - expired

    Does NOT check whether the rental is still active in the ledger
    — callers do that separately so a freshly-revoked rental kills
    the stream on the next request.
    """
    if not token:
        raise TokenError("empty token")
    try:
        # Re-pad the urlsafe-b64 string and decode.
        pad = "=" * (-len(token) % 4)
        raw = base64.urlsafe_b64decode(token + pad).decode("utf-8")
    except Exception as e:
        raise TokenError(f"malformed token: {e}") from e
    parts = raw.rsplit("|", 1)
    if len(parts) != 2:
        raise TokenError("token missing signature segment")
    payload, sig = parts
    expected_sig = _hmac_sign(payload)
    if not hmac.compare_digest(sig, expected_sig):
        raise TokenError("bad signature")
    payload_parts = payload.split("|")
    if len(payload_parts) != 2:
        raise TokenError("token payload malformed")
    basename, exp_iso = payload_parts
    try:
        expires_at = datetime.fromisoformat(exp_iso)
    except ValueError as e:
        raise TokenError(f"bad expires_at: {e}") from e
    # Tolerate naive ISO strings by assuming UTC (we always emit UTC).
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    if expires_at <= datetime.now(timezone.utc):
        raise TokenError("token expired")
    return StreamToken(basename=basename, expires_at=expires_at)


def _hmac_sign(payload: str) -> str:
    """HMAC-SHA256 of payload, urlsafe base64."""
    secret = get_ppv_stream_secret().encode("utf-8")
    digest = hmac.new(secret, payload.encode("utf-8"), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
