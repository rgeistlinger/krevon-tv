#!/usr/bin/env python3
"""Interactive FLIRC teaching wizard for the Krevon Linux player.

A FLIRC USB receiver turns IR remote presses into USB-HID keystrokes.
Which keystroke each button sends is stored ON the FLIRC dongle and
programmed with `flirc_util record <key>`. This wizard walks every
Krevon player function, runs `flirc_util record <key>` for each, and
prompts you to press the physical remote button you want bound to it.

The keystrokes here MATCH what krevon_remote bridge (bridge.py's
build_keymap) expects — the same keystrokes the SofaBaton phone app
is programmed to emit. So once taught, a FLIRC drives the player
identically to a SofaBaton: same bridge, same /player/* calls.

Usage (on the player box, with the FLIRC plugged in):

    python3 teach_flirc.py              # full walk-through
    python3 teach_flirc.py --only vol_up,vol_down,mute   # re-teach a subset
    python3 teach_flirc.py --list       # print the button chart, record nothing
    python3 teach_flirc.py --save ~/krevon-livingroom.fcfg   # back up after

Each step: the wizard prints the function, runs `flirc_util record
<key>`, and you press the remote button within the timeout. Press
Enter to SKIP a function (leave it unbound / unchanged). Ctrl-C aborts.

After teaching, back the config up with:
    flirc_util save_config <name>.fcfg
so a wiped/replacement dongle can be restored with:
    flirc_util load_config <name>.fcfg
(only valid for the SAME physical remote — IR codes differ per remote).

2026-05-30, Phase D.5.
"""
from __future__ import annotations

import argparse
import shutil
import subprocess
import sys


# Canonical button chart. Each entry:
#   key      — the flirc_util key token to record (what the FLIRC will
#              SEND when the taught IR button is pressed). MUST match
#              the evdev keycode bridge.py:build_keymap expects.
#   krevon   — what the player does when that keystroke arrives.
#   evdev    — the evdev KEY_* the bridge maps it to (for cross-ref).
#
# Order = teaching order. Grouped logically so the walk-through feels
# natural (transport, then channel, then nav, then colors/extras).
#
# IMPORTANT: the flirc_util token names below are validated against
# `flirc_util keys` at startup; any the installed flirc_util doesn't
# recognise are reported so we can correct them. Consumer keys
# (vol_up / vol_down / mute / play/pause) use flirc_util's consumer
# tokens — confirm exact spelling with `flirc_util keys` on first run.
BUTTON_CHART = [
    # --- Transport ---
    {"key": "play/pause", "krevon": "Play / Pause",            "evdev": "KEY_PLAYPAUSE"},
    {"key": "stop",       "krevon": "Stop (back to live TV)",  "evdev": "KEY_STOP"},
    {"key": "j",          "krevon": "Seek back 15s (hold=scrub)", "evdev": "KEY_J"},
    {"key": "k",          "krevon": "Seek fwd 15s (hold=scrub)",  "evdev": "KEY_K"},
    # --- Volume ---
    {"key": "vol_up",     "krevon": "Volume up (hold-repeat)",  "evdev": "KEY_VOLUMEUP"},
    {"key": "v",          "krevon": "Volume down (hold-repeat)","evdev": "KEY_V"},
    {"key": "mute",       "krevon": "Mute toggle",              "evdev": "KEY_MUTE"},
    # --- Channel ---
    {"key": "pageup",     "krevon": "Channel up (hold-repeat)", "evdev": "KEY_PAGEUP"},
    {"key": "pagedown",   "krevon": "Channel down (hold-repeat)","evdev": "KEY_PAGEDOWN"},
    {"key": "z",          "krevon": "Commit channel digits",    "evdev": "KEY_Z"},
    {"key": "x",          "krevon": "Previous channel (Last)",  "evdev": "KEY_X"},
    # --- Numeric pad ---
    {"key": "1", "krevon": "Digit 1", "evdev": "KEY_1"},
    {"key": "2", "krevon": "Digit 2", "evdev": "KEY_2"},
    {"key": "3", "krevon": "Digit 3", "evdev": "KEY_3"},
    {"key": "4", "krevon": "Digit 4", "evdev": "KEY_4"},
    {"key": "5", "krevon": "Digit 5", "evdev": "KEY_5"},
    {"key": "6", "krevon": "Digit 6", "evdev": "KEY_6"},
    {"key": "7", "krevon": "Digit 7", "evdev": "KEY_7"},
    {"key": "8", "krevon": "Digit 8", "evdev": "KEY_8"},
    {"key": "9", "krevon": "Digit 9", "evdev": "KEY_9"},
    {"key": "0", "krevon": "Digit 0", "evdev": "KEY_0"},
    # --- Navigation (WebView guide/overlays) ---
    {"key": "up",     "krevon": "D-pad up",    "evdev": "KEY_UP"},
    {"key": "down",   "krevon": "D-pad down",  "evdev": "KEY_DOWN"},
    {"key": "left",   "krevon": "D-pad left",  "evdev": "KEY_LEFT"},
    {"key": "right",  "krevon": "D-pad right", "evdev": "KEY_RIGHT"},
    {"key": "enter",  "krevon": "OK / Select", "evdev": "KEY_ENTER"},
    {"key": "escape", "krevon": "Back",        "evdev": "KEY_ESC"},
    # --- Named functions ---
    {"key": "h", "krevon": "Guide (Home)",            "evdev": "KEY_H"},
    {"key": "c", "krevon": "On-TV Settings (Menu)",   "evdev": "KEY_C"},
    {"key": "r", "krevon": "Subtitles toggle (Record)","evdev": "KEY_R"},
    {"key": "i", "krevon": "Info banner",             "evdev": "KEY_I"},
    # --- Color buttons → fixed channels ---
    {"key": "q", "krevon": "Red → ch 2 (Weather)",  "evdev": "KEY_Q"},
    {"key": "g", "krevon": "Green → ch 3 (PPV)",    "evdev": "KEY_G"},
    {"key": "y", "krevon": "Yellow → ch 4 (Games)", "evdev": "KEY_Y"},
    {"key": "b", "krevon": "Blue → ch 5 (DVD)",     "evdev": "KEY_B"},
]


def _flirc_cmd() -> list:
    """Return the flirc_util invocation prefix as a list, escalating
    to sudo if the bare binary can't reach the dongle.

    The FLIRC's hidraw node is root-owned until the 99-flirc.rules
    udev MODE=0666 takes effect, which needs a replug. Rather than
    require a replug, we just detect 'device disconnected' from a
    bare probe and fall back to sudo (passwordless on the players)."""
    path = shutil.which("flirc_util")
    if not path:
        sys.exit("flirc_util not found on PATH. Install the FLIRC package "
                 "first (see flirc/README.md).")
    # Probe: does the bare binary see the device?
    try:
        r = subprocess.run([path, "settings"], capture_output=True,
                           text=True, timeout=10)
        if r.returncode == 0 and "disconnected" not in (r.stdout + r.stderr).lower():
            return [path]
    except Exception:
        pass
    # Fall back to sudo. Confirm sudo can reach it (and that sudo is
    # available non-interactively or the user can authenticate).
    if shutil.which("sudo"):
        return ["sudo", path]
    return [path]


# Valid flirc_util `record` key tokens, transcribed from
# `flirc_util help record` (3.27.x). Single letters a-z and digits
# 0-9 are accepted too. Used to pre-flight the chart so a typo'd
# token is caught before we make the operator press a button.
_VALID_TOKENS = {
    # nav / editing
    "return", "enter", "escape", "backspace", "delete", "tab", "space",
    "print_screen", "scroll", "pause", "insert", "home", "pageup",
    "pagedown", "end", "right", "left", "down", "up",
    # media
    "wake", "eject", "vol_up", "vol_down", "mute", "play/pause", "stop",
    "rewind", "fast_forward", "next_track", "prev_track",
    # system
    "suspend",
}
# F1-F12
_VALID_TOKENS |= {f"f{n}" for n in range(1, 13)}
# a-z, 0-9
_VALID_TOKENS |= {chr(c) for c in range(ord("a"), ord("z") + 1)}
_VALID_TOKENS |= {str(d) for d in range(10)}


def _known_keys(flirc_util: str) -> set:
    """The valid `record` token set. Static (transcribed from
    `flirc_util help record`) — this flirc_util has no `keys`
    subcommand to query at runtime."""
    return set(_VALID_TOKENS)


def cmd_list() -> int:
    print("Krevon FLIRC button chart "
          "(physical remote button → keystroke → player action):\n")
    for i, b in enumerate(BUTTON_CHART, 1):
        print(f"  {i:2d}. {b['krevon']:<32}  sends {b['key']:<11} ({b['evdev']})")
    print(f"\n{len(BUTTON_CHART)} functions. Run without --list to teach them.")
    return 0


def teach(only: set | None, record_timeout: int) -> int:
    flirc_cmd = _flirc_cmd()
    known = _known_keys(flirc_cmd[-1])
    chart = [b for b in BUTTON_CHART
             if only is None or b["key"] in only or b["krevon"].lower() in only]
    if not chart:
        sys.exit(f"--only matched nothing. Valid keys: "
                 f"{', '.join(b['key'] for b in BUTTON_CHART)}")

    # Pre-flight: flag any tokens flirc_util won't accept (from the
    # static token set transcribed from `flirc_util help record`).
    if known:
        bad = [b["key"] for b in chart if b["key"].lower() not in known]
        if bad:
            print("⚠ these key tokens aren't in flirc_util's record set; "
                  "recording may fail — fix BUTTON_CHART:")
            print("   " + ", ".join(bad) + "\n")

    print(f"Teaching {len(chart)} function(s). For each, press the remote "
          "button you want — or Enter to SKIP.\n")
    taught = skipped = failed = 0
    for i, b in enumerate(chart, 1):
        prompt = (f"[{i}/{len(chart)}] {b['krevon']} → will send "
                  f"'{b['key']}'.  Press Enter to record, 's'+Enter to skip: ")
        try:
            ans = input(prompt).strip().lower()
        except (EOFError, KeyboardInterrupt):
            print("\nAborted.")
            break
        if ans == "s":
            skipped += 1
            continue
        # flirc_util record blocks until it sees an IR press or times
        # out. Its own stdout tells the user "Press a button…".
        print(f"    → press the remote button NOW (within {record_timeout}s)…")
        try:
            r = subprocess.run(flirc_cmd + ["record", b["key"]],
                              timeout=record_timeout + 5)
            if r.returncode == 0:
                print("    ✓ recorded\n")
                taught += 1
            else:
                print(f"    ✗ flirc_util exit {r.returncode} "
                      "(timeout / no IR seen?)\n")
                failed += 1
        except subprocess.TimeoutExpired:
            print("    ✗ timed out waiting for a button press\n")
            failed += 1
        except KeyboardInterrupt:
            print("\nAborted.")
            break

    print(f"\nDone. taught={taught} skipped={skipped} failed={failed}")
    print("Back up this config so a wiped dongle can be restored:")
    print("    flirc_util save_config ~/krevon-<box>.fcfg")
    return 0 if failed == 0 else 1


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__,
                               formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--list", action="store_true",
                   help="Print the button chart and exit (record nothing).")
    p.add_argument("--only", default=None,
                   help="Comma-separated key tokens to (re)teach, e.g. "
                        "'vol_up,vol_down,mute'. Default: all.")
    p.add_argument("--timeout", type=int, default=15,
                   help="Per-button record timeout in seconds (default 15).")
    p.add_argument("--save", default=None,
                   help="After teaching, run flirc_util save_config to this path.")
    args = p.parse_args()

    if args.list:
        return cmd_list()

    only = None
    if args.only:
        only = {tok.strip().lower() for tok in args.only.split(",") if tok.strip()}

    rc = teach(only, args.timeout)

    if args.save and rc == 0:
        flirc_cmd = _flirc_cmd()
        print(f"Saving config to {args.save} …")
        subprocess.run(flirc_cmd + ["save_config", args.save])
    return rc


if __name__ == "__main__":
    sys.exit(main())
