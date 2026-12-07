# Installing the Linux player

A **player** is the app that runs on the computer connected to a TV. It tunes
the channels the server schedules. You need one player per screen. Install the
server first: see [install-master.md](install-master.md) (Linux or a NAS) or
[install-server-app.md](install-server-app.md) (a Mac or a Windows PC).

Contents:

- [Supported systems](#supported-systems)
- [Install](#install)
- [First-run setup](#first-run-setup)
- [Pairing with the server](#pairing-with-the-server)
- [Autostart](#autostart)
- [Keep the screen on](#keep-the-screen-on)
- [Remote controls](#remote-controls)
- [Checking a player](#checking-a-player)
- [Updating](#updating)
- [Uninstalling](#uninstalling)
- [Mac player](#mac-player)

For a Windows PC, see [install-windows-player.md](install-windows-player.md).

## Supported systems

**Tested.** This is what the project's own TVs run, and the only setup the
player is tested on:

- Linux Mint with the Cinnamon desktop, in an X11 session.
- An Intel mini PC (x86-64, integrated graphics), with VA-API hardware video
  decoding when `player_hwdec` is turned on (see
  [config-reference.md](config-reference.md)).

**Expected to work, not regularly tested.**

- Other Debian, Ubuntu and Linux Mint desktops (XFCE, MATE, GNOME and so on)
  **in an X11 session**, on x86-64. The install scripts use `apt-get`, and the
  player only needs an X11 display, OpenGL and a systemd user session. The
  screen-blanking script knows XFCE and Cinnamon. On another desktop you turn
  off blanking and the screen lock yourself.

**Runs, not fully tested.**

- **Wayland sessions**, through XWayland: it asks Qt for X11 (`QT_QPA_PLATFORM=xcb`), and a
  Wayland desktop provides an X11 display for that. Tried and working on
  Raspberry Pi OS's labwc desktop and on Ubuntu 26.04's GNOME (which has no
  X11 session left). The player says so in one log line at start. Where the
  login screen still offers an X11 (Xorg) session, that is the tested one.
- **Raspberry Pi 5 and other 64-bit ARM boards**: works, but not yet
  tested on a real board. We tested it on a Pi-like ARM system with
  Raspberry Pi OS's desktop. It needs Raspberry Pi OS "trixie" (64-bit) or
  newer: `install.sh` stops on older ones such as "bookworm" and says so.
  The Games channel's emulator cores come in ARM builds. A Raspberry Pi 5
  has no hardware H.264 decoding, so it decodes video on its processor:
  ordinary shows up to 1080p play fine, a weaker board may stutter, and the
  built-in web pages need memory.

**Not supported.** Nobody has made these work, and the scripts do not help
you:

- **Distributions without `apt`** (Fedora, Arch, openSUSE and others).
  `install/system-deps.sh` stops on them. You would have to find the
  matching packages yourself.
- **A box with no desktop session.** The player is a full-screen window
  inside a normal desktop login, and the service waits for
  `graphical-session.target`.

On any system the player also needs:

- **A user that logs in automatically** if the box should come up as a TV
  without a keyboard. The scripts do not set this up. Use your desktop's login
  settings.
- **The network.** The player streams all video from the server over HTTP. It
  does not need your media folder mounted.

The player's own HTTP API listens on port 7978 by default (a TV set up
before December 2026 keeps 7979). The server is on 7979, so one computer can
run both.

### Smooth video: let full-screen windows skip the compositor

A desktop compositor redraws every window through its own pipeline. For a
full-screen video player that costs frames: motion judders or tears. Tell the
desktop to leave full-screen windows alone.

On Cinnamon: **System Settings**, then **General**, and turn on **Disable
compositing for full-screen windows**. Or, in a terminal as the desktop user:

```sh
gsettings set org.cinnamon.muffin unredirect-fullscreen-windows true
```

Other desktops that composite have a setting with the same purpose. Look for
"unredirect" or "full-screen" in the window manager's compositor settings.

## Install

Run these as the user who will be logged in on the TV, in a terminal on that
box.

1. Get the code: the release that matches your server, in `~/Krevon`. The
   commands on this page use that path. The server's version is on the
   portal's **Home** page; for a 1.0.1 server:

   ```sh
   sudo apt update && sudo apt install -y git
   git clone --branch v1.0.1 https://github.com/rgeistlinger/krevon-tv ~/Krevon
   cd ~/Krevon
   ```

   After that the TV keeps itself on its server's version (see
   [Updating](#updating)).

2. Install the system packages.

   ```sh
   cd ~/Krevon
   sudo bash install/system-deps.sh
   ```

   It installs `python3-venv`, `python3-dev`, `build-essential`,
   `libxcb-cursor0`, `mpv`, the libmpv library (`libmpv2`, or `libmpv1` on
   Ubuntu 22.04 and Mint 21), `libnss3`, `libminizip1t64` (`libminizip1` on
   older systems), `avahi-utils` and five X11 libraries a desktop install already has (`libxdamage1`, `libxcb-icccm4`, `libxcb-keysyms1`, `libxcb-xkb1`, `libxkbcommon-x11-0`). If the system's
   repositories have neither `libmpv2` nor `libmpv1`, the script stops with
   an error before installing anything: the player cannot start without
   that library.

   Do **not** install `libmpv-dev`. On Ubuntu 24.04 and Mint 22 it replaces an
   audio library and breaks HDMI audio routing. The symptom is the TV losing
   the HDMI signal every few minutes during playback. The script installs
   only the library itself, and stops without installing anything if a
   package would replace that audio library.

3. Install the Python environment.

   ```sh
   cd ~/Krevon
   bash install.sh
   ```

   The script waits for you to press Enter. It creates a virtual environment
   in `env/`, installs the exact package versions pinned in
   `install/requirements.txt`, and checks that the default runtime files are
   present. If a package fails to install, the script stops with an error.
   Fix the problem shown in the pip output and run it again.

   At the end it asks **Set this box up as a TV now?** Answer yes on a box
   that is a TV: Krevon then starts whenever you log in
   ([Autostart](#autostart)), the screen stays on
   ([Keep the screen on](#keep-the-screen-on)), and the player starts at once
   and shows the setup screen. Answer no on a computer you also use as a
   desktop.

4. If you answered no, start the player from a terminal inside the desktop
   session.

   ```sh
   cd ~/Krevon
   env/bin/python3 krevon_player_qt.py
   ```

   The player opens full screen. On a new install it shows the setup screen.
   For a window instead of full screen, add `--no-fullscreen`.

   Move the mouse to show the pointer and two buttons in the top right
   corner, **Window** and **Quit** (in a window, **Full screen** and
   **Quit**). They hide again after 3 seconds. **F11**
   switches between full screen and a window, and the player opens the same
   way next time.

Only one player can run at a time on a box. A second start exits with an
error.

## First-run setup

With no configuration, the TV shows **First-run setup needed**, a QR code, a
URL of the form `http://<tv-address>:7978/static/setup.html`, and a 6-digit
**setup token**.

1. Scan the QR code with a phone on the same network. The token is part of
   the link. Or open the URL on any device. (If no QR code is shown, the URL
   still works.)
2. **Welcome.** Click **Get Started**.
3. **Mode.** Pick **Player**.
4. **Server.** Click **Browse** to search the network for your server and
   click **Use** next to it. If nothing is found, type the server's address,
   for example `http://192.168.1.50:7979`. The wizard checks that the server
   answers before it lets you continue. See
   [Finding the server's address](#finding-the-servers-address).
5. **This Player.** A display name for this TV, such as `Living Room`. Plain
   ASCII, up to 63 characters. You will see this name when you approve the TV.
6. **Options.** The defaults are fine.
   - **Advertise on local network (Bonjour)** lets other devices find this
     player.
   - **Advanced** has the HTTP port for the player's own API.

   The wizard does not set up starting at boot. See [Autostart](#autostart).
7. **Review.** Click **Finish Setup**. If the page asks for the setup token,
   type the 6 digits shown on the TV.

The player saves `confs/main_config.json` and starts again by itself with
the new settings, whether it runs as a systemd service or you started it by
hand.

The setup token is also printed in the player's terminal output and log, as
`[Krevon SETUP] One-time setup token: ...`. A new token is made at every
start.

### Finding the server's address

On a Docker server, the installer prints the address, and
`./krevon-server status`, run in the server's folder, shows it again. To
look it up on the server's computer:

- Mac: System Settings → Wi-Fi (or Network) → **Details**.
- Windows: Settings → Network & internet → your connection → **Properties**
  (**IPv4 address**).
- Linux: `hostname -I`.

Reserve that address for the server in your router, so that it does not
change.

## Pairing with the server

A new TV may not download anything until an administrator approves it. This
is **pairing**.

1. After setup, the TV shows **Pair this TV** with a 4-digit code and the
   name you gave it.
2. On any device, sign in to the server's portal as an administrator.
3. Open **Server** in the sidebar, tab **Health** (the page titled
   **Clients**).
4. Under **TVs waiting to pair**, find the TV by name. Check that the code is
   the one on the TV screen.
5. Click **Approve**.

Within a few seconds the TV collects its token, syncs the database and station
configs from the server, and starts playing.

Good to know:

- A pairing request lasts 15 minutes. After that the TV asks again by itself
  and shows a new code.
- **Deny** makes the TV show **This TV was not approved**. It asks again
  after a few minutes.
- **Unpair** on the same page revokes a TV. It stops syncing and playing
  until it is approved again.
- Waiting requests are kept in memory. If the server restarts, the TV asks
  again.
- The player keeps its token in `runtime/master_pairing.json`. If you point
  the player at a different server, it pairs again.

After pairing, the player syncs from the server every hour
(`sync_auto_interval_seconds`). To sync now, open the player's own portal at
`http://<tv-address>:7978/` (7979 on a TV set up before December 2026) and
click **Sync**.

## Autostart

`install.sh` sets this up when you answer yes to **Set this box up as a TV
now?** To do it later, or on a box installed before December 2026, install
the systemd user service once the player works when started by hand.

1. Run the installer.

   ```sh
   cd ~/Krevon
   bash install/install_services.sh
   ```

2. Answer the question:
   - `Enable krevon.service?` Yes. This is the player.

3. Start the player now, or log out and in again.

   ```sh
   systemctl --user start krevon
   ```

The installer also turns on lingering for your user (`loginctl
enable-linger`).

Day-to-day commands:

| Command | What it does |
|---|---|
| `systemctl --user status krevon` | Is it running? |
| `systemctl --user restart krevon` | Restart the player |
| `systemctl --user stop krevon` | Stop it |
| `journalctl --user -u krevon -f` | Follow its log |

The player also logs to `runtime/krevon.log`.

The service restarts the player if it crashes. It does **not** restart it
after exit code 78 (configuration problem, for example a player with no
server address) or exit code 4 (another player is already running). Fix the
cause, then start the service yourself.

The service also restarts a player that **hangs**. A hung player is still
running, but its picture is frozen and the remote does nothing. While it is
healthy the player reports to systemd every 10 seconds. If systemd hears
nothing for 90 seconds, it stops the player and starts it again on the
channel it was on. The next start writes one line about it to
`runtime/krevon.log`. See
[troubleshooting.md](troubleshooting.md#the-player-restarted-by-itself).

The watchdog settings are not in `krevon.service`. They are in a separate
file beside it that Krevon owns and rewrites on update:
`~/.config/systemd/user/krevon.service.d/50-krevon-watchdog.conf`. Your
`krevon.service` is yours: `install/update.sh` never changes it. The watchdog
restarts the player only if the unit has a `Restart=` setting, as the one
`install_services.sh` installs does.

Because the player now tells systemd when it is up, `systemctl --user start
krevon` and `restart` return once the player is running, a few seconds later
than before.

To turn the watchdog off on one TV, do not edit Krevon's file. Run

```sh
systemctl --user edit krevon
```

put this in the editor that opens, save, and restart the player:

```ini
[Service]
WatchdogSec=0
```

## Keep the screen on

A Linux desktop has several independent screen-blanking and lock timers. Any
one of them will turn the TV dark while the video keeps playing. `install.sh`
turns them all off when you answer yes to **Set this box up as a TV now?** To
do it by hand:

```sh
cd ~/Krevon
bash install/disable-kiosk-blanking.sh
```

Run it as the desktop user, not with `sudo`. It handles X11 DPMS and
screensaver settings, the XFCE power manager, Cinnamon's idle timer,
light-locker, xscreensaver, and Raspberry Pi OS's screen blanking (the
`swayidle` line that raspi-config's **Screen Blanking** puts in
`~/.config/labwc/autostart`), and adds `xset` lines to `~/.xprofile`.

Do not run it on a computer where you want the screen lock. There is no undo
script. You would have to re-enable each setting by hand.

## Remote controls

A keyboard plugged into the TV works like a remote, with the keys in the
table below. The player also reads a SofaBaton or a FLIRC receiver itself:
nothing extra to install. These are the ways to drive it:

### Web remote

Open `http://<tv-address>:7978/static/remote.html` on a phone on the home
network (7979 on a TV set up before December 2026). No install needed.

### SofaBaton U2 (Bluetooth)

1. In the SofaBaton phone app, program each button to send the keystroke
   listed in the table below. `remotes/sofabaton-u2-mapping.svg` shows the
   layout.
2. Pair the remote with the player box over Bluetooth.
3. That is all: the player finds the remote by itself, also when it is
   paired later or comes back from sleep. It needs your user in the `input`
   group, which `install/system-deps.sh` (step 2 of the install) does; log
   out and in once after that.

   Only on a TV set up before December 2026: if it runs the older separate
   bridge service (`linux/sofabaton_u2_bridge/install.sh`), it keeps using
   it, and the player leaves the remote to it.

### Any infrared remote through a FLIRC USB receiver

A FLIRC is a USB infrared receiver that appears to the computer as a
keyboard. You teach it which remote button sends which keystroke. Teach it the
keystrokes in the table below; the player reads it like the SofaBaton. The
steps and a teaching script are in
`linux/sofabaton_u2_bridge/flirc/README.md`.

### Keys and what they do

| Keystroke | Action |
|---|---|
| `0` to `9` | Enter a channel number |
| `Z` | Go to the number entered |
| `X` | Previous channel |
| Page Up, Page Down | Channel up, channel down (hold to repeat) |
| Arrow keys, Enter, Esc | Move, select and go back in on-screen pages and menus |
| Volume Up or `U`, `V`, Mute or `N` | Volume up, volume down, mute |
| Play/Pause or `P` | Pause and resume |
| Stop or `O` | Stop |
| Rewind or `J` | Back 15 seconds (hold to scrub) |
| Fast Forward, `K` or `L` | Forward 15 seconds (hold to scrub) |
| `H` | Guide |
| `I` | Channel info banner |
| `R` | Subtitles on or off |
| `C` | On-TV settings menu |
| `Q`, `G`, `Y`, `B` | Jump to channel 2, 3, 4, 5 |
| Power | Ignored, so the remote cannot switch the box off |

The player takes over only input devices whose name contains `sofabaton`
or `flirc`. A plain keyboard works through the player's window, so the
Krevon window must be in front.

The on-TV settings menu has these sections: This Player, Channels, Playback,
Bluetooth, Emulator Cores, Remote, Diagnostics and Software Update (see
[Updating](#updating)). The menu
uses `avahi-browse` (from `avahi-utils`) to find Krevon servers on the
network.

At start, the player's log says what drives the remote:
`remote: the bridge runs in the player (SofaBaton / FLIRC)`, or, on a TV
set up before December 2026 with the bridge service,
`remote: the sofabaton-u2-bridge service drives it on this TV`.

## Checking a player

Run the health check on the player box:

```sh
cd ~/Krevon
bash install/health-check.sh
```

It prints `[PASS]`, `[WARN]` or `[FAIL]` for: the service, the local API,
loaded stations, how much schedule is left, whether video is actually
playing, mDNS advertising, the display, and how recent the last sync is. It
checks the port in the TV's own settings (7978 before setup); `--port <n>`
checks another. Until autostart is set up ([Autostart](#autostart)),
the service check shows `[FAIL]` and the summary calls the TV unhealthy;
that one is expected.

## Updating

Players update only when their server has an update to give them. A TV is
never offered a version its server does not know: a Linux TV follows its
server's own version, and a Mac or Windows TV gets only the player build
that came with its server's version of Krevon. So the order is always: the
server first (its owner runs `./krevon-server update`; servers never update
themselves), then the players, by themselves, that night.

When a newer Krevon is out for the server, every TV says so when its Guide
or Settings opens, until someone dismisses the notice with OK or Back (once
per version). **Settings → Software Update → Server update notices** turns
the notices off on that TV (`"server_update_notices": false` in
`confs/main_config.json`).

A TV updates itself to its server's version. Each night between 3 and 5 AM
(the TV's own clock) it asks the server which version it runs and, when the
server is ahead, updates and restarts, which takes about 20 seconds.
**Settings → Software Update** on the TV shows both versions and has **Update
now**, **Check now** and the switch for the night updates (or set
`"player_auto_update": false` in `confs/main_config.json`). A TV never moves to
an older version than the one it has.

The TV follows the commit its server was built from when the server reports
one (`GET /version`, "build"), otherwise the server's release tag. A server
you build yourself reports its commit when it is built with it, in the
server's source folder:
`KREVON_BUILD=$(git rev-parse HEAD) docker compose up -d --build`.

To update a TV by hand, use the update script, not a plain `git pull`:

```sh
cd ~/Krevon
bash install/update.sh            # the latest code on the branch you are on
bash install/update.sh <tag>      # or a specific release tag
```

The script:

1. Refuses to run if you have changed tracked files in the folder. Undo or
   commit those changes first.
2. Fetches the new code.
3. Installs the pinned Python packages from `install/requirements.txt`.
4. Puts the previous version back if the packages fail to install.
5. If `krevon.service` is installed, brings Krevon's own drop-in beside it
   (the hang watchdog, see [Autostart](#autostart)) in line with the new
   version. It never changes `krevon.service` itself.
6. Restarts the player if `krevon.service` is enabled. Otherwise it tells you
   to restart the player yourself.

Your settings in `confs/` and `runtime/` are not touched. If nothing changed,
it says **Already up to date**. It still checks the drop-in then.

The update that first brings the hang watchdog needs the script run
**twice**. The first run is carried out by the copy of the script you already
had, which does not know about the drop-in. The second run says **Already up
to date**, then **Hang watchdog settings updated**, and restarts the player.
Later updates need one run.

The script does not install system packages. If the release notes mention a
new one, run `cd ~/Krevon && sudo bash install/system-deps.sh` again.

The night update runs this same script, as a systemd user unit of its own
(`krevon-update`) so it outlives the restart it ends with. Its output is in
`runtime/player_update.log`.

### Updating a Windows player

The Windows player updates itself from its server too, to the Windows build
that came with the server's version of Krevon: at night by itself, or
with **Update now** in **Settings → Software Update**. It installs only an
installer signed with Krevon's release key (the signature and the checksum are
checked twice: by the player, and again by the updater the installer set up,
which runs with administrator rights so an update needs no prompt). Krevon
closes, installs and starts again. What the updater did is in
`C:\Program Files\Krevon Player\updater\update.log`.

## Uninstalling

1. Remove the player service.

   ```sh
   cd ~/Krevon
   bash install/uninstall_services.sh
   ```

2. Only on a TV set up before December 2026 that has the separate remote
   bridge service: remove it.

   ```sh
   systemctl --user disable --now sofabaton-u2-bridge.service
   rm ~/.config/systemd/user/sofabaton-u2-bridge.service
   systemctl --user daemon-reload
   ```

3. In the server's portal, open **Server**, tab **Health** (the page titled
   **Clients**), and click **Unpair** for this TV.
4. Delete the folder: `rm -rf ~/Krevon`.

Left behind on purpose: the system packages, lingering for your user
(`loginctl disable-linger "$USER"` turns it off), your membership of the
`input` group, and the screen-blanking changes.

## Mac player

The player for macOS is a native app; its source is in the `mac/` folder of
Krevon's repository, and it installs from a package on the
[download page](https://krevon.tv/download/). It pairs with the same server
and has its own setup wizard.
It reads a remote control itself (a SofaBaton U2 programmed as in
`remotes/sofabaton-u2-mapping.svg`); nothing else needs installing.

### Updating a Mac player

A Mac player updates itself from its server, never from the internet, and
only to the Mac build that came with the server's version of Krevon. Once
a day it asks the server for `/updates/appcast.xml`. When a newer version is
there, the TV shows an **Update available** popup; press OK on the remote to
install it. **Settings → Software Update** on the TV checks at once. Each
update is a signed, notarized copy of the app; the Mac checks its signature
before installing it, and installs nothing older than what it has.

Where the server gets the new versions:

- **From Krevon's release site.** Once a day at most (and when you press
  **Check now** under **Server → Features → Player updates**) the server
  fetches the Mac build its version of Krevon names, checks it against that
  release and its checksums, and only then offers it. It never fetches a
  newer Mac build than that; after the server is updated, its Macs follow.
  It keeps that build and one other. Your Macs never contact the site
  themselves, so a Mac on a network without internet still updates once the
  server has the file. The release site is https://downloads.krevon.tv. To
  keep the server from downloading at all, switch **Download this version's player
  updates** off on the same page (or set `"mac_updates": {"relay": false}` in
  `main_config.json`).
- **From files you put there.** If you build the Mac player yourself, copy
  your `appcast.xml` and update files into the server's `runtime/updates/`
  folder. While that `appcast.xml` is there the server offers exactly those
  files and downloads nothing. To make that explicit, set
  `"mac_updates": {"source": "local"}` in `main_config.json`.

Only paired Macs (and admins signed in to the portal) can read the update
feed and download the files. A Mac's pairing token goes with each of its
update requests.

A Mac player made before 28 November 2026 does not send its token with
update requests. While the server still lets unpaired TVs in
(`"require_paired_players": false` in `main_config.json`, the setting a
household that was running before pairing existed uses while it pairs its
TVs) such a Mac updates as before, and the update brings the version that
sends the token. Once the server requires paired TVs, the old Mac's update
check is refused (**Update error** under Software Update): install the
current version on it once by hand, from the `.pkg`. When the server
relays from the release site, an admin can download that installer under
**Server → Features**, section **Player updates**.
