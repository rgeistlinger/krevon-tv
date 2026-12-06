"""Shared rate-limit primitives for the FastAPI handlers.

Two patterns the codebase has been reinventing:

  * AttemptLimiter — "N wrong attempts within a window triggers a
    lockout." Used by login, adult PIN, PPV PIN. Distinguishes
    success vs. failure: a correct attempt clears nothing, but
    successes don't count toward the lockout threshold.

  * CooldownLimiter — "at most one call per IP per N seconds."
    Used by /db/checkpoint and other expensive ops that don't have
    a success/failure semantic — just "you can't hammer this."

Both share:
  * Per-IP state in a process-local dict (uvicorn runs single-
    process by default).
  * Threading.Lock around the dict for safety under FastAPI's
    threadpool dispatch of `def` handlers.
  * Bounded dict size + stale eviction so a hostile public-IP
    spray can't grow memory unbounded. Defense in depth — Krevon's
    documented threat model is LAN-trusted, but if anyone ever
    exposes the master to the internet behind a reverse proxy,
    this is what keeps a brute-force script from OOM'ing the box.

All limiters raise `fastapi.HTTPException(status_code=429, ...)`
with a helpful Retry-After-ish message in the detail. Callers
should let it propagate.
"""
from __future__ import annotations

import threading
import time
from typing import Any, Dict, List, Tuple

from fastapi import HTTPException


# Hard cap on per-instance IP-table size. Hostile-spray protection.
# Home-LAN deployments will never hit this; 1k is plenty for any
# realistic public-release case (each tracked IP is ~few hundred
# bytes of dict overhead).
_DEFAULT_MAX_IPS = 1000


class CooldownLimiter:
    """At most one request per IP per `min_interval_seconds`.

    Usage:

        _CHECKPOINT_LIMIT = CooldownLimiter(30.0, name="checkpoint")

        @router.post("/db/checkpoint")
        def checkpoint(request: Request):
            _CHECKPOINT_LIMIT.check(_client_ip(request))
            ...

    Records the timestamp of the LAST successful (i.e. allowed) call
    per IP. The next call within `min_interval_seconds` raises 429.
    """

    def __init__(
        self,
        min_interval_seconds: float,
        *,
        name: str = "request",
        max_ips: int = _DEFAULT_MAX_IPS,
        stale_age: float = 300.0,
        sweep_interval: int = 100,
    ):
        self._min_interval = float(min_interval_seconds)
        self._name = name
        self._max_ips = int(max_ips)
        self._stale_age = float(stale_age)
        self._sweep_interval = int(sweep_interval)
        self._lock = threading.Lock()
        self._last_at: Dict[str, float] = {}
        self._sweep_counter = 0

    def check(self, ip: str) -> None:
        """Raise 429 if this IP called too recently. Otherwise records
        the call and returns."""
        now = time.monotonic()
        with self._lock:
            self._maybe_sweep(now)
            last = self._last_at.get(ip)
            if last is not None and now - last < self._min_interval:
                wait = self._min_interval - (now - last)
                raise HTTPException(
                    status_code=429,
                    detail=(
                        f"Rate limit: at most one {self._name} per "
                        f"{self._min_interval:g}s per client. "
                        f"Try again in {wait:.0f}s."
                    ),
                )
            # Bounded-dict protection: if we're at the cap and this is
            # a new IP, refuse to record it. Existing IPs (legitimate
            # users mid-cooldown) can still update their entries.
            if ip not in self._last_at and len(self._last_at) >= self._max_ips:
                # Don't raise — we're already serving the request,
                # just don't track this IP. Effectively unlimited for
                # spray traffic past the cap. The point of the cap is
                # memory protection, not perfect enforcement.
                return
            self._last_at[ip] = now

    def reset(self, ip: str) -> None:
        """Clear an IP's tracked state. Useful in tests and when an
        operator manually unblocks a user."""
        with self._lock:
            self._last_at.pop(ip, None)

    def reset_all(self) -> None:
        """Wipe every tracked IP. Test-only helper."""
        with self._lock:
            self._last_at.clear()
            self._sweep_counter = 0

    def _maybe_sweep(self, now: float) -> None:
        """Periodic cleanup of stale entries so the dict doesn't grow
        forever under a long-running process with high IP churn.
        Called under self._lock."""
        self._sweep_counter += 1
        if self._sweep_counter < self._sweep_interval:
            return
        self._sweep_counter = 0
        stale = [k for k, t in self._last_at.items() if now - t >= self._stale_age]
        for k in stale:
            del self._last_at[k]


class AttemptLimiter:
    """N wrong attempts within `window_seconds` triggers a lockout
    of `lockout_seconds`. Success doesn't count toward the threshold.

    Usage:

        _LOGIN_LIMIT = AttemptLimiter(
            max_failures=8, window_seconds=300, lockout_seconds=300,
            name="failed sign-in",
        )

        @router.post("/login")
        def login(body: LoginBody, request: Request):
            ip = _client_ip(request)
            _LOGIN_LIMIT.check(ip)  # raises 429 if currently locked out
            user = verify_password(...)
            if user is None:
                _LOGIN_LIMIT.record(ip, ok=False)
                raise HTTPException(status_code=401, ...)
            _LOGIN_LIMIT.record(ip, ok=True)
            ...

    Mechanics:
      * `check()` looks at the IP's attempts in the last
        `window_seconds`, counts failures, and raises 429 if the
        threshold's been hit (lockout calculated from the OLDEST
        failure in window — drives a moving expiry).
      * `record()` appends a (timestamp, ok) tuple. Successes are
        kept too so an IP that just succeeded but also has 7
        recent failures still appears.
      * Periodic stale-eviction same as CooldownLimiter.
    """

    def __init__(
        self,
        *,
        max_failures: int,
        window_seconds: float,
        lockout_seconds: float,
        name: str = "attempt",
        max_ips: int = _DEFAULT_MAX_IPS,
    ):
        self._max_failures = int(max_failures)
        self._window = float(window_seconds)
        self._lockout = float(lockout_seconds)
        self._name = name
        self._max_ips = int(max_ips)
        self._lock = threading.Lock()
        self._attempts: Dict[str, List[Tuple[float, bool]]] = {}

    def check(self, ip: str) -> None:
        """Raise 429 if this IP is currently locked out. Drops attempts
        older than the window so the lockout naturally expires."""
        now = time.time()
        with self._lock:
            attempts = self._attempts.get(ip) or []
            cutoff = now - self._window
            attempts = [a for a in attempts if a[0] > cutoff]
            # Empty list after expiry → drop the key entirely so a
            # quiet IP doesn't keep a slot forever.
            if attempts:
                self._attempts[ip] = attempts
            else:
                self._attempts.pop(ip, None)
            wrong_in_window = sum(1 for a in attempts if not a[1])
            if wrong_in_window >= self._max_failures:
                oldest_wrong = min(
                    (a[0] for a in attempts if not a[1]), default=now
                )
                lockout_end = oldest_wrong + self._lockout
                if lockout_end > now:
                    wait = int(lockout_end - now) + 1
                    raise HTTPException(
                        status_code=429,
                        detail=(
                            f"Too many {self._name}s. Try again in {wait}s."
                        ),
                    )

    def record(self, ip: str, ok: bool) -> None:
        """Append an attempt for this IP. Cap honored."""
        now = time.time()
        with self._lock:
            if ip not in self._attempts and len(self._attempts) >= self._max_ips:
                # Bounded dict — but never by refusing to record: a
                # caller who filled the table with throwaway keys then
                # had every NEW key go uncounted, i.e. the limiter off
                # for everyone until restart (review 2026-10-03). Make
                # room by dropping the key heard from longest ago.
                oldest = min(self._attempts,
                             key=lambda k: self._attempts[k][-1][0]
                             if self._attempts[k] else 0.0)
                self._attempts.pop(oldest, None)
            self._attempts.setdefault(ip, []).append((now, bool(ok)))

    def reset(self, ip: str) -> None:
        """Clear an IP's tracked state. Useful in tests and when an
        operator manually unblocks a user."""
        with self._lock:
            self._attempts.pop(ip, None)

    def reset_all(self) -> None:
        """Wipe every tracked IP. Test-only helper."""
        with self._lock:
            self._attempts.clear()


def _peer(request) -> str:
    try:
        if request.client and request.client.host:
            return request.client.host
    except Exception:
        pass
    return ""


def _is_proxy_hop(host: str) -> bool:
    """Is the socket peer the local reverse proxy (cloudflared)? It
    reaches the app from this machine: loopback, or — in Docker — the
    bridge gateway / a sibling container (172.16.0.0/12). LAN devices
    arrive with their own 192.168.x / 10.x / Tailscale addresses."""
    import ipaddress
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return ip.is_loopback or (
        ip.version == 4 and ip in ipaddress.ip_network("172.16.0.0/12"))


def via_tunnel(request) -> bool:
    """True when the request came through the Cloudflare tunnel (from
    the internet) rather than straight from a device on the LAN."""
    try:
        return _is_proxy_hop(_peer(request)) and bool(
            (request.headers.get("cf-connecting-ip") or "").strip())
    except Exception:
        return False


def client_ip(request) -> str:
    """Best-effort client-IP extraction shared by the handlers.

    Cloudflare Tunnel terminates at a local cloudflared hop, so
    ``request.client.host`` is the SAME proxy IP for every tunneled
    visitor — keying limiters on it lets one external client trip the
    login / PIN / sync lockouts for everyone at once. Cloudflare sets
    the real client IP in ``CF-Connecting-IP`` and overwrites any
    client-supplied value, so it can't be spoofed THROUGH the tunnel.

    It can from the LAN, though: a device talking to the app directly
    could send a different ``CF-Connecting-IP`` on every request, be a
    new "IP" each time, and never be locked out of the adult PIN, the
    PPV PIN or the login (review 2026-10-03). So the forwarded headers
    are believed only when the socket peer is the proxy hop itself;
    everyone else is their own socket address."""
    peer = _peer(request)
    try:
        if _is_proxy_hop(peer):
            cf = request.headers.get("cf-connecting-ip")
            if cf and cf.strip():
                return cf.strip()
            xff = request.headers.get("x-forwarded-for")
            if xff and xff.strip():
                return xff.split(",")[0].strip()
    except Exception:
        pass
    return peer or "unknown"
