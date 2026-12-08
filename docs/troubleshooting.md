# Troubleshooting

Each entry is: what you see, the likely cause, and what to do.

Commands that start with `./krevon-server` are for a Docker server: run them
in the server's folder (where you unpacked the kit, for example
`cd ~/krevon`), with `sudo` in front on a NAS. On the Mac and Windows server
apps, the app's menu has **Show Log** and **Restart Server**, and its data
folder is listed in
[install-server-app.md](install-server-app.md#where-things-are).

Contents:

- [Where to look first](#where-to-look-first)
- [Installing and setting up the master](#installing-and-setting-up-the-master)
- [Signing in and accounts](#signing-in-and-accounts)
- [Players and pairing](#players-and-pairing)
- [Channels and schedules](#channels-and-schedules)
- [Library and metadata](#library-and-metadata)
- [Playback](#playback)
- [Remote controls and the TV box](#remote-controls-and-the-tv-box)
- [Backups](#backups)

## Where to look first

| Where | How |
|---|---|
| Master, everything at once | `./krevon-server doctor` in the master's folder. It checks Docker, the settings, the container, the port, the media folder as the server sees it, the data folders, the clock and the log, and says what to do about each finding. |
| Master log | **Server → Logs** in the portal. Docker: `./krevon-server logs` (`--errors` for warnings and errors only), or the file `runtime/krevon.log`. Mac and Windows apps: **Show Log** in the app's menu |
| Master state | Docker: `./krevon-server status`. Mac and Windows apps: the first line of the app's menu |
| Player log | `journalctl --user -u krevon -f`, or `runtime/krevon.log` in the player's folder |
| Player check | `cd ~/Krevon && bash install/health-check.sh` on the player box |
| TVs as the master sees them | **Server**, tab **Health** (the page titled **Clients**) |

## Installing and setting up the master

### The installer can't reach the download site

`./krevon-server install` or `update` can't download from
https://downloads.krevon.tv, or stops with "This copy of Krevon has no
download location set yet".

**Cause.** The machine has no internet connection, or something between it
and the site blocks it. The second message means `RELEASE_URL` in
`install/release-source.conf` was emptied, for example on a machine kept
off the internet.

**Fix.** Check the connection and run the command again; a cut-off download
continues where it stopped. Or use one of:

- If you have a release folder (on a disk, a USB stick, or at an `https://`
  address someone gave you): `./krevon-server install --from <folder or address>`.
- Build from source: `./krevon-server install --build`, in a folder that has
  Krevon's source. This downloads from Docker Hub, Debian and the Python
  package index.

See [install-master.md](install-master.md#install-download-and-run).

### The installer says a file "does not match the checksum"

**Cause.** A release's `manifest.json` lists the size and SHA-256 checksum of
each file. The file that arrived is different: the download was damaged, a
copy to a USB stick stopped half-way, or the file is not the one that was
released.

**Fix.** Nothing was installed, and a downloaded file that failed the check
has been deleted. Run the command again. For a release on a disk, copy the
whole release folder again. If it fails the same way twice, do not use that
release.

### The installer says the release "is not signed with Krevon's release key"

**Cause.** This copy of the script carries the public half of Krevon's
release key, and the release's manifest has no signature made with that key,
or was changed after it was signed.

**Fix.** Use a release from Krevon's download page. If it is a release you
built yourself with `tools/release-server.sh`, add `--insecure-unsigned`.

### The installer says another Krevon server is already installed

**Cause.** A Krevon container with the same names exists on this machine and
belongs to another folder. The script only acts on the server installed from
the folder it is in, and never replaces another one.

**Fix.** To look after the existing server, run the script in its folder; the
message names it. To run a second server beside it, see
[Two servers on one host](install-master.md#two-servers-on-one-host).

### The installer says the port is already in use

**Cause.** Another program on the host listens on the port, often 7979.

**Fix.** Pick another port: `./krevon-server install --port 7980`. Or find the
program with `sudo ss -ltnp | grep :7979` and stop it.

### The server does not start: "Address already in use"

The container restarts over and over, or `./krevon-server doctor` says the
port is taken by another program.

**Cause.** With host networking the server listens directly on the host. If
another program has the port, the server cannot start.

**Fix.** Find the program with `sudo ss -ltnp | grep :7979` and stop it. Or
move Krevon: set `server_port` in `confs/main_config.json` to a free port
(create the file with `{"server_port": 7980}` if the server has never been
set up) and run `./krevon-server restart`. Players that were set up with the
old address need the new one.

### The log says "Permission denied"

Also "Read-only file system", "attempt to write a readonly database" or
"unable to open database file".

**Cause.** The server may not write to one of its data folders (`confs/`,
`logos/`, `runtime/`), or may not read the media folder. Usually the folders
belong to a different user than the one the server runs as: the server was
switched between root and your own user, or the folders were copied from
another machine.

**Fix.** `./krevon-server doctor` says which folder and which user. Hand the
data folders to that user, for example
`sudo chown -R 1000:1000 ./confs ./logos ./runtime`, then
`./krevon-server restart`. Or run the server as root:
`./krevon-server install --run-as root`. See
[Running the container as your own user](install-master.md#running-the-container-as-your-own-user).

### The log says "No space left on device"

Also "database or disk is full".

**Cause.** The disk that holds `runtime/` is full. Database snapshots are the
usual reason: each is as large as the database, and several kinds are kept.

**Fix.** Free up space on that disk. Delete snapshots you do not need on the
Backups page (**Server**, tab **Backups**), not by hand. Lower
`backup_retention_count` in `main_config.json` if this keeps happening. Then
`./krevon-server restart`.

### The log says "database is locked"

**Cause.** Two jobs wanted to write to the database at the same moment and
one gave up after waiting. A single line during a schedule rebuild or a
library scan is harmless: the job that gave up runs again later.

**Fix.** Nothing, if it happens once. If it repeats every few minutes, a
long job is stuck. Look at the dashboard for a rebuild or scan that never
finishes, and run `./krevon-server restart`.

### An update went back to the previous version

`./krevon-server update` ends with "The update did not work, and everything
was put back".

**Cause.** The new version did not pass its health check in time. The script
put back the previous version, and the database from before the update if
the new version had changed its format.

**Fix.** Your server runs as before. The reason is in the files the message
names, in `.krevon-server/logs/update-<date>-<time>/`: the new version's log
and every step taken. Trying the update again is safe. If it fails the same
way, report it with those files. The database the new version had started to
use is kept in `runtime/newer-database-<date>_<time>/`; delete that folder
when you no longer need it.

### `docker compose up` stops with "KREVON_MEDIA_DIR must be set in .env"

**Cause.** There is no `.env` file, or `KREVON_MEDIA_DIR` in it is empty.

**Fix.** Run `./krevon-server install`: it asks for the folder and writes
`.env`. By hand: `cp .env.example .env`, set `KREVON_MEDIA_DIR` to the
absolute path of your media folder, and run `docker compose up -d --build`
again.

### The setup wizard does not load, or says the address is not recognised

You see a sign-in page instead of the wizard, or a message like "This server
doesn't recognise the address 'nas.example.com'".

**Cause.** You opened Krevon at a host name it does not know. Krevon accepts
IP addresses, `localhost`, single-word names and home-network names ending in
`.local`, `.lan`, `.home`, `.internal`, `.home.arpa` or `.localdomain`. Any
other name, a Tailscale `.ts.net` name included, is refused until it is
trusted. This protects against a class of browser attack (DNS rebinding).

**Fix.** One of:

- Open the wizard at the host's IP address, for example
  `http://192.168.1.50:7979/`.
- Add the name to `trusted_hosts`. Create or edit `confs/main_config.json`:

  ```json
  { "trusted_hosts": ["nas.example.com"] }
  ```

  Then restart the server: `./krevon-server restart`, or **Restart Server**
  in the app's menu.

After setup, signing in as an admin at a new address makes Krevon trust it.

### The wizard's last step fails with "Setup is only accepted from LAN-local clients"

**Cause.** The request reached the server through a tunnel or reverse proxy,
or from an address outside your home network. A new server only accepts setup
from a device on the home network that connects to it directly.

**Fix.** Open the wizard from a device on the same LAN, at the host's IP
address and port.

### On the Mac or Windows server app, the wizard can't finish from another device

**Cause.** The server apps accept a new admin account only from the computer
they run on, so that nobody else on the network can claim a new server.

**Fix.** Run the wizard on the server's own computer: choose **Set Up
Krevon…** in the app's menu, or open `http://localhost:7979` there.

### Setup says "The configuration file can't be read"

**Cause.** `confs/main_config.json` exists but is not valid JSON, or does not
contain a JSON object. This usually comes from editing it by hand: a missing
comma or quote. Setup will not run over a file it cannot read, so that a typo
cannot cost you the whole configuration.

**Fix.** The message names the problem and where it is.

1. Correct the file.
2. Restart: `./krevon-server restart`, or **Restart Server** in the server
   app's menu, or restart the player.

To start over instead, move the file somewhere else and restart. Each time
the wizard saves over an existing file it keeps the previous one as
`confs/main_config.json.before-setup`.

### The wizard says "Media library not mounted"

**Cause.** The folder in `KREVON_MEDIA_DIR` does not exist on the host.

**Fix.** Correct the path in `.env`, run `./krevon-server restart`, and
reload the page. On the Mac and Windows apps, choose the folder again with
**Media Folder: …** in the app's menu.

### The wizard says the media root is "mounted but empty", but it is not

**Cause.** The container cannot read the folder. This is a permissions
problem. It is typical on a NAS when the container runs as a non-root user
that lacks the group that grants access to the shared folder.

**Fix.**

1. Check what the container sees:

   ```sh
   ./krevon-server compose exec krevon-master id
   ./krevon-server compose exec krevon-master ls /app/media
   ```

2. On a Synology-style NAS, add the access group with `group_add` in the
   override file. See [install-master.md](install-master.md#synology-style-nas).
3. On a plain Linux host, make the folder readable by the container's user.

### After "Finish Setup" the page says the server did not come back online

**Cause.** The container did not restart, or did not come up within a minute.
(If you changed the HTTP port in the wizard, the page waits for the server on
the new port.)

**Fix.** Read the log: `./krevon-server logs`, or **Show Log** in the app's
menu. The setup was saved: once the server is up, open the portal at its
address and port.

### `docker compose ps` shows the container as "unhealthy" but the portal works

**Cause.** The health check asks the port in `server_port` in
`main_config.json`. The server is listening somewhere else: it was started
with its own `--port`, or the port is remapped by Docker.

**Fix.** Set `KREVON_HEALTHCHECK_PORT` to the port the server listens on
inside the container, under `environment:` in `docker-compose.override.yml`.

### The master exits at start with "main_config.json validation failed"

**Cause.** A value in `confs/main_config.json` has the wrong type, or the
file sets `"role": "player"` without a `master_url`.

**Fix.** The log lines after that message name each bad key. Correct the
file and start again. See [config-reference.md](config-reference.md).

### The log warns "unknown key ... will be ignored" at every start

**Cause.** `main_config.json` has a key the schema does not declare. Usually
a typo.

**Fix.** Check the spelling against
[config-reference.md](config-reference.md). Every key the server uses is
listed there.

### Every schedule time is off by a fixed number of hours

**Cause.** The container's time zone is wrong. Without `TZ` it runs in UTC.

**Fix.** Set `TZ` in `.env` to your IANA zone, for example
`TZ=America/Chicago`, and run `./krevon-server restart`. The Mac and
Windows apps use the computer's own time zone: change it in the computer's
date and time settings, and the server follows within a minute. The setup
wizard's **Server Clock** step shows what the server's clock says. A
`time_zone` key in `main_config.json`, written by older versions, is
ignored.

### My own standby image or off-air video is replaced after a restart

**Cause.** The container restores the shipped default files in `runtime/` at
every start: `standby.png`, `brb.png`, `signoff.mp4`, `off_air_pattern.mp4`,
`guide_audio/`. Your own guide pictures in `guide_images/` are never replaced.

**Fix.** Save your file under a different name and set that name in the
station's **Off-air & sign-off** settings.

## Signing in and accounts

### The sign-in page asks for a "claim code"

**Cause.** The server is set up but has no administrator account. To create
the first one, you must prove you can read the server's log.

**Fix.**

1. Open the sign-in page. This makes the server write the code to its log.
2. Read the code. Docker:

   ```sh
   ./krevon-server logs --no-follow | grep -i "claim code"
   ```

   Mac and Windows apps: **Show Log** in the app's menu, and look for
   "claim code".

3. Enter the code with the new username and password.

The code is six digits. It changes when the server restarts and after ten
wrong attempts. Wrong attempts are also rate-limited.

### I forgot the admin password

Krevon has no password-reset link and sends no email.

**If another administrator exists.** They open **Server**, tab **Users**, and
set a new password for you.

**If no administrator can sign in.** Remove the account file and create the
first admin again. This removes **all** portal accounts.

1. Stop the server: `./krevon-server stop`, or **Quit Krevon Server** in
   the app's menu.
2. Move the file aside. Docker, in the server's folder:

   ```sh
   mv runtime/users.json runtime/users.json.old
   ```

   (Use the folder behind `KREVON_RUNTIME_DIR` if you moved it; on a NAS
   with `sudo`.) Mac and Windows apps: the file is `runtime/users.json` in
   the app's data folder (`~/Library/Application Support/Krevon Server` on
   a Mac, `%LOCALAPPDATA%\Krevon Server` on Windows); rename it to
   `users.json.old`.
3. Start the server: `./krevon-server start`, or open Krevon Server again.
4. Open the sign-in page. It now offers to create the first admin and asks
   for the claim code. See the entry above.

Paired TVs, schedules and the library are not affected.

### A new user cannot see a page

**Cause.** Members only see what an administrator allowed. Each area of the
portal is a separate capability.

**Fix.** An administrator opens **Server**, tab **Users**, and ticks the
capabilities for that user.

## Players and pairing

### The player wizard's "Browse" finds no server

**Cause.** The player looks for the master with mDNS, which only works within
one network segment. Likely reasons:

- The master runs with Docker Desktop on macOS or Windows, or in bridge
  networking. Its mDNS advertisement never reaches the LAN.
- **Advertise on local network (Bonjour)** was switched off on the master
  (`bonjour_enabled`).
- The TV box and the master are on different networks or VLANs, or the Wi-Fi
  isolates clients from each other.
- The master is still in setup mode. Unconfigured servers are left out.

**Fix.** Type the master's address in the **Server URL** box, for example
`http://192.168.1.50:7979`. See
[Finding the server's address](install-player.md#finding-the-servers-address).
Discovery is a convenience. Everything else works without it.

### The player wizard says "Couldn't reach server" or "Server returned HTTP ..."

**Cause.** The address is wrong, or the master is not running.

**Fix.** The address must start with `http://` and include the port. Open the
same address in a browser on the same network to check.

### The player wizard says "setup token missing or incorrect"

**Cause.** The wizard was opened without the token, or the player restarted
since. A new token is made at every start.

**Fix.** Type the 6 digits shown on the TV now, or scan the QR code again.

### After "Finish Setup" the TV shows the desktop

**Cause.** The player exits after setup so that it can restart with the new
settings. If you started it by hand, nothing restarts it.

**Fix.** Start it again. Then install the service so this happens by itself.
See [install-player.md](install-player.md#autostart).

### The TV says "Pair this TV"

**Cause.** This is normal for a new TV. The master has not approved it yet.

**Fix.** In the master's portal, open **Server**, tab **Health** (the page
titled **Clients**). Under **TVs waiting to pair**, check that the code
matches the TV and click **Approve**.

If the TV is not listed there:

- You are not signed in as an administrator. Only admins see the list.
- The request expired after 15 minutes. The TV asks again by itself. Wait a
  few seconds.
- Too many requests are waiting (the master keeps at most 20, and 3 per
  address). Approve or deny the old ones.

### The TV says "This TV was not approved"

**Cause.** Someone clicked **Deny** for it.

**Fix.** Wait. The TV asks again after about five minutes. Approve it then.

### The TV is paired but plays nothing

**Cause.** One of:

- The first sync has not finished, or failed.
- The master has no stations with a schedule yet.
- The channel the TV is on has no schedule. See
  [A channel is off the air](#a-channel-is-off-the-air).

**Fix.**

1. On the player box, run `cd ~/Krevon && bash install/health-check.sh`.
   It reports whether stations are loaded, whether schedules have run out,
   and how old the last sync is.
2. Force a sync. Open the player's portal at `http://<tv-address>:7978/`
   (7979 on a Linux TV set up before December 2026) and click **Sync**, or
   run this on the player box:

   ```sh
   curl -X POST http://127.0.0.1:7978/system/sync-from-master
   ```

   On a Linux TV set up before December 2026, use 7979.

3. Read the player log for errors that mention the master. A `401` means the
   pairing is no longer accepted. The TV will ask to pair again.

### The player log says "the server runs a newer Krevon"

**Cause.** The master was updated and this TV was not. The TV keeps syncing
and playing. The line is logged once each time the player starts.

**Fix.** Update the TV: `cd ~/Krevon && bash install/update.sh`. See
[install-player.md](install-player.md#updating).

### The TV shows "Lost connection to server"

**Cause.** The player cannot reach the master. The master is stopped or
restarting, or the network is down.

**Fix.** Check the master. The player retries by itself every few seconds.

### The player service stopped and does not restart

**Cause.** The player exited with code 78 (configuration problem) or 4
(another player is already running). The service does not restart after
these, on purpose.

**Fix.** Read `journalctl --user -u krevon -e`.

- Code 78: fix `confs/main_config.json`. A player needs `master_url`.
- Code 4: an old player process is still there. The log prints the command
  that clears it:

  ```sh
  fuser -k 7978/tcp; pkill -9 -f krevon_player_qt; pkill -9 -f QtWebEngineProcess
  ```

  On a Linux TV set up before December 2026, use `7979/tcp`.

Then `systemctl --user start krevon`.

### The player restarted by itself

The log has a line that starts "The previous run was stopped by the hang
watchdog".

**Cause.** The player stopped responding for 90 seconds: the picture was
frozen and the remote did nothing, while the process was still running. The
systemd service noticed, stopped it and started it again on the same channel.

**Fix.** Once is nothing to fix. The TV recovered by itself. If it keeps
happening, find out where the player was stuck:

```sh
journalctl --user -u krevon -e
```

Look for `Watchdog timeout`. The lines after it list every thread of the
player ("Thread 0x... (most recent call first)"). The thread whose list ends
in `main` in `krevon_player_qt.py` is the one that was stuck, and its first
lines say where. If they only show `app.exec()`, it was stuck inside Qt or
the graphics driver. Include those lines when you report the problem.

To turn the watchdog off on one TV, see
[install-player.md](install-player.md#autostart).

### `install.sh` stops with "Python packages failed to install"

**Cause.** A pinned package could not be installed. The script stops rather
than leave a player that will not start. Common reasons are no internet
access, or missing system packages for a package that has to be compiled.

**Fix.** Read the pip output above the message. In `~/Krevon`, run
`sudo bash install/system-deps.sh` if you have not, then `bash install.sh`
again.

### `install/update.sh` refuses to update

**Cause.** One of:

- "Local changes to tracked files would be overwritten": you edited files
  that belong to the code.
- "Package install failed": the new version's packages could not be
  installed. The script has already put the previous version back.

**Fix.** For local changes, undo or commit them and run the script again. For
a package failure, read the pip output, fix the cause and run it again. The
player keeps running the old version in the meantime.

## Channels and schedules

### A channel is missing on one TV only

**Cause.** That TV has it in its own hide list. Each player keeps a list of
hidden channel numbers in `runtime/player_settings.json`
(`disabled_channels`). The list is local and is not synced.

**Fix.** Open that player's portal at `http://<tv-address>:7978/` (7979 on
a Linux TV set up before December 2026) and go to
**Channel Visibility**. Or open the on-TV settings menu, section
**Channels**.

### A channel is missing on every TV

**Cause.** One of:

- The station has **Hide from channel guide** set. It still tunes by number.
- Its feature is switched off under **Server → Features** (PPV, Games, Music,
  TV Shows, Studio).
- It is an adult station. Those are hidden from the normal guide unless you
  chose to show them.
- The TV has not synced since you created the station.

### A channel is off the air

The channel shows the off-air video or stays dark.

**Cause.** One of:

- The schedule ran out. Schedules are finite.
- The station has no programming. A new station has none until you add
  Lineup rules.
- You changed the rules but did not rebuild. Rules only air after a
  rebuild.
- The hours are unprogrammed and there is no fallback content.
- It is a sign-off period you set on purpose.

**Fix.**

1. Open **Schedule**, tab **Lineup**, and pick the station. The page shows
   what will air and warns if the schedule is behind the rules.
2. Click **Rebuild schedule**.
3. Check that **Auto-Extend** (tab **Auto-Extend**) is still on. It is on by
   default and extends schedules before they run out.
4. For unprogrammed hours, set fallback content under **Server → Features**,
   section **Scheduling**.

See [first-channel.md](first-channel.md).

### I cannot use a channel number

**Cause.** The number is taken by another station, or it is reserved:
1, 2, 3, 4, 5, 6, 95, 99 and the game slots (401–410 by default).

**Fix.** Pick another number.

## Library and metadata

### New files do not show up

**Cause.** One of:

- The background scan runs once an hour.
- The file is still being copied. A file that is still growing is skipped
  and picked up by a later scan.
- The file type is not one the scanner reads.
- The file is in a system folder such as `@eaDir`.

**Fix.** Open **Library Admin**, tab **Library**, and click **Update
Library**.

### A library folder is not found, or a category shows no files

**Cause.** The path under **Library Roots** is a host path. Krevon needs the
path inside the container.

**Fix.** Your media folder is `/app/media` in the container. If your shows
are in `<media folder>/tv` on the host, the root is `/app/media/tv`. Use the
**Browse** button next to the row to pick a folder the server can see, then
**Save** and **Update Library**.

In the log, a library folder that is missing and has never held any indexed
files is reported as an information line ("isn't there yet"). That is normal
on a new install for categories you did not set up. A folder that is missing
but whose files Krevon already knows is reported as a warning. That usually
means a mount problem. Its entries are kept until the folder is back.

### No posters, no episode titles, no descriptions

**Cause.** One of:

- No TMDB key is set.
- The key is the wrong kind. Krevon sends the key as TMDB's `api_key`
  parameter, so it needs the **API Key**, not the long "API Read Access
  Token".
- The files' names do not contain a season and episode number in a form the
  scanner reads (`S01E02`, `1x02`, `Season 1 Episode 2`).
- A new library is still being enriched. Movie lookups are limited to 25 per
  scan by default.

**Fix.** Set the key under **Server → API Keys**, then **Update Library**.
For a show that is matched wrongly, use the show's page under **TV Shows**.

### A folder I skipped in the wizard is not in the library

**Cause.** A row left on **skip / add later** is not saved.

**Fix.** Add it: **Library Admin**, tab **Library**, **Library Roots**,
**+ Add category**, the category and the folder's path. The category for
music videos is `other`.

### Transcripts are never made

**Cause.** On a Docker server, the transcription packages are not in the
image: a default build leaves them out, and the task idles. (The Mac and
Windows server apps have them built in.) **Server → Features**, section
**Local LLM**, says whether they are installed, and whether transcription is
switched on.

**Fix.** On Docker, set `KREVON_TRANSCRIPTS=gpu` (or `cpu`) in `.env` and
rebuild with `docker compose up -d --build`. On the apps, switch **Whisper
Transcription** on. See
[optional-services.md](optional-services.md#local-llm).

### The master's CPU is busy for hours or days

**Cause.** Transcription on the CPU. This is how the Mac and Windows server
apps transcribe, and on Docker it happens when the image was built with
`KREVON_TRANSCRIPTS=cpu`, or with `gpu` on a machine where the GPU cannot be
used. The task works through every episode, movie and commercial in the
library, and on a CPU that is slow.

**Fix.** One of:

- Open **Server → Features**, section **Local LLM**, and switch transcripts
  off.
- On Docker, rebuild with `KREVON_TRANSCRIPTS=off`.
- Give the container a working GPU. See
  [optional-services.md](optional-services.md#local-llm).

### Break judging, subtitle translation or naming commercials does nothing

**Cause.** No Ollama answers at the configured address (default
`http://127.0.0.1:11434`), the model isn't pulled there, or transcripts are
off. All three need transcripts.

**Fix.** Under **Server → Features**, section **Local LLM**, click **Test**: it
says whether Ollama answers and whether the model is there. See
[optional-services.md](optional-services.md#local-llm).

## Playback

### Live TV in the browser stutters or keeps buffering

**Cause.** The master encodes the stream as you watch. Stutter means the CPU
cannot encode as fast as the video plays.

**Fix.** Open **Stream Settings** and lower the load:

- Pick a preset for a weaker CPU, or lower the frame size and bitrate.
- Keep the x264 preset on `ultrafast`.
- Turn off **multi-aspect**. It runs two encoders per channel.
- Turn off subtitle burn-in if you do not need it.

Changes apply to streams started after you save. With an NVIDIA GPU, use
NVENC. See [install-master.md](install-master.md#optional-nvidia-gpu).

### A show or movie is slow to start away from home

**Cause.** The file is an MP4. An MP4 keeps its index in one block, often at
the end of the file, and a player has to download all of it before it can
show the first frame. For an hour of video the index can be 20 MB: a moment
on the home network, half a minute on a phone. An MKV's index is a few
kilobytes, so MKV files start quickly anywhere.

**Fix.** Rewrap the MP4s as MKV. Nothing is re-encoded: the picture, sound
and subtitles stay exactly as they are.

1. Open **Library Admin** in the sidebar, tab **Convert**.
2. Under **Find by source format**, choose **MP4**, load the files and add
   the shows you want to the queue list.
3. Set **Target format** to **MKV** and **Video codec** to **Copy**.
4. Turn on **Replace original**. The library, schedules, chapter and break
   points follow each file to its new name, and the originals move to a
   dated `.transcode_quarantine` folder rather than being deleted.
5. Click **Enqueue**.

A copy runs as fast as the disks allow. A file that is on the air is skipped
until it is off.

### Live TV says "Too many active streams"

**Cause.** The master encodes at most 2 channels at once by default.

**Fix.** Close a stream and wait about a minute for its encoder to stop. Or
raise **Concurrent channel cap** under **Stream Settings**, if the CPU can
take it.

### The TV loses the HDMI signal every few minutes during playback

**Cause.** The package `libmpv-dev` is installed on the player. On Ubuntu
24.04 and Mint 22 it replaces an audio library, and that breaks HDMI audio
routing.

**Fix.**

```sh
sudo apt-get remove libmpv-dev
sudo apt-get autoremove
sudo apt-get install libjack-jackd2-0
```

`install/system-deps.sh` leaves `libmpv-dev` out for this reason.

### The TV screen goes dark after a few minutes

**Cause.** A screen-blanking or screen-lock timer of the desktop. There are
several, and each works on its own.

**Fix.** Run `cd ~/Krevon && bash install/disable-kiosk-blanking.sh` as the
desktop user. If the screen still goes dark, try another HDMI cable or port.

### A game does not start

**Cause.** The player has no emulator core for that console, or the ROM file
is not readable.

**Fix.** Open the on-TV settings menu, section **Emulator Cores**, and
install the core. The player needs internet access for the download.

### Installing an emulator core fails

**Cause.** Games are an optional add-on. Krevon does not ship or host the
emulator cores: the **Emulator Cores** menu downloads each one from the
libretro project's own server (`buildbot.libretro.com`). If that server is
unreachable, or the project has renamed or withdrawn a core, the install
fails and the menu says which of the two it was.

**Fix.** Try again later if the server could not be reached. If the core is no
longer offered at the address Krevon knows, install it yourself: get the core
for your system from the libretro project (or your distribution's
`libretro-*` package) and put the `.so` file in
`~/.config/retroarch/cores/`. Krevon uses any core it finds there.
Picodrive (Genesis / Mega Drive) is licensed for non-commercial use only.

### The weather channel shows Indianapolis

**Cause.** No location is set. That is the built-in default.

**Fix.** **Server → Features**, section **Weather**.

## Remote controls and the TV box

### The remote does nothing on a Linux player

**Cause.** The player reads the remote itself, and cannot read it. Usually
your user is not in the `input` group yet, or has not logged in again since
it was added.

**Fix.**

1. Check the player's log at start. It says
   `remote: the bridge runs in the player (SofaBaton / FLIRC)`, or
   `remote bridge not started in the player` with the reason. About 90
   seconds after start, a remote the player can't read gets a warning:
   `… this user is not in the input group …`.
2. Run `cd ~/Krevon && sudo bash install/system-deps.sh`. It adds your user
   to the `input` group. Then log out and in, or reboot.
3. Check that the remote is paired over Bluetooth (SofaBaton) or plugged in
   (FLIRC), and programmed as in
   [Remote control](remote.md).

Only on a TV set up before December 2026 with the separate bridge service
(the log says `remote: the sofabaton-u2-bridge service drives it on this
TV`): check it with
`bash ~/Krevon/linux/sofabaton_u2_bridge/install.sh --check`, repair it by
running the same command without `--check`, and watch it with
`journalctl --user -u sofabaton-u2-bridge.service -f`.

### Remote button presses also type letters on the desktop

**Cause.** Krevon could not take exclusive control of the remote because
your user is not in the `input` group.

**Fix.** `sudo usermod -a -G input "$USER"`, then log out and in, or reboot.

### A USB keyboard does not change channels

**Cause.** A keyboard works through the player's window. Another window is
in front, so the keys go there.

**Fix.** Click the Krevon window, or close the window in front of it. Page
Up and Page Down change the channel; the other keys are in
[Remote control](remote.md). The web remote at
`http://<tv-address>:7978/static/remote.html` (7979 on a Linux TV set up
before December 2026) works too.

## Backups

### Restore asks for a password

**Cause.** Restoring replaces the database, so you confirm it with the
password of the account you are signed in with.

**Fix.** Enter your own password. "Wrong password" attempts are rate-limited
like sign-in. Your account needs the backups capability.

### After a restore, API keys or accounts are not what they were

**Cause.** A snapshot holds the database only. API keys, PINs, accounts,
paired TVs and station config files are not in it.

**Fix.** Keep a copy of `confs/` and `runtime/` as well. See
[install-master.md](install-master.md#backups-and-restore).

### Something is wrong after an upgrade

**Cause.** A new version changes the database when it first starts. There is
no downgrade.

**Fix.** `./krevon-server rollback` goes back to the version from before the
last update, with the database from before it. By hand: before it changes
anything, the new version takes a snapshot labelled `preUpgrade`. To go back
you need the previous version and that snapshot together. Follow
[Going back to an older version](install-master.md#going-back-to-an-older-version).

### The portal says "Krevon has not started"

**Cause.** The database was last used by a newer version of Krevon than the
one that is installed now. An older version does not open a newer database,
because writing to it could damage it. The page and the log name both schema
versions. The database has not been changed.

**Fix.** One of:

- Install the newer version again and restart (`./krevon-server update`).
  Nothing is lost.
- Put back the database from before the upgrade. If the newer version came
  from the last `./krevon-server update`, `./krevon-server rollback` does
  it. The message names the newest snapshot in `runtime/backups/` that this
  version can open. The steps are in
  [Going back to an older version](install-master.md#going-back-to-an-older-version).

### Restore says the snapshot was made by a newer version of Krevon

**Cause.** The snapshot was taken while a newer version was installed. This
version does not restore it, for the same reason.

**Fix.** Pick a snapshot from before the upgrade, such as the one labelled
`preUpgrade`. Or install the newer version first.

### A restore made things worse

**Fix.** Before every restore the master takes a pinned snapshot of the
database as it was. Find it on the Backups page (label `preRestore`) and
restore that.
