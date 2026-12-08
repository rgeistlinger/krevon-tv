//
//  SettingsSections.swift
//  KrevonPlayer
//
//  M3a section content for the on-TV Settings overlay: Diagnostics,
//  Emulator Cores, Remote. (This Player / Playback → M3b; Channels →
//  M3c; Bluetooth / Software Update → M4. Those keep the placeholder
//  card from SettingsOverlay for now.)
//
//  Focus model recap (state in PlayerState):
//    - .rail zone: ▲▼ moves the section list, ▶/OK enters content
//    - .content zone: ▲▼ moves between ACTIONABLE rows, ◀ back to
//      rail, OK fires the focused row's action
//  Info-only rows render but are skipped by the focus index. Each
//  section publishes its actionable-row count to PlayerState so the
//  AppDelegate key monitor's clamp is correct, and observes
//  settingsActivateTick to run the focused row's action.
//
//  All sizing flows through SettingsOverlay.Metrics so these panes
//  stay couch-readable on a 4K screen (M2 typography pass).
//

import SwiftUI
import Combine     // Timer.publish().autoconnect() for the BT permission re-check
#if os(macOS)
import CoreAudio   // AudioDeviceID for the Playback section's device picker
#endif

// MARK: - Row model

/// One row in a section's content pane. `action == nil` → info-only
/// (renders, not focusable). Otherwise it's an actionable row the
/// d-pad can land on and OK fires.
struct SettingsRowSpec: Identifiable {
    let id: String
    let title: String
    var status: String
    var isBusy: Bool = false
    let action: (() -> Void)?

    var isActionable: Bool { action != nil }
}

// MARK: - Reusable row list with focus + activation

/// Renders `[SettingsRowSpec]` with the M2/M3 focus engine wired in:
/// publishes the actionable-row count to PlayerState, highlights the
/// focused actionable row when the content zone is active, and runs
/// the focused row's action when OK is pressed (observed via the
/// settingsActivateTick).
struct SettingsRowList: View {
    let rows: [SettingsRowSpec]
    let m: SettingsOverlay.Metrics

    @State private var playerState = PlayerState.shared

    /// Indices into `rows` that are actionable (focusable).
    private var actionableIndices: [Int] {
        rows.enumerated().compactMap { $0.element.isActionable ? $0.offset : nil }
    }

    var body: some View {
        list
            .onAppear { publishCount() }
            .onChange(of: rows.count) { _, _ in publishCount() }
            .onChange(of: playerState.settingsActivateTick) { _, _ in
                fireFocusedActionIfAny()
            }
    }

    private var rowStack: some View {
        VStack(alignment: .leading, spacing: m.height * 0.012) {
            ForEach(Array(rows.enumerated()), id: \.element.id) { idx, row in
                rowView(idx: idx, row: row)
                    .id("row-\(idx)")
                    #if os(tvOS)
                    .background(GeometryReader { g in
                        Color.clear.preference(key: RowFrames.self,
                                               value: [idx: g.frame(in: .named("settingsRows"))])
                    })
                    #endif
            }
        }
        .padding(.bottom, m.height * 0.03)
    }

    #if os(tvOS)
    /// The Apple TV: the rows move themselves so the focused one stays in
    /// view. A ScrollView there never scrolled to it (nothing in it takes
    /// tvOS focus; the remote drives the rows): Channels ran off the
    /// bottom after channel 7 (2026-12-06).
    @State private var rowFrames: [Int: CGRect] = [:]
    @State private var shift: CGFloat = 0

    private var list: some View {
        GeometryReader { geo in
            rowStack
                .frame(width: geo.size.width, alignment: .topLeading)
                .fixedSize(horizontal: false, vertical: true)
                .coordinateSpace(.named("settingsRows"))
                .offset(y: -shift)
                .onPreferenceChange(RowFrames.self) { frames in
                    rowFrames = frames
                    follow(height: geo.size.height, animated: false)
                }
                .onChange(of: playerState.settingsContentIndex) { _, _ in
                    follow(height: geo.size.height, animated: true)
                }
                .onChange(of: playerState.settingsFocusZone) { _, _ in
                    follow(height: geo.size.height, animated: true)
                }
        }
        .clipped()
    }

    /// Just enough movement to show the focused row with a margin; back
    /// to the top when the focus leaves the rows.
    private func follow(height: CGFloat, animated: Bool) {
        var target = shift
        let pos = playerState.settingsContentIndex
        if playerState.settingsFocusZone != .content {
            target = 0
        } else if pos >= 0, pos < actionableIndices.count,
                  let f = rowFrames[actionableIndices[pos]] {
            let margin = m.height * 0.03
            if f.maxY + margin > target + height { target = f.maxY + margin - height }
            if f.minY - margin < target { target = f.minY - margin }
            target = max(0, target)
        }
        guard target != shift else { return }
        if animated {
            withAnimation(.easeOut(duration: 0.15)) { shift = target }
        } else {
            shift = target
        }
    }
    #else
    // Own ScrollView + Reader so long lists (e.g. Channels) keep the
    // d-pad-focused row visible. sectionContent no longer wraps us in a
    // ScrollView (would nest).
    private var list: some View {
        ScrollViewReader { proxy in
            ScrollView { rowStack }
                .onChange(of: playerState.settingsContentIndex) { _, newPos in
                    guard playerState.settingsFocusZone == .content,
                          newPos >= 0, newPos < actionableIndices.count else { return }
                    withAnimation(.easeOut(duration: 0.15)) {
                        proxy.scrollTo("row-\(actionableIndices[newPos])",
                                       anchor: .center)
                    }
                }
        }
    }
    #endif

    private func publishCount() {
        playerState.settingsContentRowCount = actionableIndices.count
    }

    private func fireFocusedActionIfAny() {
        guard playerState.settingsFocusZone == .content else { return }
        let focused = playerState.settingsContentIndex
        guard focused >= 0, focused < actionableIndices.count else { return }
        let rowIdx = actionableIndices[focused]
        rows[rowIdx].action?()
    }

    /// Is this row the currently-focused actionable row?
    private func isFocused(_ idx: Int) -> Bool {
        // A phone is touched, not steered: no focus ring left on the row
        // that was tapped.
        if Self.touchOnly { return false }
        guard playerState.settingsFocusZone == .content else { return false }
        guard let pos = actionableIndices.firstIndex(of: idx) else { return false }
        return pos == playerState.settingsContentIndex
    }

    #if os(iOS)
    private static let touchOnly = true
    #else
    private static let touchOnly = false
    #endif

    /// The hints say "press OK" for a remote; on the phone it's a tap.
    static func spoken(_ status: String) -> String {
        #if os(iOS)
        status.replacingOccurrences(of: "press OK to ", with: "tap to ")
            .replacingOccurrences(of: "— OK to ", with: "— tap to ")
            .replacingOccurrences(of: "(OK to ", with: "(tap to ")
            .replacingOccurrences(of: "OK to use", with: "Tap to use")
        #else
        status
        #endif
    }

    @ViewBuilder
    private func rowView(idx: Int, row: SettingsRowSpec) -> some View {
        let focused = isFocused(idx)
        HStack(spacing: m.height * 0.016) {
            VStack(alignment: .leading, spacing: m.height * 0.004) {
                Text(row.title)
                    .font(.custom("Inter", size: m.body)
                        .weight(row.isActionable ? .semibold : .regular))
                    .foregroundStyle(.white.opacity(row.isActionable ? 1 : 0.85))
                Text(Self.spoken(row.status))
                    .font(.custom("Inter", size: m.bodySmall))
                    .foregroundStyle(.white.opacity(0.55))
                    .fixedSize(horizontal: false, vertical: true)
            }
            Spacer(minLength: 0)
            if row.isBusy {
                ProgressView()
                    .controlSize(.small)
                    .tint(.white)
            } else if row.isActionable {
                Image(systemName: "chevron.right")
                    .font(.system(size: m.bodySmall, weight: .semibold))
                    .foregroundStyle(.white.opacity(focused ? 0.9 : 0.35))
            }
        }
        .padding(.horizontal, m.height * 0.020)
        .padding(.vertical, m.height * 0.016)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(
            RoundedRectangle(cornerRadius: m.cornerRadius * 0.55)
                .fill(Color.white.opacity(focused ? 0.12 : (row.isActionable ? 0.05 : 0.02)))
        )
        .overlay(
            RoundedRectangle(cornerRadius: m.cornerRadius * 0.55)
                .stroke(Color(red: 0.27, green: 0.6, blue: 1.0),
                        lineWidth: focused ? m.accentBar * 0.6 : 0)
        )
        .contentShape(Rectangle())
        .onTapGesture {
            // Dev-mode mouse convenience: focus + fire.
            if let pos = actionableIndices.firstIndex(of: idx) {
                playerState.focusSettingsContentRow(pos)
                row.action?()
            }
        }
    }
}

#if os(tvOS)
/// Each settings row's frame in its list (SettingsRowList on the Apple TV).
private struct RowFrames: PreferenceKey {
    static let defaultValue: [Int: CGRect] = [:]
    static func reduce(value: inout [Int: CGRect], nextValue: () -> [Int: CGRect]) {
        value.merge(nextValue()) { $1 }
    }
}
#endif

// MARK: - Sync status (shared so This Player drives it + Diagnostics shows it)

/// Single source of truth for the "Sync now" action + its "Last sync"
/// result. Sync now lives in This Player (you sync FROM the server, so
/// it sits next to Server — unified with the Linux/Windows player); the
/// Last sync row in Diagnostics reads the same state. @Observable so both
/// SwiftUI section views update live.
@Observable
final class SyncStatus {
    static let shared = SyncStatus()
    private init() {}

    var isSyncing = false
    var lastSummary = "Not synced this session"

    func run() {
        guard !isSyncing else { return }
        isSyncing = true
        lastSummary = "Syncing…"
        Task {
            let result = await MasterSync.syncAll()
            await MasterReachability.shared.probeNow()
            await MainActor.run {
                isSyncing = false
                if result.ok {
                    let n = result.confs.added.count + result.confs.updated.count
                          + result.runtimeAssets.added.count
                          + result.runtimeAssets.updated.count
                    lastSummary = "OK · \(n) file(s) changed · \(result.durationMs) ms"
                } else {
                    let err = result.dbError
                        ?? result.confs.errors.first
                        ?? "see logs"
                    lastSummary = "Failed · \(err)"
                }
            }
        }
    }
}

// MARK: - Diagnostics

struct DiagnosticsSectionView: View {
    let m: SettingsOverlay.Metrics

    @State private var reach = MasterReachability.shared
    @State private var sync = SyncStatus.shared

    private var versionString: String {
        let v = Bundle.main.infoDictionary?["CFBundleShortVersionString"] as? String ?? "?"
        let b = Bundle.main.infoDictionary?["CFBundleVersion"] as? String ?? "?"
        return "v\(v) (build \(b))"
    }

    private var reachStatus: String {
        switch reach.isReachable {
        case .some(true):  return "Reachable"
        case .some(false): return "Unreachable"
        case .none:        return "Checking…"
        }
    }

    private var lastCheckedStatus: String {
        guard let d = reach.lastChecked else { return "—" }
        let f = RelativeDateTimeFormatter()
        f.unitsStyle = .full
        return f.localizedString(for: d, relativeTo: Date())
    }

    private var rows: [SettingsRowSpec] {
        [
            SettingsRowSpec(id: "master", title: "Master server",
                            status: "\(reachStatus) · checked \(lastCheckedStatus)",
                            action: nil),
            SettingsRowSpec(id: "lastsync", title: "Last sync",
                            status: sync.lastSummary, action: nil),
            SettingsRowSpec(id: "version", title: "App version",
                            status: versionString, action: nil),
        ]
    }

    var body: some View {
        SettingsRowList(rows: rows, m: m)
            .onAppear { Task { await reach.probeNow() } }
    }
}

#if os(macOS)
// MARK: - Emulator Cores

struct CoresSectionView: View {
    let m: SettingsOverlay.Metrics

    /// id → display state. Mirrors the SwiftUI Settings sheet model
    /// but local to this view.
    @State private var states: [String: CoreState] = [:]

    enum CoreState: Equatable {
        case notInstalled, installing, installed, failed(String)
    }

    private func state(_ spec: LibretroCoreSpec) -> CoreState {
        if let s = states[spec.id] { return s }
        return CoreInstaller.isInstalled(spec) ? .installed : .notInstalled
    }

    private func statusText(_ spec: LibretroCoreSpec) -> String {
        switch state(spec) {
        case .notInstalled:      return "Not installed — press OK to install"
        case .installing:        return "Installing…"
        case .installed:         return "Installed"
        case .failed(let msg):   return "Install failed: \(msg)"
        }
    }

    private var rows: [SettingsRowSpec] {
        CoreInstaller.supported.map { spec in
            let st = state(spec)
            let busy = st == .installing
            let actionTitle: String
            switch st {
            case .installed:  actionTitle = "\(spec.displayName) — Reinstall"
            default:          actionTitle = spec.displayName
            }
            return SettingsRowSpec(
                id: spec.id,
                title: actionTitle,
                status: statusText(spec),
                isBusy: busy,
                action: busy ? nil : { install(spec) }
            )
        }
    }

    var body: some View {
        SettingsRowList(rows: rows, m: m)
    }

    private func install(_ spec: LibretroCoreSpec) {
        states[spec.id] = .installing
        Task {
            do {
                _ = try await CoreInstaller.install(spec)
                await MainActor.run { states[spec.id] = .installed }
            } catch {
                await MainActor.run {
                    states[spec.id] = .failed(error.localizedDescription)
                }
            }
        }
    }
}

#endif

// MARK: - Remote

struct RemoteSectionView: View {
    let m: SettingsOverlay.Metrics
    #if os(tvOS)
    @State private var sofabaton = KeyboardRemote.buttonsOn
    #endif

    // The app handles the remote's keystrokes itself (RemoteKeyHandler,
    // always on). This section just reports that, mirroring the Linux
    // player's Remote section.
    private var rows: [SettingsRowSpec] {
        #if os(tvOS)
        // The Siri Remote (tvOS): what each press does on this TV. First,
        // the one choice: is the Bluetooth keyboard here a Sofabaton?
        [
            SettingsRowSpec(
                id: "sofabaton", title: "Sofabaton",
                status: sofabaton
                    ? "On — its buttons work everywhere: Guide, channels, numbers, colours (a keyboard's letters can't type)"
                    : "Off — a Bluetooth keyboard types in search and names; Page Up / Down change channel",
                action: {
                    sofabaton.toggle()
                    KeyboardRemote.buttonsOn = sofabaton
                }),
            SettingsRowSpec(
                id: "surf", title: "Change channel",
                status: "Click ▲ or ▼ on live channels; hold ▲ or ▼ on any channel",
                action: nil),
            SettingsRowSpec(
                id: "prev", title: "Previous channel",
                status: "Hold ◀ (not during an episode or a movie, where ◀ ▶ skip)",
                action: nil),
            SettingsRowSpec(
                id: "guide", title: "Guide",
                status: "Hold ▶; on the Guide, click to choose a channel",
                action: nil),
            SettingsRowSpec(
                id: "subs", title: "Subtitles",
                status: "Swipe up while watching: off, then each language the show has",
                action: nil),
            SettingsRowSpec(
                id: "info", title: "What's on",
                status: "Swipe down or click while watching",
                action: nil),
            SettingsRowSpec(
                id: "menus", title: "Interactive channels",
                status: "On TV Shows, PPV, Music and Studio, swipes and clicks move in the menu",
                action: nil),
            SettingsRowSpec(
                id: "settings", title: "Settings",
                status: "Hold the centre button for a second, on any channel",
                action: nil),
            SettingsRowSpec(
                id: "back", title: "Back",
                status: "Steps out a level; closes Settings",
                action: nil),
        ]
        #else
        [
            SettingsRowSpec(
                id: "physical-remote", title: "Remote and keyboard",
                status: "Always on — a Sofabaton remote or a keyboard controls the player",
                action: nil),
            SettingsRowSpec(
                id: "menu-button", title: "Menu button",
                status: "Sends ‘c’ → opens this Settings overlay",
                action: nil),
        ]
        #endif
    }

    var body: some View {
        SettingsRowList(rows: rows, m: m)
    }
}

// MARK: - This Player

struct ThisPlayerSectionView: View {
    let m: SettingsOverlay.Metrics

    @State private var playerState = PlayerState.shared
    @State private var sync = SyncStatus.shared
    @State private var name: String = SettingsStore.shared.current.bonjourName
    @State private var kiosk: Bool = SettingsStore.shared.current.kioskMode
    @State private var launchAtLogin: Bool = SettingsStore.shared.current.launchAtLogin

    /// Which field the on-screen keyboard is currently editing, so
    /// the shared keyboardCommitTick is routed to the right setter.
    private enum EditingField { case name, server }
    @State private var editingField: EditingField?

    /// Bonjour-or-manual server picker (parity with the Linux
    /// player). When active the section renders a discovered-server
    /// list in place of the normal rows.
    @State private var serverPicking = false
    @State private var browser = BonjourBrowser()
    /// The TV app's word on a server switch in progress (tvOS).
    @State private var switchNotice: String?

    private var serverDisplay: String {
        if let u = SettingsStore.shared.current.masterURL, !u.isEmpty { return u }
        return "Bonjour auto-discovery"
    }

    private var mediaAuthStatus: String {
        SettingsStore.shared.current.cachedMediaSecret.isEmpty
            ? "Not linked — run setup or sync"
            : "Linked to server"
    }

    /// Discovered instances that are actually servers. Players
    /// advertise the same `_krevon._tcp` service with role=player;
    /// keep only master/standalone (or nil = older master that
    /// doesn't publish a role — mirrors the server-side fallback).
    private var discoveredServers: [DiscoveredMaster] {
        browser.discovered
            .filter { d in
                let r = (d.role ?? "").lowercased()
                return r.isEmpty || r == "master" || r == "standalone"
            }
            .sorted { $0.name.lowercased() < $1.name.lowercased() }
    }

    private var rows: [SettingsRowSpec] {
        serverPicking ? serverPickerRows : normalRows
    }

    private var normalRows: [SettingsRowSpec] {
        [
            SettingsRowSpec(
                id: "name", title: "Player name",
                status: "\(name)  ·  press OK to edit",
                action: {
                    editingField = .name
                    playerState.presentKeyboard(title: "Player name",
                                                initial: name)
                }),
            SettingsRowSpec(
                id: "server", title: "Server",
                status: switchNotice.map { "\(serverDisplay)  ·  \($0)" }
                    ?? "\(serverDisplay)  ·  press OK to change",
                action: { openServerPicker() }),
            // Sync now sits right under Server (you sync FROM the server)
            // — unified with the Linux/Windows player. Last sync result
            // shows in Diagnostics; both read SyncStatus.shared.
            SettingsRowSpec(
                id: "syncnow", title: "Sync now",
                status: sync.isSyncing ? "Syncing…"
                    : "Pull latest channels + assets from master",
                isBusy: sync.isSyncing,
                action: sync.isSyncing ? nil : { SyncStatus.shared.run() }),
            SettingsRowSpec(id: "mediaauth", title: "Media auth",
                            status: mediaAuthStatus, action: nil),
            // Where to reach this player: the local network, and Tailscale
            // when it's up (2026-12-07).
            SettingsRowSpec(id: "address", title: "Address",
                            status: NetAddresses.describe(), action: nil),
        ] + desktopRows
    }

    /// Kiosk and launch-at-login are about a Mac; a TV app has neither.
    private var desktopRows: [SettingsRowSpec] {
        #if os(macOS)
        [
            SettingsRowSpec(
                id: "kiosk", title: "Kiosk mode",
                status: kiosk ? "On — fullscreen, no menu bar (restart to apply)"
                              : "Off — windowed",
                action: { toggleKiosk() }),
            SettingsRowSpec(
                id: "launch", title: "Launch at login",
                status: launchAtLogin ? "On" : "Off",
                action: { toggleLaunch() }),
        ]
        #else
        []
        #endif
    }

    private var serverPickerRows: [SettingsRowSpec] {
        var out: [SettingsRowSpec] = [
            SettingsRowSpec(
                id: "sp-head", title: "Choose a server",
                status: serverDisplay == "Bonjour auto-discovery"
                    ? "No server set" : "Currently: \(serverDisplay)",
                action: nil),
        ]
        if browser.isBrowsing && discoveredServers.isEmpty {
            out.append(SettingsRowSpec(
                id: "sp-scanning", title: "Scanning…",
                status: "Looking for Krevon servers on the network",
                action: nil))
        } else if discoveredServers.isEmpty {
            out.append(SettingsRowSpec(
                id: "sp-none", title: "No servers found",
                status: "Rescan, or type the address",
                action: nil))
        } else {
            for d in discoveredServers {
                let cur = (SettingsStore.shared.current.masterURL ?? "")
                out.append(SettingsRowSpec(
                    id: "sp-\(d.url)", title: d.name,
                    status: d.url + (d.url == cur ? "  ·  current" : "")
                        + (d.role.map { "  ·  \($0)" } ?? ""),
                    action: { pickDiscovered(d) }))
            }
        }
        out.append(SettingsRowSpec(
            id: "sp-manual", title: "Type address manually",
            status: "Open the on-screen keyboard",
            action: { manualServerEntry() }))
        out.append(SettingsRowSpec(
            id: "sp-rescan", title: "Rescan",
            status: "Search the network again",
            action: { browser.stop(); browser.start()
                      playerState.resetSettingsContentFocus() }))
        out.append(SettingsRowSpec(
            id: "sp-cancel", title: "Cancel",
            status: "Keep the current server",
            action: { closeServerPicker() }))
        return out
    }

    private func openServerPicker() {
        serverPicking = true
        browser.start()
        playerState.resetSettingsContentFocus()
    }

    private func closeServerPicker() {
        serverPicking = false
        browser.stop()
        playerState.resetSettingsContentFocus()
    }

    private func pickDiscovered(_ d: DiscoveredMaster) {
        setServer(d.url)
        closeServerPicker()
    }

    private func manualServerEntry() {
        serverPicking = false
        browser.stop()
        editingField = .server
        let cur = SettingsStore.shared.current.masterURL ?? ""
        playerState.presentKeyboard(title: "Server address",
                                    initial: cur)
    }

    var body: some View {
        SettingsRowList(rows: rows, m: m)
            .onDisappear { browser.stop() }
            // Apply the keyboard result when the user presses Done.
            .onChange(of: playerState.keyboardCommitTick) { _, _ in
                let typed = playerState.keyboardBuffer
                    .trimmingCharacters(in: .whitespacesAndNewlines)
                switch editingField {
                case .name:
                    setName(typed)
                case .server:
                    setServer(typed)
                case .none:
                    break
                }
                editingField = nil
            }
            .onChange(of: playerState.keyboardCancelTick) { _, _ in
                editingField = nil
            }
            .onReceive(NotificationCenter.default.publisher(for: .krevonServerSwitchNotice)) { note in
                switchNotice = note.object as? String
            }
    }

    private func setName(_ newName: String) {
        let clean = newName.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !clean.isEmpty, clean != name else { return }
        do {
            try SettingsStore.shared.update { $0.bonjourName = clean }
            name = SettingsStore.shared.current.bonjourName
            // The Mac re-advertises; the Apple TV renames its service too
            // (PlayerService), so remotes see the new name at once.
            NotificationCenter.default.post(name: .krevonBonjourNameChanged,
                                            object: nil)
        } catch {
            NSLog("%@", "[settings] failed to save bonjour name: \(error)")
        }
    }

    private func setServer(_ raw: String) {
        let clean = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        #if os(tvOS)
        // The TV app owns its server (it pairs with it and syncs it
        // before showing anything): it checks the address and switches.
        guard !clean.isEmpty else { return }
        NotificationCenter.default.post(name: .krevonServerChosen, object: clean)
        return
        #else
        do {
            try SettingsStore.shared.update {
                // Empty → clear the override and fall back to Bonjour
                // auto-discovery (the design's primary path).
                $0.masterURL = clean.isEmpty ? nil : clean
            }
        } catch {
            NSLog("%@", "[settings] failed to save server URL: \(error)")
        }
        #endif
    }

    #if os(macOS)
    private func toggleKiosk() {
        let newVal = !kiosk
        do {
            try SettingsStore.shared.update { $0.kioskMode = newVal }
            kiosk = newVal
        } catch {
            NSLog("%@", "[settings] failed to save kiosk: \(error)")
        }
    }

    private func toggleLaunch() {
        let newVal = !launchAtLogin
        do {
            try SettingsStore.shared.update { $0.launchAtLogin = newVal }
            launchAtLogin = newVal
            LaunchAtLogin.syncRegistration()
        } catch {
            NSLog("%@", "[settings] failed to save launchAtLogin: \(error)")
        }
    }
    #endif
}

extension Notification.Name {
    /// A server address picked or typed in Settings → This Player, for
    /// the TV app (tvOS) to check and switch to. Object: the address.
    static let krevonServerChosen = Notification.Name("krevonServerChosen")
    /// The TV app's answer: checking, or why it didn't switch. Object: the text.
    static let krevonServerSwitchNotice = Notification.Name("krevonServerSwitchNotice")
}

// MARK: - Channels (per-box show / hide)

/// Per-PLAYER channel visibility — mirrors the web portal page
/// /static/player_channels.html (which stays for now, as of
/// 2026-05-15) but driven from the couch. Toggling a channel adds /
/// removes it from Settings.disabledChannels; PlaybackController
/// reads that live on every channel-up/down so a hidden channel is
/// skipped without an app restart.
struct ChannelsSectionView: View {
    let m: SettingsOverlay.Metrics

    @State private var playerState = PlayerState.shared
    @State private var stations: [Station] = []
    @State private var disabled: Set<Int> = Set(SettingsStore.shared.current.disabledChannels)
    @State private var loadError: String?
    /// Whether the channel list is editable this overlay session.
    /// True when no channel-lock PIN is configured; otherwise the
    /// operator must enter the PIN once per overlay open.
    @State private var unlocked: Bool =
        SettingsStore.shared.current.channelLockPin.isEmpty
    @State private var pinMessage: String = ""
    /// What the on-screen keyboard is editing: verify an existing PIN
    /// to unlock, or set/change the PIN itself.
    private enum PinTask { case unlock, setPin }
    @State private var pinTask: PinTask?

    private var pinConfigured: Bool {
        !SettingsStore.shared.current.channelLockPin.isEmpty
    }

    private var rows: [SettingsRowSpec] {
        if let err = loadError {
            return [SettingsRowSpec(id: "err", title: "Couldn't load channels",
                                    status: err, action: nil)]
        }
        // PIN gate — a kid can't open this section and un-hide a
        // channel an adult locked. Hidden channels are blocked from
        // tuning regardless; this protects the CONFIG itself.
        if !unlocked {
            return [
                SettingsRowSpec(
                    id: "locked", title: "Channel visibility is locked",
                    status: pinMessage.isEmpty
                        ? "Enter the channel-lock PIN to change which channels are hidden"
                        : pinMessage,
                    action: nil),
                SettingsRowSpec(
                    id: "enterpin", title: "Enter PIN",
                    status: "Opens the on-screen keypad",
                    action: {
                        pinTask = .unlock
                        playerState.presentKeyboard(
                            title: "Channel-lock PIN", initial: "")
                    }),
            ]
        }
        if stations.isEmpty {
            return [SettingsRowSpec(id: "empty", title: "No channels yet",
                                    status: "Sync from the server first (Diagnostics → Sync now)",
                                    action: nil)]
        }
        var out = stations.map { st -> SettingsRowSpec in
            let hidden = disabled.contains(st.channelNumber)
            return SettingsRowSpec(
                id: "ch-\(st.channelNumber)",
                title: "\(st.channelNumber) — \(st.networkName)",
                status: hidden ? "Hidden on this player — OK to show"
                               : "Visible — OK to hide",
                action: { toggle(st.channelNumber) })
        }
        // Set / change / clear the channel-lock PIN itself. Only
        // reachable once unlocked (or when none is set yet), so a
        // kid can't change the PIN without knowing the current one.
        out.append(SettingsRowSpec(
            id: "setpin",
            title: pinConfigured ? "Change channel-lock PIN"
                                 : "Set a channel-lock PIN",
            status: pinConfigured
                ? "Currently protected — OK to change or clear"
                : "Optional — locks this page so it can't be changed without the PIN",
            action: {
                pinTask = .setPin
                playerState.presentKeyboard(
                    title: pinConfigured ? "New PIN (blank clears)"
                                         : "New channel-lock PIN",
                    initial: "")
            }))
        return out
    }

    var body: some View {
        SettingsRowList(rows: rows, m: m)
            .onAppear(perform: load)
            .onChange(of: playerState.keyboardCommitTick) { _, _ in
                let typed = playerState.keyboardBuffer
                    .trimmingCharacters(in: .whitespacesAndNewlines)
                switch pinTask {
                case .unlock:
                    if !typed.isEmpty
                        && krevonConstantTimeEqual(
                            typed, SettingsStore.shared.current.channelLockPin) {
                        unlocked = true
                        pinMessage = ""
                    } else {
                        pinMessage = "Incorrect PIN — try again"
                    }
                case .setPin:
                    do {
                        try SettingsStore.shared.update {
                            $0.channelLockPin = typed
                        }
                        // Setting/clearing leaves the section unlocked
                        // for this session (you just proved control).
                        unlocked = true
                        pinMessage = typed.isEmpty
                            ? "PIN cleared — page is open"
                            : "PIN updated"
                    } catch {
                        pinMessage = "Couldn't save PIN"
                    }
                case .none:
                    break
                }
                pinTask = nil
            }
            .onChange(of: playerState.keyboardCancelTick) { _, _ in
                pinTask = nil
            }
    }

    private func load() {
        do {
            // Exclude master-side hidden stations — those are hidden
            // for everyone by station config, not a per-box choice.
            // Nor channels this player doesn't offer at all (on an
            // Apple TV: Games).
            stations = try StationsCatalog.all().filter {
                !$0.isHidden && PlaybackController.offeredHere($0)
            }
            disabled = Set(SettingsStore.shared.current.disabledChannels)
            loadError = nil
        } catch {
            loadError = error.localizedDescription
        }
    }

    private func toggle(_ channel: Int) {
        if disabled.contains(channel) {
            disabled.remove(channel)
        } else {
            disabled.insert(channel)
        }
        let list = disabled.sorted()
        do {
            try SettingsStore.shared.update { $0.disabledChannels = list }
        } catch {
            NSLog("%@", "[settings] failed to save disabledChannels: \(error)")
        }
    }
}

// MARK: - Playback (M3d)

/// Audio output device picker + subtitle default. The Mac mini is a
/// dedicated kiosk box so "where does sound go" is a machine-level
/// choice — we drive the CoreAudio system default output device
/// (mpv + everything else follows it immediately, no reload).
struct PlaybackSectionView: View {
    let m: SettingsOverlay.Metrics

    @State private var playerState = PlayerState.shared
    #if os(macOS)
    @State private var devices: [AudioOutputDevice] = []
    @State private var currentID: AudioDeviceID? = nil
    #endif
    @State private var subsDefault: Bool = SettingsStore.shared.current.subtitlesDefaultOn

    private var rows: [SettingsRowSpec] {
        let subtitles = SettingsRowSpec(
            id: "subs-default",
            title: "Subtitles default",
            status: subsDefault
                ? "On — captions auto-enable when available"
                : "Off — captions stay off until you \(Self.captionsKey)",
            action: { toggleSubsDefault() })
        #if os(macOS)
        var out = [subtitles]
        out.append(contentsOf: [
            SettingsRowSpec(
                id: "audio-header",
                title: "Audio output",
                status: devices.isEmpty
                    ? "No output devices found"
                    : "Pick where this box plays sound",
                action: nil),
        ])
        for d in devices {
            let isCur = (d.id == currentID)
            out.append(SettingsRowSpec(
                id: "dev-\(d.id)",
                title: d.name,
                status: isCur ? "Current output" : "OK to use this output",
                action: { selectDevice(d) }))
        }
        return out
        #else
        return [subtitles]
        #endif
    }

    #if os(tvOS)
    private static let captionsKey = "press ▲ during a show"
    #else
    private static let captionsKey = "press CC"
    #endif

    var body: some View {
        SettingsRowList(rows: rows, m: m)
            .onAppear(perform: refresh)
    }

    private func refresh() {
        #if os(macOS)
        devices = AudioOutputDevices.list()
        currentID = AudioOutputDevices.currentDefault()
        #endif
        subsDefault = SettingsStore.shared.current.subtitlesDefaultOn
    }

    private func toggleSubsDefault() {
        let newVal = !subsDefault
        do {
            try SettingsStore.shared.update { $0.subtitlesDefaultOn = newVal }
            subsDefault = newVal
        } catch {
            NSLog("%@", "[settings] failed to save subtitlesDefaultOn: \(error)")
        }
    }

    #if os(macOS)
    private func selectDevice(_ d: AudioOutputDevice) {
        if AudioOutputDevices.setDefault(d.id) {
            currentID = AudioOutputDevices.currentDefault()
        }
    }
    #endif
}

#if os(macOS)
// MARK: - Bluetooth (M4a)

/// In-app BT scan + pair. Scans Classic (IOBluetooth) + BLE
/// (CoreBluetooth) while the section is open; OK on a row pairs an
/// unpaired device or forgets a paired one. No System Settings trip.
struct BluetoothSectionView: View {
    let m: SettingsOverlay.Metrics

    @State private var bt = BluetoothManager.shared
    @State private var permission: PermissionState = PermissionChecker.bluetoothState()

    private var rows: [SettingsRowSpec] {
        switch permission {
        case .denied:
            // The one case that genuinely needs System Settings —
            // the user explicitly denied; macOS gives no in-app
            // re-prompt. Be explicit about the recovery path.
            return [
                SettingsRowSpec(
                    id: "bt-denied", title: "Bluetooth access is off",
                    status: "Enable KrevonPlayer under System Settings ▸ Privacy & Security ▸ Bluetooth, then reopen this section.",
                    action: nil),
            ]
        case .undetermined:
            // The overlay's onAppear primer should have fired the
            // prompt already; if the user got here fast, tell them.
            return [
                SettingsRowSpec(
                    id: "bt-wait", title: "Allow Bluetooth",
                    status: "Tap “Allow” on the macOS Bluetooth prompt. The device list appears once access is granted.",
                    action: nil),
            ]
        case .granted:
            break
        default:
            // Any other PermissionState value → treat like
            // undetermined (safe: prompts / waits rather than
            // silently failing).
            return [
                SettingsRowSpec(
                    id: "bt-wait", title: "Allow Bluetooth",
                    status: "Tap “Allow” on the macOS Bluetooth prompt. The device list appears once access is granted.",
                    action: nil),
            ]
        }

        var out: [SettingsRowSpec] = [
            SettingsRowSpec(
                id: "bt-status",
                title: bt.scanning ? "Scanning for devices…" : "Bluetooth",
                status: bt.statusLine.isEmpty
                    ? "Game controllers, speakers, keyboards — OK on a device to pair"
                    : bt.statusLine,
                action: nil),
        ]
        for d in bt.devices {
            let kindTag = d.kind == .ble ? "BLE" : "BT"
            let rssiTag = d.rssi.map { " · \($0) dBm" } ?? ""
            out.append(SettingsRowSpec(
                id: "bt-\(d.id)",
                title: d.name,
                status: d.paired
                    ? "Paired — OK to forget"
                    : "\(kindTag)\(rssiTag) — OK to pair",
                action: {
                    if d.paired { bt.forget(d) } else { bt.pair(d) }
                }))
        }
        if bt.devices.isEmpty {
            out.append(SettingsRowSpec(
                id: "bt-empty",
                title: "No devices found yet",
                status: "Put the device in pairing mode and wait a few seconds",
                action: nil))
        }
        return out
    }

    var body: some View {
        SettingsRowList(rows: rows, m: m)
            .onAppear {
                permission = PermissionChecker.bluetoothState()
                if permission == .granted { bt.startScan() }
            }
            .onDisappear { bt.stopScan() }
            // Re-check + start scanning the moment access is granted
            // (the primer's prompt was answered while this view is up).
            .onReceive(Timer.publish(every: 1.5, on: .main, in: .common)
                        .autoconnect()) { _ in
                let now = PermissionChecker.bluetoothState()
                if now != permission {
                    permission = now
                    if now == .granted { bt.startScan() }
                }
            }
    }
}

// MARK: - Software Update (M4b)

/// Sparkle-backed. Current version + on-demand "Check for updates"
/// (daily background check also runs via SUEnableAutomaticChecks).
/// An update is a plain Sparkle application update: the bundle is
/// swapped in place and the app relaunches (UpdateController.swift).
struct SoftwareUpdateSectionView: View {
    let m: SettingsOverlay.Metrics

    @State private var upd = UpdateController.shared
    @State private var atNight: Bool = SettingsStore.shared.current.installUpdatesAtNight
    @State private var notice = ServerUpdateNotice.shared
    @State private var notices: Bool = SettingsStore.shared.current.serverUpdateNotices

    private var rows: [SettingsRowSpec] {
        var out: [SettingsRowSpec] = [
            SettingsRowSpec(id: "ver", title: "Installed version",
                            status: "Krevon Player \(upd.currentVersion)",
                            action: nil),
            SettingsRowSpec(id: "status", title: "Update status",
                            status: upd.lastStatus, action: nil),
        ]
        if let pending = upd.pendingUpdateVersion {
            // An update is waiting for confirmation — this is what
            // replaces Sparkle's mouse-only dialog. Remote-driven.
            out.append(SettingsRowSpec(
                id: "install",
                title: "Install \(pending) now",
                status: "Downloads, installs, and relaunches Krevon Player",
                action: { upd.confirmInstall() }))
            out.append(SettingsRowSpec(
                id: "skip",
                title: "Not now",
                status: "Keep \(upd.currentVersion); you'll be reminded later",
                action: { upd.skipPending() }))
        } else {
            out.append(SettingsRowSpec(
                id: "check",
                title: "Check for updates",
                status: upd.checking
                    ? "Checking…"
                    : "Pull the latest signed build from the server",
                isBusy: upd.checking,
                action: upd.checking ? nil : { upd.checkForUpdates() }))
        }
        out.append(SettingsRowSpec(
            id: "night",
            title: "Install updates at night",
            status: atNight
                ? "On — between 3 and 5 AM, then Krevon restarts (OK to turn off)"
                : "Off — updates wait for you to press OK (OK to turn on)",
            action: { toggleAtNight() }))
        // The server's own update, which only its owner can install
        // (./krevon-server update; servers never update themselves),
        // and this Mac's switch for the notice about it (2026-11-30).
        if let v = notice.availableVersion {
            out.append(SettingsRowSpec(
                id: "server",
                title: "Server update",
                status: "Krevon \(v) is available — whoever looks after the server installs it",
                action: nil))
        }
        out.append(SettingsRowSpec(
            id: "notices",
            title: "Server update notices",
            status: notices
                ? "On — shown in the Guide and Settings until dismissed (OK to turn off)"
                : "Off — this TV does not show them (OK to turn on)",
            action: { toggleNotices() }))
        return out
    }

    private func toggleNotices() {
        let newVal = !notices
        do {
            try SettingsStore.shared.update { $0.serverUpdateNotices = newVal }
            notices = newVal
            if !newVal { notice.hide() }
        } catch {
            NSLog("%@", "[settings] failed to save serverUpdateNotices: \(error)")
        }
    }

    private func toggleAtNight() {
        let newVal = !atNight
        do {
            try SettingsStore.shared.update { $0.installUpdatesAtNight = newVal }
            atNight = newVal
        } catch {
            NSLog("%@", "[settings] failed to save installUpdatesAtNight: \(error)")
        }
    }

    var body: some View {
        SettingsRowList(rows: rows, m: m)
    }
}

#endif

// MARK: - Acknowledgements

/// Third-party notices and licence texts. The files live in
/// KrevonPlayer/Licenses/ in the source tree and ship (flat) in
/// Contents/Resources; this section only reads them from the bundle.
///
/// Two states, swapped in place like This Player's server picker:
///   - the list of documents (ordinary rows; OK opens one)
///   - a reader: row 0 is "Back to the list", every further focus
///     stop is a block of text, so ▲▼ scrolls the document with the
///     same content-zone focus the other sections use. ◀ goes back to
///     the rail as everywhere else.
struct AcknowledgementsSectionView: View {
    let m: SettingsOverlay.Metrics

    struct Document: Identifiable {
        /// Bundle resource name, without the .txt extension.
        let id: String
        let title: String
        let blurb: String
    }

    static let documents: [Document] = [
        Document(id: "THIRD_PARTY_NOTICES", title: "Third-party notices",
                 blurb: "What Krevon Player includes, and under which licences"),
        Document(id: "LGPL-2.1", title: "GNU Lesser General Public License, version 2.1",
                 blurb: "Licence text"),
        Document(id: "Apache-2.0", title: "Apache License, version 2.0",
                 blurb: "Licence text"),
        Document(id: "THIRD_PARTY_LICENSE_TEXTS", title: "Other licence texts",
                 blurb: otherTextsBlurb),
    ]

    #if os(macOS)
    static let otherTextsBlurb = "BSD, MIT and other notices; Sparkle; Swift packages; fonts"
    #else
    static let otherTextsBlurb = "BSD, MIT and other notices; Swift packages; fonts"
    #endif

    @State private var playerState = PlayerState.shared
    /// Index into `documents` of the one being read; nil = the list.
    @State private var openIndex: Int?
    @State private var blocks: [String] = []

    private var rows: [SettingsRowSpec] {
        Self.documents.enumerated().map { idx, doc in
            SettingsRowSpec(id: doc.id, title: doc.title,
                            status: "\(doc.blurb)  ·  press OK to read",
                            action: { open(idx) })
        }
    }

    var body: some View {
        if let idx = openIndex {
            LicenseReaderView(title: Self.documents[idx].title,
                              blocks: blocks, m: m,
                              onClose: { close(idx) })
        } else {
            SettingsRowList(rows: rows, m: m)
        }
    }

    private func open(_ idx: Int) {
        blocks = Self.loadBlocks(Self.documents[idx].id)
        openIndex = idx
        // Land on the reader's first stop (the Back row).
        playerState.resetSettingsContentFocus()
    }

    private func close(_ idx: Int) {
        openIndex = nil
        // Back on the row that was opened.
        playerState.focusSettingsContentRow(idx)
    }

    // MARK: Text → focus stops

    static func loadBlocks(_ resource: String) -> [String] {
        guard let url = Bundle.main.url(forResource: resource, withExtension: "txt"),
              let data = try? Data(contentsOf: url) else {
            return ["This file is missing from the app bundle: \(resource).txt"]
        }
        let text = String(data: data, encoding: .utf8)
            ?? String(decoding: data, as: UTF8.self)
        return blocks(from: text)
    }

    /// Cut a plain-text document into the pieces the d-pad steps
    /// through. The files are hard-wrapped at ~76 columns, wider than
    /// the pane, so the lines of a running paragraph are joined back
    /// together and left to wrap to the pane's width. Lines that are
    /// laid out on purpose — indented, list items, rules, headings,
    /// short lines, copyright lines — stay on their own line. Nothing
    /// is added or dropped; only line breaks inside paragraphs move.
    static func blocks(from text: String) -> [String] {
        let lines = text
            .replacingOccurrences(of: "\r\n", with: "\n")
            .replacingOccurrences(of: "\u{0C}", with: "\n")   // form feeds in the GNU texts
            .components(separatedBy: "\n")

        // 1. Paragraphs (runs of non-blank lines), reflowed.
        var paragraphs: [String] = []
        var current: [String] = []
        func flush() {
            guard !current.isEmpty else { return }
            paragraphs.append(reflow(current))
            current = []
        }
        for raw in lines {
            let line = raw.replacingOccurrences(of: "\t", with: "    ")
            if line.trimmingCharacters(in: .whitespaces).isEmpty {
                flush()
            } else {
                current.append(line)
            }
        }
        flush()

        // 2. Focus stops: short neighbours share one (a heading goes
        //    with what follows it); an over-long one is cut at line
        //    breaks so no stop is taller than the screen.
        let mergeUpTo = 420, splitOver = 1100
        var out: [String] = []
        var pending = ""
        for p in paragraphs {
            for piece in split(p, over: splitOver) {
                if pending.isEmpty {
                    pending = piece
                } else if pending.count + piece.count <= mergeUpTo {
                    pending += "\n\n" + piece
                } else {
                    out.append(pending)
                    pending = piece
                }
            }
        }
        if !pending.isEmpty { out.append(pending) }
        return out
    }

    /// True for a line that is only a rule: "-----", "=====", …
    static func isRule(_ line: String) -> Bool {
        let t = line.trimmingCharacters(in: .whitespaces)
        return t.count >= 3 && t.allSatisfy { "-=_*~#".contains($0) }
    }

    /// Leading spaces of a line.
    static func indent(of line: String) -> Int {
        line.prefix(while: { $0 == " " }).count
    }

    /// Join the wrapped lines of one paragraph (see `blocks(from:)`).
    /// A line is taken as the continuation of the one before it when
    /// that one is long enough to have been wrapped (not short on
    /// purpose) and this one either starts at the left margin or keeps
    /// the same indent — unless it begins something of its own.
    private static func reflow(_ lines: [String]) -> String {
        /// `t` has no leading spaces.
        func startsOwnLine(_ t: String) -> Bool {
            guard let c = t.first else { return true }
            if c == "|" || c == "#" { return true }
            // "- item", "* item", a lone "*" of a comment block — but
            // not a wrapped "--enable-…" or "*emphasis*".
            if "-*•".contains(c) {
                let next = t.dropFirst().first
                if next == nil || next == " " { return true }
            }
            if t.hasPrefix("/*") || t.hasPrefix("//") || t.hasPrefix("*/") { return true }
            let lower = t.lowercased()
            return lower.hasPrefix("copyright") || lower.hasPrefix("(c)")
                || lower.hasPrefix("©") || lower.hasPrefix("http")
                || lower.hasPrefix("note:")
        }
        /// Columns laid out with runs of spaces — leave such lines be.
        func isTabular(_ t: String) -> Bool { t.contains("   ") }

        var out: [String] = []
        var lastIndent = 0
        for line in lines {
            let ind = indent(of: line)
            let body = String(line.dropFirst(ind))
            if let last = out.last,
               last.count >= 55,
               !isRule(last), !isRule(line),
               ind == 0 || ind == lastIndent,
               !startsOwnLine(body),
               ind == 0 || !(isTabular(body) || isTabular(String(last.dropFirst(lastIndent)))) {
                out[out.count - 1] = last + " " + body
            } else {
                out.append(line)
            }
            lastIndent = ind
        }
        return out.joined(separator: "\n")
    }

    private static func split(_ paragraph: String, over limit: Int) -> [String] {
        guard paragraph.count > limit else { return [paragraph] }
        var out: [String] = []
        var cur = ""
        for line in paragraph.components(separatedBy: "\n") {
            if !cur.isEmpty, cur.count + line.count + 1 > limit {
                out.append(cur)
                cur = line
            } else {
                cur = cur.isEmpty ? line : cur + "\n" + line
            }
        }
        if !cur.isEmpty { out.append(cur) }
        return out
    }
}

/// One licence document, scrolled with the remote. Focus stop 0 is the
/// Back row; stops 1…n are the text blocks. Same contract with
/// PlayerState as SettingsRowList: publishes the stop count, follows
/// settingsContentIndex, acts on settingsActivateTick.
private struct LicenseReaderView: View {
    let title: String
    let blocks: [String]
    let m: SettingsOverlay.Metrics
    let onClose: () -> Void

    @State private var playerState = PlayerState.shared

    private var inContent: Bool { playerState.settingsFocusZone == .content }
    private var focus: Int { playerState.settingsContentIndex }

    /// Scroll target for a focus stop. A string, so it can't be taken
    /// for one of the ForEach's own integer identities (scrollTo would
    /// then land one block off).
    private static func stopID(_ n: Int) -> String { "stop-\(n)" }

    var body: some View {
        ScrollViewReader { proxy in
            ScrollView {
                LazyVStack(alignment: .leading, spacing: m.height * 0.014) {
                    backRow.id(Self.stopID(0))
                    ForEach(Array(blocks.enumerated()), id: \.offset) { idx, text in
                        blockView(text, focused: inContent && focus == idx + 1)
                            .id(Self.stopID(idx + 1))
                    }
                }
                .padding(.bottom, m.height * 0.03)
            }
            .onChange(of: playerState.settingsContentIndex) { _, newPos in
                guard inContent, newPos >= 0, newPos <= blocks.count else { return }
                withAnimation(.easeOut(duration: 0.15)) {
                    proxy.scrollTo(Self.stopID(newPos), anchor: .top)
                }
            }
        }
        .onAppear { playerState.settingsContentRowCount = blocks.count + 1 }
        .onChange(of: blocks.count) { _, n in
            playerState.settingsContentRowCount = n + 1
        }
        .onChange(of: playerState.settingsActivateTick) { _, _ in
            // OK anywhere but the Back row does nothing.
            if inContent, focus == 0 { onClose() }
        }
    }

    private var backRow: some View {
        let focused = inContent && focus == 0
        return HStack(spacing: m.height * 0.016) {
            Image(systemName: "chevron.left")
                .font(.system(size: m.bodySmall, weight: .semibold))
                .foregroundStyle(.white.opacity(focused ? 0.9 : 0.35))
            VStack(alignment: .leading, spacing: m.height * 0.004) {
                Text("Back to the list")
                    .font(.custom("Inter", size: m.body).weight(.semibold))
                    .foregroundStyle(.white)
                Text("\(title)  ·  ▲▼ to scroll")
                    .font(.custom("Inter", size: m.bodySmall))
                    .foregroundStyle(.white.opacity(0.55))
                    .fixedSize(horizontal: false, vertical: true)
            }
            Spacer(minLength: 0)
        }
        .padding(.horizontal, m.height * 0.020)
        .padding(.vertical, m.height * 0.016)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(
            RoundedRectangle(cornerRadius: m.cornerRadius * 0.55)
                .fill(Color.white.opacity(focused ? 0.12 : 0.05))
        )
        .overlay(
            RoundedRectangle(cornerRadius: m.cornerRadius * 0.55)
                .stroke(Color(red: 0.27, green: 0.6, blue: 1.0),
                        lineWidth: focused ? m.accentBar * 0.6 : 0)
        )
        .contentShape(Rectangle())
        .onTapGesture { onClose() }   // dev-mode mouse convenience
    }

    /// One focus stop. Drawn line by line so that an indented line
    /// keeps its indent when it wraps, and a rule ("-----") is a rule
    /// instead of a row of hyphens that wraps.
    private func blockView(_ text: String, focused: Bool) -> some View {
        let lines = text.components(separatedBy: "\n")
        let size = m.bodySmall
        return VStack(alignment: .leading, spacing: 0) {
            ForEach(Array(lines.enumerated()), id: \.offset) { _, line in
                if line.isEmpty {
                    Color.clear.frame(height: size * 0.6)
                } else if AcknowledgementsSectionView.isRule(line) {
                    Rectangle()
                        .fill(Color.white.opacity(0.3))
                        .frame(height: max(1, m.accentBar * 0.35))
                        .padding(.vertical, size * 0.3)
                } else {
                    let ind = min(8, AcknowledgementsSectionView.indent(of: line))
                    Text(line.drop(while: { $0 == " " }))
                        .font(.custom("Inter", size: size))
                        .fixedSize(horizontal: false, vertical: true)
                        .padding(.leading, CGFloat(ind) * size * 0.32)
                }
            }
        }
        .foregroundStyle(.white.opacity(focused ? 0.95 : 0.7))
        .frame(maxWidth: .infinity, alignment: .leading)
        .padding(.leading, m.height * 0.014)
        .overlay(alignment: .leading) {
            Rectangle()
                .fill(Color(red: 0.27, green: 0.6, blue: 1.0))
                .frame(width: m.accentBar)
                .opacity(focused ? 1 : 0)
        }
    }
}

// MARK: - This device's addresses

/// This device's addresses, for Settings → This Player → Address: the local
/// network one, and the Tailscale one when Tailscale is up (2026-12-07; the
/// Linux/Windows player shows the same, krevon/net_addresses.py).
enum NetAddresses {
    /// (local network address, Tailscale address); either may be nil.
    static func current() -> (lan: String?, tailscale: String?) {
        var ifap: UnsafeMutablePointer<ifaddrs>?
        guard getifaddrs(&ifap) == 0, let first = ifap else { return (nil, nil) }
        defer { freeifaddrs(ifap) }
        var wired: String?, other: String?, tailscale: String?
        for p in sequence(first: first, next: { $0.pointee.ifa_next }) {
            let flags = Int32(p.pointee.ifa_flags)
            guard let sa = p.pointee.ifa_addr, sa.pointee.sa_family == UInt8(AF_INET),
                  flags & IFF_UP != 0, flags & IFF_LOOPBACK == 0 else { continue }
            var host = [CChar](repeating: 0, count: Int(NI_MAXHOST))
            guard getnameinfo(sa, socklen_t(sa.pointee.sa_len), &host, socklen_t(host.count),
                              nil, 0, NI_NUMERICHOST) == 0 else { continue }
            let ip = String(cString: host)
            let name = String(cString: p.pointee.ifa_name)
            if isTailscale(ip) {
                tailscale = tailscale ?? ip
            } else if !ip.hasPrefix("169.254.") {
                // en*: Wi-Fi and Ethernet on Apple devices; then anything
                // but tunnels and bridges (a phone on cellular has none).
                if name.hasPrefix("en") { wired = wired ?? ip }
                else if !name.hasPrefix("utun"), !name.hasPrefix("bridge"), !name.hasPrefix("pdp_ip") { other = other ?? ip }
            }
        }
        return (wired ?? other, tailscale)
    }

    /// Tailscale gives every device an address in 100.64.0.0/10.
    static func isTailscale(_ ip: String) -> Bool {
        let parts = ip.split(separator: ".").compactMap { Int($0) }
        return parts.count == 4 && parts[0] == 100 && (64...127).contains(parts[1])
    }

    /// One line: "192.168.1.52  ·  Tailscale 100.64.0.1".
    static func describe() -> String {
        let (lan, tailscale) = current()
        var parts = [lan ?? "No local network"]
        if let tailscale { parts.append("Tailscale \(tailscale)") }
        return parts.joined(separator: "  ·  ")
    }
}
