//
//  PermissionChecker.swift
//  KrevonPlayer
//
//  Detect + request the macOS permissions Krevon Player needs across
//  its feature surface. Used by the First-Run wizard to front-load
//  every prompt while the user has a keyboard attached, avoiding the
//  TV-mode UX disaster where a permission dialog pops up later with
//  no way to click Allow.
//
//  Permission types covered:
//    * Local Network (master HTTP) — Bonjour/multicast triggers it
//    * Bluetooth (game controllers) — CBManager.authorization
//
//  (Screen Recording was previously here for the per-player
//  ScreenCaptureKit Live TV path; that path was retired and the
//  player no longer needs TCC screen-capture access at all.)
//
//  Each permission has:
//    - check()   → current status (granted / denied / undetermined)
//    - request() → triggers the system prompt deterministically
//                  (best-effort; some prompts only fire on first
//                  ACTUAL use of the API and we have to provoke it)

import Foundation
import AppKit
import AVFoundation
import CoreBluetooth
import Darwin   // getifaddrs, IFF_UP/RUNNING/LOOPBACK, sockaddr_in, inet_ntop
import Network

/// State of a single permission as understood by the wizard.
enum PermissionState {
    case granted          // User explicitly granted (or it's pre-granted)
    case denied           // User explicitly denied (recoverable via Settings)
    case undetermined     // Never asked yet — request() will trigger prompt
    case unavailable      // Feature not applicable on this hardware/OS
}

/// One row in the wizard's permission table.
struct PermissionRow: Identifiable {
    let id: String        // stable key for the row (e.g. "local_network")
    let title: String     // user-facing label
    let why: String       // one-line "we need this for..." explanation
    let required: Bool    // true = wizard blocks Continue until granted
    let state: PermissionState
}

enum PermissionChecker {

    // ------------------------------------------------------------------
    // Local Network
    //
    // macOS gates non-loopback LAN traffic (Bonjour resolution, broad-
    // /multi-cast, raw TCP to non-localhost) behind a Local Network
    // permission since Sequoia. Krevon's player constantly talks to
    // master at 192.168.x.x — without this permission those calls hang
    // forever with no error. Status detection isn't first-class in
    // public API; the most reliable signal is whether a probe to the
    // configured master URL completes vs blocks.

    static func localNetworkState(masterURL: String?) async -> PermissionState {
        // Self-contained probe — try to send a UDP datagram to the
        // primary interface's subnet broadcast address. If the OS
        // accepts the send (no error in the completion handler),
        // Local Network is granted. If the OS returns "Operation not
        // permitted" (EPERM=1) the permission is denied/undetermined.
        //
        // We do NOT depend on a configured master URL anymore: that
        // path was useless on a fresh wizard run because the user
        // hasn't entered the master URL yet. The broadcast probe
        // works at any point in the wizard.
        guard let bcast = primarySubnetBroadcastAddress() else {
            // No usable LAN interface → can't determine. Surface as
            // undetermined so the wizard nudges the user to grant.
            return .undetermined
        }
        return await withCheckedContinuation { (cont: CheckedContinuation<PermissionState, Never>) in
            let conn = NWConnection(host: NWEndpoint.Host(bcast), port: 5353, using: .udp)
            let q = DispatchQueue.global(qos: .userInitiated)
            var resolved = false
            let resolve: (PermissionState) -> Void = { state in
                guard !resolved else { return }
                resolved = true
                conn.cancel()
                cont.resume(returning: state)
            }
            conn.start(queue: q)
            conn.send(content: Data([0x00]), completion: .contentProcessed { err in
                if let err = err {
                    let s = "\(err)"
                    NSLog("%@", "[PermissionChecker] LN probe send error: \(s)")
                    if s.contains("PolicyDenied") || s.contains("not permitted") {
                        resolve(.denied)
                    } else {
                        // Some other error (route, host unreachable) but
                        // the OS at least let us try → treat as granted.
                        resolve(.granted)
                    }
                } else {
                    resolve(.granted)
                }
            })
            // Hard timeout fallback — if neither the send completion
            // nor an error fired in 1.5s, treat as undetermined.
            q.asyncAfter(deadline: .now() + 1.5) {
                resolve(.undetermined)
            }
        }
    }

    /// Provoke the Local Network prompt.
    ///
    /// On macOS Sequoia, getting the system to actually surface the
    /// Local Network prompt (and register the app under
    /// Privacy → Local Network) requires the kernel to observe an
    /// outbound non-loopback packet. NWBrowser + multicast UDP are
    /// the documented triggers but BOTH can silently fail in NAT'd
    /// VM networks (UTM, Parallels) where multicast routing isn't
    /// available. Layer multiple triggers so SOMETHING gets through:
    ///
    ///   1) NWBrowser for our declared NSBonjourServices type
    ///   2) UDP send to mDNS multicast (224.0.0.251:5353)
    ///   3) UDP send to the local subnet broadcast (derived from our
    ///      own interface IP via getifaddrs) — this is the most
    ///      reliable trigger in NAT'd VMs since it routes to a real
    ///      LAN address the host network has a route for
    ///   4) TCP connect attempts to common private-range gateways
    ///      (192.168.0.1, 192.168.1.1, 10.0.0.1) — even when these
    ///      fail to connect, the outbound SYN packet is enough for
    ///      the kernel to register the app as a Local Network user
    ///
    /// All triggers are cancelled after 5s so we don't leak sockets.
    static func requestLocalNetwork() {
        NSLog("[PermissionChecker] requestLocalNetwork: firing triggers")
        let q = DispatchQueue.global(qos: .userInitiated)

        // 1. Bonjour browser
        let parameters = NWParameters()
        parameters.includePeerToPeer = false
        let browser = NWBrowser(
            for: .bonjour(type: "_krevon._tcp", domain: nil),
            using: parameters,
        )
        browser.start(queue: q)

        // 2. mDNS multicast
        let mdnsConn = NWConnection(host: "224.0.0.251", port: 5353, using: .udp)
        mdnsConn.start(queue: q)
        mdnsConn.send(content: Data([0x00]), completion: .contentProcessed { err in
            if let err = err {
                NSLog("%@", "[PermissionChecker] mDNS multicast send error: \(err)")
            }
        })

        // 3. Subnet broadcast — most reliable in NAT'd VMs
        if let bcast = primarySubnetBroadcastAddress() {
            NSLog("%@", "[PermissionChecker] subnet broadcast = \(bcast)")
            let bcastConn = NWConnection(host: NWEndpoint.Host(bcast), port: 5353, using: .udp)
            bcastConn.start(queue: q)
            bcastConn.send(content: Data([0x00]), completion: .contentProcessed { err in
                if let err = err {
                    NSLog("%@", "[PermissionChecker] broadcast send error: \(err)")
                }
                bcastConn.cancel()
            })
        } else {
            NSLog("[PermissionChecker] no usable LAN interface found")
        }

        // 4. TCP connects to common private gateways. Even failed
        //    connects cause the kernel to see outbound non-loopback SYNs.
        for gw in ["192.168.0.1", "192.168.1.1", "10.0.0.1"] {
            let c = NWConnection(host: NWEndpoint.Host(gw), port: 80, using: .tcp)
            c.stateUpdateHandler = { state in
                if case .ready = state { c.cancel() }
                if case .failed = state { c.cancel() }
                if case .cancelled = state { /* no-op */ }
            }
            c.start(queue: q)
        }

        // Cleanup pass.
        q.asyncAfter(deadline: .now() + 5.0) {
            browser.cancel()
            mdnsConn.cancel()
        }
    }

    /// Walk the interface list (getifaddrs) for the first IPv4 address
    /// on a non-loopback, up + running interface. Returns the
    /// directed-broadcast address for that subnet (host bits set to 1).
    /// Used as one of the triggers in requestLocalNetwork.
    private static func primarySubnetBroadcastAddress() -> String? {
        var ifap: UnsafeMutablePointer<ifaddrs>?
        guard getifaddrs(&ifap) == 0, let first = ifap else { return nil }
        defer { freeifaddrs(ifap) }
        var ptr: UnsafeMutablePointer<ifaddrs>? = first
        while let cur = ptr {
            defer { ptr = cur.pointee.ifa_next }
            let flags = Int32(cur.pointee.ifa_flags)
            // Skip down / loopback / point-to-point.
            if (flags & IFF_UP) == 0 { continue }
            if (flags & IFF_RUNNING) == 0 { continue }
            if (flags & IFF_LOOPBACK) != 0 { continue }
            guard let sa = cur.pointee.ifa_addr,
                  sa.pointee.sa_family == sa_family_t(AF_INET),
                  let nm = cur.pointee.ifa_netmask else { continue }
            let addr = sa.withMemoryRebound(to: sockaddr_in.self, capacity: 1) { $0.pointee.sin_addr.s_addr }
            let mask = nm.withMemoryRebound(to: sockaddr_in.self, capacity: 1) { $0.pointee.sin_addr.s_addr }
            // Skip APIPA 169.254/16.
            let firstByte = UInt8(addr & 0xff)
            let secondByte = UInt8((addr >> 8) & 0xff)
            if firstByte == 169 && secondByte == 254 { continue }
            // broadcast = (addr & mask) | ~mask
            let bcast = (addr & mask) | ~mask
            var inAddr = in_addr(s_addr: bcast)
            var buf = [CChar](repeating: 0, count: Int(INET_ADDRSTRLEN))
            inet_ntop(AF_INET, &inAddr, &buf, socklen_t(INET_ADDRSTRLEN))
            return String(cString: buf)
        }
        return nil
    }

    // ------------------------------------------------------------------
    // Bluetooth (game controllers)

    static func bluetoothState() -> PermissionState {
        switch CBManager.authorization {
        case .allowedAlways: return .granted
        case .denied, .restricted: return .denied
        case .notDetermined: return .undetermined
        @unknown default: return .undetermined
        }
    }

    /// Provoke the Bluetooth prompt by instantiating a CBCentralManager.
    /// Returns the manager so the caller can retain it (CB needs it
    /// alive long enough for macOS to surface the prompt).
    /// Returns nil + leaves the system as-is if anything goes wrong;
    /// caller can fall back to opening System Settings directly.
    @discardableResult
    static func requestBluetooth() -> CBCentralManager? {
        return CBCentralManager(delegate: nil, queue: nil)
    }

    /// Retained primer so the BT prompt actually surfaces (CB needs
    /// the manager alive). Held statically for the process lifetime.
    private static var _btPrimer: CBCentralManager?
    private static var _btPrimed = false

    /// One-shot: if Bluetooth permission has never been asked,
    /// trigger the macOS prompt now. Called when the Settings
    /// overlay first opens — a calm moment — so a player that was
    /// set up via .pkg upgrades (and never ran the first-run
    /// wizard's Permissions step) captures BT permission BEFORE the
    /// user navigates into the Bluetooth section + a scan, instead
    /// of the prompt landing on top of an empty device list.
    /// No-op if already asked (granted OR denied) or already primed
    /// this process.
    static func primeBluetoothIfUndetermined() {
        guard !_btPrimed else { return }
        _btPrimed = true
        guard bluetoothState() == .undetermined else { return }
        _btPrimer = requestBluetooth()
    }

    // ------------------------------------------------------------------
    // Screen Recording — no longer needed.
    //
    // The original per-player Live TV path used ScreenCaptureKit to
    // pull the connected display + ship it as local HLS, which
    // required Screen Recording TCC permission. That path was
    // retired when Live TV moved to a master-side broadcaster (the
    // player just plays an HLS URL the master serves). Krevon Player
    // no longer touches any screen-capture API. The wizard rows + the
    // CGRequestScreenCaptureAccess call were removed 2026-05-05;
    // existing installs that previously granted the permission can
    // revoke it via System Settings → Privacy → Screen Recording
    // without affecting playback.
}
