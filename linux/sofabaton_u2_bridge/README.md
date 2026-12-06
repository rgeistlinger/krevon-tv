# Sofabaton U2 → Krevon Linux player bridge

Reads a SofaBaton U2 remote on a Linux TV and drives the player.
Pair the U2 to the box once, install this bridge as a user systemd
service, and the remote drives the player via the same `/player/*`
HTTP API the Mac side uses.

## What this is (and isn't)

* **What it is:** a small daemon (~250 LOC Python) that reads
  evdev events from the U2's two HID nodes and POSTs them as
  `/player/*` calls to the local Krevon player.
* **What it isn't:** any kind of authoritative input layer. The
  player's `/player/*` HTTP API is the source of truth — same one
  the web remote and iOS app use. The bridge is just glue.

## Prerequisites

* The U2 has been programmed in the Sofabaton phone app to match
  the button-mapping at `remotes/sofabaton-u2-mapping.svg` (same
  config the Mac uses). If buttons don't do what they should,
  fix it in the app — don't fork the bridge's keymap.
* The Krevon Qt player is installed at `~/Krevon/` with its venv
  at `~/Krevon/env/`. The bridge re-uses that venv so it doesn't
  need its own.

## One-time setup

**Run the installer** — it does steps 2–3 and the permission step
below, checks each before changing anything, and tells you when a
reboot is needed:

```sh
bash ~/Krevon/linux/sofabaton_u2_bridge/install.sh           # install / repair
bash ~/Krevon/linux/sofabaton_u2_bridge/install.sh --check   # report only
```

The player also logs a warning at boot when a remote is paired but
the bridge isn't running. The manual steps, for reference:

1. **Pair the U2** over Bluetooth (Mint XFCE: `Menu → Bluetooth
   Manager → Search → SofaBaton01278 → Pair`). It'll show up as
   two `/dev/input/event*` nodes — one Consumer Control, one
   Keyboard. The bridge finds them by name, so event numbers can
   shuffle on reboot.

2. **Install the systemd unit** (already in this folder):

   ```sh
   mkdir -p ~/.config/systemd/user
   ln -sf ~/Krevon/linux/sofabaton_u2_bridge/sofabaton-u2-bridge.service \
          ~/.config/systemd/user/
   systemctl --user daemon-reload
   systemctl --user enable --now sofabaton-u2-bridge.service
   ```

3. **Verify** the bridge sees the U2:

   ```sh
   journalctl --user -u sofabaton-u2-bridge.service -f
   ```

   Look for `found U2 node: /dev/input/eventXX — Sofabaton01278 …`
   and `bridge ready — 2 device(s)`.

## Permission gotcha

The bridge calls `device.grab()` to take exclusive ownership of
the U2 events — without it, every digit press would also type
into whatever desktop window has focus. Grab needs the user to
be in the `input` group:

```sh
sudo usermod -a -G input $USER
# logout/login or reboot to pick up the group
```

If the bridge logs `could not grab … (Permission denied)`, the
user isn't in `input` yet. The bridge will keep working, but
button presses will leak to the desktop.

## Mapping reference

See `remotes/sofabaton-u2-mapping.svg` in the krevon repo root
for the full physical-button → keystroke → action chart. Quick
summary of what each key does once it reaches the bridge:

| Sofabaton-app keystroke | Bridge action                              |
| ---                     | ---                                        |
| Digits 0–9              | `POST /player/channels/digit/{N}`          |
| Z (E button)            | `POST /player/channels/commit`             |
| X (− button)            | `POST /player/channels/prev_channel`       |
| Q (Red)                 | `POST /player/channels/ppv`                |
| H (Home)                | `POST /player/channels/guide`              |
| R (Record)              | `POST /player/subtitles/toggle`            |
| Page Up                 | `GET  /player/channels/up` (hold-repeat)   |
| Page Down               | `GET  /player/channels/down` (hold-repeat) |
| volume_up + V (Vol−)    | `GET  /player/volume/{up,down}` + hold     |
| mute (consumer)         | `GET  /player/volume/mute`                 |
| play_pause              | `POST /player/playback/toggle`             |
| stop                    | `POST /player/commands/stop`               |
| J (RW) + K (FF)         | `POST /player/playback/seek/±15` + hold-scrub |
| Power                   | suppressed (don't sleep the box)           |
| M / I / S / G / Y / B   | spare (no-op, reserved for future)         |
| Arrows / Enter / Esc    | passthrough (WebView nav)                  |

## Architectural notes

* **No frontmost-app gating.** The Linux player runs as a kiosk,
  always in front, so every key from the remote is the player's.

* **Hold-to-scrub** is in-process via `asyncio.sleep` loops.

* **Double-tap detection** is server-side in
  `recordSeekAndCheckDoubleTap` (Python `/playback/seek` route),
  not client-side. Same code Mac → server uses. The bridge is
  stateless about double-taps.

* **Stop-on-PPV, sidecar attach, CC track explicit selection,
  /channels/digit|commit|prev_channel|ppv** all live on the
  server side already. The bridge just hits those endpoints.
