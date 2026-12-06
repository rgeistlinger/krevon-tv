//
//  LaunchAtLogin.swift
//  KrevonPlayer
//
//  Thin wrapper around SMAppService.mainApp so the rest of the app
//  can ask "should we be in login items?" without thinking about
//  the underlying ServiceManagement plumbing.
//
//  SMAppService.mainApp is the modern (macOS 13+) replacement for
//  the old SMLoginItemSetEnabled API. It registers the .app itself
//  as a login item — when the user logs in, macOS launches us.
//
//  Behavior:
//   - On AppDelegate.applicationDidFinishLaunching, syncRegistration()
//     reconciles the SMAppService state with settings.launchAtLogin:
//     toggle ON → register if not already; toggle OFF → unregister.
//   - SettingsView's launchAtLogin toggle calls syncRegistration on
//     save so changes take effect immediately (no need to relaunch).
//   - Failures are logged but non-fatal — the user can always fall
//     back to System Settings → Login Items if SMAppService refuses.
//

import Foundation
import ServiceManagement

enum LaunchAtLogin {

    /// Reconcile the actual login-item registration with the value in
    /// settings.launchAtLogin. Idempotent — safe to call repeatedly.
    /// Logs the resulting status explicitly so we can tell the
    /// difference between "registered + will launch" (.enabled) and
    /// "registered + waiting for user to approve in System Settings"
    /// (.requiresApproval) — the latter looks identical to the former
    /// in osascript output but doesn't actually launch on boot.
    static func syncRegistration() {
        let want = SettingsStore.shared.current.launchAtLogin
        let service = SMAppService.mainApp
        let beforeStatus = service.status
        NSLog("%@", "[LaunchAtLogin] entry status=\(statusName(beforeStatus)) want=\(want)")

        if want && beforeStatus != .enabled {
            do {
                try service.register()
            } catch {
                NSLog("%@", "[LaunchAtLogin] WARNING: register failed: \(error.localizedDescription)")
                return
            }
        } else if !want && beforeStatus == .enabled {
            do {
                try service.unregister()
            } catch {
                NSLog("%@", "[LaunchAtLogin] WARNING: unregister failed: \(error.localizedDescription)")
                return
            }
        }

        let afterStatus = service.status
        NSLog("%@", "[LaunchAtLogin] after sync status=\(statusName(afterStatus))")
        if afterStatus == .requiresApproval {
            NSLog("[LaunchAtLogin] *** ACTION REQUIRED: open System Settings → General → Login Items & Extensions → enable KrevonPlayer. macOS won't auto-launch us until you approve.")
        }
    }

    private static func statusName(_ s: SMAppService.Status) -> String {
        switch s {
        case .notRegistered:    return "notRegistered"
        case .enabled:          return "enabled"
        case .requiresApproval: return "requiresApproval"
        case .notFound:         return "notFound"
        @unknown default:       return "unknown(\(s.rawValue))"
        }
    }

    /// Read-only accessor used by SettingsView to show the actual state
    /// (in case it drifts from the toggle for some reason — e.g. user
    /// manually removed us via System Settings).
    static var isRegistered: Bool {
        SMAppService.mainApp.status == .enabled
    }
}
