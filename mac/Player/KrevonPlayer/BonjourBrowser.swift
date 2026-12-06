//
//  BonjourBrowser.swift
//  KrevonPlayer
//
//  Discovers other Krevon servers (master + sibling players) on the LAN
//  via mDNS. Used by SettingsView's "Browse network" button so a
//  first-run user doesn't have to type "192.168.1.10:7979".
//
//  We advertise ourselves as `_krevon._tcp` from BonjourAdvertiser;
//  master and bedroom advertise the same. Browse for that service type
//  and we get every Krevon instance on the network back.
//
//  Modern Network framework (NWBrowser) instead of legacy NetServiceBrowser
//  — better async behavior, no delegate-callback gymnastics, supported
//  on Catalina+ which is well below our deployment target.
//

import Foundation
import Network
import Observation

/// One discovered Krevon instance. role is best-effort: we infer it from
/// the bonjour TXT record (master/standalone/player) when available;
/// otherwise nil and the user picks based on hostname/URL.
struct DiscoveredMaster: Identifiable, Hashable {
    let id = UUID()
    let name: String
    let host: String     // e.g. "192.168.1.10"
    let port: Int
    let role: String?    // "master" / "player" / "standalone" / nil

    /// URL the user should configure as masterURL. Stripped of
    /// trailing slash so it composes cleanly with our endpoint paths.
    var url: String {
        "http://\(host):\(port)"
    }
}

@Observable
final class BonjourBrowser {

    /// All currently-visible instances. Updates as services come and go.
    private(set) var discovered: [DiscoveredMaster] = []

    /// True while a browse is active. SettingsView shows a spinner.
    private(set) var isBrowsing = false

    /// Flips true the first time `start()` is called, stays true
    /// for the lifetime of the instance. Lets the UI distinguish
    /// "user hasn't clicked Browse yet" from "Browse ran and
    /// returned nothing" so the latter can show a helpful empty-
    /// state hint about Local Network permission.
    private(set) var hasBrowsedAtLeastOnce = false

    private var browser: NWBrowser?
    /// Per-endpoint resolution tasks; we keep them so we can cancel on stop.
    private var resolvers: [NWEndpoint: NWConnection] = [:]

    /// Start discovering Krevon instances. Idempotent. Safe to call from
    /// the main thread (SwiftUI button handler).
    @MainActor
    func start() {
        guard !isBrowsing else { return }
        discovered = []

        // The plain `.bonjour(type:domain:)` descriptor returns
        // results with `metadata == .none` — TXT records aren't
        // captured. We rely on TXT to filter masters from players,
        // so use the `.bonjourWithTXTRecord` variant instead.
        let descriptor = NWBrowser.Descriptor.bonjourWithTXTRecord(type: "_krevon._tcp", domain: nil)
        let params = NWParameters()
        params.includePeerToPeer = false
        let browser = NWBrowser(for: descriptor, using: params)

        browser.browseResultsChangedHandler = { [weak self] results, _ in
            guard let self else { return }
            Task { @MainActor in
                self.handleResults(results)
            }
        }

        browser.stateUpdateHandler = { state in
            // No-op except for surface debug logging — the browseResults
            // handler is what actually drives `discovered`.
            if case .failed(let err) = state {
                NSLog("%@", "[BonjourBrowser] failed: \(err)")
            }
        }

        browser.start(queue: .main)
        self.browser = browser
        isBrowsing = true
        hasBrowsedAtLeastOnce = true
        NSLog("[BonjourBrowser] started")
    }

    @MainActor
    func stop() {
        browser?.cancel()
        browser = nil
        for (_, conn) in resolvers { conn.cancel() }
        resolvers = [:]
        isBrowsing = false
    }

    @MainActor
    private func handleResults(_ results: Set<NWBrowser.Result>) {
        // For each result, kick off a hostname/port resolution. NWBrowser
        // gives us NWEndpoint.service(name:type:domain:interface:) which
        // we can't directly turn into IP+port without a connection probe.
        for result in results {
            if case .service(let name, _, _, _) = result.endpoint {
                resolveEndpoint(result.endpoint, displayName: name, txt: result.metadata)
            }
        }
    }

    @MainActor
    private func resolveEndpoint(_ endpoint: NWEndpoint, displayName: String, txt: NWBrowser.Result.Metadata) {
        // Skip if we already have an in-flight resolution for this
        // endpoint (e.g. results changed but this one was already being
        // resolved).
        guard resolvers[endpoint] == nil else { return }

        // Pull role from the TXT record if present. The `.dictionary`
        // accessor returns whatever entries Network framework managed
        // to parse as UTF-8 strings; missing entries return nil.
        var role: String?
        if case .bonjour(let record) = txt {
            let dict = record.dictionary
            role = dict["role"]
            // Diagnostic so we can confirm what's actually in the
            // record — covers any future API drift.
            let pairs = dict.map { "\($0.key)=\($0.value)" }.sorted().joined(separator: " ")
            NSLog("%@", "[BonjourBrowser] TXT for \(displayName): \(pairs)")
        } else {
            NSLog("%@", "[BonjourBrowser] TXT metadata is NOT .bonjour for \(displayName) — case=\(txt)")
        }

        // Open a connection just long enough to resolve the endpoint to
        // a host + port pair, then cancel it. We never actually send
        // bytes. Without this dance NWBrowser gives us only the service
        // name, not addresses.
        let conn = NWConnection(to: endpoint, using: .tcp)
        conn.stateUpdateHandler = { [weak self] state in
            guard let self else { return }
            switch state {
            case .ready:
                Task { @MainActor in
                    self.didResolve(endpoint: endpoint, conn: conn, displayName: displayName, role: role)
                }
            case .failed, .cancelled:
                Task { @MainActor in
                    self.resolvers[endpoint] = nil
                }
            default:
                break
            }
        }
        resolvers[endpoint] = conn
        conn.start(queue: .main)
    }

    @MainActor
    private func didResolve(endpoint: NWEndpoint, conn: NWConnection, displayName: String, role: String?) {
        defer {
            conn.cancel()
            resolvers[endpoint] = nil
        }
        guard let remote = conn.currentPath?.remoteEndpoint,
              case .hostPort(let host, let port) = remote else {
            return
        }
        // Build a clean dotted IPv4 / bracketed IPv6 string. The
        // default IPv4Address description on recent macOS includes
        // a trailing `%<interface>` zone identifier and a textual
        // dump of the rawValue — interpolating it produced URLs
        // like `192.168.0.2290.000000e+00n0:4242` which are useless.
        // Build the string from the underlying bytes instead.
        let hostStr: String
        switch host {
        case .ipv4(let v4):
            let bytes = v4.rawValue
            if bytes.count == 4 {
                hostStr = "\(bytes[0]).\(bytes[1]).\(bytes[2]).\(bytes[3])"
            } else {
                // Fallback to Apple's debug description, stripped of
                // any zone identifier or trailing junk.
                hostStr = String(describing: v4)
                    .components(separatedBy: "%").first ?? String(describing: v4)
            }
        case .ipv6(let v6):
            let s = String(describing: v6)
                .components(separatedBy: "%").first ?? String(describing: v6)
            hostStr = "[\(s)]"
        case .name(let n, _): hostStr = n
        @unknown default:    return
        }
        let item = DiscoveredMaster(name: displayName, host: hostStr,
                                    port: Int(port.rawValue), role: role)
        // Dedupe by URL — same host:port means same instance even if
        // bonjour name changed mid-browse.
        if !discovered.contains(where: { $0.url == item.url }) {
            discovered.append(item)
            NSLog("%@", "[BonjourBrowser] discovered \(item.name) @ \(item.url) role=\(item.role ?? "?")")
        }
    }
}
