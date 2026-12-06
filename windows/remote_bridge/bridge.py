#!/usr/bin/env python3
"""Krevon Windows remote bridge — SofaBaton U2 + FLIRC USB (+ any HID remote).

Windows-side equivalent of the Linux ``sofabaton_u2_bridge`` daemon
(``linux/sofabaton_u2_bridge/bridge.py``) and the Mac player's Karabiner
config. Same mental model, same button assignments, same /player/* HTTP
calls — only the input plumbing differs because Windows has no evdev.

WHY THIS EXISTS
    The Krevon Qt player is a kiosk app that takes channel/menu/transport
    commands over its local HTTP API (``/player/channels/*``,
    ``/player/web_key/*``, ``/player/settings/toggle`` …). On Linux a
    physical remote is bridged to that API by grabbing its evdev node.
    Windows has no evdev, so a remote paired as a BLE/USB HID keyboard just
    leaks keystrokes into whatever window has focus and never reaches the
    player. This daemon closes that gap.

HOW IT WORKS (the Windows analogue of evdev ``device.grab()``)
    Installs a global low-level keyboard hook (``WH_KEYBOARD_LL``) via
    ctypes — no third-party package, so it bundles cleanly with PyInstaller.
    For every key-down/up the hook:
      * looks the virtual-key code up in KEYMAP (the bible below),
      * fires the mapped /player/* call (fire-and-forget, off-thread so the
        hook proc stays fast — Windows silently drops a hook that blocks
        past LowLevelHooksTimeout), and
      * SUPPRESSES that key (returns 1) so it does NOT also type into the
        focused window — the same exclusivity evdev ``grab()`` gives us on
        Linux. Keys that are NOT in the map are passed straight through, so
        a regular keyboard keeps working for everything except the handful
        of remote buttons.

    Hold-to-repeat (Vol±, Ch±, FF/RW) is driven by per-key threads, exactly
    like the Linux bridge's asyncio HoldManager: initial press fires once,
    then after a grace period the hold action repeats at a fixed cadence
    until key-up. Windows auto-repeat key-downs are de-duped (a key already
    held fires nothing; the hold thread owns cadence).

⚠️ KEEP THE KEYMAP IN SYNC WITH LINUX. The canonical button→action "bible"
   is ``build_keymap()`` in ``linux/sofabaton_u2_bridge/bridge.py`` (and the
   art in ``remotes/sofabaton-u2-mapping.svg``). This file expresses the
   SAME assignments in Windows virtual-key codes. The two namespaces differ
   (evdev KEY_* vs Win32 VK_*) so the dict can't be literally shared, but
   any button-assignment change must be made in BOTH. The all-letters
   contract (2026-06-11) means the remotes emit plain letters for almost
   everything (E→z, Vol-→v, Mute→n, Play→p, Stop→o, FF→l, Menu→c …); the
   legacy media/consumer keys are also accepted for robustness.

USAGE
    Run it alongside the player (the player must be up WITH its API — i.e.
    NOT launched with --no-api):

        python windows\\remote_bridge\\bridge.py

    Bring-up helpers:
        --diagnose     print the VK code/name of every key, take NO action
                       and SUPPRESS NOTHING. Press each remote button to see
                       exactly what it sends on Windows before trusting the
                       map.
        --no-suppress  act on mapped keys but let them through too (so your
                       keyboard still types while you test).
        --player-url   point at a non-default player (default 127.0.0.1:7979)
"""
from __future__ import annotations

import argparse
import ctypes
import logging
import os
import queue
import sys
import threading
from ctypes import wintypes

import requests

_IS_WINDOWS = sys.platform == "win32"


def _configure_stdio_utf8() -> None:
    """Force stdout/stderr to UTF-8 on Windows.

    The argparse help/description and some log lines contain non-Latin-1
    glyphs (``→`` / ``±`` / ``…``). The Windows console defaults to cp1252,
    so printing them raises ``UnicodeEncodeError`` ("'charmap' codec can't
    encode"). Reconfiguring to UTF-8 (errors=replace) fixes it. No-op off
    Windows. Best-effort: streams that can't reconfigure are skipped. Same
    fix the Qt player applies via platform_compat.configure_stdio_utf8 —
    inlined here to keep the bridge dependency-free."""
    if not _IS_WINDOWS:
        return
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
        except (AttributeError, ValueError, OSError):
            pass

LOG = logging.getLogger("krevon_remote_bridge")

# Default Krevon player base URL on this same box. /player/* routes are
# mounted on the FastAPI app the Qt player launches; we go through HTTP
# rather than poking Qt directly so there's one source of truth for
# transport / channel state (identical rationale to the Linux bridge).
DEFAULT_PLAYER_URL = "http://127.0.0.1:7979"

# Initial press fires immediately; on hold past this grace it repeats at
# the per-key cadence until release. Matches the Linux bridge.
HOLD_GRACE_SECS = 0.5


# ---- Win32 virtual-key constants ----------------------------------------
# Only the ones we map. Letters/digits use their ASCII value as the VK code
# ('A'==0x41 … 'Z'==0x5A, '0'==0x30 … '9'==0x39), which is the Win32 rule.
VK = {
    # digits
    "0": 0x30, "1": 0x31, "2": 0x32, "3": 0x33, "4": 0x34,
    "5": 0x35, "6": 0x36, "7": 0x37, "8": 0x38, "9": 0x39,
    # letters used by the all-letters remote contract
    "B": 0x42, "C": 0x43, "G": 0x47, "H": 0x48, "I": 0x49,
    "J": 0x4A, "K": 0x4B, "L": 0x4C, "M": 0x4D, "N": 0x4E,
    "O": 0x4F, "P": 0x50, "Q": 0x51, "R": 0x52, "S": 0x53,
    "U": 0x55, "V": 0x56, "X": 0x58, "Y": 0x59, "Z": 0x5A,
    # navigation / editing
    "RETURN": 0x0D, "ESCAPE": 0x1B, "PRIOR": 0x21, "NEXT": 0x22,
    "LEFT": 0x25, "UP": 0x26, "RIGHT": 0x27, "DOWN": 0x28,
    # consumer / media (legacy compat — remotes may still emit these)
    "VOLUME_MUTE": 0xAD, "VOLUME_DOWN": 0xAE, "VOLUME_UP": 0xAF,
    "MEDIA_NEXT_TRACK": 0xB0, "MEDIA_PREV_TRACK": 0xB1,
    "MEDIA_STOP": 0xB2, "MEDIA_PLAY_PAUSE": 0xB3,
    # power button — the U2's Power maps here; we SUPPRESS it so it can't
    # sleep/shutdown the box (mirrors the Linux KEY_POWER noop).
    "SLEEP": 0x5F,
}

# While the player's on-screen keyboard is open, a real keyboard's typing
# keys go to the window as text instead of acting as remote keys (2026-12-03:
# "it wont accept input from the physical keyboard"; H, C, Q and the digits
# are remote keys). The player sets this to SettingsState.kb_is_active when
# it starts the bridge in-process; standalone it stays off. Arrows, Return
# and Escape keep their remote meaning: they drive the keyboard.
TYPING_ACTIVE = None


def is_player_window(window_pid: int, title: str, own_pid: int) -> bool:
    """The player's own window: in the player's process (the bridge runs
    inside it), or titled exactly "Krevon" when the bridge runs on its
    own. Any title containing "krevon" used to count, so every portal page
    ("Clients - Krevon") and an Explorer window on the Krevon Player
    folder lost their keys to the TV (release review 2026-12-04)."""
    if window_pid and window_pid == own_pid:
        return True
    return title.strip() == "Krevon"


def is_typing_key(vk: int) -> bool:
    return (0x30 <= vk <= 0x39 or 0x41 <= vk <= 0x5A or vk in (0x08, 0x20)
            or 0x60 <= vk <= 0x6F or 0xBA <= vk <= 0xC0 or 0xDB <= vk <= 0xDF)


# Reverse table for readable --diagnose output.
_VK_NAME = {code: name for name, code in VK.items()}


def build_keymap():
    """VK code → /player/* action. Mirrors the Linux ``build_keymap()``
    button-for-button (see the module docstring's sync warning).

    Each value is a dict with at least ``method``/``path`` (initial press).
    Holdable buttons add ``hold_method``/``hold_path``/``hold_cadence``
    (and optionally ``hold_grace``). ``{"noop": True}`` swallows the key
    (Power, spares) without acting — same as the Linux noop entries.
    """
    return {
        # ---- Numeric channel-entry pad ----
        VK["0"]: {"method": "POST", "path": "/player/channels/digit/0"},
        VK["1"]: {"method": "POST", "path": "/player/channels/digit/1"},
        VK["2"]: {"method": "POST", "path": "/player/channels/digit/2"},
        VK["3"]: {"method": "POST", "path": "/player/channels/digit/3"},
        VK["4"]: {"method": "POST", "path": "/player/channels/digit/4"},
        VK["5"]: {"method": "POST", "path": "/player/channels/digit/5"},
        VK["6"]: {"method": "POST", "path": "/player/channels/digit/6"},
        VK["7"]: {"method": "POST", "path": "/player/channels/digit/7"},
        VK["8"]: {"method": "POST", "path": "/player/channels/digit/8"},
        VK["9"]: {"method": "POST", "path": "/player/channels/digit/9"},

        # ---- E (commit channel buffer) → 'Z' in the SofaBaton app ----
        VK["Z"]: {"method": "POST", "path": "/player/channels/commit"},
        # ---- Dash / "Last" (previous channel) → 'X' ----
        VK["X"]: {"method": "POST", "path": "/player/channels/prev_channel"},

        # ---- D-pad + OK + Back → forward into the WebView via /web_key ----
        # The hook grabs these exclusively (like evdev grab), so the kiosk
        # WebView never sees them natively; /player/web_key/{name} turns
        # them into a JS KeyboardEvent dispatched into the loaded page.
        VK["UP"]:     {"method": "POST", "path": "/player/web_key/ArrowUp"},
        VK["DOWN"]:   {"method": "POST", "path": "/player/web_key/ArrowDown"},
        VK["LEFT"]:   {"method": "POST", "path": "/player/web_key/ArrowLeft"},
        VK["RIGHT"]:  {"method": "POST", "path": "/player/web_key/ArrowRight"},
        VK["RETURN"]: {"method": "POST", "path": "/player/web_key/Enter"},
        VK["ESCAPE"]: {"method": "POST", "path": "/player/web_key/Escape"},

        # ---- Volume: the remote's letters and the keyboard's own volume
        # keys (a laptop's keys, the touch bar), hold-to-repeat ----
        # While Krevon is in front the player changes the Windows volume
        # itself and shows its own volume bar, as on Linux, and Windows
        # shows no pop-up (2026-11-30). With Krevon in the background the
        # hook leaves them to Windows (foreground_only).
        VK["VOLUME_UP"]: {
            "method": "GET", "path": "/player/volume/up",
            "hold_method": "GET", "hold_path": "/player/volume/up",
            "hold_cadence": 0.15,
        },
        VK["VOLUME_DOWN"]: {
            "method": "GET", "path": "/player/volume/down",
            "hold_method": "GET", "hold_path": "/player/volume/down",
            "hold_cadence": 0.15,
        },
        VK["VOLUME_MUTE"]: {"method": "GET", "path": "/player/volume/mute"},
        VK["U"]: {
            "method": "GET", "path": "/player/volume/up",
            "hold_method": "GET", "hold_path": "/player/volume/up",
            "hold_cadence": 0.15,
        },
        VK["V"]: {
            "method": "GET", "path": "/player/volume/down",
            "hold_method": "GET", "hold_path": "/player/volume/down",
            "hold_cadence": 0.15,
        },
        VK["N"]: {"method": "GET", "path": "/player/volume/mute"},

        # ---- Play / Pause / Stop ----
        VK["P"]: {"method": "POST", "path": "/player/playback/toggle"},
        VK["MEDIA_PLAY_PAUSE"]: {"method": "POST", "path": "/player/playback/toggle"},
        VK["O"]: {"method": "POST", "path": "/player/commands/stop"},
        VK["MEDIA_STOP"]: {"method": "POST", "path": "/player/commands/stop"},

        # ---- Seek (PPV transport). Initial ±15s; hold past 0.5s = ±10s
        # every 0.2s. Double-tap (+60s) detection is server-side in
        # /playback/seek, so the bridge stays stateless. ----
        VK["J"]: {  # RW
            "method": "POST", "path": "/player/playback/seek/-15",
            "hold_method": "POST", "hold_path": "/player/playback/seek/-10",
            "hold_cadence": 0.20, "hold_grace": 0.5,
        },
        VK["K"]: {  # FF
            "method": "POST", "path": "/player/playback/seek/15",
            "hold_method": "POST", "hold_path": "/player/playback/seek/10",
            "hold_cadence": 0.20, "hold_grace": 0.5,
        },
        VK["L"]: {  # FF alias (matches the Mac/Linux handler)
            "method": "POST", "path": "/player/playback/seek/15",
            "hold_method": "POST", "hold_path": "/player/playback/seek/10",
            "hold_cadence": 0.20, "hold_grace": 0.5,
        },
        # Some remotes emit consumer prev/next-track for RW/FF — map them
        # to the same actions so we're robust to either (Linux maps the
        # analogous KEY_REWIND/KEY_FASTFORWARD).
        VK["MEDIA_PREV_TRACK"]: {
            "method": "POST", "path": "/player/playback/seek/-15",
            "hold_method": "POST", "hold_path": "/player/playback/seek/-10",
            "hold_cadence": 0.20, "hold_grace": 0.5,
        },
        VK["MEDIA_NEXT_TRACK"]: {
            "method": "POST", "path": "/player/playback/seek/15",
            "hold_method": "POST", "hold_path": "/player/playback/seek/10",
            "hold_cadence": 0.20, "hold_grace": 0.5,
        },

        # ---- Channel up/down (Page Up/Down on the remapped remote) ----
        VK["PRIOR"]: {
            "method": "GET", "path": "/player/channels/up",
            "hold_method": "GET", "hold_path": "/player/channels/up",
            "hold_cadence": 0.80, "hold_grace": 0.5,
        },
        VK["NEXT"]: {
            "method": "GET", "path": "/player/channels/down",
            "hold_method": "GET", "hold_path": "/player/channels/down",
            "hold_cadence": 0.80, "hold_grace": 0.5,
        },

        # ---- Color buttons / special-purpose ----
        # Red→ch2 (Weather), Green→ch3 (PPV), Yellow→ch4 (Games),
        # Blue→ch5 (DVD) via GET /player/channels/{n}.
        VK["Q"]: {"method": "GET", "path": "/player/channels/2"},   # Red
        VK["G"]: {"method": "GET", "path": "/player/channels/3"},   # Green
        VK["Y"]: {"method": "GET", "path": "/player/channels/4"},   # Yellow
        VK["B"]: {"method": "GET", "path": "/player/channels/5"},   # Blue
        VK["H"]: {"method": "POST", "path": "/player/channels/guide"},     # Home → Guide
        VK["R"]: {"method": "POST", "path": "/player/subtitles/toggle"},   # Record → CC
        VK["C"]: {"method": "POST", "path": "/player/settings/toggle"},    # Menu → Settings
        VK["I"]: {"method": "POST", "path": "/player/info_banner"},        # Info banner
        VK["M"]: {"noop": True},  # legacy Menu keystroke — swallow
        VK["S"]: {"noop": True},  # spare — swallow

        # ---- Power: suppress, never pass through ----
        VK["SLEEP"]: {"noop": True},
    }


# ---- HTTP dispatch (off the hook thread) --------------------------------

class PlayerClient:
    """Fire-and-forget /player/* caller. Presses must feel instant and the
    low-level hook proc must return fast, so calls are pushed onto a queue
    and a daemon worker thread performs the actual HTTP. Failures are
    logged at debug only (a missed button shouldn't spam)."""

    def __init__(self, base_url: str):
        self.base_url = base_url.rstrip("/")
        self._session = requests.Session()
        self._q: "queue.Queue[tuple[str, str]]" = queue.Queue()
        self._worker = threading.Thread(target=self._run, name="http-dispatch", daemon=True)
        self._worker.start()

    def enqueue(self, method: str, path: str) -> None:
        self._q.put((method, path))

    def _run(self) -> None:
        while True:
            method, path = self._q.get()
            url = self.base_url + path
            try:
                r = self._session.request(method, url, timeout=2)
                if not r.ok:
                    LOG.debug("%s %s → %s", method, path, r.status_code)
            except requests.RequestException as e:
                LOG.debug("%s %s failed: %s", method, path, e)


# ---- Hold-loop manager (threads, mirrors the Linux asyncio version) ------

class HoldManager:
    """Per-key thread that fires the hold action repeatedly while the key
    is down. Started on a fresh key-down, stopped on key-up. One hold
    thread per key at a time."""

    def __init__(self, client: PlayerClient):
        self._client = client
        self._events: dict[int, threading.Event] = {}

    def start(self, vk: int, action: dict) -> None:
        self.stop(vk)  # cancel any prior loop for this key
        ev = threading.Event()
        self._events[vk] = ev
        threading.Thread(
            target=self._loop, args=(action, ev), name=f"hold-{vk}", daemon=True
        ).start()

    def stop(self, vk: int) -> None:
        ev = self._events.pop(vk, None)
        if ev is not None:
            ev.set()

    def stop_all(self) -> None:
        for ev in list(self._events.values()):
            ev.set()
        self._events.clear()

    def _loop(self, action: dict, stop_event: threading.Event) -> None:
        grace = action.get("hold_grace", HOLD_GRACE_SECS)
        cadence = action["hold_cadence"]
        method = action["hold_method"]
        path = action["hold_path"]
        # Event.wait returns True if set during the wait → release; abort.
        if stop_event.wait(grace):
            return
        while not stop_event.is_set():
            self._client.enqueue(method, path)
            if stop_event.wait(cadence):
                return


# ---- Win32 low-level keyboard hook --------------------------------------

WH_KEYBOARD_LL = 13
WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_SYSKEYDOWN = 0x0104
WM_SYSKEYUP = 0x0105
WM_QUIT = 0x0012
HC_ACTION = 0

# user32/kernel32 only exist on Windows. Guard the loads so this module is
# importable on Linux/Mac (keeps build_keymap() and the VK table testable
# off-platform); the hook itself raises a clear error if run elsewhere.
if _IS_WINDOWS:
    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
else:  # pragma: no cover - exercised only off Windows
    _user32 = None
    _kernel32 = None

ULONG_PTR = wintypes.WPARAM


class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("vkCode", wintypes.DWORD),
        ("scanCode", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


LowLevelKeyboardProc = ctypes.CFUNCTYPE(
    wintypes.LPARAM, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM
)

if _IS_WINDOWS:
    _user32.SetWindowsHookExW.restype = wintypes.HHOOK
    _user32.SetWindowsHookExW.argtypes = (
        ctypes.c_int, LowLevelKeyboardProc, wintypes.HINSTANCE, wintypes.DWORD,
    )
    _user32.CallNextHookEx.restype = wintypes.LPARAM
    _user32.CallNextHookEx.argtypes = (
        wintypes.HHOOK, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM,
    )
    _user32.UnhookWindowsHookEx.argtypes = (wintypes.HHOOK,)
    _user32.UnhookWindowsHookEx.restype = wintypes.BOOL
    _user32.GetMessageW.argtypes = (
        ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT,
    )
    _user32.GetMessageW.restype = wintypes.BOOL
    _user32.PostThreadMessageW.argtypes = (
        wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM,
    )
    _user32.GetForegroundWindow.restype = wintypes.HWND
    _user32.GetWindowTextW.argtypes = (
        wintypes.HWND, wintypes.LPWSTR, ctypes.c_int,
    )
    _user32.GetWindowTextW.restype = ctypes.c_int
    _user32.GetWindowThreadProcessId.argtypes = (
        wintypes.HWND, ctypes.POINTER(wintypes.DWORD),
    )
    _user32.GetWindowThreadProcessId.restype = wintypes.DWORD


class RemoteHook:
    """Owns the WH_KEYBOARD_LL hook, the keymap dispatch, auto-repeat
    de-dup, and the suppression decision. Runs its own Win32 message loop
    (required to keep a low-level hook alive)."""

    def __init__(self, client: PlayerClient, keymap: dict,
                 suppress: bool, diagnose: bool, foreground_only: bool):
        self._client = client
        self._keymap = keymap
        self._suppress = suppress
        self._diagnose = diagnose
        # foreground_only: only act on / suppress mapped keys when the Krevon
        # player window is the ACTIVE app. Off (--global) = always grab (true
        # kiosk). On (default) the box stays usable for other apps — keys pass
        # straight through whenever Krevon isn't focused. (Kiosk fullscreen is
        # always the foreground window, so gating is a no-op there.)
        self._foreground_only = foreground_only
        self._fg_hwnd = None      # cache: last foreground HWND seen
        self._fg_is_krevon = False  # cache: was it Krevon's window
        self._holds = HoldManager(client)
        self._down: set[int] = set()
        self._hook = None
        self._thread_id = 0
        # Keep a strong ref to the C callback — if it's GC'd while the hook
        # is installed, Windows calls into freed memory and crashes.
        self._proc = LowLevelKeyboardProc(self._callback)

    # -- the hook callback: MUST be fast (enqueue + bookkeeping only) --
    def _callback(self, nCode, wParam, lParam):
        if nCode == HC_ACTION:
            kb = ctypes.cast(lParam, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
            vk = kb.vkCode
            is_down = wParam in (WM_KEYDOWN, WM_SYSKEYDOWN)
            is_up = wParam in (WM_KEYUP, WM_SYSKEYUP)

            if self._diagnose:
                if is_down or is_up:
                    name = _VK_NAME.get(vk) or (chr(vk) if 0x20 <= vk <= 0x7E else "?")
                    LOG.info("key %s  vk=0x%02X (%s) scan=%d",
                             "DOWN" if is_down else "UP ", vk, name, kb.scanCode)
                # diagnose never suppresses — let everything through
                return _user32.CallNextHookEx(None, nCode, wParam, lParam)

            typing = TYPING_ACTIVE
            if typing is not None and is_typing_key(vk):
                try:
                    if typing():
                        return _user32.CallNextHookEx(None, nCode, wParam, lParam)
                except Exception:  # noqa: BLE001 — never break the hook
                    pass

            action = self._keymap.get(vk)
            if action is not None:
                # Only act + suppress when Krevon is the active window (unless
                # --global). When it isn't, the key falls through untouched so
                # other apps work normally.
                active = (not self._foreground_only) or self._is_krevon_foreground()
                if not action.get("noop"):
                    if is_down and active:
                        self._on_down(vk, action)
                    elif is_up:
                        # Always release holds on key-up, even if focus changed
                        # mid-press, so a hold loop can't get stuck running.
                        self._on_up(vk)
                if self._suppress and active:
                    return 1  # swallow — don't leak to the focused window
        return _user32.CallNextHookEx(None, nCode, wParam, lParam)

    def _is_krevon_foreground(self) -> bool:
        """True if the active window is the Krevon player. HWND-cached so
        the common case is one cheap GetForegroundWindow call — the hook
        proc must stay fast."""
        hwnd = _user32.GetForegroundWindow()
        if hwnd == self._fg_hwnd:
            return self._fg_is_krevon
        pid = wintypes.DWORD(0)
        _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        buf = ctypes.create_unicode_buffer(64)
        _user32.GetWindowTextW(hwnd, buf, 64)
        self._fg_hwnd = hwnd
        self._fg_is_krevon = is_player_window(pid.value, buf.value or "", os.getpid())
        return self._fg_is_krevon

    def _on_down(self, vk: int, action: dict) -> None:
        if vk in self._down:
            return  # Windows auto-repeat; the hold thread owns cadence
        self._down.add(vk)
        method = action.get("method")
        path = action.get("path")
        if method and path:
            self._client.enqueue(method, path)
        if "hold_path" in action:
            self._holds.start(vk, action)

    def _on_up(self, vk: int) -> None:
        self._down.discard(vk)
        self._holds.stop(vk)

    # -- lifecycle --
    def run(self) -> None:
        if not _IS_WINDOWS:
            raise RuntimeError(
                "The Krevon remote bridge uses a Win32 keyboard hook and only "
                "runs on Windows. On Linux use linux/sofabaton_u2_bridge."
            )
        self._thread_id = _kernel32.GetCurrentThreadId()
        self._hook = _user32.SetWindowsHookExW(
            WH_KEYBOARD_LL, self._proc, None, 0
        )
        if not self._hook:
            err = ctypes.get_last_error()
            raise OSError(err, "SetWindowsHookExW failed: %s"
                          % ctypes.WinError(err))
        LOG.info("keyboard hook installed%s%s",
                 "" if self._suppress else " (pass-through, --no-suppress)",
                 " [DIAGNOSE]" if self._diagnose else "")
        try:
            msg = wintypes.MSG()
            # GetMessageW returns 0 on WM_QUIT, -1 on error, else >0.
            while _user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                pass  # we have no window; nothing to translate/dispatch
        finally:
            self._holds.stop_all()
            if self._hook:
                _user32.UnhookWindowsHookEx(self._hook)
                self._hook = None
            LOG.info("keyboard hook removed")

    def request_stop(self) -> None:
        """Post WM_QUIT to the hook thread to unblock GetMessageW. Safe to
        call from another thread (e.g. a console Ctrl handler)."""
        if self._thread_id:
            _user32.PostThreadMessageW(self._thread_id, WM_QUIT, 0, 0)


# ---- Console Ctrl-C / shutdown handling ---------------------------------

# Keep a strong ref so the handler isn't GC'd while registered.
_ctrl_handler_ref = None


def _install_ctrl_handler(hook: RemoteHook) -> None:
    """Best-effort clean shutdown on Ctrl-C / console close. If we're not
    attached to a console (e.g. launched windowless by a supervisor),
    registration is harmless and process termination stops us instead —
    same as systemd SIGTERM killing the Linux daemon."""
    global _ctrl_handler_ref
    PHANDLER = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)

    def _handler(ctrl_type):
        LOG.info("shutdown signal (%s) — stopping", ctrl_type)
        hook.request_stop()
        return True

    _ctrl_handler_ref = PHANDLER(_handler)
    try:
        _kernel32.SetConsoleCtrlHandler(_ctrl_handler_ref, True)
    except Exception as e:  # pragma: no cover - non-fatal
        LOG.debug("SetConsoleCtrlHandler failed: %s", e)


# ---- In-process launcher (for the Qt player to auto-start) ---------------

def start_in_thread(player_url: str = DEFAULT_PLAYER_URL,
                    foreground_only: bool = True):
    """Run the bridge on a daemon thread so the packaged single-click player
    can host the remote IN-PROCESS — no separate console/process needed. The
    hook + its Win32 message loop live on that thread; it dies with the
    player. Returns the started thread (or None off Windows)."""
    if not _IS_WINDOWS:
        return None
    global _in_process
    client = PlayerClient(player_url)
    hook = RemoteHook(client, build_keymap(), suppress=True,
                      diagnose=False, foreground_only=foreground_only)
    t = threading.Thread(target=hook.run, name="krevon-remote-bridge",
                         daemon=True)
    t.start()
    _in_process = (hook, t)
    return t


# The in-process bridge (hook, thread), for stop_in_thread.
_in_process = None


def stop_in_thread(timeout: float = 1.0) -> None:
    """Remove the keyboard hook before the player ends. Left in place, the
    hook was still part of Windows' input handling while the process was
    torn down, and exits now and then ended in a crash report in
    CoreMessaging.dll (Windows player, 2026-11-29)."""
    global _in_process
    if not _in_process:
        return
    hook, t = _in_process
    _in_process = None
    hook.request_stop()
    t.join(timeout)


# ---- Entry point ---------------------------------------------------------

def main() -> int:
    # Force UTF-8 stdio before argparse can print help/usage — the docstring
    # used as the description contains glyphs the cp1252 console can't encode.
    _configure_stdio_utf8()
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--player-url", default=DEFAULT_PLAYER_URL,
                   help="Krevon player base URL (default: %(default)s)")
    p.add_argument("--no-suppress", action="store_true",
                   help="act on mapped keys but let them pass through too "
                        "(so your keyboard still types while testing)")
    p.add_argument("--diagnose", action="store_true",
                   help="print VK code/name of every key; take NO action, "
                        "suppress NOTHING (discover what your remote sends)")
    p.add_argument("--global", dest="global_grab", action="store_true",
                   help="grab the remote keys GLOBALLY regardless of focus "
                        "(true-kiosk mode). Default: only act + suppress when "
                        "the Krevon window is active, so the box stays usable "
                        "for other apps.")
    p.add_argument("--log-level", default="INFO",
                   choices=("DEBUG", "INFO", "WARNING", "ERROR"))
    args = p.parse_args()

    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    client = PlayerClient(args.player_url)
    keymap = build_keymap()
    hook = RemoteHook(
        client, keymap,
        suppress=not args.no_suppress and not args.diagnose,
        diagnose=args.diagnose,
        foreground_only=not args.global_grab,
    )
    _install_ctrl_handler(hook)

    LOG.info("Krevon Windows remote bridge — player=%s, %d keys mapped, %s",
             args.player_url, len(keymap),
             "GLOBAL grab" if args.global_grab else "active only when Krevon focused")
    if args.diagnose:
        LOG.info("DIAGNOSE mode: press each remote button to see its VK code. "
                 "Ctrl-C to exit.")
    try:
        hook.run()
    except KeyboardInterrupt:
        hook.request_stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
