//
//  MusicLibrary.swift
//  Read-only music browse over the synced library DB — Swift port of
//  the Python LibraryIO.list_artists / list_albums / get_artist_detail
//  so the Mac player serves the same /library/music/* the Linux
//  player does (the shared music.html/js calls these same-origin).
//
//  Same SQLite.swift Connection pattern as ScheduleReader; the DB is
//  the synced read-only mirror at Storage.databaseFile.
//

import Foundation
import SQLite

enum MusicLibrary {

    private static func openReadOnly() throws -> Connection {
        let path = Storage.databaseFile.path
        guard FileManager.default.fileExists(atPath: path) else {
            throw NSError(domain: "MusicLibrary", code: 1,
                          userInfo: [NSLocalizedDescriptionKey: "no DB at \(path)"])
        }
        return try Connection(path)
    }

    private static func S(_ v: Binding?) -> Any { (v as? String) ?? NSNull() }
    private static func I(_ v: Binding?) -> Any {
        if let n = v as? Int64 { return Int(n) }
        return NSNull()
    }
    private static func D(_ v: Binding?) -> Any {
        if let d = v as? Double { return d }
        if let n = v as? Int64 { return Double(n) }
        return NSNull()
    }

    /// The library category ("music", "adult", …) of each realpath that
    /// has an entry in the synced library. A path with none is left out:
    /// it is not in the library.
    static func categories(forRealpaths paths: [String]) -> [String: String] {
        guard let db = try? openReadOnly() else { return [:] }
        var out: [String: String] = [:]
        for p in Set(paths) {
            if let c = (try? db.scalar(
                "SELECT category FROM library_entries WHERE realpath = ? LIMIT 1", p)) as? String {
                out[p] = c
            }
        }
        return out
    }

    // GET /library/music/artists
    static func artists(offset: Int, limit: Int, search: String?) throws -> [String: Any] {
        let off = max(0, offset)
        let lim = max(1, min(500, limit))
        let db = try openReadOnly()
        var whereSQL = "category = 'music'"
        var binds: [Binding] = []
        if let s = search, !s.isEmpty {
            whereSQL += " AND (LOWER(COALESCE(artist_override,'')) LIKE ? OR LOWER(COALESCE(artist,'')) LIKE ? OR LOWER(COALESCE(derived_tag,'')) LIKE ?)"
            let like = "%\(s.lowercased())%"
            binds += [like, like, like]
        }
        var total = 0
        for row in try db.rows(
            "SELECT COUNT(*) FROM (SELECT COALESCE(artist_override,artist,derived_tag) k FROM library_entries WHERE \(whereSQL) GROUP BY k)",
            binds) {
            total = Int(row[0] as? Int64 ?? 0)
        }
        let stmt = try db.prepare("""
            SELECT COALESCE(artist_override, artist, derived_tag) AS artist_key,
                   COALESCE(MAX(artist_override), MAX(artist), MAX(derived_tag)) AS artist,
                   COUNT(*) AS track_count,
                   COUNT(DISTINCT COALESCE(album,'')) AS album_count,
                   COALESCE(MAX(poster_override_url), MAX(image_url)) AS poster_url,
                   MAX(musicbrainz_artist_id) AS mbid,
                   MAX(description) AS description
              FROM library_entries
             WHERE \(whereSQL)
             GROUP BY artist_key
             ORDER BY LOWER(COALESCE(MAX(artist_override), MAX(artist), MAX(derived_tag))) ASC
             LIMIT ? OFFSET ?
        """, binds + [lim, off])
        var artists: [[String: Any]] = []
        for r in try stmt.rows() {
            artists.append([
                "artist_key": S(r[0]), "artist": S(r[1]),
                "track_count": I(r[2]), "album_count": I(r[3]),
                "poster_url": S(r[4]),
                "musicbrainz_artist_id": S(r[5]), "description": S(r[6]),
            ])
        }
        return ["total": total, "offset": off, "limit": lim, "artists": artists]
    }

    // GET /library/music/albums
    static func albums(offset: Int, limit: Int, search: String?) throws -> [String: Any] {
        let off = max(0, offset)
        let lim = max(1, min(500, limit))
        let db = try openReadOnly()
        var whereSQL = "category = 'music' AND album IS NOT NULL AND album <> ''"
        var binds: [Binding] = []
        if let s = search, !s.isEmpty {
            whereSQL += " AND (LOWER(COALESCE(album,'')) LIKE ? OR LOWER(COALESCE(artist_override,artist,derived_tag,'')) LIKE ?)"
            let like = "%\(s.lowercased())%"
            binds += [like, like]
        }
        var total = 0
        for row in try db.rows(
            "SELECT COUNT(*) FROM (SELECT 1 FROM library_entries WHERE \(whereSQL) GROUP BY COALESCE(artist_override,artist,derived_tag), album)",
            binds) {
            total = Int(row[0] as? Int64 ?? 0)
        }
        let stmt = try db.prepare("""
            SELECT COALESCE(artist_override, artist, derived_tag) AS artist_key,
                   COALESCE(MAX(artist_override), MAX(artist), MAX(derived_tag)) AS artist,
                   album AS album_raw,
                   COALESCE(MAX(album_override), album) AS album,
                   COUNT(*) AS track_count,
                   MAX(image_url) AS poster_url
              FROM library_entries
             WHERE \(whereSQL)
             GROUP BY COALESCE(artist_override, artist, derived_tag), album
             ORDER BY LOWER(COALESCE(MAX(artist_override),MAX(artist),MAX(derived_tag))) ASC,
                      LOWER(album) ASC
             LIMIT ? OFFSET ?
        """, binds + [lim, off])
        var albums: [[String: Any]] = []
        for r in try stmt.rows() {
            albums.append([
                "artist_key": S(r[0]), "artist": S(r[1]),
                "album_raw": S(r[2]), "album": S(r[3]),
                "track_count": I(r[4]), "poster_url": S(r[5]),
            ])
        }
        return ["total": total, "offset": off, "limit": lim, "albums": albums]
    }

    // GET /library/music/search?q=&limit=
    static func search(_ query: String, limit: Int) throws -> [String: Any] {
        let q = query.trimmingCharacters(in: .whitespacesAndNewlines)
        if q.isEmpty { return ["artists": [], "albums": [], "tracks": []] }
        let lim = max(1, min(100, limit))
        let a = (try artists(offset: 0, limit: lim, search: q))["artists"]
            as? [[String: Any]] ?? []
        let al = (try albums(offset: 0, limit: lim, search: q))["albums"]
            as? [[String: Any]] ?? []
        let db = try openReadOnly()
        let like = "%\(q.lowercased())%"
        let stmt = try db.prepare("""
            SELECT id, realpath, track_number,
                   COALESCE(track_title_override, track_title, title)
                       AS track_title,
                   duration,
                   COALESCE(artist_override, artist, derived_tag) AS artist,
                   COALESCE(album_override, album) AS album,
                   image_url AS album_art_url
              FROM library_entries
             WHERE category = 'music'
               AND (LOWER(COALESCE(track_title_override, track_title,
                                   title, '')) LIKE ?
                    OR LOWER(COALESCE(artist_override, artist,
                                      derived_tag, '')) LIKE ?
                    OR LOWER(COALESCE(album_override, album, '')) LIKE ?)
             ORDER BY LOWER(COALESCE(track_title_override, track_title,
                                     title, '')) ASC
             LIMIT ?
        """, [like, like, like, lim])
        var tracks: [[String: Any]] = []
        for r in try stmt.rows() {
            tracks.append([
                "id": I(r[0]), "realpath": S(r[1]),
                "track_number": I(r[2]), "track_title": S(r[3]),
                "duration": D(r[4]), "artist": S(r[5]),
                "album": S(r[6]), "album_art_url": S(r[7]),
            ])
        }
        return ["artists": a, "albums": al, "tracks": tracks]
    }

    // GET /library/music/artists/{name}
    static func artistDetail(_ name: String) throws -> [String: Any]? {
        let db = try openReadOnly()
        let stmt = try db.prepare("""
            SELECT id, realpath, artist, derived_tag, album, album_override,
                   track_number, track_title, title, duration, image_url,
                   poster_override_url, musicbrainz_artist_id,
                   musicbrainz_release_id, description, artist_override
              FROM library_entries
             WHERE category = 'music'
               AND LOWER(COALESCE(artist_override, artist, derived_tag, '')) = LOWER(?)
             ORDER BY COALESCE(album,''),
                      COALESCE(track_number, 9999),
                      COALESCE(track_title, title)
        """, name)

        var rows: [[Binding?]] = []
        for r in try stmt.rows() { rows.append(Array(r)) }
        guard !rows.isEmpty else { return nil }

        func s(_ v: Binding?) -> String? { v as? String }

        var albumsByKey: [String: [String: Any]] = [:]
        var order: [String] = []
        for r in rows {
            let rawAlbum = (s(r[4]) ?? "").trimmingCharacters(in: .whitespaces)
            let key = rawAlbum.isEmpty ? "(Singles)" : rawAlbum
            let effective = (s(r[5]) ?? (rawAlbum.isEmpty ? "(Singles)" : rawAlbum))
                .trimmingCharacters(in: .whitespaces)
            if albumsByKey[key] == nil {
                albumsByKey[key] = [
                    "album": effective.isEmpty ? "(Singles)" : effective,
                    "album_raw": rawAlbum.isEmpty ? NSNull() : rawAlbum,
                    "album_override": S(r[5]),
                    "musicbrainz_release_id": S(r[13]),
                    "album_art_url": S(r[10]),
                    "tracks": [[String: Any]](),
                ]
                order.append(key)
            }
            var tracks = albumsByKey[key]?["tracks"] as? [[String: Any]] ?? []
            tracks.append([
                "id": I(r[0]),
                "realpath": S(r[1]),
                "track_number": I(r[6]),
                "track_title": s(r[7]) ?? s(r[8]) ?? "Untitled",
                "duration": D(r[9]),
            ])
            albumsByKey[key]?["tracks"] = tracks
        }

        let first = rows[0]
        let artistName = s(first[15]) ?? s(first[2]) ?? s(first[3]) ?? name
        return [
            "artist": artistName,
            "artist_key": artistName,
            "track_count": rows.count,
            "album_count": albumsByKey.count,
            "poster_url": (s(first[11]) ?? s(first[10])).map { $0 as Any } ?? NSNull(),
            "poster_override_url": S(first[11]),
            "fetched_poster_url": S(first[10]),
            "musicbrainz_artist_id": S(first[12]),
            "description": S(first[14]),
            "albums": order.map { albumsByKey[$0]! },
        ]
    }
}
