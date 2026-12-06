//
//  RequestTrust.swift
//  KrevonPlayer
//
//  Who is a request to the local server really from? (2026-11-28)
//
//  One place for the network-level questions a few routes ask, so they
//  all answer them the same way. Mac counterpart of the server's
//  krevon/request_trust.py:
//
//    * Did it come straight from a device, or through a tunnel /
//      reverse proxy? A proxy running on this Mac (cloudflared,
//      tailscale serve, nginx) connects from loopback, so "the peer is
//      127.0.0.1" alone says nothing about who is on the other end.
//    * Is it this Mac itself, or a device on the home network?
//

import Foundation
import Vapor

enum RequestTrust {

    /// Headers a tunnel or reverse proxy adds. A request carrying any
    /// of them did not originate where the socket says it did.
    private static let forwardHeaders = [
        "cf-connecting-ip", "cf-ray", "x-forwarded-for", "x-forwarded-host",
        "x-real-ip", "forwarded", "true-client-ip",
    ]

    /// True when a proxy / tunnel relayed this request.
    static func wasForwarded(_ req: Request) -> Bool {
        forwardHeaders.contains { name in
            !(req.headers.first(name: name) ?? "")
                .trimmingCharacters(in: .whitespaces).isEmpty
        }
    }

    /// The socket peer (never a forwarded-for header).
    static func peerHost(_ req: Request) -> String {
        req.remoteAddress?.ipAddress ?? ""
    }

    /// The request was made ON this Mac, not relayed to it.
    static func isLoopbackRequest(_ req: Request) -> Bool {
        isLoopbackAddress(peerHost(req)) && !wasForwarded(req)
    }

    /// A device on the home network (or this Mac) connected directly.
    static func isLanRequest(_ req: Request) -> Bool {
        isPrivateAddress(peerHost(req)) && !wasForwarded(req)
    }

    // MARK: - Address classes

    static func isLoopbackAddress(_ host: String) -> Bool {
        guard let ip = parse(host) else { return false }
        switch ip {
        case .v4(let b): return b[0] == 127
        case .v6(let b): return b.dropLast().allSatisfy { $0 == 0 } && b[15] == 1
        }
    }

    /// Loopback, RFC 1918, link-local, CGNAT (Tailscale), and the IPv6
    /// unique-local / link-local ranges: 127/8, 10/8, 172.16/12,
    /// 192.168/16, 169.254/16, 100.64/10, ::1, fc00::/7, fe80::/10.
    static func isPrivateAddress(_ host: String) -> Bool {
        guard let ip = parse(host) else { return false }
        switch ip {
        case .v4(let b):
            if b[0] == 127 || b[0] == 10 { return true }
            if b[0] == 172 && (16...31).contains(b[1]) { return true }
            if b[0] == 192 && b[1] == 168 { return true }
            if b[0] == 169 && b[1] == 254 { return true }
            if b[0] == 100 && (64...127).contains(b[1]) { return true }
            return false
        case .v6(let b):
            if b.dropLast().allSatisfy({ $0 == 0 }) && b[15] == 1 { return true }
            if b[0] & 0xfe == 0xfc { return true }                    // fc00::/7
            if b[0] == 0xfe && (b[1] & 0xc0) == 0x80 { return true }  // fe80::/10
            return false
        }
    }

    private enum IP {
        case v4([UInt8])
        case v6([UInt8])
    }

    /// Numeric addresses only — a hostname is never "private" here.
    /// IPv4-mapped IPv6 (::ffff:a.b.c.d) is judged as the IPv4 it is.
    private static func parse(_ host: String) -> IP? {
        var h = host.trimmingCharacters(in: .whitespaces)
        if h.hasPrefix("[") && h.hasSuffix("]") { h = String(h.dropFirst().dropLast()) }
        if let pct = h.firstIndex(of: "%") { h = String(h[..<pct]) }   // fe80::1%en0
        if h.isEmpty { return nil }
        var a4 = in_addr()
        if inet_pton(AF_INET, h, &a4) == 1 {
            return .v4(withUnsafeBytes(of: a4.s_addr) { Array($0) })
        }
        var a6 = in6_addr()
        if inet_pton(AF_INET6, h, &a6) == 1 {
            let b = withUnsafeBytes(of: a6) { Array($0) }
            let mapped = b[0..<10].allSatisfy { $0 == 0 } && b[10] == 0xff && b[11] == 0xff
            return mapped ? .v4(Array(b[12..<16])) : .v6(b)
        }
        return nil
    }
}
