//
//  ContentView.swift
//  KrevonPlayer
//
//  Placeholder kiosk-mode display so we can see the app's actually
//  taking over the whole screen. Will get replaced when we wire in
//  the mpv view + WKWebView channel switcher.
//

import SwiftUI

struct ContentView: View {
    /// Bind to the @Observable PlayerState so the placeholder overlay
    /// auto-hides when a channel is tuned (i.e. video should be on
    /// screen). Without this binding, the placeholder text was bleeding
    /// through the video layer.
    @State private var playerState = PlayerState.shared
    @State private var adultGate = AdultPinGate.shared
    @State private var studioGate = StudioPinGate.shared
    @State private var updateController = UpdateController.shared
    @State private var serverNotice = ServerUpdateNotice.shared
    /// Pairing with the Krevon server — drives the "Pair this TV" card.
    @State private var pairing = PairingAgent.shared
    /// Settings sheet visibility. Driven by:
    ///   - First-run auto-present in onAppear
    ///   - ⌘, keyboard shortcut from anywhere (handled in AppDelegate
    ///     via NotificationCenter so it works even in kiosk mode)
    @State private var settingsSheetMode: SettingsSheetMode? = nil
    /// Shown after the master-URL wizard finishes, gated on
    /// `Settings.systemSetupCompleted`. Walks the user through
    /// permissions / TV-remote / emulator cores in one keyboard-
    /// attached sitting.
    @State private var showSystemSetupWizard: Bool = false

    /// True from wizard-save until the post-setup hook finishes
    /// fetching the media auth secret, syncing the catalog, and
    /// auto-tuning to a content channel. Shows a "Setting things up"
    /// overlay so the user doesn't see a black screen + a failed
    /// auto-tune mid-sync. Cleared by .postSetupReady from AppDelegate.
    @State private var postSetupLoading = false
    @State private var postSetupMessage = "Setting up your station…"

    /// The "Pair this TV" card is up: the server requires pairing and
    /// this TV is waiting for approval (or was declined). Never while a
    /// setup wizard sheet is open — setup comes first, and the card
    /// behind a sheet would only be noise.
    private var pairingCardShown: Bool {
        pairing.cardVisible && settingsSheetMode == nil && !showSystemSetupWizard
    }

    private var inKiosk: Bool {
        // Cosmetic only — controls the DEBUG placeholder's "kiosk
        // mode active" vs "dev mode (windowed)" label. Mirrors
        // AppDelegate.shouldEnterKioskMode logic so the label tells
        // the truth.
        #if DEBUG
        return CommandLine.arguments.contains("-kiosk")
        #else
        return SettingsStore.shared.current.kioskMode
        #endif
    }

    /// Placeholder is visible only when nothing is tuned yet — the
    /// "what is this app, how do I drive it" hint screen. Once a
    /// channel is tuned, video covers the whole window and the
    /// placeholder gets out of the way.
    private var showPlaceholder: Bool {
        playerState.currentChannel == nil
    }

    /// True when the tuned station is a type the Mac player doesn't
    /// fully support (an unknown station type). We show a friendly
    /// "Not yet supported" overlay instead of a confusing black screen.
    private var unsupportedStationMessage: String? {
        guard let station = playerState.currentStation else { return nil }
        switch station.networkType {
        case .standard, .web, .guide, .music, .streaming, .emulator, .loop, .playlist:
            // Standard → mpv via schedule reader.
            // Web → WKWebView (PPV is .web; static-file 404 handled
            //   in WebChannelView, not here).
            // Guide → WKWebView via shared /static/guide_channel.html.
            // Music → mpv via loadLoopingPlaylist (audio shuffle loop).
            // Loop  → mpv via loadLoopingPlaylist (video shuffle loop
            //         from station's content_dir).
            return nil
        case .unknown:
            return "Unknown station type — check station config"
        }
    }

    var body: some View {
        ZStack {
            // Video layer: mpv renders into this NSView. ALWAYS in the
            // hierarchy (so the OpenGL render context survives across
            // channel changes), but visually covered by WebChannelView
            // when a web station is tuned.
            PlayerView()
                .ignoresSafeArea()

            // Emulator layer: Metal-backed libretro renderer. Shown
            // when the tuned station is .emulator. The LibretroView
            // drives retro_run from its own MTKView draw loop so the
            // core ticks at display refresh rate.
            if playerState.currentStation?.networkType == .emulator {
                LibretroView()
                    .ignoresSafeArea()
                    .transition(.opacity)
            }

            // Web channel layer: WKWebView for stations whose
            // network_type is "web" (Weather, PPV browser). Only
            // present when PlayerState.currentWebURL is set, and
            // covers the mpv view fully when present.
            if let webURL = playerState.currentWebURL {
                WebChannelView(url: webURL)
                    .ignoresSafeArea()
                    .transition(.opacity)
            }

            // (Guide channel: rendered by WebChannelView via the
            // shared /static/guide_channel.html master page — see
            // PlaybackController.tune(to:) `case .guide` and the
            // webURL block above.)

            // Unsupported-station overlay: friendly placeholder for
            // tuned channels we don't render yet. Tells the user it's
            // intentional so they don't think the player is broken.
            if let message = unsupportedStationMessage {
                UnsupportedStationView(
                    stationName: playerState.currentStation?.networkName ?? "?",
                    channelNumber: playerState.currentChannel ?? 0,
                    message: message
                )
                .ignoresSafeArea()
                .transition(.opacity)
            }

            // Adult PIN gate overlay — top of every other layer when
            // active. Holds whatever was already playing underneath
            // (see PlaybackController's gate intercept; the previous
            // channel keeps streaming while this is up).
            if adultGate.pinPromptActive {
                PinOverlayView()
                    .ignoresSafeArea()
                    .transition(.opacity)
            }

            // Studio PIN gate overlay — same layering contract as the
            // adult gate: the current channel keeps playing underneath.
            if studioGate.pinPromptActive {
                StudioPinOverlayView()
                    .ignoresSafeArea()
                    .transition(.opacity)
            }

            // Placeholder kiosk text — DEBUG-only AND only while no
            // channel is tuned. As soon as PlayerState.currentChannel
            // becomes non-nil (tune fires), this drops away.
            #if DEBUG
            if showPlaceholder {
                VStack(spacing: 24) {
                    Text("Krevon PLAYER")
                        .font(.system(size: 64, weight: .black, design: .monospaced))
                        .foregroundColor(.white.opacity(0.3))
                        .tracking(8)

                    Text(inKiosk ? "kiosk mode active" : "dev mode (windowed)")
                        .font(.system(size: 18, weight: .medium, design: .monospaced))
                        .foregroundColor(.white.opacity(0.2))
                        .tracking(2)

                    VStack(spacing: 8) {
                        Text("server: http://localhost:\(String(PlayerServer.defaultPort))")
                            .font(.system(size: 13, design: .monospaced))
                            .foregroundColor(.green.opacity(0.5))
                        Text("tune: curl http://localhost:\(String(PlayerServer.defaultPort))/player/channels/3")
                            .font(.system(size: 11, design: .monospaced))
                            .foregroundColor(.green.opacity(0.4))
                        if inKiosk {
                            Text("ESC to quit")
                                .font(.system(size: 13, design: .monospaced))
                                .foregroundColor(.yellow.opacity(0.6))
                                .padding(.top, 12)
                        }
                    }
                    .padding(.top, 24)
                }
                .allowsHitTesting(false)  // never block clicks reaching the video layer
                .transition(.opacity)
            }
            #endif
        }
        .background(Color.black)
        .animation(.easeOut(duration: 0.3), value: showPlaceholder)
        .animation(.easeOut(duration: 0.3), value: unsupportedStationMessage)
        .overlay {
            // (legacy ChannelFlashBanner retired 2026-05-01 — the
            // new InfoBannerView mounted further down replaces it
            // for every station type.)
            // GeometryReader at the overlay layer so all three sub-
            // overlays (volume / CC toast / transport) get the actual
            // player window size and scale fonts + paddings off it.
            // Without this they'd render at the same pixel size on a
            // 4K TV as on a dev MacBook — viewable but tiny on a TV.
            GeometryReader { geo in
                ZStack {
                    // Volume overlay: bottom-center, ~1.2s after every
                    // /player/volume/*. Suppressed while transport is up.
                    if let v = playerState.volumeOverlay,
                       playerState.transportOverlay == nil {
                        VolumeOverlayView(
                            level: v.level,
                            muted: v.muted,
                            screenHeight: geo.size.height
                        )
                        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .bottom)
                        .padding(.bottom, geo.size.height * 0.06)
                        .transition(.opacity)
                    }

                    // CC toast: bottom-leading, brief confirmation
                    // after subtitle toggle.
                    if let s = playerState.subtitlesToast {
                        SubtitlesToastView(
                            on: s.on,
                            trackLabel: s.trackLabel,
                            none: s.none,
                            screenHeight: geo.size.height
                        )
                        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .bottomLeading)
                        .padding(.leading, geo.size.width * 0.04)
                        .padding(.bottom, geo.size.height * 0.06)
                        .id(s.id)
                        .transition(.opacity.combined(with: .move(edge: .leading)))
                    }

                    // Transport overlay: shown during PPV playback
                    // after toggle/seek, auto-hides 3s later.
                    if let t = playerState.transportOverlay {
                        TransportOverlayView(
                            paused: t.paused,
                            positionSeconds: t.positionSeconds,
                            durationSeconds: t.durationSeconds,
                            seekHint: playerState.transportSeekHint,
                            screenHeight: geo.size.height
                        )
                        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .bottom)
                        .padding(.bottom, geo.size.height * 0.08)
                        .transition(.opacity)
                    }

                    // Channel-entry digit feedback: bottom-right
                    // corner since 2026-05-01 (moved
                    // from top-right to free that area for the new
                    // info banner's channel-number badge).
                    if playerState.channelDigitsVisible {
                        ChannelDigitsOverlayView(
                            buffer: playerState.channelDigitsBuffer,
                            screenHeight: geo.size.height
                        )
                        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .bottomTrailing)
                        .padding(.trailing, geo.size.width * 0.04)
                        .padding(.bottom, geo.size.height * 0.06)
                        .transition(.opacity)
                    }

                    // Squeezed end credits (live channels, per-station
                    // squeeze_credits): the picture is already in the
                    // credits box via mpv margins; this is the Coming Up
                    // Next promo around it. Mac counterpart of the Linux
                    // QML squeezePanel.
                    if let sq = playerState.squeeze {
                        SqueezePanelView(squeeze: sq,
                                         screenHeight: geo.size.height,
                                         screenWidth: geo.size.width)
                            .transition(.opacity)
                    }

                    // "Coming up next" over a Station ID: lower left.
                    // Mac counterpart of the Linux QML comingUpCorner.
                    if let cu = playerState.comingUp {
                        ComingUpCornerView(comingUp: cu, screenHeight: geo.size.height,
                                           screenWidth: geo.size.width)
                            .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .bottomLeading)
                            .padding(.leading, geo.size.width * 80 / 1920)
                            .padding(.bottom, geo.size.height * 64 / 1080)
                            .transition(.opacity)
                    }

                    // Channel info banner: top of screen on every
                    // tune-in. Mac counterpart of the Linux QML
                    // ChannelInfoBanner.
                    if let banner = playerState.infoBanner {
                        InfoBannerView(banner: banner, screenHeight: geo.size.height)
                            .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .top)
                            .transition(.opacity)
                    }

                    // "Skip Intro" pill — bottom-left while playback sits
                    // inside a detected intro window (media segments
                    // Phase 1b). Mac counterpart of the Linux QML
                    // skipIntroPill; OK on the remote skips.
                    if playerState.skipIntroVisible {
                        SkipIntroPillView(screenHeight: geo.size.height,
                                          screenWidth: geo.size.width,
                                          kind: playerState.skipIntroKind)
                            .frame(maxWidth: .infinity, maxHeight: .infinity,
                                   alignment: .bottomLeading)
                            .transition(.opacity)
                    }

                    // "Up Next" autoplay countdown card — bottom-right as a
                    // TV Shows episode ends. Mac counterpart of the Linux
                    // QML upNextCard.
                    if let upNext = playerState.upNext {
                        UpNextOverlayView(upNext: upNext,
                                          screenHeight: geo.size.height,
                                          screenWidth: geo.size.width)
                            .frame(maxWidth: .infinity, maxHeight: .infinity,
                                   alignment: .bottomTrailing)
                            .transition(.opacity)
                    }

                    // Cross-channel severe-weather interrupt banner —
                    // bottom strip over any channel. Mac counterpart
                    // of the Linux QML wxAlertBanner.
                    if let wx = playerState.weatherAlert {
                        WeatherAlertBannerView(alert: wx,
                                               screenHeight: geo.size.height)
                            .frame(maxWidth: .infinity, maxHeight: .infinity,
                                   alignment: .bottom)
                            .transition(.move(edge: .bottom).combined(with: .opacity))
                    }

                    // MTV-style music-video info strap — full-frame,
                    // aspect-fit so it aligns with the picture. Mac
                    // counterpart of the Linux QML mvStrap Image.
                    if let mv = playerState.mvStrap {
                        MusicVideoStrapView(url: mv.url)
                            .frame(maxWidth: .infinity, maxHeight: .infinity)
                            .transition(.opacity)
                    }
                }
            }
            .allowsHitTesting(false)
        }
        .animation(.easeInOut(duration: 0.2), value: playerState.volumeOverlay?.level)
        .animation(.easeInOut(duration: 0.2), value: playerState.volumeOverlay?.muted)
        .animation(.easeInOut(duration: 0.25), value: playerState.transportOverlay != nil)
        .animation(.easeInOut(duration: 0.2), value: playerState.subtitlesToast?.id)
        .animation(.easeInOut(duration: 0.18), value: playerState.infoBanner?.id)
        .animation(.easeInOut(duration: 0.18), value: playerState.upNext?.id)
        .animation(.easeInOut(duration: 0.25), value: playerState.weatherAlert)
        .animation(.easeInOut(duration: 0.4), value: playerState.mvStrap)
        .animation(.easeInOut(duration: 0.4), value: playerState.squeeze)
        .animation(.easeInOut(duration: 0.5), value: playerState.comingUp)
        // Black-flash transition snaps in immediately on tune (no
        // delay between user clicking and the previous frozen frame
        // disappearing) but fades OUT smoothly when the new channel's
        // first frame is ready, so the cut to live video is gentle
        // instead of a hard pop.
        .animation(.easeOut(duration: 0.15), value: playerState.transitionBlackVisible)
        .overlay {
            // Channel-transition black flash. Sits ABOVE every video
            // layer (mpv, WKWebView, libretro) so the previous
            // channel's last frame doesn't remain visible while the
            // new channel loads. Cleared by whichever player layer
            // delivers its first frame post-tune (mpv playback-
            // restart, WKWebView didFinish, libretro first
            // retro_run). Safety timeout in PlayerState clears it
            // after 8s so a permanently-broken channel doesn't
            // black-screen forever.
            //
            // Sits BENEATH the ConnectionOverlay (added next) so
            // master-down still surfaces over the black flash —
            // black + master-down banner is a clean state, not
            // confusing.
            if playerState.transitionBlackVisible {
                Color.black
                    .ignoresSafeArea()
                    .transition(.opacity)
                    .allowsHitTesting(false)
            }
        }
        .overlay {
            // The player's own server couldn't start (port taken): say so.
            if let problem = playerState.startupProblem {
                VStack(spacing: 14) {
                    Text("Krevon Player can't start its server")
                        .font(.system(size: 30, weight: .semibold))
                    Text(problem)
                        .font(.system(size: 20))
                        .foregroundStyle(Color(white: 0.75))
                        .multilineTextAlignment(.center)
                        .frame(maxWidth: 900)
                }
                .foregroundStyle(.white)
                .padding(40)
                .background(RoundedRectangle(cornerRadius: 18).fill(Color(red: 0.06, green: 0.08, blue: 0.13).opacity(0.96)))
            }
        }
        .overlay {
            // Sits above all video layers so the user can SEE that
            // master is unreachable even if a stale frame is on screen.
            // Only fires after a 30s consecutive-failure debounce so
            // a single dropped probe doesn't flash a scary banner.
            ConnectionOverlay()
        }
        .overlay {
            // "Pair this TV" card (2026-11-28). The server now refuses
            // its database, configs and media key to a TV it hasn't
            // approved; while this TV waits, show the admin what to
            // approve and the code to check. Driven by PairingAgent —
            // gone the moment the TV is paired. Below the on-TV
            // Settings overlay so Settings stays reachable.
            if pairingCardShown {
                PairingOverlayView(status: pairing.status,
                                   name: pairing.name,
                                   code: pairing.code)
                    .transition(.opacity)
            }
        }
        .animation(.easeOut(duration: 0.25), value: pairingCardShown)
        .overlay {
            // On-TV Settings overlay (M1 of on_tv_settings rollout).
            // Triggered by POST /player/settings/toggle off the
            // Sofabaton Menu button. Renders a right-side glass card;
            // show keeps playing dimmed behind it.
            if playerState.settingsOverlayVisible {
                SettingsOverlay()
                    .ignoresSafeArea()
                    .transition(.opacity)
            }
        }
        .animation(.easeOut(duration: 0.22), value: playerState.settingsOverlayVisible)
        .overlay {
            // "Your Krevon server has an update" — over the Guide or
            // Settings, until OK or Back dismisses it
            // (ServerUpdateNotice.swift, 2026-11-30).
            if serverNotice.visible {
                ServerUpdateNoticeOverlay()
                    .ignoresSafeArea()
                    .transition(.opacity)
            }
        }
        .animation(.easeOut(duration: 0.22), value: serverNotice.visible)
        .overlay {
            // Proactive "Update available" popup. The daily scheduled
            // Sparkle check sets this even with no Settings open;
            // suppressed while Settings is up (the Software Update
            // section handles it there). Remote-driven via the
            // AppDelegate key monitor (← → toggle, OK activate,
            // Back cancel).
            if updateController.popupVisible
                && !playerState.settingsOverlayVisible {
                UpdateAvailableOverlay()
                    .ignoresSafeArea()
                    .transition(.opacity)
            }
        }
        .animation(.easeOut(duration: 0.22), value: updateController.popupVisible)
        .overlay {
            // Post-setup "getting things ready" cover. Shown from
            // wizard-save until the AppDelegate post-setup hook has
            // (1) pulled master's media auth secret, (2) refreshed
            // mpv's http-header-fields, (3) waited for at least one
            // sync cycle, and (4) auto-tuned to a content channel.
            // Without this the user lands on a black-screen channel
            // mid-sync and thinks the player is broken.
            if postSetupLoading {
                PostSetupOverlay(message: postSetupMessage)
                    .transition(.opacity.animation(.easeInOut(duration: 0.4)))
            }
        }
        .onAppear {
            // First-run: pop the wizard so the user lands in a "fill
            // this in" state instead of staring at an unconfigured
            // black screen.
            // Pop the wizard until the user actually completes setup.
            // We check setupComplete (not just bootIsFirstRun) so a
            // user who closed the wizard mid-flow gets re-prompted on
            // next launch, instead of landing in a partially-configured
            // app with no path back to the wizard. setupComplete defaults
            // to false on a fresh `Settings()` and to true on legacy
            // upgrades (decodeIfPresent fallback) — exactly the right
            // semantics for this gate.
            if !SettingsStore.shared.current.setupComplete {
                settingsSheetMode = .firstRun
            } else if !SettingsStore.shared.current.systemSetupCompleted {
                // Master URL wizard already done (legacy install OR
                // brand new install whose master-URL step finished
                // and triggered onCompleted). System Setup wizard
                // hasn't run yet — show it now so permissions /
                // remote / cores get walked through while the user
                // (presumably) still has a keyboard attached.
                showSystemSetupWizard = true
            }
        }
        .onReceive(NotificationCenter.default.publisher(for: .openSettingsRequested)) { _ in
            // Cmd+, from anywhere (including kiosk mode where there's
            // no menu bar to hit File → Preferences). AppDelegate's
            // event monitor posts this notification.
            if settingsSheetMode == nil {
                settingsSheetMode = .normal
            }
        }
        .onReceive(NotificationCenter.default.publisher(for: .setupCompletedRemotely)) { _ in
            // Wizard saved (either SwiftUI or browser path). Dismiss
            // any open sheet, show the post-setup overlay, and let
            // AppDelegate's hook do the heavy lifting (auth secret +
            // PPV channel + mpv header refresh + sync). When that
            // finishes it posts .postSetupReady and we hide the
            // overlay.
            settingsSheetMode = nil
            postSetupMessage = "Setting up your station…"
            postSetupLoading = true
            Task {
                _ = await MasterSync.syncAll()
                await MasterReachability.shared.probeNow()
            }
        }
        .onReceive(NotificationCenter.default.publisher(for: .postSetupReady)) { note in
            // AppDelegate's post-setup hook has finished. If a custom
            // message was provided (rare; e.g. an error path), show
            // it briefly; otherwise just dismiss the overlay.
            if let msg = note.userInfo?["message"] as? String {
                postSetupMessage = msg
            }
            // Tiny delay so the user actually SEES the overlay finish
            // (otherwise on a fast LAN it can flash and disappear in
            // <1s, looking like a glitch).
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.5) {
                postSetupLoading = false
            }
        }
        .sheet(item: $settingsSheetMode) { mode in
            SettingsView(isFirstRun: mode == .firstRun) {
                settingsSheetMode = nil
                // Master-URL wizard just finished. Chain into System
                // Setup if it hasn't run yet (fresh install). For
                // upgrade paths the .onAppear above already triggered
                // it; this branch covers the brand-new path.
                if mode == .firstRun
                   && !SettingsStore.shared.current.systemSetupCompleted {
                    // Tiny delay so the first sheet's dismiss
                    // animation completes before the second sheet
                    // tries to take over (otherwise SwiftUI
                    // swallows the second presentation).
                    DispatchQueue.main.asyncAfter(deadline: .now() + 0.4) {
                        showSystemSetupWizard = true
                    }
                }
            }
            // Without this, kiosk-mode users see the Settings form but
            // can't click anything because NSCursor.hide() is in effect.
            // borrowCursor/returnCursor are balanced — nested
            // NSOpenPanels (folder pickers) inherit the visible cursor.
            .onAppear { KioskMode.borrowCursor() }
            .onDisappear { KioskMode.returnCursor() }
        }
        .sheet(isPresented: $showSystemSetupWizard) {
            SystemSetupWizard {
                showSystemSetupWizard = false
            }
            .onAppear { KioskMode.borrowCursor() }
            .onDisappear { KioskMode.returnCursor() }
        }
    }
}

/// Two flavors of the same sheet — first-run hides Cancel + adds a
/// welcome banner; normal mode behaves like a standard prefs window.
enum SettingsSheetMode: String, Identifiable {
    case firstRun
    case normal
    var id: String { rawValue }
}

extension Notification.Name {
    /// Posted by AppDelegate's ⌘, monitor; ContentView listens and
    /// opens the settings sheet. Notification (not @Binding) so the
    /// keyboard handler doesn't need to capture view state.
    static let openSettingsRequested = Notification.Name("KrevonPlayer.openSettingsRequested")

    /// Posted by AppDelegate's post-setup hook once master's auth
    /// secret has been fetched, mpv's http-header-fields has been
    /// refreshed, the catalog DB has synced, and we've auto-tuned
    /// to a content channel. ContentView dismisses the post-setup
    /// loading overlay on receipt. userInfo["message"] (optional)
    /// can override the overlay text on the way out (e.g. for an
    /// error path that wants to leave a hint behind).
    static let postSetupReady = Notification.Name("KrevonPlayer.postSetupReady")

    /// Posted by the on-TV Settings overlay (This Player section)
    /// after it mutates SettingsStore.bonjourName. AppDelegate
    /// observes and re-advertises mDNS so the new name propagates to
    /// discovering clients without an app relaunch.
    static let krevonBonjourNameChanged = Notification.Name("KrevonPlayer.bonjourNameChanged")
}

/// Full-screen "getting things ready" cover shown from wizard-save
/// until the post-setup hook completes. Same dark surface as the
/// app background; centered title + spinner + subtitle.
private struct PostSetupOverlay: View {
    let message: String

    var body: some View {
        ZStack {
            Color.black.opacity(0.92).ignoresSafeArea()
            VStack(spacing: 18) {
                Image(systemName: "tv.inset.filled")
                    .font(.system(size: 56, weight: .light))
                    .foregroundStyle(.white)
                ProgressView()
                    .progressViewStyle(.circular)
                    .controlSize(.large)
                    .tint(.white)
                Text(message)
                    .font(.title3.weight(.medium))
                    .foregroundStyle(.white)
                Text("Pulling your channels and getting playback ready. This usually takes a few seconds.")
                    .font(.callout)
                    .foregroundStyle(.white.opacity(0.7))
                    .multilineTextAlignment(.center)
                    .frame(maxWidth: 480)
            }
            .padding(40)
        }
    }
}

/// Friendly full-screen "this channel type isn't supported on Mac yet"
/// view. Shown when user tunes to an unknown station type,
/// so the screen isn't a confusing black void.
private struct UnsupportedStationView: View {
    let stationName: String
    let channelNumber: Int
    let message: String

    var body: some View {
        ZStack {
            Color.black.ignoresSafeArea()
            VStack(spacing: 32) {
                Text("📺")
                    .font(.system(size: 96))

                VStack(spacing: 8) {
                    Text("Channel \(channelNumber)")
                        .font(.system(size: 24, weight: .medium, design: .monospaced))
                        .foregroundColor(.white.opacity(0.4))
                    Text(stationName)
                        .font(.system(size: 56, weight: .bold, design: .monospaced))
                        .foregroundColor(.white.opacity(0.85))
                        .tracking(4)
                }

                Text(message)
                    .font(.system(size: 18, design: .monospaced))
                    .foregroundColor(.white.opacity(0.6))
                    .multilineTextAlignment(.center)
                    .padding(.horizontal, 40)

                Text("Tune to a different channel via Studio or Remote.")
                    .font(.system(size: 14, design: .monospaced))
                    .foregroundColor(.white.opacity(0.35))
                    .padding(.top, 24)
            }
        }
        .allowsHitTesting(false)
    }
}

/// Mimic mpv's OSD "osd-border-color=black, osd-border-size=3"
/// rendering: stroked outline + filled fill. SwiftUI has no built-in
/// text-stroke modifier so we paint the text N times at offsets
/// (N=8 compass directions) in the stroke color, then the fill on
/// top. Fine for short OSD-style labels; would be expensive for
/// body text but these banners are a handful of characters.
///
/// Font is DejaVu Sans Bold — bundled in KrevonPlayer/Fonts/ and
/// registered at app launch by AppDelegate.registerBundledFonts().
/// This is literally the same .ttf the Linux player's mpv OSD uses
/// (default osd-font="DejaVu Sans"), so both players render the
/// banner identically. macOS has no system DejaVu, hence the bundle.
private struct StrokedText: View {
    let text: String
    let size: CGFloat
    let weight: Font.Weight  // retained for API symmetry; bold is selected via font name
    let strokeWidth: CGFloat

    private var bannerFont: Font {
        // PostScript name for the Bold face. If the bundled file
        // failed to register for some reason we fall back through
        // .custom → system by design (SwiftUI does this transparently).
        .custom("DejaVu Sans Bold", size: size)
    }

    var body: some View {
        ZStack {
            // 8-direction offset stroke (N, NE, E, SE, S, SW, W, NW)
            ForEach(Array(strokeOffsets.enumerated()), id: \.offset) { _, off in
                Text(text)
                    .font(bannerFont)
                    .foregroundColor(.black)
                    .offset(x: off.0, y: off.1)
            }
            Text(text)
                .font(bannerFont)
                .foregroundColor(.white)
        }
        .fixedSize()
    }

    private var strokeOffsets: [(CGFloat, CGFloat)] {
        let w = strokeWidth
        return [
            (0, -w), (w, -w), (w, 0), (w, w),
            (0, w), (-w, w), (-w, 0), (-w, -w),
        ]
    }
}

/// Brief top-right flash showing the channel number + network name
/// whenever the tuned channel changes. Fades out after ~3 seconds so
/// it doesn't block the video for long. Purely a UX affordance — the
/// actual channel/station state lives in PlayerState.
private struct ChannelFlashBanner: View {
    @State private var playerState = PlayerState.shared
    @State private var visibleChannel: Int? = nil
    @State private var visibleStationName: String = ""
    @State private var hideTask: Task<Void, Never>? = nil

    var body: some View {
        Group {
            if let ch = visibleChannel {
                // Match the Linux mpv OSD banner: plain "<ch> - <name>"
                // in large white text with a 3px black stroke — no
                // pill, no background, lives directly over video.
                // Font size + stroke + margins mirror station_player.py
                // (size 44, border 3, margin 60) so the two players
                // look the same on the same content.
                StrokedText(
                    text: "\(ch) - \(visibleStationName)",
                    size: 44,
                    weight: .bold,
                    strokeWidth: 3
                )
                .transition(.opacity)
            }
        }
        .allowsHitTesting(false)
        .animation(.easeOut(duration: 0.25), value: visibleChannel)
        .onChange(of: playerState.currentChannel) { _, newChannel in
            guard let ch = newChannel else {
                // Untuned — clear the banner immediately.
                hideTask?.cancel()
                visibleChannel = nil
                return
            }
            let name = playerState.currentStation?.networkName ?? "—"
            visibleChannel = ch
            visibleStationName = name
            // Replace any pending hide so rapid channel hops don't
            // leave a stale banner stuck on screen.
            hideTask?.cancel()
            hideTask = Task { @MainActor in
                try? await Task.sleep(nanoseconds: 3_000_000_000)
                if !Task.isCancelled {
                    visibleChannel = nil
                }
            }
        }
        .onChange(of: playerState.currentStation?.networkName ?? "") { _, newName in
            // If the station name resolves AFTER the channel tune (the
            // station catalog may refresh asynchronously on first load),
            // pick it up so the banner doesn't read "—".
            if visibleChannel != nil {
                visibleStationName = newName.isEmpty ? "—" : newName
            }
        }
    }
}

#Preview {
    ContentView()
}
