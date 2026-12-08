"""Process-wide on-TV Settings overlay state (Linux Qt player).

Linux-side counterpart of the Mac player's PlayerState settings
fields. Mirrors the adult_gate.py / adult_bridge.py split:

  * THIS module = the shared, thread-safe state singleton. The
    FastAPI `/player/settings/*` routes (API thread) flip it; the
    Sofabaton bridge calls those routes.
  * settings_bridge.py = a GUI-thread QObject that reads snapshot()
    and republishes to QML. It refreshes event-driven — the tuner
    calls notify_changed() after each key so the overlay redraws on
    the keystroke — with a 250ms timer left as a backstop for async
    state (Bluetooth scan, sync, audio sinks). Cross-thread reads stay
    safe under the lock (same pull pattern adult_bridge.py uses).

L1 ships the overlay shell: just `visible` + toggle/dismiss. The
nav state (rail/content focus zones, indices, activate tick) is
scaffolded here now so L2 (d-pad navigation) slots in without a
schema change — the bridge + QML simply start binding the extra
fields.

See backlog/linux_on_tv_settings.md for the full arc.
"""
from __future__ import annotations

import logging
import os
import threading
from typing import Optional

_log = logging.getLogger("Krevon.qt.settings_state")

# Rail index of the Channels section (must match settings_bridge's
# _build_section_rows + Player.qml sectionNames). The channel-lock
# PIN gate keys off this section specifically.
CHANNELS_SECTION_INDEX = 1

# On-screen keypad: 3 columns x 4 rows, navigated by the d-pad.
#   1 2 3
#   4 5 6
#   7 8 9
#   ⌫ 0 OK
_KEYPAD_CELLS = ["1", "2", "3", "4", "5", "6",
                 "7", "8", "9", "del", "0", "ok"]
_KEYPAD_COLS = 3
_KEYPAD_ROWS = 4
_PIN_MAX_LEN = 8


# The on-screen keyboard (L3b-2): the Krevon keyboard (2026-12-07), one
# row of keys, as on every Krevon screen (the Apple TV's
# KrevonKeyboard.swift, the web screens' static/krevon_keyboard.js, the Mac
# player's OnScreenKeyboard.swift). Each key: (kind, char); kinds "char" |
# "shift" | "space" | "bs" | "mode" | "done". Player.qml draws the labels
# the snapshot gives (kb_keys); Back cancels.
_KB_LETTERS = [("char", c) for c in "abcdefghijklmnopqrstuvwxyz"]
# Numbers and the signs a name or a server address needs (. : / -).
_KB_SIGNS = [("char", c) for c in "1234567890.,'-&:!?/@#+"]


def _kb_keys(symbols: bool):
    """The row: the letters (or 123), ⇧ (letters only), space, ⌫, the
    switch, Done."""
    return ((_KB_SIGNS if symbols else _KB_LETTERS + [("shift", "")])
            + [("space", ""), ("bs", ""), ("mode", ""), ("done", "")])


def _kb_label(kind: str, ch: str, shift: bool, symbols: bool) -> str:
    if kind == "char":
        return ch.upper() if shift else ch
    return {"shift": "⇧", "space": "space", "bs": "⌫",
            "mode": "abc" if symbols else "123", "done": "Done"}.get(kind, "")


def _channel_lock_pin() -> str:
    """Stored channel-lock PIN ("" = none). Read from the running
    player's own player_settings_store (this code runs in the GUI
    process = the player process, so the env-configured settings
    file is the correct one — no dual-path trap)."""
    try:
        from krevon import player_settings_store
        return player_settings_store.get_channel_lock_pin()
    except Exception as e:  # noqa: BLE001
        _log.warning("channel-lock PIN read failed: %s", e)
        return ""


# The API runs in its own process and keys from the web remote reach it
# first. While Settings is open it must not treat Back as "stop the show"
# or OK as "skip the intro": this file says Settings is open (2026-12-03),
# the same way runtime/server_notice.visible does for the update card.
FLAG_PATH = os.path.join("runtime", "settings.visible")


def flag_up() -> bool:
    """For the API process: is Settings open on the TV right now?"""
    return os.path.exists(FLAG_PATH)


def _set_flag(up: bool) -> None:
    try:
        if up:
            os.makedirs(os.path.dirname(FLAG_PATH), exist_ok=True)
            with open(FLAG_PATH, "w", encoding="utf-8"):
                pass
        elif os.path.exists(FLAG_PATH):
            os.remove(FLAG_PATH)
    except OSError:
        pass


class SettingsState:
    """Thread-safe singleton. `shared()` from anywhere (API thread,
    GUI thread, tuner thread)."""

    _instance: Optional["SettingsState"] = None
    _instance_lock = threading.Lock()

    @classmethod
    def shared(cls) -> "SettingsState":
        with cls._instance_lock:
            if cls._instance is None:
                cls._instance = SettingsState()
            return cls._instance

    def __init__(self) -> None:
        self._lock = threading.Lock()
        # Event-driven refresh hook: the GUI-thread bridge registers a
        # cheap, thread-safe wake callback here (see set_change_listener)
        # so QML refreshes on the keystroke instead of waiting for the
        # bridge's 250ms backstop poll. None until the bridge registers.
        self._change_listener = None
        self._visible = False
        _set_flag(False)    # not left over from a player that quit with it open
        # ----- L2 nav scaffolding (unused until L2) -----------------
        # focus_zone: "rail" | "content"; selected_index = rail row;
        # content_index = focused actionable row in the section pane;
        # section_count / content_row_count are published by QML/
        # bridge so clamps match the rendered lists; activate_tick
        # bumps on OK in the content zone (section views observe).
        self._selected_index = 0
        self._focus_zone = "rail"
        self._content_index = 0
        self._section_count = 8      # 8 sections (Software Update = disabled placeholder)
        self._content_row_count = 0
        self._activate_tick = 0
        # ----- L3a-2 Part B: channel-lock PIN keypad gate ----------
        # _channels_unlocked: per-overlay-session — cleared on every
        #   open/close so reopening re-locks (by design).
        # _pin_entry_active: the d-pad currently drives the keypad
        #   (tuner routes arrows/OK there instead of rail/content).
        # _pin_mode: "unlock" (verify to reveal the channel list) or
        #   "set" (enter a new PIN / empty = clear). Being unlocked is
        #   proof of the old PIN, so "set" never re-asks it.
        # _keypad_index: 0..11 cursor over _KEYPAD_CELLS.
        # _pin_buffer: typed digits (length only is published).
        # _pin_error: last unlock attempt was wrong (UI feedback).
        self._channels_unlocked = False
        self._pin_entry_active = False
        self._pin_mode = ""
        self._keypad_index = 0
        self._pin_buffer = ""
        self._pin_error = False
        # ----- L3b-2: the on-screen keyboard (the Krevon keyboard) --
        self._kb_active = False
        self._kb_field = ""        # "player_name" | "server"
        self._kb_title = ""
        self._kb_buffer = ""
        self._kb_row = 0
        self._kb_col = 0
        self._kb_shift = False
        self._kb_symbols = False   # the row shows 123
        self._kb_error = ""
        # Something was typed on a real keyboard in this edit: Enter then
        # means Done, not "press the highlighted key" (a remote's OK).
        self._kb_typed = False
        # Commit handoff: state validates + flips inactive, the bridge
        # (which owns the confs/main_config.json write) acts on the
        # tick. Mirrors the activate_tick / Part B handoff pattern.
        self._kb_commit_tick = 0
        self._kb_commit_field = ""
        self._kb_commit_value = ""
        # ----- L3b-3: Bonjour server picker submode ----------------
        # Just a flag — the picker is rendered as the normal content
        # list (rows from the bridge), so rail/content d-pad nav is
        # unchanged. The bridge owns discovery + the row contents.
        self._server_picker_active = False

    # ----- L1: visibility -------------------------------------------

    def _reset_pin_locked(self) -> None:
        """Re-lock + clear keypad/keyboard state. Caller holds the
        lock. Called on every overlay open AND close."""
        self._channels_unlocked = False
        self._pin_entry_active = False
        self._pin_mode = ""
        self._keypad_index = 0
        self._pin_buffer = ""
        self._pin_error = False
        self._kb_active = False
        self._kb_field = ""
        self._kb_title = ""
        self._kb_buffer = ""
        self._kb_row = 0
        self._kb_col = 0
        self._kb_shift = False
        self._kb_error = ""
        self._server_picker_active = False

    def start_server_picker(self) -> None:
        with self._lock:
            if self._visible:
                self._server_picker_active = True
                self._content_index = 0

    def stop_server_picker(self) -> None:
        with self._lock:
            self._server_picker_active = False
            self._content_index = 0

    def reset_content_focus(self) -> None:
        with self._lock:
            self._content_index = 0

    def toggle(self) -> bool:
        with self._lock:
            self._visible = not self._visible
            if self._visible:
                # Predictable re-entry, same as the Mac overlay.
                self._selected_index = 0
                self._focus_zone = "rail"
                self._content_index = 0
            # Open OR close re-locks: unlock is per-overlay-session.
            self._reset_pin_locked()
            _set_flag(self._visible)
            return self._visible

    def dismiss(self) -> None:
        with self._lock:
            self._visible = False
            self._reset_pin_locked()
            _set_flag(False)

    @property
    def visible(self) -> bool:
        with self._lock:
            return self._visible

    # ----- event-driven refresh (kills the bridge's poll lag) -------

    def set_change_listener(self, cb) -> None:
        """The GUI-thread bridge registers a wake callback here once at
        init. We invoke it immediately after any user-driven state change
        (see notify_changed) so the overlay redraws on the keystroke
        instead of waiting up to 250ms for the bridge's backstop poll.
        `cb` must be cheap + thread-safe — it just emits a queued Qt
        signal that marshals _tick onto the GUI thread."""
        self._change_listener = cb

    def notify_changed(self) -> None:
        """Wake the bridge now. Called from the input (tuner) thread
        after dispatching a key. Read the listener into a local first
        (it can be cleared concurrently), no-op until the bridge
        registers, and never raise into the caller."""
        cb = self._change_listener
        if cb is not None:
            try:
                cb()
            except Exception:  # noqa: BLE001
                pass

    # ----- L2 nav (wired in L2; safe no-ops to call now) ------------

    def _gate_blocks_content(self) -> bool:
        """Channels is selected, a PIN is set, and this overlay
        session hasn't unlocked yet → entering it opens the keypad
        instead of the channel list. Caller holds self._lock."""
        return (self._selected_index == CHANNELS_SECTION_INDEX
                and not self._channels_unlocked
                and bool(_channel_lock_pin()))

    def move_focus(self, delta: int) -> None:
        with self._lock:
            if not self._visible or self._pin_entry_active \
                    or self._kb_active:
                return
            if self._focus_zone == "rail":
                hi = max(0, self._section_count - 1)
                self._selected_index = min(hi, max(0, self._selected_index + delta))
                self._content_index = 0
            else:
                hi = max(0, self._content_row_count - 1)
                self._content_index = min(hi, max(0, self._content_index + delta))

    def _begin_pin_entry(self, mode: str) -> None:
        """Enter the keypad submode. Caller holds self._lock."""
        self._pin_entry_active = True
        self._pin_mode = mode
        self._keypad_index = 0
        self._pin_buffer = ""
        self._pin_error = False

    def enter_content(self) -> None:
        with self._lock:
            if not self._visible or self._pin_entry_active \
                    or self._kb_active or self._focus_zone != "rail":
                return
            if self._gate_blocks_content():
                self._begin_pin_entry("unlock")
                return
            if self._content_row_count > 0:
                self._focus_zone = "content"
                self._content_index = 0

    def exit_content(self) -> None:
        with self._lock:
            if self._visible and not self._pin_entry_active \
                    and not self._kb_active \
                    and self._focus_zone == "content":
                self._focus_zone = "rail"

    def activate(self) -> None:
        with self._lock:
            if not self._visible or self._pin_entry_active \
                    or self._kb_active:
                return
            if self._focus_zone == "rail":
                if self._gate_blocks_content():
                    self._begin_pin_entry("unlock")
                elif self._content_row_count > 0:
                    self._focus_zone = "content"
                    self._content_index = 0
            else:
                self._activate_tick += 1

    # ----- L3a-2 Part B: keypad submode ----------------------------

    def start_set_pin(self) -> None:
        """Open the keypad in "set a new PIN" mode. Called from the
        bridge when the unlocked Channels "Set/Change PIN" row fires
        (being unlocked already proves the old PIN)."""
        with self._lock:
            if self._visible:
                self._begin_pin_entry("set")

    def keypad_move(self, dcol: int, drow: int) -> None:
        with self._lock:
            if not self._pin_entry_active:
                return
            r, c = divmod(self._keypad_index, _KEYPAD_COLS)
            r = min(_KEYPAD_ROWS - 1, max(0, r + drow))
            c = min(_KEYPAD_COLS - 1, max(0, c + dcol))
            self._keypad_index = r * _KEYPAD_COLS + c

    def keypad_press(self) -> None:
        """OK on the focused keypad cell."""
        with self._lock:
            if not self._pin_entry_active:
                return
            cell = _KEYPAD_CELLS[self._keypad_index]
            if cell == "del":
                self._pin_buffer = self._pin_buffer[:-1]
                return
            if cell == "ok":
                self._submit_pin_locked()
                return
            # a digit
            if len(self._pin_buffer) < _PIN_MAX_LEN:
                self._pin_buffer += cell
                self._pin_error = False

    def _submit_pin_locked(self) -> None:
        """Caller holds self._lock."""
        if self._pin_mode == "set":
            try:
                from krevon import player_settings_store
                player_settings_store.set_channel_lock_pin(self._pin_buffer)
            except Exception as e:  # noqa: BLE001
                _log.warning("set channel-lock PIN failed: %s", e)
            # Stay unlocked for the rest of this overlay session.
            self._channels_unlocked = True
            self._pin_entry_active = False
            self._pin_mode = ""
            self._pin_buffer = ""
            self._pin_error = False
            self._focus_zone = "rail"
            return
        # "unlock" mode — verify against the stored PIN.
        stored = _channel_lock_pin()
        if stored and self._pin_buffer == stored:
            self._channels_unlocked = True
            self._pin_entry_active = False
            self._pin_mode = ""
            self._pin_buffer = ""
            self._pin_error = False
            self._focus_zone = "rail"
        else:
            self._pin_error = True
            self._pin_buffer = ""

    def cancel_pin_entry(self) -> None:
        """Back out of the keypad to the rail (does NOT unlock)."""
        with self._lock:
            if self._pin_entry_active:
                self._pin_entry_active = False
                self._pin_mode = ""
                self._pin_buffer = ""
                self._pin_error = False
                self._focus_zone = "rail"

    # ----- L3b-2: the on-screen keyboard (the Krevon keyboard) ------

    def start_keyboard(self, field: str, title: str,
                       initial: str) -> None:
        """Open the keyboard editing `field` (caller validates the
        field name). `initial` pre-fills the buffer so an edit starts
        from the current value."""
        with self._lock:
            if not self._visible:
                return
            self._kb_active = True
            self._kb_field = field
            self._kb_title = title
            self._kb_buffer = initial or ""
            self._kb_row = 0
            self._kb_col = 0
            self._kb_symbols = False
            # A fresh player name starts with a capital (an address never).
            self._kb_shift = field == "player_name" and not self._kb_buffer
            self._kb_error = ""
            self._kb_typed = False

    def kb_is_active(self) -> bool:
        """Cheap, lock-free read for the remote bridge's keyboard hook:
        while the keyboard is open, typing keys go to the window."""
        return self._kb_active

    def kb_type(self, text: str) -> None:
        """Text from a real keyboard, straight into the box (2026-12-03:
        it did not accept input from a physical keyboard)."""
        with self._lock:
            if not self._kb_active:
                return
            for ch in text or "":
                if ch.isprintable() and len(self._kb_buffer) < 128:
                    self._kb_buffer += ch
                    self._kb_typed = True
                    self._kb_error = ""

    def kb_backspace(self) -> None:
        with self._lock:
            if not self._kb_active:
                return
            self._kb_buffer = self._kb_buffer[:-1]
            self._kb_typed = True
            self._kb_error = ""

    def kb_move(self, dcol: int, drow: int) -> None:
        """◀ ▶ along the one row (▲ ▼ have nowhere to go)."""
        with self._lock:
            if not self._kb_active or not dcol:
                return
            n = len(_kb_keys(self._kb_symbols))
            self._kb_col = min(n - 1, max(0, self._kb_col + dcol))

    def kb_set_text(self, text: str) -> None:
        """The whole of the words, typed elsewhere (the phone remote's
        box); the keyboard stays up."""
        with self._lock:
            if not self._kb_active:
                return
            self._kb_buffer = "".join(ch for ch in (text or "") if ch.isprintable())[:128]
            self._kb_shift = False
            self._kb_error = ""

    def kb_done(self) -> None:
        """Done (the phone's Done): the same check and commit as the key."""
        with self._lock:
            if self._kb_active:
                self._commit_keyboard_locked()

    def kb_press(self) -> None:
        """OK on the focused keyboard cell; Done once something was
        typed on a real keyboard (Enter there means finished)."""
        with self._lock:
            if not self._kb_active:
                return
            if self._kb_typed:
                self._commit_keyboard_locked()
                return
            keys = _kb_keys(self._kb_symbols)
            kind, ch = keys[min(self._kb_col, len(keys) - 1)]
            if kind == "char":
                if len(self._kb_buffer) < 128:
                    self._kb_buffer += ch.upper() if self._kb_shift else ch
                    self._kb_shift = False          # a capital, once
                    self._kb_error = ""
            elif kind == "bs":
                self._kb_buffer = self._kb_buffer[:-1]
                self._kb_error = ""
            elif kind == "shift":
                self._kb_shift = not self._kb_shift
            elif kind == "space":
                if len(self._kb_buffer) < 128:
                    self._kb_buffer += " "
                    self._kb_shift = self._kb_field == "player_name"
            elif kind == "mode":
                self._kb_symbols = not self._kb_symbols
                self._kb_shift = False
                # Stay on the switch key, now the other one.
                self._kb_col = next(i for i, k in enumerate(_kb_keys(self._kb_symbols)) if k[0] == "mode")
            elif kind == "done":
                self._commit_keyboard_locked()

    def _commit_keyboard_locked(self) -> None:
        """Validate + hand the value to the bridge. Caller holds the
        lock. Invalid input keeps the keyboard open with an error."""
        val = self._kb_buffer.strip()
        if self._kb_field == "server":
            low = val.lower()
            if not (low.startswith("http://")
                    or low.startswith("https://")):
                self._kb_error = "Server must start with http:// or https://"
                return
        # player_name: empty is allowed (clears the override).
        self._kb_commit_field = self._kb_field
        self._kb_commit_value = val
        self._kb_commit_tick += 1
        self._kb_active = False
        self._kb_field = ""
        self._kb_buffer = ""
        self._kb_error = ""
        self._kb_shift = False
        self._focus_zone = "rail"

    def _cancel_keyboard_locked(self) -> None:
        self._kb_active = False
        self._kb_field = ""
        self._kb_buffer = ""
        self._kb_error = ""
        self._kb_shift = False
        self._focus_zone = "rail"

    def cancel_keyboard(self) -> None:
        """Back/Esc out of the keyboard with no commit."""
        with self._lock:
            if self._kb_active:
                self._cancel_keyboard_locked()

    def set_section_count(self, n: int) -> None:
        with self._lock:
            self._section_count = max(1, int(n))

    def set_content_row_count(self, n: int) -> None:
        with self._lock:
            self._content_row_count = max(0, int(n))

    # ----- snapshot (bridge polls this) -----------------------------

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "visible": self._visible,
                "selected_index": self._selected_index,
                "focus_zone": self._focus_zone,
                "content_index": self._content_index,
                "section_count": self._section_count,
                "content_row_count": self._content_row_count,
                "activate_tick": self._activate_tick,
                "channels_unlocked": self._channels_unlocked,
                "channel_lock_required": bool(_channel_lock_pin()),
                "pin_entry_active": self._pin_entry_active,
                "pin_mode": self._pin_mode,
                "keypad_index": self._keypad_index,
                "pin_buffer_len": len(self._pin_buffer),
                "pin_error": self._pin_error,
                "kb_active": self._kb_active,
                "kb_title": self._kb_title,
                "kb_buffer": self._kb_buffer,
                "kb_row": self._kb_row,
                "kb_col": self._kb_col,
                "kb_shift": self._kb_shift,
                "kb_symbols": self._kb_symbols,
                "kb_keys": [_kb_label(k, c, self._kb_shift, self._kb_symbols)
                            for k, c in _kb_keys(self._kb_symbols)],
                "kb_wide": [k != "char" for k, _ in _kb_keys(self._kb_symbols)],
                "kb_error": self._kb_error,
                "kb_commit_tick": self._kb_commit_tick,
                "kb_commit_field": self._kb_commit_field,
                "kb_commit_value": self._kb_commit_value,
                "server_picker_active": self._server_picker_active,
            }
