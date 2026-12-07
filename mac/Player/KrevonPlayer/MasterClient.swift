//
//  MasterClient.swift
//  KrevonPlayer
//
//  Pure HTTP client for talking to the Krevon headless master server.
//  Knows nothing about our local filesystem — just lists and downloads.
//  Sync orchestration lives in MasterSync.swift.
//
//  Read-only: everything here is a GET, plus one POST that is still a
//  read (the delta sync's "send me these blocks" — the list goes in the
//  body). For writes (PPV credit gates, etc) there's a separate
//  forwarding path that lives with the relevant feature.
//

import Foundation
import CryptoKit

/// One file entry as reported by master's listing endpoints. Shape
/// matches the FastAPI response exactly:
///   { "name": "...", "size_bytes": ..., "sha256": "...", "mtime": ... }
struct RemoteFile: Codable, Equatable, Hashable {
    let name: String
    let size_bytes: Int
    let sha256: String
    let mtime: Double
}

/// What you can ask master to enumerate. The raw value is the URL
/// segment — `/system/{rawValue}` for listing, `/system/{rawValue}/{name}`
/// for the file itself.
enum SyncCategory: String, CaseIterable, Codable {
    case confs = "confs"
    case runtimeAssets = "runtime-assets"

    /// Where the synced files live in our local Application Support tree.
    var localDirectory: URL {
        switch self {
        case .confs:          return Storage.confsDir
        case .runtimeAssets:  return Storage.runtimeDir
        }
    }
}

actor MasterClient {

    enum MasterError: Error, CustomStringConvertible {
        case noMasterConfigured
        case invalidURL(String)
        case http(status: Int, body: String)
        /// 401 `{"detail": {"pairing_required": true}}` — the server
        /// keeps its database, configs and media key for TVs it has
        /// approved, and this one isn't yet (2026-11-28). An expected
        /// state, not a fault: callers wait quietly for PairingAgent.
        case pairingRequired

        var description: String {
            switch self {
            case .noMasterConfigured:
                return "No master URL configured. Set settings.masterURL."
            case .invalidURL(let s):
                return "Invalid URL: \(s)"
            case .http(let status, let body):
                return "HTTP \(status): \(body.prefix(200))"
            case .pairingRequired:
                return "This TV is not paired with the server yet. Approve it on the server's Clients page."
            }
        }
    }

    // STATIC, shared across MasterClient instances. A new MasterClient is
    // constructed on every sync (hourly timer, every operator command,
    // portal sync POSTs) and per retry in the credentials refresher;
    // an instance-`let` session was created each time and never
    // invalidated — per Apple docs un-invalidated sessions leak until
    // process exit (~24+/day on a weeks-long run; 2026-06-10 review).
    // The configuration doesn't vary per instance, so one session
    // serves all clients for the process lifetime. (Headers — UA,
    // CF-Access token — are now read once at first use; installing
    // cf_access.json on a running app needs an app restart, which is
    // fine for a one-time setup step.)
    // The PAIRING token is different: it appears while the app runs
    // (the moment an admin approves this TV), so it can't live in this
    // read-once configuration. It is stamped per request in get() via
    // URLSession.masterData — see MasterPairing.swift (2026-11-28).
    private static let sharedSession: URLSession = {
        let config = URLSessionConfiguration.ephemeral
        config.timeoutIntervalForRequest = 30
        config.timeoutIntervalForResource = 600   // big DB / asset downloads
        config.waitsForConnectivity = false       // fail fast if master unreachable
        // Self-identify on every master request so master can show
        // us in its Connected Clients list without needing an
        // outbound fleet poll back to us. CF Tunnel forwards
        // CF-Connecting-IP automatically; X-Krevon-Player-Host gives
        // master a stable label (e.g. "robert-mbp.local") that
        // survives the laptop hopping between Wi-Fi and cellular.
        var extraHeaders: [AnyHashable: Any] = [:]
        // ProcessInfo.hostName is the kernel hostname (e.g.
        // "Roberts-MacBook-Pro.local") — stable across networks.
        let host = ProcessInfo.processInfo.hostName
        if !host.isEmpty {
            extraHeaders["X-Krevon-Player-Host"] = host
        }
        // KrevonPlayer-prefixed UA so the master's presence middleware
        // recognizes our requests as belonging to a player.
        let bundleVer = (Bundle.main.infoDictionary?["CFBundleShortVersionString"] as? String) ?? "?"
        // The platform the server's Clients page labels the box with
        // (the Apple TV said macOS until 2026-12-06).
        #if os(tvOS)
        let os = "tvOS"
        #elseif os(iOS)
        let os = "iOS"
        #else
        let os = "macOS"
        #endif
        extraHeaders["User-Agent"] = "KrevonPlayer/\(bundleVer) (\(os); \(host))"
        // Cloudflare Access (Option A): when this Mac reaches the master over
        // the public tunnel, the master's sync endpoints (db/dump, credentials,
        // confs) sit behind a CF Access service-token policy. Attach the token
        // headers to every request on this sync session. The token lives in a
        // per-machine file (Application Support/KrevonPlayer/cf_access.json),
        // NOT in the app bundle — so LAN / direct-IP installs (no file) are
        // unaffected and the secret never ships in the signed binary.
        if let cf = MasterClient.loadCFAccessToken() {
            extraHeaders["CF-Access-Client-Id"] = cf.id
            extraHeaders["CF-Access-Client-Secret"] = cf.secret
        }
        config.httpAdditionalHeaders = extraHeaders
        return URLSession(configuration: config)
    }()

    private var session: URLSession { MasterClient.sharedSession }

    /// Cloudflare Access service token, read from the per-machine file
    /// `~/Library/Application Support/KrevonPlayer/cf_access.json`
    /// (`{"client_id": "...", "client_secret": "..."}`). Returns nil when the
    /// file is absent or malformed — the player then sends no CF-Access
    /// headers, which is correct for LAN / direct-IP installs.
    static func loadCFAccessToken() -> (id: String, secret: String)? {
        let url = Storage.root.appendingPathComponent("cf_access.json")
        guard let data = try? Data(contentsOf: url),
              let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let id = obj["client_id"] as? String, !id.isEmpty,
              let secret = obj["client_secret"] as? String, !secret.isEmpty
        else {
            return nil
        }
        return (id, secret)
    }

    // MARK: - High-level API

    /// Liveness probe — fetches /system/health and returns the raw body.
    func health() async throws -> Data {
        try await get("/system/health")
    }

    /// Listing for a category.
    func list(_ category: SyncCategory) async throws -> [RemoteFile] {
        let data = try await get("/system/\(category.rawValue)")
        struct Listing: Codable { let files: [RemoteFile] }
        return try JSONDecoder().decode(Listing.self, from: data).files
    }

    /// Download a single file by name. Names from the listing may
    /// contain forward slashes (e.g. "guide_images/promo.png") — those
    /// pass through to the URL path as-is, matching master's
    /// `{filename:path}` route shape.
    ///
    /// Each path segment is percent-encoded individually so spaces
    /// + special chars in filenames don't collapse `URL(string:)`
    /// to nil. Slashes between segments are preserved so master's
    /// nested-path route still matches.
    func download(_ category: SyncCategory, name: String) async throws -> Data {
        let segments = name
            .split(separator: "/", omittingEmptySubsequences: true)
            .map { String($0).addingPercentEncoding(withAllowedCharacters: .urlPathAllowed)
                   ?? String($0) }
            .joined(separator: "/")
        return try await get("/system/\(category.rawValue)/\(segments)")
    }

    /// Download the master DB snapshot. Master takes care of
    /// checkpointing the WAL into the .db file so what we receive is a
    /// consistent SQLite file ready to atomically swap into place.
    func downloadDB() async throws -> Data {
        try await get("/system/db/dump")
    }

    /// Delta sync, step 1: the server's description of its current
    /// database snapshot — size, checksum and a hash per block — as raw
    /// JSON for DatabaseDeltaSync.Manifest. Asks for the block hash
    /// this Mac can compute. A server from before delta sync has no
    /// such route (404): reported as `notOffered` so the caller quietly
    /// does the full download. The long timeout is for the server,
    /// which may have to take and hash a new snapshot before it answers.
    func dbManifest() async throws -> Data {
        do {
            return try await get("/system/db/manifest?hash=\(DatabaseDeltaSync.blockHash)", timeout: 180)
        } catch MasterError.http(status: 404, body: _) {
            throw DatabaseDeltaSync.Failure.notOffered
        }
    }

    /// Delta sync, step 2: the bytes of the asked-for blocks of that
    /// snapshot, in the order asked, back to back (the last block of
    /// the file may be short). 410 means the server no longer has the
    /// snapshot.
    func dbBlocks(snapshot: String, indexes: [Int]) async throws -> Data {
        let body = try JSONSerialization.data(withJSONObject: ["id": snapshot, "blocks": indexes])
        do {
            return try await post("/system/db/blocks", json: body, timeout: 120)
        } catch MasterError.http(status: 410, body: _) {
            throw DatabaseDeltaSync.Failure.snapshotExpired
        }
    }

    /// Pull the media-streaming auth secret from master. Cached in
    /// SettingsStore.cachedMediaSecret + sent in X-Krevon-Media-Auth on
    /// every /media/stream/* request. Stable across master restarts;
    /// only changes if an admin runs /system/credentials/media/rotate.
    /// Krevon Master-Direct Streaming, Phase 2 (2026-04-26).
    func fetchMediaCredentials() async throws -> String {
        let data = try await get("/system/credentials/media")
        struct Resp: Decodable { let secret: String }
        let r = try JSONDecoder().decode(Resp.self, from: data)
        return r.secret
    }

    /// Pull the house-wide loudness-leveling config from master. Open
    /// (M2M) endpoint — no media-auth needed. On/off is the
    /// `features.loudness` flag; the LUFS target is the Live TV setting.
    /// `af` (master 2026-10-01+) is the finished mpv audio filter
    /// (krevon/audio_leveling.py), so the house can change how it levels
    /// without a player release; older masters don't send it.
    /// Krevon loudness leveling (2026-06-03).
    func fetchAudioConfig() async throws -> (enabled: Bool, targetLufs: Int, af: String?) {
        let data = try await get("/player/audio-config")
        struct Resp: Decodable {
            let loudness_enabled: Bool
            let loudness_target_lufs: Int
            let af: String?
        }
        let r = try JSONDecoder().decode(Resp.self, from: data)
        return (r.loudness_enabled, r.loudness_target_lufs, r.af)
    }

    // MARK: - Internals

    /// `timeout` replaces the session's 30 s wait-for-data for this one
    /// request (for routes where the server works before it answers).
    private func get(_ path: String, timeout: TimeInterval? = nil) async throws -> Data {
        var request = URLRequest(url: try makeURL(path))
        if let timeout { request.timeoutInterval = timeout }
        return try await send(request)
    }

    private func post(_ path: String, json: Data, timeout: TimeInterval) async throws -> Data {
        var request = URLRequest(url: try makeURL(path))
        request.httpMethod = "POST"
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = json
        request.timeoutInterval = timeout
        return try await send(request)
    }

    private func send(_ request: URLRequest) async throws -> Data {
        // masterData = data(for:) + X-Krevon-Player-Token once paired.
        let (data, response) = try await session.masterData(for: request)
        guard let http = response as? HTTPURLResponse else {
            throw MasterError.http(status: 0, body: "no HTTP response")
        }
        guard 200..<300 ~= http.statusCode else {
            if http.statusCode == 401, PairingAgent.isPairingRequired(data) {
                throw MasterError.pairingRequired
            }
            let body = String(data: data, encoding: .utf8) ?? "<binary>"
            throw MasterError.http(status: http.statusCode, body: body)
        }
        return data
    }

    private func makeURL(_ path: String) throws -> URL {
        guard let raw = SettingsStore.shared.current.masterURL, !raw.isEmpty else {
            throw MasterError.noMasterConfigured
        }
        // SettingsStore.normalize() already stripped any trailing slash.
        let combined = raw + (path.hasPrefix("/") ? path : "/" + path)
        guard let url = URL(string: combined) else {
            throw MasterError.invalidURL(combined)
        }
        return url
    }
}

// MARK: - SHA256 helper

extension SyncCategory {
    /// Compute SHA256 of a local file in chunks (memory-safe for big
    /// files like the DB or 2 MB logo PNGs). Returns lowercase hex.
    /// Returns nil if the file doesn't exist; throws on read errors.
    static func localSHA256(of url: URL) throws -> String? {
        guard FileManager.default.fileExists(atPath: url.path) else { return nil }
        let handle = try FileHandle(forReadingFrom: url)
        defer { try? handle.close() }
        var hasher = SHA256()
        while let chunk = try handle.read(upToCount: 1 << 20), !chunk.isEmpty {
            hasher.update(data: chunk)
        }
        return hasher.finalize().map { String(format: "%02x", $0) }.joined()
    }
}
