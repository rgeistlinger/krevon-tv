//
//  HostGuard.swift
//  KrevonPlayer
//
//  DNS rebinding guard (release review 2026-12-04). A hostile web page
//  can point its own name at this TV's address; the browser then treats
//  the player API as that page's own site, and MutationOriginGuard sees
//  Origin == Host and lets it through. Such requests are addressed to a
//  name this TV doesn't answer to, so they are refused (421) before any
//  route runs. Mac counterpart of the server's request_guard host check.
//
//  Answered to:
//    * no Host header (old native clients)
//    * any IP address literal: 127.0.0.1, ::1, a LAN or VPN address
//      (rebinding needs a DNS name, so a bare address is never one)
//    * localhost, single-word names, and home-network suffixes
//      (.local Bonjour names included — they never resolve from the
//      internet)
//    * the configured master's host
//

import Foundation
import Vapor

struct HostGuard: AsyncMiddleware {

    /// Home-network suffixes, as the server's request_trust.py.
    private static let localSuffixes = [
        ".local", ".lan", ".home", ".internal", ".home.arpa", ".localdomain",
    ]

    func respond(to request: Request, chainingTo next: AsyncResponder) async throws -> Response {
        let raw = request.headers.first(name: .host) ?? ""
        let host = Self.normalize(raw)
        if host.isEmpty || Self.isAllowed(host) {
            return try await next.respond(to: request)
        }
        Self.logRefusal(host, path: request.url.path)
        let body = #"{"detail":"This TV doesn't answer to that address."}"#
        let resp = Response(status: .misdirectedRequest, body: .init(string: body))
        resp.headers.replaceOrAdd(name: .contentType, value: "application/json")
        return resp
    }

    /// 'Example.com:7979' / '[::1]:7979' → bare lower-case host.
    static func normalize(_ value: String) -> String {
        var v = value.trimmingCharacters(in: .whitespaces).lowercased()
        if v.isEmpty { return "" }
        if v.hasPrefix("[") {
            if let close = v.firstIndex(of: "]") {
                v = String(v[v.index(after: v.startIndex)..<close])
            } else {
                v = v.trimmingCharacters(in: CharacterSet(charactersIn: "[]"))
            }
        } else if v.filter({ $0 == ":" }).count == 1, let colon = v.firstIndex(of: ":") {
            v = String(v[..<colon])
        }
        while v.hasSuffix(".") { v.removeLast() }
        return v
    }

    static func isAllowed(_ host: String) -> Bool {
        if isIPLiteral(host) { return true }
        if host == "localhost" || !host.contains(".") { return true }
        if localSuffixes.contains(where: { host.hasSuffix($0) }) { return true }
        if let m = SettingsStore.shared.current.masterURL,
           let mh = URL(string: m.trimmingCharacters(in: .whitespaces))?.host,
           normalize(mh) == host {
            return true
        }
        return false
    }

    private static func isIPLiteral(_ host: String) -> Bool {
        var h = host
        if let pct = h.firstIndex(of: "%") { h = String(h[..<pct]) }   // fe80::1%en0
        var a4 = in_addr()
        if inet_pton(AF_INET, h, &a4) == 1 { return true }
        var a6 = in6_addr()
        return inet_pton(AF_INET6, h, &a6) == 1
    }

    // One log line per refused name per hour, so a page hammering the
    // TV can't flood the log.
    private static let logLock = NSLock()
    nonisolated(unsafe) private static var lastLogged: [String: Date] = [:]

    private static func logRefusal(_ host: String, path: String) {
        let now = Date()
        logLock.lock()
        let due = now.timeIntervalSince(lastLogged[host] ?? .distantPast) > 3600
        if due {
            if lastLogged.count > 200 { lastLogged.removeAll() }
            lastLogged[host] = now
        }
        logLock.unlock()
        if due {
            NSLog("%@", "[HostGuard] refused a request addressed to unknown host '\(host)' (\(path))")
        }
    }
}
