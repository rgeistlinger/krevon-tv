//
//  PlayerState.swift
//  KrevonPlayer
//
//  Runtime state for what channel the player is currently tuned to.
//  Memory-only for now — restart loses the tune, just like a freshly
//  power-cycled TV. Will gain persistence (state.json at the root of
//  Application Support) once we have actual playback to resume into.
//
//  This is a `@Observable` so the eventual SwiftUI playback views can
//  bind to it and react to channel changes without polling. For
//  server-route consumption we just read .currentChannel synchronously.
//

import Foundation
import Observation

/// Shape of the persisted state.json on disk. Just the channel
/// number — everything else (Station details, web URL) gets
/// recomputed at restore time from the current catalog.
private struct PersistedPlayerState: Codable {
    var lastChannel: Int?
}

// Singleton player state. All mutation runs through @MainActor
// methods or via published-property setters; the few @Sendable
// closures that hold a weak self (Task scheduled refresh, timer
// callbacks) hop back to MainActor before touching state. Marked
// @unchecked Sendable so Swift 6 strict-concurrency stops flagging
// those captures.
@Observable
final class PlayerState: @unchecked Sendable {
    static let shared = PlayerState()

    /// Currently tuned channel number, or nil if nothing has been
    /// tuned to this session yet. Restored from state.json at init
    /// so the player resumes its last channel after a restart, just
    /// like a real TV that remembers what it was on.
    private(set) var currentChannel: Int?

    /// Channel-transition black overlay. True from the moment the
    /// user issues a tune until the new channel reports its first
    /// frame ready (mpv PLAYBACK_RESTART, WKWebView didFinish, or
    /// libretro first retro_run completion). Without this, the
    /// previous channel's last decoded frame stays visible while
    /// the new one is loading — looks frozen / amateur. Real TVs
    /// black-flash between channels; we match.
    ///
    /// Safety timeout (8s) auto-clears the flag so a permanently-
    /// broken channel doesn't trap the user looking at black
    /// forever — the user gets to see whatever the broken state
    /// actually is and can retune.
    private(set) var transitionBlackVisible: Bool = false
    private var transitionClearTask: Task<Void, Never>?

    @MainActor
    func beginChannelTransition() {
        transitionClearTask?.cancel()
        transitionBlackVisible = true
        // Safety net: never stay black forever. If no first-frame
        // signal fires within 8 seconds, surface whatever state the
        // channel is in (often the master-down overlay or a
        // live-stream loading state) instead of opaque black.
        transitionClearTask = Task { [weak self] in
            try? await Task.sleep(nanoseconds: 8_000_000_000)
            if Task.isCancelled { return }
            await MainActor.run { self?.transitionBlackVisible = false }
        }
    }

    @MainActor
    func endChannelTransition() {
        // Idempotent — multiple "first frame" signals can fire
        // (mpv loadfile + a burst of property-change events, etc).
        guard transitionBlackVisible else { return }
        transitionClearTask?.cancel()
        transitionClearTask = nil
        transitionBlackVisible = false
    }

    /// Full station record for the currently tuned channel. Set
    /// alongside currentChannel by tune(). ContentView observes this
    /// to pick between PlayerView (mpv) and WebChannelView (WKWebView).
    private(set) var currentStation: Station?

    /// For web stations, the URL to load in WKWebView (already
    /// localhost-port-rewritten by PlaybackController so it points at
    /// THIS player's port, not whatever the master config baked in).
    /// nil for non-web stations (or web stations with no URL).
    private(set) var currentWebURL: URL?

    /// Wall-clock timestamp of the last successful tune. Used by
    /// /player/status's `timestamp` field so clients can tell when
    /// the channel last changed.
    private(set) var lastTunedAt: Date = Date()

    /// Transient volume overlay state. Non-nil while the bottom-of-
    /// screen volume bar should be visible; auto-cleared by a Task
    /// after ~1.2s of no further volume changes. Set via
    /// `showVolumeOverlay(level:muted:)`.
    struct VolumeOverlay {
        var level: Int      // 0–100
        var muted: Bool
    }
    private(set) var volumeOverlay: VolumeOverlay?
    private var volumeOverlayClearTask: Task<Void, Never>?

    /// Transient transport overlay state. Drawn during PPV playback
    /// when the user toggles play/pause or seeks, similar to the
    /// Apple TV scrubber. Non-nil while the overlay is visible;
    /// auto-cleared after 3s of no further interaction. A 4Hz timer
    /// re-reads time-pos from mpv while visible so the bar fills
    /// smoothly without polling when nothing is on screen.
    struct TransportOverlay: Equatable {
        var paused: Bool
        var positionSeconds: Double
        var durationSeconds: Double
    }
    /// Brief "+15s" / "-15s" chip flashed on each seek action.
    /// Lives ~0.6s on top of the main transport panel.
    struct SeekHint: Equatable {
        var seconds: Int        // signed: -15 = rewind, +15 = forward
        var id: UUID            // changes per fire so the view re-animates
    }
    private(set) var transportOverlay: TransportOverlay?
    /// True between showTransportOverlay and hideTransportOverlay —
    /// gates the 0.25s refresh so a straggler queued tick can't
    /// resurrect a just-hidden overlay (see refreshTransportSnapshot).
    private var transportActive = false
    /// Bumped on every show; the auto-hide task only acts if its
    /// captured generation is still current (zombie-hide guard).
    private var transportShowGen = 0
    private(set) var transportSeekHint: SeekHint?
    private var transportClearTask: Task<Void, Never>?
    private var transportRefreshTimer: Timer?
    private var seekHintClearTask: Task<Void, Never>?

    /// Double-tap-seek detection state. Two same-direction seeks
    /// within `doubleTapWindow` are upgraded to a 30s jump (vs the
    /// base 15s single-tap); the chip flashed in the transport
    /// overlay shows the upgraded total. After a double-tap fires,
    /// state resets so a third rapid press starts a fresh single
    /// again — keeps the model dead-simple.
    private var lastSeekAt: Date?
    private var lastSeekDirection: Int = 0
    // 0.8s window — generous enough for physical TV-remote button
    // taps (the Bluetooth event and its handling add ~150-250ms each
    // side, so finger-paced double-taps land 700-1100ms apart). Web-remote mouse clicks easily fit; physical button
    // taps need this slack. Bumped from 0.5s 2026-05-01 after the
    // U2 double-tap diag showed taps arriving 1.1s apart.
    private static let doubleTapWindow: TimeInterval = 0.8
    private static let doubleTapTotalSeconds: Int = 30

    /// Live channel-entry digit feedback shown top-right while the
    /// user types digits on the TV remote. Auto-clears 2.0s after
    /// last digit (matches the digit-buffer flush timeout); also
    /// cleared synchronously on commit so it disappears the moment
    /// the channel actually changes (avoids colliding with the
    /// ChannelFlashBanner that takes over the same corner).
    private(set) var channelDigitsBuffer: String = ""
    private(set) var channelDigitsVisible: Bool = false
    private var channelDigitsClearTask: Task<Void, Never>?

    /// Brief "CC ON" / "CC OFF" toast shown after every
    /// /player/subtitles/toggle so the user gets visual feedback
    /// even when the toggle came from a TV-remote button (no
    /// system HUD available). Auto-clears ~1.2s.
    struct SubtitlesToast: Equatable {
        var on: Bool
        var trackLabel: String?
        var id: UUID
        /// The file has no subtitles at all ("NO SUBTITLES", not "CC OFF").
        var none = false
    }
    private(set) var subtitlesToast: SubtitlesToast?
    private var subtitlesToastClearTask: Task<Void, Never>?

    /// Cable-TV-style "now showing" banner that fires across the top
    /// of the screen on every tune-in (and on the U2 Info button).
    /// Image on the left = the station's channel_logo; text on the
    /// right = live show data when available (standard stations) or
    /// the station's fallback info_banner_title / info_banner_
    /// subtitle (other types). Auto-clears after 4s.
    /// Shared with the Apple TV app (InfoBannerModel.swift).
    typealias InfoBanner = InfoBannerModel
    /// The player's screen is away (the app in the background; the
    /// iPhone's Remote tab): nothing should start playing by itself; coming
    /// back tunes the channel again.
    var screenAway = false

    private(set) var infoBanner: InfoBanner?
    private var infoBannerClearTask: Task<Void, Never>?
    private static let infoBannerVisibleSeconds: TimeInterval = 4.0

    // ----- "Up Next" autoplay countdown card ------------------------
    // Shown when a TV Shows episode ends, just before the next one
    // auto-plays (Netflix-style: a notice + a chance to cancel). The
    // countdown itself is driven by PlaybackController's timer task,
    // which decrements secondsRemaining each second via setUpNextSeconds;
    // ContentView renders UpNextOverlayView while this is non-nil. Mac
    // counterpart of the Linux QML upNextCard.
    struct UpNext: Equatable {
        var showTitle: String
        var seasonNumber: Int
        var episodeNumber: Int
        var episodeTitle: String
        var stillURL: URL?
        var secondsRemaining: Int
        var totalSeconds: Int
        var id: UUID            // changes per fire so the fade replays
    }
    private(set) var upNext: UpNext?

    // ----- Squeezed end credits (live channels, 2026-10-06) ----------
    // PlaybackController shrinks the picture into the upper-left when a
    // programme's credits roll on a squeeze_credits station and sets
    // this; ContentView fills the L around the picture with Up Next +
    // the channel. Separate from upNext so OK keeps its live meaning.
    /// Shared with the Apple TV app (SqueezeModel.swift).
    typealias Squeeze = SqueezeModel
    private(set) var squeeze: Squeeze?

    // ----- "Coming up next" over a Station ID (2026-12-04) -----------
    /// Shared with the Apple TV app (ComingUpCornerView.swift).
    typealias ComingUp = ComingUpModel
    private(set) var comingUp: ComingUp?

    @MainActor
    func setComingUp(_ c: ComingUp?) {
        if comingUp != c { comingUp = c }
    }

    @MainActor
    func setSqueeze(_ s: Squeeze?) {
        if squeeze != s { squeeze = s }
    }

    // ----- "Skip Intro" pill (media segments Phase 1b) ---------------
    // True while playback sits inside the episode's detected intro
    // window; PlaybackController's segments ticker drives it and OK
    // (RemoteKeyHandler) seeks past the intro. Mac counterpart of the
    // Linux QML skipIntroPill.
    /// Why the player's own web server couldn't start (its port taken),
    /// shown on screen: without that server the web channels, the phone
    /// remote and pairing can't work.
    var startupProblem: String?

    private(set) var skipIntroVisible = false
    private(set) var skipIntroKind = "intro"   // "intro" | "recap"

    // ----- Cross-channel severe-weather interrupt banner ------------
    // Mac counterpart of the Linux QML wxAlertBanner. WeatherAlertMonitor
    // polls master's /weather/active-alerts (Severe/Extreme only) and
    // calls setWeatherAlert. Banner shows over ANY channel until the
    // alert clears (monitor passes nil) or the user dismisses it with
    // the remote Back; a new/escalated alert (different id) re-shows.
    struct WeatherAlert: Equatable {
        var id: String        // stable master-side hash
        var event: String
        var headline: String
        var severity: String  // "Severe" | "Extreme"
    }
    private(set) var weatherAlert: WeatherAlert?
    private var dismissedWeatherAlertId: String = ""
    // Auto-dismiss tracking — parity with the Linux server's
    // _WX_AUTO_DISMISS_SECS. The banner informs the viewer then
    // clears itself after 20s so a TV with no remote (or the iOS
    // remote, which can't dismiss it) never gets stuck. A new /
    // escalated alert id starts a fresh 20s window (2026-05-18:
    // a 20-second timeout, on all players).
    private var weatherAlertShownId: String = ""
    private var weatherAlertAutoDismissTask: Task<Void, Never>?
    private let weatherAlertAutoDismissSeconds: UInt64 = 20

    // ----- MTV-style music-video info strap -------------------------
    // Mac counterpart of the Linux QML mvStrap overlay. MusicVideoStrap-
    // Monitor polls master's /system/now-showing/strap for the current
    // channel (broadcast clock) and pushes the absolute PNG URL here when
    // the channel is in the first/last seconds of a classified music
    // video; ContentView composites it over the video. nil = hide.
    struct MvStrap: Equatable {
        var url: URL
    }
    private(set) var mvStrap: MvStrap?

    /// Called by MusicVideoStrapMonitor each poll. `nil` = no strap now.
    @MainActor
    func setMvStrap(_ s: MvStrap?) {
        if mvStrap != s { mvStrap = s }
    }

    /// Called by WeatherAlertMonitor each poll. `nil` = no active
    /// Severe/Extreme alert. Honors the per-id dismiss and the 20s
    /// auto-timeout.
    @MainActor
    func setWeatherAlert(_ a: WeatherAlert?) {
        guard let a else {
            weatherAlert = nil
            weatherAlertShownId = ""
            weatherAlertAutoDismissTask?.cancel()
            weatherAlertAutoDismissTask = nil
            return
        }
        if a.id == dismissedWeatherAlertId { weatherAlert = nil; return }
        if weatherAlert != a { weatherAlert = a }
        // Start the 20s on-screen window once per new alert id (the
        // monitor calls this every poll with the same alert; only a
        // genuinely new id restarts the timer).
        if a.id != weatherAlertShownId {
            weatherAlertShownId = a.id
            weatherAlertAutoDismissTask?.cancel()
            let targetId = a.id
            let delayNs = weatherAlertAutoDismissSeconds * 1_000_000_000
            weatherAlertAutoDismissTask = Task { [weak self] in
                try? await Task.sleep(nanoseconds: delayNs)
                if Task.isCancelled { return }
                await MainActor.run {
                    guard let self else { return }
                    if self.weatherAlert?.id == targetId {
                        self.dismissWeatherAlert()
                    }
                }
            }
        }
    }

    @MainActor
    func dismissWeatherAlert() {
        weatherAlertAutoDismissTask?.cancel()
        weatherAlertAutoDismissTask = nil
        if let a = weatherAlert {
            dismissedWeatherAlertId = a.id
            weatherAlert = nil
        }
    }

    // ----- On-TV Settings overlay -----------------------------------
    //
    // Driven by the Sofabaton Menu (M) button. POST /player/settings/toggle
    // flips this; ContentView observes and renders SettingsOverlay as a
    // right-side glass card sliding in. Show keeps playing dimmed
    // behind it (no pause, no audio mute) so the user doesn't lose
    // their place while configuring.
    //
    // M1 shipped the shell + Menu trigger. M2 adds d-pad navigation
    // (the selection index below, driven by the arrow-key monitor in
    // AppDelegate) + TV-readable typography. Section CONTENT still
    // lands in M3/M4 — the right pane stays placeholder for now.
    private(set) var settingsOverlayVisible: Bool = false

    /// Which left-rail section is focused. The arrow-key monitor in
    /// AppDelegate moves this while the overlay is visible; the
    /// overlay highlights the row and (M3+) renders its content.
    /// Count is owned by SettingsOverlay.Section.allCases; we clamp
    /// against `settingsSectionCount` which the overlay publishes on
    /// appear so PlayerState doesn't need to import the view's enum.
    private(set) var settingsSelectedIndex: Int = 0
    var settingsSectionCount: Int = 9   // SettingsOverlay keeps this in sync

    /// Focus zone. The overlay is a two-pane focus model:
    ///   .rail    — ▲▼ moves the section list (left pane)
    ///   .content — ▲▼ moves between actionable rows in the right
    ///              pane; ◀ returns to the rail
    /// ▶ / OK on the rail enters .content (only if the section has
    /// actionable rows). Esc/Menu always dismisses the whole overlay.
    enum SettingsFocusZone { case rail, content }
    private(set) var settingsFocusZone: SettingsFocusZone = .rail

    /// Focused actionable-row index within the current section's
    /// content pane. Sections publish their actionable-row count via
    /// `settingsContentRowCount` (0 = pure-info section, focus can't
    /// enter it). Clamped like the rail index.
    private(set) var settingsContentIndex: Int = 0
    var settingsContentRowCount: Int = 0

    /// Bumped whenever OK is pressed on a content row. Section views
    /// observe this (with the current section + content index) and
    /// run the matching action. Decouples the AppDelegate key monitor
    /// from per-section action code (same pattern as the app's other
    /// NotificationCenter-driven flows, but kept in-state for the
    /// @Observable section views).
    private(set) var settingsActivateTick: Int = 0

    // ----- On-screen QWERTY keyboard (M3b) --------------------------
    //
    // A modal sub-layer over the Settings overlay. While visible the
    // AppDelegate key monitor routes arrows/OK to the keyboard cursor
    // FIRST (before the section focus engine), so the d-pad types.
    //
    // Driven entirely from state so the monitor stays view-decoupled:
    //   keyboardVisible    — is the keyboard up
    //   keyboardBuffer     — current edited text
    //   keyboardTitle      — what we're editing ("Player name")
    //   keyboardCol        — the highlighted key on the one row
    //                        (keyboardRow stays 0: the Krevon keyboard)
    //   keyboardShift      — a capital for the next letter
    //   keyboardSymbols    — the row shows 123 (numbers and signs)
    //   keyboardCommitTick — bumped on Done; the presenting view
    //                        observes (tick) and applies keyboardBuffer
    //   keyboardCancelTick — bumped on Cancel; view just dismisses
    //
    // The keys are KeyboardLayout.keys (OnScreenKeyboard.swift).
    private(set) var keyboardVisible: Bool = false
    private(set) var keyboardBuffer: String = ""
    private(set) var keyboardTitle: String = ""
    private(set) var keyboardRow: Int = 0
    private(set) var keyboardCol: Int = 0
    private(set) var keyboardShift: Bool = false
    /// The row shows 123 (numbers and signs) instead of the letters.
    private(set) var keyboardSymbols: Bool = false
    private(set) var keyboardCommitTick: Int = 0
    private(set) var keyboardCancelTick: Int = 0
    /// Something was typed on a real keyboard in this edit: Return then
    /// means Done, not "press the highlighted key" (a remote's OK).
    var keyboardTypedOnKeyboard: Bool = false

    @MainActor
    func presentKeyboard(title: String, initial: String) {
        keyboardTitle = title
        keyboardTypedOnKeyboard = false
        keyboardBuffer = initial
        keyboardRow = 0
        keyboardCol = 0
        // A PIN starts on the numbers; a fresh name with a capital.
        keyboardSymbols = title.localizedCaseInsensitiveContains("pin")
        keyboardShift = initial.isEmpty && !keyboardSymbols
        keyboardVisible = true
    }

    @MainActor
    func dismissKeyboard() {
        keyboardVisible = false
    }

    /// The Krevon keyboard is one row (KeyboardLayout.keys): ◀ ▶ move
    /// along it; ▲ ▼ have nothing to move to.
    @MainActor
    func moveKeyboardCursor(dRow: Int, dCol: Int) {
        guard keyboardVisible, dCol != 0 else { return }
        let n = KeyboardLayout.keys(symbols: keyboardSymbols).count
        keyboardCol = min(n - 1, max(0, keyboardCol + dCol))
    }

    /// Called by OnScreenKeyboard when OK lands on a key. The view
    /// owns the grid; it tells us the semantic action so PlayerState
    /// stays grid-agnostic.
    enum KeyboardKey: Equatable {
        case char(String)   // already case-resolved by the view
        case backspace
        case shift
        case space
        case mode       // letters ⇄ 123
        case done
        case cancel
    }

    @MainActor
    func applyKeyboardKey(_ key: KeyboardKey) {
        guard keyboardVisible else { return }
        switch key {
        case .char(let s):
            keyboardBuffer.append(s)
            keyboardShift = false           // one-shot caps, iOS-style
        case .backspace:
            if !keyboardBuffer.isEmpty { keyboardBuffer.removeLast() }
        case .shift:
            keyboardShift.toggle()
        case .space:
            keyboardBuffer.append(" ")
        case .mode:
            keyboardSymbols.toggle()
            keyboardShift = false
            // Stay on the switch key, now the other one.
            keyboardCol = KeyboardLayout.keys(symbols: keyboardSymbols).firstIndex(of: .mode) ?? 0
        case .done:
            keyboardCommitTick &+= 1
            keyboardVisible = false
        case .cancel:
            keyboardCancelTick &+= 1
            keyboardVisible = false
        }
    }

    /// The whole of the words at once (the Krevon keyboard's panel on the
    /// Apple TV, the phone's own keyboard): it becomes the edit, as Done.
    /// The whole of the words, typed elsewhere (the phone remote's box),
    /// the keyboard staying up.
    @MainActor
    func setKeyboardText(_ text: String) {
        guard keyboardVisible else { return }
        keyboardBuffer = String(text.prefix(128))
        keyboardShift = false
    }

    @MainActor
    func commitKeyboardText(_ text: String) {
        guard keyboardVisible else { return }
        keyboardBuffer = text
        applyKeyboardKey(.done)
    }

    @MainActor
    func toggleSettingsOverlay() {
        settingsOverlayVisible.toggle()
        // Always re-enter at the top section, rail-focused, so the
        // focus ring is predictable every time the panel opens.
        if settingsOverlayVisible {
            settingsSelectedIndex = 0
            settingsFocusZone = .rail
            settingsContentIndex = 0
            ServerUpdateNotice.shared.show(.settings)
        } else {
            // Like dismissSettingsOverlay: the phone remote's Menu closed
            // Settings over an open keyboard and left it "visible", so
            // the remote's Menu stopped working (release review 2026-12-04).
            keyboardVisible = false
            ServerUpdateNotice.shared.hide(.settings)
        }
    }

    @MainActor
    func dismissSettingsOverlay() {
        settingsOverlayVisible = false
        keyboardVisible = false   // never leave the keyboard orphaned
        ServerUpdateNotice.shared.hide(.settings)
    }

    /// Move the rail focus by `delta` (−1 = up, +1 = down). Clamps
    /// at the ends (no wrap — matches Apple TV / tvOS focus feel:
    /// you can't fall off the list). No-op when the overlay is
    /// hidden so a stray arrow press never mutates hidden state.
    @MainActor
    func moveSettingsSelection(_ delta: Int) {
        guard settingsOverlayVisible else { return }
        let maxIndex = max(0, settingsSectionCount - 1)
        settingsSelectedIndex = min(maxIndex, max(0, settingsSelectedIndex + delta))
        // Changing section invalidates the content focus.
        settingsContentIndex = 0
    }

    /// Jump the rail focus directly to `index` (dev-mode mouse tap;
    /// on the TV the d-pad uses moveSettingsSelection). Clamped.
    @MainActor
    func setSettingsSelection(_ index: Int) {
        guard settingsOverlayVisible else { return }
        let maxIndex = max(0, settingsSectionCount - 1)
        settingsSelectedIndex = min(maxIndex, max(0, index))
        settingsFocusZone = .rail
        settingsContentIndex = 0
    }

    /// ▼/▲ dispatcher — routes to rail or content depending on zone.
    @MainActor
    func moveSettingsFocus(_ delta: Int) {
        guard settingsOverlayVisible else { return }
        switch settingsFocusZone {
        case .rail:
            moveSettingsSelection(delta)
        case .content:
            let maxIndex = max(0, settingsContentRowCount - 1)
            settingsContentIndex = min(maxIndex, max(0, settingsContentIndex + delta))
        }
    }

    /// Dev-mode mouse convenience: focus a specific actionable row in
    /// the content pane (the TV path uses moveSettingsFocus). Forces
    /// the content zone so the subsequent tap-action reads correctly.
    @MainActor
    func focusSettingsContentRow(_ pos: Int) {
        guard settingsOverlayVisible else { return }
        settingsFocusZone = .content
        let maxIndex = max(0, settingsContentRowCount - 1)
        settingsContentIndex = min(maxIndex, max(0, pos))
    }

    /// ▶ — rail → content (only if the section has actionable rows).
    @MainActor
    func enterSettingsContent() {
        guard settingsOverlayVisible, settingsFocusZone == .rail else { return }
        guard settingsContentRowCount > 0 else { return }
        settingsFocusZone = .content
        settingsContentIndex = 0
    }

    /// Reset the content focus to the first actionable row without
    /// leaving the content zone. Used when a section view swaps its
    /// row set in place (e.g. the Server Bonjour picker) so the focus
    /// ring lands on the new first row instead of a stale index.
    @MainActor
    func resetSettingsContentFocus() {
        guard settingsOverlayVisible else { return }
        settingsContentIndex = 0
    }

    /// ◀ — content → rail. From the rail, ◀ is a no-op (Esc/Menu
    /// dismiss the whole overlay; ◀ shouldn't close it accidentally).
    @MainActor
    func exitSettingsContent() {
        guard settingsOverlayVisible else { return }
        if settingsFocusZone == .content {
            settingsFocusZone = .rail
        }
    }

    /// OK / Enter. On the rail, enters the content pane (same as ▶).
    /// In the content pane, fires the focused row's action by bumping
    /// the activate tick — section views observe (section, contentIndex,
    /// tick) and run the matching handler.
    @MainActor
    func activateSettingsSelection() {
        guard settingsOverlayVisible else { return }
        switch settingsFocusZone {
        case .rail:
            enterSettingsContent()
        case .content:
            settingsActivateTick &+= 1
        }
    }

    private init() {
        loadPersistedState()
    }

    /// Show / refresh the volume overlay. Called after every
    /// /player/volume/* HTTP route so a TV-remote button press, a
    /// keyboard shortcut, or any other volume change all surface
    /// the same in-app indicator. Re-arms the auto-clear timer so
    /// rapid hold-to-repeat presses keep the overlay visible
    /// continuously instead of flickering.
    @MainActor
    func showVolumeOverlay(level: Int, muted: Bool) {
        volumeOverlay = VolumeOverlay(level: max(0, min(100, level)), muted: muted)
        volumeOverlayClearTask?.cancel()
        volumeOverlayClearTask = Task { [weak self] in
            try? await Task.sleep(nanoseconds: 1_200_000_000)
            guard !Task.isCancelled else { return }
            await MainActor.run { self?.volumeOverlay = nil }
        }
    }

    /// Show / refresh the channel-entry digit overlay. Called from
    /// ChannelInputBuffer.appendDigit on every digit press so the
    /// user sees the running buffer ("9" → "90" → "900") before the
    /// channel changes. Auto-clears after 2s of silence; the commit
    /// path calls hideChannelDigits() synchronously so the overlay
    /// vanishes the instant the channel actually changes.
    @MainActor
    func showChannelDigits(_ buffer: String) {
        channelDigitsBuffer = buffer
        channelDigitsVisible = !buffer.isEmpty
        channelDigitsClearTask?.cancel()
        channelDigitsClearTask = Task { [weak self] in
            try? await Task.sleep(nanoseconds: 2_000_000_000)
            guard !Task.isCancelled else { return }
            await MainActor.run {
                self?.channelDigitsBuffer = ""
                self?.channelDigitsVisible = false
            }
        }
    }

    /// Hide the channel-entry digit overlay immediately. Called
    /// from ChannelInputBuffer.commit so the digits vanish at the
    /// same moment the channel changes — avoids colliding with the
    /// ChannelFlashBanner that occupies the same top-right corner.
    @MainActor
    func hideChannelDigits() {
        channelDigitsClearTask?.cancel()
        channelDigitsClearTask = nil
        channelDigitsBuffer = ""
        channelDigitsVisible = false
    }

    /// Show or refresh the transport overlay. Called after the
    /// /player/playback/toggle and /player/playback/seek/{N} routes
    /// so the bottom scrubber appears whenever the user touches
    /// playback. The overlay reads mpv's time-pos / duration / pause
    /// state itself; this just turns it on. Auto-clears after 3s of
    /// no further interaction; the 250ms refresh timer keeps the
    /// elapsed-time text + progress fill moving while the user
    /// watches the bar.
    @MainActor
    func showTransportOverlay() {
        transportActive = true
        transportShowGen += 1
        let gen = transportShowGen
        refreshTransportSnapshot()
        transportClearTask?.cancel()
        transportClearTask = Task { [weak self] in
            try? await Task.sleep(nanoseconds: 3_000_000_000)
            guard !Task.isCancelled else { return }
            // Generation guard: a zombie task that finished its sleep
            // just as a new press re-showed the overlay must NOT hide
            // the fresh one (cancel() can no longer reach a task past
            // its sleep). Only the newest show's task may hide.
            await MainActor.run {
                guard let self, self.transportShowGen == gen else { return }
                self.hideTransportOverlay()
            }
        }
        transportRefreshTimer?.invalidate()
        transportRefreshTimer = Timer.scheduledTimer(withTimeInterval: 0.25, repeats: true) { [weak self] _ in
            Task { @MainActor [weak self] in self?.refreshTransportSnapshot() }
        }
    }

    /// Update the transport snapshot without touching the auto-hide
    /// timer. Called by the refresh timer while the overlay is
    /// visible to keep the position field current.
    ///
    /// transportActive guard: a timer tick that was already QUEUED on
    /// the main actor when hideTransportOverlay ran would otherwise
    /// resurrect the overlay AFTER the hide — with the clear task
    /// consumed and the timer invalidated, nothing would ever hide it
    /// again (the "scrub a lot and the bar sticks until pause/play"
    /// bug, 2026-09-20 on a Mac player).
    @MainActor
    private func refreshTransportSnapshot() {
        guard transportActive else { return }
        let paused = VideoPlayer.shared.currentlyPaused()
        let pos = VideoPlayer.shared.currentTimeSeconds() ?? 0
        let dur = VideoPlayer.shared.durationSeconds() ?? 0
        transportOverlay = TransportOverlay(paused: paused, positionSeconds: pos, durationSeconds: dur)
    }

    @MainActor
    private func hideTransportOverlay() {
        transportActive = false
        transportOverlay = nil
        transportRefreshTimer?.invalidate()
        transportRefreshTimer = nil
    }

    /// Show a brief CC confirmation toast. Called by the
    /// /player/subtitles/toggle route so any caller (web remote, U2
    /// Record button, future iOS app) gets the same in-app feedback.
    @MainActor
    func showSubtitlesToast(on: Bool, trackLabel: String?, none: Bool = false) {
        subtitlesToast = SubtitlesToast(on: on, trackLabel: trackLabel, id: UUID(), none: none)
        subtitlesToastClearTask?.cancel()
        subtitlesToastClearTask = Task { [weak self] in
            try? await Task.sleep(nanoseconds: 1_200_000_000)
            guard !Task.isCancelled else { return }
            await MainActor.run { self?.subtitlesToast = nil }
        }
    }

    /// Show / refresh the channel-info banner. Auto-clears after 4
    /// seconds of no further fires. Each call gets a fresh UUID so
    /// the SwiftUI overlay can replay its fade animation when the
    /// user re-presses Info on the remote.
    @MainActor
    func showInfoBanner(channelNumber: Int,
                        networkName: String,
                        imageURL: URL?,
                        showTitle: String,
                        seasonNumber: Int,
                        episodeNumber: Int,
                        episodeTitle: String,
                        overview: String? = nil,
                        isNew: Bool) {
        infoBanner = InfoBanner(
            channelNumber: channelNumber,
            networkName: networkName,
            imageURL: imageURL,
            showTitle: showTitle,
            seasonNumber: max(0, seasonNumber),
            episodeNumber: max(0, episodeNumber),
            episodeTitle: episodeTitle,
            overview: overview,
            isNew: isNew,
            id: UUID()
        )
        infoBannerClearTask?.cancel()
        infoBannerClearTask = Task { [weak self] in
            let nanos = UInt64(Self.infoBannerVisibleSeconds * 1_000_000_000)
            try? await Task.sleep(nanoseconds: nanos)
            guard !Task.isCancelled else { return }
            await MainActor.run { self?.infoBanner = nil }
        }
    }

    /// Raise the "Up Next" countdown card. PlaybackController owns the
    /// per-second tick (setUpNextSeconds) and the auto-hide on play /
    /// cancel — there's no self-timer here, unlike the other overlays,
    /// because the card's lifetime is the autoplay decision, not a fixed
    /// dwell.
    @MainActor
    func showUpNext(showTitle: String, seasonNumber: Int, episodeNumber: Int,
                    episodeTitle: String, stillURL: URL?, seconds: Int) {
        upNext = UpNext(
            showTitle: showTitle,
            seasonNumber: max(0, seasonNumber),
            episodeNumber: max(0, episodeNumber),
            episodeTitle: episodeTitle,
            stillURL: stillURL,
            secondsRemaining: seconds,
            totalSeconds: seconds,
            id: UUID())
    }

    /// Update the on-screen countdown (called once per second by the
    /// PlaybackController timer task).
    @MainActor
    func setUpNextSeconds(_ n: Int) {
        guard var u = upNext else { return }
        u.secondsRemaining = max(0, n)
        upNext = u
    }

    /// Pull the Up Next card down (on play-now / cancel / fire).
    @MainActor
    func hideUpNext() {
        upNext = nil
    }

    /// Show/hide the Skip Intro pill (segments ticker, ~2Hz — the
    /// equality guard keeps @Observable churn out of quiet ticks).
    @MainActor
    func setSkipIntroVisible(_ visible: Bool, kind: String = "intro") {
        if skipIntroVisible != visible { skipIntroVisible = visible }
        if skipIntroKind != kind { skipIntroKind = kind }
    }

    /// Detect rapid double-tap and return how to upgrade a seek.
    /// Caller passes the base step it was about to apply (e.g. 15
    /// for a single FF press). Returns:
    ///   - `extraSeconds`: additional seek to apply on top of the
    ///     base, signed in the same direction. 0 = no upgrade.
    ///   - `displayHint`: signed value to show in the chip; equals
    ///     the base on single-tap or `doubleTapTotalSeconds` on
    ///     double-tap.
    /// Direction-changing taps and slow taps both count as singles.
    @MainActor
    func recordSeekAndCheckDoubleTap(baseSeconds: Int) -> (extraSeconds: Int, displayHint: Int) {
        let direction = baseSeconds > 0 ? 1 : (baseSeconds < 0 ? -1 : 0)
        guard direction != 0 else { return (0, 0) }
        // Only deliberate single taps (>10s) engage double-tap logic.
        // Hold-to-repeat scrub ticks (±10s) flow through unchanged so
        // the user can hold FF/RW for fast scrubbing without every
        // other tick getting upgraded to the doubleTap total. The strict `>`
        // matters because a remote's hold-to-scrub loop sends exactly
        // ±10s, so a `>=` boundary would catch every tick.
        guard abs(baseSeconds) > 10 else { return (0, baseSeconds) }
        let now = Date()
        let isRapid = lastSeekAt.map { now.timeIntervalSince($0) <= Self.doubleTapWindow } ?? false
        if isRapid && direction == lastSeekDirection {
            // Upgrade. Reset state so the next press is a fresh single.
            lastSeekAt = nil
            lastSeekDirection = 0
            let totalAbs = Self.doubleTapTotalSeconds
            let extra = (totalAbs - abs(baseSeconds)) * direction
            return (extraSeconds: extra, displayHint: totalAbs * direction)
        }
        lastSeekAt = now
        lastSeekDirection = direction
        return (extraSeconds: 0, displayHint: baseSeconds)
    }

    /// Flash a brief "±N seconds" chip on top of the transport
    /// overlay. Each call generates a fresh UUID so the chip view
    /// retriggers its animation even on rapid same-direction seeks.
    /// Auto-clears after ~0.6s, independent of the main 3s overlay
    /// timer.
    @MainActor
    func flashSeekHint(seconds: Int) {
        transportSeekHint = SeekHint(seconds: seconds, id: UUID())
        seekHintClearTask?.cancel()
        seekHintClearTask = Task { [weak self] in
            try? await Task.sleep(nanoseconds: 600_000_000)
            guard !Task.isCancelled else { return }
            await MainActor.run { self?.transportSeekHint = nil }
        }
    }

    /// Set the tuned channel + station context. Caller (PlaybackController)
    /// has already validated the station and resolved any web URL.
    /// Persists the channel number so a restart resumes here.
    func tune(to channel: Int, station: Station? = nil, webURL: URL? = nil) {
        currentChannel = channel
        currentStation = station
        currentWebURL = webURL
        lastTunedAt = Date()
        // Nothing plays under the guide: the place for the "your server
        // has an update" card, until it is dismissed (2026-11-30).
        let isGuide = station?.networkType == .guide
        Task { @MainActor in
            if isGuide { ServerUpdateNotice.shared.show(.guide) }
            else { ServerUpdateNotice.shared.hide(.guide) }
        }
        NSLog("%@", "[PlayerState] tuned to channel \(channel) — station=\(station?.networkName ?? "nil") webURL=\(webURL?.absoluteString ?? "nil")")
        savePersistedState()
    }

    /// Clear `currentWebURL` without changing the tuned channel or
    /// station. Used by PPV playback: the channel stays "PPV" but
    /// we want the WebView overlay to drop so the mpv layer
    /// underneath becomes visible while a movie plays. After the
    /// movie ends, PlaybackController re-tunes the channel which
    /// reasserts the original webURL → WebView reappears.
    func clearWebURL() {
        currentWebURL = nil
    }

    /// Channel to report in status responses. Falls back to the
    /// lowest channel number in the catalog when nothing's been
    /// explicitly tuned (matches Linux player behavior on cold boot).
    func effectiveChannel() -> Int? {
        if let c = currentChannel { return c }
        return (try? StationsCatalog.all().first?.channelNumber)
    }

    // MARK: - Persistence

    /// Best-effort restore of the last channel from disk. Sets
    /// currentChannel only — full station context (Station, webURL)
    /// gets reconstructed by AppDelegate calling tuneAndPlay() with
    /// the restored channel.
    private func loadPersistedState() {
        guard let data = try? Data(contentsOf: Storage.stateFile),
              let state = try? JSONDecoder().decode(PersistedPlayerState.self, from: data)
        else { return }
        currentChannel = state.lastChannel
        if let c = state.lastChannel {
            NSLog("%@", "[PlayerState] restored last channel: \(c)")
        }
    }

    /// Atomic write of state.json. Capturing only the channel number
    /// keeps the file tiny + lets us evolve Station/webURL shapes
    /// freely without breaking restore.
    private func savePersistedState() {
        let state = PersistedPlayerState(lastChannel: currentChannel)
        guard let data = try? JSONEncoder().encode(state) else { return }
        try? data.write(to: Storage.stateFile, options: .atomic)
    }
}
