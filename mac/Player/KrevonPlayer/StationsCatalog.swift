//
//  StationsCatalog.swift
//  KrevonPlayer
//
//  Loads the synced station configs from ~/Library/Application Support/
//  KrevonPlayer/confs/*.json. The configs are the source of truth for
//  "what channels exist on this player" — the SQLite liquid_blocks
//  table only knows about stations that have scheduled video content
//  ("standard" type), not web channels (Weather, PPV) or the
//  music / loop / streaming channels (which have their own playback
//  mechanisms).
//
//  This module is read-only and stateless: each call rescans the
//  confs/ directory. Cheap (~5 small JSON files) and means there's no
//  cache to invalidate after a master sync.
//
//  Each Krevon station config historically has a few possible shapes:
//    - flat:    { "network_name": "...", "network_type": "...", ... }
//    - nested:  { "station_conf": { "network_name": "...", ... } }
//  We accept both for compatibility with whatever master ships.
//

import Foundation

/// Subset of a station config relevant to player-side decisions.
/// The full master/admin config has ~40 fields; we only decode the
/// ones the player needs to choose how to play / display the station.
struct Station: Codable, Sendable, Equatable {
    let networkName: String
    let networkType: NetworkType    // "standard" | "web" | "guide" | …
    let channelNumber: Int
    /// Squeezed end credits on this live channel (station conf
    /// squeeze_credits, 2026-10-06). nil/false = off.
    let squeezeCredits: Bool?
    let webUrl: String?              // for web channels (PPV, Weather, etc)
    let contentDir: String?          // for standard / music / loop channels
    /// Optional human-readable blurb shown on the guide row for
    /// channels that don't have schedule data (web, music, etc).
    /// When unset, the guide falls back to a generic label like
    /// "Live Web Feed". Lets a station say something like "Punk rock
    /// from the 80s and 90s" instead of a generic label.
    let guideDescription: String?

    /// JavaScript snippet to inject into a web channel after page load.
    /// Used by stations like weather.com/retro that need a button
    /// click ("Start Retrocast") to begin playback. The JS body should
    /// return truthy when it actually did something (e.g. clicked the
    /// start button); the player wraps it in `(function(){ ... })()`
    /// before running so `return` works at top level.
    /// Match-1:1 with the Linux WebRender `web_inject_js` field.
    let webInjectJs: String?
    /// Milliseconds to wait after page load before the first injection
    /// attempt. Defaults to 3000 (Linux default) if unset.
    let webInjectDelay: Int?
    /// Milliseconds between recurring re-injection polls. Catches
    /// page resets (weather.com/retro times out and returns to the
    /// start screen). 0 disables polling. Defaults to 30000.
    let webInjectPoll: Int?
    /// Marks a `web` channel as a player-driven mini-app rather than a
    /// passive embedded page. v1 value: "music" — the WebView shows the
    /// browse/now-playing UI while mpv plays audio underneath (the one
    /// web channel where mpv is NOT stopped on tune-in). Matches the
    /// master station_conf `web_app` field + the Linux tuner check.
    let webApp: String?
    /// Preset 'scrambled premium channel' video effect — same enum as
    /// the Linux player's video_scramble_fx config. Applied as an mpv
    /// vf=lavfi=[...] filter when tuning to the station. nil or empty
    /// = no effect.
    let videoScrambleFx: String?
    /// For `network_type = "streaming"` stations: list of live URLs
    /// (usually HLS .m3u8). The first entry with a usable URL is the
    /// one we play. Nil on every other station type. Matches the
    /// master's station_conf.streams array shape (each entry has url +
    /// duration + title + optional media_type), but the player only
    /// cares about the URL today.
    let streams: [StreamEntry]?
    /// Emulator channel config. All fields optional — `emulatorSystem`
    /// drives per-system defaults in PlaybackController when the core
    /// / ROM dir aren't explicitly set. A channel config with just
    /// {networkType: "emulator", emulatorSystem: "nes"} is fully
    /// functional — defaults resolve to nestopia core + master's
    /// games/<system>/ subfolder served via /media/stream/.
    let emulatorSystem: String?   // "nes" | "snes" | "genesis" | "n64" | "ps1"
    let emulatorCore: String?     // libretro core name, e.g. "nestopia_libretro"
    let emulatorRomDir: String?   // master-side absolute path; resolved via /media/stream/
    let emulatorRom: String?      // single-ROM lock; basename or abs path
    /// When true (default), the libretro core's state is persisted on
    /// tune-out and restored on tune-in — channel-flipping resumes
    /// where you left off. When false, every tune-in is a fresh boot
    /// and tune-out doesn't write anything to disk. Use false for
    /// "demo" or "attract-mode" emulator channels where the goal is
    /// the title screen / opening cinematic, not progress.
    let emulatorPersistState: Bool?
    /// Whether to persist + auto-restore libretro SAVE STATE
    /// (retro_serialize / retro_unserialize) across tune-out/in.
    /// Default flipped to false 2026-05-01: the
    /// authentic save methods built into each game (SRAM battery
    /// backups, password systems, save rooms) are the right way to
    /// preserve progress, not a libretro-level "rewind to exact
    /// state" snapshot. Save-state restore was also the trigger for
    /// a Mesen NES PPU crash on tune-back (Mesen accepts a state
    /// then crashes on first scanline cycle — known issue with
    /// cross-build state compatibility). Stations explicitly set
    /// `emulator_persist_state: true` to opt in for demo / attract-
    /// mode use cases. Battery-backed SRAM persistence is a
    /// separate v1.1 follow-up.
    var persistEmulatorState: Bool { emulatorPersistState ?? false }
    /// "Hide from channel guide" admin toggle. When true, the station
    /// doesn't render in the Guide grid and channel up/down navigation
    /// skips it. Direct-tune (typing the channel number, or /player/
    /// channels/<n>) still works — matches Linux field_player.py's
    /// behavior and the UI copy in station_form.js. Defaults to false
    /// via decodeIfPresent so older configs without the field stay
    /// visible.
    let hidden: Bool?
    /// Convenience: treats nil as false so call sites can write
    /// `station.isHidden` without everyone unwrapping.
    var isHidden: Bool { hidden ?? false }
    /// On-screen channel info banner — fires on tune-in. Modeled on
    /// the on-TV guide's now-showing top-half (poster on the left,
    /// channel + show + episode line on the right). Replaces the
    /// legacy mpv corner channel-name flash.
    ///
    /// channelLogo: master-relative path to the station's logo
    /// image. Same image surface for every station type.
    /// infoBannerTitle / infoBannerSubtitle: fallback text used
    /// when no live show metadata is available (e.g. between
    /// scheduled blocks on a standard station, OR for station
    /// types that don't carry per-block episode info — loop /
    /// music / web / streaming / guide / emulator).
    let channelLogo: String?
    let infoBannerTitle: String?
    let infoBannerSubtitle: String?
    /// Filename the config came from (e.g. "weather.json"). Useful for
    /// debugging / showing in admin UIs. NOT part of the wire JSON —
    /// excluded from CodingKeys so JSONDecoder doesn't choke on its
    /// absence; set by StationsCatalog after decode.
    var sourceFile: String = ""
    /// A station's own Goodnight / Off-air files (sign_off_video,
    /// off_air_video): "runtime/…" (synced here) or "media/…" (on the
    /// server). Linux TVs played them; the Mac went straight from the
    /// generated screen to the generic one (release review 2026-12-04).
    var signOffVideo: String? = nil
    var offAirVideo: String? = nil

    struct StreamEntry: Codable, Sendable, Equatable {
        let url: String
        let title: String?
        let duration: Double?
        let mediaType: String?

        private enum CodingKeys: String, CodingKey {
            case url, title, duration, mediaType
        }
    }

    enum NetworkType: String, Codable, Sendable {
        case standard
        case web
        case guide
        case music
        case streaming
        case emulator
        case loop
        /// Time-anchored continuous shuffle from a single folder
        /// (recursive). Like `loop` but with a real schedule, so
        /// tune-away/back resumes correctly. Plays back-to-back
        /// videos with optional bumps at a configurable cadence.
        /// Routed to the same playback path as `standard` because
        /// both consume liquid_blocks via get_play_point — the
        /// difference is only in how master generates the blocks.
        case playlist
        case unknown

        init(from decoder: Decoder) throws {
            let raw = try decoder.singleValueContainer().decode(String.self)
            self = NetworkType(rawValue: raw.lowercased()) ?? .unknown
        }
    }

    /// True when this station's content lives in the schedule DB.
    /// Used to decide whether to consult ScheduleReader for "now playing".
    var hasSchedule: Bool { networkType == .standard || networkType == .playlist }

    // Excluding sourceFile so it isn't decoded from JSON (the configs
    // don't contain it; we attach it after the fact).
    private enum CodingKeys: String, CodingKey {
        case networkName, networkType, channelNumber, squeezeCredits, webUrl, contentDir, guideDescription, webInjectJs, webInjectDelay, webInjectPoll, webApp, videoScrambleFx, streams, hidden, emulatorSystem, emulatorCore, emulatorRomDir, emulatorRom, emulatorPersistState, channelLogo, infoBannerTitle, infoBannerSubtitle, signOffVideo, offAirVideo
    }
}

enum StationsCatalog {

    /// All stations sorted by channel number ascending. Empty array
    /// (not throwing) if confs/ doesn't exist yet — fresh install
    /// before first sync.
    static func all() throws -> [Station] {
        let dir = Storage.confsDir
        guard FileManager.default.fileExists(atPath: dir.path) else { return [] }

        let files = try FileManager.default.contentsOfDirectory(atPath: dir.path)
            .filter { $0.hasSuffix(".json") }
            .sorted()

        var result: [Station] = []
        for filename in files {
            let url = dir.appendingPathComponent(filename)
            do {
                let data = try Data(contentsOf: url)
                if let station = try parseStation(data: data, sourceFile: filename) {
                    result.append(station)
                }
            } catch {
                NSLog("%@", "[StationsCatalog] skip \(filename): \(error)")
            }
        }
        return result.sorted { $0.channelNumber < $1.channelNumber }
    }

    /// Look up by channel number. Returns nil if no station claims it.
    static func station(forChannel channel: Int) throws -> Station? {
        try all().first { $0.channelNumber == channel }
    }

    /// Look up by network name (case-insensitive — bedroom returned
    /// "Mov" but the file is "mov.json"; we shouldn't be picky).
    static func station(named name: String) throws -> Station? {
        let needle = name.lowercased()
        return try all().first { $0.networkName.lowercased() == needle }
    }

    // MARK: - Parsing

    /// Handles both flat and { "station_conf": {...} } nested shapes.
    /// Returns nil for files that don't look like a station config
    /// (e.g. someone dropped a README in the dir).
    private static func parseStation(data: Data, sourceFile: String) throws -> Station? {
        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase

        // Try flat first.
        if var s = try? decoder.decode(Station.self, from: data) {
            s.sourceFile = sourceFile
            return s
        }

        // Try nested.
        struct Wrapper: Decodable { let stationConf: Station }
        if let wrapped = try? decoder.decode(Wrapper.self, from: data) {
            var s = wrapped.stationConf
            s.sourceFile = sourceFile
            return s
        }

        return nil
    }
}
