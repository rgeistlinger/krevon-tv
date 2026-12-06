//
//  MutationOriginGuard.swift
//  KrevonPlayer
//
//  Vapor middleware that enforces an Origin allow-list on mutating
//  HTTP methods (POST / PUT / DELETE / PATCH). Without it, any web
//  page the user opens in a different browser tab can fetch
//  http://this-player:7979/player/commands/stop etc — the Mac
//  player has no portal login (LAN-trusted, by design), so the
//  only thing standing between a malicious open page and a
//  stop/savestate-delete/disable-channel was the page not
//  knowing the player's IP.
//
//  Allowed origins:
//    * Same-origin (request Origin matches the player's listen URL)
//    * The configured master URL's origin
//    * Missing Origin (curl-style; LAN-only HTTP, browser-bound
//      threat model only kicks in when a browser sets it)
//
//  This is browser CORS-bound enforcement. A determined attacker
//  with curl on the LAN can spoof Origin, which matches the
//  documented LAN-trust model — point of the middleware is to
//  block accidental cross-site hits from random tabs, not to be
//  a bulletproof auth layer.
//

import Foundation
import Vapor

struct MutationOriginGuard: AsyncMiddleware {

    private static let mutatingMethods: [HTTPMethod] = [.POST, .PUT, .DELETE, .PATCH]

    func respond(to request: Request, chainingTo next: AsyncResponder) async throws -> Response {
        let m = request.method
        let isMutating = Self.mutatingMethods.contains(where: { $0 == m })
        guard isMutating else {
            return try await next.respond(to: request)
        }
        // Browser-supplied Origin. Missing = curl/native client; we
        // let those through (LAN trust model). When a browser tab
        // sets Origin we enforce it.
        guard let origin = request.headers.first(name: .origin),
              !origin.isEmpty else {
            return try await next.respond(to: request)
        }
        let originLower = origin.lowercased()
        // Same-origin: Origin matches the request's own Host header.
        // This is the canonical CORS "same-origin" definition.
        // Whatever IP / hostname the page was served from, a fetch
        // back to that same origin is by construction not cross-site,
        // so it must always be permitted — independent of whether
        // the LAN IP happens to appear on the static allow-list.
        if let host = request.headers.first(name: .host),
           !host.isEmpty {
            let scheme = request.headers.first(name: "x-forwarded-proto")?
                .lowercased() ?? "http"
            let sameOrigin = "\(scheme)://\(host.lowercased())"
            if originLower == sameOrigin {
                return try await next.respond(to: request)
            }
        }
        if Self.allowedOrigins().contains(originLower) {
            return try await next.respond(to: request)
        }
        // Reject. Logged so the operator can debug if a legit page
        // is being blocked by an URL-mismatch.
        NSLog("%@", "[MutationOriginGuard] BLOCKED \(request.method) \(request.url.path) from origin=\(origin)")
        let resp = Response(status: .forbidden,
                            body: .init(string: #"{"detail":"origin not allowed"}"#))
        resp.headers.replaceOrAdd(name: .contentType, value: "application/json")
        return resp
    }

    /// Build the lowercased allow-list. Always includes localhost +
    /// 127.0.0.1 + the player's bonjour `<name>.local` on the listen
    /// port; adds the master URL's origin when settings has one.
    private static func allowedOrigins() -> Set<String> {
        var out = Set<String>()
        let port = SettingsStore.shared.current.serverPort
        for host in ["localhost", "127.0.0.1"] {
            out.insert("http://\(host):\(port)")
        }
        // Bonjour-name origin (e.g. http://krevon-living-room.local:7979).
        let bn = SettingsStore.shared.current.bonjourName
            .lowercased()
            .replacingOccurrences(of: " ", with: "-")
        if !bn.isEmpty {
            out.insert("http://\(bn).local:\(port)")
        }
        // LAN IP origin — best-effort; we don't always know our own
        // public-facing LAN IP at request time, but if the Bonjour
        // browser cached one for us we add it. Skipped if absent.
        // (Not strictly required: most browsers will use the
        // Bonjour name or localhost in practice.)
        if let masterURL = SettingsStore.shared.current.masterURL,
           let url = URL(string: masterURL),
           let scheme = url.scheme?.lowercased(),
           let host = url.host?.lowercased() {
            let p = url.port.map { ":\($0)" } ?? ""
            out.insert("\(scheme)://\(host)\(p)")
        }
        return out
    }
}
