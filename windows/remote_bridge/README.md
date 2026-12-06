# Remote → Krevon Windows player bridge

Windows equivalent of the Linux `sofabaton_u2_bridge` daemon. Pair the
remote to the PC once and the remote drives the player through the same
`/player/*` HTTP API the Linux player and the web remote use. The Windows
player starts this bridge itself, inside the player, whenever its API runs:
nothing to install or start.

## What this is (and isn't)

* **What it is:** a small daemon (~430 LOC, no third-party deps beyond
  `requests`) that installs a global low-level keyboard hook
  (`WH_KEYBOARD_LL`), reads the keystrokes a remote sends as a HID
  keyboard, and POSTs them as `/player/*` calls to the local Krevon
  player.
* **What it isn't:** any kind of authoritative input layer. The player's
  `/player/*` HTTP API is the source of truth — same one the web remote
  and the Linux bridge use. The bridge is just glue.

## Why a keyboard hook (the Windows analogue of evdev `grab()`)

Linux grabs the remote's `/dev/input/*` node exclusively so its keys
don't *also* type into the focused window. Windows has no evdev and no
per-device grab, so we install a **global** low-level keyboard hook and
**suppress only the keys that are in the keymap**, and only while the
Krevon window is in front — every other key, and every key while another
window is in front, passes straight through.

> The hook is global (it can't be scoped to one device the way evdev can
> without an input-filter driver). For a couch/kiosk box that's the
> intended behavior.
> Ctrl+Alt+Del and other secure-desktop keys are never suppressable, so
> there's always an escape hatch, and `Alt+F4` still exits the player.

## Prerequisites

* The remote has been programmed (SofaBaton phone app / `flirc_util`) to
  match the button-mapping at `remotes/sofabaton-u2-mapping.svg` — the
  same "all-letters" config the Linux/Mac sides use. If a button does the
  wrong thing, fix it in the remote's config; don't fork the keymap.
* The Krevon player is running **with its API** (i.e. NOT launched with
  `--no-api`). The bridge POSTs to the player's own port on 127.0.0.1:
  7978 on a TV set up from December 2026, 7979 before.
* Python + the player's venv (the bridge re-uses it; only needs `requests`
  + the stdlib, both already present).

## Run it

Only for testing from source (the packaged player runs it by itself).
From the repo root, in the player's venv:

```powershell
python windows\remote_bridge\bridge.py
```

You should see `keyboard hook installed` and `46 keys mapped`. Press a
remote button and the player responds.

### Bring-up / debugging flags

* **`--diagnose`** — print the VK code + name of every key, take **no**
  action, suppress **nothing**. Press each remote button to confirm what
  it actually sends on Windows before trusting the map:

  ```powershell
  python windows\remote_bridge\bridge.py --diagnose
  ```

* **`--no-suppress`** — act on mapped keys but let them pass through too,
  so your physical keyboard still types while you test.

* **`--player-url`** — target a non-default player base URL.

* **`--log-level DEBUG`** — surface per-call HTTP failures (calls are
  fire-and-forget; failures are debug-level so a missed button is quiet).

## Auto-start

The player starts the bridge in a thread of its own process
(`krevon_player_qt.py`, Windows only), pointed at its own port, acting only
while the Krevon window is in front. `--no-remote` on the player's command
line leaves it off.

## Mapping reference

The canonical chart is `remotes/sofabaton-u2-mapping.svg` in the repo
root. What each key does once it reaches the bridge:

| Remote keystroke         | Bridge action                                 |
| ---                      | ---                                           |
| Digits 0–9               | `POST /player/channels/digit/{N}`             |
| Z (E button)             | `POST /player/channels/commit`                |
| X (− / Last)             | `POST /player/channels/prev_channel`          |
| Arrows / Enter / Esc     | `POST /player/web_key/*` (WebView nav)        |
| U / vol_up               | `GET  /player/volume/up` (hold-repeat)        |
| V / vol_down             | `GET  /player/volume/down` (hold-repeat)      |
| N / mute                 | `GET  /player/volume/mute`                    |
| P / play_pause           | `POST /player/playback/toggle`                |
| O / stop                 | `POST /player/commands/stop`                  |
| J (RW) / K, L (FF)       | `POST /player/playback/seek/±15` + hold-scrub |
| Page Up / Page Down      | `GET  /player/channels/{up,down}` (hold)      |
| Q (Red)                  | `GET  /player/channels/2` (Weather)           |
| G (Green)                | `GET  /player/channels/3` (PPV)               |
| Y (Yellow)               | `GET  /player/channels/4` (Games)             |
| B (Blue)                 | `GET  /player/channels/5` (TV Shows)          |
| H (Home)                 | `POST /player/channels/guide`                 |
| R (Record)               | `POST /player/subtitles/toggle` (CC)          |
| C (Menu)                 | `POST /player/settings/toggle`                |
| I (Info)                 | `POST /player/info_banner`                    |
| Power / M / S            | suppressed (no-op)                            |

## Keeping it in sync with Linux

The button→action "bible" is `build_keymap()` in
`linux/sofabaton_u2_bridge/bridge.py`. This file re-expresses the same
assignments in Win32 virtual-key codes. **Any assignment change must be
made in both files** (and the SVG). `tests/test_windows_remote_bridge.py`
pins the Windows side so drift fails CI.

## Architectural notes

* **Hold-to-repeat / hold-to-scrub** is in-process via per-key threads
  (the Windows analogue of the Linux asyncio `HoldManager`). Windows
  auto-repeat key-downs are de-duped; the hold thread owns cadence.
* **Double-tap detection** (single+single → +60s) is server-side in the
  `/playback/seek` route. The bridge is stateless about it.
* **HTTP is off the hook thread.** The low-level hook callback must return
  fast (Windows silently drops a hook that exceeds `LowLevelHooksTimeout`),
  so calls are queued to a worker thread.
* **Foreground gating.** The packaged player's bridge acts on and
  suppresses mapped keys only while the Krevon window is in front, so a PC
  that is also a desktop keeps its keyboard.
