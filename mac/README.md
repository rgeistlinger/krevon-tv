# Krevon — Apple

Native Apple-platform clients for [Krevon](https://krevon.tv) — the broadcast and cable TV simulator.

This repo contains everything that needs to be built with Xcode and signed under an Apple Developer account.

## Layout

```
Player/    KrevonPlayer.app — macOS player. Embeds libmpv + libretro
           cores for video, music, web channels, and emulator games.
           Runs as a kiosk-mode TV box, paired with a Krevon master
           that serves channel listings + media.

Studio/    KrevonStudio.app — macOS admin app for editing station
           configs, scheduling, library management. (Coming.)

Remote/    KrevonRemote.app — iOS app for tuning channels, browsing
           the guide, and triggering PPV/game rentals from your
           phone. (Coming.)

Shared/    Swift Package shared by the three apps above — Bonjour
           discovery, master HTTP client, settings persistence,
           common UI primitives. (Coming.)
```

## Build

Each app has its own Xcode project under its folder. Standard `open Player/KrevonPlayer.xcodeproj` and build.

The KrevonPlayer Release build pattern, kept for the iCloud xattr issue (see memory):

```bash
cd Player
xcodebuild -project KrevonPlayer.xcodeproj \
  -scheme KrevonPlayer \
  -configuration Release \
  -derivedDataPath /tmp/krevon-mac-build \
  -allowProvisioningUpdates clean build
cp -R /tmp/krevon-mac-build/Build/Products/Release/KrevonPlayer.app /Applications/
```

## Add-ons

KrevonPlayer can carry channel add-ons: optional channels whose source is not
part of this repository. `Player/KrevonPlayer/AddOns.swift` is the whole seam
and explains it. In short: an add-on is a class that conforms to
`ChannelAddOn`; its Swift files go into `Player/KrevonPlayer/LocalAddOns/`,
which git ignores, together with one class named `KrevonLocalAddOns` that
lists the add-ons of the build. A clean checkout has no such folder and
builds the plain app, with no add-ons and nothing extra in its log.

For packaged builds:

| Script | What it does |
|---|---|
| `installer/local-addons.sh stage [FOLDER]` | Copies the Swift files of the add-ons in `FOLDER` into `LocalAddOns/`. `clear` takes them out again; `status` lists what is there. |
| `KREVON_FLAVOR=personal installer/build-pkg.sh` | Builds the app with those add-ons and names it `KrevonPlayer-<version>-<arm64|intel>-personal.pkg` (`KREVON_ARCH=arm64`, the default, or `x86_64`). Without the variable it builds the plain app, and refuses if `LocalAddOns/` is not empty. |
| `installer/check-plain-build.sh <.app, .pkg or .zip>` | Says whether a build is the plain one. Run it on anything before it is published: a personal build is for your own machines only. |
| `installer/release.sh <version>` | One run, two builds. The plain app always: notarized, then made into the release folder `installer/build/release/krevon-mac-<version>/` by `installer/make-mac-release.sh`, which refuses anything but a plain build. That folder is never deployed anywhere by the script. When an add-ons folder is found it then builds the personal app too, and that one — never the plain one's folder — goes to your own master's update feed. Without an add-ons folder your master gets the plain build. |

The server side of add-ons (the channel's page, station and feature switch,
and the Linux player) is described in the server repository,
`docs/add-ons.md`.

## Requirements

- Xcode 16+ (uses synchronized folder groups and modern Swift toolchain)
- macOS 14.6+ (deployment target)
- Apple Developer account configured in Xcode (for code signing)

## Volume control on HDMI / external-volume outputs

The Krevon Player's volume keys (`Vol+`, `Vol−`, `Mute`) work by
calling AppleScript to adjust the macOS system output volume.

If the player is running on a Mac connected to a TV, soundbar, or
receiver via **HDMI**, **HDMI-ARC**, **S/PDIF**, or any other
"external-volume-controlled" output, **macOS locks the system
volume slider** and the AppleScript call silently no-ops. The
on-screen volume overlay still appears, but the audio level
doesn't actually change. This is a macOS audio-routing constraint
that affects every Mac app, not a Krevon bug — System Settings →
Sound shows the slider grayed out with the message "this audio
device handles volume on its own" or similar. QuickTime, VLC,
Apple Music, etc. all behave the same way on those outputs.

**Recommended setups for HDMI users:**

1. **Use the TV / soundbar / receiver remote.** That device is
   the actual volume authority; trying to route volume control
   through the Mac is fighting the OS.
2. **Universal remote (e.g. Sofabaton U2):** map the remote's
   volume buttons to the TV's HDMI-CEC volume codes in the
   remote's app, so they move the audio where it is really
   controlled.
3. **Switch the Mac to a software-controllable output:** USB DAC
   or 3.5mm line-out to an analog amp brings the system volume
   slider back to life. Trade-off: HDMI audio path goes away.

If you want this to "just work" without a remote: a USB
audio interface plugged into the Mac is the simplest path. The
Krevon Player's volume keys then drive the Mac's system slider
which drives the USB interface, end to end, no CEC involved.

## License

**The source code in this repository** is under the Mozilla Public License 2.0 — see [LICENSE](LICENSE).

**The Krevon Player app you download** (the `.pkg` and the update `.zip`) contains Krevon's own code under the MPL 2.0 and third-party libraries under their own licences. The biggest part is the video engine — mpv and FFmpeg, built as LGPL-2.1-or-later (no GPL-only parts), with libplacebo, FriBidi, libass, FreeType, HarfBuzz and dav1d. No part of the app is under the GPL.

The engine is built from upstream release tarballs by `tools/build-engine.sh`; `tools/engine-versions.txt` lists each tarball with its SHA-256. The bundled libraries, their versions, their licences and where their source comes from are listed in `Player/KrevonPlayer/Licenses/THIRD_PARTY_NOTICES.txt`, which also ships inside the app (Settings → Acknowledgements). If you cannot obtain the source of any bundled library at the version shipped, ask through the project page and it will be provided, for at least three years after the release that contained it.

Krevon started out as a fork of Shane Mason's open-source FieldStation42. It has since been rewritten as its own project, but it would not exist without his. Thank you, Shane.
