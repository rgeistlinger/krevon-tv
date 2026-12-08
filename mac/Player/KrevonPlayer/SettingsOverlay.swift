//
//  SettingsOverlay.swift
//  KrevonPlayer
//
//  On-TV Settings overlay.
//
//  M1 (shipped): shell + Sofabaton Menu trigger. Right-side glass
//  card slides in over a dimmed backdrop; the show keeps playing
//  dimmed behind it (no pause, no audio mute).
//
//  M2 (this revision):
//    - D-pad navigation. The arrow-key monitor in AppDelegate moves
//      PlayerState.settingsSelectedIndex while the overlay is
//      visible; this view highlights the focused row and auto-
//      scrolls it into view. OK/Esc handled there too.
//    - TV-readable typography. Every font size + padding scales off
//      the rendered panel HEIGHT (like InfoBannerView / VolumeOverlay
//      / TransportOverlay do), so the panel is legible from the
//      couch on a 4K screen instead of dev-MacBook-sized.
//
//  M3/M4 (later): real per-section content (This Player / Channels /
//  Playback / Bluetooth / Cores / Remote / Diagnostics / Software
//  Update), the QWERTY on-screen keyboard, BT pairing, Sparkle UI.
//  The right pane stays a placeholder card until then.
//
//  See backlog/on_tv_settings.md for the full design + phasing.
//

import SwiftUI

struct SettingsOverlay: View {
    /// Single source of truth lives in PlayerState — the toggle
    /// endpoint flips visibility, the AppDelegate arrow monitor moves
    /// the selection index. This view only reflects + renders.
    @State private var playerState = PlayerState.shared

    /// Section the rail focus is on, derived from the shared index.
    private var selectedSection: Section {
        let all = Section.offered
        let idx = min(max(0, playerState.settingsSelectedIndex), all.count - 1)
        return all[idx]
    }

    var body: some View {
        ZStack(alignment: .trailing) {
            // Dim backdrop. Tap-to-dismiss is a dev-mode convenience
            // (no mouse on the TV); the remote dismisses via Menu/Esc.
            Color.black.opacity(0.5)
                .ignoresSafeArea()
                .contentShape(Rectangle())
                .onTapGesture {
                    Task { @MainActor in PlayerState.shared.dismissSettingsOverlay() }
                }
                .transition(.opacity)

            GeometryReader { geo in
                let m = Metrics(height: geo.size.height * Self.scale)
                HStack(spacing: 0) {
                    Spacer()
                    panel(m)
                        .frame(
                            // Wider on a big screen so couch-distance
                            // text isn't cramped, but capped so it
                            // never eats the whole TV.
                            width: min(geo.size.width * Self.widthFraction, m.panelMaxWidth),
                            height: geo.size.height
                        )
                }
            }
            .transition(.move(edge: .trailing))

            // The keyboard — sits above the whole panel, centered, when a
            // text field requested it. The
            // AppDelegate key monitor routes the d-pad here while
            // it's up (keyboard takes priority over the section
            // focus engine).
            #if os(tvOS)
            // The Krevon keyboard (2026-12-07): the remote drives it as
            // every other screen (SettingsRemote hands it the events).
            if playerState.keyboardVisible {
                let pin = playerState.keyboardTitle.localizedCaseInsensitiveContains("pin")
                KrevonTextEntry(title: playerState.keyboardTitle,
                                initial: playerState.keyboardBuffer,
                                numbers: pin, secure: pin,
                                done: { playerState.commitKeyboardText($0) },
                                cancel: { playerState.applyKeyboardKey(.cancel) })
                    .id(playerState.keyboardTitle)
            }
            #else
            if playerState.keyboardVisible {
                GeometryReader { geo in
                    let m = Metrics(height: geo.size.height * Self.scale)
                    ZStack {
                        Color.black.opacity(0.4).ignoresSafeArea()
                        // The Krevon keyboard: one row across the screen.
                        OnScreenKeyboard(m: m)
                            .frame(width: geo.size.width * 0.96, height: geo.size.height * 0.5)
                            .frame(maxWidth: .infinity, maxHeight: .infinity)
                    }
                }
                .transition(.opacity)
            }
            #endif
        }
        .animation(.easeOut(duration: 0.22), value: playerState.settingsOverlayVisible)
        .animation(.easeOut(duration: 0.18), value: playerState.keyboardVisible)
        .onAppear {
            // Keep PlayerState's clamp bound in sync with the actual
            // section count so the arrow monitor can't overshoot.
            playerState.settingsSectionCount = Section.offered.count
            // Capture Bluetooth permission at this calm moment (one-
            // shot, only if never asked) so boxes set up via .pkg
            // upgrades — which skipped the first-run wizard's
            // Permissions step — don't get the macOS BT prompt on
            // top of an empty scan list when they open the Bluetooth
            // section. New installs already capture it in the wizard.
            #if os(macOS)
            PermissionChecker.primeBluetoothIfUndetermined()
            #endif
        }
    }

    // MARK: - Panel

    private func panel(_ m: Metrics) -> some View {
        HStack(spacing: 0) {
            sectionRail(m)
                .frame(width: m.railWidth)
                .background(Color(red: 0.05, green: 0.07, blue: 0.12).opacity(0.97))

            sectionContent(m)
                .frame(maxWidth: .infinity, maxHeight: .infinity)
                .background(Color(red: 0.08, green: 0.10, blue: 0.16).opacity(0.97))
        }
        .clipShape(.rect(topLeadingRadius: m.cornerRadius,
                         bottomLeadingRadius: m.cornerRadius))
        .shadow(color: .black.opacity(0.5), radius: m.height * 0.022, x: -8, y: 0)
        .foregroundStyle(.white)
    }

    // MARK: - Left rail

    private func sectionRail(_ m: Metrics) -> some View {
        VStack(alignment: .leading, spacing: 0) {
            VStack(alignment: .leading, spacing: m.height * 0.005) {
                Text("Settings")
                    .font(.custom("Inter", size: m.title).weight(.semibold))
                    .foregroundStyle(.white)
                Text(Self.closeHint)
                    .font(.custom("Inter", size: m.caption))
                    .foregroundStyle(.white.opacity(0.5))
            }
            .padding(.horizontal, m.railPadX)
            .padding(.top, m.height * 0.035)
            .padding(.bottom, m.height * 0.028)

            Divider().background(Color.white.opacity(0.08))

            // Section list — scrolls the focused row into view as the
            // d-pad moves the selection.
            ScrollViewReader { proxy in
                ScrollView {
                    VStack(alignment: .leading, spacing: m.height * 0.003) {
                        ForEach(Array(Section.offered.enumerated()), id: \.element.id) { idx, section in
                            SectionRow(
                                section: section,
                                isSelected: idx == playerState.settingsSelectedIndex,
                                m: m
                            )
                            .id(idx)
                            .contentShape(Rectangle())
                            .onTapGesture {
                                // Dev-mode mouse convenience. On the TV
                                // the d-pad drives selectedIndex.
                                playerState.setSettingsSelection(idx)
                            }
                        }
                    }
                    .padding(.vertical, m.height * 0.014)
                }
                .onChange(of: playerState.settingsSelectedIndex) { _, newIdx in
                    withAnimation(.easeOut(duration: 0.15)) {
                        proxy.scrollTo(newIdx, anchor: .center)
                    }
                }
            }

            Spacer()

            VStack(alignment: .leading, spacing: 6) {
                Text(versionLine)
                    .font(.custom("Inter", size: m.caption))
                    .foregroundStyle(.white.opacity(0.4))
            }
            .padding(.horizontal, m.railPadX)
            .padding(.bottom, m.height * 0.028)
        }
    }

    #if os(tvOS)
    /// tvOS lays out a 4K TV in 1920 × 1080 points: sized from the
    /// points alone the panel came out half the size the Mac shows on
    /// the same TV (it lays out in pixels). Scaled up for the couch,
    /// and wider so the bigger rows still fit.
    private static let scale: CGFloat = 1.5
    private static let widthFraction: CGFloat = 0.66
    private static let closeHint = "Back to close"
    #else
    private static let scale: CGFloat = 1
    private static let widthFraction: CGFloat = 0.42
    private static let closeHint = "Menu to close"
    #endif

    private var versionLine: String {
        let v = Bundle.main.infoDictionary?["CFBundleShortVersionString"] as? String ?? "?"
        return "Krevon Player \(v)"
    }

    // MARK: - Right content pane

    private func sectionContent(_ m: Metrics) -> some View {
        // Fixed title header + a section body that owns its OWN
        // scrolling (SettingsRowList) so long lists keep the focused
        // row visible. No outer ScrollView (would nest).
        VStack(alignment: .leading, spacing: m.height * 0.024) {
            Text(selectedSection.label)
                .font(.custom("Inter", size: m.heading).weight(.semibold))
                .foregroundStyle(.white)
                .padding(.top, m.height * 0.04)

            switch selectedSection {
            case .thisPlayer:
                ThisPlayerSectionView(m: m)
            case .channels:
                ChannelsSectionView(m: m)
            case .playback:
                PlaybackSectionView(m: m)
            case .diagnostics:
                DiagnosticsSectionView(m: m)
            case .remote:
                RemoteSectionView(m: m)
            #if os(macOS)
            case .bluetooth:
                BluetoothSectionView(m: m)
            case .cores:
                CoresSectionView(m: m)
            case .softwareUpdate:
                SoftwareUpdateSectionView(m: m)
            #else
            case .bluetooth, .cores, .softwareUpdate:
                EmptyView()   // not offered on a TV (Section.offered)
            #endif
            case .acknowledgements:
                AcknowledgementsSectionView(m: m)
            }
        }
        .padding(.horizontal, m.contentPadX)
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
        // Reset content focus + published row count whenever the
        // section changes so a section with no actionable rows can't
        // inherit a stale focus index from the previous one.
        .id(selectedSection.id)
    }

    private func placeholderCard(_ m: Metrics) -> some View {
        VStack(alignment: .leading, spacing: m.height * 0.016) {
            Text("Coming in a later milestone.")
                .font(.custom("Inter", size: m.body).weight(.medium))
                .foregroundStyle(.white.opacity(0.8))
            Text(selectedSection.previewBlurb)
                .font(.custom("Inter", size: m.bodySmall))
                .foregroundStyle(.white.opacity(0.55))
                .fixedSize(horizontal: false, vertical: true)
        }
        .padding(m.height * 0.024)
        .background(Color.white.opacity(0.04))
        .clipShape(.rect(cornerRadius: m.cornerRadius * 0.65))
        .onAppear {
            // Pure-info placeholder → no actionable rows; make sure a
            // prior section's count doesn't linger and let the d-pad
            // "enter content" into an empty pane.
            PlayerState.shared.settingsContentRowCount = 0
        }
    }
}

// MARK: - Metrics (height-scaled typography + spacing)

extension SettingsOverlay {
    /// All sizes are fractions of the rendered panel height so the
    /// overlay reads the same angular size on a 1080p dev MacBook and
    /// a 2160p living-room TV. Same approach as the existing Krevon
    /// overlays (InfoBannerView etc.). Tuned so a 1080 window gives
    /// ~comfortable desktop sizes and a 2160 TV roughly doubles them.
    struct Metrics {
        let height: CGFloat

        var title: CGFloat       { clamp(height * 0.026, 18, 64) }   // "Settings"
        var heading: CGFloat     { clamp(height * 0.032, 22, 80) }   // section title
        var body: CGFloat        { clamp(height * 0.020, 15, 48) }
        var bodySmall: CGFloat   { clamp(height * 0.0175, 13, 42) }
        var rowLabel: CGFloat    { clamp(height * 0.0205, 15, 50) }
        var caption: CGFloat     { clamp(height * 0.013, 10, 30) }
        var icon: CGFloat        { clamp(height * 0.021, 15, 52) }

        var railWidth: CGFloat   { clamp(height * 0.30, 180, 520) }
        var panelMaxWidth: CGFloat { clamp(height * 0.95, 560, 1500) }
        var railPadX: CGFloat    { height * 0.018 }
        var contentPadX: CGFloat { height * 0.026 }
        var rowPadX: CGFloat     { height * 0.018 }
        var rowPadY: CGFloat     { height * 0.0125 }
        var cornerRadius: CGFloat { clamp(height * 0.016, 12, 40) }
        var accentBar: CGFloat   { clamp(height * 0.003, 3, 8) }

        private func clamp(_ v: CGFloat, _ lo: CGFloat, _ hi: CGFloat) -> CGFloat {
            min(hi, max(lo, v))
        }
    }
}

// MARK: - Section model

extension SettingsOverlay {
    enum Section: String, CaseIterable, Identifiable {
        case thisPlayer
        case channels
        case playback
        case bluetooth
        case cores
        case remote
        case diagnostics
        case softwareUpdate
        case acknowledgements

        var id: String { rawValue }

        /// The sections this player shows, in order. A TV (tvOS) has no
        /// Bluetooth pairing of its own to drive (the Apple TV's own
        /// Settings does it), no emulator cores (games aren't offered
        /// there) and updates through the App Store.
        static var offered: [Section] {
            #if os(macOS)
            allCases
            #else
            [.thisPlayer, .channels, .playback, .remote, .diagnostics, .acknowledgements]
            #endif
        }

        var label: String {
            switch self {
            case .thisPlayer:     return "This Player"
            case .channels:       return "Channels"
            case .playback:       return "Playback"
            case .bluetooth:      return "Bluetooth"
            case .cores:          return "Emulator Cores"
            case .remote:         return "Remote"
            case .diagnostics:    return "Diagnostics"
            case .softwareUpdate: return "Software Update"
            case .acknowledgements: return "Acknowledgements"
            }
        }

        var symbol: String {
            switch self {
            case .thisPlayer:     return "tv.inset.filled"
            case .channels:       return "list.number"
            case .playback:       return "play.rectangle"
            case .bluetooth:      return "dot.radiowaves.left.and.right"
            case .cores:          return "gamecontroller"
            case .remote:         return "av.remote"
            case .diagnostics:    return "stethoscope"
            case .softwareUpdate: return "arrow.down.circle"
            case .acknowledgements: return "doc.text"
            }
        }

        var previewBlurb: String {
            switch self {
            case .thisPlayer:
                return "Bonjour name, kiosk mode, launch at login, media auth secret status. Today's SwiftUI Settings sheet, ported TV-native."
            case .channels:
                return "Show / hide channels on this box. Currently lives on the player web portal at /static/player_channels.html; M3 moves it here."
            case .playback:
                return "Default audio output device, subtitle preferences, audio track defaults. New section — uses libmpv property reads."
            case .bluetooth:
                return "Pair and unpair Bluetooth devices — game controllers, AirPods, speakers, BLE keyboards. In-app via IOBluetooth + CoreBluetooth, no System Settings trip."
            case .cores:
                return "Install / reinstall libretro cores for the games library. Buttons-only, lifts from current SwiftUI sheet."
            case .remote:
                return "How a TV remote or keyboard controls this player, and what its Menu button does."
            case .diagnostics:
                return "Master reachability, last sync time, app version, manual Sync Now button."
            case .softwareUpdate:
                return "Check for updates and install, all from the remote. Backed by Sparkle. Update available → press Install → app relaunches."
            case .acknowledgements:
                return "Third-party notices and licence texts for the software Krevon Player includes."
            }
        }
    }

    private struct SectionRow: View {
        let section: Section
        let isSelected: Bool
        let m: Metrics

        var body: some View {
            HStack(spacing: m.height * 0.013) {
                Image(systemName: section.symbol)
                    .font(.system(size: m.icon, weight: .medium))
                    .frame(width: m.icon * 1.4)
                    .foregroundStyle(isSelected ? .white : .white.opacity(0.55))
                Text(section.label)
                    .font(.custom("Inter", size: m.rowLabel)
                        .weight(isSelected ? .semibold : .regular))
                    .foregroundStyle(isSelected ? .white : .white.opacity(0.75))
            }
            .padding(.horizontal, m.rowPadX)
            .padding(.vertical, m.rowPadY)
            .frame(maxWidth: .infinity, alignment: .leading)
            .background(
                Rectangle().fill(Color.white.opacity(isSelected ? 0.10 : 0))
            )
            .overlay(alignment: .leading) {
                Rectangle()
                    .fill(Color(red: 0.27, green: 0.6, blue: 1.0))
                    .frame(width: m.accentBar)
                    .opacity(isSelected ? 1 : 0)
            }
        }
    }
}

#Preview {
    SettingsOverlay()
        .frame(width: 1920, height: 1080)
        .background(Color.gray)
}
