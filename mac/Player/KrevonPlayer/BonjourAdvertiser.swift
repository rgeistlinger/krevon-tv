//
//  BonjourAdvertiser.swift
//  KrevonPlayer
//
//  Advertises this player on the local network via mDNS so Krevon Studio
//  (Mac admin) and KrevonRemote (iOS) can discover it without the user
//  having to type IP addresses. Same service type as the Python
//  player (`_krevon._tcp`) so existing client apps find us
//  unchanged.
//
//  TXT records carry enough metadata that a discovering client can
//  decide whether to talk to us without a follow-up HTTP call:
//    - role=player          (vs "master")
//    - version=1.0          (app marketing version)
//    - platform=macOS       (rough platform hint for UI badging)
//
//  Lifecycle: started from AppDelegate after the HTTP server binds
//  (so the advertised port is actually accepting connections), stopped
//  on app exit. If `settings.bonjourEnabled` is false we no-op.
//

import Foundation
import AppKit  // Just for the runtime warning when permission is missing.

// Singleton-ish; mutable state only touched from the main thread
// via NetService delegate callbacks + AppDelegate's start/stop
// calls. @unchecked Sendable lets the cross-actor captures (e.g.
// AppDelegate's notification observers that hold a weak reference
// to this object) compile cleanly under Swift 6 strict concurrency.
final class BonjourAdvertiser: NSObject, NetServiceDelegate, @unchecked Sendable {

    /// mDNS service type. Matches `krevon/bonjour.py` in the Python
    /// codebase exactly so existing Studio/Remote browsers find us.
    static let serviceType = "_krevon._tcp"

    private var service: NetService?

    /// Publish the advertisement using current Settings. Idempotent
    /// — calling start() while already published is a no-op.
    func start() {
        guard service == nil else { return }
        let settings = SettingsStore.shared.current
        guard settings.bonjourEnabled else {
            NSLog("[Bonjour] disabled in settings; not advertising")
            return
        }

        let name = settings.bonjourName
        let port = Int32(settings.serverPort)
        let svc = NetService(domain: "local.", type: Self.serviceType, name: name, port: port)
        svc.delegate = self
        // setup_required reflects whether this player still needs
        // first-run config. Discovering clients (Studio, iOS Remote)
        // can render a "Needs Setup" badge and deep-link the user
        // to the wizard URL instead of trying to talk to an
        // unconfigured API. Phase 7 of First-Run Wizard project.
        // setupComplete is the canonical source of truth — set true
        // by both the SwiftUI wizard's save() and SetupRoutes' POST
        // /system/setup/save. Storage.isFirstRun (file-existence)
        // flips false the moment SettingsStore writes a default file,
        // which can be much earlier than the user actually completes
        // setup, so it's not safe to OR in here.
        let setupRequired = !settings.setupComplete
        var txt: [String: Data] = [
            "role": Data("player".utf8),
            "version": Data(PlayerServer.appVersion.utf8),
            "platform": Data("macOS".utf8),
            "setup_required": Data((setupRequired ? "true" : "false").utf8),
        ]
        if setupRequired {
            // mDNS-resolvable URL so clients can open it without
            // resolving an IP. Filter to RFC 6335 / mDNS hostname-
            // safe chars (a-z, 0-9, hyphen) and collapse repeated
            // hyphens — protects against unicode, underscores,
            // ampersands, etc. flowing into a URL the QR encodes.
            // Kept short: TXT records have a 255-byte per-key limit;
            // total record best kept compact.
            let allowed: Set<Character> = Set("abcdefghijklmnopqrstuvwxyz0123456789-")
            var sanitized = String(settings.bonjourName.lowercased()
                .replacingOccurrences(of: " ", with: "-")
                .map { allowed.contains($0) ? $0 : "-" })
            // Collapse runs of hyphens, trim leading/trailing.
            while sanitized.contains("--") {
                sanitized = sanitized.replacingOccurrences(of: "--", with: "-")
            }
            sanitized = sanitized.trimmingCharacters(in: CharacterSet(charactersIn: "-"))
            // Truncate to RFC 1035 hostname label limit (63 chars)
            // + leave room so the full DNS name (label + ".local")
            // stays well under any practical limit.
            let safeName = sanitized.isEmpty ? "krevon" : String(sanitized.prefix(60))
            let setupURL = "http://\(safeName).local:\(settings.serverPort)/static/setup.html"
            txt["setup_url"] = Data(setupURL.utf8)
        }
        svc.setTXTRecord(NetService.data(fromTXTRecord: txt))
        svc.publish()
        self.service = svc
        NSLog("%@", "[Bonjour] publishing '\(name)' on port \(port) as \(Self.serviceType)")
    }

    /// Withdraw the advertisement. Safe to call without a prior start.
    func stop() {
        service?.stop()
        service = nil
    }

    /// Reset and republish — call after settings.bonjourName or
    /// .serverPort changes so the network reflects the new identity.
    func restart() {
        stop()
        start()
    }

    // MARK: - NetServiceDelegate

    func netServiceDidPublish(_ sender: NetService) {
        NSLog("%@", "[Bonjour] published successfully — name='\(sender.name)' port=\(sender.port)")
    }

    func netService(_ sender: NetService, didNotPublish errorDict: [String: NSNumber]) {
        NSLog("%@", "[Bonjour] publish FAILED: \(errorDict)")
    }
}
