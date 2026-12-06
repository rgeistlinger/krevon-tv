//
//  MasterURLResolver.swift
//  KrevonPlayer
//
//  Resolves relative image URLs that come from master into absolute
//  URLs anchored at the configured master_url. Master writes URLs
//  like:
//    /library/poster?realpath=...        (uploaded movie/special poster)
//    /library/season-poster?show_id=...  (uploaded season poster)
//    /library/episode-still?realpath=... (uploaded per-episode still)
//    /ppv/image/{channel}/{file}.jpg     (uploaded PPV poster, legacy path)
//
//  These all live on master's filesystem; the player has them in its
//  synced library_entries DB rows but doesn't have the bytes locally.
//  AsyncImage / URL(string:) treats these as relative refs that need
//  a base — without a base they fail to load. We prepend master's URL
//  so the OS image loader fetches from master directly.
//
//  Absolute URLs (TMDB CDN, anything starting with http/https) pass
//  through unchanged.
//

import Foundation

enum MasterURLResolver {

    /// Resolve a possibly-relative URL against `SettingsStore.shared
    /// .current.masterURL`. Returns nil only when the input is an
    /// empty string, or when a relative URL needs master_url but
    /// master_url isn't configured.
    static func resolve(_ raw: String?) -> URL? {
        guard let raw = raw, !raw.isEmpty else { return nil }
        // Already absolute → pass through.
        if raw.hasPrefix("http://") || raw.hasPrefix("https://") {
            return URL(string: raw)
        }
        // Looks like a relative URL we need to anchor.
        if raw.hasPrefix("/") {
            guard let base = SettingsStore.shared.current.masterURL,
                  !base.isEmpty else {
                return nil
            }
            // Trim trailing slash on base in case settings stored one.
            let trimmedBase = base.hasSuffix("/") ? String(base.dropLast()) : base
            return URL(string: trimmedBase + raw)
        }
        // Anything else (fragment, scheme-relative `//host/...`, etc.)
        // — best effort, hand to URL(string:) directly.
        return URL(string: raw)
    }
}
