//
//  CrashWatchdog.swift
//  KrevonPlayer
//
//  Reopens Krevon when it dies without being quit. 2026-11-21:
//  restarting the NAS left a Mac player with Krevon crashed (getting
//  it back meant finding a mouse to plug in) — a libmpv CoreAudio
//  hotplug callback segfaulted while the TV's HDMI audio device kept
//  coming and going.
//  That crash lives inside libmpv; a TV box must come back by itself
//  whatever the cause.
//
//  A per-user LaunchAgent checks every 20 s: KrevonPlayer not running
//  and no clean-exit marker from this boot → `open` the app. A real quit
//  (⌘Q, Sparkle update, logout) writes the marker in
//  applicationWillTerminate, so the watchdog stays out of the way; a
//  crash never reaches it. A marker from before the last boot doesn't
//  count, so the watchdog also backs up the login item after a restart.
//  Kiosk (TV) mode only — a desktop Mac quitting Krevon stays quit.
//
//  Backoff (2026-11-28): a Krevon that crashes AT LAUNCH used to be
//  reopened every 20 s for ever — on a TV with no keyboard, an endless
//  pile of "quit unexpectedly" dialogs. The agent now keeps a small
//  state file (watchdog-state: "<relaunches> <last relaunch> <up since>",
//  epoch seconds) and spaces the relaunches out: the first one is still
//  immediate (next 20 s check), then no sooner than 1 min, 5 min and
//  15 min after the previous one. The count starts over once Krevon
//  has stayed up for 3 minutes, on a clean quit, and after a reboot.
//  The waits run from the previous relaunch, so a Krevon that ran
//  longer than the wait before dying is reopened at the next check.
//

import Foundation

enum CrashWatchdog {
    static let label = "org.krevon.player.watchdog"

    /// Set when the app terminates only to relaunch itself through
    /// LaunchServices (KioskMode.relaunchIfLaunchdSpawned) — that exit
    /// is not a quit, so no clean-exit marker.
    static var selfRelaunching = false

    private static var supportDir: URL {
        FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Library/Application Support/KrevonPlayer")
    }
    static var cleanExitURL: URL { supportDir.appendingPathComponent("clean-exit") }
    /// Written by the agent's script (see `script(appPath:)`).
    private static var stateURL: URL { supportDir.appendingPathComponent("watchdog-state") }
    private static var plistURL: URL {
        FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Library/LaunchAgents/\(label).plist")
    }

    /// Kiosk launch: clear the last quit's marker and make sure the
    /// agent is installed + loaded.
    static func arm() {
        try? FileManager.default.removeItem(at: cleanExitURL)
        noteIfRelaunched()
        DispatchQueue.global(qos: .utility).async { install() }
    }

    /// Not a TV box (kiosk off): take the agent away if a past kiosk
    /// launch installed it.
    static func disarm() {
        guard FileManager.default.fileExists(atPath: plistURL.path) else { return }
        DispatchQueue.global(qos: .utility).async {
            launchctl(["bootout", "gui/\(getuid())/\(label)"])
            try? FileManager.default.removeItem(at: plistURL)
            try? FileManager.default.removeItem(at: stateURL)
            NSLog("%@", "[Watchdog] removed (kiosk mode off)")
        }
    }

    /// applicationWillTerminate: this exit was meant.
    static func markCleanExit() {
        guard !selfRelaunching else { return }
        try? FileManager.default.createDirectory(at: supportDir,
                                                 withIntermediateDirectories: true)
        try? Data().write(to: cleanExitURL)
    }

    /// Say so in the log when this launch is the watchdog's doing —
    /// the state file was written seconds ago by its `open`.
    private static func noteIfRelaunched() {
        guard let text = try? String(contentsOf: stateURL, encoding: .utf8) else { return }
        let f = text.split(whereSeparator: { $0 == " " || $0 == "\n" }).compactMap { Int($0) }
        guard f.count >= 2, f[0] > 0,
              Int(Date().timeIntervalSince1970) - f[1] < 60 else { return }
        NSLog("%@", "[Watchdog] reopened Krevon after it died without a quit (relaunch \(f[0]) since it last stayed up)")
    }

    /// What the agent runs every 20 s (/bin/sh -c). See the header for
    /// the backoff. State file fields: relaunch count, time of the last
    /// relaunch, time Krevon was first seen running after it (0 = not
    /// seen yet).
    static func script(appPath: String) -> String {
        let app = appPath.replacingOccurrences(of: "\"", with: "\\\"")
        return """
        D="$HOME/Library/Application Support/KrevonPlayer"
        S="$D/watchdog-state"
        NOW=$(date +%s)
        N=0; LAST=0; UP=0
        [ -f "$S" ] && read -r N LAST UP < "$S"
        case "$N" in ''|*[!0-9]*) N=0;; esac
        case "$LAST" in ''|*[!0-9]*) LAST=0;; esac
        case "$UP" in ''|*[!0-9]*) UP=0;; esac
        if pgrep -xq KrevonPlayer; then
          [ "$N" -gt 0 ] || exit 0
          if [ "$UP" -eq 0 ]; then echo "$N $LAST $NOW" > "$S"
          elif [ $((NOW - UP)) -ge 180 ]; then rm -f "$S"; fi
          exit 0
        fi
        M="$D/clean-exit"
        BOOT=$(sysctl -n kern.boottime | sed -E 's/^[^0-9]*([0-9]+).*/\\1/')
        if [ -e "$M" ] && [ "$(stat -f %m "$M")" -ge "$BOOT" ]; then rm -f "$S"; exit 0; fi
        [ -d "\(app)" ] || exit 0
        [ "$LAST" -ge "$BOOT" ] || N=0
        [ "$UP" -eq 0 ] || echo "$N $LAST 0" > "$S"
        case "$N" in 0) WAIT=0;; 1) WAIT=60;; 2) WAIT=300;; *) WAIT=900;; esac
        [ $((NOW - LAST)) -ge "$WAIT" ] || exit 0
        [ "$N" -ge 99 ] || N=$((N + 1))
        mkdir -p "$D"
        echo "$N $NOW 0" > "$S"
        open "\(app)"
        """
    }

    private static func install() {
        let plist: [String: Any] = [
            "Label": label,
            "ProgramArguments": ["/bin/sh", "-c",
                                 script(appPath: Bundle.main.bundleURL.path)],
            "StartInterval": 20,
            "RunAtLoad": false,
            "ProcessType": "Background",
            // System Settings → Login Items lists the agent under
            // Krevon Player rather than as an unknown "sh" item.
            "AssociatedBundleIdentifiers": ["tv.krevon.player"],
        ]
        guard let data = try? PropertyListSerialization.data(
            fromPropertyList: plist, format: .xml, options: 0) else { return }
        let target = "gui/\(getuid())"
        if (try? Data(contentsOf: plistURL)) != data {
            try? FileManager.default.createDirectory(
                at: plistURL.deletingLastPathComponent(),
                withIntermediateDirectories: true)
            do {
                try data.write(to: plistURL, options: .atomic)
            } catch {
                NSLog("%@", "[Watchdog] couldn't write \(plistURL.path): \(error)")
                return
            }
            launchctl(["bootout", "\(target)/\(label)"])
            NSLog("%@", "[Watchdog] installed — reopens Krevon if it dies without a quit")
        }
        // Loaded already → launchctl says so and changes nothing.
        launchctl(["bootstrap", target, plistURL.path])
    }

    @discardableResult
    private static func launchctl(_ args: [String]) -> Int32 {
        let p = Process()
        p.executableURL = URL(fileURLWithPath: "/bin/launchctl")
        p.arguments = args
        p.standardOutput = FileHandle.nullDevice
        p.standardError = FileHandle.nullDevice
        do {
            try p.run()
            p.waitUntilExit()
            return p.terminationStatus
        } catch {
            return -1
        }
    }
}
