//
//  WatchProgress.swift
//  watch_progress is per-USER state, not per-box — so the single source
//  of truth is the MASTER. This talks to the master's /watch-progress over
//  HTTP, authenticated by the shared media secret (the same one used to
//  stream files), which the master maps to the household user
//  (auth.current_user_or_player_local). That's what makes resume SHARED
//  across every TV + the browser: start an episode on one TV, pick it up
//  on another. (An earlier cut read/wrote this box's LOCAL synced replica,
//  which couldn't see other TVs and got wiped on the next master sync.)
//
//  entryForPlayback stays LOCAL — it reads library_entries (catalog), which
//  IS synced per-box and doesn't need the master round-trip.
//

import Foundation
import SQLite

enum WatchProgress {

    // MARK: - Master HTTP (per-user state)

    private static func masterBase() -> String? {
        let raw = (SettingsStore.shared.current.masterURL ?? "")
            .trimmingCharacters(in: .whitespacesAndNewlines)
        if raw.isEmpty { return nil }
        return raw.hasSuffix("/") ? String(raw.dropLast()) : raw
    }

    private static func authValue() -> String {
        SettingsStore.shared.current.cachedMediaSecret
    }

    private static func masterGET(_ path: String) async -> Any? {
        guard let base = masterBase(), let url = URL(string: base + path) else { return nil }
        var req = URLRequest(url: url)
        req.timeoutInterval = 6
        req.cachePolicy = .reloadIgnoringLocalCacheData
        let secret = authValue()
        if !secret.isEmpty { req.setValue(secret, forHTTPHeaderField: "X-Krevon-Media-Auth") }
        do {
            let (data, resp) = try await URLSession.shared.masterData(for: req)
            guard (resp as? HTTPURLResponse)?.statusCode == 200 else { return nil }
            return try? JSONSerialization.jsonObject(with: data)
        } catch {
            NSLog("%@", "[WatchProgress] master GET \(path) failed: \(error.localizedDescription)")
            return nil
        }
    }

    /// GET /watch-progress/continue — the shared Continue Watching rail.
    static func continueWatching(limit: Int) async -> [String: Any]? {
        let lim = max(1, min(limit, 100))
        return await masterGET("/watch-progress/continue?limit=\(lim)") as? [String: Any]
    }

    /// GET /watch-progress/{uuid} — saved position for an entry.
    static func progressFor(uuid: String) async -> [String: Any]? {
        let enc = uuid.addingPercentEncoding(withAllowedCharacters: .urlPathAllowed) ?? uuid
        return await masterGET("/watch-progress/\(enc)") as? [String: Any]
    }

    /// GET /library/tv-shows/{tag}/playback-meta — per-episode badges.
    static func playbackMeta(tag: String) async -> [String: Any]? {
        let enc = tag.addingPercentEncoding(withAllowedCharacters: .urlPathAllowed) ?? tag
        return await masterGET("/library/tv-shows/\(enc)/playback-meta") as? [String: Any]
    }

    /// GET /library/entries/{uuid}/segments — the episode's detected
    /// intro/credits windows (media segments Phase 1b). Best-effort:
    /// (nil, nil) just means no Skip Intro pill and an EOF-timed Up
    /// Next card, exactly the pre-feature behavior.
    static func segments(uuid: String) async
        -> (intro: (Double, Double)?, credits: (Double, Double)?,
            recap: (Double, Double)?) {
        let enc = uuid.addingPercentEncoding(withAllowedCharacters: .urlPathAllowed) ?? uuid
        guard let obj = await masterGET("/library/entries/\(enc)/segments") as? [String: Any],
              let arr = obj["segments"] as? [[String: Any]] else { return (nil, nil, nil) }
        var intro: (Double, Double)?
        var credits: (Double, Double)?
        var recap: (Double, Double)?
        for seg in arr {
            let start = (seg["start_s"] as? NSNumber)?.doubleValue ?? -1
            let end = (seg["end_s"] as? NSNumber)?.doubleValue ?? -1
            guard start >= 0, end > start else { continue }
            switch seg["type"] as? String {
            case "intro": intro = (start, end)
            case "credits": credits = (start, end)
            case "recap": recap = (start, end)
            default: break
            }
        }
        return (intro, credits, recap)
    }

    /// Resume target for native playback: (position, completed).
    static func resumeFor(uuid: String) async -> (position: Double, completed: Bool) {
        guard let d = await progressFor(uuid: uuid) else { return (0, false) }
        let pos: Double
        if let v = d["position_seconds"] as? Double { pos = v }
        else if let v = d["position_seconds"] as? Int { pos = Double(v) }
        else { pos = 0 }
        let completed = (d["completed_at"] as? String) != nil
        return (pos, completed)
    }

    /// recordProgress runs every 10 s while something plays; with the
    /// server away that was the same "record failed" line every 10 s.
    /// One line when it starts failing, one when it works again.
    private static let recordOutage = MasterOutageLog(
        "WatchProgress", what: "progress recording")

    /// POST /watch-progress — record the spot on the master (best-effort).
    static func recordProgress(uuid: String, position: Double, duration: Double?) async {
        guard let base = masterBase(), let url = URL(string: base + "/watch-progress") else { return }
        var req = URLRequest(url: url)
        req.httpMethod = "POST"
        req.timeoutInterval = 6
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        let secret = authValue()
        if !secret.isEmpty { req.setValue(secret, forHTTPHeaderField: "X-Krevon-Media-Auth") }
        var body: [String: Any] = ["entry_uuid": uuid, "position_seconds": position]
        if let d = duration { body["duration_seconds"] = d }
        req.httpBody = try? JSONSerialization.data(withJSONObject: body)
        do {
            let (_, resp) = try await URLSession.shared.masterData(for: req)
            if let code = (resp as? HTTPURLResponse)?.statusCode, code != 200 {
                recordOutage.failed("master record returned \(code) for \(uuid)")
            } else {
                recordOutage.succeeded()
            }
        } catch {
            recordOutage.failed("master record failed for \(uuid): \(error.localizedDescription)")
        }
    }

    /// DELETE /watch-progress/{uuid} — "remove from Continue Watching" /
    /// "mark as new". The row lives on the MASTER (shared), so forward the
    /// delete there; a local-only delete would just be re-synced back on the
    /// next pull. Returns true on success.
    @discardableResult
    /// POST {master}/watch-progress/continue/remove — the show leaves
    /// Continue Watching (fleet-wide) until it's watched again.
    static func removeFromContinue(uuid: String) async -> Bool {
        guard let base = masterBase(),
              let url = URL(string: base + "/watch-progress/continue/remove"),
              let body = try? JSONSerialization.data(withJSONObject: ["entry_uuid": uuid])
        else { return false }
        var req = URLRequest(url: url)
        req.httpMethod = "POST"
        req.timeoutInterval = 6
        req.cachePolicy = .reloadIgnoringLocalCacheData
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.httpBody = body
        let secret = authValue()
        if !secret.isEmpty { req.setValue(secret, forHTTPHeaderField: "X-Krevon-Media-Auth") }
        do {
            let (_, resp) = try await URLSession.shared.masterData(for: req)
            let code = (resp as? HTTPURLResponse)?.statusCode ?? 0
            if code != 200 {
                NSLog("%@", "[WatchProgress] master continue/remove returned \(code) for \(uuid)")
                return false
            }
            return true
        } catch {
            NSLog("%@", "[WatchProgress] master continue/remove failed for \(uuid): \(error.localizedDescription)")
            return false
        }
    }

    static func deleteProgress(uuid: String) async -> Bool {
        let enc = uuid.addingPercentEncoding(withAllowedCharacters: .urlPathAllowed) ?? uuid
        guard let base = masterBase(),
              let url = URL(string: base + "/watch-progress/" + enc) else { return false }
        var req = URLRequest(url: url)
        req.httpMethod = "DELETE"
        req.timeoutInterval = 6
        req.cachePolicy = .reloadIgnoringLocalCacheData
        let secret = authValue()
        if !secret.isEmpty { req.setValue(secret, forHTTPHeaderField: "X-Krevon-Media-Auth") }
        do {
            let (_, resp) = try await URLSession.shared.masterData(for: req)
            let code = (resp as? HTTPURLResponse)?.statusCode ?? 0
            if code != 200 {
                NSLog("%@", "[WatchProgress] master DELETE returned \(code) for \(uuid)")
                return false
            }
            return true
        } catch {
            NSLog("%@", "[WatchProgress] master DELETE failed for \(uuid): \(error.localizedDescription)")
            return false
        }
    }

    // MARK: - Catalog read (LOCAL — library_entries is synced per-box)

    private static func openLocal() throws -> Connection {
        let path = Storage.databaseFile.path
        guard FileManager.default.fileExists(atPath: path) else {
            throw NSError(domain: "WatchProgress", code: 1,
                          userInfo: [NSLocalizedDescriptionKey: "no DB at \(path)"])
        }
        return try Connection(path)
    }

    private static func D(_ v: Binding?) -> Double? {
        if let d = v as? Double { return d }
        if let n = v as? Int64 { return Double(n) }
        return nil
    }

    /// An entry this box's synced library copy doesn't have yet — filed
    /// since the hourly sync (2026-11-21: The Kitchen S01E01
    /// played in the portal but 404'd on a Mac player). Asks the master.
    static func entryFromMaster(uuid: String) async -> (wire: String, duration: Double?)? {
        let enc = uuid.addingPercentEncoding(withAllowedCharacters: .urlPathAllowed) ?? uuid
        guard let o = await masterGET("/library/entries/\(enc)/playback-entry")
                as? [String: Any] else { return nil }
        let path = o["path"] as? String
        let real = o["realpath"] as? String
        guard let wire = (path?.isEmpty == false ? path : real), !wire.isEmpty else {
            return nil
        }
        if let tag = o["derived_tag"] as? String, !tag.isEmpty {
            masterTags.set(uuid, tag)
        }
        return (wire, (o["duration"] as? NSNumber)?.doubleValue)
    }

    /// Shows learned from the master for entries the local copy lacks.
    private static let masterTags = TagCache()

    private final class TagCache: @unchecked Sendable {
        private var map: [String: String] = [:]
        private let lock = NSLock()
        func set(_ k: String, _ v: String) { lock.lock(); map[k] = v; lock.unlock() }
        func get(_ k: String) -> String? { lock.lock(); defer { lock.unlock() }; return map[k] }
    }

    /// Entry row for play-native: the wire path mpv streams from the
    /// master + the recorded duration (for completion math).
    static func entryForPlayback(uuid: String) throws -> (wire: String, duration: Double?)? {
        let db = try openLocal()
        for r in try db.rows("""
            SELECT path, realpath, duration FROM library_entries
             WHERE uuid = ? LIMIT 1
        """, [uuid]) {
            let path = r[0] as? String
            let realpath = r[1] as? String
            let wire = (path?.isEmpty == false ? path : realpath) ?? realpath
            guard let w = wire, !w.isEmpty else { return nil }
            return (w, D(r[2]))
        }
        return nil
    }

    /// The next episode + the metadata the "Up Next" card needs. `wire`
    /// + `duration` drive playback; the rest fill the countdown card.
    struct NextEntry {
        let uuid: String
        let wire: String
        let duration: Double?
        let showTitle: String
        let season: Int
        let episode: Int
        let episodeTitle: String
        let stillURL: URL?
    }

    /// The episode that comes AFTER `uuid` in the same show, in the
    /// show's BROADCAST order — the order its channel sequences play
    /// (master krevon/episode_order.py, ported below): a special sits
    /// where it aired. By number alone a binge skipped Doctor Who's
    /// Christmas specials, and finishing one went on to S01E01
    /// (2026-10-04). nil at the show's last episode. Powers autoplay-next
    /// + the Up Next card; same answer as web_playback._next_episode_for.
    /// The show (derived_tag) an entry belongs to — for returning to
    /// that show's page when an episode is left.
    static func showTag(uuid: String) -> String? {
        if let t = masterTags.get(uuid) { return t }
        guard let db = try? openLocal(),
              let rows = try? db.prepare(
                "SELECT derived_tag FROM library_entries WHERE uuid = ? LIMIT 1",
                [uuid]).rows() else { return nil }
        for r in rows {
            if let t = r[0] as? String, !t.isEmpty { return t }
        }
        return nil
    }

    static func nextEntry(afterUuid uuid: String) throws -> NextEntry? {
        let db = try openLocal()
        var tag: String?
        for r in try db.rows("""
            SELECT derived_tag FROM library_entries WHERE uuid = ? LIMIT 1
        """, [uuid]) {
            tag = r[0] as? String
        }
        guard let t = tag else { return nil }
        var rows: [OrderRow] = []
        for r in try db.rows("""
            SELECT uuid, path, realpath, duration,
                   show_title, season_number, episode_number,
                   episode_title, episode_still_path,
                   episode_air_date, tmdb_show_id
              FROM library_entries
             WHERE category = 'shows' AND derived_tag = ?
               AND season_number IS NOT NULL AND episode_number IS NOT NULL
        """, [t]) {
            guard let u = r[0] as? String, !u.isEmpty,
                  let s = r[5] as? Int64, let e = r[6] as? Int64 else { continue }
            rows.append(OrderRow(
                uuid: u, path: r[1] as? String, realpath: (r[2] as? String) ?? "",
                duration: D(r[3]), showTitle: (r[4] as? String) ?? "",
                season: Int(s), episode: Int(e),
                episodeTitle: (r[7] as? String) ?? "", still: r[8] as? String,
                airDate: Self.day(r[9] as? String), tmdb: r[10] as? Int64))
        }
        let order = broadcastOrder(rows)
        guard let at = order.firstIndex(where: { $0.uuid == uuid }),
              at + 1 < order.count else { return nil }
        let n = order[at + 1]
        let wire = (n.path?.isEmpty == false ? n.path! : n.realpath)
        guard !wire.isEmpty else { return nil }
        return NextEntry(
            uuid: n.uuid, wire: wire, duration: n.duration,
            showTitle: n.showTitle, season: n.season, episode: n.episode,
            episodeTitle: n.episodeTitle, stillURL: stillCardURL(n.still))
    }

    struct OrderRow {
        let uuid: String
        let path: String?
        let realpath: String
        let duration: Double?
        let showTitle: String
        let season: Int
        let episode: Int
        let episodeTitle: String
        let still: String?
        let airDate: String      // "YYYY-MM-DD" or ""
        let tmdb: Int64?
    }

    private static func day(_ s: String?) -> String {
        let d = (s ?? "").trimmingCharacters(in: .whitespaces)
        return d.count >= 10 ? String(d.prefix(10)) : ""
    }

    /// Port of episode_order.broadcast_order: series in a folder play
    /// whole, earliest-premiering first; within one, regular episodes by
    /// (season, episode) and each dated special right after the last
    /// regular episode that aired before it; undated specials last.
    static func broadcastOrder(_ rows: [OrderRow]) -> [OrderRow] {
        var series: [Int64?: [OrderRow]] = [:]
        for r in rows { series[r.tmdb, default: []].append(r) }
        if series.count <= 1 { return oneSeries(rows) }
        if let loose = series[nil] {
            // Not yet identified: with the show's main (largest) series.
            series[nil] = nil
            if let main = series.max(by: { $0.value.count < $1.value.count })?.key {
                series[main, default: []] += loose
            }
        }
        func premiere(_ k: Int64?) -> (Int, String, String) {
            let ds = series[k]!.map(\.airDate).filter { !$0.isEmpty }
            if let m = ds.min() { return (0, m, "") }
            return (1, "", series[k]!.map(\.realpath).min() ?? "")
        }
        let keys = series.keys.sorted { premiere($0) < premiere($1) }
        return keys.flatMap { oneSeries(series[$0]!) }
    }

    private static func oneSeries(_ rows: [OrderRow]) -> [OrderRow] {
        let byNumber: (OrderRow, OrderRow) -> Bool = {
            ($0.season, $0.episode, $0.realpath) < ($1.season, $1.episode, $1.realpath)
        }
        let regular = rows.filter { $0.season != 0 }.sorted(by: byNumber)
        let specials = rows.filter { $0.season == 0 }
        let dated = specials.filter { !$0.airDate.isEmpty }.sorted {
            ($0.airDate, $0.episode, $0.realpath) < ($1.airDate, $1.episode, $1.realpath)
        }
        let undated = specials.filter { $0.airDate.isEmpty }.sorted(by: byNumber)
        // A regular episode's slotting date is the earliest date from it
        // onward: one wrong, too-late date mustn't pull earlier specials
        // in ahead of it.
        var eff = [String](repeating: "", count: regular.count)
        var low = ""
        for k in stride(from: regular.count - 1, through: 0, by: -1) {
            let d = regular[k].airDate
            if !d.isEmpty && (low.isEmpty || d < low) { low = d }
            eff[k] = d.isEmpty ? "" : low
        }
        var out: [OrderRow] = []
        var i = 0
        for (k, r) in regular.enumerated() {
            if !eff[k].isEmpty {
                while i < dated.count && dated[i].airDate < eff[k] {
                    out.append(dated[i]); i += 1
                }
            }
            out.append(r)
        }
        return out + dated[i...] + undated
    }

    /// Episode metadata for the Info banner during native TV Shows
    /// playback (remote Info button). Local catalog read — same synced
    /// library_entries the other helpers use.
    struct EpisodeInfo {
        let showTitle: String
        let season: Int
        let episode: Int
        let episodeTitle: String
        let overview: String?
        let stillURL: URL?
    }

    static func episodeInfo(uuid: String) throws -> EpisodeInfo? {
        let db = try openLocal()
        for r in try db.rows("""
            SELECT show_title, season_number, episode_number,
                   episode_title, episode_overview, episode_still_path,
                   title
              FROM library_entries WHERE uuid = ? LIMIT 1
        """, [uuid]) {
            return EpisodeInfo(
                showTitle: (r[0] as? String) ?? (r[6] as? String) ?? "",
                season: (r[1] as? Int64).map(Int.init) ?? 0,
                episode: (r[2] as? Int64).map(Int.init) ?? 0,
                episodeTitle: (r[3] as? String) ?? "",
                overview: r[4] as? String,
                stillURL: stillCardURL(r[5] as? String))
        }
        return nil
    }

    /// Resolve an episode_still_path into an absolute URL the Up Next
    /// card's AsyncImage can load. Mirrors the Linux _still_card_url +
    /// show_tv.html resolveImg(): full URLs pass through; site paths
    /// point at this player's loopback (which proxies to the master);
    /// everything else is a TMDB path fragment → the public image CDN.
    static func stillCardURL(_ path: String?) -> URL? {
        let p = (path ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        if p.isEmpty { return nil }
        if p.hasPrefix("http://") || p.hasPrefix("https://") { return URL(string: p) }
        if p.hasPrefix("/library/") || p.hasPrefix("/static/") || p.hasPrefix("/media/") {
            #if os(macOS)
            let port = SettingsStore.shared.current.serverPort
            return URL(string: "http://127.0.0.1:\(port)\(p)")
            #else
            // The Apple TV runs no server of its own: straight from the master.
            guard let base = masterBase() else { return nil }
            return URL(string: base + p)
            #endif
        }
        let frag = p.hasPrefix("/") ? p : "/" + p
        return URL(string: "https://image.tmdb.org/t/p/w780\(frag)")
    }
}
