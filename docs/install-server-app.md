# Installing Krevon Server on a Mac or a Windows PC

Krevon Server is the master: it keeps your library, builds the schedules and
plays to your TVs. On a Mac or a Windows PC it is an ordinary app that lives
in the menu bar (Mac) or the notification area (Windows). Nothing else needs
installing. The other way to run it, in Docker on Linux or a NAS, is in
[install-master.md](install-master.md); both do the same job.

Contents:

- [What you need](#what-you-need)
- [Install on a Mac](#install-on-a-mac)
- [Install on Windows](#install-on-windows)
- [Set it up](#set-it-up)
- [Everyday use](#everyday-use)
- [Updating](#updating)
- [Uninstalling](#uninstalling)
- [Where things are](#where-things-are)
- [What is different from Docker](#what-is-different-from-docker)

## What you need

- **A Mac** with macOS 15 or later, or **a Windows PC** with 64-bit Windows 10
  (version 1809 or later) or Windows 11.
- A computer that stays on while you watch. The server plays to every TV, so
  when it sleeps, the TVs stop. Both apps have a switch to keep the computer
  awake.
- Your media: TV shows, movies, commercials, bumps. They can be on the
  computer, on a second disk, or on a network share (a mapped drive on
  Windows, a mounted share on the Mac).
- About 2 GB of free disk space for the app and its data, plus about 2 GB
  more if you use transcripts (see
  [optional-services.md](optional-services.md#local-llm)).

## Install on a Mac

Both the Mac and the Windows installers are on the
[download page](https://krevon.tv/download/).

There are two downloads. Pick the one for your Mac: open the Apple menu →
**About This Mac**. If it lists a **Chip** (Apple M1, M2, …), take **Apple
silicon**. If it lists a **Processor** (Intel), take **Intel**.

1. Open the downloaded **Krevon-Server** installer and click through it
   (**Continue**, **Install**). It asks for your Mac's password, puts
   Krevon Server in Applications and starts it. It has no window: a Krevon
   icon appears in the menu bar at the top of the screen.
2. The first time, it asks for your **media folder**: the folder your TV
   shows, movies, commercials and bumps are in. You say which of its folders
   is which in the next step, and you can pick folders elsewhere too.
3. macOS asks whether Krevon Server may **find devices on your local
   network**. Click **Allow**. Without it your TVs cannot reach the server.
   (If you clicked **Don't Allow**: System Settings → Privacy & Security →
   Local Network, and switch Krevon Server on.)
4. Click the menu bar icon and choose **Set Up Krevon…**. Your browser opens
   the setup wizard. Continue with [Set it up](#set-it-up).

If you took the wrong download, the installer says so and names the right
one. The installer and the app are signed and notarized by Apple, so they
open without warnings.

## Install on Windows

Download **Krevon-Server-Setup** from the
[download page](https://krevon.tv/download/).

1. Run the downloaded **Krevon-Server-Setup** program. Windows asks for
   permission to make changes: click **Yes**. The installer puts Krevon
   Server in Program Files, adds it to the Start menu, and lets computers on
   your home network reach it through Windows Firewall (only those on the
   same network).
2. When it finishes, Krevon Server starts. Its icon is in the notification
   area at the bottom right (click the **^** arrow if it is hidden there).
3. The first time, it asks for your **media folder**: the folder your TV
   shows, movies, commercials and bumps are in. A mapped network drive works.
4. Right-click the icon and choose **Set Up Krevon…**. Your browser opens the
   setup wizard. Continue with [Set it up](#set-it-up).

The installer is signed. If Windows shows **Windows protected your PC** when
you run it, click **More info** and check that the publisher is
**Robert Geistlinger**, then click **Run anyway**. If it names anyone else, or
no publisher, do not run it.

## Set it up

The wizard runs in your browser at `http://localhost:7979`. Use the browser
on the server's own computer the first time; afterwards any device on your
home network can open the portal at `http://<the computer's address>:7979`.

To find the computer's address: on a Mac, System Settings → Wi-Fi (or
Network) → **Details**; on Windows, Settings → Network & internet → your
connection → **Properties** (**IPv4 address**). Reserve that address for the
computer in your router, so that it does not change.

1. **Welcome.** Click **Get Started**.
2. **This Server.** A name for the server; your TVs show it when they look
   for one. Under **Advanced** you can change the port (7979).
3. **Admin Account.** The account you sign in to the portal with: a user
   name and a password of at least 8 characters.
4. **Media Library.** For each kind of media, choose its folder: one of the
   folders in your media folder from the list, or any folder with
   **Browse…** (another disk, a network share). Skip what you don't have;
   you can add it later under **Library Admin**.
5. **Server Clock.** Schedules run on the computer's clock and time zone. If
   it isn't the one you watch in, change it in the computer's settings
   (System Settings or Windows Settings → Date & Time). Krevon Server
   notices within a minute and starts again in the new zone; reload the
   page to see it.
6. **TMDB API Key** (optional). Posters, episode titles and descriptions.
   See [optional-services.md](optional-services.md#tmdb).
7. **IGDB Credentials** (optional). Game cover art.
8. **Adult PIN** (only if you chose an Adult folder). Four digits.
9. **Review**, then **Finish Setup**.

The server restarts with your settings and indexes your library; the page
shows the progress. When it is done, click **Open admin portal** and sign in.
Then [make your first channel](first-channel.md) and connect a TV: a
[Linux PC or Raspberry Pi](install-player.md), a
[Windows PC](install-windows-player.md) or a
[Mac](https://krevon.tv/docs/mac-player/).

The first setup has to be done on the server's own computer, at
`http://localhost:7979`. From another device the wizard can't finish: the
app accepts a new admin account only from the computer it runs on.

## Everyday use

The menu bar icon (Mac) or the notification-area icon (Windows, right-click)
has everything the app itself does:

| Item | What it does |
|---|---|
| The first line | Whether the server is running, starting, or stopped, and why. |
| **Open Krevon** | Opens the portal in your browser. |
| **Media Folder: …** | Chooses another media folder. The server restarts. |
| **Start at Login** | Starts Krevon Server when you sign in to the computer. On by default. |
| **Keep This Mac Awake** / **Keep This PC Awake** | Stops the computer from going to sleep while Krevon Server runs (the screen can still turn off). |
| **Show Log** | Opens the server's log. The portal's **Server → Logs** shows the same. |
| **Restart Server** | Restarts the server. |
| **Quit Krevon Server** | Stops the server and the app. Your TVs stop playing. |

Everything else (channels, schedules, the library, users, features) is in the
portal.

**Start at Login** starts the server when someone signs in. So that it comes
back after a restart or a power cut with nobody there, let the computer sign
in by itself:

- **Mac:** System Settings → Users & Groups → **Automatically log in as**.
  macOS offers it only while FileVault is off (System Settings → Privacy &
  Security → FileVault).
- **Windows:** Settings → Accounts → Sign-in options, switch off **For
  improved security, only allow Windows Hello sign-in**; then Win+R,
  `netplwiz`, untick **Users must enter a user name and password to use this
  computer** and type the password once. Some Windows 11 versions no longer
  offer that box.

If another program already uses the server's port, the first line says so
and the app tries again every minute. A Krevon TV player on the same
computer uses port 7978, so the two don't clash.

## Updating

When a new version is out, the portal's dashboard says so. To update:

- **Mac:** download and run the new **Krevon-Server** installer (the same
  kind, Apple silicon or Intel). It quits the running server, installs over
  it and starts the new one.
- **Windows:** download and run the new **Krevon-Server-Setup**. It closes
  the running server, installs over it and starts the new one.

Your settings, library, schedules and users are kept. Your TVs update
themselves afterwards, to the version this server offers them.

## Uninstalling

- **Mac:** quit Krevon Server from its menu and move it from Applications to
  the Trash.
- **Windows:** Settings → Apps → **Krevon Server** → Uninstall. This also
  removes the firewall rule and the sign-in entry.

Both keep your settings, library database and logs, so a reinstall picks up
where you left off. To remove those too, delete the data folder below.
Your media is never touched.

## Where things are

| | Mac | Windows |
|---|---|---|
| The app | `/Applications/Krevon Server.app` | `C:\Program Files\Krevon Server` |
| Settings, library database, schedules | `~/Library/Application Support/Krevon Server` | `%LOCALAPPDATA%\Krevon Server` |
| Log | `~/Library/Logs/Krevon Server/server.log` | `%LOCALAPPDATA%\Krevon Server\Logs\server.log` |

In the data folder, `confs/` holds the configuration (`main_config.json`
and one file per station) and `runtime/` the database, transcripts, images
and backups. [config-reference.md](config-reference.md) describes the files;
the portal sets almost everything in them.

## What is different from Docker

The apps have the same features as a Docker server, with these differences:

- **Uploads.** New episodes you copy in are filed into your library only
  once you choose an uploads folder, under **Library Admin**, tab
  **Incoming**. A Docker server uses `incoming/` in its media folder.
- **Transcripts** are built in and run on the computer's processor (or an
  NVIDIA graphics card on Windows when there is one). On Docker they need a
  build option. See [optional-services.md](optional-services.md#local-llm).
- **Video encoding** uses the Mac's built-in encoder (VideoToolbox), or an
  NVIDIA card on Windows when there is one, else the processor.
- **The time zone** is the computer's own; Docker's comes from `.env`.
  When the computer's zone changes, the server starts again by itself
  within a minute (after any schedule build or transcode that is running).
- **Add-ons** go in `addons/` in the data folder.
