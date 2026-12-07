//
//  RemoteKeyHandler.swift
//  KrevonPlayer
//
//  The remote's keystrokes, handled in the app.
//
//  Sofabaton remotes (U2/U3) and the like pair as Bluetooth keyboards
//  and are programmed to send plain keystrokes: digits = channel
//  buffer, h = guide, u / v / n = volume up / down / mute, p = play or
//  pause, … (the whole list is in the server's docs/install-player.md).
//  A local NSEvent monitor maps those keystrokes straight onto the
//  same internals the HTTP routes call (PlaybackController /
//  ChannelInputBuffer / SystemVolume / PlayerState). Nothing else is
//  needed on the Mac: no helper app, no event tap, no Input Monitoring
//  grant.
//
//  The volume, play and stop buttons must be programmed to send the
//  LETTERS above. A remote's "media" volume and play keys never reach
//  an app as key events — macOS takes them for itself.
//
//  Hold-to-repeat: macOS synthesizes auto-repeat for held keys on
//  ANY keyboard (isARepeat). Repeats are accepted only for volume and
//  channel, and channel tunes are throttled to a sane cadence.
//
//  Stand-down guards — the handler passes events through untouched
//  when someone else owns the keyboard:
//    * Settings overlay visible (typing the master URL, etc.)
//    * Update popup visible (owns the d-pad)
//    * Adult-PIN overlay active (captures digits itself)
//    * A native text field is first responder
//    * A text box on a web channel's page has focus
//    * Any of ⌘⌥⌃⇧ held (real-keyboard chords / typed capitals)
//
//  Always on, like the Linux player (2026-11-29: remote and keyboard
//  input are expected to work at all times). A remote
//  cannot be told from a real keyboard, and both drive the player the
//  same way; the two text-entry guards above keep typing working.
//

import AppKit

enum RemoteKeyHandler {

    private static var monitor: Any?

    /// Repeat throttles (seconds). Volume steps ~6-7 times a second
    /// while held; channel tunes are heavyweight so they repeat
    /// slowly, every 800ms.
    private static let volumeRepeatInterval: TimeInterval = 0.15
    private static let channelRepeatInterval: TimeInterval = 0.8
    private static var lastVolumeFire: TimeInterval = 0
    private static var lastChannelFire: TimeInterval = 0

    /// macOS virtual key codes (layout-independent keys).
    private enum Key {
        static let pageUp: UInt16 = 116
        static let pageDown: UInt16 = 121
        static let escape: UInt16 = 53
        static let returnKey: UInt16 = 36
        static let keypadEnter: UInt16 = 76   // the U2/U3 OK button
    }

    static func install() {
        guard monitor == nil else { return }
        monitor = NSEvent.addLocalMonitorForEvents(matching: .keyDown) { event in
            handle(event)
        }
        NSLog("[RemoteKeys] native remote keystroke handler installed")
    }

    static func uninstall() {
        if let m = monitor {
            NSEvent.removeMonitor(m)
            monitor = nil
            NSLog("[RemoteKeys] native remote keystroke handler removed")
        }
    }

    // MARK: - Event routing

    /// Returns nil to consume the event (handled — also prevents the
    /// NSBeep for unhandled keys), or the event to pass it through.
    private static func handle(_ event: NSEvent) -> NSEvent? {
        // Typing: a text box has focus (a native field in the Settings
        // window, or an input on a web channel's page), so the letters
        // are text, not remote keys. Not while the on-TV Settings
        // overlay is up: 'c' below must still close it.
        if !PlayerState.shared.settingsOverlayVisible {
            if let responder = event.window?.firstResponder,
               responder is NSText || responder is NSTextView {
                return event
            }
            let webTyping = MainActor.assumeIsolated {
                PlayerState.shared.currentWebURL != nil
                    && WebChannelController.shared.textEntryFocused
            }
            if webTyping { return event }
        }

        // Modifier chords belong to the real keyboard (⌘, opens
        // Settings via its own monitor; shift means typed capitals).
        if !event.modifierFlags.intersection([.command, .option, .control, .shift]).isEmpty {
            return event
        }

        // 'c' = on-TV Settings toggle — handled BEFORE the stand-down
        // guards deliberately: it must CLOSE the overlay too, and the
        // overlay-visible guard below would otherwise eat it. Mirrors
        // the /player/settings/toggle route.
        // Not while the on-screen keyboard is up: then a "c" from a real
        // keyboard is the letter (2026-12-03).
        if event.charactersIgnoringModifiers == "c" && !PlayerState.shared.keyboardVisible {
            if event.isARepeat { return nil }
            Task { @MainActor in PlayerState.shared.toggleSettingsOverlay() }
            return nil
        }

        // Stand-down guards: someone else owns the keys right now.
        // Local monitors are delivered on the main thread, so reading
        // these @MainActor/@Observable singletons here is safe — same
        // pattern as AppDelegate's settings-nav monitor.
        if PlayerState.shared.settingsOverlayVisible { return event }
        // The server-update card: AppDelegate's monitor dismisses it on
        // OK/Back and swallows the rest.
        let noticeUp = MainActor.assumeIsolated { ServerUpdateNotice.shared.visible }
        if noticeUp { return event }
        let popupUp = MainActor.assumeIsolated { UpdateController.shared.popupVisible }
        if popupUp { return event }
        let pinUp = MainActor.assumeIsolated { AdultPinGate.shared.pinPromptActive }
        if pinUp { return event }
        let studioPinUp = MainActor.assumeIsolated { StudioPinGate.shared.pinPromptActive }
        if studioPinUp {
            // Feed the Studio PIN prompt DIRECTLY — never rely on
            // SwiftUI focus reaching the overlay. The 1.0.84 standdown
            // (pass-through like the adult gate) left digits beeping
            // into a focus void on boot-resume and trapped the viewer on
            // the locked channel (2026-09-25). Digits, backspace and
            // Esc are handled here; channel up/down CANCELS the prompt
            // and changes channel — a locked door never traps the
            // viewer. Everything else is consumed.
            if event.isARepeat { return nil }
            if let ch = event.charactersIgnoringModifiers, ch.count == 1,
               let d = Int(ch), (0...9).contains(d) {
                MainActor.assumeIsolated { _ = StudioPinGate.shared.appendPinDigit(d) }
                return nil
            }
            switch event.keyCode {
            case 51, 117:   // delete / forward-delete
                MainActor.assumeIsolated { StudioPinGate.shared.popPinDigit() }
                return nil
            case Key.escape:
                MainActor.assumeIsolated { StudioPinGate.shared.cancelPrompt() }
                return nil
            case Key.pageUp, Key.pageDown:
                let up = event.keyCode == Key.pageUp
                MainActor.assumeIsolated { StudioPinGate.shared.cancelPrompt() }
                if throttle(&lastChannelFire, channelRepeatInterval) {
                    Task {
                        _ = try? await (up ? PlaybackController.shared.tuneNext()
                                           : PlaybackController.shared.tunePrevious())
                    }
                }
                return nil
            default:
                return nil
            }
        }
        // Native text input focused (settings fields use their own
        // overlay guard, but belt-and-braces for any NSText editing).
        if let responder = event.window?.firstResponder,
           responder is NSText || responder is NSTextView {
            return event
        }

        // Channel up/down — page keys; repeat-throttled.
        switch event.keyCode {
        case Key.pageUp:
            if throttle(&lastChannelFire, channelRepeatInterval) {
                Task { _ = try? await PlaybackController.shared.tuneNext() }
            }
            return nil
        case Key.pageDown:
            if throttle(&lastChannelFire, channelRepeatInterval) {
                Task { _ = try? await PlaybackController.shared.tunePrevious() }
            }
            return nil
        case Key.escape:
            if event.isARepeat { return nil }
            // Back. While a web channel's WKWebView is up (browsing), let
            // the page handle Esc (hub↔detail back-nav) — pass through.
            // During native single-file playback (PPV/TV-show) the webview
            // is hidden, so Back EXITS the video to its channel (more
            // intuitive than the dedicated Stop button).
            let browsing = MainActor.assumeIsolated { PlayerState.shared.currentWebURL != nil }
            if browsing { return event }
            Task { await playbackBack() }
            return nil
        case Key.returnKey, Key.keypadEnter:
            // OK. During the "Up Next" countdown card, OK plays the next
            // episode now (skips the wait). Otherwise pass through so the
            // web hub's OK (episode select) keeps working.
            // BOTH codes: the remote's OK sends keypad-enter (76) per the
            // U2 contract — matching only Return (36) meant a remote OK
            // fell through every case to the hidden-webview window and
            // just beeped (2026-07-12). A real keyboard's Return
            // (dev testing) is 36 — which is how the miss survived.
            if event.isARepeat { return nil }
            // OK while the Skip Intro pill is up → jump past the
            // detected intro. Checked before the Up Next gate (they
            // can't overlap: the pill lives at the episode's head,
            // the card at its tail).
            let skipIntroUp = MainActor.assumeIsolated { PlayerState.shared.skipIntroVisible }
            if skipIntroUp {
                Task { await PlaybackController.shared.skipIntroNow() }
                return nil
            }
            let upNextUp = MainActor.assumeIsolated { PlayerState.shared.upNext != nil }
            if upNextUp {
                Task { await PlaybackController.shared.playUpNextNow() }
                return nil
            }
            return event
        default:
            break
        }

        guard let chars = event.charactersIgnoringModifiers, chars.count == 1,
              let ch = chars.first else {
            return event
        }

        // Digits → channel-entry buffer (auto-flushes after 1.5s).
        if let digit = ch.wholeNumberValue, (0...9).contains(digit), ch.isASCII {
            if event.isARepeat { return nil }   // one-shot
            Task { _ = await ChannelInputBuffer.shared.appendDigit(digit) }
            return nil
        }

        switch ch {
        // ---- volume (repeat allowed, throttled) ----
        case "u":   // Vol+ (letter — keyboard-page volume keys never
                    // reach NSEvent; macOS routes them to the system
                    // HUD, same family of leak as the U2's Vol− bug)
            if throttle(&lastVolumeFire, volumeRepeatInterval) {
                SystemVolume.setMute(false)
                let vol = SystemVolume.adjust(by: 5)
                Task { @MainActor in PlayerState.shared.showVolumeOverlay(level: vol, muted: false) }
            }
            return nil
        case "v":   // Vol− (the original consumer-leak refugee)
            if throttle(&lastVolumeFire, volumeRepeatInterval) {
                SystemVolume.setMute(false)
                let vol = SystemVolume.adjust(by: -5)
                Task { @MainActor in PlayerState.shared.showVolumeOverlay(level: vol, muted: false) }
            }
            return nil
        case "n":   // Mute toggle
            if event.isARepeat { return nil }
            let muted = SystemVolume.toggleMute()
            let vol = SystemVolume.current()
            Task { @MainActor in PlayerState.shared.showVolumeOverlay(level: vol, muted: muted) }
            return nil

        // ---- channels ----
        case "z":   // commit digit buffer ("E" on the remote)
            if event.isARepeat { return nil }
            Task { _ = await ChannelInputBuffer.shared.commit() }
            return nil
        case "x":   // previous channel ("−" dash)
            if event.isARepeat { return nil }
            Task { _ = try? await PlaybackController.shared.recallPreviousTune() }
            return nil
        case "h":   // guide / home
            if event.isARepeat { return nil }
            Task { await tuneGuide() }
            return nil
        // Color buttons — fixed reserved channels (the evolved U2
        // contract: Red=Weather ch2, Green=PPV ch3, Yellow=Games ch4,
        // Blue=TV Shows ch5; matches the remotes/ svg in the server
        // repository).
        case "q":
            if event.isARepeat { return nil }
            Task { await tuneFixed(channel: 2) }
            return nil
        case "g":
            if event.isARepeat { return nil }
            Task { await tuneFixed(channel: 3) }
            return nil
        case "y":
            if event.isARepeat { return nil }
            Task { await tuneFixed(channel: 4) }
            return nil
        case "b":
            if event.isARepeat { return nil }
            Task { await tuneFixed(channel: 5) }
            return nil
        case "r":   // Record button = closed-captions toggle
            if event.isARepeat { return nil }
            Task { @MainActor in
                _ = VideoPlayer.shared.toggleSubtitles()
                let s = VideoPlayer.shared.subtitleStatus()
                PlayerState.shared.showSubtitlesToast(on: s.isOn, trackLabel: s.trackLabel, none: s.availableTracks == 0)
            }
            return nil
        case "i":   // info banner
            if event.isARepeat { return nil }
            Task {
                // Native TV Shows episode first — it has no schedule, so
                // the station-based banner can't describe it. (Also
                // handles a nil currentStation during native playback.)
                if await PlaybackController.shared.fireTVShowInfoBannerIfActive() { return }
                let station = await MainActor.run { PlayerState.shared.currentStation }
                if let station { await PlaybackController.shared.fireInfoBanner(for: station) }
            }
            return nil

        // ---- playback (same PPV/TV-show/music gating as the routes) ----
        case "p":   // play/pause (on a web channel's page: the page's, PPV's search)
            if event.isARepeat { return nil }
            Task { await playbackToggle() }
            return nil
        case "j":   // seek −15 (canonical U2 contract)
            if event.isARepeat { return nil }
            Task { await playbackSeek(-15) }
            return nil
        case "k", "l":   // seek +15 (k = canonical; l kept as alias)
            if event.isARepeat { return nil }
            Task { await playbackSeek(15) }
            return nil
        case "o":   // stop
            if event.isARepeat { return nil }
            Task { await playbackStop() }
            return nil

        // ---- mapped spares: consume silently so they don't beep ----
        case "m":   // Menu — reserved
            return nil
        case "s":   // Input — reserved
            return nil

        default:
            return event
        }
    }

    /// True when enough time has elapsed since the last fire; updates
    /// the timestamp on success. Keeps OS auto-repeat (~15/sec) from
    /// machine-gunning heavyweight actions.
    private static func throttle(_ last: inout TimeInterval, _ interval: TimeInterval) -> Bool {
        let now = ProcessInfo.processInfo.systemUptime
        guard now - last >= interval else { return false }
        last = now
        return true
    }

    // MARK: - Actions (mirrors of the Server.swift route bodies —
    // including the same-channel idempotency guards that prevent the
    // WKWebView teardown black-flash on repeated fixed-channel jumps)

    private static func tuneGuide() async {
        guard let stations = try? StationsCatalog.all(),
              let guide = stations.first(where: { $0.networkType == .guide }) else { return }
        await tuneFixed(channel: guide.channelNumber)
    }

    private static func tuneFixed(channel: Int) async {
        let already = await MainActor.run { PlayerState.shared.effectiveChannel() }
        if already == channel { return }
        _ = try? await PlaybackController.shared.tuneAndPlay(channel: channel)
    }

    private static func playbackToggle() async {
        if await PlaybackController.shared.isMusicChannel() {
            _ = await MainActor.run { VideoPlayer.shared.togglePause() }
            return
        }
        let isPPV = await PlaybackController.shared.isPlayingPPV()
        let isTVShow = await PlaybackController.shared.isPlayingTVShow()
        guard isPPV || isTVShow else {
            // Nothing to pause: a web channel's page gets the key (PPV's
            // Play opens its search, 2026-12-06); scheduled TV stays inert.
            await pressPagePlay()
            return
        }
        await MainActor.run {
            _ = VideoPlayer.shared.togglePause()
            PlayerState.shared.showTransportOverlay()
        }
    }

    /// Play/Pause to the web channel page on screen, as a "p" (the U2's
    /// key for it): PPV opens its search. No page up, nothing happens.
    static func pressPagePlay() async {
        await MainActor.run {
            guard PlayerState.shared.currentWebURL != nil else { return }
            WebChannelController.shared.dispatchKey("p")
        }
    }

    private static func playbackSeek(_ seconds: Int) async {
        if await PlaybackController.shared.isMusicChannel() {
            await MainActor.run {
                if seconds >= 0 { VideoPlayer.shared.musicNext() }
                else { VideoPlayer.shared.musicPrev() }
            }
            return
        }
        let isPPV = await PlaybackController.shared.isPlayingPPV()
        let isTVShow = await PlaybackController.shared.isPlayingTVShow()
        guard isPPV || isTVShow else { return }   // scheduled TV can't seek
        await MainActor.run {
            let dt = PlayerState.shared.recordSeekAndCheckDoubleTap(baseSeconds: seconds)
            VideoPlayer.shared.seekRelative(seconds + dt.extraSeconds)
            // Mirror the /playback/seek route + playbackToggle: flash the
            // transport overlay so a remote seek shows the same OSD as
            // play/pause (omitted when this native handler first shipped).
            PlayerState.shared.showTransportOverlay()
        }
    }

    private static func playbackStop() async {
        if await PlaybackController.shared.isPlayingTVShow() {
            await tvShowExit()
            return
        }
        if await PlaybackController.shared.isPlayingPPV() {
            await PlaybackController.shared.finalizePPVIfActive()
            await MainActor.run { VideoPlayer.shared.stop() }
            _ = try? await PlaybackController.shared.tuneAndPlay(channel: PPV_CHANNEL)
            return
        }
        // Live TV: Stop does nothing, as on a real TV (2026-12-06:
        // "stop should never do anything on live tv"). It used to stop the
        // picture and leave the screen black until a channel change.
    }

    /// The U2's arrows, OK, Back and page keys pressed somewhere else —
    /// the phone remote's POST /player/web_key/{name} (the Linux player
    /// has the same route). Does what the same key does when the U2
    /// sends it: Back leaves a TV episode or PPV film; OK skips the
    /// intro or plays the next episode when one of those is offered;
    /// otherwise the key goes to the page on screen. Returns false for
    /// a name outside the U2's navigation keys.
    static let webKeyNames: Set<String> = [
        "ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight",
        "Enter", "Escape", "PageUp", "PageDown",
    ]

    static func pressWebKey(_ name: String) async -> Bool {
        guard webKeyNames.contains(name) else { return false }
        // The server-update card has the remote while it is up: OK or
        // Back dismisses it; nothing reaches the show or page under it.
        let noticeUp = await MainActor.run { ServerUpdateNotice.shared.visible }
        if noticeUp {
            if name == "Enter" || name == "Escape" {
                await MainActor.run { ServerUpdateNotice.shared.dismiss() }
            }
            return true
        }
        // The on-TV Settings (and its keyboard), the update popup and the
        // PIN prompt have the remote while they are up, as they do for
        // the U2's keys (AppDelegate's settings-nav monitor). The phone
        // remote's arrows went to the page underneath instead, so Settings
        // could be opened from it but not moved through (2026-12-03,
        // a Mac player).
        let overlayTook = await MainActor.run { () -> Bool in
            let ps = PlayerState.shared
            if ps.settingsOverlayVisible {
                if ps.keyboardVisible {
                    switch name {
                    case "ArrowUp": ps.moveKeyboardCursor(dRow: -1, dCol: 0)
                    case "ArrowDown": ps.moveKeyboardCursor(dRow: 1, dCol: 0)
                    case "ArrowLeft": ps.moveKeyboardCursor(dRow: 0, dCol: -1)
                    case "ArrowRight": ps.moveKeyboardCursor(dRow: 0, dCol: 1)
                    case "Enter": ps.pressFocusedKeyboardKey()
                    case "Escape": ps.applyKeyboardKey(.cancel)
                    default: break
                    }
                    return true
                }
                switch name {
                case "ArrowUp": ps.moveSettingsFocus(-1)
                case "ArrowDown": ps.moveSettingsFocus(1)
                case "ArrowLeft": ps.exitSettingsContent()
                case "ArrowRight": ps.enterSettingsContent()
                case "Enter": ps.activateSettingsSelection()
                case "Escape": ps.dismissSettingsOverlay()
                default: break
                }
                return true
            }
            if UpdateController.shared.popupVisible {
                switch name {
                case "ArrowLeft", "ArrowRight": UpdateController.shared.togglePopupFocus()
                case "Enter": UpdateController.shared.activatePopup()
                case "Escape": UpdateController.shared.cancelPopup()
                default: break
                }
                return true
            }
            if AdultPinGate.shared.pinPromptActive {
                if name == "Escape" { AdultPinGate.shared.cancelPrompt() }
                return true
            }
            return false
        }
        if overlayTook { return true }
        let browsing = await MainActor.run { PlayerState.shared.currentWebURL != nil }
        if name == "Escape" && !browsing {
            await playbackBack()
            return true
        }
        if name == "Enter" {
            if await MainActor.run(body: { PlayerState.shared.skipIntroVisible }) {
                await PlaybackController.shared.skipIntroNow()
                return true
            }
            if await MainActor.run(body: { PlayerState.shared.upNext != nil }) {
                await PlaybackController.shared.playUpNextNow()
                return true
            }
        }
        await MainActor.run { WebChannelController.shared.dispatchKey(name) }
        return true
    }

    /// Back button: exit native single-file playback to its channel.
    /// TV-show / PPV only; no-op (silent) on regular TV so it doesn't
    /// fight the schedule. Mirrors playbackStop's branches.
    private static func playbackBack() async {
        // Back during the "Up Next" countdown card cancels the autoplay
        // and returns to the hub (the card is up between EOF and the next
        // episode, when no TV episode is "active" yet).
        if await PlaybackController.shared.isUpNextActive() {
            await PlaybackController.shared.cancelUpNextCountdown(returnToHub: true)
            return
        }
        if await PlaybackController.shared.isPlayingTVShow() {
            await tvShowExit()
            return
        }
        if await PlaybackController.shared.isPlayingPPV() {
            await PlaybackController.shared.finalizePPVIfActive()
            await MainActor.run { VideoPlayer.shared.stop() }
            _ = try? await PlaybackController.shared.tuneAndPlay(channel: PPV_CHANNEL)
            return
        }
        // regular TV / nothing: Back is consumed but inert.
    }

    /// Record the resume spot + re-tune the TV episode's originating
    /// web channel. Reads the return channel BEFORE finalize clears it.
    private static func tvShowExit() async {
        let returnCh = await PlaybackController.shared.activeTVShowReturnChannel()
        let curCh = await MainActor.run { PlayerState.shared.currentChannel }
        let channel = returnCh ?? curCh ?? 0
        let uuid = await PlaybackController.shared.activeTVShowEntryUUID()
        await PlaybackController.shared.finalizeTVShowIfActive()
        await MainActor.run { VideoPlayer.shared.stop() }
        await PlaybackController.shared.returnToShowPage(channel: channel, episodeUUID: uuid)
    }
}
