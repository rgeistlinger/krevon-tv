//
//  Screens.swift
//  KrevonPlayer
//
//  Krevon's own on-TV screens (release review 2026-11-28). The master
//  renders, per channel, a Station ID, a Goodnight and an Off-air loop
//  into runtime/screens/ and the runtime-asset sync brings them here
//  like any other runtime file — the player only picks the right file,
//  so a Mac shows exactly what a Linux TV shows. Mirrors
//  krevon/screens.py on the server; the file names and the Station ID
//  loop length must stay in step with it.
//

import Foundation

enum Screens {
    enum Kind: String {
        case id, goodnight, offair

        var suffix: String {
            switch self {
            case .id: return ".id.mp4"
            case .goodnight: return ".goodnight.mp4"
            case .offair: return ".offair.mp4"
            }
        }
    }

    /// Seconds in one seamless loop of the Station ID clip
    /// (screens.ID_SECONDS on the server).
    static let idSeconds: Double = 10.0

    /// The shipped filler stills a plan pads a short slot with. Only
    /// these become the Station ID; a filler the owner chose plays as is.
    static let fillerPaths: Set<String> = ["runtime/brb.png", "runtime/standby.png"]

    /// "Sitcom TV" -> "sitcom_tv": ASCII letters and digits, lower case;
    /// every run of anything else becomes one underscore.
    static func slug(_ name: String) -> String {
        var out = ""
        var sep = false
        for u in name.unicodeScalars {
            let v = u.value
            let ch: Character
            if (48...57).contains(v) || (97...122).contains(v) {
                ch = Character(u)
            } else if (65...90).contains(v) {
                ch = Character(Unicode.Scalar(UInt8(v + 32)))
            } else {
                sep = true
                continue
            }
            if sep && !out.isEmpty { out.append("_") }
            sep = false
            out.append(ch)
        }
        return out.isEmpty ? "station" : out
    }

    /// The channel's generated screen when it has been synced here.
    static func existing(_ stationName: String, _ kind: Kind) -> URL? {
        let url = Storage.runtimeDir
            .appendingPathComponent("screens")
            .appendingPathComponent(slug(stationName) + kind.suffix)
        return FileManager.default.fileExists(atPath: url.path) ? url : nil
    }

    /// A station's own file (sign_off_video / off_air_video), as
    /// krevon/screens.py resolves it on Linux: "runtime/…" from this
    /// TV's synced runtime folder, "media/…" streamed from the server.
    /// The generic shipped files are not "own" files.
    static func stationFile(_ configured: String?, generic: String) -> URL? {
        guard var p = configured?.trimmingCharacters(in: .whitespacesAndNewlines), !p.isEmpty else { return nil }
        if p.hasPrefix("./") { p.removeFirst(2) }
        guard p != generic, !p.contains("..") else { return nil }
        if p.hasPrefix("runtime/") {
            let url = Storage.runtimeDir.appendingPathComponent(String(p.dropFirst("runtime/".count)))
            return FileManager.default.fileExists(atPath: url.path) ? url : nil
        }
        if p.hasPrefix("media/"), let master = SettingsStore.shared.current.masterURL {
            let segs = p.split(separator: "/", omittingEmptySubsequences: true).map {
                String($0).addingPercentEncoding(withAllowedCharacters: .urlPathAllowed) ?? String($0)
            }
            return URL(string: "\(master)/media/stream/" + segs.joined(separator: "/"))
        }
        return nil
    }

    static func isGapFiller(_ path: String) -> Bool {
        var p = path.trimmingCharacters(in: .whitespacesAndNewlines)
        if p.hasPrefix("./") { p.removeFirst(2) }
        return fillerPaths.contains(p)
    }

    /// A gap of `duration` seconds as (start, end) slices of the looping
    /// clip. They add up to exactly the gap, so the schedule stays on
    /// time; the last slice is cut short cleanly.
    static func idPieces(duration: Double) -> [(Double, Double)] {
        var left = max(0, duration)
        var out: [(Double, Double)] = []
        while left > 0.001 {
            let take = min(idSeconds, left)
            out.append((0, take))
            left -= take
        }
        return out
    }
}
