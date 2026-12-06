# FLIRC USB → Krevon Linux player

A **FLIRC** is a tiny USB dongle with an IR receiver. You teach it
(once, per physical remote) which IR button should send which USB-HID
keystroke; the mapping lives ON the dongle. To Linux it's just a
keyboard. The Krevon remote bridge (`../bridge.py`) already grabs that
keyboard and turns the keystrokes into `/player/*` HTTP calls — so a
FLIRC drives the player **identically to a SofaBaton**, no new daemon.

> The bridge daemon + systemd unit are still named
> `sofabaton-u2-bridge` for deploy continuity. It handles FLIRC too
> (discovery matches any evdev device whose name contains `flirc` or
> `sofabaton` — see `REMOTE_NAME_MATCHES` in `bridge.py`). A rename to
> a neutral `remote_bridge` is deferred to the Phase-2 in-app
> remote-settings work.

---

## Full setup (living room = reference; repeat verbatim on bedroom)

### 0. Confirm the dongle enumerated

```sh
lsusb | grep -i flirc
#  → Bus 003 Device 004: ID 20a0:0006 Clay Logic flirc
ls /dev/input/by-id/ | grep -i flirc
#  → usb-flirc.tv_flirc_…-event-kbd
```

The bridge finds it by evdev NAME (`flirc.tv flirc Keyboard`), so the
`eventN` number can shuffle across reboots — that's fine.

### 1. Be in the `input` group (for the bridge's exclusive grab)

```sh
groups | tr ' ' '\n' | grep -x input || sudo usermod -a -G input "$USER"
# if it had to add you: log out / back in (or reboot) to pick it up
```

### 2. Install `flirc_util`

`flirc_util` is the CLI that programs the dongle. The official FLIRC
installer adds their Gemfury apt repo and installs the package — the
clean one-liner from <https://flirc.tv/pages/downloads>:

```sh
curl apt.flirc.tv/install.sh | sudo bash -s -- -y
#   -s -- -y  passes -y so the script's interactive prompt doesn't
#             hang when piped (it reads from /dev/tty otherwise).
flirc_util version          # confirm it runs (e.g. 3.27.19)
sudo flirc_util settings     # confirm it talks to the dongle
```

This adds `/etc/apt/sources.list.d/flirc_fury.list` (repo
`https://apt.fury.io/flirc/`) and an `/etc/udev/rules.d/99-flirc.rules`
granting `MODE=0666` on the dongle's hidraw node. The udev rule only
takes effect after a **replug**; until then `flirc_util` needs `sudo`
(which `teach_flirc.py` auto-detects and applies).

> The plain `flirc.tv` CDN `.deb` links are behind a click-through and
> 404 to `curl`, so the installer above is the path of least
> resistance. (The PPA has no `noble` release either.)

### 3a. Pick the right universal-remote profile (READ THIS FIRST)

A FLIRC records whatever IR pulse each button emits — it doesn't care
what device the remote claims to be. But a typical universal remote
**only transmits on buttons that have a function in the currently
selected device profile**, and at use-time the remote is in exactly
ONE profile. So the profile you pick must have EVERY button you want
live at once. Two hard-won lessons (living room, 2026-05-30):

* **Don't use a TV profile** (Samsung/Vizio/etc.) — TVs have no real
  seek buttons, so FF/RW are dead. Also: never use the **Samsung**
  profile specifically — its codes would also drive the actual
  Samsung TV the box is plugged into (double actions, volume fights).
  Any non-Samsung profile avoids that collision.
* **Don't use a streaming-stick profile** (Roku/Fire/Apple TV) — they
  drop the 4 color buttons.
* **DO use a Blu-ray/DVD or DVR/cable-box profile, or a full
  non-Samsung TV brand that happens to carry both.** These have
  working transport (play/pause/stop/FF/RW) AND the color row.
  **`LG` worked on the living-room remote** — full transport + colors,
  no Samsung collision. Try LG first; Sony/Panasonic Blu-ray or a
  cable-DVR code are good fallbacks.

Before teaching, phone-camera-test the trouble buttons (FF, RW, and
the 4 colors): most phone cameras show the IR LED as a faint purple
flash when a button transmits. If a button doesn't flash, that
profile doesn't drive it — pick another.

### 3b. Teach the remote

With the FLIRC plugged in and a physical remote in hand:

```sh
cd ~/Krevon/linux/sofabaton_u2_bridge/flirc
python3 teach_flirc.py --list            # preview the 30-odd functions
python3 teach_flirc.py                   # walk through teaching each
```

For every function the wizard runs `flirc_util record <key>` and waits
for you to press the remote button you want bound to it. Press Enter
to skip a function (leave it unbound). The keystrokes it records match
exactly what the bridge expects, so there's nothing to configure on
the bridge side.

Back the result up afterward so a wiped/replacement dongle is a
one-command restore:

```sh
flirc_util save_config ~/krevon-livingroom.fcfg
```

> A saved `.fcfg` only restores onto the **same physical remote** —
> IR codes differ per remote. If the bedroom uses a different remote,
> re-run `teach_flirc.py` there. If it's the *same* model with the
> same codes, `flirc_util load_config ~/krevon-livingroom.fcfg` works.

### 4. Install / restart the bridge

The bridge unit is the existing one (it now handles FLIRC):

```sh
mkdir -p ~/.config/systemd/user
ln -sf ~/Krevon/linux/sofabaton_u2_bridge/sofabaton-u2-bridge.service \
       ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now sofabaton-u2-bridge.service
systemctl --user restart sofabaton-u2-bridge.service   # pick up new code
```

### 5. Verify

```sh
journalctl --user -u sofabaton-u2-bridge.service -f
#  → found remote node: /dev/input/eventN — flirc.tv flirc Keyboard
#  → grabbed /dev/input/eventN
#  → bridge ready — 1 device(s), player=http://127.0.0.1:7979
```

Point the remote at the FLIRC and press buttons — the player should
respond (channel change, volume, guide, etc). `journalctl -f` shows
each `/player/*` call as it fires.

---

## Switching between FLIRC and SofaBaton

Nothing to switch. The bridge grabs **every** matched device, so a
SofaBaton (Bluetooth) and a FLIRC (USB) attached at the same time
both work — grab whichever remote is closer. To intentionally retire
one, just unpair/unplug it; the bridge auto-rescans on its next
restart (a disconnected device makes a consumer task end → systemd
restarts the bridge → it re-grabs whatever's present).

## Button chart (what the FLIRC is taught to send)

`python3 teach_flirc.py --list` prints the live chart. It mirrors
`../bridge.py:build_keymap` and the SofaBaton mapping at
`remotes/sofabaton-u2-mapping.svg` — one mental model for both remotes.

## Troubleshooting

* **Buttons type into the desktop instead of driving the player** —
  the bridge couldn't `grab()` the FLIRC. Confirm you're in the
  `input` group (step 1) and the bridge is running.
* **`flirc_util record` times out** — the dongle isn't seeing IR.
  Check line-of-sight, fresh remote batteries, and that the remote is
  actually transmitting IR (phone camera trick: most cameras show the
  IR LED as a faint purple flash).
* **A button does nothing in the player but `journalctl` shows the
  keystroke arriving** — the recorded key doesn't match what
  `build_keymap` maps. Re-teach that one with `--only <key>`.
* **Consumer keys (vol/mute/play-pause) won't record** — token
  spelling drifts across flirc_util versions. Run `flirc_util keys`,
  find the right token, and update `BUTTON_CHART` in `teach_flirc.py`.
