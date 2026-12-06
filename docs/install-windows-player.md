# Installing the Windows player

A **player** is the app that runs on the computer connected to a TV. The
Windows player does what the Linux and Mac players do: it tunes the channels
your Krevon server schedules. Install the server first: see
[install-master.md](install-master.md), or
[install-server-app.md](install-server-app.md) for the server app on a Mac or
a Windows PC.

Contents:

- [What you need](#what-you-need)
- [Install](#install)
- [First-run setup](#first-run-setup)
- [Pairing with the server](#pairing-with-the-server)
- [Full screen, a window, and quitting](#full-screen-a-window-and-quitting)
- [Starting with Windows](#starting-with-windows)
- [Remote controls](#remote-controls)
- [Updating](#updating)
- [Where things are](#where-things-are)
- [Uninstalling](#uninstalling)

## What you need

- Windows 10 (version 1809 or later) or Windows 11, 64-bit (x64).
- Graphics with OpenGL, which every PC graphics chip from the last ten years
  has.
- The PC on the same network as your Krevon server.
- An administrator account for the install. The player itself runs as an
  ordinary user.

A Krevon server and a player can run on the same PC: the server uses port
7979 and the player 7978.

## Install

1. Download `Krevon-Player-Setup-<version>-<build>.exe` from the
   [download page](https://krevon.tv/download/).
2. Run it. The installer is signed. Windows may still show **Windows
   protected your PC** for a new app: click **More info** and check that
   the publisher is **Robert Geistlinger**, then click **Run anyway**. If
   it names anyone else, or no publisher, do not run it.
3. Accept the administrator prompt and follow the steps. Tick **Put a Krevon
   Player shortcut on the desktop** if you want one.
4. Leave **Start Krevon Player** ticked on the last page and click
   **Finish**.

The installer puts the player in `C:\Program Files\Krevon Player`, adds a
Start menu entry, and allows the player through Windows Firewall for your
local network only. It also sets up the updater (see [Updating](#updating)).

## First-run setup

The first time it starts, the player shows **First-run setup needed**, a QR
code, a URL of the form `http://<pc-address>:7978/static/setup.html`, and a
6-digit **setup token**.

1. Scan the QR code with a phone on the same network, or open the URL on any
   device. The token is part of the QR code's link.
2. **Welcome.** Click **Get Started**.
3. **Server.** Click **Browse** to search the network for your server and
   click **Use** next to it. If nothing is found, type its address, for
   example `http://192.168.1.50:7979`. See
   [Finding the server's address](install-player.md#finding-the-servers-address).
4. **This Player.** A name for this TV, such as `Den`. You will see it when
   you approve the TV.
5. **Options.** The defaults are fine.
6. **Review.** Click **Finish Setup**. If the page asks for the setup token,
   type the 6 digits shown on the screen.

The player saves its settings and starts again by itself.

## Pairing with the server

A new TV plays nothing until an administrator approves it.

1. After setup, the player shows **Pair this TV** with a 4-digit code.
2. Sign in to your server's portal as an administrator and open **Server**,
   tab **Health** (the page titled **Clients**). It lists **TVs waiting to
   pair**.
3. Check that the code next to the TV's name is the one on the screen, and
   click **Approve**.

Within a few seconds the player downloads the channels and schedule and
starts playing. After that it syncs from the server every hour.

## Full screen, a window, and quitting

The player opens full screen, like a TV.

- **Move the mouse** to show the pointer and two buttons in the top right
  corner: **Window** and **Quit**. They hide again after 3 seconds. In a
  window the same buttons come up when the mouse moves, the first one
  saying **Full screen**.
- **F11** switches between full screen and a window.
- **Alt+F4** quits.

The player remembers whether it was full screen or in a window, and the
window's size and place, for the next start.

## Starting with Windows

Once you have started the player, it stays on like a TV. If anything other
than you closes it (Windows, a crash, an update), it is back within a
minute. If the PC shuts down while the player is on, it comes back when you
sign in again. When you close it yourself, with **Quit**, Alt+F4 or the
taskbar's **Close window**, it stays closed until you start it again.

To start the player whenever you sign in to Windows, turn on **Launch at
login** in the player's Settings, under **This Player**.

To have the PC sign in by itself as well, so that the TV comes back after a
restart (Windows updates at night) with nobody there:

1. Settings → Accounts → Sign-in options: switch off **For improved
   security, only allow Windows Hello sign-in for Microsoft accounts on this
   device**.
2. Press Win+R, type `netplwiz` and press Enter.
3. Untick **Users must enter a user name and password to use this
   computer**, click **OK** and type that account's password.

Some Windows 11 versions no longer offer the box in step 3; the PC then
waits at the sign-in screen after a restart.

## Remote controls

- **The web remote** works with no set-up: open the player's portal at
  `http://<pc-address>:7978/` on a phone and use **Remote**.
- **A SofaBaton U2, or an infrared remote through a FLIRC USB receiver**,
  programmed as in `remotes/sofabaton-u2-mapping.svg`, works as soon as it
  is paired with the PC. It types keys, and the player turns them into
  remote buttons while the Krevon window is in front. Other keys, and every
  key while another window is in front, go to Windows as usual.

## Updating

The Windows player updates itself from its server, never from the internet,
and only to the Windows build that came with the server's version of Krevon:
at night by itself, or with **Update now** in **Settings → Software Update**
on the TV.

It installs only an installer signed with Krevon's release key. The player
checks the signature and checksum, and the updater the installer set up
checks them again before it runs the installer with administrator rights, so
an update needs no prompt. Krevon closes, installs and starts again.

To turn off night updates, open **Settings → Software Update** on the TV and
switch **Update automatically at night** off.

## Where things are

| What | Where |
|---|---|
| The app | `C:\Program Files\Krevon Player` |
| Settings, schedule, logs | `%LOCALAPPDATA%\Krevon` (`confs\`, `runtime\`) |
| The player's log | `%LOCALAPPDATA%\Krevon\runtime\krevon.log` |
| What the updater did | `C:\Program Files\Krevon Player\updater\update.log` |

## Uninstalling

1. In the server's portal, open **Server**, tab **Health** (the page titled
   **Clients**), and click **Unpair** for this TV.
2. In Windows **Settings → Apps**, find **Krevon Player** and click
   **Uninstall**. This also removes the firewall rule and the updater's
   scheduled tasks.
3. To remove the settings too, delete `%LOCALAPPDATA%\Krevon`.
