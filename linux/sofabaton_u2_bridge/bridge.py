#!/usr/bin/env python3
"""Krevon Linux remote bridge — SofaBaton U2 + FLIRC USB.

Reads evdev events from any attached supported remote and
translates them into HTTP calls against the local player's
/player/* API. Same button assignments as the Mac player, which
reads the remote itself.

Supported remotes (all programmed to emit the SAME keystrokes, so
one keymap drives them all — see build_keymap + REMOTE_NAME_MATCHES):
  * SofaBaton U2 (Bluetooth) — buttons remapped in the SofaBaton
    phone app to the keystrokes build_keymap expects.
  * FLIRC USB IR receiver — buttons taught via flirc_util to emit
    the same keystrokes. See linux/sofabaton_u2_bridge/flirc/ for
    the teaching script + key reference.

Both can be attached at once; every matched evdev node is grabbed
and consumed in parallel.

(Directory + systemd unit are still named `sofabaton_u2_bridge`
for deploy continuity — the bridge predates FLIRC support. A rename
to a neutral `remote_bridge` is deferred to the Phase-2 in-app
remote-settings work.)

Why this lives in its own daemon (not inside the Qt player):
* The Qt player runs as a kiosk app — no convenient place to
  read from /dev/input/* without complicating the GUI thread.
* A separate daemon decouples the lifecycle: pair / unpair the
  U2, restart the bridge, the player keeps running unchanged.
* Easier to add other remotes (Logitech, generic IR) by writing
  another small daemon side-by-side.

Architecture:
* Find both U2 evdev nodes by device name (event numbers shuffle
  across reboots).
* Open them with `grab=True` so the events don't ALSO reach the
  X server / Wayland compositor (which would type letters into
  whatever was focused — we don't want the U2's E button typing
  "z" into Firefox).
* Map evdev keycodes to /player/* HTTP calls. Most are 1:1; a
  few (Vol+/-, Ch+/-, FF, RW) get hold-to-repeat in-process via
  asyncio loops.
* Power button: suppressed (don't sleep / poweroff the box from
  the U2's power button).

Hold-to-scrub / hold-to-volume is implemented natively via
asyncio.sleep loops.
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import signal
import sys
from typing import Optional

import evdev
import requests

LOG = logging.getLogger("sofabaton_u2_bridge")

# Default Krevon player base URL on this same box. /player/* routes
# are mounted on the same FastAPI app the Qt player launches; we
# go through HTTP rather than poking the Qt player directly so
# there's a single source of truth for transport / channel state.
DEFAULT_PLAYER_URL = "http://127.0.0.1:7979"


def player_url(repo: Optional[str] = None) -> str:
    """The player's API on this box, at the port the player listens on:
    its settings' server_port; 7979 for a player set up without one (the
    settings' default); 7978 for a player not set up yet (krevon/
    listen_port.py: new TVs moved to 7978 on 2026-11-30, and this bridge
    still knocked on 7979, so a new TV's remote did nothing)."""
    import json
    import os
    repo = repo or os.environ.get("KREVON_DIR") or os.path.dirname(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    path = os.path.join(repo, "confs", "main_config.json")
    try:
        with open(path, encoding="utf-8") as fh:
            conf = json.load(fh)
    except FileNotFoundError:
        return "http://127.0.0.1:7978"
    except (OSError, ValueError):
        return DEFAULT_PLAYER_URL
    try:
        return f"http://127.0.0.1:{int(conf.get('server_port') or 7979)}"
    except (TypeError, ValueError, AttributeError):
        return DEFAULT_PLAYER_URL

# Holdable keys: keycode → (action, hold_step_seconds, hold_cadence)
# Initial press fires `action` immediately; on hold past
# HOLD_GRACE_SECS, fires `action` again every `cadence` seconds
# until release. The double-tap detection runs server-side in
# /player/playback/seek, so the bridge stays stateless about it.
HOLD_GRACE_SECS = 0.5

# Action targets:
#   ("GET", "/player/volume/up")
#   ("POST", "/player/playback/seek/15")
#
# Some entries also include a hold-step (smaller-magnitude action
# fired during sustained hold): initial ±15 then ±10 every 200ms
# while held.


def build_keymap():
    """Single source of truth for U2 button → /player/* call.

    Mirrors the Sofabaton phone-app assignments used on the Mac
    side (see remotes/sofabaton-u2-mapping.svg). Each value is a
    dict with at least:
      method, path                 — initial press action
      hold_method, hold_path       — optional, fires while held
      hold_cadence                 — seconds between hold ticks

    `None` for the action skips the press (used for Power so
    the U2's power button doesn't trip a system sleep).
    """
    return {
        # ---- Numeric channel-entry pad ----
        evdev.ecodes.KEY_0: {"method": "POST", "path": "/player/channels/digit/0"},
        evdev.ecodes.KEY_1: {"method": "POST", "path": "/player/channels/digit/1"},
        evdev.ecodes.KEY_2: {"method": "POST", "path": "/player/channels/digit/2"},
        evdev.ecodes.KEY_3: {"method": "POST", "path": "/player/channels/digit/3"},
        evdev.ecodes.KEY_4: {"method": "POST", "path": "/player/channels/digit/4"},
        evdev.ecodes.KEY_5: {"method": "POST", "path": "/player/channels/digit/5"},
        evdev.ecodes.KEY_6: {"method": "POST", "path": "/player/channels/digit/6"},
        evdev.ecodes.KEY_7: {"method": "POST", "path": "/player/channels/digit/7"},
        evdev.ecodes.KEY_8: {"method": "POST", "path": "/player/channels/digit/8"},
        evdev.ecodes.KEY_9: {"method": "POST", "path": "/player/channels/digit/9"},

        # ---- E (commit channel buffer) ----
        # User remapped E → "Z" in the Sofabaton app so it arrives
        # as KEY_Z here. /channels/commit flushes the digit buffer
        # immediately and tunes.
        evdev.ecodes.KEY_Z: {"method": "POST", "path": "/player/channels/commit"},

        # ---- Dash (previous channel / TV "Last") ----
        # Mapped to "X". /channels/prev_channel toggles to whichever
        # channel was tuned before the current one.
        evdev.ecodes.KEY_X: {"method": "POST", "path": "/player/channels/prev_channel"},

        # ---- D-pad arrows + OK + Back: forward to WebView via JS ----
        # device.grab() takes exclusive ownership of the U2's evdev
        # nodes (necessary so digit/letter presses don't type into
        # desktop windows). That means the kiosk Qt WebView never
        # sees these key events natively — we have to forward them
        # via /player/web_key, which the QT tuner converts into a JS
        # KeyboardEvent dispatched into the loaded page.
        evdev.ecodes.KEY_UP:      {"method": "POST", "path": "/player/web_key/ArrowUp"},
        evdev.ecodes.KEY_DOWN:    {"method": "POST", "path": "/player/web_key/ArrowDown"},
        evdev.ecodes.KEY_LEFT:    {"method": "POST", "path": "/player/web_key/ArrowLeft"},
        evdev.ecodes.KEY_RIGHT:   {"method": "POST", "path": "/player/web_key/ArrowRight"},
        evdev.ecodes.KEY_KPENTER: {"method": "POST", "path": "/player/web_key/Enter"},
        evdev.ecodes.KEY_ENTER:   {"method": "POST", "path": "/player/web_key/Enter"},
        evdev.ecodes.KEY_ESC:     {"method": "POST", "path": "/player/web_key/Escape"},

        # ---- Volume (consumer + key_code variants) ----
        # Hold-to-repeat at 150ms/15%. Server-side double-tap doesn't
        # apply to volume.
        evdev.ecodes.KEY_VOLUMEUP: {
            "method": "GET", "path": "/player/volume/up",
            "hold_method": "GET", "hold_path": "/player/volume/up",
            "hold_cadence": 0.15,
        },
        # Vol- arrives as plain "v" — user remapped in Sofabaton app
        # to dodge the macOS MediaRemote leak (carried over to Linux
        # for cross-platform parity).
        evdev.ecodes.KEY_V: {
            "method": "GET", "path": "/player/volume/down",
            "hold_method": "GET", "hold_path": "/player/volume/down",
            "hold_cadence": 0.15,
        },
        evdev.ecodes.KEY_MUTE: {"method": "GET", "path": "/player/volume/mute"},
        # All-letters contract (2026-06-11, sofabaton-u2-mapping.svg):
        # remotes remapped so EVERY button sends a plain letter — the
        # Mac native handler (KrevonPlayer 1.0.70+) can't see consumer
        # codes at all, so the SofaBaton profiles moved Vol+/Mute/
        # Play/Stop/FF to u/n/p/o(/l). The bridge accepts BOTH the
        # letters and the legacy consumer codes for compatibility.
        evdev.ecodes.KEY_U: {
            "method": "GET", "path": "/player/volume/up",
            "hold_method": "GET", "hold_path": "/player/volume/up",
            "hold_cadence": 0.15,
        },
        evdev.ecodes.KEY_N: {"method": "GET", "path": "/player/volume/mute"},

        # ---- Play / Pause / Stop ----
        evdev.ecodes.KEY_PLAYPAUSE: {"method": "POST", "path": "/player/playback/toggle"},
        evdev.ecodes.KEY_P:         {"method": "POST", "path": "/player/playback/toggle"},
        evdev.ecodes.KEY_O:         {"method": "POST", "path": "/player/commands/stop"},
        evdev.ecodes.KEY_STOP:      {"method": "POST", "path": "/player/commands/stop"},
        evdev.ecodes.KEY_STOPCD:    {"method": "POST", "path": "/player/commands/stop"},

        # ---- Seek (PPV transport) ----
        # Initial press: ±15s. Hold past 500ms: ±10s every 200ms
        # ("hold-to-scrub"). Double-tap detection (single+single
        # within 500ms → +60s) is server-side in /playback/seek so
        # the bridge stays stateless.
        evdev.ecodes.KEY_J: {  # RW (mapped to J in Sofabaton app)
            "method": "POST", "path": "/player/playback/seek/-15",
            "hold_method": "POST", "hold_path": "/player/playback/seek/-10",
            "hold_cadence": 0.20, "hold_grace": 0.5,
        },
        evdev.ecodes.KEY_K: {  # FF (K)
            "method": "POST", "path": "/player/playback/seek/15",
            "hold_method": "POST", "hold_path": "/player/playback/seek/10",
            "hold_cadence": 0.20, "hold_grace": 0.5,
        },
        evdev.ecodes.KEY_L: {  # FF alias (l) — matches the Mac handler
            "method": "POST", "path": "/player/playback/seek/15",
            "hold_method": "POST", "hold_path": "/player/playback/seek/10",
            "hold_cadence": 0.20, "hold_grace": 0.5,
        },
        # Some U2 firmwares emit consumer rewind/fast_forward as a
        # secondary path; map them to the same actions as J/K so
        # we're robust to either.
        evdev.ecodes.KEY_REWIND: {
            "method": "POST", "path": "/player/playback/seek/-15",
            "hold_method": "POST", "hold_path": "/player/playback/seek/-10",
            "hold_cadence": 0.20, "hold_grace": 0.5,
        },
        evdev.ecodes.KEY_FASTFORWARD: {
            "method": "POST", "path": "/player/playback/seek/15",
            "hold_method": "POST", "hold_path": "/player/playback/seek/10",
            "hold_cadence": 0.20, "hold_grace": 0.5,
        },

        # ---- Channel up/down (Page Up/Down on remapped U2) ----
        evdev.ecodes.KEY_PAGEUP: {
            "method": "GET", "path": "/player/channels/up",
            "hold_method": "GET", "hold_path": "/player/channels/up",
            "hold_cadence": 0.80, "hold_grace": 0.5,
        },
        evdev.ecodes.KEY_PAGEDOWN: {
            "method": "GET", "path": "/player/channels/down",
            "hold_method": "GET", "hold_path": "/player/channels/down",
            "hold_cadence": 0.80, "hold_grace": 0.5,
        },

        # ---- Spares + special-purpose ----
        # Color buttons — match the Mac player + the
        # sofabaton-u2-mapping.svg: Red/Green/Yellow/Blue tune fixed
        # channels 2/3/4/5 (Weather / PPV / Games / DVD) via the
        # GET /player/channels/{n} route (same endpoint the Mac
        # shell_command curls). Linux had only Red (→ ppv) wired and
        # Green/Yellow/Blue as noop — out of sync until now.
        # Red → ch 2 (Weather, reserved) (Q in Sofabaton app)
        evdev.ecodes.KEY_Q: {"method": "GET", "path": "/player/channels/2"},
        # Home → Guide (H)
        evdev.ecodes.KEY_H: {"method": "POST", "path": "/player/channels/guide"},
        # Record → CC toggle (R)
        evdev.ecodes.KEY_R: {"method": "POST", "path": "/player/subtitles/toggle"},
        # Menu → on-TV Settings overlay toggle. The Sofabaton Menu
        # button was reprogrammed (m → a → c, see backlog/
        # on_tv_settings.md) so the hardware now sends 'c' = KEY_C
        # on Linux evdev. KEY_M is the legacy mapping (the original
        # Menu keystroke before the remap) — kept as a harmless noop
        # for any unit still on the old assignment.
        evdev.ecodes.KEY_C: {"method": "POST", "path": "/player/settings/toggle"},
        evdev.ecodes.KEY_M: {"noop": True},
        # Info → re-show the channel-info banner (cable-TV-style
        # "press Info to see what's on" affordance). Banner auto-
        # fades after 4s on tune-in; this lets the user summon it
        # back without cycling channels.
        evdev.ecodes.KEY_I: {"method": "POST", "path": "/player/info_banner"},
        evdev.ecodes.KEY_S: {"noop": True},
        # Green → ch 3 (PPV), Yellow → ch 4 (Games), Blue → ch 5 (DVD)
        evdev.ecodes.KEY_G: {"method": "GET", "path": "/player/channels/3"},
        evdev.ecodes.KEY_Y: {"method": "GET", "path": "/player/channels/4"},
        evdev.ecodes.KEY_B: {"method": "GET", "path": "/player/channels/5"},

        # ---- Power: suppress, don't pass through ----
        # The U2's power button maps to KEY_POWER on the consumer
        # node. Linux desktops typically respond to KEY_POWER by
        # showing a shutdown dialog. We grab the device exclusively
        # so it never reaches the desktop, then drop it here.
        evdev.ecodes.KEY_POWER: {"noop": True},
    }


# ---- Device discovery ----------------------------------------------------

# Device-name substrings for every remote class this bridge drives.
# All supported remotes are PROGRAMMED to emit the same keystrokes
# (Sofabaton: in the phone app; FLIRC: via flirc_util — see
# linux/sofabaton_u2_bridge/flirc/), so one keymap (build_keymap)
# serves all of them. Adding a new remote type that can be made to
# send the same keys is just a new substring here.
#
#   "sofabaton" → SofaBaton U2 (Bluetooth), evdev name "SofaBaton…"
#   "flirc"     → FLIRC USB IR receiver, evdev name "flirc.tv flirc…"
REMOTE_NAME_MATCHES = ("sofabaton", "flirc")


def find_remote_devices():
    """Locate every supported remote's evdev node(s) by name. Event
    numbers shuffle across reboots / replug, but device names stay
    stable. Matches any device whose name contains one of
    REMOTE_NAME_MATCHES (case-insensitive). A box can have more than
    one remote attached at once (e.g. SofaBaton in hand + FLIRC
    receiving a second physical remote) — all matched nodes are
    grabbed and consumed in parallel."""
    found = []
    for path in evdev.list_devices():
        try:
            dev = evdev.InputDevice(path)
        except Exception as e:
            LOG.debug("skip %s: %s", path, e)
            continue
        name_l = dev.name.lower()
        if any(m in name_l for m in REMOTE_NAME_MATCHES):
            found.append(dev)
            LOG.info("found remote node: %s — %s", dev.path, dev.name)
        else:
            dev.close()       # looked again every few seconds while waiting
    return found


WAIT_SECONDS = 5


async def wait_for_remote(stop_event: asyncio.Event) -> list:
    """The remotes there are now, or wait for one. A TV with no remote
    paired or plugged in yet waits quietly instead of exiting with an
    ERROR for systemd to restart every 5 seconds (2026-12-03: a Linux
    player with no remote had restarted 147,509 times). Empty when asked
    to stop."""
    devs = find_remote_devices()
    if devs:
        return devs
    LOG.info("no remote yet: waiting for one (a SofaBaton paired or a FLIRC "
             "plugged in; names containing %s)", ", ".join(REMOTE_NAME_MATCHES))
    while not stop_event.is_set():
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=WAIT_SECONDS)
        except asyncio.TimeoutError:
            pass
        if stop_event.is_set():
            break
        devs = find_remote_devices()
        if devs:
            return devs
    return []


# ---- HTTP helper ----------------------------------------------------------

class PlayerClient:
    """Thin wrapper around requests.Session with a default timeout
    + base URL. Calls are fire-and-forget — we don't surface errors
    to the user (button presses should feel instant). Logs at debug
    level on failure so we can correlate later if something breaks."""

    def __init__(self, base_url: str, follow_settings: bool = False):
        self.base_url = base_url.rstrip("/")
        # True when the URL came from the player's settings rather than
        # --player-url: a TV set up after the bridge started (or moved to
        # another port) is found again when a press can't reach it.
        self._follow = follow_settings
        self._session = requests.Session()

    def call(self, method: str, path: str) -> None:
        url = self.base_url + path
        try:
            r = self._session.request(method, url, timeout=2)
            if not r.ok:
                LOG.debug("%s %s → %s", method, path, r.status_code)
        except requests.ConnectionError as e:
            LOG.debug("%s %s failed: %s", method, path, e)
            if self._follow:
                now = player_url().rstrip("/")
                if now != self.base_url:
                    LOG.info("the player is at %s now", now)
                    self.base_url = now
                    self.call(method, path)
        except requests.RequestException as e:
            LOG.debug("%s %s failed: %s", method, path, e)


# ---- Hold-loop manager ---------------------------------------------------

class HoldManager:
    """Per-key asyncio task that fires the hold action repeatedly
    while the key is down. Started on KEY_DOWN, cancelled on
    KEY_UP. Each key gets at most one hold task at a time."""

    def __init__(self, client: PlayerClient):
        self._client = client
        self._tasks: dict[int, asyncio.Task] = {}

    def start(self, keycode: int, action: dict) -> None:
        # Cancel any prior hold task for this key (handles repeat-pair
        # spam during a flap).
        self.stop(keycode)
        self._tasks[keycode] = asyncio.create_task(
            self._loop(keycode, action),
            name=f"u2-hold-{keycode}",
        )

    def stop(self, keycode: int) -> None:
        task = self._tasks.pop(keycode, None)
        if task and not task.done():
            task.cancel()

    def stop_all(self) -> None:
        for task in list(self._tasks.values()):
            if not task.done():
                task.cancel()
        self._tasks.clear()

    async def _loop(self, keycode: int, action: dict) -> None:
        grace = action.get("hold_grace", HOLD_GRACE_SECS)
        cadence = action["hold_cadence"]
        method = action["hold_method"]
        path = action["hold_path"]
        try:
            await asyncio.sleep(grace)
            while True:
                self._client.call(method, path)
                await asyncio.sleep(cadence)
        except asyncio.CancelledError:
            pass


# ---- Main event loop -----------------------------------------------------

async def consume_device(dev: evdev.InputDevice, keymap: dict, client: PlayerClient,
                        hold_mgr: HoldManager) -> None:
    """Loop forever pulling events from a single evdev node and
    dispatching button-down / button-up to the right action.

    Returns cleanly on device disappearance (BT disconnect, USB
    unplug — evdev raises OSError on the next read). The outer
    `main_async` watches for any consumer ending and exits non-zero
    so systemd restarts the bridge and re-scans for fresh evdev
    nodes. Without this re-scan, the bridge sits forever with
    stale file descriptors pointing at gone-away device nodes.
    """
    LOG.info("consuming %s (%s)", dev.path, dev.name)
    try:
        async for event in dev.async_read_loop():
            if event.type != evdev.ecodes.EV_KEY:
                continue
            ke = evdev.categorize(event)
            keycode = ke.scancode
            keystate = ke.keystate  # 0 = up, 1 = down, 2 = hold (auto-repeat)

            action = keymap.get(keycode)
            if action is None:
                LOG.debug("unmapped keycode %s state=%s", keycode, keystate)
                continue
            if action.get("noop"):
                # Spare buttons + Power: device.grab() already absorbed
                # the event so it can't leak to desktop windows. No
                # action to take here.
                continue

            if keystate == 1:  # DOWN
                method = action.get("method")
                path = action.get("path")
                if method and path:
                    client.call(method, path)
                if "hold_path" in action:
                    hold_mgr.start(keycode, action)
            elif keystate == 0:  # UP
                hold_mgr.stop(keycode)
            # keystate 2 (auto-repeat) — ignore; our hold loop drives
            # cadence.
    except (OSError, asyncio.CancelledError) as e:
        # OSError = device disappeared (BT disconnect, USB unplug,
        # ENODEV from kernel). CancelledError = main_async cancelling
        # us during shutdown. Either way, return cleanly so main_async
        # notices the consumer ended and decides whether to exit non-
        # zero (device-lost — systemd restart desired) or zero
        # (shutdown — clean exit).
        LOG.info("consumer %s ending: %s", dev.path, e)


async def main_async(args: argparse.Namespace) -> int:
    # Graceful shutdown on SIGTERM / SIGINT, also while waiting for a remote.
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop_event.set)

    devs = await wait_for_remote(stop_event)
    if not devs:
        LOG.info("shutting down")
        return 0

    # Grab exclusively so the desktop doesn't ALSO receive the events.
    # Without grab=True, every U2 number-pad press would type a digit
    # into whatever desktop window has focus.
    for dev in devs:
        try:
            dev.grab()
            LOG.info("grabbed %s", dev.path)
        except OSError as e:
            LOG.warning("could not grab %s (%s) — events may leak to desktop", dev.path, e)

    client = PlayerClient(args.player_url,
                          follow_settings=getattr(args, "follow_settings", False))
    keymap = build_keymap()
    hold_mgr = HoldManager(client)

    # Per-device consumer task.
    tasks = [asyncio.create_task(consume_device(dev, keymap, client, hold_mgr)) for dev in devs]

    LOG.info("bridge ready — %s device(s), player=%s", len(devs), args.player_url)

    # Wait for EITHER an explicit shutdown signal OR any consumer
    # task ending unexpectedly (BT disconnect → evdev OSError →
    # consume_device returns). Without this, a disconnect would
    # leave the bridge running forever with stale file descriptors
    # and the U2 would appear "dead" until manual restart.
    stop_task = asyncio.create_task(stop_event.wait())
    done, _pending = await asyncio.wait(
        [stop_task, *tasks],
        return_when=asyncio.FIRST_COMPLETED,
    )

    consumer_ended = any(t in done for t in tasks)
    explicit_stop = stop_event.is_set()

    if explicit_stop:
        LOG.info("shutting down")
        exit_code = 0
    else:
        # A consumer task ended on its own — device almost certainly
        # disappeared. Exit non-zero so systemd Restart=on-failure
        # kicks the bridge back up; the fresh process re-scans evdev
        # nodes and picks up whatever the device came back as.
        # A remote going away (Bluetooth asleep or out of range, a
        # receiver unplugged) is ordinary: INFO, not a warning in the log.
        LOG.info(
            "the remote went away (disconnected?) — exiting so systemd "
            "starts the bridge again, which waits for it to come back"
        )
        exit_code = 1
        # Make sure we don't leak the stop-event wait.
        stop_task.cancel()

    hold_mgr.stop_all()
    for task in tasks:
        task.cancel()
    for dev in devs:
        try:
            dev.ungrab()
        except OSError:
            pass
    return exit_code


# ---- inside the player ------------------------------------------------------
#
# The Linux player runs the bridge itself on a thread of its own, as the
# Windows player does (2026-12-04: "dont like the remote bridge is
# separate"): no second program to install. A box that already runs this
# file as the sofabaton-u2-bridge service keeps it, and the player leaves
# the remote to it (krevon_player_qt.py checks the service first). Same
# keymap, same calls; when the remote goes away the thread waits for it to
# come back instead of exiting for systemd to restart it.

_THREAD = {"loop": None, "stop": None, "thread": None}


def _in_input_group() -> bool:
    import grp
    import os
    try:
        gid = grp.getgrnam("input").gr_gid
    except KeyError:
        return True          # no such group here: nothing to say
    return gid in os.getgroups() or os.getegid() == gid


async def serve(base_url: str, stop: asyncio.Event) -> None:
    """Drive the player from every attached remote until `stop` is set."""
    if not _in_input_group():
        LOG.info("remote: this user is not in the input group, so the player "
                 "cannot read a SofaBaton or FLIRC remote (sudo bash "
                 "install/system-deps.sh adds it; then log out and in again)")
    client = PlayerClient(base_url)
    keymap = build_keymap()
    while not stop.is_set():
        devs = await wait_for_remote(stop)
        if not devs:
            return
        for dev in devs:
            try:
                dev.grab()
                LOG.info("grabbed %s", dev.path)
            except OSError as e:
                LOG.info("could not grab %s (%s): its keys may also reach the desktop", dev.path, e)
        hold_mgr = HoldManager(client)
        tasks = [asyncio.create_task(consume_device(dev, keymap, client, hold_mgr)) for dev in devs]
        LOG.info("remote ready in the player — %s device(s)", len(devs))
        stop_task = asyncio.create_task(stop.wait())
        await asyncio.wait([stop_task, *tasks], return_when=asyncio.FIRST_COMPLETED)
        hold_mgr.stop_all()
        for task in (*tasks, stop_task):
            task.cancel()
        for dev in devs:
            try:
                dev.ungrab()
            except OSError:
                pass
            try:
                dev.close()
            except Exception:  # noqa: BLE001
                pass
        if not stop.is_set():
            LOG.info("the remote went away (asleep, out of range or unplugged): "
                     "waiting for it to come back")


def start_in_thread(base_url: str) -> None:
    """Start serve() on a daemon thread with its own event loop."""
    import threading
    if _THREAD["thread"] is not None:
        return
    loop = asyncio.new_event_loop()
    stop = asyncio.Event()

    def run() -> None:
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(serve(base_url, stop))
        except Exception as e:  # noqa: BLE001 — the remote never takes the player down
            LOG.warning("remote bridge stopped: %s", e)
        finally:
            loop.close()

    _THREAD.update(loop=loop, stop=stop,
                   thread=threading.Thread(target=run, name="remote-bridge", daemon=True))
    _THREAD["thread"].start()


def stop_in_thread() -> None:
    loop, stop, thread = _THREAD["loop"], _THREAD["stop"], _THREAD["thread"]
    if loop is None or thread is None:
        return
    try:
        loop.call_soon_threadsafe(stop.set)
    except RuntimeError:     # the loop already ended
        pass
    thread.join(timeout=3)
    _THREAD.update(loop=None, stop=None, thread=None)


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--player-url", default=None,
                   help="Krevon player base URL (default: this box's "
                        "player, at the port in its settings)")
    p.add_argument("--log-level", default="INFO",
                   choices=("DEBUG", "INFO", "WARNING", "ERROR"))
    args = p.parse_args()
    args.follow_settings = not args.player_url
    if not args.player_url:
        args.player_url = player_url()

    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    try:
        return asyncio.run(main_async(args))
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
