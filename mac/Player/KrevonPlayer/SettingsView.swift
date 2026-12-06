//
//  SettingsView.swift
//  KrevonPlayer
//
//  All player configuration in one SwiftUI sheet. Doubles as the
//  first-run wizard — same view, different framing (welcome banner
//  + "Get Started" button replaces "Save"). Avoids the need for a
//  separate FirstRunWizard.swift that would 90% duplicate this.
//
//  Editing model:
//   - View binds to a local `draft` Settings copy (NOT directly to
//     SettingsStore.current). Lets the user cancel without
//     side effects.
//   - "Save" / "Get Started" calls SettingsStore.update which writes
//     to disk + updates the @Observable singleton.
//   - On first save with masterURL set, fires an immediate sync so
//     the user sees data populate without waiting for the hourly
//     timer.
//

import SwiftUI
import CoreImage
import CoreImage.CIFilterBuiltins
import AppKit
import Darwin  // getifaddrs / getnameinfo for primaryLANAddress()

struct SettingsView: View {
    /// Live observables — drive the diagnostics rows + the
    /// kiosk/network state displays.
    @State private var reach = MasterReachability.shared
    @State private var bonjour = BonjourBrowser()

    /// Working copy. Mutations don't hit disk until save.
    @State private var draft: Settings

    /// True when there's no settings.json yet — UI flips to wizard mode.
    let isFirstRun: Bool

    /// Called from Save / Cancel / Get Started. Caller dismisses the sheet.
    let onClose: () -> Void

    /// Tracks whether sync is currently running so the button can show
    /// a spinner + disable.
    @State private var isSyncing = false
    @State private var lastSyncMessage: String?

    /// Per-core install state for the Emulator Cores section. Mirrors
    /// the model used by SystemSetupWizard (CoreInstallState), but
    /// scoped to this view so opening Settings while the wizard is
    /// also up doesn't fight for state ownership. Seeded from disk
    /// in onAppear so the row badges reflect the actual filesystem.
    @State private var coreInstallStates: [String: SystemSetupModel.CoreInstallState] = [:]

    init(isFirstRun: Bool, onClose: @escaping () -> Void) {
        self.isFirstRun = isFirstRun
        self.onClose = onClose
        _draft = State(initialValue: SettingsStore.shared.current)
    }

    var body: some View {
        NavigationStack {
            Form {
                if isFirstRun {
                    welcomeSection
                }
                masterSection
                if isFirstRun {
                    phoneSetupSection
                }
                identitySection
                kioskSection
                mediaSection
                if !isFirstRun {
                    // These add-on sections only appear in the
                    // edit-Settings framing. The first-run wizard has
                    // its own dedicated steps for cores + the remote
                    // (see SystemSetupWizard) so we don't double-up.
                    emulatorCoresSection
                    hardwareRemoteSection
                }
                advancedSection
                if !isFirstRun {
                    diagnosticsSection
                }
            }
            .formStyle(.grouped)
            .frame(minWidth: 560, minHeight: 640)
            .navigationTitle(isFirstRun ? "Welcome to KrevonPlayer" : "Settings")
            .toolbar {
                ToolbarItem(placement: .cancellationAction) {
                    if !isFirstRun {
                        Button("Cancel") { onClose() }
                    }
                }
                ToolbarItem(placement: .confirmationAction) {
                    Button(isFirstRun ? "Get Started" : "Save") {
                        save()
                        onClose()
                    }
                    .disabled(isFirstRun && (draft.masterURL ?? "").trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
                    .keyboardShortcut(.return, modifiers: [.command])
                }
            }
        }
        .onDisappear { bonjour.stop() }
        .onAppear { seedAddOnStates() }
    }

    /// Seed Emulator Cores state from disk so the rows render with
    /// correct ✓ / ⬇ badges as soon as Settings opens.
    /// Cheap (~5 FileManager.fileExists calls) so we don't bother
    /// with caching or invalidation strategy — just reprobe each time.
    private func seedAddOnStates() {
        for spec in CoreInstaller.supported {
            // Don't clobber an in-flight install state if Settings is
            // reopened mid-download (shouldn't really happen but safer).
            if case .installing = coreInstallStates[spec.id] { continue }
            coreInstallStates[spec.id] =
                CoreInstaller.isInstalled(spec) ? .installed : .notInstalled
        }
    }

    private func installCore(_ spec: LibretroCoreSpec) {
        coreInstallStates[spec.id] = .installing
        Task {
            do {
                _ = try await CoreInstaller.install(spec)
                await MainActor.run {
                    self.coreInstallStates[spec.id] = .installed
                }
            } catch {
                await MainActor.run {
                    self.coreInstallStates[spec.id] = .failed(error.localizedDescription)
                }
            }
        }
    }

    // MARK: - Sections

    private var welcomeSection: some View {
        Section {
            // Compact intro — keep this short so the master-URL field
            // (and its Browse button) sits ABOVE THE FOLD on the
            // 640pt-tall sheet. Earlier the QR code lived here and
            // pushed the URL field out of view; the QR moved to its
            // own phoneSetupSection below the master fields.
            Text("Tell KrevonPlayer how to find your master server. You can change any of this later in Settings (⌘,).")
                .font(.callout)
                .foregroundStyle(.secondary)
                .padding(.vertical, 2)
        }
    }

    /// "Set up on your phone instead" — QR + URL hint. Lives below
    /// masterSection so the primary path (typing the URL on the Mac)
    /// is visible first; the phone-side path is a reveal-on-scroll
    /// alternative rather than an attention magnet at the top.
    private var phoneSetupSection: some View {
        Section {
            if let qrImage = makeWizardQR() {
                HStack(spacing: 16) {
                    Image(nsImage: qrImage)
                        .interpolation(.none)
                        .resizable()
                        .frame(width: 110, height: 110)
                    VStack(alignment: .leading, spacing: 4) {
                        Text("Set up on your phone instead")
                            .font(.callout.weight(.semibold))
                        Text("Scan with any camera, or open:")
                            .font(.caption)
                            .foregroundStyle(.secondary)
                        Text(wizardURL)
                            .font(.system(.caption, design: .monospaced))
                            .textSelection(.enabled)
                            .foregroundStyle(.primary)
                    }
                    Spacer()
                }
                .padding(.vertical, 4)
            }
        } header: {
            Text("Set Up From Phone (optional)")
        }
    }

    /// URL the QR encodes. Uses the LAN IP address rather than a
    /// `<host>.local` hostname because mDNS resolution is unreliable
    /// on phones — iOS off cellular, some Androids, and any device
    /// with mDNS-blocking VPN won't find a `.local` host even though
    /// the LAN works fine. The IP is what the Linux Qt wizard uses
    /// for the same reason. Falls back to Bonjour-style on the
    /// (rare) case where we can't enumerate a usable IPv4 LAN
    /// address — better than nothing.
    private var wizardURL: String {
        let port = SettingsStore.shared.current.serverPort
        if let ip = primaryLANAddress() {
            return "http://\(ip):\(port)/static/setup.html"
        }
        let host = Host.current().localizedName ?? "krevonplayer"
        let safe = host
            .lowercased()
            .replacingOccurrences(of: " ", with: "-")
            .replacingOccurrences(of: "'", with: "")
        return "http://\(safe).local:\(port)/static/setup.html"
    }

    /// Walk every active interface and return the first IPv4 address
    /// that's not loopback / link-local / point-to-point. Filters
    /// out 127.0.0.0/8, 169.254.0.0/16, and any utun/awdl/llw
    /// interfaces (CarPlay, AirDrop, Continuity tunnels — those
    /// addresses aren't reachable from a phone on the same Wi-Fi).
    private func primaryLANAddress() -> String? {
        var addrList: UnsafeMutablePointer<ifaddrs>?
        guard getifaddrs(&addrList) == 0, let first = addrList else { return nil }
        defer { freeifaddrs(addrList) }
        var ptr: UnsafeMutablePointer<ifaddrs>? = first
        let skipPrefixes = ["lo", "utun", "awdl", "llw", "anpi", "ap", "bridge"]
        while let cur = ptr {
            defer { ptr = cur.pointee.ifa_next }
            let name = String(cString: cur.pointee.ifa_name)
            if skipPrefixes.contains(where: { name.hasPrefix($0) }) { continue }
            guard let addr = cur.pointee.ifa_addr,
                  addr.pointee.sa_family == sa_family_t(AF_INET) else { continue }
            var host = [CChar](repeating: 0, count: Int(NI_MAXHOST))
            let rc = getnameinfo(addr, socklen_t(addr.pointee.sa_len),
                                 &host, socklen_t(host.count),
                                 nil, 0, NI_NUMERICHOST)
            if rc != 0 { continue }
            let ip = String(cString: host)
            if ip.hasPrefix("127.") || ip.hasPrefix("169.254.") { continue }
            return ip
        }
        return nil
    }

    private func makeWizardQR() -> NSImage? {
        let filter = CIFilter.qrCodeGenerator()
        filter.message = Data(wizardURL.utf8)
        filter.correctionLevel = "M"
        guard let ci = filter.outputImage else { return nil }
        let scaled = ci.transformed(by: CGAffineTransform(scaleX: 8, y: 8))
        let rep = NSCIImageRep(ciImage: scaled)
        let img = NSImage(size: rep.size)
        img.addRepresentation(rep)
        return img
    }

    /// Discovered services advertising role=master. Strict filter —
    /// the user is explicitly picking a master here and surfacing
    /// players/standalones risks confusion or misconfiguration.
    /// Masters built from feature/programming-overlay 25fffc2+ all
    /// advertise role=master; older masters need to be rebuilt to
    /// be discoverable.
    private var discoveredMasters: [DiscoveredMaster] {
        bonjour.discovered.filter { ($0.role ?? "").lowercased() == "master" }
    }

    private var masterSection: some View {
        Section {
            HStack {
                TextField("http://192.168.x.x:7979", text: Binding(
                    get: { draft.masterURL ?? "" },
                    set: { draft.masterURL = $0.isEmpty ? nil : $0 }
                ))
                .textFieldStyle(.roundedBorder)
                // Without this, .formStyle(.grouped) on macOS pulls
                // the placeholder string out as a leading row label,
                // splitting the visual into "label | empty field |
                // Browse" instead of "field-with-placeholder | Browse".
                .labelsHidden()
                Button(bonjour.isBrowsing ? "Browsing…" : "Browse") {
                    bonjour.start()
                }
                .disabled(bonjour.isBrowsing)
            }

            if bonjour.isBrowsing && discoveredMasters.isEmpty {
                Text("Looking for Krevon servers on your network…")
                    .font(.caption)
                    .foregroundStyle(.secondary)
            } else if !bonjour.isBrowsing && bonjour.hasBrowsedAtLeastOnce && discoveredMasters.isEmpty {
                VStack(alignment: .leading, spacing: 4) {
                    Text("No servers found.")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                    Text("If you expected one to appear: make sure your server is on the same Wi-Fi, and that KrevonPlayer has Local Network permission in System Settings → Privacy & Security → Local Network.")
                        .font(.caption2)
                        .foregroundStyle(.secondary)
                }
            }

            if !discoveredMasters.isEmpty {
                ForEach(discoveredMasters) { item in
                    HStack {
                        VStack(alignment: .leading) {
                            Text(item.name).fontWeight(.medium)
                            Text(item.url)
                                .font(.caption)
                                .foregroundStyle(.secondary)
                        }
                        Spacer()
                        Button("Use") { draft.masterURL = item.url }
                            .buttonStyle(.borderless)
                    }
                }
            }
        } header: {
            Text("Server")
        } footer: {
            Text("The Krevon server that owns the catalog, schedule, and PPV ledger. Click Browse to find one via Bonjour.")
                .font(.caption)
        }
    }

    private var identitySection: some View {
        Section {
            TextField("Bonjour Name", text: $draft.bonjourName)
            Toggle("Advertise on local network", isOn: $draft.bonjourEnabled)
        } header: {
            Text("This Player")
        } footer: {
            Text("The name is what shows up in Studio's discovery list. Bonjour change takes effect after a restart.")
                .font(.caption)
        }
    }

    // (Old per-player Live TV section retired 2026-04-29.
    // Screen-capture-to-HLS was replaced by the master-side
    // per-channel HLS broadcaster. Players don't host streams
    // anymore; /livetv on a player redirects to master.)

    private var advancedSection: some View {
        Section {
            DisclosureGroup("Advanced") {
                HStack {
                    Text("HTTP Port")
                    Spacer()
                    TextField("7978", value: $draft.serverPort, format: .number.grouping(.never))
                        .frame(width: 80)
                        .multilineTextAlignment(.trailing)
                }
            }
        } footer: {
            Text("HTTP port change takes effect after a restart.")
                .font(.caption)
        }
    }

    private var kioskSection: some View {
        Section {
            Toggle("Kiosk mode", isOn: $draft.kioskMode)
            Toggle("Launch at login", isOn: $draft.launchAtLogin)
        } header: {
            Text("Display & Startup")
        } footer: {
            Text("Kiosk hides menu bar, dock, cursor; takes effect on next launch. Launch at login auto-starts the player when you log in (e.g. on Mac mini boot) — takes effect immediately.")
                .font(.caption)
        }
    }

    private var mediaSection: some View {
        Section {
            LabeledContent("Auth secret cached",
                           value: draft.cachedMediaSecret.isEmpty ? "no" : "yes (\(draft.cachedMediaSecret.count) bytes)")
                .font(.callout)
        } header: {
            Text("Media Library")
        } footer: {
            Text("This player streams library media (movies, shows, music, PPV, ROMs) directly from master at \(draft.masterURL ?? "<no masterURL set>")/media/stream/. The auth secret is fetched from master at app launch and cached. NFS/SMB mount mode was retired 2026-04-29.")
                .font(.caption)
        }
    }

    // MARK: - Add-on sections (post-wizard re-entry path)

    /// Lists every libretro core Krevon knows how to install + lets
    /// the user install / reinstall any of them without going back
    /// through the full first-run wizard. Mirrors what the wizard
    /// does in its Step-4 view but always reachable from Settings.
    private var emulatorCoresSection: some View {
        Section {
            ForEach(CoreInstaller.supported, id: \.id) { spec in
                coreRow(spec: spec)
            }
        } header: {
            Text("Emulator Cores")
        } footer: {
            Text("Game rentals (NES, SNES, Sega Genesis) need libretro cores. We download them from the official libretro buildbot — they're not bundled with KrevonPlayer due to licensing. Skip if you don't plan to rent games. Cores install to ~/Library/Application Support/RetroArch/cores/.")
                .font(.caption)
        }
    }

    @ViewBuilder
    private func coreRow(spec: LibretroCoreSpec) -> some View {
        let state = coreInstallStates[spec.id] ?? .notInstalled
        HStack(spacing: 12) {
            VStack(alignment: .leading, spacing: 2) {
                Text(spec.displayName)
                    .font(.callout.weight(.medium))
                coreRowStatus(state: state, spec: spec)
            }
            Spacer()
            coreRowButton(state: state, spec: spec)
        }
        .padding(.vertical, 2)
    }

    @ViewBuilder
    private func coreRowStatus(state: SystemSetupModel.CoreInstallState,
                               spec: LibretroCoreSpec) -> some View {
        switch state {
        case .notInstalled:
            Text("Not installed")
                .font(.caption)
                .foregroundStyle(.secondary)
        case .installing:
            Text("Downloading from libretro buildbot…")
                .font(.caption)
                .foregroundStyle(.secondary)
        case .installed:
            Text("Installed — \(CoreInstaller.installedPath(for: spec).path)")
                .font(.caption)
                .foregroundStyle(.secondary)
                .lineLimit(1)
                .truncationMode(.middle)
        case .failed(let msg):
            Text("Install failed: \(msg)")
                .font(.caption)
                .foregroundStyle(.red)
        }
    }

    @ViewBuilder
    private func coreRowButton(state: SystemSetupModel.CoreInstallState,
                               spec: LibretroCoreSpec) -> some View {
        switch state {
        case .installing:
            ProgressView().controlSize(.small)
        case .installed:
            Button("Reinstall") { installCore(spec) }
                .buttonStyle(.bordered)
        case .notInstalled, .failed:
            Button("Install") { installCore(spec) }
                .buttonStyle(.borderedProminent)
        }
    }

    /// The remote and keyboard are always on (2026-11-29); this only
    /// says how to set a remote up.
    private var hardwareRemoteSection: some View {
        Section {
            LabeledContent("Remote and keyboard", value: "Always on")
        } header: {
            Text("TV Remote")
        } footer: {
            Text("A keyboard, or a remote that pairs with this Mac as a Bluetooth keyboard (Sofabaton U2 and the like), controls the player directly. Program the remote's buttons to send Krevon's keystrokes; the list is in the server's install guide for players.")
                .font(.caption)
        }
    }

    private var diagnosticsSection: some View {
        Section {
            LabeledContent("App Version", value: PlayerServer.appVersion)
            LabeledContent("Data Folder", value: Storage.root.path)
                .lineLimit(1)
                .truncationMode(.middle)
            HStack {
                Text("Server Reachable")
                Spacer()
                Text(reachableText)
                    .foregroundStyle(reachableColor)
            }
            HStack {
                Button {
                    Task { await runSyncNow() }
                } label: {
                    if isSyncing {
                        ProgressView().controlSize(.small)
                    } else {
                        Text("Sync Now")
                    }
                }
                .disabled(isSyncing || (draft.masterURL ?? "").isEmpty)
                Spacer()
                if let msg = lastSyncMessage {
                    Text(msg).font(.caption).foregroundStyle(.secondary)
                }
            }
        } header: {
            Text("Diagnostics")
        }
    }

    // MARK: - Helpers

    private var reachableText: String {
        switch reach.isReachable {
        case .some(true):  return "yes"
        case .some(false): return reach.lastError ?? "no"
        case nil:          return "checking…"
        }
    }
    private var reachableColor: Color {
        switch reach.isReachable {
        case .some(true):  return .green
        case .some(false): return .red
        case nil:          return .secondary
        }
    }

    private func save() {
        // Track the pre-save marker so we know whether THIS save is
        // the transition that completes setup (so we can republish
        // Bonjour, etc).
        let wasIncomplete = !SettingsStore.shared.current.setupComplete

        // Mark setup complete so future launches skip the wizard
        // (decision 5 — strict-on-marker).
        var toSave = draft
        toSave.setupComplete = true
        try? SettingsStore.shared.update { $0 = toSave }
        // The server URL may have changed: let the pairing agent look
        // at it now (a token belongs to the server that issued it).
        PairingAgent.shared.wake()
        // Push login-item state immediately so toggling the switch
        // doesn't require a relaunch to take effect (unlike kiosk +
        // port + bonjour which all sit until next launch).
        LaunchAtLogin.syncRegistration()
        // First-run with a master URL → trigger an immediate sync so
        // the user doesn't sit on an empty schedule waiting for the
        // hourly timer.
        if isFirstRun, let url = draft.masterURL, !url.isEmpty {
            Task {
                _ = await MasterSync.syncAll()
                await MasterReachability.shared.probeNow()
            }
        }
        // If this save is the one that completed setup, fire the
        // same notification the browser-wizard path fires so
        // AppDelegate's Bonjour-republish observer kicks the TXT
        // record's setup_required flag from "true" to "false"
        // without waiting for an app relaunch. Single notification,
        // both code paths.
        if wasIncomplete {
            NotificationCenter.default.post(name: .setupCompletedRemotely, object: nil)
        }
    }

    private func runSyncNow() async {
        isSyncing = true
        defer { isSyncing = false }
        let result = await MasterSync.syncAll()
        await MasterReachability.shared.probeNow()
        if result.ok {
            lastSyncMessage = "Synced \(result.dbBytes / 1024) KB"
        } else {
            lastSyncMessage = "Sync failed — check Console.app"
        }
    }
}

// ContentMappingsEditor was retired 2026-04-29 along with NFS-mode.
