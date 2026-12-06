//
//  SystemSetupWizard.swift
//  KrevonPlayer
//
//  Multi-step "make this player ready for use" wizard. Runs once,
//  the first time KrevonPlayer launches with a master URL configured
//  but `Settings.systemSetupCompleted == false`. Distinct from the
//  master-URL wizard (SettingsView in firstRun mode) which has
//  already finished by the time this opens.
//
//  Steps:
//    1. Welcome / what we're about to do.
//    2. Permissions — front-loads every macOS prompt Krevon needs
//       so the user grants them all in one keyboard-attached sitting
//       instead of getting surprise modals on TV later.
//    3. Physical Remote support (opt-in toggle). The app handles
//       the remote's keystrokes itself; nothing else is installed.
//    4. Emulator cores — Mesen NES + bsnes Mercury SNES auto-
//       downloaded from libretro buildbot.
//    5. Done.
//
//  Per-step UI: each row has a status badge (✓ done / ⚠︎ needs action /
//  • in-progress) and an action button. The Continue button at the
//  bottom is enabled only when all REQUIRED rows for the current
//  step are green; recommended-but-skipped rows nudge but don't
//  block.

import SwiftUI
import AppKit
import Combine
import CoreBluetooth

@MainActor
final class SystemSetupModel: ObservableObject {

    // ---- Step navigation ----------------------------------------------

    enum Step: Int, CaseIterable {
        case welcome
        case permissions
        case remote
        case cores
        case done
    }

    @Published var step: Step = .welcome

    // ---- Permissions state --------------------------------------------

    @Published var localNetworkState: PermissionState = .undetermined
    @Published var bluetoothState: PermissionState = .undetermined
    // Screen Recording permission was needed by the old per-player
    // ScreenCaptureKit Live TV path (HDMI capture → local HLS).
    // Retired; Live TV now streams direct from master so the player
    // doesn't need TCC screen-capture access at all.


    // ---- Remote ------------------------------------------------------


    // ---- Cores -------------------------------------------------------

    @Published var coreInstallStates: [String: CoreInstallState] = [:]

    enum CoreInstallState {
        case notInstalled
        case installing
        case installed
        case failed(String)
    }

    init() {
        // Seed core states from disk.
        for spec in CoreInstaller.supported {
            coreInstallStates[spec.id] = CoreInstaller.isInstalled(spec) ? .installed : .notInstalled
        }
    }

    // ---- Step 2: refresh permission states ----------------------------

    func refreshPermissions() {
        Task { @MainActor in
            let masterURL = SettingsStore.shared.current.masterURL
            self.localNetworkState = await PermissionChecker.localNetworkState(masterURL: masterURL)
            self.bluetoothState = PermissionChecker.bluetoothState()
        }
    }

    // ---- Permission grant actions -------------------------------------

    func grantLocalNetwork() {
        PermissionChecker.requestLocalNetwork()
        // Re-probe after a beat so the wizard reflects the user's
        // click on the system prompt.
        DispatchQueue.main.asyncAfter(deadline: .now() + 3.0) {
            self.refreshPermissions()
            // Sequoia trap: TCC caches the Local Network decision the
            // first time the app touches a non-loopback host. If our
            // sheet-open probe (or any earlier master fetch) already
            // counted as "the request" and the prompt was dismissed
            // or missed, requestLocalNetwork() can be a silent no-op
            // — clicking Grant appears to do nothing. Detect that
            // case (still not granted 3s later) and open System
            // Settings to the Local Network pane so the user has
            // a deterministic path to flip the toggle.
            if self.localNetworkState != .granted {
                if let url = URL(string: "x-apple.systempreferences:com.apple.preference.security?Privacy_LocalNetwork") {
                    NSWorkspace.shared.open(url)
                }
            }
        }
    }

    /// Held strong so the Bluetooth prompt actually surfaces.
    private var bluetoothManager: CBCentralManager?

    func grantBluetooth() {
        bluetoothManager = PermissionChecker.requestBluetooth()
        DispatchQueue.main.asyncAfter(deadline: .now() + 1.5) {
            self.refreshPermissions()
        }
    }

    // ---- Step 4: Cores ------------------------------------------------

    func installCore(_ spec: LibretroCoreSpec) {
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

    // ---- Step 5: Finish ----------------------------------------------

    func finish() {
        try? SettingsStore.shared.update { s in
            s.systemSetupCompleted = true
        }
    }
}


// =====================================================================
// View
// =====================================================================

struct SystemSetupWizard: View {
    @StateObject private var model = SystemSetupModel()

    /// Called when the user clicks "Done" at the end. Caller dismisses
    /// the sheet.
    let onClose: () -> Void

    var body: some View {
        NavigationStack {
            VStack(spacing: 0) {
                stepContent
                    .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
                    .padding(24)
                Divider()
                footer
                    .padding(.horizontal, 20)
                    .padding(.vertical, 14)
            }
            .frame(minWidth: 640, minHeight: 560)
            .navigationTitle(navTitle)
        }
        .onAppear { model.refreshPermissions() }
    }

    private var navTitle: String {
        switch model.step {
        case .welcome:     return "Set Up Krevon Player"
        case .permissions: return "Permissions"
        case .remote:      return "TV Remote"
        case .cores:       return "Game System Cores"
        case .done:        return "All Set"
        }
    }

    @ViewBuilder
    private var stepContent: some View {
        switch model.step {
        case .welcome:     welcomeStep
        case .permissions: permissionsStep
        case .remote:      remoteStep
        case .cores:       coresStep
        case .done:        doneStep
        }
    }

    // ---- Welcome ------------------------------------------------------

    private var welcomeStep: some View {
        VStack(alignment: .leading, spacing: 18) {
            Text("Let's get this player ready.")
                .font(.title2.weight(.semibold))
            Text("This takes a couple of minutes. We'll walk through three things while you've got a keyboard handy:")
                .foregroundStyle(.secondary)
            VStack(alignment: .leading, spacing: 10) {
                Label("Permissions Krevon needs from macOS",
                      systemImage: "checkmark.shield.fill")
                Label("Using a TV remote (Sofabaton U2)",
                      systemImage: "av.remote.fill")
                Label("Optional: emulator cores for game rentals",
                      systemImage: "gamecontroller.fill")
            }
            .font(.callout)
            Text("Once this is done you won't see surprise system prompts later on the TV.")
                .font(.callout)
                .foregroundStyle(.secondary)
                .padding(.top, 8)
        }
    }

    // ---- Permissions --------------------------------------------------

    private var permissionsStep: some View {
        VStack(alignment: .leading, spacing: 14) {
            Text("Grant each permission so the matching feature works without a popup later.")
                .foregroundStyle(.secondary)
                .font(.callout)
                .padding(.bottom, 4)

            permissionRow(
                title: "Local Network",
                why: "Talk to the master server on your LAN.",
                state: model.localNetworkState,
                required: true,
                action: { model.grantLocalNetwork() }
            )
            // Manual recheck — TCC for Local Network has no programmatic
            // refresh API, and on Tahoe sometimes the user enables it in
            // System Settings but our auto-probe still races against
            // TCC's commit. Give them a one-click way to retry.
            if model.localNetworkState != .granted {
                Button("Recheck Local Network") {
                    model.refreshPermissions()
                }
                .controlSize(.small)
                .padding(.leading, 36)
            }
            permissionRow(
                title: "Bluetooth",
                why: "Pair game controllers (skip if not using games).",
                state: model.bluetoothState,
                required: false,
                action: { model.grantBluetooth() }
            )

            Spacer()
        }
    }

    private func permissionRow(
        title: String, why: String,
        state: PermissionState, required: Bool,
        action: @escaping () -> Void
    ) -> some View {
        HStack(alignment: .top, spacing: 12) {
            stateBadge(state)
                .frame(width: 22, height: 22)
                .padding(.top, 2)
            VStack(alignment: .leading, spacing: 2) {
                HStack(spacing: 6) {
                    Text(title).font(.body.weight(.semibold))
                    if required {
                        Text("Required").font(.caption2).foregroundStyle(.orange)
                    } else {
                        Text("Recommended").font(.caption2).foregroundStyle(.secondary)
                    }
                }
                Text(why).font(.caption).foregroundStyle(.secondary)
            }
            Spacer()
            if state != .granted {
                Button("Grant") { action() }
                    .controlSize(.regular)
            }
        }
        .padding(.vertical, 8)
        .padding(.horizontal, 4)
        .background(Color(NSColor.windowBackgroundColor).opacity(0.5))
        .cornerRadius(8)
    }

    @ViewBuilder
    private func stateBadge(_ s: PermissionState) -> some View {
        switch s {
        case .granted:
            Image(systemName: "checkmark.circle.fill").foregroundStyle(.green)
        case .denied:
            Image(systemName: "xmark.circle.fill").foregroundStyle(.red)
        case .undetermined:
            Image(systemName: "questionmark.circle").foregroundStyle(.secondary)
        case .unavailable:
            Image(systemName: "minus.circle").foregroundStyle(.secondary)
        }
    }

    // ---- Remote -------------------------------------------------------

    private var remoteStep: some View {
        VStack(alignment: .leading, spacing: 14) {
            VStack(alignment: .leading, spacing: 2) {
                Text("A keyboard or a TV remote (Sofabaton U2 etc.) works right away")
                    .font(.body.weight(.semibold))
                Text("A remote that pairs with this Mac as a Bluetooth keyboard controls the player directly, and so does a keyboard. The web remote on your phone works too.")
                    .font(.caption).foregroundStyle(.secondary)
            }
            .padding(.bottom, 8)

            Divider()
            Text("To use a remote, pair it with this Mac over Bluetooth, and program its buttons to send Krevon's keystrokes (digits, Page Up / Page Down for channels, U / V / N for volume, and so on). The full list is in the server's install guide for players. Nothing else needs installing.")
                .font(.callout).foregroundStyle(.secondary)
                .fixedSize(horizontal: false, vertical: true)
            Spacer()
        }
    }

    // ---- Cores --------------------------------------------------------

    private var coresStep: some View {
        VStack(alignment: .leading, spacing: 14) {
            Text("Game rentals use libretro emulator cores. Click Install on each to download from the libretro buildbot. Skip if you won't use games.")
                .foregroundStyle(.secondary)
                .font(.callout)
                .padding(.bottom, 4)

            ForEach(CoreInstaller.supported, id: \.id) { spec in
                coreRow(spec)
            }

            Spacer()
        }
    }

    private func coreRow(_ spec: LibretroCoreSpec) -> some View {
        let state = model.coreInstallStates[spec.id] ?? .notInstalled
        return HStack(alignment: .top, spacing: 12) {
            coreStateBadge(state)
                .frame(width: 22, height: 22).padding(.top, 2)
            VStack(alignment: .leading, spacing: 2) {
                Text(spec.displayName).font(.body.weight(.semibold))
                Text("Libretro core for \(spec.system.uppercased()). Downloads from buildbot.libretro.com.")
                    .font(.caption).foregroundStyle(.secondary)
                if case .failed(let msg) = state {
                    Text(msg).font(.caption).foregroundStyle(.red)
                }
            }
            Spacer()
            if case .installing = state {
                ProgressView().controlSize(.small)
            } else if case .installed = state {
                Image(systemName: "checkmark.circle.fill").foregroundStyle(.green)
            } else {
                Button("Install") { model.installCore(spec) }
            }
        }
        .padding(.vertical, 8)
        .padding(.horizontal, 4)
        .background(Color(NSColor.windowBackgroundColor).opacity(0.5))
        .cornerRadius(8)
    }

    @ViewBuilder
    private func coreStateBadge(_ s: SystemSetupModel.CoreInstallState) -> some View {
        switch s {
        case .installed:
            Image(systemName: "checkmark.circle.fill").foregroundStyle(.green)
        case .installing:
            ProgressView().controlSize(.small)
        case .failed:
            Image(systemName: "exclamationmark.triangle.fill").foregroundStyle(.red)
        case .notInstalled:
            Image(systemName: "circle.dashed").foregroundStyle(.secondary)
        }
    }

    // ---- Done ---------------------------------------------------------

    private var doneStep: some View {
        VStack(alignment: .leading, spacing: 18) {
            HStack(spacing: 12) {
                Image(systemName: "checkmark.circle.fill")
                    .font(.system(size: 36))
                    .foregroundStyle(.green)
                Text("You're all set.").font(.title2.weight(.semibold))
            }
            Text("Krevon Player is ready. Click Finish and the channel guide will load. You can revisit any of these settings later from the menu (Settings → System Setup).")
                .foregroundStyle(.secondary)
            Spacer()
        }
    }

    // ---- Footer / nav -------------------------------------------------

    private var footer: some View {
        HStack {
            // Cancel — closes the sheet without marking the wizard
            // complete. systemSetupCompleted stays false so the
            // wizard reopens automatically on next launch (or via
            // the explicit "Run setup wizard" entry in Settings).
            // Useful when the user gets stuck on a permission row
            // and wants to bail out and try again later.
            if model.step != .done {
                Button("Cancel") { onClose() }
                    .keyboardShortcut(.cancelAction)
            }
            if model.step != .welcome && model.step != .done {
                Button("Back") { goBack() }
            }
            Spacer()
            if model.step == .done {
                Button("Finish") {
                    model.finish()
                    onClose()
                }
                .keyboardShortcut(.return, modifiers: [.command])
                .controlSize(.large)
            } else {
                Button("Continue") { goForward() }
                    .keyboardShortcut(.return, modifiers: [.command])
                    .controlSize(.large)
                    .disabled(!canContinue)
            }
        }
    }

    private var canContinue: Bool {
        switch model.step {
        case .welcome:     return true
        case .permissions:
            // Required = Local Network. Other rows just nudge.
            return model.localNetworkState == .granted
        case .remote:      return true
        case .cores:       return true
        case .done:        return true
        }
    }

    private func goForward() {
        if let next = SystemSetupModel.Step(rawValue: model.step.rawValue + 1) {
            model.step = next
            if model.step == .permissions {
                model.refreshPermissions()
            }
        }
    }

    private func goBack() {
        if let prev = SystemSetupModel.Step(rawValue: model.step.rawValue - 1) {
            model.step = prev
        }
    }
}
