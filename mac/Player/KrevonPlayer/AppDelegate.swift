//
//  AppDelegate.swift
//  KrevonPlayer
//
//  Owns app lifecycle: enters kiosk mode at launch, restores chrome at
//  exit, and provides a DEBUG-only escape hatch (ESC) so we don't lock
//  ourselves out during dev like Phase A did.
//

import AppKit
import CoreText
import SwiftUI

// Singleton-ish app delegate. All mutation happens on the main
// thread via NSApplication's lifecycle callbacks; the few async
// closures that capture `self` (notification observers, post-setup
// refresh tasks) hop back to MainActor before touching mutable
// state. Marked @unchecked Sendable so Swift 6 strict concurrency
// stops flagging the captures inside those @Sendable closures.
final class AppDelegate: NSObject, NSApplicationDelegate, @unchecked Sendable {

    private var escapeMonitor: Any?
    private var settingsShortcutMonitor: Any?
    private var settingsNavMonitor: Any?
    private let server = PlayerServer()
    private let bonjour = BonjourAdvertiser()

    func applicationDidFinishLaunching(_ notification: Notification) {
        // One player per Mac (2026-10-04). A second copy — the same app
        // from another path (a test build beside /Applications), or a
        // double launch — couldn't bind 7979, but its bind check
        // reached the FIRST copy's server and passed, so it ran as a
        // full player beside it: two pictures, two command pollers, two
        // syncs (seen on a Mac player). The copy already playing keeps
        // playing; the newcomer brings it forward and leaves before
        // touching anything.
        let me = ProcessInfo.processInfo.processIdentifier
        if let id = Bundle.main.bundleIdentifier,
           let other = NSRunningApplication.runningApplications(withBundleIdentifier: id)
               .first(where: { $0.processIdentifier != me && !$0.isTerminated }) {
            NSLog("%@", "[KrevonPlayer] another KrevonPlayer is already running (pid \(other.processIdentifier), \(other.bundleURL?.path ?? "?")) — bringing it forward and quitting")
            other.activate()
            exit(0)
        }

        // Force-initialize PlayerServer.startedAt at REAL app-launch
        // time. It's a `static let = Date()`, which Swift initializes
        // lazily on first access. Without this touch, the first call
        // to /system/health (e.g. when fleet monitor first polls this
        // box) is what triggers Date() to run — meaning uptime would
        // report "seconds since first health check" instead of "seconds
        // since app launch." Bug surfaced when a Mac mini was added
        // to fleet targets after the app had been up for hours and
        // uptime read 4 minutes.
        _ = PlayerServer.startedAt

        // Filesystem first — everything else (settings, server, sync)
        // expects the data tree to exist. Fatal if this fails because
        // there's nothing useful we can do without disk access.
        do {
            try Storage.ensureDirectories()
        } catch {
            NSLog("%@", "[KrevonPlayer] FATAL: could not create data directory: \(error)")
            fatalError("Storage bootstrap failed: \(error)")
        }

        // Seed Storage.bootIsFirstRun BEFORE anything touches
        // SettingsStore.shared — the store's init writes a default
        // settings.json which would flip the disk state and make
        // every later "is this a first-run install?" check lie.
        // See Storage.bootIsFirstRun docs for the full story.
        let _ = Storage.bootIsFirstRun
        if Storage.bootIsFirstRun {
            NSLog("[KrevonPlayer] First-run install detected (no settings.json)")
        }

        // Redirect stderr to a real file so the portal's Logs page
        // has something to tail. Has to land BEFORE any other NSLog
        // call we want captured — only the storage check above might
        // be missed (and only on the first-run failure path).
        LogCapture.start()

        // HTTP media auth refresh + PPV channel discovery now run
        // async from the post-server-bind Task.detached below — see
        // the `Task.detached { try await server.start() ... }` block.
        // Both are best-effort and tolerate a slow / unreachable
        // master, so blocking applicationDidFinishLaunching for up
        // to 8s of bounded waits was pure waste. The cached secret
        // lands well before the first channel-tune; the PPV channel
        // is consulted only on iOS-Remote PPV-back-button presses.

        // Register bundled DejaVu Sans + DejaVu Sans Bold so the
        // ChannelFlashBanner renders with the same font the Linux mpv
        // OSD uses. macOS doesn't ship DejaVu by default, so without
        // this the banner falls back to San Francisco — visually
        // distinct from Linux. Files live in KrevonPlayer/Fonts/.
        registerBundledFonts()

        // Subscribe to HID connect/disconnect events so libretro input
        // can route presses to whatever pads the user plugs in.
        // Idempotent. Cores load on demand via PlaybackController when
        // an emulator-channel station is tuned.
        LibretroInput.shared.start()

        // Bridge calibrated controller input → active WKWebView. WKWebView
        // gates the W3C Gamepad API behind user activation that our
        // kiosk webview never receives, so the games TV browse page (and
        // any future web-channel page that opts in by exposing
        // window.krevonHandleControllerInput) needs the controller events
        // pushed to it from native code. LibretroInput already has the
        // calibrated rising-edge data — we just translate retro IDs to
        // string action names and forward.
        LibretroInput.shared.onLogicalButtonDown = { port, retroId in
            let action: String
            switch retroId {
            case Int(RETRO_DEVICE_ID_JOYPAD_A):      action = "A"
            case Int(RETRO_DEVICE_ID_JOYPAD_B):      action = "B"
            case Int(RETRO_DEVICE_ID_JOYPAD_X):      action = "X"
            case Int(RETRO_DEVICE_ID_JOYPAD_Y):      action = "Y"
            case Int(RETRO_DEVICE_ID_JOYPAD_UP):     action = "UP"
            case Int(RETRO_DEVICE_ID_JOYPAD_DOWN):   action = "DOWN"
            case Int(RETRO_DEVICE_ID_JOYPAD_LEFT):   action = "LEFT"
            case Int(RETRO_DEVICE_ID_JOYPAD_RIGHT):  action = "RIGHT"
            case Int(RETRO_DEVICE_ID_JOYPAD_L):      action = "L"
            case Int(RETRO_DEVICE_ID_JOYPAD_R):      action = "R"
            case Int(RETRO_DEVICE_ID_JOYPAD_START):  action = "START"
            case Int(RETRO_DEVICE_ID_JOYPAD_SELECT): action = "SELECT"
            default: return  // not a nav button
            }
            WebChannelController.shared.dispatchControllerInput(
                port: port, action: action
            )
        }

        // Touch the settings store so it loads (or creates defaults)
        // before the server consults it for the listen port.
        _ = SettingsStore.shared

        // (Old per-player ScreenCaptureKit→HLS livetv retired
        // 2026-04-29; the prior cleanup-on-launch step that wiped
        // runtime/hls/ is gone with it. The master-side broadcaster
        // owns its own runtime/livetv/ch_N/ tree on master and
        // cleans up per-channel.)

        // Reconcile login-item registration with settings.launchAtLogin
        // on every launch — handles the cases where:
        //   - First install: register if user wants it (default true)
        //   - User toggled off in Settings last session: unregister
        //   - User manually removed via System Settings → Login Items:
        //     re-register so the setting stays the source of truth
        LaunchAtLogin.syncRegistration()

        if shouldEnterKioskMode {
            // Detect login-item-direct-from-launchd spawn (parent pid 1)
            // and self-relaunch via LaunchServices BEFORE doing any
            // window setup. Login-item launches happen before the user's
            // GUI session is fully attached — windows we create end up
            // in launchd's display session limbo (Cocoa reports them
            // visible but Window Server never composites). The relaunch
            // path opens us via `open`, which routes through
            // LaunchServices into the proper user session. If the
            // relaunch fired, we'll be terminated in ~1s; bail out of
            // the rest of setup so we don't leave half-initialized state.
            if KioskMode.relaunchIfLaunchdSpawned() {
                CrashWatchdog.selfRelaunching = true
                return
            }

            // A TV box reopens itself after a crash (no mouse needed).
            CrashWatchdog.arm()

            KioskMode.enter()

            // Configure the SwiftUI-created window for kiosk display.
            // Single async-after-tick was racing SwiftUI on cold boot
            // (Mac mini login-item launch): NSApp.windows.first was
            // nil at that moment, we silently skipped, then SwiftUI
            // created an unstyled window that never appeared on
            // screen. App was running (visible in Cmd+Tab) but
            // invisible.
            //
            // Poll for up to 5s. The window almost always appears
            // within 100-300ms; the long tail covers cold-boot cases.
            waitForWindowThenStyle(attempt: 0)

            installEscapeHatchIfDebug()
        } else {
            NSLog("[KrevonPlayer] kiosk mode SKIPPED (settings.kioskMode=false or DEBUG without -kiosk)")
            CrashWatchdog.disarm()
        }

        // ⌘, opens the settings sheet from anywhere — including kiosk
        // mode where there's no menu bar to surface File → Preferences.
        // Has to live at the AppDelegate level (not inside a SwiftUI
        // view) so it works even with no window focused.
        installSettingsShortcutMonitor()

        // Arrow keys / OK / Esc drive the on-TV Settings overlay when
        // it's visible. Has to be an AppDelegate-level monitor (not
        // SwiftUI focus) so it works in kiosk mode with no focused
        // control AND so it can CONSUME the events — otherwise the
        // d-pad would leak through to mpv / the web channel behind
        // the overlay. Pass-through when the overlay is hidden.
        installSettingsNavMonitor()
        // Remote keystroke handler (RemoteKeyHandler.swift): a remote
        // that pairs as a Bluetooth keyboard drives the player through
        // it, and so does a keyboard. Always on.
        RemoteKeyHandler.install()
        // Full screen: hide the pointer while the mouse is still.
        IdleCursor.start()
        // Keep the display awake while something is being watched.
        ScreenAwake.start()
        // Settings' keyboard, typed from the phone too (TypingRelay.swift).
        SettingsTyping.start()

        // Sparkle updater — starts the daily background check; the
        // Software Update settings section drives explicit checks
        // through the same updater. Feed URL is derived per-run from
        // the configured masterURL (see UpdateController).
        UpdateController.shared.start()
        // Asks the server once an hour whether a newer Krevon exists for
        // it; the card shows in the Guide and Settings (2026-11-30).
        ServerUpdateNotice.shared.start()

        // Start the in-process HTTP server. Detached so we don't block
        // the main thread; the server self-reports via NSLog when bound.
        // Bonjour is published once the server task succeeds — we don't
        // want to advertise a port nothing's actually listening on yet.
        // After server is up: start the auto-sync timer (initial sync
        // fires immediately, then hourly) and re-tune the last channel
        // we were on (so a restart resumes like a real TV).
        Task.detached { [server, bonjour, weak self] in
            do {
                try await server.start()
                // Best-effort master reaches that used to block
                // applicationDidFinishLaunching for up to 8s combined.
                // Now they run concurrently with everything else
                // post-server-bind. Both are no-ops if no masterURL
                // is set yet (first-run install).
                if let me = self {
                    await me.refreshMediaCredentialsIfNeeded()
                }
                // A plain `let` for the pairing hook below to capture
                // (the task's own `self` is a captured weak var, which
                // a nested concurrent closure may not reference).
                let delegate = self
                await MainActor.run {
                    bonjour.start()
                    SyncTimer.shared.start()
                    // Begin the master-reachability poll so the
                    // ConnectionOverlay can react within ~10s of master
                    // going down. Independent of sync so it surfaces
                    // outages mid-show, not just at the next sync tick.
                    MasterReachability.shared.start()
                    // Operator → player command poller. Lets the
                    // Clients page on master push commands (Sync
                    // Now, etc.) to this Mac even when it sits
                    // behind NAT. See MasterCommandPoller.swift.
                    MasterCommandPoller.shared.start()

                    // Pairing with the server (2026-11-28). The server
                    // hands its database, configs and media key only
                    // to TVs an admin has approved; the agent asks,
                    // waits, stores the token, and re-checks it. Once
                    // approved, fetch what was refused until now: the
                    // media key, then a sync — and, on a TV that has
                    // never had a channel list (fresh install waiting
                    // to be approved), tune to something.
                    PairingAgent.shared.onPaired = { [weak delegate] in
                        await delegate?.refreshMediaCredentialsIfNeeded()
                        _ = await MasterSync.syncAll()
                        let idle = await MainActor.run {
                            PlayerState.shared.currentChannel == nil
                        }
                        if idle {
                            await delegate?.autoTuneFirstContentChannel()
                        }
                    }
                    PairingAgent.shared.start()

                    // Cross-channel severe-weather interrupt banner —
                    // polls master's /weather/active-alerts.
                    WeatherAlertMonitor.shared.start()

                    // MTV-style music-video info strap — polls master's
                    // /system/now-showing/strap for the current channel.
                    MusicVideoStrapMonitor.shared.start()

                    // Reconnect-recovery hook for the prefetched-playlist
                    // drift bug. When master comes back online after an
                    // outage (e.g. docker compose recreate during a deploy),
                    // mpv may have burned through playlist positions on
                    // every "Connection refused" — leaving the user on the
                    // wrong show. On the unreachable→reachable transition,
                    // re-load the current block at the correct airtime.
                    // See backlog/mac_player_master_reconnect_drift.md +
                    // PlaybackController.recoverAfterMasterReconnect.
                    NotificationCenter.default.addObserver(
                        forName: .krevonMasterDidReconnect,
                        object: nil,
                        queue: .main,
                    ) { _ in
                        Task {
                            await PlaybackController.shared
                                .recoverAfterMasterReconnect()
                        }
                    }

                    // Re-publish Bonjour TXT after the wizard saves
                    // so discovering clients (Studio, iOS Remote)
                    // see setup_required flip from "true" to "false"
                    // immediately instead of waiting for the next
                    // app launch. Listens for both the SwiftUI
                    // wizard's save (via SettingsStore observation
                    // would be ideal but for now we reuse the
                    // remote-completion notification, which both
                    // paths fire) and the browser-wizard remote
                    // POST.
                    NotificationCenter.default.addObserver(
                        forName: .setupCompletedRemotely,
                        object: nil,
                        queue: .main
                    ) { [weak bonjour] _ in
                        bonjour?.restart()
                        NSLog("[KrevonPlayer] Bonjour republished after setup completion")
                        // The server URL was just set (or changed):
                        // have the pairing agent look at it now rather
                        // than at its next wake-up.
                        Task { @MainActor in PairingAgent.shared.wake() }
                        // After the wizard saves, also pull the
                        // master-direct media auth secret + PPV
                        // channel discovery. Both bailed early at
                        // app launch because masterURL was nil
                        // pre-wizard; without the media secret,
                        // every /media/stream/ request to master
                        // 401s and content channels show nothing.
                        // weak self captured on the Task directly (not
                        // the enclosing observer closure) — avoids the
                        // Swift-6 "captured var 'self' in concurrent
                        // code" warning; behaviour identical (still
                        // weak, still optional-chained).
                        Task { [weak self] in
                            // 1. Pull master's media auth secret (needed
                            //    before any /media/stream/ request
                            //    would otherwise 401).
                            await self?.refreshMediaCredentialsIfNeeded()

                            // 2. Refresh mpv's http-header-fields so
                            //    the now-cached secret is used on the
                            //    next load.
                            await MainActor.run {
                                VideoPlayer.shared.applyHTTPAuthHeader()
                            }

                            // 4. Wait for the catalog sync that
                            //    SettingsView.save kicked off. Without
                            //    this, an auto-tune below races an
                            //    empty DB and tunes to nothing.
                            _ = await MasterSync.syncAll()

                            // 5. Auto-tune to a sensible first content
                            //    channel — anything that ISN'T channel
                            //    1 if 1 is configured as a stream-only
                            //    channel. Falls back to whatever
                            //    PlaybackController picks as default.
                            await self?.autoTuneFirstContentChannel()

                            // 6. Tell ContentView the post-setup cover
                            //    can come down. Small built-in delay
                            //    in the receiver so a fast LAN flow
                            //    doesn't flash + disappear.
                            await MainActor.run {
                                NotificationCenter.default.post(
                                    name: .postSetupReady, object: nil
                                )
                            }
                            NSLog("[KrevonPlayer] Post-setup master refreshes complete")
                        }
                    }

                    // On-TV Settings → This Player → name change.
                    // The settings overlay mutates SettingsStore then
                    // posts this; we re-advertise so discovering
                    // clients (Studio, iOS Remote, the guide) pick up
                    // the new name without an app relaunch.
                    NotificationCenter.default.addObserver(
                        forName: .krevonBonjourNameChanged,
                        object: nil,
                        queue: .main
                    ) { [weak bonjour] _ in
                        bonjour?.restart()
                        NSLog("[KrevonPlayer] Bonjour republished after name change")
                    }
                }
                // If we restored a tuned channel from disk, tune to it
                // now (after server is up so /player/* endpoints work).
                // Slight delay so the initial sync gets a chance to land
                // before the tune pulls schedule data — avoids racing
                // an empty DB on first launch.
                if let lastChannel = PlayerState.shared.currentChannel {
                    NSLog("%@", "[KrevonPlayer] auto-tuning to last channel \(lastChannel)")
                    try? await Task.sleep(nanoseconds: 1_500_000_000)  // 1.5s
                    // SECURITY: make sure the adult-gated channel list
                    // is current BEFORE the resume tune. It's normally
                    // only refreshed by MasterSync, which can finish
                    // after this auto-tune — leaving gatedChannels
                    // empty so a resumed adult channel plays with no
                    // PIN (the 2026-05-18 "hit or miss" bypass).
                    // init() preloads the persisted cache for the
                    // offline case; this await closes the online race.
                    // Best-effort (≤8s, keeps cache on failure).
                    await AdultPinGate.shared.refreshGatedChannels()
                    _ = try? await PlaybackController.shared.tuneAndPlay(channel: lastChannel)
                }

                // Drain any PPV finalize-watch calls that got queued
                // during a prior outage. Best-effort; if master is still
                // down they stay queued and we'll try again next launch
                // (or after the next successful live finalize).
                await PendingFinalizes.shared.drain()
            } catch {
                NSLog("%@", "[KrevonPlayer] server failed to start: \(error)")
                await MainActor.run { PlayerState.shared.startupProblem = "\(error)" }
            }
        }

        // VideoPlayer is a singleton AVPlayer that lives for the app's
        // lifetime; PlayerView (in ContentView) hosts its layer. Nothing
        // to "start" — first loadfile via PlaybackController kicks it off.
    }

    func applicationWillTerminate(_ notification: Notification) {
        // A quit (⌘Q, Sparkle, logout) — the crash watchdog leaves it be.
        CrashWatchdog.markCleanExit()

        // Stop the recurring sync timer first so we don't fire one
        // mid-shutdown.
        SyncTimer.shared.stop()

        // An add-on may be running a child process for its channel —
        // never leave one behind after Krevon quits.
        MainActor.assumeIsolated { AddOns.channelLeft() }

        // Stop the master-reachability poller so its task doesn't keep
        // running into shutdown.
        MasterReachability.shared.stop()

        // Remove keyboard monitors so we don't leak a global handle.
        if let m = settingsShortcutMonitor {
            NSEvent.removeMonitor(m)
            settingsShortcutMonitor = nil
        }
        if let m = settingsNavMonitor {
            NSEvent.removeMonitor(m)
            settingsNavMonitor = nil
        }

        // Withdraw the mDNS announcement before the server socket closes
        // so clients don't see a stale entry pointing at a dead port.
        bonjour.stop()

        // Stop AVPlayer cleanly so any backing decoder is released.
        Task { @MainActor in
            VideoPlayer.shared.stop()
        }

        // Server shutdown is async; do it synchronously here so the app
        // doesn't exit before Vapor closes its sockets cleanly.
        let sema = DispatchSemaphore(value: 0)
        Task.detached { [server] in
            await server.stop()
            sema.signal()
        }
        _ = sema.wait(timeout: .now() + 3)

        if shouldEnterKioskMode {
            KioskMode.exit()
        }
    }

    /// Decides whether to enter kiosk mode at launch. RELEASE honors
    /// the settings.kioskMode toggle so a user can flip it off in
    /// Settings without rebuilding. DEBUG keeps the historic
    /// `-kiosk` launch-arg override path so devs don't accidentally
    /// kiosk themselves out during normal Run-from-Xcode iteration.
    ///
    /// CRITICAL: skip kiosk on first run. macOS permission prompts
    /// (Local Network, Screen Recording, Microphone) from TCC come
    /// from a different process (tccd) and don't reliably foreground
    /// over our borderless full-screen window. A first-launch user
    /// in kiosk mode would see the Settings wizard but never be able
    /// to grant the permissions the app needs to actually work.
    /// Once they've completed the wizard once (Storage.isFirstRun
    /// flips to false), normal kiosk behavior resumes on next launch.
    private var shouldEnterKioskMode: Bool {
        #if DEBUG
        return CommandLine.arguments.contains("-kiosk")
        #else
        // Skip kiosk mode whenever setup hasn't been completed so
        // (a) a true fresh install can show TCC permission dialogs
        // and the wizard, and (b) a user who closed the wizard
        // without saving gets a chance to finish on next launch
        // (rather than being trapped in a kiosk window with no
        // visible way back to the wizard).
        if !SettingsStore.shared.current.setupComplete {
            NSLog("[KrevonPlayer] setup not complete — skipping kiosk mode so wizard can reach the user")
            return false
        }
        return SettingsStore.shared.current.kioskMode
        #endif
    }

    /// Block dock-icon click from re-showing the window in funky state.
    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool {
        true
    }

    // MARK: - Debug escape hatch

    // MARK: - Settings shortcut

    /// Media auth refresh: fetch the current shared secret from
    /// master and cache it locally so VideoPlayer can wire mpv's
    /// http-header-fields option at init time. Best-effort: if master
    /// is unreachable we keep the previous cached secret (or empty)
    /// and playback may 401 until next launch.
    ///
    /// Async to avoid blocking the main thread on a flaky network at
    /// launch — called from the post-server-bind Task.detached so it
    /// runs concurrently with HTTP server startup, and the secret
    /// lands in SettingsStore well before the first channel-tune
    /// asks VideoPlayer to play anything.
    func refreshMediaCredentialsIfNeeded() async {
        // Read the current master_url + cache binding before fetching.
        // We use these in two places: (1) deciding whether the
        // existing cached secret is still trustworthy if the fetch
        // fails, (2) stamping the new binding when it succeeds.
        let snapshot = await MainActor.run { SettingsStore.shared.current }
        guard let masterURL = snapshot.masterURL?.trimmingCharacters(in: .whitespacesAndNewlines),
              !masterURL.isEmpty else {
            // No master configured yet (pre-wizard); nothing to do.
            return
        }
        let currentNorm = Self.normalizeMasterURL(masterURL)
        let boundNorm = Self.normalizeMasterURL(snapshot.cachedMediaSecretBoundMasterURL)

        // If the cached secret was issued by a DIFFERENT master, we
        // can't trust it — invalidate before fetching so a
        // simultaneous fetch failure doesn't leave us using a wrong-
        // master secret indefinitely.
        if !snapshot.cachedMediaSecret.isEmpty && boundNorm != currentNorm {
            NSLog("%@", "[KrevonPlayer] HTTP media secret cache is bound to '\(snapshot.cachedMediaSecretBoundMasterURL)' but current master is '\(masterURL)' — discarding before refresh.")
            await MainActor.run {
                try? SettingsStore.shared.update { s in
                    s.cachedMediaSecret = ""
                    s.cachedMediaSecretBoundMasterURL = ""
                }
            }
        }

        // Bounded retry — covers the boot-time race where master is
        // still warming up when the player first asks. Three attempts
        // with backoff; same shape as the Linux/Python side.
        var lastError: Error?
        for attempt in 1...3 {
            do {
                let secret = try await MasterClient().fetchMediaCredentials()
                guard !secret.isEmpty else {
                    NSLog("%@", "[KrevonPlayer] HTTP media secret refresh: master returned empty secret (attempt \(attempt)/3)")
                    lastError = nil
                    break
                }
                try await MainActor.run {
                    try SettingsStore.shared.update { s in
                        s.cachedMediaSecret = secret
                        s.cachedMediaSecretBoundMasterURL = masterURL
                    }
                    NSLog("%@", "[KrevonPlayer] HTTP media secret refreshed from master (\(masterURL)) and bound")
                    // Apply to mpv's running http-header-fields so the
                    // very next /media/stream/ request uses the new
                    // value without waiting for the next app launch.
                    VideoPlayer.shared.applyHTTPAuthHeader()
                }
                return
            } catch MasterClient.MasterError.pairingRequired {
                // 2026-11-28: the server gives the media key only to a
                // TV it has approved. Not paired yet is an expected
                // state, not a failure — no retries, no error lines.
                // PairingAgent says so once, and calls this again the
                // moment the TV is approved.
                PairingAgent.noteServerRefused("the media key")
                return
            } catch {
                lastError = error
                NSLog("%@", "[KrevonPlayer] HTTP media credentials fetch failed (attempt \(attempt)/3): \(error)")
                if attempt < 3 {
                    let delayMs = UInt64(400 * attempt) * 1_000_000  // 0.4s, 0.8s
                    try? await Task.sleep(nanoseconds: delayMs)
                }
            }
        }
        if let err = lastError {
            NSLog("%@", "[KrevonPlayer] HTTP media credentials fetch GAVE UP after retries: \(err). Will use cached value if it's still bound to this master, otherwise streams will 401.")
        }
    }

    /// Same normalization the Linux/Python side does — lowercase +
    /// strip trailing slash so cosmetic differences don't cause false
    /// cache invalidation across boots.
    private static func normalizeMasterURL(_ url: String) -> String {
        var s = url.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        while s.hasSuffix("/") { s.removeLast() }
        return s
    }

    /// Pick the lowest-numbered non-hidden station to tune into.
    /// Guide (channel 1) wins when present — it's the right
    /// landing screen post-wizard since it shows the user what's
    /// on every channel. Falls back to the lowest non-hidden
    /// channel of any type if no Guide exists. Falls through
    /// silently if no stations have synced yet.
    func autoTuneFirstContentChannel() async {
        do {
            let stations = try StationsCatalog.all()
            let candidates = stations
                .filter { !$0.isHidden }
                .sorted { $0.channelNumber < $1.channelNumber }
            // Prefer Guide if it's in the list; otherwise lowest non-hidden.
            let target = candidates.first { $0.networkType == .guide }
                ?? candidates.first
            guard let pick = target else {
                NSLog("[KrevonPlayer] auto-tune: no channels in catalog yet — leaving idle")
                return
            }
            NSLog("%@", "[KrevonPlayer] auto-tune to channel \(pick.channelNumber) (\(pick.networkName), type=\(pick.networkType.rawValue))")
            _ = try await PlaybackController.shared.tuneAndPlay(channel: pick.channelNumber)
        } catch {
            NSLog("%@", "[KrevonPlayer] auto-tune failed: \(error)")
        }
    }

    /// ⌘, opens the Settings sheet from anywhere. Necessary because
    /// kiosk mode hides the menu bar — without this monitor there'd
    /// be no way to reach Settings without ESC-quitting (DEBUG only)
    /// or editing settings.json by hand. Returns nil from the handler
    /// to swallow the event so it doesn't beep.
    private func installSettingsShortcutMonitor() {
        settingsShortcutMonitor = NSEvent.addLocalMonitorForEvents(matching: .keyDown) { event in
            // keyCode 43 = comma. Modifier check excludes shift+, etc.
            if event.modifierFlags.contains(.command),
               !event.modifierFlags.contains(.shift),
               !event.modifierFlags.contains(.option),
               event.keyCode == 43 {
                NotificationCenter.default.post(name: .openSettingsRequested, object: nil)
                return nil
            }
            return event
        }
    }

    /// Arrow-key / OK / Esc handler for the on-TV Settings overlay.
    ///
    /// The Sofabaton U2 d-pad sends raw arrow keystrokes, OK sends
    /// keypad-enter, and these normally "pass through" to whatever's
    /// focused (the web Guide/PPV pages handle them in JS). The
    /// Settings overlay is native SwiftUI, not a web page, so we
    /// intercept here at the AppDelegate level.
    ///
    /// Critical: when the overlay is visible we must CONSUME these
    /// events (return nil) so a d-pad press doesn't also leak to mpv
    /// or the web channel rendering behind the dimmed overlay. When
    /// the overlay is hidden we return the event untouched so all
    /// existing behavior (channel nav, web-page focus) is preserved.
    ///
    /// keyCodes: 126=↑ 125=↓ 123=← 124=→ 36=return 76=keypad-enter
    /// 53=esc. We deliberately do NOT bind page_up/page_down here —
    /// channel up/down stays live even with the overlay open (the
    /// overlay is non-modal; the show keeps playing behind it and a
    /// channel change naturally closes it via the tune path later).
    private func installSettingsNavMonitor() {
        settingsNavMonitor = NSEvent.addLocalMonitorForEvents(matching: .keyDown) { event in
            // The "your server has an update" card (Guide / Settings)
            // owns the remote while it is up: OK or Back dismisses it,
            // and no other key reaches what is under it (2026-11-30).
            let noticeUp = MainActor.assumeIsolated { ServerUpdateNotice.shared.visible }
            if noticeUp {
                if [36, 76, 53].contains(event.keyCode) {
                    Task { @MainActor in ServerUpdateNotice.shared.dismiss() }
                }
                return nil
            }
            // No settings overlay up: the only thing we intercept is
            // Back/Esc to dismiss the severe-weather banner (when one
            // is showing). Everything else passes through untouched.
            guard PlayerState.shared.settingsOverlayVisible else {
                // Proactive "Update available" popup owns the d-pad
                // while it's up (Settings not open). ← → toggle the
                // Install/Cancel highlight, OK activates the focused
                // one, Back/Esc cancels. Consume so presses don't
                // leak to mpv / the web channel behind it.
                // NSEvent local monitors are delivered on the main
                // thread, so reading the @MainActor UpdateController
                // here is safe — assumeIsolated makes that explicit
                // (and warning-free) instead of an isolation breach.
                let popupUp = MainActor.assumeIsolated {
                    UpdateController.shared.popupVisible
                }
                if popupUp {
                    switch event.keyCode {
                    case 123, 124: // ← / → — toggle Install ↔ Cancel
                        Task { @MainActor in UpdateController.shared.togglePopupFocus() }
                        return nil
                    case 36, 76:   // OK — activate focused button
                        Task { @MainActor in UpdateController.shared.activatePopup() }
                        return nil
                    case 53:       // Back/Esc — cancel (not now)
                        Task { @MainActor in UpdateController.shared.cancelPopup() }
                        return nil
                    default:
                        return nil // swallow stray presses while popup up
                    }
                }
                if event.keyCode == 53,
                   PlayerState.shared.weatherAlert != nil {
                    Task { @MainActor in PlayerState.shared.dismissWeatherAlert() }
                    return nil
                }
                // Adult PIN prompt owns input while it's up. Without
                // this the only cancel path was PinOverlayView's
                // SwiftUI .onKeyPress(.escape), which this global
                // monitor / the section-focus engine can preempt —
                // so remote Back never reliably dismissed it (the
                // 2026-05-18 "can't back-button it away" report).
                // Route Back→cancel, digits→buffer, delete→backspace
                // through the authoritative AdultPinGate path (same
                // one the web / iOS remote uses) and swallow the
                // rest so nothing leaks to mpv / the channel behind.
                let pinUp = MainActor.assumeIsolated {
                    AdultPinGate.shared.pinPromptActive
                }
                if pinUp {
                    switch event.keyCode {
                    case 53: // Back / Esc — cancel + safe fallback
                        Task { @MainActor in AdultPinGate.shared.cancelPrompt() }
                        return nil
                    case 51, 117: // delete / forward-delete — backspace
                        Task { @MainActor in AdultPinGate.shared.popPinDigit() }
                        return nil
                    default:
                        if let s = event.charactersIgnoringModifiers,
                           s.count == 1, let d = Int(s),
                           (0...9).contains(d) {
                            Task { @MainActor in
                                AdultPinGate.shared.appendPinDigit(d)
                            }
                        }
                        return nil // swallow all other keys while up
                    }
                }
                return event
            }

            // Keyboard modal takes precedence over the section focus
            // engine. While it's up, the d-pad drives the key cursor;
            // OK presses the focused key; Esc cancels. The keyboard
            // view publishes the focused key's semantic action via
            // PlayerState.keyboardPendingKey so this monitor stays
            // grid-agnostic.
            if PlayerState.shared.keyboardVisible {
                switch event.keyCode {
                case 126: // up
                    Task { @MainActor in PlayerState.shared.moveKeyboardCursor(dRow: -1, dCol: 0) }
                    return nil
                case 125: // down
                    Task { @MainActor in PlayerState.shared.moveKeyboardCursor(dRow: 1, dCol: 0) }
                    return nil
                case 123: // left
                    Task { @MainActor in PlayerState.shared.moveKeyboardCursor(dRow: 0, dCol: -1) }
                    return nil
                case 124: // right
                    Task { @MainActor in PlayerState.shared.moveKeyboardCursor(dRow: 0, dCol: 1) }
                    return nil
                case 36, 76: // OK — press the focused key; Done after real typing
                    Task { @MainActor in
                        if PlayerState.shared.keyboardTypedOnKeyboard {
                            PlayerState.shared.applyKeyboardKey(.done)
                        } else {
                            PlayerState.shared.pressFocusedKeyboardKey()
                        }
                    }
                    return nil
                case 53: // Esc cancels the edit (no commit)
                    Task { @MainActor in PlayerState.shared.applyKeyboardKey(.cancel) }
                    return nil
                case 51: // delete — a real keyboard's backspace
                    Task { @MainActor in
                        PlayerState.shared.keyboardTypedOnKeyboard = true
                        PlayerState.shared.applyKeyboardKey(.backspace)
                    }
                    return nil
                default:
                    // A real keyboard types straight into the box, as
                    // well as the on-screen keys (2026-12-03: the box
                    // ignored input from a physical keyboard).
                    // Shift is the keyboard's own; ⌘ / ⌃ / ⌥ chords and
                    // function keys are not text.
                    if event.modifierFlags.intersection([.command, .control, .option]).isEmpty,
                       let s = event.characters, !s.isEmpty,
                       s.unicodeScalars.allSatisfy({ $0.value >= 0x20 && $0.value != 0x7F
                                                       && !(0xF700...0xF8FF).contains($0.value) }) {
                        Task { @MainActor in
                            PlayerState.shared.keyboardTypedOnKeyboard = true
                            PlayerState.shared.applyKeyboardKey(s == " " ? .space : .char(s))
                        }
                    }
                    return nil   // everything else is still swallowed while typing
                }
            }

            switch event.keyCode {
            case 126: // up arrow — move focus within the active zone
                Task { @MainActor in PlayerState.shared.moveSettingsFocus(-1) }
                return nil
            case 125: // down arrow
                Task { @MainActor in PlayerState.shared.moveSettingsFocus(1) }
                return nil
            case 123: // left arrow — content → rail (no-op on rail)
                Task { @MainActor in PlayerState.shared.exitSettingsContent() }
                return nil
            case 124: // right arrow — rail → content
                Task { @MainActor in PlayerState.shared.enterSettingsContent() }
                return nil
            case 36, 76: // return / keypad enter = OK (zone-aware)
                Task { @MainActor in PlayerState.shared.activateSettingsSelection() }
                return nil
            case 53: // escape closes (mirrors a second Menu press)
                Task { @MainActor in PlayerState.shared.dismissSettingsOverlay() }
                return nil
            default:
                // Any other key while the overlay is up: swallow it so
                // stray remote presses (digits, colored buttons) don't
                // tune channels or type into hidden controls behind
                // the panel. Volume is swallowed with the rest; Menu
                // closes the panel through RemoteKeyHandler.
                return nil
            }
        }
    }

    /// Poll for the SwiftUI-created window with backoff so cold-boot
    /// auto-launch (login item firing while macOS is still settling)
    /// doesn't lose the kiosk window styling. Max ~5s budget — if
    /// SwiftUI hasn't produced a window by then something else is
    /// catastrophically wrong.
    private func waitForWindowThenStyle(attempt: Int) {
        if let window = NSApp.windows.first {
            KioskMode.makeKioskWindow(window)
            NSLog("%@", "[KrevonPlayer] applied kiosk styling on attempt \(attempt + 1)")
            return
        }
        if attempt >= 50 {  // 50 × 100ms = 5s
            NSLog("[KrevonPlayer] WARNING: no window appeared after 5s — kiosk styling never applied. App may be running invisibly.")
            return
        }
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.1) { [weak self] in
            self?.waitForWindowThenStyle(attempt: attempt + 1)
        }
    }

    /// Load the DejaVu Sans .ttf files we ship inside the app bundle
    /// and register them with the system font manager so SwiftUI's
    /// Font.custom("DejaVu Sans Bold", ...) resolves. Called once at
    /// app launch. Failures are logged but non-fatal — the banner
    /// falls back to system font if registration fails.
    private func registerBundledFonts() {
        let names = ["DejaVuSans", "DejaVuSans-Bold"]
        for name in names {
            guard let url = Bundle.main.url(forResource: name, withExtension: "ttf") else {
                NSLog("%@", "[KrevonPlayer] WARNING: bundled font \(name).ttf not found — banner will use fallback font")
                continue
            }
            var err: Unmanaged<CFError>?
            let ok = CTFontManagerRegisterFontsForURL(url as CFURL, .process, &err)
            if !ok {
                // kCTFontManagerErrorAlreadyRegistered is harmless —
                // a previous launch in the same process already
                // registered. Any other error is worth surfacing.
                if let e = err?.takeRetainedValue() {
                    let code = CFErrorGetCode(e)
                    if code != CTFontManagerError.alreadyRegistered.rawValue {
                        NSLog("%@", "[KrevonPlayer] font \(name) registration failed: \(e)")
                    }
                }
            } else {
                NSLog("%@", "[KrevonPlayer] registered bundled font \(name).ttf")
            }
        }
    }

    /// In DEBUG builds, pressing ESC quits cleanly. Without this we get
    /// locked into a black screen with no menu bar and no Cmd-Tab — exactly
    /// the situation hit with Phase A on 2026-04-17.
    /// Release builds intentionally have no escape — the player is the
    /// living-room TV and you control it via the network API.
    private func installEscapeHatchIfDebug() {
        #if DEBUG
        escapeMonitor = NSEvent.addLocalMonitorForEvents(matching: .keyDown) { event in
            if event.keyCode == 53 { // ESC
                NSLog("[KioskMode] DEBUG escape hatch — quitting")
                NSApp.terminate(nil)
                return nil
            }
            return event
        }
        NSLog("[KioskMode] DEBUG build — press ESC to quit")
        #endif
    }
}
