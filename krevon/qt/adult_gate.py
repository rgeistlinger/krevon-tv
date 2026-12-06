"""Adult PIN gate — Linux Qt player side.

Python equivalent of mac-player/.../AdultPinGate.swift. Holds the
gated-channels set + unlock-window expiry; the tuner's main loop
calls into this BEFORE dispatching a tune so adult-loop channels
get held behind a PIN overlay instead of playing.

Multi-process design
--------------------
The Linux Qt player runs the Qt GUI + tuner in one process and the
API server in a SEPARATE process (see headless_server.py / Vapor-
style API spawn). They both call ``AdultPinGate.shared()`` but their
``shared()`` returns DIFFERENT singletons because they're different
Python interpreters.

The mutable state (prompt_active, pending_channel, unlocked_until,
last_error) is persisted to ``/tmp/krevon-adult-state.json`` so both
processes see the same view. Snapshot reads from the file with a
short cache; mutations write atomically (tmp file + rename) under
an fcntl.flock so concurrent writers don't tear.

The ``gated_channels`` set stays per-process (only the tuner needs
it for gate decisions; the API never gates anything itself).

Talks to master at:
  GET  /system/adult/gated-channels  (refresh on app start + sync)
  POST /system/adult/unlock          (PIN validation)

Token lives nowhere — the player just remembers an unlock-until
timestamp after a successful unlock. 15-minute window per the
v2 spec, no idle re-lock, manual lock-now via lock_now().
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from typing import Optional, Set

import requests

from krevon.qt import platform_compat

_log = logging.getLogger("Krevon.qt.adult_gate")

# Per the v2 spec — 15-minute wall-clock window from successful PIN.
_WINDOW_SECONDS = 15 * 60

# Shared state file. Both the GUI process (tuner + QML bridge) and
# the API process (player.py endpoints) read/write this. World-
# readable on a single-user kiosk; if that ever changes the file
# perms can tighten without affecting the protocol.
_STATE_PATH = platform_compat.temp_path("krevon-adult-state.json")
# Snapshot cache: avoid re-reading the file on every QTimer tick.
_SNAPSHOT_CACHE_TTL = 0.1  # 100ms — fast enough to feel instant

# fcntl is POSIX-only; on the Linux Qt player it's always available.
# Wrapped so import doesn't blow up on dev machines without it.
try:
    import fcntl  # type: ignore
    _HAVE_FCNTL = True
except Exception:
    _HAVE_FCNTL = False


def _empty_state() -> dict:
    return {
        "prompt_active": False,
        "pending_channel": 0,
        "unlocked_until": 0.0,
        "last_error": None,
        # PIN-entry buffer. Lives here so BOTH the Qt overlay
        # (rendered in the player process) and the API server
        # (handling /channels/digit while the gate is active)
        # see the same in-flight digits. Mutated via
        # append_pin_digit / clear_pin_buffer / pop_pin_digit.
        "pin_buffer": "",
    }


class AdultPinGate:
    """Process-wide singleton. Thread-safe — accessed from the Qt GUI
    thread (overlay), the tuner thread (pre-dispatch intercept), and
    the API thread (web remote endpoints).

    State that must be cross-process (prompt_active, pending_channel,
    unlocked_until, last_error) lives in /tmp/krevon-adult-state.json;
    the per-process lock just protects the local snapshot cache and
    the gated_channels set."""

    _instance: Optional["AdultPinGate"] = None
    _instance_lock = threading.Lock()

    @classmethod
    def shared(cls) -> "AdultPinGate":
        with cls._instance_lock:
            if cls._instance is None:
                cls._instance = AdultPinGate()
            return cls._instance

    # player_state_store key for the persisted gated-channels set.
    # The /tmp shared-state file deliberately holds only the mutable
    # prompt/unlock state (those SHOULD reset on reboot). The channel
    # CLASSIFICATION must survive a reboot so a cold/offline launch
    # gates correctly BEFORE the startup refresh lands — otherwise
    # is_gated() runs against an empty set and adult content plays
    # with no PIN until a later sync populates it (bug report
    # 2026-05-18: several switches with no PIN before it asked; Linux
    # had no persistence at all).
    _GATED_STATE_KEY = "adult_gated_channels"

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._gated_channels: Set[int] = set()
        # True once we have an AUTHORITATIVE list — preloaded from
        # the persisted cache here, or fetched from master this
        # session. gate() is never evaluated until this holds (see
        # ensure_gated_list_loaded).
        self._has_authoritative_list: bool = False
        # Cached copy of the on-disk shared state + when we last read it.
        self._cache: dict = _empty_state()
        self._cache_at: float = 0.0
        # Prime the cache so the first snapshot() call returns whatever
        # another process has already persisted.
        try:
            self._cache = self._read_state_file()
            self._cache_at = time.time()
        except Exception:
            pass
        # Preload the persisted gated set so a cold/offline launch
        # gates before the startup refresh completes.
        try:
            from krevon import player_state_store as _pss
            saved = _pss.load_state().get(self._GATED_STATE_KEY) or []
            preset = {int(c) for c in saved
                      if str(c).lstrip("-").isdigit()}
            if preset:
                self._gated_channels = preset
                self._has_authoritative_list = True
                _log.info("adult gate: preloaded %d gated channel(s) "
                          "from cache", len(preset))
        except Exception as e:
            _log.warning("adult gate: gated-cache preload failed: %s", e)

    # ---------------- shared-state file I/O ----------------

    def _read_state_file(self) -> dict:
        """Read the on-disk shared state. Returns an empty state dict
        if the file is missing or corrupt — callers shouldn't crash
        on first-boot or a half-written file."""
        try:
            with open(_STATE_PATH, "r") as f:
                if _HAVE_FCNTL:
                    try:
                        fcntl.flock(f.fileno(), fcntl.LOCK_SH)
                    except Exception:
                        pass
                data = json.load(f)
            if not isinstance(data, dict):
                return _empty_state()
            out = _empty_state()
            out.update({
                "prompt_active": bool(data.get("prompt_active")),
                "pending_channel": int(data.get("pending_channel") or 0),
                "unlocked_until": float(data.get("unlocked_until") or 0.0),
                "last_error": data.get("last_error"),
                "pin_buffer": str(data.get("pin_buffer") or ""),
            })
            return out
        except FileNotFoundError:
            return _empty_state()
        except Exception as e:
            _log.warning("adult state read failed (%s) — empty", e)
            return _empty_state()

    def _write_state_file(self, state: dict) -> None:
        """Atomic write: tmp file in same dir, then rename. flock
        the destination if available so concurrent writers serialize."""
        tmp = _STATE_PATH + f".tmp.{os.getpid()}"
        try:
            with open(tmp, "w") as f:
                json.dump(state, f)
                f.flush()
                try:
                    os.fsync(f.fileno())
                except Exception:
                    pass
            os.replace(tmp, _STATE_PATH)
        except Exception as e:
            _log.warning("adult state write failed: %s", e)
            try:
                os.unlink(tmp)
            except Exception:
                pass

    def _load_shared(self) -> dict:
        """Returns a fresh copy of the cross-process state, refreshing
        the cache if older than the TTL. Caller must hold self._lock."""
        now = time.time()
        if now - self._cache_at >= _SNAPSHOT_CACHE_TTL:
            self._cache = self._read_state_file()
            self._cache_at = now
        return dict(self._cache)

    def _mutate_shared(self, **changes) -> dict:
        """Read-modify-write the shared state atomically. Caller must
        hold self._lock (per-PROCESS only) — but the GUI process (QML
        overlay digits) and the API process (/channels/digit routing)
        both mutate, so the RMW also serializes CROSS-PROCESS on an
        exclusive flock; without it a digit press racing a buffer-clear
        silently dropped one of the writes (2026-06-10 review — the
        write helper's docstring promised this lock but never took it).
        Returns the new state dict."""
        lock_path = _STATE_PATH + ".lock"
        if not _HAVE_FCNTL:
            # Windows has no fcntl. The single-instance mutex + the
            # per-process threading lock cover the on-TV PIN path
            # (tuner + overlay share one process); the only
            # unserialized racer is the web-remote API child writing
            # a digit. Degrade to an unserialized read-modify-write.
            state = self._read_state_file()
            state.update(changes)
            self._write_state_file(state)
            self._cache = state
            self._cache_at = time.time()
            return state
        try:
            with open(lock_path, "w") as lk:
                try:
                    fcntl.flock(lk.fileno(), fcntl.LOCK_EX)
                except OSError:
                    pass
                state = self._read_state_file()
                state.update(changes)
                self._write_state_file(state)
        except OSError:
            # Lockfile unavailable — degrade to the old unserialized
            # RMW rather than dropping the mutation entirely.
            state = self._read_state_file()
            state.update(changes)
            self._write_state_file(state)
        self._cache = state
        self._cache_at = time.time()
        return state

    # ---------------- state inspection ----------------

    def has_list(self) -> bool:
        """True once a gated-channel list is in hand (from the cache this
        TV kept, or from the master)."""
        with self._lock:
            return self._has_authoritative_list

    def is_gated(self, channel: int) -> bool:
        with self._lock:
            return channel in self._gated_channels

    def is_unlocked(self) -> bool:
        with self._lock:
            state = self._load_shared()
        return time.time() < float(state.get("unlocked_until") or 0.0)

    def snapshot(self) -> dict:
        """Used by the /player/status endpoint + the QML overlay
        binding poller. Returns the immutable snapshot under the
        lock so we don't tear across reads."""
        with self._lock:
            state = self._load_shared()
            gated_count = len(self._gated_channels)
        return {
            "prompt_active": bool(state.get("prompt_active")),
            "pending_channel": int(state.get("pending_channel") or 0),
            "unlocked": time.time() < float(state.get("unlocked_until") or 0.0),
            "gated_channel_count": gated_count,
            "last_error": state.get("last_error"),
            "pin_buffer": str(state.get("pin_buffer") or ""),
        }

    # ---------------- master communication ----------------

    def refresh_gated_channels(self, master_url: str) -> None:
        """Best-effort fetch from master. Failures leave existing
        cache intact so a transient blip doesn't bypass the gate."""
        if not master_url:
            return
        url = master_url.rstrip("/") + "/system/adult/gated-channels"
        try:
            r = requests.get(url, timeout=8,
                             headers={"X-Krevon-API-Version": "1"})
            if not r.ok:
                _log.warning("gated-channels HTTP %s — keeping cache",
                             r.status_code)
                return
            data = r.json() or {}
            chans = data.get("channels") or []
            new = {int(c) for c in chans if isinstance(c, (int, str))
                   and str(c).lstrip("-").isdigit()}
            with self._lock:
                self._gated_channels = new
                self._has_authoritative_list = True
            # Persist so the NEXT cold/offline launch gates before its
            # startup refresh (closes the no-persistence PIN bypass).
            try:
                from krevon import player_state_store as _pss
                # update_state: flock'd RMW — a concurrent channel-
                # recall write in the other process can't drop this key
                # (it's the offline PIN fail-safe).
                _pss.update_state({self._GATED_STATE_KEY: sorted(new)})
            except Exception as e:
                _log.warning("adult gate: gated-cache persist failed: %s", e)
            _log.info("adult gated channels refreshed — %d channel(s)",
                      len(new))
        except Exception as e:
            _log.warning("gated-channels fetch failed (%s) — keeping cache", e)

    def ensure_gated_list_loaded(self, master_url: str) -> None:
        """Guarantee an authoritative gated list before a gate
        decision. No-op (instant) once preloaded-from-cache or a
        refresh has succeeded — so the common path adds zero latency.
        Only a box that has NEVER reached master (hence has no station
        confs to tune anyway) blocks here, once, for the ≤8s refresh.
        This is what makes 'never show adult content without PIN
        verification' hold even in the seconds right after launch /
        before the startup refresh. Called from the tuner before
        gate()."""
        with self._lock:
            if self._has_authoritative_list:
                return
        self.refresh_gated_channels(master_url)

    def submit_pin(self, master_url: str, pin: str) -> bool:
        """POST to master /system/adult/unlock. On HTTP 200 open the
        15-minute window. Returns True on success.

        Always clears pin_buffer so the QML overlay's bullet display
        resets — wrong-PIN retry starts from empty rather than full."""
        if not master_url:
            with self._lock:
                self._mutate_shared(
                    last_error="No master_url configured.",
                    pin_buffer="",
                )
            return False
        url = master_url.rstrip("/") + "/system/adult/unlock"
        try:
            r = requests.post(
                url, json={"pin": pin}, timeout=10,
                headers={"X-Krevon-API-Version": "1"},
            )
            if r.status_code == 200:
                with self._lock:
                    self._mutate_shared(
                        unlocked_until=time.time() + _WINDOW_SECONDS,
                        last_error=None,
                        pin_buffer="",
                    )
                _log.info("adult PIN unlock — window open for %ds",
                          _WINDOW_SECONDS)
                return True
            # Surface master's error message if present.
            try:
                detail = r.json().get("detail") or f"HTTP {r.status_code}"
            except Exception:
                detail = f"HTTP {r.status_code}"
            with self._lock:
                self._mutate_shared(last_error=detail, pin_buffer="")
            _log.info("adult PIN unlock failed: %s", detail)
            return False
        except Exception as e:
            with self._lock:
                self._mutate_shared(
                    last_error=f"Could not reach master: {e}",
                    pin_buffer="",
                )
            _log.warning("adult unlock POST failed: %s", e)
            return False

    # ---------------- PIN-entry buffer ----------------

    def append_pin_digit(self, digit: int) -> str:
        """Append a digit to the shared PIN buffer. Used by both the
        QML overlay's keyboard handler AND the API server's
        /channels/digit route (when the gate is prompt-active). When
        the buffer reaches 4 digits, returns the full PIN — caller
        is responsible for invoking submit_pin (in a worker thread
        if it's the API path; the QML bridge already does this)."""
        # Take the lock for the early-return read too — the rest of
        # this file is meticulous about lock discipline; this one
        # path was reading self._cache outside the lock and could
        # tear if a concurrent _mutate_shared was rewriting the cache
        # at the same moment. Caught by code-review pass 2026-05-03.
        with self._lock:
            if not (0 <= digit <= 9):
                return self._cache.get("pin_buffer", "")
            state = self._load_shared()
            buf = str(state.get("pin_buffer") or "")
            if len(buf) < 4:
                buf = buf + str(digit)
            self._mutate_shared(pin_buffer=buf)
            return buf

    def pop_pin_digit(self) -> str:
        """Backspace: drop the last digit from the buffer."""
        with self._lock:
            state = self._load_shared()
            buf = str(state.get("pin_buffer") or "")
            if buf:
                buf = buf[:-1]
            self._mutate_shared(pin_buffer=buf)
            return buf

    def clear_pin_buffer(self) -> None:
        with self._lock:
            self._mutate_shared(pin_buffer="")

    # ---------------- tune-time orchestration ----------------

    def gate(self, channel: int) -> bool:
        """Return True if the tune to this channel should be HELD
        for PIN. Side-effect: opens the prompt state.

        False → caller proceeds with normal tune."""
        with self._lock:
            if channel not in self._gated_channels:
                return False
            state = self._load_shared()
            if time.time() < float(state.get("unlocked_until") or 0.0):
                return False
            self._mutate_shared(
                pending_channel=int(channel),
                prompt_active=True,
                last_error=None,
            )
        return True

    def consume_pending(self) -> Optional[int]:
        """Called after a successful PIN entry — returns the held
        channel (and clears the prompt) so the caller can resume the
        tune."""
        with self._lock:
            state = self._load_shared()
            ch = int(state.get("pending_channel") or 0) or None
            self._mutate_shared(pending_channel=0, prompt_active=False)
        return ch

    def cancel_prompt(self) -> None:
        with self._lock:
            self._mutate_shared(
                pending_channel=0, prompt_active=False, pin_buffer=""
            )

    def lock_now(self) -> None:
        with self._lock:
            self._mutate_shared(unlocked_until=0.0)
        _log.info("adult lock-now — unlock window cleared")
