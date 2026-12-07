//
//  MasterSync.swift
//  KrevonPlayer
//
//  Orchestrates pulling DB + station configs + runtime assets from
//  master into our local Application Support tree.
//  Mirrors the Python player's POST /system/sync-from-master endpoint
//  in both behavior and response shape, so anything that talks to
//  that endpoint (cron scripts, the Studio "Sync from Master" button)
//  works identically against either player.
//
//  Sync algorithm per category:
//    1. Ask master for the listing (name + sha256 + size + mtime).
//    2. For each remote file:
//       - if missing locally → download (added)
//       - if local sha256 matches → skip (unchanged)
//       - otherwise → download (updated)
//    3. For each local file not in the remote listing → delete (removed)
//
//  All downloads write to a temp file first then atomically rename so
//  a crash mid-sync can't leave us with half-written content.
//

import Foundation

// MARK: - Result shapes (match the Python /system/sync-from-master JSON)

struct CategorySyncResult: Codable, Sendable {
    var ok: Bool = true
    var added: [String] = []
    var updated: [String] = []
    var removed: [String] = []
    var unchangedCount: Int = 0
    var errors: [String] = []
}

struct SyncResult: Codable, Sendable {
    var ok: Bool
    var startedAt: Date
    var masterURL: String?
    var durationMs: Int
    var dbBytes: Int = 0
    /// Set when the database came by delta (only the changed blocks
    /// were downloaded); nil after a full download. `dbBytes` is the
    /// size of the database either way.
    var dbDelta: DatabaseDeltaSync.Stats? = nil
    var dbError: String? = nil
    /// True when the server refused the database because this TV is
    /// not paired with it yet (2026-11-28). Lets callers tell "waiting
    /// to be approved" from a real sync failure.
    var awaitingPairing: Bool = false
    var confs: CategorySyncResult = .init()
    var runtimeAssets: CategorySyncResult = .init()
}

// MARK: - Orchestrator

enum MasterSync {

    /// Pull everything. Never throws — failures are captured per-category
    /// in the result so the caller can show partial-success UX.
    static func syncAll() async -> SyncResult {
        let started = Date()
        let masterURL = SettingsStore.shared.current.masterURL
        let client = MasterClient()

        var result = SyncResult(
            ok: true,
            startedAt: started,
            masterURL: masterURL,
            durationMs: 0
        )

        // DB first — if this fails the others might still be useful but
        // playback won't have a schedule so it's the most important.
        // 2026-11-28: the server keeps the database and the station
        // configs for TVs it has approved. Until this one is paired
        // both answer 401 pairing_required — an expected state, not a
        // failure worth an error line every hour: note it once (via
        // PairingAgent, which is already asking to be approved and
        // re-runs this sync the moment it is) and skip the configs,
        // which would only be refused the same way.
        var awaitingPairing = false
        do {
            let db = try await syncDatabase(client: client)
            result.dbBytes = db.bytes
            result.dbDelta = db.delta
        } catch MasterClient.MasterError.pairingRequired {
            awaitingPairing = true
            result.awaitingPairing = true
            result.dbError = MasterClient.MasterError.pairingRequired.description
            result.ok = false
            PairingAgent.noteServerRefused("the sync")
        } catch {
            result.dbError = String(describing: error)
            result.ok = false
            NSLog("%@", "[MasterSync] DB sync failed: \(error)")
        }

        // Categories. Running these serially (vs concurrently) so log
        // output stays readable and we don't hammer master's small
        // FastAPI worker pool on home networks.
        if awaitingPairing {
            result.confs.ok = false
            result.confs.errors.append(MasterClient.MasterError.pairingRequired.description)
        } else {
            result.confs = await syncCategory(.confs, client: client)
        }
        result.runtimeAssets = await syncCategory(.runtimeAssets, client: client)
        // (The "ppv-tmdb-cache" category was retired 2026-11-28: the
        // server has no /system/ppv-tmdb-cache route — it answered 404
        // on every sync — and nothing on the Mac ever read the files;
        // the PPV pages get their TMDB data from the server directly.)

        if !result.confs.ok || !result.runtimeAssets.ok {
            result.ok = false
        }

        // (contentMappings merge retired 2026-04-29 along with NFS-mode.
        // Players no longer have local content paths to keep in sync.)

        // Adult PIN gate: refresh the gated-channels list so direct-
        // tune intercepts know which channels need PIN. Public
        // endpoint, fast call, best-effort.
        await AdultPinGate.shared.refreshGatedChannels()

        // Pull the user list from master so portal logins on this
        // box validate locally. Best-effort — if it fails we keep
        // whatever cached file we already had (or none on first
        // boot, in which case logins fail until next sync).
        // (The Mac's web server and the Apple TV's service sign people in
        // with it.)
        await syncUsersJSON(masterURL: masterURL)

        // Loudness leveling: pull the house config + apply master's
        // leveling af to the running mpv so this TV matches the browser
        // channels and the other players. Best-effort — on failure we
        // keep whatever af is already set (default-on at VideoPlayer init).
        do {
            let cfg = try await client.fetchAudioConfig()
            await MainActor.run {
                VideoPlayer.shared.applyLoudnessFilter(
                    enabled: cfg.enabled, targetLufs: cfg.targetLufs,
                    masterAF: cfg.af)
            }
        } catch {
            NSLog("%@", "[MasterSync] audio-config fetch failed: \(error)")
        }

        result.durationMs = Int(Date().timeIntervalSince(started) * 1000)
        NSLog("%@", "[MasterSync] done in \(result.durationMs)ms — ok=\(result.ok)")
        return result
    }

    // (contentMappings merge from master retired 2026-04-29 — see
    // syncAll() above. Code lived here as mergeContentMappingsFromMaster.)

    // MARK: - DB

    /// Fetch the user list from master and write it locally so
    /// AuthLocal can validate logins on this box. Same trust model
    /// as the DB sync — LAN-bounded GET, no plaintext passwords
    /// (only PBKDF2-600k hashes).
    private static func syncUsersJSON(masterURL: String?) async {
        guard let masterBase = masterURL,
              !masterBase.isEmpty,
              let url = URL(string: masterBase + "/auth/users-snapshot")
        else { return }
        // Pass the cached media-auth secret. Master gates this
        // endpoint on the header to keep the password-hash dump
        // from being anonymously LAN-pullable.
        var req = URLRequest(url: url)
        // Bounded timeout: a flaky master must not hang the startup /
        // sync path for the loose URLSession default.
        req.timeoutInterval = 10
        let secret = SettingsStore.shared.current.cachedMediaSecret
        if !secret.isEmpty {
            req.setValue(secret, forHTTPHeaderField: "X-Krevon-Media-Auth")
        }
        do {
            let (data, response) = try await URLSession.shared.masterData(for: req)
            guard let http = response as? HTTPURLResponse, http.statusCode == 200,
                  let _ = try? JSONSerialization.jsonObject(with: data) else {
                NSLog("[MasterSync] users-snapshot fetch returned non-JSON or non-200")
                return
            }
            try Storage.ensureDirectories()
            let dst = AuthLocal.usersFile
            let tmp = dst.appendingPathExtension("tmp")
            try data.write(to: tmp, options: .atomic)
            if FileManager.default.fileExists(atPath: dst.path) {
                _ = try FileManager.default.replaceItemAt(dst, withItemAt: tmp)
            } else {
                try FileManager.default.moveItem(at: tmp, to: dst)
            }
            NSLog("%@", "[MasterSync] users.json synced (\(data.count) bytes)")
        } catch {
            NSLog("%@", "[MasterSync] users-snapshot fetch failed: \(error)")
        }
    }

    /// One database sync at a time. The hourly timer, a "Sync now"
    /// press and a command from the server can overlap, and every one
    /// of them builds the new database at the same temp path — two at
    /// once would write over each other's file. The later one waits
    /// (and then usually finds nothing left to fetch).
    private actor DatabaseSyncGate {
        static let shared = DatabaseSyncGate()
        private var busy = false
        private var waiting: [CheckedContinuation<Void, Never>] = []

        func enter() async {
            if !busy {
                busy = true
                return
            }
            await withCheckedContinuation { waiting.append($0) }
        }

        func leave() {
            if waiting.isEmpty {
                busy = false
            } else {
                waiting.removeFirst().resume()
            }
        }
    }

    private static func syncDatabase(client: MasterClient) async throws -> (bytes: Int, delta: DatabaseDeltaSync.Stats?) {
        await DatabaseSyncGate.shared.enter()
        do {
            let synced = try await downloadAndInstallDatabase(client: client)
            await DatabaseSyncGate.shared.leave()
            return synced
        } catch {
            await DatabaseSyncGate.shared.leave()
            throw error
        }
    }

    /// Bring the local database up to the server's current snapshot.
    ///
    /// First by DELTA (DatabaseDeltaSync.swift): fetch only the blocks
    /// that differ from the database this Mac already has — a few MB
    /// instead of the whole file. The assembled file is checksum-
    /// verified to be exactly the server's snapshot. Whenever that is
    /// not possible — no database here yet, an older server without
    /// the routes, most of the file changed, or anything going wrong —
    /// it says why in one line and falls through to the full download,
    /// which is unchanged. Either way the new file is built at the
    /// same temp path and swapped in by `installDatabase`.
    private static func downloadAndInstallDatabase(client: MasterClient) async throws -> (bytes: Int, delta: DatabaseDeltaSync.Stats?) {
        let dst = Storage.databaseFile
        let tmp = dst.appendingPathExtension("tmp")

        let started = Date()
        do {
            // Off the caller's thread (a sync can be started from the
            // main actor): hashing the whole file takes a moment.
            let stats = try await Task.detached(priority: .utility) {
                try await DatabaseDeltaSync.download(
                    local: dst, into: tmp,
                    fetchManifest: { try await client.dbManifest() },
                    fetchBlocks: { try await client.dbBlocks(snapshot: $0, indexes: $1) })
            }.value
            try installDatabase(from: tmp, to: dst)
            let seconds = String(format: "%.1f", Date().timeIntervalSince(started))
            let how = stats.patchedClone == true ? "only those blocks written" : "whole file written"
            NSLog("%@", "[MasterSync] DB synced by delta: fetched \(stats.blocksFetched) of \(stats.blocksTotal) blocks (\(stats.fetchedBytes) of \(stats.totalBytes) bytes; \(how)) in \(seconds)s → \(dst.path)")
            return (stats.totalBytes, stats)
        } catch MasterClient.MasterError.pairingRequired {
            // Not paired: the full download would be refused the same
            // way. Let syncAll() handle it quietly.
            throw MasterClient.MasterError.pairingRequired
        } catch {
            // Expected often enough (first sync, older server) that it
            // is information, not an error. One short line: a network
            // error's full dump follows anyway if the full download
            // fails the same way.
            let why: String
            switch error {
            case let failure as DatabaseDeltaSync.Failure: why = failure.description
            case let refused as MasterClient.MasterError: why = refused.description
            default: why = error.localizedDescription
            }
            NSLog("%@", "[MasterSync] DB delta sync not used (\(why)) — doing a full download")
        }

        let data = try await client.downloadDB()
        try data.write(to: tmp, options: .atomic)
        try installDatabase(from: tmp, to: dst)
        NSLog("%@", "[MasterSync] DB synced (\(data.count) bytes) → \(dst.path)")
        return (data.count, nil)
    }

    /// Swap a finished database file into place — the one way a synced
    /// database goes live, whichever way it was downloaded.
    private static func installDatabase(from tmp: URL, to dst: URL) throws {
        // FileManager.replaceItem is the macOS atomic-swap primitive.
        // Works whether or not dst exists.
        if FileManager.default.fileExists(atPath: dst.path) {
            _ = try FileManager.default.replaceItemAt(dst, withItemAt: tmp)
        } else {
            try FileManager.default.moveItem(at: tmp, to: dst)
        }
        // CRITICAL: drop the OLD database's WAL/SHM sidecars. Local
        // readers open the DB read-write (SQLite needs the sidecars),
        // so a local -wal can exist — and after the swap the next
        // connection would REPLAY that stale WAL into the freshly
        // synced file, silently corrupting the schedule mirror until
        // the next sync (2026-06-10 review). SQLite names them
        // "<db>-wal"/"<db>-shm" (dash, not a path extension).
        for suffix in ["-wal", "-shm"] {
            let sidecar = URL(fileURLWithPath: dst.path + suffix)
            if FileManager.default.fileExists(atPath: sidecar.path) {
                try? FileManager.default.removeItem(at: sidecar)
                NSLog("%@", "[MasterSync] removed stale sidecar \(sidecar.lastPathComponent)")
            }
        }
    }

    // MARK: - Per-category

    /// Relative paths/prefixes that must not be touched by a given
    /// category's orphan sweep, even if the master listing doesn't
    /// include them. Currently only matters for `runtimeAssets`
    /// because the runtime/ directory also houses the synced DB,
    /// which does not appear in /system/runtime-assets.
    private static func protectedPaths(for category: SyncCategory) -> Set<String> {
        switch category {
        case .runtimeAssets:
            return [
                "krevon_fluid.db",
                "krevon_fluid.db-wal",
                "krevon_fluid.db-shm",
                "krevon_fluid.db.tmp",
                "hls",                  // Live TV HLS segments + manifest (directory; matched as a path prefix)
                // User-provided fallback video referenced by
                // PlaybackController.fallbackURL — never synced from
                // master (intentionally local-only) so it would be
                // swept as an orphan and deleted on every sync. Added
                // 2026-04-20 after code-review pass flagged it.
                "technical_difficulties.mp4",
            ]
        case .confs:
            return []
        }
    }

    private static func syncCategory(_ category: SyncCategory, client: MasterClient) async -> CategorySyncResult {
        var result = CategorySyncResult()
        let localDir = category.localDirectory
        let protected = protectedPaths(for: category)

        // Listing
        let remoteFiles: [RemoteFile]
        do {
            remoteFiles = try await client.list(category)
        } catch {
            // Both list endpoints (/system/confs, /system/runtime-assets)
            // exist on the current master. The 404 short-circuit below
            // stays as a guard for a master too old to have one: a 404
            // is a no-op success so the overall sync result stays
            // ok=true and the modal shows green. Any other error
            // (network, 5xx, JSON decode) still fails loudly.
            if case MasterClient.MasterError.pairingRequired = error {
                // Not paired (yet, or any more): quiet — see syncAll.
                result.ok = false
                result.errors.append(MasterClient.MasterError.pairingRequired.description)
                PairingAgent.noteServerRefused("the sync")
                return result
            }
            let errStr = "\(error)"
            if errStr.contains("HTTP 404") {
                NSLog("%@", "[MasterSync] \(category.rawValue): list endpoint returned 404 — skipping (older master?)")
                return result   // ok=true, nothing added/updated/removed
            }
            result.ok = false
            result.errors.append("list failed: \(error)")
            NSLog("%@", "[MasterSync] \(category.rawValue): list failed: \(error)")
            return result
        }

        // Local inventory (relative paths under localDir), filtered to
        // exclude protected paths (the DB, the PPV cache subtree, etc).
        // FileManager.enumerator on a deep tree blocks; run it on a
        // background priority Task so the calling Vapor handler's
        // event loop isn't pinned during a large sync. Code review
        // 2026-05-03 flagged the on-thread walk.
        let localFiles: Set<String> = await Task.detached(priority: .utility) {
            let all = enumerateRelativeFiles(under: localDir)
            return Set(all.filter { rel in
                !protected.contains(where: { rel == $0 || rel.hasPrefix($0 + "/") })
            })
        }.value
        let remoteByName = Dictionary(uniqueKeysWithValues: remoteFiles.map { ($0.name, $0) })

        // Pass 1: download new + changed
        for remote in remoteFiles {
            let localURL = localDir.appendingPathComponent(remote.name)
            let alreadyHaveIt: Bool
            do {
                let localHash = try SyncCategory.localSHA256(of: localURL)
                alreadyHaveIt = (localHash == remote.sha256)
            } catch {
                alreadyHaveIt = false
            }

            if alreadyHaveIt {
                result.unchangedCount += 1
                continue
            }

            let isNew = !FileManager.default.fileExists(atPath: localURL.path)
            do {
                let data = try await client.download(category, name: remote.name)
                try writeFileAtomically(data: data, to: localURL)
                if isNew {
                    result.added.append(remote.name)
                } else {
                    result.updated.append(remote.name)
                }
            } catch MasterClient.MasterError.pairingRequired {
                // Pairing was revoked mid-sync: every remaining file
                // would be refused too. Stop here; the first sync after
                // this TV is paired again finishes the job.
                result.ok = false
                result.errors.append(MasterClient.MasterError.pairingRequired.description)
                PairingAgent.noteServerRefused("the sync")
                return result
            } catch {
                result.ok = false
                let msg = "\(remote.name): \(error)"
                result.errors.append(msg)
                NSLog("%@", "[MasterSync] \(category.rawValue): \(msg)")
            }
        }

        // Pass 2: remove orphans (local files no longer on master)
        for localName in localFiles where remoteByName[localName] == nil {
            let url = localDir.appendingPathComponent(localName)
            do {
                try FileManager.default.removeItem(at: url)
                result.removed.append(localName)
            } catch {
                result.ok = false
                result.errors.append("remove \(localName): \(error)")
            }
        }

        NSLog("%@", "[MasterSync] \(category.rawValue): +\(result.added.count) ~\(result.updated.count) -\(result.removed.count) =\(result.unchangedCount)")
        return result
    }

    // MARK: - File helpers

    /// Returns paths of all regular files under `dir`, expressed as
    /// directory-relative POSIX paths (matches the master's listing
    /// shape, e.g. "guide_images/promo.png"). Recurses into subdirectories.
    private static func enumerateRelativeFiles(under dir: URL) -> Set<String> {
        var result: Set<String> = []
        guard let enumerator = FileManager.default.enumerator(
            at: dir,
            includingPropertiesForKeys: [.isRegularFileKey],
            options: [.skipsHiddenFiles]
        ) else { return result }

        let basePath = dir.standardizedFileURL.path
        for case let url as URL in enumerator {
            guard let isFile = (try? url.resourceValues(forKeys: [.isRegularFileKey]))?.isRegularFile, isFile else { continue }
            let full = url.standardizedFileURL.path
            guard full.hasPrefix(basePath + "/") else { continue }
            let relative = String(full.dropFirst(basePath.count + 1))
            result.insert(relative)
        }
        return result
    }

    /// Write to `url.tmp` then atomically swap into `url`. Creates any
    /// missing parent directories first (file names with slashes like
    /// "guide_images/promo.png" require this).
    private static func writeFileAtomically(data: Data, to url: URL) throws {
        let parent = url.deletingLastPathComponent()
        try FileManager.default.createDirectory(at: parent, withIntermediateDirectories: true)

        let tmp = url.appendingPathExtension("tmp")
        try data.write(to: tmp, options: .atomic)
        if FileManager.default.fileExists(atPath: url.path) {
            _ = try FileManager.default.replaceItemAt(url, withItemAt: tmp)
        } else {
            try FileManager.default.moveItem(at: tmp, to: url)
        }
    }
}
