//
//  GenreCatalog.swift
//  KrevonPlayer
//
//  Swift mirror of krevon/genres.py. Reads `confs/genres.json` from the
//  synced confs directory and exposes:
//
//      GenreCatalog.shared.isGenre("sitcoms")        // Bool
//      GenreCatalog.shared.shows(in: "sitcoms")      // [String]
//      GenreCatalog.shared.color(forTag: "Cheers")   // Color?
//
//  The Mac player doesn't *expand* genres at scheduling time — master
//  already did that before shipping the schedule. We only need to know
//  the GENRE COLOR for a given show name so the guide grid can tint
//  cells. `color(forTag:)` is "first genre that contains this show
//  wins," same tie-break rule as the Python side.
//
//  File format (matches krevon/genres.py):
//      {
//        "sitcoms":  { "shows": ["Cheers", "Golden_Girls"], "color": "#F5C518" },
//        "dramas":   ["Sopranos", "ER"]              // shorthand also accepted
//      }
//
//  Reload model: the file's mtime is checked on every public call. If
//  it changed since the last load we re-read. That's cheap (one stat
//  per call) and means genres.json edits propagate without a player
//  restart, the same way GuideConfig.load() works.
//

import Foundation
import SwiftUI

/// Parsed entry for one genre.
struct GenreSpec {
    let name: String
    let shows: [String]
    /// Parsed SwiftUI color for the genre, or nil if no color was set
    /// (or the configured value didn't parse). Renderers should treat
    /// nil as "don't draw a stripe."
    let color: Color?
}

final class GenreCatalog {

    static let shared = GenreCatalog()

    private let queue = DispatchQueue(label: "krevon.genre-catalog", qos: .utility)
    private var loadedMtime: Date? = nil
    private var byName: [String: GenreSpec] = [:]
    /// First-match-wins index: show name → color of the first genre
    /// (in dictionary iteration order) that contains it. Built when
    /// `byName` is rebuilt; nil means "we haven't loaded yet."
    private var colorByShow: [String: Color] = [:]

    private init() {}

    // MARK: - Public API

    func isGenre(_ tag: String) -> Bool {
        ensureFresh()
        return queue.sync { byName[tag] != nil }
    }

    func shows(in genre: String) -> [String] {
        ensureFresh()
        return queue.sync { byName[genre]?.shows ?? [] }
    }

    /// Color associated with the genre that contains `tag`, or nil.
    /// `tag` here is the show name on a catalog entry (e.g. "Cheers"),
    /// NOT the genre name — the master-side scheduler has already
    /// resolved the genre to a specific show by the time the guide
    /// renders blocks.
    func color(forTag tag: String) -> Color? {
        ensureFresh()
        return queue.sync { colorByShow[tag] }
    }

    /// Force-reload on next call. Used by tests / a future "user
    /// edited genres.json from the studio app, refresh now" hook.
    func invalidate() {
        queue.sync {
            loadedMtime = nil
        }
    }

    // MARK: - Loading

    /// Re-read genres.json if the file's mtime advanced since the last
    /// successful load. Tolerant: file missing or malformed leaves the
    /// in-memory map empty, which means `isGenre` returns false and
    /// `color(forTag:)` returns nil — the guide just doesn't draw
    /// stripes, which is the right "feature off" behavior.
    private func ensureFresh() {
        let path = Storage.confsDir.appendingPathComponent("genres.json")
        let attrs = try? FileManager.default.attributesOfItem(atPath: path.path)
        let mtime = attrs?[.modificationDate] as? Date

        queue.sync {
            // No file → drop any cached entries, mark as "loaded empty"
            // so we don't re-stat-and-fail on every call.
            guard let mtime = mtime else {
                if loadedMtime != nil {
                    byName.removeAll()
                    colorByShow.removeAll()
                    loadedMtime = nil
                }
                return
            }
            if loadedMtime == mtime { return }   // up to date
            reloadLocked(path: path, mtime: mtime)
        }
    }

    /// Must be called inside `queue.sync`. Replaces the in-memory maps
    /// atomically — readers between calls always see a consistent view.
    private func reloadLocked(path: URL, mtime: Date) {
        guard
            let data = try? Data(contentsOf: path),
            let raw  = try? JSONSerialization.jsonObject(with: data) as? [String: Any]
        else {
            NSLog("%@", "[GenreCatalog] could not read/parse \(path.path) — feature disabled")
            byName.removeAll()
            colorByShow.removeAll()
            loadedMtime = mtime   // remember mtime so we don't re-fail every tick
            return
        }

        var newByName: [String: GenreSpec] = [:]
        var newColorByShow: [String: Color] = [:]
        // Track which genre claimed each show so we can log a clear
        // warning when a second colored genre tries to re-claim it.
        var claimedBy: [String: String] = [:]

        // Iterate genres in alphabetical order of name so the
        // "first colored genre wins" tie-break is DETERMINISTIC.
        // JSONSerialization returns an unordered Dictionary, so
        // without sorting the same genres.json could produce
        // different colors across launches — and the Mac could
        // disagree with the Linux Tk guide. Alphabetical was chosen
        // (vs. file insertion order) because it's stable across
        // round-trips through any JSON tooling that may rewrite
        // the file (the future Studio admin page included).
        let sortedNames = raw.keys.sorted()
        for genreName in sortedNames {
            guard let value = raw[genreName] else { continue }
            let spec = parseSpec(name: genreName, value: value)
            // Skip genres with empty / invalid shows lists — same as
            // the Python side's permissive parse.
            guard !spec.shows.isEmpty else {
                NSLog("%@", "[GenreCatalog] skipping genre '\(genreName)' — no shows")
                continue
            }
            newByName[genreName] = spec
            if let color = spec.color {
                for show in spec.shows {
                    if let owner = claimedBy[show] {
                        // Already claimed by an earlier (alphabetically
                        // prior) colored genre. Log so the user can
                        // see what's happening; do NOT overwrite.
                        // Genres with no color don't appear here at
                        // all (saturday_morning style "grouping
                        // buckets"), so this only fires for true
                        // ambiguity between two colored genres.
                        NSLog("%@", "[GenreCatalog] show '\(show)' is in multiple colored genres — keeping color from '\(owner)', ignoring '\(genreName)'")
                        continue
                    }
                    newColorByShow[show] = color
                    claimedBy[show] = genreName
                }
            }
        }

        byName = newByName
        colorByShow = newColorByShow
        loadedMtime = mtime
    }

    /// Accept both shapes:
    ///     "sitcoms": ["Cheers", "Golden_Girls"]
    ///     "sitcoms": { "shows": [...], "color": "#F5C518" }
    private func parseSpec(name: String, value: Any) -> GenreSpec {
        // Shorthand list form.
        if let list = value as? [String] {
            return GenreSpec(name: name, shows: cleanedShows(list), color: nil)
        }
        // Object form.
        if let obj = value as? [String: Any] {
            let shows = (obj["shows"] as? [String]).map(cleanedShows) ?? []
            var color: Color? = nil
            if let hex = obj["color"] as? String {
                color = parseHexColor(hex)
                if color == nil {
                    NSLog("%@", "[GenreCatalog] genre '\(name)' has unparseable color '\(hex)' — ignoring")
                }
            }
            return GenreSpec(name: name, shows: shows, color: color)
        }
        // Anything else → empty (will be dropped by the caller).
        NSLog("%@", "[GenreCatalog] genre '\(name)' has unsupported value shape — skipping")
        return GenreSpec(name: name, shows: [], color: nil)
    }

    /// Drop empty / whitespace-only show names. Matches Python's
    /// list comprehension that filters falsy strings.
    private func cleanedShows(_ raw: [String]) -> [String] {
        raw.compactMap {
            let s = $0.trimmingCharacters(in: .whitespacesAndNewlines)
            return s.isEmpty ? nil : s
        }
    }

    /// Parse `#RGB`, `#RRGGBB`, or `#RRGGBBAA`. Anything else returns
    /// nil and the caller logs + drops the color.
    private func parseHexColor(_ raw: String) -> Color? {
        var s = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard s.hasPrefix("#") else { return nil }
        s.removeFirst()

        // Expand #RGB → #RRGGBB by doubling each nibble.
        if s.count == 3 {
            s = s.map { "\($0)\($0)" }.joined()
        }
        guard s.count == 6 || s.count == 8 else { return nil }
        guard let v = UInt32(s, radix: 16) else { return nil }

        let r, g, b, a: Double
        if s.count == 8 {
            r = Double((v >> 24) & 0xff) / 255.0
            g = Double((v >> 16) & 0xff) / 255.0
            b = Double((v >>  8) & 0xff) / 255.0
            a = Double( v        & 0xff) / 255.0
        } else {
            r = Double((v >> 16) & 0xff) / 255.0
            g = Double((v >>  8) & 0xff) / 255.0
            b = Double( v        & 0xff) / 255.0
            a = 1.0
        }
        return Color(.sRGB, red: r, green: g, blue: b, opacity: a)
    }
}
