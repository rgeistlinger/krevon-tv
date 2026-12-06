//
//  ScheduleReader.swift
//  KrevonPlayer
//
//  Reads the synced Krevon schedule out of the local SQLite mirror.
//  Given (station, current time) it returns "what should be playing
//  right now and how far into that file we should be." Same logic
//  the Python player runs to decide what to feed mpv next, ported
//  to Swift.
//
//  Schema:
//    liquid_blocks: one row per 30-min schedule slot per station
//      - station      TEXT     network_name (e.g. "TEST", "Mov", "Weather")
//      - start_time   TEXT     "yyyy-MM-dd HH:mm:ss" in master's local TZ
//      - end_time     TEXT     same shape
//      - liquid_type  TEXT     "LiquidBlock" | "LiquidOffAirBlock" | etc
//      - title        TEXT     human-friendly slot title
//      - plan_json    TEXT     JSON array of PlanItem (the actual play list)
//
//  Each plan item is a sub-clip the player walks through in order:
//      { path, skip, duration, is_stream, content_type, media_type }
//
//  The path is master-relative and uses the Krevon catalog convention
//  (e.g. "catalog/tv/Show/ep.mp4"). Resolving to a local file URL is
//  the caller's job via Storage.resolveContentPath() once we wire
//  playback. Schedule reader stays storage-agnostic.
//
//  TZ note: master's container runs America/New_York, so timestamps
//  are stored in that zone. We assume the player's local TZ matches —
//  trying to do cross-TZ in v1 invites bugs. If a player ever runs in
//  a different TZ from master we'll add explicit handling.
//

import Foundation
import SQLite

// MARK: - Models

/// One row from `liquid_blocks`. Times decoded into Date for comparison.
struct ScheduleBlock: Codable, Sendable {
    let id: Int64
    let station: String
    let liquidType: String
    let startTime: Date
    let endTime: Date
    let title: String
    /// Raw JSON string from the DB. Parse via `decodedPlan()` lazily —
    /// we don't want to deserialize the plan on every block listing.
    let planJson: String
    /// Raw `content_json` value from the DB. For simple LiquidBlock /
    /// LiquidOffAirBlock rows this is just an integer (the id of the
    /// catalog_entries row that the block points at); for more exotic
    /// block types (LiquidClipBlock, etc.) it can be a JSON array.
    /// Stored as raw text so callers can decide how to parse it
    /// (the guide enrichment lookup just casts to Int).
    let contentJson: String

    func decodedPlan() throws -> [PlanItem] {
        try JSONDecoder().decode([PlanItem].self, from: Data(planJson.utf8))
    }
}

/// TMDB / manual-override enrichment for a block, when it points at a
/// single catalog entry whose metadata has been filled in by master.
/// Both fields are optional — older content with no enrichment yet
/// just returns nils, and the guide falls back to the block title.
struct BlockEnrichment: Sendable {
    let showTitle: String?
    let episodeTitle: String?
    /// The catalog entry's `tag` column — the show / folder name like
    /// "Cheers". Used by the guide to look up genre coloring via
    /// GenreCatalog. nil for blocks whose content_json doesn't point
    /// at a single catalog row.
    let tag: String?
}

/// One item inside a block's plan_json. Field names match the wire
/// JSON exactly (snake_case) so we don't need a CodingKeys mapping.
struct PlanItem: Codable, Sendable, Equatable {
    let path: String
    let skip: Double
    let duration: Double
    let is_stream: Bool
    let content_type: String      // "feature" | "commercial" | "bump" | "off_air" | "carryover"
    let media_type: String        // "video" | "image" | etc
    /// File second the episode's end credits roll (master plan, after
    /// its last spoken line) — squeezed-credits stations shrink the
    /// picture there (2026-10-06). Absent on older plans.
    let credits_at: Double?
}

/// What should be on screen right now: which block we're in, which
/// item within that block, and how many seconds into that file the
/// player should resume / seek to.
struct CurrentItem: Codable, Sendable {
    let block: ScheduleBlock
    let item: PlanItem
    let offsetIntoItem: TimeInterval
    /// Convenience: where to actually seek mpv to (skip + offset).
    var resumeSeconds: TimeInterval { item.skip + offsetIntoItem }
}

// MARK: - Reader

enum ScheduleReader {

    /// The block that contains `date` for the given station, or nil if
    /// nothing is scheduled. Opens a fresh read-only connection per
    /// call — SQLite open is microseconds and saves us from holding a
    /// stale handle across master sync events that replace the DB file.
    static func currentBlock(station: String, at date: Date = Date()) throws -> ScheduleBlock? {
        let db = try openReadOnly()
        let nowString = timestampFormatter.string(from: date)

        // Raw SQL. SQLite.swift's typed expressions are clean for
        // schemas you own; for an externally-defined schema the raw
        // string is more honest about what we're querying.
        let stmt = try db.prepare("""
            SELECT id, station, liquid_type, start_time, end_time, title, plan_json, content_json
            FROM liquid_blocks
            WHERE station = ?
              AND start_time <= ?
              AND end_time > ?
            ORDER BY start_time DESC
            LIMIT 1
        """, station, nowString, nowString)

        for row in try stmt.rows() {
            guard
                let id = row[0] as? Int64,
                let stationName = row[1] as? String,
                let liquidType = row[2] as? String,
                let startStr = row[3] as? String,
                let endStr = row[4] as? String,
                let title = row[5] as? String,
                let planJson = row[6] as? String,
                let contentJson = row[7] as? String,
                let start = parseTimestamp(startStr),
                let end = parseTimestamp(endStr)
            else { continue }

            return ScheduleBlock(
                id: id,
                station: stationName,
                liquidType: liquidType,
                startTime: start,
                endTime: end,
                title: title,
                planJson: planJson,
                contentJson: contentJson
            )
        }
        return nil
    }

    /// Find the exact item to be playing at `date` on the given
    /// station, plus how many seconds into that file we should be.
    ///
    /// Defense-in-depth: if `secondsIntoBlock` lands past every plan
    /// entry's projected end (because plan durations underrun the
    /// block by a few hundred ms of float drift, or because the plan
    /// sums to slightly less than the block duration), pin to the
    /// LAST entry at its tail rather than returning nil. Returning
    /// nil here causes `loadInitialBlock` to bail with "no current
    /// item — idle" → no playback, OR (worse) the caller retries
    /// after the wall-clock crosses into the NEXT block, then plays
    /// the next block from frame 0 — exactly the "tune-in plays the
    /// wrong show from the start" bug documented in
    /// docs/upstream/BUG-block-boundary-tune-in.md. The fix lands at
    /// both layers: half-open block lookup in SQL above (already
    /// correct here) AND last-entry-fallback below.
    static func currentItem(station: String, at date: Date = Date()) throws -> CurrentItem? {
        guard let block = try currentBlock(station: station, at: date) else { return nil }
        let plan = try block.decodedPlan()
        let secondsIntoBlock = date.timeIntervalSince(block.startTime)

        var cursor: TimeInterval = 0
        for item in plan {
            let next = cursor + item.duration
            if secondsIntoBlock < next {
                return CurrentItem(
                    block: block,
                    item: item,
                    offsetIntoItem: secondsIntoBlock - cursor
                )
            }
            cursor = next
        }

        // Fallback: walked off the end of the plan. Pin to the last
        // entry near its tail so something plays. The 1-2 frames of
        // skip at block end is invisible vs the alternative of an
        // idle screen or a wrong-block tune-in.
        if let last = plan.last {
            let tailOffset = max(0, last.duration - 0.1)
            NSLog("%@", "[ScheduleReader] currentItem fallback for \(station): " +
                  "secondsIntoBlock=\(String(format: "%.2f", secondsIntoBlock)) " +
                  "plan_total=\(String(format: "%.2f", cursor)) — pinning to last item " +
                  "(\(plan.count - 1)) at tail offset \(String(format: "%.2f", tailOffset))s")
            return CurrentItem(
                block: block,
                item: last,
                offsetIntoItem: tailOffset
            )
        }
        return nil
    }

    /// Get the block playing immediately AFTER the current time on
    /// `station`. Used by the Guide channel to render "next" info.
    /// Returns nil if there's no block scheduled past now.
    static func nextBlock(station: String, after date: Date = Date()) throws -> ScheduleBlock? {
        return try upcomingBlocks(station: station, after: date, limit: 1).first
    }

    /// The blocks starting after `date` on `station`, in order (the
    /// squeezed-credits promo's LATER list).
    static func upcomingBlocks(station: String, after date: Date = Date(),
                               limit: Int) throws -> [ScheduleBlock] {
        let db = try openReadOnly()
        let nowString = timestampFormatter.string(from: date)

        let stmt = try db.prepare("""
            SELECT id, station, liquid_type, start_time, end_time, title, plan_json, content_json
            FROM liquid_blocks
            WHERE station = ?
              AND start_time > ?
            ORDER BY start_time ASC
            LIMIT ?
        """, station, nowString, Int64(limit))

        var out: [ScheduleBlock] = []
        for row in try stmt.rows() {
            guard
                let id = row[0] as? Int64,
                let stationName = row[1] as? String,
                let liquidType = row[2] as? String,
                let startStr = row[3] as? String,
                let endStr = row[4] as? String,
                let title = row[5] as? String,
                let planJson = row[6] as? String,
                let contentJson = row[7] as? String,
                let start = parseTimestamp(startStr),
                let end = parseTimestamp(endStr)
            else { continue }
            out.append(ScheduleBlock(
                id: id,
                station: stationName,
                liquidType: liquidType,
                startTime: start,
                endTime: end,
                title: title,
                planJson: planJson,
                contentJson: contentJson
            ))
        }
        return out
    }

    /// Block containing `date` for the station, OR (if no block straddles
    /// `date`) the next block starting at/after `date`. Mirrors the
    /// Python `LiquidManager.get_programming_block()` semantics that the
    /// guide_builder uses to walk a 1.5-hour viewing window forward by
    /// always landing in *some* block. Returns nil only if the station
    /// has zero scheduled future blocks.
    static func blockAtOrAfter(station: String, marker: Date) throws -> ScheduleBlock? {
        if let b = try currentBlock(station: station, at: marker) { return b }
        return try nextBlock(station: station, after: marker)
    }

    /// Pull the show / episode title overrides off the catalog entry
    /// the block points at. Mirrors `ScheduleQuery.query_slot` in
    /// krevon/guide_builder.py — only meaningful for `LiquidBlock` rows
    /// whose `content_json` is a single integer (the catalog row id).
    /// Anything else (LiquidOffAirBlock, LiquidClipBlock with a list,
    /// malformed JSON) returns nil and the guide falls back to the
    /// block's title.
    static func enrichment(for block: ScheduleBlock) throws -> BlockEnrichment? {
        // Trim and try-parse — content_json is stored as TEXT and is
        // typically just a bare integer like "1223". For LiquidClipBlock
        // it'd be "[id, id, ...]" which won't parse to Int and we skip.
        let trimmed = block.contentJson.trimmingCharacters(in: .whitespacesAndNewlines)
        guard let entryId = Int64(trimmed) else { return nil }

        let db = try openReadOnly()

        // v1.5 universal-library cutover: standard stations and PPV
        // now reference library_entries by id (catalog_entries is
        // empty for migrated stations). Try library first; fall
        // back to legacy catalog_entries for pre-migration
        // content.
        //
        // Library has both TV-shaped fields (show_title, episode_
        // title) and movie-shaped fields (title); for movies we
        // map title→show_title so the guide displays something
        // meaningful (matches the master-side now-showing mapping).
        let libStmt = try db.prepare("""
            SELECT show_title, episode_title, derived_tag, title
            FROM library_entries
            WHERE id = ?
            LIMIT 1
        """, entryId)
        for row in try libStmt.rows() {
            let show = (row[0] as? String).flatMap { $0.isEmpty ? nil : $0 }
            let ep   = (row[1] as? String).flatMap { $0.isEmpty ? nil : $0 }
            let tag  = (row[2] as? String).flatMap { $0.isEmpty ? nil : $0 }
            let title = (row[3] as? String).flatMap { $0.isEmpty ? nil : $0 }
            // Movie row: TV-shaped fields are NULL but `title` has
            // the movie name. Promote to showTitle so the guide
            // shows the movie name instead of falling back to the
            // block.title.
            let effectiveShow = show ?? title
            return BlockEnrichment(showTitle: effectiveShow,
                                   episodeTitle: ep, tag: tag)
        }

        // Fall back to legacy catalog_entries (legacy data).
        let stmt = try db.prepare("""
            SELECT show_title, episode_title, tag
            FROM catalog_entries
            WHERE id = ?
            LIMIT 1
        """, entryId)

        for row in try stmt.rows() {
            let show = (row[0] as? String).flatMap { $0.isEmpty ? nil : $0 }
            let ep   = (row[1] as? String).flatMap { $0.isEmpty ? nil : $0 }
            let tag  = (row[2] as? String).flatMap { $0.isEmpty ? nil : $0 }
            return BlockEnrichment(showTitle: show, episodeTitle: ep, tag: tag)
        }
        return nil
    }

    /// What the squeezed-credits panel announces for a programme: show,
    /// season/episode, episode title, still — by plan path or by the
    /// library id a block's content_json holds.
    struct ShowInfo: Sendable {
        var showTitle: String
        var seasonNumber: Int
        var episodeNumber: Int
        var episodeTitle: String
        var stillPath: String?
    }

    static func showInfo(forPath path: String) -> ShowInfo? {
        guard !path.isEmpty else { return nil }
        return showInfo(where: "realpath = ? OR path = ?", path, path)
    }

    static func showInfo(forEntryId id: Int64) -> ShowInfo? {
        return showInfo(where: "id = ?", id)
    }

    private static func showInfo(where clause: String, _ args: Binding?...) -> ShowInfo? {
        do {
            let db = try openReadOnly()
            let stmt = try db.prepare("""
                SELECT show_title, title, season_number, episode_number,
                       episode_title, episode_still_path
                FROM library_entries WHERE \(clause) LIMIT 1
            """, args)
            for row in try stmt.rows() {
                let show = (row[0] as? String).flatMap { $0.isEmpty ? nil : $0 }
                    ?? (row[1] as? String) ?? ""
                return ShowInfo(showTitle: show,
                                seasonNumber: Int((row[2] as? Int64) ?? 0),
                                episodeNumber: Int((row[3] as? Int64) ?? 0),
                                episodeTitle: (row[4] as? String) ?? "",
                                stillPath: row[5] as? String)
            }
        } catch {
            return nil
        }
        return nil
    }

    /// Per-show preferred audio language (ISO-639) for a plan item's
    /// path, or nil when unset / unavailable. Matches realpath OR path
    /// (plan items store the media-relative path; library_entries keys
    /// on the absolute realpath). Best-effort: a pre-column synced DB
    /// throws on the missing column → nil → mpv uses the file default.
    static func preferredAudioLang(forPath path: String) -> String? {
        return preferredLang(column: "preferred_audio_lang", forPath: path)
    }

    /// Per-show preferred subtitle language (ISO-639) for a plan item's
    /// path, or nil. When set, the player auto-enables that subtitle.
    static func preferredSubtitleLang(forPath path: String) -> String? {
        return preferredLang(column: "preferred_subtitle_lang", forPath: path)
    }

    private static func preferredLang(column: String, forPath path: String) -> String? {
        guard !path.isEmpty else { return nil }
        // `column` is a fixed internal literal (never user input).
        do {
            let db = try openReadOnly()
            let stmt = try db.prepare("""
                SELECT \(column)
                FROM library_entries
                WHERE realpath = ? OR path = ?
                LIMIT 1
            """, path, path)
            for row in try stmt.rows() {
                if let lang = (row[0] as? String).flatMap({ $0.isEmpty ? nil : $0 }) {
                    return lang
                }
            }
        } catch {
            return nil
        }
        return nil
    }

    /// Distinct station names that have any scheduled blocks. Useful
    /// for the eventual channel-list UI and for sanity-checking sync.
    static func knownStations() throws -> [String] {
        let db = try openReadOnly()
        var result: [String] = []
        for row in try db.rows("SELECT DISTINCT station FROM liquid_blocks ORDER BY station") {
            if let s = row[0] as? String { result.append(s) }
        }
        return result
    }

    // MARK: - Internals

    enum ReaderError: Error, CustomStringConvertible {
        case noDatabase(path: String)
        var description: String {
            switch self {
            case .noDatabase(let path):
                return "No synced DB at \(path) — run /system/sync-from-master first."
            }
        }
    }

    private static func openReadOnly() throws -> Connection {
        let path = Storage.databaseFile.path
        guard FileManager.default.fileExists(atPath: path) else {
            throw ReaderError.noDatabase(path: path)
        }
        // Open read-write even though we never call any mutating SQL.
        // Master ships the DB in WAL journal mode; opening that
        // read-only fails with SQLITE_CANTOPEN because SQLite needs to
        // create the -shm companion file and can't with the readonly
        // flag set. We're the only writer of this file (only via the
        // sync path that swaps it atomically), so opening read-write
        // is safe and avoids the WAL/readonly chicken-and-egg.
        return try Connection(path)
    }

    /// SQLite's TIMESTAMP DEFAULT CURRENT_TIMESTAMP stores values in
    /// "yyyy-MM-dd HH:mm:ss" form, BUT Python datetime.now() bound
    /// directly into INSERT parameters yields fractional-second
    /// precision ("yyyy-MM-dd HH:mm:ss.ffffff"). Master's
    /// regenerate-after-migration flow uses datetime.now() and
    /// produces the fractional form; older paths (DEFAULT
    /// CURRENT_TIMESTAMP) produce the second-precision form. Both
    /// shapes appear in liquid_blocks at once.
    ///
    /// We treat both as the player's local time. The fractional
    /// formatter is tried first; if it fails, fall back to the
    /// second-precision formatter. Either way: no ambiguity, just
    /// be tolerant of what's actually stored.
    private static let timestampFormatterFractional: DateFormatter = {
        let f = DateFormatter()
        f.dateFormat = "yyyy-MM-dd HH:mm:ss.SSSSSS"
        f.timeZone = TimeZone.current
        f.locale = Locale(identifier: "en_US_POSIX")
        return f
    }()
    private static let timestampFormatter: DateFormatter = {
        let f = DateFormatter()
        f.dateFormat = "yyyy-MM-dd HH:mm:ss"
        f.timeZone = TimeZone.current
        f.locale = Locale(identifier: "en_US_POSIX")
        return f
    }()

    private static func parseTimestamp(_ s: String) -> Date? {
        // Try fractional first (covers both forms because the
        // fractional formatter falls through cleanly when the
        // input lacks .ffffff in some Foundation builds — but we
        // explicitly fall through anyway to be safe).
        if let d = timestampFormatterFractional.date(from: s) {
            return d
        }
        if let d = timestampFormatter.date(from: s) {
            return d
        }
        // Last resort: strip fractional seconds and re-try the
        // second-precision parser. Handles odd cases where the
        // fractional component has unexpected digit count.
        if let dotRange = s.range(of: ".") {
            let truncated = String(s[..<dotRange.lowerBound])
            return timestampFormatter.date(from: truncated)
        }
        return nil
    }
}

// MARK: - Reading rows without crashing

/// SQLite.swift's `for row in statement` steps with `try!`, so an error
/// while reading — the synced database busy or being replaced, a damaged
/// page — ends the app (2026-11-28: "KrevonPlayer quit unexpectedly" on
/// the desk Mac, in preferredLang, with two copies of the app reading the
/// same database). These read every row with `failableNext()` and throw
/// instead, so the caller's `catch` (or its own `throws`) handles it.
extension Statement {
    func rows() throws -> [Statement.Element] {
        var out: [Statement.Element] = []
        while let row = try failableNext() { out.append(row) }
        return out
    }
}

extension Connection {
    func rows(_ sql: String, _ bindings: Binding?...) throws -> [Statement.Element] {
        try prepare(sql, bindings).rows()
    }

    func rows(_ sql: String, _ bindings: [Binding?]) throws -> [Statement.Element] {
        try prepare(sql, bindings).rows()
    }
}

