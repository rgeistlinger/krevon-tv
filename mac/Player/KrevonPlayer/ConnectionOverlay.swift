//
//  ConnectionOverlay.swift
//  KrevonPlayer
//
//  Translucent overlay that appears when MasterReachability has been
//  reporting unreachable for a few consecutive checks. Without this,
//  a kiosk-mode user staring at a black screen has no idea master died
//  in another room — they'd just think the player is broken.
//
//  Triggers only after a brief debounce (3 consecutive failures, ~30s)
//  so a single dropped probe doesn't flash a scary message.
//

import SwiftUI

struct ConnectionOverlay: View {
    @State private var reach = MasterReachability.shared
    @State private var failureStreak = 0

    /// True after we've seen ~30s of consecutive failures. nil-state
    /// (haven't probed yet) doesn't count as failure.
    private var shouldShow: Bool {
        failureStreak >= 3
    }

    var body: some View {
        // Small, unobtrusive corner chip — no full-screen dim, the
        // video keeps playing underneath. Same wording as the Linux
        // Qt player's master-down overlay.
        ZStack(alignment: .bottomTrailing) {
            Color.clear
            if shouldShow {
                HStack(spacing: 10) {
                    Text("📡")
                        .font(.system(size: 22))
                    VStack(alignment: .leading, spacing: 2) {
                        Text("Lost connection to server")
                            .font(.system(size: 15, weight: .semibold,
                                          design: .monospaced))
                            .foregroundStyle(.white)
                        Text("Retrying every few seconds…")
                            .font(.system(size: 12, design: .monospaced))
                            .foregroundStyle(.white.opacity(0.65))
                    }
                }
                .padding(.horizontal, 16)
                .padding(.vertical, 10)
                .background(.black.opacity(0.7),
                            in: RoundedRectangle(cornerRadius: 12))
                .overlay(RoundedRectangle(cornerRadius: 12)
                    .strokeBorder(.white.opacity(0.15)))
                .padding(.trailing, 28)
                .padding(.bottom, 40)
                .transition(.opacity)
            }
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity,
               alignment: .bottomTrailing)
        .ignoresSafeArea()
        .allowsHitTesting(false)
        .animation(.easeOut(duration: 0.3), value: shouldShow)
        // React to MasterReachability updates — increment failure streak
        // on each failed probe, reset on success or null state.
        .onChange(of: reach.lastChecked) { _, _ in
            switch reach.isReachable {
            case .some(true):  failureStreak = 0
            case .some(false): failureStreak += 1
            case nil:          break
            }
        }
    }
}

// The Mac's own updates (Sparkle); an Apple TV or iPhone app is updated
// by the App Store.
#if os(macOS)
/// Proactive "Update available" popup. Shown when the daily Sparkle
/// check finds a new version (UpdateController.popupVisible), even
/// with no Settings overlay open. Remote-driven: the AppDelegate key
/// monitor calls togglePopupFocus() / activatePopup() / cancelPopup()
/// on ← → / OK / Back. Display-only here (no hit-testing) — input is
/// the remote, like the rest of the kiosk UI.
struct UpdateAvailableOverlay: View {
    @State private var upd = UpdateController.shared

    var body: some View {
        ZStack {
            Color.black.opacity(0.55).ignoresSafeArea()
            VStack(spacing: 22) {
                Text("📡  Software Update")
                    .font(.system(size: 26, weight: .bold, design: .monospaced))
                    .foregroundStyle(.white)
                Text("KrevonPlayer \(upd.pendingUpdateVersion ?? "") is available.")
                    .font(.system(size: 18, design: .monospaced))
                    .foregroundStyle(.white.opacity(0.8))
                    .multilineTextAlignment(.center)
                HStack(spacing: 20) {
                    button("Install now", focused: upd.popupInstallFocused)
                    button("Cancel", focused: !upd.popupInstallFocused)
                }
                .padding(.top, 4)
                Text("← → choose   ·   OK select   ·   Back cancels")
                    .font(.system(size: 13, design: .monospaced))
                    .foregroundStyle(.white.opacity(0.5))
                    .padding(.top, 2)
            }
            .padding(40)
            .background(.black.opacity(0.85),
                        in: RoundedRectangle(cornerRadius: 18))
            .overlay(RoundedRectangle(cornerRadius: 18)
                .strokeBorder(.white.opacity(0.15)))
        }
        .allowsHitTesting(false)
        .transition(.opacity)
    }

    @ViewBuilder
    private func button(_ label: String, focused: Bool) -> some View {
        Text(label)
            .font(.system(size: 18, weight: .semibold, design: .monospaced))
            .foregroundStyle(focused ? .black : .white)
            .padding(.horizontal, 26)
            .padding(.vertical, 12)
            .background(focused ? Color.white : Color.white.opacity(0.12),
                        in: RoundedRectangle(cornerRadius: 10))
            .overlay(RoundedRectangle(cornerRadius: 10)
                .strokeBorder(.white.opacity(focused ? 0 : 0.25)))
    }
}
#endif
