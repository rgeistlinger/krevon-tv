//
//  SetupRoutes.swift
//  KrevonPlayer
//
//  POST /system/setup/save — translates the shared browser-wizard
//  payload into Settings + persists. Mirrors the Linux player's
//  /system/setup/save endpoint so a phone-side browser hitting either
//  platform's wizard goes through the same JSON contract.
//
//  Mac vs Linux differences:
//   * Mac doesn't enforce a setup token (decision 2). The SwiftUI
//     wizard runs locally on the GUI; for cross-LAN browser-wizard
//     access we'd want a token, but that's a Phase 6+ improvement
//     deferred to when we bundle setup.html as a Mac resource.
//   * On Linux the player exits after save so systemd restarts it
//     into normal mode. On Mac we simply Settings.update and the
//     SwiftUI wizard's onClose closes the sheet — restart isn't
//     needed because we're already running in the same process.
//   * Mac's payload also drops you straight into NowShowing (the
//     SwiftUI wizard transitions that way).
//
//  GET /system/setup/status — wizard pollable to check whether the
//  marker is present. Used by future phone-browser flows to know
//  when to switch from "configuring" to "complete" UI.
//

import Foundation
import Vapor
import Network
import os

enum SetupRoutes {

    /// One-shot Bonjour browse for `_krevon._tcp` peers,
    /// filtered to services advertising `role=master`. Powers the
    /// browser-wizard's "Browse" button when the wizard is hitting
    /// the Mac player. Mirrors the Linux /system/setup/discover
    /// endpoint shape so the same wizard JS works against either
    /// platform.
    ///
    /// Synchronous-feel async: starts an NWBrowser, lets it run for
    /// `timeoutSeconds`, snapshots whatever resolved by then, returns.
    /// Resolves each endpoint via a throwaway connection (the same
    /// pattern BonjourBrowser uses for the SwiftUI list).
    static func discoverMasters(timeoutSeconds: Double = 2.5) async -> [DiscoveredMaster] {
        // Box the mutable accumulators in a reference type so the
        // @Sendable browser handler closures can capture them by
        // reference without Swift 6 strict-concurrency yelling about
        // var-capture-into-sendable. Mutation is still serialized by
        // the existing NSLock; this class just gives the captured
        // identity a stable reference type. (Named `Accum`/`accum`
        // not `State` because NWConnection's stateUpdateHandler param
        // is also named `state`.)
        final class Accum: @unchecked Sendable {
            var found: [String: DiscoveredMaster] = [:]
            var resolvers: [NWEndpoint: NWConnection] = [:]
        }
        let accum = Accum()
        return await withCheckedContinuation { (cont: CheckedContinuation<[DiscoveredMaster], Never>) in
            let queue = DispatchQueue(label: "krevon.discover-masters")
            // bonjourWithTXTRecord — the plain .bonjour variant
            // returns results with metadata=.none, which means we
            // can't read the role= field and the master filter
            // skips everything.
            let descriptor = NWBrowser.Descriptor.bonjourWithTXTRecord(type: "_krevon._tcp", domain: nil)
            let params = NWParameters()
            params.includePeerToPeer = false
            let browser = NWBrowser(for: descriptor, using: params)
            let lock = NSLock()

            browser.browseResultsChangedHandler = { results, _ in
                for result in results {
                    guard case .service(let name, _, _, _) = result.endpoint else { continue }
                    // Pull role into a `let` immediately so the
                    // sendable stateUpdateHandler closure below
                    // captures an immutable copy (Swift 6 flags
                    // captured `var`s).
                    let role: String? = {
                        if case .bonjour(let record) = result.metadata {
                            return record.dictionary["role"]
                        }
                        return nil
                    }()
                    // Strict role=master filter. The user is picking
                    // the master here; surfacing players/standalones
                    // risks misconfiguration. Older masters that don't
                    // advertise role need to be rebuilt — they're not
                    // findable until they do.
                    if (role ?? "").lowercased() != "master" { continue }
                    lock.lock(); defer { lock.unlock() }
                    // Skip THIS result if we've already started resolving
                    // it; was `return` historically, which exited the
                    // entire batch handler the moment it hit any
                    // already-known endpoint and silently dropped every
                    // remaining result in the same callback.
                    if accum.resolvers[result.endpoint] != nil { continue }
                    let conn = NWConnection(to: result.endpoint, using: .tcp)
                    accum.resolvers[result.endpoint] = conn
                    conn.stateUpdateHandler = { state in
                        if case .ready = state {
                            if let remote = conn.currentPath?.remoteEndpoint,
                               case .hostPort(let host, let port) = remote {
                                // Build dotted IPv4 from raw bytes —
                                // `\(v4)` on recent macOS produces
                                // garbage like "192.168.0.2290.0e+00n0".
                                let hostStr: String
                                switch host {
                                case .ipv4(let v4):
                                    let bytes = v4.rawValue
                                    if bytes.count == 4 {
                                        hostStr = "\(bytes[0]).\(bytes[1]).\(bytes[2]).\(bytes[3])"
                                    } else {
                                        hostStr = String(describing: v4)
                                            .components(separatedBy: "%").first ?? String(describing: v4)
                                    }
                                case .ipv6(let v6):
                                    let s = String(describing: v6)
                                        .components(separatedBy: "%").first ?? String(describing: v6)
                                    hostStr = "[\(s)]"
                                case .name(let n, _): hostStr = n
                                @unknown default: return
                                }
                                let item = DiscoveredMaster(
                                    name: name, host: hostStr,
                                    port: Int(port.rawValue), role: role
                                )
                                lock.lock()
                                accum.found[item.url] = item
                                lock.unlock()
                            }
                            conn.cancel()
                        } else if case .failed = state {
                            conn.cancel()
                        }
                    }
                    conn.start(queue: queue)
                }
            }
            browser.start(queue: queue)

            queue.asyncAfter(deadline: .now() + timeoutSeconds) {
                browser.cancel()
                lock.lock()
                let snapshot = Array(accum.found.values).sorted { $0.name.lowercased() < $1.name.lowercased() }
                lock.unlock()
                for (_, conn) in accum.resolvers { conn.cancel() }
                cont.resume(returning: snapshot)
            }
        }
    }


    /// Wizard payload shape. Matches the Linux Python /system/setup/save
    /// JSON contract exactly so the shared /static/setup.html wizard
    /// can POST without platform-detection logic.
    struct Payload: Content {
        var masterURL: String
        var bonjourName: String
        var bonjourEnabled: Bool?
        var kioskMode: Bool?
        var serverPort: Int?
        // Legacy fields retired 2026-04-29. Old wizard payloads still
        // send these; we decode and discard so first-run upgrades from
        // older builds don't 400.
        //   - liveStreamEnabled: per-player screen-capture livetv
        //   - mediaAccessMode:   pre-master-direct-streaming era
        var liveStreamEnabled: Bool?
        var mediaAccessMode: String?
        // Required by the review P1-03 hardening: claim PIN must match
        // the value generated at server start (written to the macOS
        // system log only — Console.app / `log show --predicate
        // 'subsystem == "tv.krevon.player"'`; never to the log file).
        // Optional in the type so older payloads decode cleanly; the
        // /system/setup/save handler enforces presence + match.
        var setupToken: String?
    }

    /// The setup PIN goes to the macOS system log ONLY. NSLog / stderr
    /// end up in the player's log file, which GET /system/logs serves
    /// to anyone on the network; the system log needs an account on
    /// this Mac (Console.app, `log show`).
    private static let pinLog = os.Logger(subsystem: Bundle.main.bundleIdentifier ?? "tv.krevon.player",
                                           category: "setup")

    /// Generate the one-time setup PIN if we're sitting at a first-run
    /// box without one yet. Writes the PIN to the system log so a
    /// physically-present operator can grab it from Console.app or the
    /// device's screen (anyone reading the system log of a freshly-
    /// installed Mac mini IS the operator — that physical presence is
    /// the auth signal).
    /// Idempotent: returns early if setup already complete or a PIN
    /// already exists.
    @MainActor
    static func ensureSetupClaimToken() {
        let s = SettingsStore.shared.current
        if s.setupComplete { return }
        if let existing = s.setupClaimToken, !existing.isEmpty {
            pinLog.notice("setup PIN (existing): \(existing, privacy: .public)")
            NSLog("[SetupRoutes] setup PIN exists — see the system log (Console.app) on this Mac")
            return
        }
        // 6 numeric digits — typeable, brute-force-bounded by the
        // single-shot consumed-on-success semantics below.
        let pin = String(format: "%06d", Int.random(in: 0..<1_000_000))
        do {
            try SettingsStore.shared.update { s in
                s.setupClaimToken = pin
            }
            pinLog.notice("generated setup PIN: \(pin, privacy: .public) — required by /system/setup/save until setup completes")
            NSLog("[SetupRoutes] generated a setup PIN — see the system log (Console.app) on this Mac")
        } catch {
            NSLog("[SetupRoutes] failed to persist setup PIN: %@", String(describing: error))
        }
    }

    /// Bundled file lookup. Files live in KrevonPlayer/SetupResources/
    /// in the source tree and end up at the bundle root after Xcode's
    /// resource-copy phase (PBXFileSystemSynchronizedRootGroup auto-
    /// includes them). nil → bundle missing the file (build issue).
    private static func bundledResource(_ name: String, ext: String, contentType: String) -> Response? {
        guard let url = Bundle.main.url(forResource: name, withExtension: ext),
              let data = try? Data(contentsOf: url) else {
            return nil
        }
        var headers = HTTPHeaders()
        headers.add(name: "content-type", value: contentType)
        headers.add(name: "cache-control", value: "no-cache")
        return Response(status: .ok, headers: headers, body: .init(data: data))
    }

    /// True only when the player has no masterURL configured yet —
    /// i.e. it's still in the first-run wizard. After the wizard
    /// completes (or anytime SettingsStore later loses masterURL), we
    /// can fall through to the master proxy and stop serving the
    /// stale .app-bundled copy.
    private static func isPreSetup() -> Bool {
        let m = SettingsStore.shared.current.masterURL
        return (m ?? "").trimmingCharacters(in: .whitespaces).isEmpty
    }

    static func register(on app: Application) {

        // ----- Bundled setup wizard static files ----------------------
        // PRE-SETUP: serve from Bundle so a freshly-installed Mac (no
        // masterURL configured yet) can load the wizard locally without
        // depending on master being up.
        //
        // POST-SETUP: defer to PPVRoutes.proxyGET so master is the
        // single source of truth for portal.css / setup.* — otherwise
        // these files stay frozen at .app build time and drift further
        // from master with every portal change. (The bundled copies
        // exist purely for the first-run path; they have no business
        // overriding master once the player is paired.)

        app.get("static", "setup.html") { req async throws -> Response in
            if isPreSetup(),
               let r = bundledResource("setup", ext: "html", contentType: "text/html; charset=utf-8") {
                return r
            }
            return try await PPVRoutes.proxyGET(
                req: req, masterPath: req.url.path, masterQuery: req.url.query)
        }
        app.get("static", "setup.js") { req async throws -> Response in
            if isPreSetup(),
               let r = bundledResource("setup", ext: "js", contentType: "application/javascript; charset=utf-8") {
                return r
            }
            return try await PPVRoutes.proxyGET(
                req: req, masterPath: req.url.path, masterQuery: req.url.query)
        }
        app.get("static", "themes", "portal.css") { req async throws -> Response in
            if isPreSetup(),
               let r = bundledResource("portal", ext: "css", contentType: "text/css; charset=utf-8") {
                return r
            }
            return try await PPVRoutes.proxyGET(
                req: req, masterPath: req.url.path, masterQuery: req.url.query)
        }

        // GET /system/setup/discover — Bonjour browse, filter to
        // services advertising role=master, return JSON for the
        // browser-side wizard's "Browse" button. Mirrors the Linux
        // /system/setup/discover endpoint so the same wizard JS
        // works against either player platform.
        app.get("system", "setup", "discover") { req async throws -> Response in
            let masters = await SetupRoutes.discoverMasters(timeoutSeconds: 2.5)
            let items: [[String: Any]] = masters.map { m in
                [
                    "name": m.name,
                    "host": m.host,
                    "ip":   m.host,
                    "port": m.port,
                    "url":  m.url,
                    "role": (m.role ?? "unknown"),
                ]
            }
            let payload: [String: Any] = ["masters": items]
            let data = (try? JSONSerialization.data(withJSONObject: payload)) ?? Data("{\"masters\":[]}".utf8)
            var headers = HTTPHeaders()
            headers.add(name: "content-type", value: "application/json")
            return Response(status: .ok, headers: headers, body: .init(data: data))
        }

        // GET /system/setup/status
        // GET /system/setup/token — return the live setup PIN.
        // Localhost-only: a remote attacker can't simply ask for it
        // (they'd need to be physically at the box, or have shell
        // access — in which case they can read the system log
        // directly and skip this endpoint entirely). Mirrors the
        // Linux setup token endpoint shape.
        app.get("system", "setup", "token") { req -> Response in
            // Made on this Mac, not relayed by a tunnel / reverse proxy
            // running on it (which connects from loopback too).
            if !RequestTrust.isLoopbackRequest(req) {
                throw Abort(.forbidden, reason: "localhost only")
            }
            if SettingsStore.shared.current.setupComplete {
                throw Abort(.conflict, reason: "setup already complete")
            }
            let pin = SettingsStore.shared.current.setupClaimToken ?? ""
            if pin.isEmpty {
                throw Abort(.serviceUnavailable, reason: "setup PIN not yet provisioned")
            }
            let body = (try? JSONSerialization.data(withJSONObject: ["token": pin])) ?? Data("{}".utf8)
            var headers = HTTPHeaders()
            headers.add(name: "content-type", value: "application/json")
            return Response(status: .ok, headers: headers, body: .init(data: body))
        }

        app.get("system", "setup", "status") { _ -> Response in
            let payload: [String: Any] = [
                "setup_required": !SettingsStore.shared.current.setupComplete,
                "platform": "macOS",
            ]
            let data = (try? JSONSerialization.data(withJSONObject: payload)) ?? Data("{}".utf8)
            var headers = HTTPHeaders()
            headers.add(name: "content-type", value: "application/json")
            return Response(status: .ok, headers: headers, body: .init(data: data))
        }

        // POST /system/setup/save
        app.post("system", "setup", "save") { req async throws -> Response in
            // Strict refusal: if setup is already complete don't allow
            // overwrite — same hostile-LAN protection as Linux.
            if SettingsStore.shared.current.setupComplete {
                throw Abort(.conflict, reason: "setup already complete")
            }

            let payload: Payload
            do {
                payload = try req.content.decode(Payload.self)
            } catch {
                throw Abort(.badRequest, reason: "invalid JSON payload")
            }

            // Review P1-03: claim PIN gate. Matches the Linux-side
            // protocol (`X-Krevon-Setup-Token` header, localhost
            // exempt). The PIN was generated at server start when
            // setupComplete=false (see ensureSetupClaimToken) and
            // written to the system log only — operator pulls it from
            // Console.app or `log show --predicate 'subsystem ==
            // \"tv.krevon.player\"' --info`. Localhost is exempt
            // because the on-device wizard posts from 127.0.0.1.
            //
            // Header is the canonical source; payload field accepted
            // as fallback for older shared-wizard JS that puts the
            // PIN in the body.
            // Loopback with no proxy headers only: a tunnel or reverse
            // proxy on this Mac also connects from 127.0.0.1.
            let clientIP = RequestTrust.peerHost(req)
            if !RequestTrust.isLoopbackRequest(req) {
                if let wait = SetupPinLockout.lockedFor() {
                    throw Abort(.tooManyRequests,
                                reason: "too many wrong setup PINs — try again in \(Int(wait / 60) + 1) min")
                }
                let expectedPin = SettingsStore.shared.current.setupClaimToken ?? ""
                if expectedPin.isEmpty {
                    // Server hasn't generated one — bug in startup
                    // wiring. Fail closed so we never accept a
                    // missing-PIN claim from the LAN.
                    throw Abort(.serviceUnavailable, reason: "setup PIN not yet provisioned; restart the player")
                }
                let headerPin = (req.headers.first(name: "X-Krevon-Setup-Token") ?? "")
                    .trimmingCharacters(in: .whitespaces)
                let bodyPin = (payload.setupToken ?? "").trimmingCharacters(in: .whitespaces)
                let providedPin = !headerPin.isEmpty ? headerPin : bodyPin
                if providedPin.isEmpty {
                    throw Abort(.unauthorized, reason: "setup PIN required (check Console.app / system log on this Mac)")
                }
                if !krevonConstantTimeEqual(providedPin, expectedPin) {
                    NSLog("[SetupRoutes] setup PIN mismatch — refusing claim from %@", clientIP)
                    if SetupPinLockout.recordFailure() {
                        NSLog("[SetupRoutes] too many wrong setup PINs — claims refused for %d min",
                              Int(SetupPinLockout.lockSeconds / 60))
                    }
                    throw Abort(.unauthorized, reason: "incorrect setup PIN")
                }
                SetupPinLockout.reset()
            }

            // ----- Validate ----------
            let masterURL = payload.masterURL
                .trimmingCharacters(in: .whitespacesAndNewlines)
                .replacingOccurrences(of: "/+$", with: "", options: .regularExpression)
            guard masterURL.hasPrefix("http://") || masterURL.hasPrefix("https://") else {
                throw Abort(.badRequest, reason: "masterURL must start with http:// or https://")
            }
            let bonjourName = payload.bonjourName.trimmingCharacters(in: .whitespacesAndNewlines)
            guard !bonjourName.isEmpty, bonjourName.count <= 63 else {
                throw Abort(.badRequest, reason: "bonjourName required, max 63 chars")
            }
            let serverPort = payload.serverPort ?? PlayerServer.defaultPort
            guard (1024...65535).contains(serverPort) else {
                throw Abort(.badRequest, reason: "serverPort must be 1024-65535")
            }

            // ----- Apply ----------
            // SettingsStore is @Observable and bound to SwiftUI views
            // on the MainActor. Vapor handlers run on the event loop
            // (NOT MainActor), so writing directly here would race the
            // SwiftUI wizard's save() and could lose mutations under
            // last-write-wins semantics. Funnel through MainActor.run
            // so all SettingsStore writes from this codebase serialize
            // on the main queue.
            do {
                try await MainActor.run {
                    try SettingsStore.shared.update { s in
                        s.masterURL = masterURL
                        s.bonjourName = bonjourName
                        s.bonjourEnabled = payload.bonjourEnabled ?? true
                        s.kioskMode = payload.kioskMode ?? true
                        s.serverPort = serverPort
                        s.setupComplete = true
                        // Consume the one-time PIN. Setting nil here
                        // means a re-claim attempt from this same box
                        // would land in the setupComplete-true branch
                        // above (and 409); but if the operator ever
                        // resets setupComplete to false manually,
                        // ensureSetupClaimToken() generates a fresh
                        // PIN at next server start.
                        s.setupClaimToken = nil
                    }
                }
            } catch {
                throw Abort(.internalServerError, reason: "failed to persist settings: \(error)")
            }

            NSLog("%@", "[SetupRoutes] setup complete via /system/setup/save — masterURL=\(masterURL)")

            // Notify the SwiftUI layer so any open Settings sheet can
            // dismiss + the app can begin its post-first-run sync.
            await MainActor.run {
                NotificationCenter.default.post(name: .setupCompletedRemotely, object: nil)
            }

            let respPayload: [String: Any] = ["ok": true, "restart": false]
            let data = (try? JSONSerialization.data(withJSONObject: respPayload)) ?? Data("{}".utf8)
            var headers = HTTPHeaders()
            headers.add(name: "content-type", value: "application/json")
            return Response(status: .ok, headers: headers, body: .init(data: data))
        }
    }
}

/// Wrong setup PINs from the network: after `maxFailures` in a row,
/// every claim is refused for `lockSeconds` (the right PIN too), so the
/// six digits cannot be guessed. Counted for all senders together — a
/// guesser can change address. Requests made on this Mac never count.
enum SetupPinLockout {
    static let maxFailures = 5
    static let lockSeconds: TimeInterval = 10 * 60

    private static let lock = NSLock()
    nonisolated(unsafe) private static var failures = 0
    nonisolated(unsafe) private static var lockedUntil: Date?

    /// Seconds left on the lockout, nil when claims are open.
    static func lockedFor(now: Date = Date()) -> TimeInterval? {
        lock.lock(); defer { lock.unlock() }
        guard let until = lockedUntil else { return nil }
        if until <= now {
            lockedUntil = nil
            failures = 0
            return nil
        }
        return until.timeIntervalSince(now)
    }

    /// Count a wrong PIN. true when this one started a lockout.
    @discardableResult
    static func recordFailure(now: Date = Date()) -> Bool {
        lock.lock(); defer { lock.unlock() }
        failures += 1
        guard failures >= maxFailures else { return false }
        failures = 0
        lockedUntil = now.addingTimeInterval(lockSeconds)
        return true
    }

    static func reset() {
        lock.lock(); defer { lock.unlock() }
        failures = 0
        lockedUntil = nil
    }
}

extension Notification.Name {
    /// Posted when /system/setup/save completes successfully via a
    /// remote browser-wizard request (i.e. NOT via SwiftUI). Allows
    /// any open SettingsView sheet to react: dismiss, kick off an
    /// initial sync, refresh reachability — same things the SwiftUI
    /// save() does.
    static let setupCompletedRemotely = Notification.Name("KrevonSetupCompletedRemotely")
}
