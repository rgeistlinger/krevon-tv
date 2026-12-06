//
//  Server.swift
//  KrevonPlayer
//
//  In-process Vapor HTTP server. Hosts the player API that Krevon Studio
//  (Mac admin) and KrevonRemote (iOS) talk to over the network. Same role
//  as the FastAPI server in the Python player, but native and embedded
//  in the .app bundle.
//
//  Lifecycle: started from AppDelegate.applicationDidFinishLaunching,
//  shut down from applicationWillTerminate. Runs on its own dispatch
//  queue so the main thread stays free for SwiftUI / AppKit.
//
//  Port: a new install listens on 7978, the players' port (the server is
//  on 7979, so one Mac can run both; 2026-11-30). A Mac set up
//  before keeps the port in its settings.json. Per-box overrides live
//  in each box's own settings.json.
//

import Foundation
import Network  // NWConnection for the post-spawn bind probe
import Vapor

actor PlayerServer {

    /// Default HTTP port of a new install: 7978, the players' port, as on
    /// Linux and Windows; the server keeps 7979. Per-box overrides live in
    /// each box's settings.json.
    static let defaultPort: Int = 7978

    /// Marketing version, surfaced via /system/health. Read once at boot.
    static let appVersion: String = {
        Bundle.main.object(forInfoDictionaryKey: "CFBundleShortVersionString") as? String ?? "0.0.0"
    }()

    /// Unix timestamp the server booted at; used to compute uptime in /system/health.
    static let startedAt: Date = Date()

    private var app: Application?

    /// Boot Vapor on a background task. Returns once the server is bound
    /// and accepting connections (or throws if bind fails).
    /// If `port` is nil, reads from `SettingsStore.shared.current.serverPort`.
    func start(port: Int? = nil) async throws {
        guard app == nil else { return }

        let resolvedPort = port ?? SettingsStore.shared.current.serverPort

        // Vapor 4.99+ uses async Application initializer.
        let env = try Environment.detect()
        let application = try await Application.make(env)
        application.http.server.configuration.hostname = "0.0.0.0"
        application.http.server.configuration.port = resolvedPort

        // Quiet the default Vapor logger a bit — we'll use NSLog for our
        // own messages and don't want every request spammed at info level.
        // (Temporarily .info to debug calibration wizard request flow —
        // will revert once that's stable.)
        application.logger.logLevel = .info

        // CORS: the games-channel UI page (games_tv_browse.html) is
        // master-served (origin = master URL), but it needs to call
        // PLAYER endpoints (/player/emulator/* for the in-app
        // calibration wizard). Without CORS the browser would block
        // those cross-origin requests.
        //
        // 2026-06-10: tightened from `.all`. The wildcard waived the
        // browser's same-origin protection for EVERY page on the
        // internet — any site someone in the house visited could read
        // /system/logs, /player/status, /debug/stations etc. cross-
        // origin (reads only; MutationOriginGuard already blocks
        // cross-origin writes). The only legitimate cross-origin
        // caller is the CONFIGURED master, so allow exactly that
        // origin (+ localhost forms for local dev/wizard pages). The
        // master URL is read once at server boot — it only changes
        // via settings flows that restart the app/server anyway.
        var allowedOrigins: [String] = [
            "http://localhost:\(resolvedPort)",
            "http://127.0.0.1:\(resolvedPort)",
        ]
        if let raw = SettingsStore.shared.current.masterURL,
           let mu = URL(string: raw), let host = mu.host {
            let scheme = mu.scheme ?? "http"
            var origin = "\(scheme)://\(host)"
            if let p = mu.port { origin += ":\(p)" }
            allowedOrigins.append(origin)
        }
        let cors = CORSMiddleware(configuration: .init(
            allowedOrigin: .any(allowedOrigins),
            allowedMethods: [.GET, .POST, .PUT, .DELETE, .OPTIONS],
            allowedHeaders: [.accept, .authorization, .contentType, .origin, .xRequestedWith]
        ))
        application.middleware.use(cors, at: .beginning)
        NSLog("[Server] CORS allow-list: %@", allowedOrigins.joined(separator: ", "))
        // Refuse requests addressed to a name this TV doesn't answer to
        // (DNS rebinding) — ahead of everything, CORS included.
        application.middleware.use(HostGuard(), at: .beginning)

        registerRoutes(application)

        // Run application.execute() in a detached task — it blocks
        // forever on the success path (Vapor's run-loop), so we can't
        // await it directly. But we DO want to surface bind failures
        // (port conflict, EADDRINUSE) to the caller instead of letting
        // the app boot with a silently-down HTTP server.
        //
        // Pattern: detach the server task, then probe 127.0.0.1:port
        // with a short timeout. If the probe connects, bind worked
        // and we return cleanly. If the probe times out or the
        // detached task throws first, the error gets re-raised.
        let serverTask = Task.detached {
            do {
                try await application.execute()
            } catch {
                NSLog("%@", "[PlayerServer] Vapor execute() failed: \(error)")
                throw error
            }
        }

        let bindOK = await Self.probePortReady(
            port: resolvedPort, timeoutSeconds: 3.0,
        )
        if !bindOK {
            // Bind never came up. Cancel the runtime task; if it
            // threw a real error (e.g. EADDRINUSE), re-raise. Otherwise
            // surface a generic timeout so the caller has SOMETHING
            // to report.
            serverTask.cancel()
            do {
                _ = try await serverTask.value
            } catch {
                // App lifecycle is owned by the caller — try to clean
                // up the half-built application before propagating.
                try? await application.asyncShutdown()
                throw error
            }
            try? await application.asyncShutdown()
            throw PlayerServerError.bindTimeout(port: resolvedPort)
        }

        self.app = application
        NSLog("%@", "[PlayerServer] listening on http://0.0.0.0:\(resolvedPort)")
    }

    /// Errors PlayerServer.start can surface to its caller. New cases
    /// land here as we discover real-world failure modes.
    enum PlayerServerError: Error, CustomStringConvertible {
        case bindTimeout(port: Int)

        var description: String {
            switch self {
            case .bindTimeout(let port):
                return "HTTP server failed to bind on port \(port) within the timeout. " +
                    "Another process may be using the port. Adjust serverPort in Settings."
            }
        }
    }

    /// Probe 127.0.0.1:port for ~`timeoutSeconds`. Returns true the
    /// moment a connection succeeds; false if the timeout elapses.
    /// Uses Network framework rather than POSIX sockets so we don't
    /// need to manually busy-loop or pull in a Vapor utility.
    private static func probePortReady(port: Int, timeoutSeconds: Double) async -> Bool {
        guard let nwPort = NWEndpoint.Port(rawValue: UInt16(port)) else {
            return false
        }
        let host = NWEndpoint.Host("127.0.0.1")

        let probeStartedAt = Date()
        // Poll every 100ms until we get a successful connection or the
        // timeout window elapses. Each attempt is its own NWConnection
        // so a stuck attempt doesn't drag the whole probe down.
        while Date().timeIntervalSince(probeStartedAt) < timeoutSeconds {
            let connected = await Self.singleProbeAttempt(host: host,
                                                          port: nwPort,
                                                          attemptTimeout: 0.5)
            if connected {
                return true
            }
            try? await Task.sleep(nanoseconds: 100_000_000)  // 100ms
        }
        return false
    }

    /// Single short-lived NWConnection attempt; resolves the moment the
    /// connection enters .ready, .failed, or .cancelled. Cancels the
    /// connection regardless of outcome to avoid leaks.
    private static func singleProbeAttempt(host: NWEndpoint.Host,
                                           port: NWEndpoint.Port,
                                           attemptTimeout: Double) async -> Bool {
        await withCheckedContinuation { (cont: CheckedContinuation<Bool, Never>) in
            let conn = NWConnection(host: host, port: port, using: .tcp)
            // Resolved-once latch — NWConnection state transitions can
            // fire multiple times.
            let resumed = NSLock()
            var didResume = false
            let resolve: (Bool) -> Void = { ok in
                resumed.lock(); defer { resumed.unlock() }
                if didResume { return }
                didResume = true
                conn.cancel()
                cont.resume(returning: ok)
            }
            conn.stateUpdateHandler = { state in
                switch state {
                case .ready:           resolve(true)
                case .failed, .cancelled: resolve(false)
                default:               break
                }
            }
            // Timeout fallback so a hung .preparing state doesn't
            // pin the probe forever.
            DispatchQueue.global().asyncAfter(deadline: .now() + attemptTimeout) {
                resolve(false)
            }
            conn.start(queue: .global())
        }
    }

    /// Cleanly shut down Vapor. Called from AppDelegate.applicationWillTerminate.
    func stop() async {
        guard let application = app else { return }
        do {
            try await application.asyncShutdown()
        } catch {
            NSLog("%@", "[PlayerServer] shutdown error: \(error)")
        }
        self.app = nil
        NSLog("[PlayerServer] stopped")
    }

    // MARK: - Routes

    private nonisolated func registerRoutes(_ app: Application) {
        // GET /system/health — disk/db/uptime/catalog stats for THIS box.
        // Response shape matches the Python player's so the portal's
        // index.html health-card grid populates with zero JS changes.
        // Sections we don't have on Mac (logs file, backups) are
        // omitted — index.html shows those cards as
        // "unavailable", which is the truthful answer.
        app.get("system", "health") { _ -> Response in
            let runtimeDir = Storage.runtimeDir
            let dbFile = Storage.databaseFile
            // SQLite names sidecars "<db>-wal"/"<db>-shm" (dash);
            // appendingPathExtension produced "db.wal" so these stats
            // always read 0 (2026-06-10 review).
            let walFile = URL(fileURLWithPath: dbFile.path + "-wal")
            let shmFile = URL(fileURLWithPath: dbFile.path + "-shm")
            let fm = FileManager.default

            // Disk: free / total bytes for the volume backing runtime/.
            var diskJSON: [String: Any] = ["path": runtimeDir.path]
            if let attrs = try? fm.attributesOfFileSystem(forPath: runtimeDir.path),
               let total = attrs[.systemSize] as? NSNumber,
               let free = attrs[.systemFreeSize] as? NSNumber {
                let totalBytes = total.int64Value
                let freeBytes = free.int64Value
                let usedBytes = totalBytes - freeBytes
                diskJSON["total_bytes"] = totalBytes
                diskJSON["used_bytes"] = usedBytes
                diskJSON["free_bytes"] = freeBytes
                diskJSON["percent_used"] = totalBytes > 0
                    ? round((Double(usedBytes) / Double(totalBytes)) * 1000) / 10
                    : 0
            }

            // Database: file sizes for the synced DB + its WAL/SHM.
            func size(_ url: URL) -> Int64 {
                ((try? fm.attributesOfItem(atPath: url.path))?[.size] as? NSNumber)?.int64Value ?? 0
            }
            let dbSize = size(dbFile)
            let walSize = size(walFile)
            let shmSize = size(shmFile)
            let dbJSON: [String: Any] = [
                "path": "runtime/krevon_fluid.db",
                "size_bytes": dbSize,
                "wal_bytes": walSize,
                "shm_bytes": shmSize,
                "total_bytes": dbSize + walSize + shmSize,
            ]

            // Catalog: count of stations from the synced master mirror.
            var catalogJSON: [String: Any] = [:]
            if let stations = try? StationsCatalog.all() {
                catalogJSON["total_entries"] = stations.count
            }

            // Uptime: same shape as Linux player.
            let isoFormatter = ISO8601DateFormatter()
            isoFormatter.formatOptions = [.withInternetDateTime]
            let uptimeJSON: [String: Any] = [
                "api_server_started_at": isoFormatter.string(from: PlayerServer.startedAt),
                "seconds": round(Date().timeIntervalSince(PlayerServer.startedAt) * 10) / 10,
                "note": "API server uptime (matches the Mac app process uptime since they're the same).",
            ]

            let payload: [String: Any] = [
                "disk": diskJSON,
                "database": dbJSON,
                "catalog": catalogJSON,
                "uptime": uptimeJSON,
                "timestamp": isoFormatter.string(from: Date()),
            ]

            let data = (try? JSONSerialization.data(withJSONObject: payload)) ?? Data("{}".utf8)
            var headers = HTTPHeaders()
            headers.add(name: "content-type", value: "application/json")
            return Response(status: .ok, headers: headers, body: .init(data: data))
        }

        // POST /system/sync-from-master — pull DB + configs + runtime
        // assets from the configured master URL.
        // Returns SyncResult plus stage/error fields that the portal's
        // sync modal reads on failure ("Sync failed at <stage>: <error>").
        app.post("system", "sync-from-master") { _ async -> Response in
            let result = await MasterSync.syncAll()
            // Build a JSON merging SyncResult + the stage/error keys
            // that common.js's runSyncFromMaster handler expects on
            // !ok responses. We compute stage from the first thing
            // that errored, in priority order.
            // snake_case so the portal's runSyncFromMaster handler
            // finds db_bytes / duration_ms / reloaded (it's reading
            // the Python player's wire format).
            let encoder = JSONEncoder()
            encoder.dateEncodingStrategy = .iso8601
            encoder.keyEncodingStrategy = .convertToSnakeCase
            var dict = (try? encoder.encode(result))
                .flatMap { try? JSONSerialization.jsonObject(with: $0) as? [String: Any] }
                ?? [:]
            // Linux player holds station catalog + schedule in memory,
            // so after a sync it explicitly refreshes those caches and
            // reports `reloaded: true` ("reload pushed" in the modal).
            // Mac player has no in-memory caches: StationsCatalog
            // rescans confs/ on every call, ScheduleReader opens the
            // DB fresh per query. Newly synced data is in effect the
            // moment sync writes the file — semantically equivalent to
            // a successful reload. Report true so the modal accurately
            // says "reload pushed" rather than the misleading "skipped".
            if dict["reloaded"] == nil {
                dict["reloaded"] = result.ok
            }
            if !result.ok {
                if let dbError = result.dbError {
                    dict["stage"] = "database"
                    dict["error"] = dbError
                } else if let confErr = result.confs.errors.first {
                    dict["stage"] = "confs"
                    dict["error"] = confErr
                } else if let runErr = result.runtimeAssets.errors.first {
                    dict["stage"] = "runtime-assets"
                    dict["error"] = runErr
                } else {
                    dict["stage"] = "unknown"
                    dict["error"] = "sync reported failure but no error message was captured"
                }
            }
            let data = (try? JSONSerialization.data(withJSONObject: dict)) ?? Data("{}".utf8)
            var headers = HTTPHeaders()
            headers.add(name: "content-type", value: "application/json")
            // HTTP status reflects success/failure so the portal modal's
            // `if (!response.ok)` branch fires correctly. Previously this
            // always returned 200 even when sync threw mid-write — modal
            // would display "success" while the DB was actually broken.
            // Caught by code-review pass 2026-04-20.
            let status: HTTPResponseStatus = result.ok ? .ok : .internalServerError
            return Response(status: status, headers: headers, body: .init(data: data))
        }

        // GET /system/sync-status — last-sync metadata. Used by the
        // portal's "Sync from Master" modal to show "Last synced: Nm
        // ago" + the configured master URL. Without this route the
        // catch-all proxy forwards to master, which returns ITS own
        // data (null master_url, master's db mtime) → the modal would
        // misleadingly display "(not configured)" on a player that
        // has masterURL set just fine.
        app.get("system", "sync-status") { _ -> Response in
            let dbFile = Storage.databaseFile
            let attrs = try? FileManager.default.attributesOfItem(atPath: dbFile.path)
            let mtime = (attrs?[.modificationDate] as? Date) ?? Date(timeIntervalSince1970: 0)
            let isoFormatter = ISO8601DateFormatter()
            isoFormatter.formatOptions = [.withInternetDateTime]

            var payload: [String: Any] = [
                // Always "player" — KrevonPlayer.app is, by definition,
                // a player. Mirrors the Linux server's /sync-status
                // role field (which can be "master" / "player" /
                // "standalone"). The portal + Studio both branch on
                // this; without it the Mac player looked like an
                // un-roled box and clients had to special-case it.
                "role": "player",
                "master_url": SettingsStore.shared.current.masterURL ?? NSNull(),
                "local_db_path": dbFile.path,
            ]
            if mtime.timeIntervalSince1970 > 0 {
                payload["local_db_mtime"] = mtime.timeIntervalSince1970
                payload["local_db_iso"] = isoFormatter.string(from: mtime)
            }

            let data = (try? JSONSerialization.data(withJSONObject: payload)) ?? Data("{}".utf8)
            var headers = HTTPHeaders()
            headers.add(name: "content-type", value: "application/json")
            return Response(status: .ok, headers: headers, body: .init(data: data))
        }

        // GET /system/genres — serve the synced confs/genres.json so
        // the web portal's guide page can color show cells by genre.
        // Master writes this file; the conf sync step copies it into
        // our local Storage.confsDir. Serving it locally (rather than
        // proxying) matches the Linux player's behavior and works even
        // if master is briefly unreachable.
        //
        // Returns {} (empty object) on any error — portal JS treats
        // that as "no coloring" which is the right graceful degrade.
        app.get("system", "genres") { _ -> Response in
            let path = Storage.confsDir.appendingPathComponent("genres.json")
            var headers = HTTPHeaders()
            headers.add(name: "content-type", value: "application/json")
            if let data = try? Data(contentsOf: path),
               // Validate it's JSON before handing back so the portal
               // doesn't barf on a truncated or mid-write sync file.
               (try? JSONSerialization.jsonObject(with: data)) != nil {
                return Response(status: .ok, headers: headers, body: .init(data: data))
            }
            return Response(status: .ok, headers: headers, body: .init(string: "{}"))
        }

        // GET /system/logs — tail of the player's own stderr-captured
        // log file. Response shape mirrors master's /system/logs so the
        // existing static/logs.html portal page works without changes.
        // ?file=current|krevonplayer.log|krevonplayer.log.<1…3> selects which
        // file (only allowlisted basenames accepted), ?lines=N caps
        // the tail, ?level=info|warning|error filters by log level
        // (best-effort substring match — Mac NSLog format isn't as
        // strict as Python's), ?search=substr filters by free text.
        app.get("system", "logs") { req -> Response in
            let file = (try? req.query.get(String.self, at: "file")) ?? ""
            let lines = max(1, min(5000, (try? req.query.get(Int.self, at: "lines")) ?? 500))
            let level = ((try? req.query.get(String.self, at: "level")) ?? "").lowercased()
            let search = ((try? req.query.get(String.self, at: "search")) ?? "").lowercased()

            guard let url = LogCapture.resolveFile(file) else {
                throw Abort(.badRequest, reason: "unknown log file: \(file)")
            }
            let effectiveName = url.lastPathComponent
            let availableJSON: [[String: Any]] = LogCapture.availableFiles().map {
                [ "name": $0.name, "size_bytes": $0.sizeBytes, "modified": $0.modified ]
            }
            if !FileManager.default.fileExists(atPath: url.path) {
                let payload: [String: Any] = [
                    "file": effectiveName,
                    "available_files": availableJSON,
                    "lines": [],
                    "total_lines_returned": 0,
                    "note": "Log file does not exist yet.",
                ]
                let data = (try? JSONSerialization.data(withJSONObject: payload)) ?? Data("{}".utf8)
                var headers = HTTPHeaders()
                headers.add(name: "content-type", value: "application/json")
                return Response(status: .ok, headers: headers, body: .init(data: data))
            }
            let raw = LogCapture.readLastLines(url, count: lines)
            // Level filter — substring match against common bracket
            // tags we use ([Libretro], [VideoPlayer], etc. don't carry
            // a level token like Python; we approximate by filtering
            // on the WARNING / ERROR words being present in-line).
            let levelMatchers: [String] = {
                switch level {
                case "error", "critical", "fatal": return ["error", "fatal", "critical"]
                case "warn", "warning":            return ["error", "fatal", "critical", "warn"]
                case "info":                       return [""]   // pass everything (info baseline)
                case "debug":                      return [""]
                default:                           return [""]
                }
            }()
            let filtered: [String] = raw.compactMap { line in
                let lower = line.lowercased()
                if !search.isEmpty && !lower.contains(search) { return nil }
                if levelMatchers.contains("") {
                    // No effective level filter — pass everything.
                    return line
                }
                if levelMatchers.contains(where: { lower.contains($0) }) {
                    return line
                }
                return nil
            }
            let payload: [String: Any] = [
                "file": effectiveName,
                "available_files": availableJSON,
                "lines": filtered,
                "total_lines_returned": filtered.count,
                "pre_filter_count": raw.count,
            ]
            let data = (try? JSONSerialization.data(withJSONObject: payload)) ?? Data("{}".utf8)
            var headers = HTTPHeaders()
            headers.add(name: "content-type", value: "application/json")
            return Response(status: .ok, headers: headers, body: .init(data: data))
        }

        // GET /system/logs/download — raw log file for save-as. Same
        // allowlist as /system/logs.
        app.get("system", "logs", "download") { req -> Response in
            let file = (try? req.query.get(String.self, at: "file")) ?? ""
            guard let url = LogCapture.resolveFile(file) else {
                throw Abort(.badRequest, reason: "unknown log file: \(file)")
            }
            guard let data = LogCapture.readRedacted(url) else {
                throw Abort(.notFound, reason: "log file does not exist yet")
            }
            var headers = HTTPHeaders()
            headers.add(name: "content-type", value: "text/plain; charset=utf-8")
            headers.add(name: "content-disposition", value: "attachment; filename=\"\(url.lastPathComponent)\"")
            return Response(status: .ok, headers: headers, body: .init(data: data))
        }

        // GET /player/info — system metrics. Used by KrevonRemote as the
        // "test connection" probe (always succeeds, no playback dependency).
        // Response shape mirrors the Python player's psutil-derived JSON
        // so existing client UIs render with no branching.
        // GET /player/disabled-channels — read-only snapshot of this
        // player's per-box channel hide list. Used by the master-served
        // guide page (loaded into WKWebView) to filter rows: same page
        // renders on every player but each player decides locally what
        // to hide. Master never sees this list — it's strictly local.
        app.get("player", "disabled-channels") { _ async -> [String: [Int]] in
            let list = await MainActor.run {
                SettingsStore.shared.current.disabledChannels.sorted()
            }
            return ["disabled_channels": list]
        }

        // PUT /player/disabled-channels — replace the per-box hide list.
        // Body: {"disabled_channels": [int, ...]}. Used by the master-
        // served Player Channels portal page so the operator can flip
        // visibility without editing settings.json by hand. Persists
        // immediately (SettingsStore.update writes through to disk).
        app.put("player", "disabled-channels") { req async throws -> [String: [Int]] in
            struct Body: Content { let disabled_channels: [Int] }
            // Channel-lock PIN gate. If a channelLockPin is set on this
            // box, changing the hide list requires it (so a kid can't
            // un-hide a channel an adult hid). PIN travels in a header
            // so it never lands in URL/query logs. No PIN configured →
            // open (back-compat). The PIN does NOT gate tuning; hidden
            // channels are blocked from tuning regardless.
            let configured = await MainActor.run {
                SettingsStore.shared.current.channelLockPin
            }
            if !configured.isEmpty {
                let supplied = req.headers.first(name: "X-Krevon-Channel-Lock-Pin") ?? ""
                guard krevonConstantTimeEqual(supplied, configured) else {
                    throw Abort(.forbidden, reason: "channel-lock PIN required or incorrect")
                }
            }
            let body = try req.content.decode(Body.self)
            let cleaned = Array(Set(body.disabled_channels)).sorted()
            try await MainActor.run {
                try SettingsStore.shared.update { $0.disabledChannels = cleaned }
            }
            return ["disabled_channels": cleaned]
        }

        // GET /player/channel-lock/status — does changing the hide
        // list require a PIN on this box? Lets the portal page +
        // on-TV section decide whether to prompt before editing.
        app.get("player", "channel-lock", "status") { _ async -> [String: Bool] in
            let req = await MainActor.run {
                !SettingsStore.shared.current.channelLockPin.isEmpty
            }
            return ["pin_required": req]
        }

        // POST /player/channel-lock/pin — set / change / clear the
        // channel-lock PIN. Body: {old_pin, new_pin}. If a PIN is
        // already set, old_pin must match (you can't change a lock
        // you can't open). Empty new_pin clears the gate. Setting the
        // first PIN needs no old_pin (none exists yet).
        app.post("player", "channel-lock", "pin") { req async throws -> [String: Bool] in
            struct Body: Content { let old_pin: String?; let new_pin: String }
            let body = try req.content.decode(Body.self)
            let current = await MainActor.run {
                SettingsStore.shared.current.channelLockPin
            }
            if !current.isEmpty {
                guard krevonConstantTimeEqual(body.old_pin ?? "", current) else {
                    throw Abort(.forbidden, reason: "current PIN incorrect")
                }
            }
            let newPin = body.new_pin.trimmingCharacters(in: .whitespaces)
            try await MainActor.run {
                try SettingsStore.shared.update { $0.channelLockPin = newPin }
            }
            return ["ok": true, "pin_set": !newPin.isEmpty]
        }

        app.get("player", "info") { _ -> PlayerInfo in
            let mem = SystemMetrics.memory()
            let cpu = SystemMetrics.cpu()
            let sys = SystemMetrics.system()
            let gb: (UInt64) -> Double = { Double($0) / 1_073_741_824 }
            return PlayerInfo(
                temperature: "unavailable",   // Python returns same on non-Pi hosts
                memory: PlayerInfo.Memory(
                    total_gb: gb(mem.totalBytes),
                    available_gb: gb(mem.availableBytes),
                    used_gb: gb(mem.usedBytes),
                    used_percent: mem.usedPercent
                ),
                cpu: PlayerInfo.CPU(
                    cores: cpu.cores,
                    load_1min: cpu.load1,
                    load_5min: cpu.load5,
                    load_15min: cpu.load15,
                    load_percent: cpu.loadPercent
                ),
                system: PlayerInfo.System(
                    platform: sys.platform,
                    architecture: sys.architecture,
                    hostname: sys.hostname
                )
            )
        }

        // GET /player/status — current playback state. Composes the
        // tuned channel (PlayerState) with station metadata
        // (StationsCatalog) and current schedule slot (ScheduleReader)
        // to return real now-playing info plus actual mpv state.
        // PPV detection runs first: if a PPV movie is active, report
        // content_type=ppv so the iOS Remote enables its transport
        // controls (-30s / ⏯ / +30s) which it gates on that string.
        app.get("player", "status") { _ async -> PlayerStatus in
            let isoFormatter = ISO8601DateFormatter()
            isoFormatter.formatOptions = [.withInternetDateTime]

            let state = PlayerState.shared
            let timestamp = isoFormatter.string(from: state.lastTunedAt)

            // Three different surfaces can be "playing" something on
            // the Mac player:
            //   - mpv loaded → video / PPV channels
            //   - WKWebView active (currentWebURL set) → web channels +
            //     PPV browser between movies
            //   - SwiftUI guide view → guide channel (no mpv, no web)
            // Without all three we under-report "stopped" on whichever
            // surface isn't covered. Affects /player/status display in
            // the Remote AND the transport-row enable gate.
            let loaded = await MainActor.run { VideoPlayer.shared.isLoaded() }
            let paused = await MainActor.run { VideoPlayer.shared.currentlyPaused() }
            let webActive = state.currentWebURL != nil
            let guideActive = state.currentStation?.networkType == .guide
            let isPlaying = loaded || webActive || guideActive
            let playStatus = !isPlaying ? "stopped" : (paused ? "paused" : "playing")

            // PPV active? Override content_type so Remote enables transport.
            let isPPVActive = await PlaybackController.shared.isPlayingPPV()
            // TV Shows native episode playback — same transport treatment.
            let isTVShowActive = await PlaybackController.shared.isPlayingTVShow()

            // No tuned channel + empty catalog → "off" placeholder.
            guard let channel = state.effectiveChannel(),
                  let station = try? StationsCatalog.station(forChannel: channel) else {
                let gate = await MainActor.run { (
                    AdultPinGate.shared.pinPromptActive,
                    AdultPinGate.shared.pendingChannel ?? 0,
                    AdultPinGate.shared.isUnlocked()
                ) }
                return PlayerStatus(
                    status: playStatus,
                    network_name: "",
                    channel_number: 0,
                    timestamp: timestamp,
                    title: "",
                    content_type: isPPVActive ? "ppv" : (isTVShowActive ? "tvshow" : ""),
                    adult_pin_prompt_active: gate.0,
                    adult_pin_pending_channel: gate.1,
                    adult_unlocked: gate.2
                )
            }

            // Standard stations: ask the schedule reader what's on now.
            // Other station types (web, guide) don't have
            // liquid_blocks data — show the station name as the title.
            var title = station.networkName
            var contentType = ""
            // The programme, as a viewer would say it (2026-12-05: the
            // remote and the server's Home page show the show/episode or
            // movie on now — a TV Shows episode too — never a file).
            var showTitle: String? = nil
            var episodeTitle: String? = nil
            var seasonNumber: Int? = nil
            var episodeNumber: Int? = nil
            if station.hasSchedule,
               let current = try? ScheduleReader.currentItem(station: station.networkName) {
                title = current.block.title
                contentType = current.item.content_type
                if let e = try? ScheduleReader.enrichment(for: current.block),
                   let show = e.showTitle, !show.isEmpty {
                    showTitle = show
                    episodeTitle = (e.episodeTitle?.isEmpty == false) ? e.episodeTitle : nil
                    title = show
                }
            } else if station.networkType == .web {
                contentType = "web"
            } else if station.networkType == .guide {
                contentType = "guide"
            }

            // PPV overrides whatever the schedule says — if mpv is
            // playing a rented movie, that's what's actually on screen.
            if isPPVActive {
                contentType = "ppv"
                if let uuid = await PlaybackController.shared.activePPVEntryUUID(),
                   let info = try? WatchProgress.episodeInfo(uuid: uuid),
                   !info.showTitle.isEmpty {
                    title = info.showTitle
                    showTitle = info.showTitle
                    episodeTitle = nil
                    seasonNumber = nil
                    episodeNumber = nil
                }
            } else if isTVShowActive {
                // A TV Shows episode plays over its web channel — mpv is
                // what's on screen, so report tvshow (enables transport).
                contentType = "tvshow"
                if let uuid = await PlaybackController.shared.activeTVShowEntryUUID(),
                   let info = try? WatchProgress.episodeInfo(uuid: uuid),
                   !info.showTitle.isEmpty {
                    title = info.showTitle
                    showTitle = info.showTitle
                    episodeTitle = info.episodeTitle.isEmpty ? nil : info.episodeTitle
                    seasonNumber = info.season > 0 ? info.season : nil
                    episodeNumber = info.episode > 0 ? info.episode : nil
                }
            }

            let gate = await MainActor.run { (
                AdultPinGate.shared.pinPromptActive,
                AdultPinGate.shared.pendingChannel ?? 0,
                AdultPinGate.shared.isUnlocked()
            ) }
            return PlayerStatus(
                status: playStatus,
                network_name: station.networkName,
                channel_number: station.channelNumber,
                timestamp: timestamp,
                title: title,
                content_type: contentType,
                adult_pin_prompt_active: gate.0,
                adult_pin_pending_channel: gate.1,
                adult_unlocked: gate.2,
                show_title: showTitle,
                episode_title: episodeTitle,
                season_number: seasonNumber,
                episode_number: episodeNumber
            )
        }

        // GET /player/channels/{channel} — tune to a channel via the
        // PlaybackController, which handles both kicking off the right
        // schedule item AND keeping the channel playing as items end.
        // Special-cases "up" / "down" / "guide" because Remote uses
        // GET /player/channels/up etc. for relative tune. Otherwise
        // we parse :channel as an integer.
        app.get("player", "channels", ":channel") { req async throws -> TuneResponse in
            guard let raw = req.parameters.get("channel") else {
                throw Abort(.badRequest, reason: "missing channel")
            }
            switch raw.lowercased() {
            case "up":
                guard let s = try await PlaybackController.shared.tuneNext() else {
                    throw Abort(.notFound, reason: "no stations in catalog")
                }
                return TuneResponse(command: .init(command: "up", channel: s.channelNumber))
            case "down":
                guard let s = try await PlaybackController.shared.tunePrevious() else {
                    throw Abort(.notFound, reason: "no stations in catalog")
                }
                return TuneResponse(command: .init(command: "down", channel: s.channelNumber))
            default:
                guard let channel = Int(raw) else {
                    throw Abort(.badRequest, reason: "channel must be an integer or up/down")
                }
                // Idempotent same-channel short-circuit. Pressing a TV-remote
                // color button (or any other shortcut that maps to a fixed
                // channel) while already on that channel would otherwise tear
                // down + re-initialize the WKWebView / mpv pipeline and flash
                // black. Same fix as the dedicated /channels/ppv route, lifted
                // up to the integer route so all fixed-channel jumps benefit
                // (guide/PPV/games color-button remaps, etc.).
                // 2026-05-03: hitting Home while on guide flashes black.
                let already = await MainActor.run { PlayerState.shared.effectiveChannel() }
                if already == channel {
                    return TuneResponse(command: .init(command: "direct", channel: channel))
                }
                let station = try await PlaybackController.shared.tuneAndPlay(channel: channel)
                guard station != nil else {
                    throw Abort(.notFound, reason: "no station on channel \(channel)")
                }
                return TuneResponse(command: .init(command: "direct", channel: channel))
            }
        }

        // POST /player/channels/guide — tune to the guide channel.
        // Convention: guide is the station with network_type="guide";
        // typically channel 2 in Krevon setups.
        app.post("player", "channels", "guide") { _ async throws -> TuneResponse in
            let stations = try StationsCatalog.all()
            guard let guideStation = stations.first(where: { $0.networkType == .guide }) else {
                throw Abort(.notFound, reason: "no guide-type station in catalog")
            }
            // Same idempotency guard as PPV — pressing the home/guide
            // button while already on guide would otherwise tear down +
            // rebuild the WKWebView. 2026-05-03.
            let already = await MainActor.run { PlayerState.shared.effectiveChannel() }
            if already == guideStation.channelNumber {
                return TuneResponse(command: .init(command: "guide", channel: guideStation.channelNumber))
            }
            _ = try await PlaybackController.shared.tuneAndPlay(channel: guideStation.channelNumber)
            return TuneResponse(command: .init(command: "guide", channel: guideStation.channelNumber))
        }

        // POST /player/channels/ppv — tune to the hardwired PPV channel
        // (PPV_CHANNEL == 3, mirrors master's ppv_bootstrap). The
        // endpoint stays so remotes that call it keep their stable
        // target.
        app.post("player", "channels", "ppv") { _ async throws -> TuneResponse in
            let channel = PPV_CHANNEL
            // Idempotent on the same-channel case — pressing the PPV
            // remote button while already on PPV would otherwise tear
            // down + re-initialize the WKWebView, briefly going black.
            // Caught by code-review pass 2026-05-03 (the flash was
            // reported on a Mac mini).
            let already = await MainActor.run { PlayerState.shared.effectiveChannel() }
            if already == channel {
                return TuneResponse(command: .init(command: "ppv", channel: channel))
            }
            guard try await PlaybackController.shared.tuneAndPlay(channel: channel) != nil else {
                throw Abort(.notFound, reason: "no station on PPV channel \(channel)")
            }
            return TuneResponse(command: .init(command: "ppv", channel: channel))
        }

        // POST /player/channels/digit/{N} — append a single digit to
        // the channel-entry buffer; a remote fires this for every
        // number press. The buffer auto-flushes after 1.5s of silence
        // (or earlier on commit).
        app.post("player", "channels", "digit", ":digit") { req async throws -> ChannelDigitResponse in
            guard let raw = req.parameters.get("digit"), let n = Int(raw), (0...9).contains(n) else {
                throw Abort(.badRequest, reason: "digit must be 0-9")
            }
            let state = await ChannelInputBuffer.shared.appendDigit(n)
            return ChannelDigitResponse(buffer: state)
        }

        // POST /player/channels/commit — flush the channel-entry
        // buffer immediately and tune. Wired to the U2's E button.
        // Returns 404 if the buffer is empty / non-numeric, or if
        // the assembled channel doesn't exist; that way clients
        // don't show "tuned!" feedback when nothing actually moved.
        app.post("player", "channels", "commit") { _ async throws -> TuneResponse in
            guard let channel = await ChannelInputBuffer.shared.commit() else {
                throw Abort(.notFound, reason: "buffer empty / invalid / channel not found")
            }
            return TuneResponse(command: .init(command: "commit", channel: channel))
        }

        // POST /player/channels/prev_channel — toggle to the
        // previously-tuned channel (TV-remote "Last" behavior).
        // History is owned by PlaybackController, so this works
        // regardless of which route originally tuned the user
        // (digit-commit, /channels/{N}, channel up/down, guide,
        // ppv, etc.) — single source of truth.
        app.post("player", "channels", "prev_channel") { _ async throws -> TuneResponse in
            guard let channel = try await PlaybackController.shared.recallPreviousTune() else {
                throw Abort(.notFound, reason: "no previous channel")
            }
            return TuneResponse(command: .init(command: "prev_channel", channel: channel))
        }

        // GET /player/volume/{up|down|mute} — volume controls. Remote
        // expects {"volume": "50%"} on adjust or {"volume": "MUTE"}
        // when muted.
        //
        // Adjusts SYSTEM output volume (via AppleScript), not mpv
        // volume. This is critical because mpv is stopped on guide /
        // web channels — those play audio through WKWebView, not mpv,
        // so an mpv-only volume control silently no-ops there. Same
        // pattern Linux uses (pactl/wpctl). The system slider affects
        // mpv + WKWebView + everything equally.
        app.get("player", "volume", ":action") { req async throws -> VolumeResponse in
            guard let action = req.parameters.get("action") else {
                throw Abort(.badRequest, reason: "missing action")
            }
            switch action.lowercased() {
            case "up":
                // Auto-unmute on volume keys: matches TV remote
                // convention. Without this, pressing mute then
                // volume-up moved the slider but left the sink
                // silent, forcing a second mute press to un-mute.
                SystemVolume.setMute(false)
                let vol = SystemVolume.adjust(by: 5)
                await PlayerState.shared.showVolumeOverlay(level: vol, muted: false)
                return VolumeResponse(volume: "\(vol)%")
            case "down":
                SystemVolume.setMute(false)
                let vol = SystemVolume.adjust(by: -5)
                await PlayerState.shared.showVolumeOverlay(level: vol, muted: false)
                return VolumeResponse(volume: "\(vol)%")
            case "mute":
                let muted = SystemVolume.toggleMute()
                let vol = SystemVolume.current()
                await PlayerState.shared.showVolumeOverlay(level: vol, muted: muted)
                return VolumeResponse(volume: muted ? "MUTE" : "\(vol)%")
            default:
                return VolumeResponse(volume: "\(SystemVolume.current())%")
            }
        }

        // ----- Adult-PIN gate control (web remote / iOS remote) -----
        //
        // The TV-side overlay (PinOverlayView in SwiftUI) captures the
        // physical TV remote's number keys directly. These endpoints
        // expose the same logic over HTTP so the web remote (and
        // future iOS remote) can drive the gate when the user types
        // the PIN on their phone instead of the TV remote.
        //
        // Flow on the web remote side:
        //   1. /player/status reports adult_pin_prompt_active=true
        //      after the user tunes to a gated channel.
        //   2. Remote shows its own PIN entry UI.
        //   3. Remote POSTs /player/adult/pin {pin} — player calls
        //      AdultPinGate.submitPin → master /system/adult/unlock.
        //   4. On success the held tune resumes automatically.

        app.post("player", "adult", "pin") { req async throws -> [String: Bool] in
            struct Body: Content { let pin: String }
            let body = try req.content.decode(Body.self)
            let ok = await AdultPinGate.shared.submitPin(body.pin)
            if ok {
                await MainActor.run { AdultPinGate.shared.resumePendingTune() }
            }
            return ["ok": ok]
        }

        app.post("player", "adult", "lock") { _ async -> [String: Bool] in
            await MainActor.run { AdultPinGate.shared.lockNow() }
            return ["ok": true]
        }

        app.post("player", "adult", "cancel") { _ async -> [String: Bool] in
            await MainActor.run { AdultPinGate.shared.cancelPrompt() }
            return ["ok": true]
        }

        // POST /player/playback/toggle — pause/play. Returns the new
        // paused state for Remote's button toggle.
        //
        // PPV-only: scheduled TV channels don't have meaningful
        // pause semantics (the schedule keeps advancing real-time;
        // unpausing puts the user somewhere they didn't expect).
        // Returning ok=false on non-PPV keeps the U2 play/pause +
        // web remote inert during regular TV so they don't fight
        // the schedule.
        app.post("player", "playback", "toggle") { _ async -> PlaybackStateResponse in
            // Music channel: real pause semantics (no schedule under
            // it) — let the remote's Play/Pause work, like Linux.
            if await PlaybackController.shared.isMusicChannel() {
                let paused = await MainActor.run { VideoPlayer.shared.togglePause() }
                return PlaybackStateResponse(ok: true, paused: paused)
            }
            let isPPV = await PlaybackController.shared.isPlayingPPV()
            let isTVShow = await PlaybackController.shared.isPlayingTVShow()
            guard isPPV || isTVShow else {
                return PlaybackStateResponse(ok: false, paused: false)
            }
            return await MainActor.run {
                let paused = VideoPlayer.shared.togglePause()
                PlayerState.shared.showTransportOverlay()
                return PlaybackStateResponse(ok: true, paused: paused)
            }
        }

        // POST /player/playback/seek/{seconds} — relative seek. Positive
        // seconds = forward, negative = back.
        app.post("player", "playback", "seek", ":seconds") { req async throws -> [String: Int] in
            guard let secStr = req.parameters.get("seconds"),
                  let seconds = Int(secStr) else {
                throw Abort(.badRequest, reason: "seconds must be an integer")
            }
            // Music channel: FF/RW = skip track (not scrub). Sign of
            // `seconds` picks next/prev (mirrors Linux).
            if await PlaybackController.shared.isMusicChannel() {
                await MainActor.run {
                    if seconds >= 0 { VideoPlayer.shared.musicNext() }
                    else { VideoPlayer.shared.musicPrev() }
                }
                return ["ok": 1]
            }
            let isPPV = await PlaybackController.shared.isPlayingPPV()
            let isTVShow = await PlaybackController.shared.isPlayingTVShow()
            // PPV / TV-show only: scheduled TV channels can't seek
            // without desyncing from the schedule. Reject during
            // regular TV so the U2's FF/RW + web remote's prev/next
            // stay inert outside seekable content.
            guard isPPV || isTVShow else {
                return ["ok": 0]
            }
            let result: (actual: Int, hint: Int) = await MainActor.run {
                // Rapid same-direction press is upgraded to a 30s
                // jump (vs the base 15s). Combine the base step +
                // any double-tap boost into one mpv seek so the
                // user sees one motion, not two.
                let dt = PlayerState.shared.recordSeekAndCheckDoubleTap(baseSeconds: seconds)
                let actual = seconds + dt.extraSeconds
                // (diag log removed 2026-05-03 — was writing to /tmp on
                // every seek key, leaking state to a world-readable path
                // and adding disk I/O to the transport hot path.)
                VideoPlayer.shared.seekRelative(actual)
                PlayerState.shared.showTransportOverlay()
                PlayerState.shared.flashSeekHint(seconds: dt.displayHint)
                return (actual, dt.displayHint)
            }
            return ["ok": 1, "actual": result.actual, "hint": result.hint]
        }

        // ---- On-demand music channel (parity with the Linux player) ----
        // Browse over the synced library DB; playback drives libmpv.
        // The shared static/music page calls these same-origin.
        func musicJSON(_ obj: Any, _ status: HTTPResponseStatus = .ok) -> Response {
            var headers = HTTPHeaders()
            headers.add(name: .contentType, value: "application/json")
            let data = (try? JSONSerialization.data(withJSONObject: obj)) ?? Data("{}".utf8)
            return Response(status: status, headers: headers, body: .init(data: data))
        }

        app.get("library", "music", "artists") { req -> Response in
            let off = (try? req.query.get(Int.self, at: "offset")) ?? 0
            let lim = (try? req.query.get(Int.self, at: "limit")) ?? 25
            let q = try? req.query.get(String.self, at: "search")
            do { return musicJSON(try MusicLibrary.artists(offset: off, limit: lim, search: q)) }
            catch { return musicJSON(["detail": "\(error)"], .internalServerError) }
        }
        app.get("library", "music", "albums") { req -> Response in
            let off = (try? req.query.get(Int.self, at: "offset")) ?? 0
            let lim = (try? req.query.get(Int.self, at: "limit")) ?? 25
            let q = try? req.query.get(String.self, at: "search")
            do { return musicJSON(try MusicLibrary.albums(offset: off, limit: lim, search: q)) }
            catch { return musicJSON(["detail": "\(error)"], .internalServerError) }
        }
        app.get("library", "music", "search") { req -> Response in
            let q = (try? req.query.get(String.self, at: "q")) ?? ""
            let lim = (try? req.query.get(Int.self, at: "limit")) ?? 30
            do { return musicJSON(try MusicLibrary.search(q, limit: lim)) }
            catch { return musicJSON(["detail": "\(error)"], .internalServerError) }
        }
        app.get("library", "music", "artists", ":name") { req -> Response in
            let name = req.parameters.get("name")?.removingPercentEncoding ?? ""
            do {
                guard let d = try MusicLibrary.artistDetail(name) else {
                    return musicJSON(["detail": "no artist \(name)"], .notFound)
                }
                return musicJSON(d)
            } catch { return musicJSON(["detail": "\(error)"], .internalServerError) }
        }

        // Playlists are master-global (one source of truth). The
        // page is player-origin, so forward every playlist call to
        // master, preserving method + body (PortalProxy's catch-all
        // is GET-only and drops the body). Mirrors the Linux player's
        // _pl_master proxy. GETs would also ride the GET catch-all,
        // but registering them explicitly keeps all 7 consistent and
        // independent of catch-all ordering.
        func forwardPlaylist(_ req: Request, _ method: String) async -> Response {
            guard let base = SettingsStore.shared.current.masterURL,
                  !base.isEmpty,
                  let url = URL(string: base + req.url.string) else {
                return musicJSON(["detail": "master_url not configured"], .serviceUnavailable)
            }
            var ur = URLRequest(url: url)
            ur.httpMethod = method
            ur.timeoutInterval = 10
            ur.cachePolicy = .reloadIgnoringLocalCacheData
            ur.setValue("application/json", forHTTPHeaderField: "Content-Type")
            if var buf = req.body.data,
               let bytes = buf.readBytes(length: buf.readableBytes) {
                ur.httpBody = Data(bytes)
            }
            do {
                // Relayed for whoever asked (2026-11-28): pairing token
                // only where a relay may carry it.
                let (data, resp) = try await URLSession.shared.masterData(
                    relaying: ur, callerIsThisMac: false)
                let code = (resp as? HTTPURLResponse)?.statusCode ?? 502
                var h = HTTPHeaders()
                h.add(name: .contentType, value: "application/json")
                return Response(status: HTTPResponseStatus(statusCode: code),
                                headers: h, body: .init(data: data))
            } catch {
                return musicJSON(["detail": "master unreachable: \(error)"], .badGateway)
            }
        }
        app.get("library", "music", "playlists") { r async in await forwardPlaylist(r, "GET") }
        app.post("library", "music", "playlists") { r async in await forwardPlaylist(r, "POST") }
        app.get("library", "music", "playlists", ":pid") { r async in await forwardPlaylist(r, "GET") }
        app.put("library", "music", "playlists", ":pid") { r async in await forwardPlaylist(r, "PUT") }
        app.delete("library", "music", "playlists", ":pid") { r async in await forwardPlaylist(r, "DELETE") }
        app.post("library", "music", "playlists", ":pid", "tracks") { r async in await forwardPlaylist(r, "POST") }
        app.delete("library", "music", "playlists", ":pid", "tracks", ":position") { r async in await forwardPlaylist(r, "DELETE") }
        // Recently played is master-global too. POST (record on Play)
        // needs an explicit body-preserving proxy — the catch-all is
        // GET-only, same reason playlists got explicit routes above.
        app.get("library", "music", "recent") { r async in await forwardPlaylist(r, "GET") }
        app.post("library", "music", "recent") { r async in await forwardPlaylist(r, "POST") }

        struct MusicTrackBody: Content { let path: String }
        struct MusicPlayBody: Content {
            let tracks: [MusicTrackBody]
            let start_index: Int?
        }
        struct MusicShuffleBody: Content { let on: Bool }
        struct MusicRepeatBody: Content { let mode: String }
        app.post("player", "music", "play") { req async throws -> Response in
            let body = try req.content.decode(MusicPlayBody.self)
            // Only tracks of the library (release review 2026-12-04): a
            // path with "..", the player's own runtime/ folder, or
            // anything without a music entry in the synced library is
            // refused — the body comes from whoever can reach the TV.
            func pathIsPlain(_ raw: String) -> Bool {
                if raw.isEmpty || raw.contains("\0") || raw.contains("\\") { return false }
                var p = raw
                if p.hasPrefix("/app/") { p = String(p.dropFirst(5)) }
                else if p.hasPrefix("/") { p = String(p.dropFirst()) }
                if p.hasPrefix("runtime/") || p == "runtime" { return false }
                return !p.split(separator: "/", omittingEmptySubsequences: false)
                    .contains { $0 == ".." || $0 == "." || $0.isEmpty }
            }
            let plain = body.tracks.map(\.path).filter(pathIsPlain)
            let category = MusicLibrary.categories(forRealpaths: plain)
            // Adult tracks play only inside an adult-PIN unlock window,
            // as adult channels do.
            if plain.contains(where: { category[$0] == "adult" }),
               !(await MainActor.run { AdultPinGate.shared.isUnlocked() }) {
                return musicJSON(["ok": false, "detail": "adult content is locked — enter the adult PIN first"],
                                 .forbidden)
            }
            // (original position, path) of every track that may play.
            let allowed: [(Int, String)] = body.tracks.enumerated().compactMap { i, t in
                guard pathIsPlain(t.path),
                      category[t.path] == "music" || category[t.path] == "adult" else { return nil }
                return (i, t.path)
            }
            if allowed.count < body.tracks.count {
                NSLog("%@", "[Music] play: refused \(body.tracks.count - allowed.count) of \(body.tracks.count) track(s) — not in the music library")
            }
            // Strip the "/app/" (or leading "/") prefix off the raw DB
            // realpath so master's /media/stream can resolve it; drop
            // tracks that don't resolve. (`let`, not a var captured
            // across the MainActor hop below.)
            let resolved: [(Int, String)] = allowed.compactMap { i, raw in
                var p = raw
                if p.hasPrefix("/app/") { p = String(p.dropFirst(5)) }
                else if p.hasPrefix("/") { p = String(p.dropFirst()) }
                guard let u = (try? Storage.resolveContentPath(p))?.absoluteString else { return nil }
                return (i, u)
            }
            let urls = resolved.map(\.1)
            guard !urls.isEmpty else {
                return musicJSON(["ok": false, "detail": "no resolvable tracks"], .badRequest)
            }
            // The track asked for, or the next one that is left.
            let wanted = body.start_index ?? 0
            let start = resolved.firstIndex { $0.0 >= wanted } ?? (urls.count - 1)
            await MainActor.run {
                VideoPlayer.shared.playMusicQueue(urls: urls, startIndex: start)
            }
            return musicJSON(["ok": true, "count": urls.count, "start_index": start])
        }
        app.post("player", "music", "pause") { _ async -> Response in
            let paused = await MainActor.run { VideoPlayer.shared.togglePause() }
            return musicJSON(["ok": true, "paused": paused])
        }
        app.post("player", "music", "next") { _ async -> Response in
            await MainActor.run { VideoPlayer.shared.musicNext() }
            return musicJSON(["ok": true])
        }
        app.post("player", "music", "prev") { _ async -> Response in
            await MainActor.run { VideoPlayer.shared.musicPrev() }
            return musicJSON(["ok": true])
        }
        app.post("player", "music", "seek", ":position") { req async -> Response in
            let pos = Int(req.parameters.get("position") ?? "0") ?? 0
            await MainActor.run { VideoPlayer.shared.seekAbsolute(max(0, pos)) }
            return musicJSON(["ok": true, "position": max(0, pos)])
        }
        app.post("player", "music", "shuffle") { req async -> Response in
            let on = (try? req.content.decode(MusicShuffleBody.self).on) ?? false
            await MainActor.run { VideoPlayer.shared.musicShuffle(on: on) }
            return musicJSON(["ok": true, "shuffle": on])
        }
        app.post("player", "music", "repeat") { req async -> Response in
            let mode = (try? req.content.decode(MusicRepeatBody.self).mode) ?? "off"
            let m = ["off", "all", "one"].contains(mode) ? mode : "off"
            await MainActor.run { VideoPlayer.shared.musicRepeat(mode: m) }
            return musicJSON(["ok": true, "repeat": m])
        }
        app.get("player", "music", "status") { _ async -> Response in
            let st = await MainActor.run { VideoPlayer.shared.musicStatus() }
            return musicJSON(st)
        }

        // POST /player/commands/stop — stop playback. Doesn't change
        // tuned channel; just halts current item. Useful for "I want
        // silence right now" without retuning.
        //
        // PPV exception: if a PPV movie is playing, stop drops the user
        // back to the PPV browse lobby (same flow as /player/ppv/back).
        // Otherwise the WebView underlay stays hidden and the user is
        // left with no UI to recover from — just a black/frozen screen
        // until they tune to another channel manually.
        app.post("player", "commands", "stop") { _ async throws -> [String: Bool] in
            if await PlaybackController.shared.isPlayingPPV() {
                let channel = PPV_CHANNEL
                NSLog("%@", "[PPV] commands/stop → tune-to-PPV channel \(channel)")
                await PlaybackController.shared.finalizePPVIfActive()
                await MainActor.run { VideoPlayer.shared.stop() }
                _ = try await PlaybackController.shared.tuneAndPlay(channel: channel)
                return ["ok": true]
            }
            // TV Shows native playback: stop returns to the originating
            // web channel (records the resume spot first). Read the
            // return channel BEFORE finalize clears it.
            if await PlaybackController.shared.isPlayingTVShow() {
                let returnCh = await PlaybackController.shared.activeTVShowReturnChannel()
                let curCh = await MainActor.run { PlayerState.shared.currentChannel }
                let channel = returnCh ?? curCh ?? 0
                NSLog("%@", "[TV] commands/stop → tune-to-channel \(channel)")
                let uuid = await PlaybackController.shared.activeTVShowEntryUUID()
                await PlaybackController.shared.finalizeTVShowIfActive()
                await MainActor.run { VideoPlayer.shared.stop() }
                await PlaybackController.shared.returnToShowPage(channel: channel, episodeUUID: uuid)
                return ["ok": true]
            }
            await MainActor.run { VideoPlayer.shared.stop() }
            return ["ok": true]
        }

        // POST /player/commands/reload — re-tune the current channel.
        // Picks up any sync changes that landed since the original tune.
        app.post("player", "commands", "reload") { _ async throws -> TuneResponse in
            guard let channel = PlayerState.shared.currentChannel else {
                throw Abort(.badRequest, reason: "no channel currently tuned")
            }
            _ = try await PlaybackController.shared.tuneAndPlay(channel: channel)
            return TuneResponse(command: .init(command: "reload", channel: channel))
        }

        // POST /player/emulator/reset — soft-reset the currently
        // tuned emulator channel. Wipes its save state on disk and
        // re-loads the ROM from scratch. No-op (returns ok=false) if
        // no emulator channel is tuned.
        app.post("player", "emulator", "reset") { _ async -> [String: Bool] in
            let didReset = await MainActor.run { () -> Bool in
                guard LibretroCore.shared.isGameLoaded else { return false }
                LibretroCore.shared.resetGame()
                return true
            }
            return ["ok": didReset]
        }

        // DELETE /player/emulator/savestate — wipe the save state for
        // the ROM that's currently loaded. Doesn't reset the running
        // game (next tune-out won't write either, since we just clear
        // the file in-place — but if the game keeps playing, tune-out
        // will overwrite). Use POST /player/emulator/reset for the
        // "discard progress + start fresh now" experience.
        app.delete("player", "emulator", "savestate") { _ async -> [String: Bool] in
            let didWipe = await MainActor.run { () -> Bool in
                guard let romPath = LibretroCore.shared.currentRomPathPublic else { return false }
                LibretroCore.wipeSaveStateFile(forRomAt: URL(fileURLWithPath: romPath))
                return true
            }
            return ["ok": didWipe]
        }

        // GET /player/emulator/savestates — list every save state on
        // disk for the bulk Settings browser. Each entry has the SHA1
        // key, file size, and mtime. Doesn't (and can't, without the
        // ROM bytes) tell you which game each one belongs to — the UI
        // pairs keys to ROMs by hashing the user's library.
        app.get("player", "emulator", "savestates") { _ -> [LibretroCore.SaveStateSummary] in
            return LibretroCore.listSaveStates()
        }

        // DELETE /player/emulator/savestate/{key} — delete a specific
        // save-state file by its SHA1 key. Used by the Settings browser.
        app.delete("player", "emulator", "savestate", ":key") { req -> [String: Bool] in
            guard let key = req.parameters.get("key"), !key.isEmpty else {
                throw Abort(.badRequest, reason: "missing key parameter")
            }
            // Allow hex SHA + an optional dotted suffix so the UI can
            // delete pre-existing orphans from before the
            // saveStatePath fallback-strip fix (e.g. <sha>.nes.state
            // — listing produced key "<sha>.nes" which the original
            // hex-only check rejected as a 400). Still reject path
            // separators / parent-dir traversal — the file we open is
            // always saveStateDir/<key>.state regardless.
            let allowed = CharacterSet(charactersIn:
                "0123456789abcdefABCDEF.")
            let badSep = key.contains("/")
                || key.contains("\\")
                || key.contains("..")
            guard !badSep,
                  key.unicodeScalars.allSatisfy({ allowed.contains($0) })
            else {
                throw Abort(.badRequest,
                            reason: "invalid key (hex / hex.ext only)")
            }
            let ok = LibretroCore.wipeSaveStateFile(byKey: key)
            return ["ok": ok]
        }

        // DELETE /player/emulator/rental-artifacts?library_path=…
        // Comprehensive cleanup on rental check-in: wipes the save
        // state file, fetched ROM cache (HTTP mode), AND extracted
        // ROM cache (ZIP'd ROMs). Master fans this out to every
        // fleet player when a rental is returned. Idempotent — same
        // call twice produces no error.
        // Krevon Master-Direct Streaming, Phase 4 cleanup (2026-04-26).
        app.delete("player", "emulator", "rental-artifacts") { req -> LibretroCore.CleanupSummary in
            guard let libraryPath = try? req.query.get(String.self, at: "library_path"),
                  !libraryPath.isEmpty else {
                throw Abort(.badRequest, reason: "missing library_path query parameter")
            }
            if libraryPath.contains("..") || libraryPath.hasPrefix("/") {
                throw Abort(.badRequest, reason: "library_path must be a relative library-form path")
            }
            return LibretroCore.cleanupRentalArtifacts(libraryPath: libraryPath)
        }

        // GET /player/emulator/controllers — list HID gamepads currently
        // attached to LibretroInput (with VID/PID/LocationID + the
        // currently-effective button map). Powers the calibration
        // wizard's "which controller do you want to remap" picker.
        app.get("player", "emulator", "controllers") { _ -> [LibretroInput.ConnectedController] in
            return LibretroInput.shared.listControllers()
        }

        // POST /player/emulator/controllers/{port}/calibrate — start
        // or stop calibration mode for a port. While active, button
        // presses on that port DON'T propagate to the game (so the
        // user's "press A" press doesn't make Mario jump).
        struct CalibrateBody: Content { let active: Bool }
        app.post("player", "emulator", "controllers", ":port", "calibrate") { req -> [String: Bool] in
            guard let port = req.parameters.get("port", as: Int.self), port == 1 || port == 2 else {
                throw Abort(.badRequest, reason: "port must be 1 or 2")
            }
            let body = try req.content.decode(CalibrateBody.self)
            LibretroInput.shared.setCalibration(port: port, active: body.active)
            return ["ok": true]
        }

        // GET /player/emulator/controllers/{port}/last-press — wizard
        // polls this 4× per second during a "press the X button" step.
        // Returns nulls if no press captured yet. Otherwise:
        //   - `usage`:     HID button-page (0x09) usage if a button press
        //                  fired (face / shoulder / d-pad-as-buttons).
        //   - `direction`: One of "UP" / "DOWN" / "LEFT" / "RIGHT" if a
        //                  HAT switch or stick X/Y axis fired past the
        //                  50% threshold. Wizard uses this to advance
        //                  d-pad steps even on controllers whose d-pad
        //                  never sends button events.
        //   - `ageMs`:     Wall-clock ms since the most recent capture.
        // Either or both can be non-nil. Caller should also POST
        // /consume to clear after accepting.
        struct LastPressResponse: Content {
            let usage: Int?
            let direction: String?
            let ageMs: Int?
        }
        app.get("player", "emulator", "controllers", ":port", "last-press") { req -> LastPressResponse in
            guard let port = req.parameters.get("port", as: Int.self), port == 1 || port == 2 else {
                throw Abort(.badRequest, reason: "port must be 1 or 2")
            }
            if let cap = LibretroInput.shared.lastCapture(port: port) {
                return LastPressResponse(usage: cap.usage, direction: cap.direction, ageMs: Int(cap.ageSeconds * 1000))
            }
            return LastPressResponse(usage: nil, direction: nil, ageMs: nil)
        }

        app.post("player", "emulator", "controllers", ":port", "consume") { req -> [String: Bool] in
            guard let port = req.parameters.get("port", as: Int.self), port == 1 || port == 2 else {
                throw Abort(.badRequest, reason: "port must be 1 or 2")
            }
            LibretroInput.shared.consumeCapture(port: port)
            return ["ok": true]
        }

        // PUT /player/emulator/controllers/{port}/mapping — wizard
        // submits the full mapping (button name → HID usage) for the
        // device at this port. Persists to controllers.json and takes
        // effect immediately (no relaunch).
        //
        // `dpadButtons` is OPTIONAL — only set for the rare controllers
        // that report d-pad as 4 discrete HID buttons (instead of a HAT
        // switch or stick X/Y, which are handled universally without
        // per-device mapping). Body shape:
        //   { "mapping": { "A": 1, "B": 2, ... },
        //     "dpadButtons": { "UP": 12, "DOWN": 13, ... } }   // optional
        struct SaveMappingBody: Content {
            let mapping: [String: Int]
            let dpadButtons: [String: Int]?
        }
        app.put("player", "emulator", "controllers", ":port", "mapping") { req -> [String: Bool] in
            guard let port = req.parameters.get("port", as: Int.self), port == 1 || port == 2 else {
                throw Abort(.badRequest, reason: "port must be 1 or 2")
            }
            let body = try req.content.decode(SaveMappingBody.self)
            let ok = LibretroInput.shared.saveMapping(port: port, mapping: body.mapping, dpadButtons: body.dpadButtons)
            return ["ok": ok]
        }

        // DELETE /player/emulator/controllers/{port}/mapping — wipe
        // the saved profile for the device at this port. Reverts to
        // defaults.
        app.delete("player", "emulator", "controllers", ":port", "mapping") { req -> [String: Bool] in
            guard let port = req.parameters.get("port", as: Int.self), port == 1 || port == 2 else {
                throw Abort(.badRequest, reason: "port must be 1 or 2")
            }
            let ok = LibretroInput.shared.deleteMapping(port: port)
            return ["ok": ok]
        }

        // POST /player/emulator/controllers/{port}/preferred-port —
        // persist a port preference for the controller currently at
        // {port}. Body: {desiredPort: 1|2}. Used by the controllers
        // admin UI when the auto-sticky assignment landed wrong (e.g.
        // user wants the OTHER physical pad as player 1). Effective
        // on next replug or app relaunch — doesn't immediately swap
        // attached devices around (would risk dropping inputs
        // mid-session).
        struct PreferredPortBody: Content { let desiredPort: Int }
        app.post("player", "emulator", "controllers", ":port", "preferred-port") { req -> [String: Bool] in
            guard let port = req.parameters.get("port", as: Int.self), port == 1 || port == 2 else {
                throw Abort(.badRequest, reason: "port must be 1 or 2")
            }
            let body = try req.content.decode(PreferredPortBody.self)
            guard body.desiredPort == 1 || body.desiredPort == 2 else {
                throw Abort(.badRequest, reason: "desiredPort must be 1 or 2")
            }
            let ok = LibretroInput.shared.setPreferredPort(
                currentPort: port, desiredPort: body.desiredPort
            )
            return ["ok": ok]
        }

        // GET /emulator — self-contained HTML admin page for the libretro
        // emulator subsystem on this player. Provides:
        //   - "Reset Game" button (calls /player/emulator/reset)
        //   - Save-state browser (list + delete entries)
        //   - Controller calibration wizard (per-port remap with persist)
        // Served from the player's own Vapor server (no master proxy)
        // so it works even when master is down. Intentionally minimal
        // UI — text-only, no framework dependencies.
        app.get("emulator") { req -> Response in
            let html = calibrateWizardHTML
            let resp = Response(status: .ok, body: .init(string: html))
            resp.headers.replaceOrAdd(name: .contentType, value: "text/html; charset=utf-8")
            return resp
        }
        // Backwards-compat alias for the original /calibrate URL.
        app.get("calibrate") { req -> Response in req.redirect(to: "/emulator", redirectType: .permanent) }

        // GET /player/subtitles/status — current CC state for UIs to
        // render the button correctly on page load. Read-only.
        app.get("player", "subtitles", "status") { _ async -> Response in
            let status = await MainActor.run { VideoPlayer.shared.subtitleStatus() }
            return subtitleResponse(status)
        }

        // GET|POST /player/subtitles/toggle — flip subtitles on/off
        // and return the new state. GET is supported because the
        // shared portal common.js uses krevonApi.get() for this
        // endpoint; the Linux player accepts both methods so we do
        // too for wire-format parity.
        app.get("player", "subtitles", "toggle") { _ async -> Response in
            let status = await MainActor.run { () -> VideoPlayer.SubtitleStatus in
                _ = VideoPlayer.shared.toggleSubtitles()
                let s = VideoPlayer.shared.subtitleStatus()
                PlayerState.shared.showSubtitlesToast(on: s.isOn, trackLabel: s.trackLabel)
                return s
            }
            return subtitleResponse(status)
        }
        app.post("player", "subtitles", "toggle") { _ async -> Response in
            let status = await MainActor.run { () -> VideoPlayer.SubtitleStatus in
                _ = VideoPlayer.shared.toggleSubtitles()
                let s = VideoPlayer.shared.subtitleStatus()
                PlayerState.shared.showSubtitlesToast(on: s.isOn, trackLabel: s.trackLabel)
                return s
            }
            return subtitleResponse(status)
        }

        // POST /player/info_banner — re-show the channel info banner
        // for the currently-tuned station: a remote's Info button.
        // Mirrors the Linux player's same-named endpoint. No body
        // needed —
        // we read the currently-tuned station off PlayerState and
        // call PlaybackController.fireInfoBanner which handles the
        // master-fetch + fallback logic.
        // The phone remote's arrows / OK / Back (remote.html, laid out
        // like the SofaBaton U2). Same route and key names as the Linux
        // player's; the key does what the U2's key does.
        app.post("player", "web_key", ":key") { req async throws -> Response in
            let name = req.parameters.get("key") ?? ""
            guard await RemoteKeyHandler.pressWebKey(name) else {
                throw Abort(.badRequest, reason: "key must be one of: " +
                            RemoteKeyHandler.webKeyNames.sorted().joined(separator: ", "))
            }
            return Response(
                status: .ok,
                headers: HTTPHeaders([("Content-Type", "application/json")]),
                body: .init(string: "{\"ok\":true,\"key\":\"\(name)\"}")
            )
        }

        app.post("player", "info_banner") { _ async -> Response in
            let station = await MainActor.run { PlayerState.shared.currentStation }
            guard let station else {
                return Response(
                    status: .ok,
                    headers: HTTPHeaders([("Content-Type", "application/json")]),
                    body: .init(string: "{\"ok\":false,\"reason\":\"no current station\"}")
                )
            }
            await PlaybackController.shared.fireInfoBanner(for: station)
            return Response(
                status: .ok,
                headers: HTTPHeaders([("Content-Type", "application/json")]),
                body: .init(string: "{\"ok\":true}")
            )
        }

        // POST /player/settings/toggle — show or hide the on-TV
        // Settings overlay (M1 of the on-TV settings rollout).
        // A remote's Menu button.
        // The overlay renders as a right-side glass card slide-in;
        // the show keeps playing dimmed behind it. Pressing Menu
        // again toggles it back off.
        app.post("player", "settings", "toggle") { _ async -> Response in
            let nowVisible = await MainActor.run { () -> Bool in
                PlayerState.shared.toggleSettingsOverlay()
                return PlayerState.shared.settingsOverlayVisible
            }
            return Response(
                status: .ok,
                headers: HTTPHeaders([("Content-Type", "application/json")]),
                body: .init(string: "{\"ok\":true,\"visible\":\(nowVisible)}")
            )
        }
        // POST /player/settings/dismiss — explicit hide (idempotent).
        // Used by the overlay's own Back button + any flow that wants
        // to ensure the panel is closed without toggling it open.
        app.post("player", "settings", "dismiss") { _ async -> Response in
            await MainActor.run { PlayerState.shared.dismissSettingsOverlay() }
            return Response(
                status: .ok,
                headers: HTTPHeaders([("Content-Type", "application/json")]),
                body: .init(string: "{\"ok\":true}")
            )
        }

        // GET /player/status/queue_connected — used by Studio + Remote
        // as a "is the in-process command queue alive" probe. For us
        // (single-process Swift app) this is always true once the
        // server's up.
        app.get("player", "status", "queue_connected") { _ -> QueueConnectedResponse in
            QueueConnectedResponse(queue_connected: true)
        }

        // GET /debug/stations — full station list from the synced confs.
        // This is the source of truth for "what channels exist" — web
        // and guide channels don't appear in liquid_blocks.
        app.get("debug", "stations") { _ -> [Station] in
            try StationsCatalog.all()
        }

        // GET /debug/schedule/stations — only stations that have
        // liquid_blocks entries. Subset of /debug/stations. Useful for
        // sanity-checking that the DB sync brought down schedule data.
        app.get("debug", "schedule", "stations") { _ -> [String] in
            try ScheduleReader.knownStations()
        }

        // GET /debug/schedule/now/:station — what should be playing on
        // :station right now, including the file path, content type,
        // duration, and how many seconds into the file we should be.
        // Lets us validate the reader without any actual playback.
        app.get("debug", "schedule", "now", ":station") { req -> NowPlayingDebug in
            guard let station = req.parameters.get("station") else {
                throw Abort(.badRequest, reason: "missing :station")
            }
            guard let current = try ScheduleReader.currentItem(station: station) else {
                throw Abort(.notFound, reason: "no schedule block for '\(station)' at this moment")
            }
            return NowPlayingDebug(
                station: current.block.station,
                blockTitle: current.block.title,
                blockType: current.block.liquidType,
                blockStart: current.block.startTime,
                blockEnd: current.block.endTime,
                itemPath: current.item.path,
                itemContentType: current.item.content_type,
                itemMediaType: current.item.media_type,
                itemDuration: current.item.duration,
                resumeSeconds: current.resumeSeconds
            )
        }

        // PPV routes — most are reverse-proxied to master, only
        // play_file and /player/ppv/back are handled locally because
        // they need to drive THIS box's mpv. See PPVRoutes.swift.
        PPVRoutes.register(on: app)
        TVShowsRoutes.register(on: app)
        StudioRoutes.register(on: app)

        // First-run setup routes (/system/setup/save + /status). Mirrors
        // the Linux player's setup endpoints so the shared browser
        // wizard at /static/setup.html POSTs against either platform
        // with no client-side branching.
        SetupRoutes.register(on: app)
        // Generate the one-time setup PIN on server bind if we're
        // sitting at a fresh / un-claimed install. ensureSetupClaimToken
        // is @MainActor; SettingsStore mutations have to fly through
        // the main queue to avoid racing the SwiftUI setup wizard.
        Task { @MainActor in
            SetupRoutes.ensureSetupClaimToken()
        }

        // (Old per-player Live TV via ScreenCaptureKit + /stream/* +
        // /hls/** retired 2026-04-29 — replaced by the master-side
        // per-channel broadcaster at /livetv/channel/N/* which any
        // LAN device can watch directly. Players now redirect/proxy
        // /livetv/* to master via PortalProxy + the Python livetv
        // routes; no encoder runs on the player anymore.)

        // Origin allow-list on mutating HTTP methods. Player portal
        // is otherwise ungated (LAN trust), but a random tab in
        // another browser window shouldn't be able to POST a stop
        // / DELETE a savestate / PUT disabled-channels just because
        // it knows the player's IP. Browser-bound enforcement —
        // curl on the LAN can spoof Origin, which matches the
        // documented threat model (LAN-trusted devices).
        app.middleware.use(MutationOriginGuard())

        // Mac player portal is INTENTIONALLY UNGATED — it's
        // read-mostly (Channel Visibility is the only mutating page
        // and it's gated server-side via require_admin in player.py
        // on the disabled-channels PUT). Master's portal still
        // enforces login + capabilities; players are LAN-trusted
        // surfaces that show portal pages proxied from master.
        //
        // We KEEP the AuthLocal /auth/* endpoints registered so
        // master-served pages calling /auth/me / /auth/needs_setup
        // get sane responses (no-setup, anonymous me) instead of
        // 404s, but no middleware gates anything.
        AuthLocal.registerRoutes(on: app)

        // Web portal — proxy any unmatched GET to master so the player
        // exposes the same admin/control UI master does (catalog,
        // schedule, livetv, diagnostics, themes, favicon, etc.). Must
        // be registered LAST so specific player-local routes
        // (/player/status, /ppv/{ch}, /system/*, etc.) take priority
        // over the catch-all. Vapor route matching is specificity-first
        // anyway, but keeping registration order matching intent makes
        // the wiring easier to read.
        // POST/PUT/DELETE are NOT proxied — write actions belong on
        // master directly via Krevon Studio. The player serves a read-
        // mostly view of the same UI for casual use from any device on
        // the LAN.
        PortalProxy.register(on: app)
    }
}

// MARK: - /player/subtitles/* response shape

/// Build the JSON for /player/subtitles/{status,toggle}. Field names
/// match the Linux player's _subtitle_state() helper exactly so the
/// portal CC button + iOS Remote consume both implementations
/// identically:
///   { subtitles: "on"|"off",
///     track_id: <int> | null,
///     track_label: <string> | null,
///     available_tracks: <int> }
private func subtitleResponse(_ s: VideoPlayer.SubtitleStatus) -> Response {
    var dict: [String: Any] = [
        "subtitles": s.isOn ? "on" : "off",
        "available_tracks": s.availableTracks,
    ]
    dict["track_id"] = s.trackId ?? NSNull()
    dict["track_label"] = s.trackLabel ?? NSNull()
    let data = (try? JSONSerialization.data(withJSONObject: dict)) ?? Data("{}".utf8)
    var headers = HTTPHeaders()
    headers.add(name: "content-type", value: "application/json")
    return Response(status: .ok, headers: headers, body: .init(data: data))
}

/// Response shape for /debug/schedule/now/:station.
private struct NowPlayingDebug: Content {
    let station: String
    let blockTitle: String
    let blockType: String
    let blockStart: Date
    let blockEnd: Date
    let itemPath: String
    let itemContentType: String
    let itemMediaType: String
    let itemDuration: TimeInterval
    let resumeSeconds: TimeInterval
}

// MARK: - /player/info response

/// Mirrors the Python player's /player/info JSON exactly. snake_case
/// field names are intentional — they match the existing wire format
/// so Studio + Remote consume both implementations identically.
private struct PlayerInfo: Content {
    let temperature: String
    let memory: Memory
    let cpu: CPU
    let system: System

    struct Memory: Codable, Sendable {
        let total_gb: Double
        let available_gb: Double
        let used_gb: Double
        let used_percent: Double
    }

    struct CPU: Codable, Sendable {
        let cores: Int
        let load_1min: Double
        let load_5min: Double
        let load_15min: Double
        let load_percent: Double
    }

    struct System: Codable, Sendable {
        let platform: String
        let architecture: String
        let hostname: String
    }
}

/// /player/status response. snake_case field names + non-optional
/// strings/ints intentionally — matches the Python player's wire
/// shape exactly so existing client decoders don't need branching.
/// Values are placeholders until libmpv integration lands.
private struct PlayerStatus: Content {
    let status: String              // "playing" | "paused" | "stopped"
    let network_name: String        // empty when stopped
    let channel_number: Int         // 0 when stopped
    let timestamp: String           // ISO-8601
    let title: String               // empty when stopped
    let content_type: String        // empty when stopped; "web" / "video" / etc when playing
    /// Adult-PIN gate signals — used by remote clients (web remote,
    /// iOS remote) to switch into PIN-entry UI when the player is
    /// holding a tune behind the gate. Both fields are encoded
    /// always; older clients that don't decode them are unaffected.
    let adult_pin_prompt_active: Bool
    let adult_pin_pending_channel: Int
    let adult_unlocked: Bool
    /// The programme on now (left out when unknown): show and episode,
    /// or the movie as show_title. Same keys as the Linux player.
    var show_title: String? = nil
    var episode_title: String? = nil
    var season_number: Int? = nil
    var episode_number: Int? = nil
}

/// /player/status/queue_connected response. Single-bool shape.
private struct QueueConnectedResponse: Content {
    let queue_connected: Bool
}

/// /player/channels/{channel} response. Wrapping shape matches the
/// Python player so existing remote clients consume it identically.
private struct TuneResponse: Content {
    struct Command: Codable, Sendable {
        let command: String      // "direct" / "up" / "down" / "guide" / "reload"
        let channel: Int
    }
    let command: Command
}

/// /player/volume/* response. Shape from KrevonRemote's VolumeResponse:
/// `{"volume": "50%"}` or `{"volume": "MUTE"}`. Just a single field.
private struct VolumeResponse: Content {
    let volume: String
}

/// /player/channels/digit/{N} response. Echoes the buffer state
/// so a debug client can see what's queued.
private struct ChannelDigitResponse: Content {
    let buffer: String
}

/// /player/playback/toggle response. Shape from KrevonRemote's PlaybackState:
/// `{"ok": true, "paused": false}`.
private struct PlaybackStateResponse: Content {
    let ok: Bool
    let paused: Bool
}

// MARK: - Vapor conformances

// Vapor's Content protocol just needs Codable + a few hints; default
// suffices for our response shape.
extension SyncResult: Content {}
extension CategorySyncResult: Content {}
extension Station: Content {}

// MARK: - Response models

// SystemHealth struct removed — /system/health now builds its
// payload as [String: Any] inline so the response shape can match
// the Python player's exactly (nested dicts with snake_case keys
// the portal index.html consumes), without growing N nested Codable
// types per section.

// MARK: - Emulator admin page HTML

/// Self-contained HTML+JS for the player's libretro emulator admin
/// page (served by GET /emulator). Provides three sections in one
/// page: Reset Game, Save State browser, Controller calibration.
/// Talks exclusively to /player/emulator/* endpoints on the same
/// server. No external assets, no framework deps.
let calibrateWizardHTML = """
<!doctype html>
<html lang=en>
<head>
<meta charset=utf-8>
<title>Krevon Emulator Admin</title>
<meta name=viewport content="width=device-width,initial-scale=1">
<style>
  body{font-family:-apple-system,BlinkMacSystemFont,sans-serif;background:#0a0a0a;color:#eee;margin:0;padding:24px;line-height:1.4;max-width:840px}
  h1{margin:0 0 16px;font-weight:500;font-size:22px}
  h2{margin:32px 0 8px;font-weight:500;font-size:18px;color:#aaa}
  .card{background:#161616;border:1px solid #2a2a2a;border-radius:6px;padding:16px;margin:12px 0}
  button{background:#2563eb;color:#fff;border:none;border-radius:4px;padding:8px 16px;font-size:14px;cursor:pointer}
  button:hover{background:#1d4ed8}
  button.danger{background:#7f1d1d}
  button.danger:hover{background:#991b1b}
  button.ghost{background:#2a2a2a;color:#eee}
  button.ghost:hover{background:#3a3a3a}
  button:disabled{background:#444;cursor:not-allowed;color:#888}
  .badge{display:inline-block;background:#222;border-radius:3px;padding:2px 8px;font-size:12px;color:#aaa;margin-left:8px}
  .badge.custom{background:#065f46;color:#d1fae5}
  .prompt{font-size:32px;text-align:center;padding:32px 16px;background:#1e3a8a;border-radius:6px;margin:16px 0}
  .progress{font-size:14px;color:#888;text-align:center;margin-bottom:16px}
  table{width:100%;border-collapse:collapse;margin-top:8px;font-size:13px}
  td{padding:6px 8px;border-bottom:1px solid #222}
  td:first-child{color:#888;width:160px}
  td:last-child{color:#7dd3fc;font-family:ui-monospace,monospace}
  .savestates td{color:#eee}
  .savestates td.key{font-family:ui-monospace,monospace;color:#7dd3fc;font-size:12px}
  .savestates td.actions{text-align:right;width:120px}
  .skip-link{font-size:13px;color:#7dd3fc;cursor:pointer;text-decoration:underline;margin-left:16px}
  .empty{color:#666;font-style:italic;padding:8px 0}
  .toast{position:fixed;bottom:24px;left:50%;transform:translateX(-50%);background:#065f46;color:#d1fae5;padding:8px 16px;border-radius:4px;font-size:14px;display:none}
</style>
</head>
<body>
<h1>KrevonPlayer Emulator Admin</h1>
<div id=root></div>
<div id=toast class=toast></div>

<script>
const BUTTONS = ['A','B','X','Y','START','SELECT','L','R','L2','R2','L3','R3','UP','DOWN','LEFT','RIGHT'];
// Steps that match against the d-pad direction (HAT switch / stick
// axis OR a d-pad-as-buttons HID button). Wizard advances when the
// captured `direction` matches the expected key.
const DIRECTION_STEPS = new Set(['UP','DOWN','LEFT','RIGHT']);
// Steps that ALSO match against analog trigger axes (Rx/Ry on the
// SN30 Pro and Xbox controllers). Wizard advances either when the
// captured `direction` matches the trigger name OR when a HID button
// fires (legacy controllers with discrete L2/R2 buttons).
const TRIGGER_STEPS = new Set(['L2','R2']);
const PROMPTS = {
  A: 'Press the A button (jump in NES games)',
  B: 'Press the B button (run / pickup)',
  X: 'Press the X button (top face)',
  Y: 'Press the Y button (left face)',
  START: 'Press the START / Plus button',
  SELECT: 'Press the SELECT / Minus button',
  L: 'Press the L (left shoulder) button',
  R: 'Press the R (right shoulder) button',
  L2: 'Press the L2 (ZL / left trigger) — or click Skip',
  R2: 'Press the R2 (ZR / right trigger) — or click Skip',
  L3: 'Press the L3 (left stick click) — or click Skip',
  R3: 'Press the R3 (right stick click) — or click Skip',
  UP:    'Push the D-pad UP',
  DOWN:  'Push the D-pad DOWN',
  LEFT:  'Push the D-pad LEFT',
  RIGHT: 'Push the D-pad RIGHT',
};

const root = document.getElementById('root');
const toastEl = document.getElementById('toast');
let state = { phase: 'list', controllers: [], saves: [] };

// Inline RetroPad diagram. Highlights the slot the user is currently
// being asked to map. Stroke + fill colors swap for the active slot
// so it pops against the dark theme. SVG is intentionally generic
// (one diagram serves every physical controller) — labels match the
// libretro RetroPad reference layout (SNES-style: A on the right,
// B at the bottom, X at the top, Y on the left).
function retropadSVG(active) {
  const onColor = '#fbbf24';   // amber for the highlighted slot
  const offFill = '#1f2937';
  const offText = '#9ca3af';
  const onText  = '#0a0a0a';
  function btn(id, label) {
    const lit = (id === active);
    return {fill: lit ? onColor : offFill, text: lit ? onText : offText};
  }
  const a = btn('A','A'), b = btn('B','B'), x = btn('X','X'), y = btn('Y','Y');
  const start = btn('START','+'), select = btn('SELECT','-');
  const lb = btn('L','L'), rb = btn('R','R');
  const lt = btn('L2','L2'), rt = btn('R2','R2');
  const l3 = btn('L3','L3'), r3 = btn('R3','R3');
  const up = btn('UP','▲'), down = btn('DOWN','▼'), left = btn('LEFT','◀'), right = btn('RIGHT','▶');
  return `
    <div style="text-align:center;margin:16px 0">
    <svg viewBox="0 0 520 260" width="520" height="260" style="max-width:100%">
      <!-- body -->
      <rect x="20" y="60" width="480" height="180" rx="40" ry="40" fill="#0f172a" stroke="#334155" stroke-width="2"/>
      <!-- shoulders -->
      <rect x="60"  y="20" width="80" height="36" rx="14" ry="14" fill="${lb.fill}" stroke="#334155" stroke-width="1"/>
      <text x="100" y="44" text-anchor="middle" font-size="14" font-weight="600" fill="${lb.text}">L</text>
      <rect x="380" y="20" width="80" height="36" rx="14" ry="14" fill="${rb.fill}" stroke="#334155" stroke-width="1"/>
      <text x="420" y="44" text-anchor="middle" font-size="14" font-weight="600" fill="${rb.text}">R</text>
      <!-- triggers (above shoulders, drawn smaller) -->
      <rect x="80"  y="2"  width="40" height="14" rx="6" ry="6" fill="${lt.fill}" stroke="#334155" stroke-width="1"/>
      <text x="100" y="13" text-anchor="middle" font-size="10" font-weight="600" fill="${lt.text}">L2</text>
      <rect x="400" y="2"  width="40" height="14" rx="6" ry="6" fill="${rt.fill}" stroke="#334155" stroke-width="1"/>
      <text x="420" y="13" text-anchor="middle" font-size="10" font-weight="600" fill="${rt.text}">R2</text>
      <!-- d-pad -->
      <g transform="translate(110,150)">
        <rect x="-16" y="-50" width="32" height="32" rx="4" fill="${up.fill}"    stroke="#334155"/>
        <text  x="0"  y="-30" text-anchor="middle" font-size="18" fill="${up.text}">${'▲'}</text>
        <rect x="-16" y="18"  width="32" height="32" rx="4" fill="${down.fill}"  stroke="#334155"/>
        <text  x="0"  y="38"  text-anchor="middle" font-size="18" fill="${down.text}">${'▼'}</text>
        <rect x="-50" y="-16" width="32" height="32" rx="4" fill="${left.fill}"  stroke="#334155"/>
        <text  x="-34" y="6"  text-anchor="middle" font-size="18" fill="${left.text}">${'◀'}</text>
        <rect x="18"  y="-16" width="32" height="32" rx="4" fill="${right.fill}" stroke="#334155"/>
        <text  x="34"  y="6"  text-anchor="middle" font-size="18" fill="${right.text}">${'▶'}</text>
        <rect x="-16" y="-16" width="32" height="32" fill="#1f2937" stroke="#334155"/>
      </g>
      <!-- face buttons (SNES-style diamond: X top, Y left, A right, B bottom) -->
      <g transform="translate(410,150)">
        <circle cx="0"   cy="-28" r="20" fill="${x.fill}" stroke="#334155"/>
        <text  x="0"  y="-23" text-anchor="middle" font-size="18" font-weight="700" fill="${x.text}">X</text>
        <circle cx="-32" cy="0"  r="20" fill="${y.fill}" stroke="#334155"/>
        <text  x="-32" y="5" text-anchor="middle" font-size="18" font-weight="700" fill="${y.text}">Y</text>
        <circle cx="32"  cy="0"  r="20" fill="${a.fill}" stroke="#334155"/>
        <text  x="32"  y="5" text-anchor="middle" font-size="18" font-weight="700" fill="${a.text}">A</text>
        <circle cx="0"   cy="28" r="20" fill="${b.fill}" stroke="#334155"/>
        <text  x="0"  y="33" text-anchor="middle" font-size="18" font-weight="700" fill="${b.text}">B</text>
      </g>
      <!-- start / select pills (center) -->
      <rect x="220" y="110" width="36" height="14" rx="7" fill="${select.fill}" stroke="#334155"/>
      <text x="238" y="121" text-anchor="middle" font-size="11" font-weight="600" fill="${select.text}">SEL</text>
      <rect x="264" y="110" width="36" height="14" rx="7" fill="${start.fill}" stroke="#334155"/>
      <text x="282" y="121" text-anchor="middle" font-size="11" font-weight="600" fill="${start.text}">STR</text>
      <!-- stick clicks (lower body) -->
      <circle cx="200" cy="200" r="18" fill="${l3.fill}" stroke="#334155"/>
      <text  x="200" y="205" text-anchor="middle" font-size="11" font-weight="600" fill="${l3.text}">L3</text>
      <circle cx="320" cy="200" r="18" fill="${r3.fill}" stroke="#334155"/>
      <text  x="320" y="205" text-anchor="middle" font-size="11" font-weight="600" fill="${r3.text}">R3</text>
    </svg>
    </div>
  `;
}

function toast(msg) {
  toastEl.textContent = msg;
  toastEl.style.display = 'block';
  setTimeout(() => { toastEl.style.display = 'none'; }, 2500);
}

async function refresh() {
  const [cs, ss] = await Promise.all([
    fetch('/player/emulator/controllers').then(r => r.json()),
    fetch('/player/emulator/savestates').then(r => r.json()),
  ]);
  state.controllers = cs;
  state.saves = ss;
  render();
}

function render() {
  if (state.phase === 'list') {
    root.innerHTML = `
      <h2>Game</h2>
      <div class=card>
        <p style="margin:0 0 12px">Wipe save state and re-load the ROM from scratch on whatever emulator channel is currently tuned.</p>
        <button class=danger onclick=resetGame()>Reset current game</button>
      </div>

      <h2>Save states <span class=badge>${state.saves.length}</span></h2>
      <div class=card>
        ${state.saves.length === 0 ? '<div class=empty>No save states on disk yet.</div>' : `
          <table class=savestates>
            <thead><tr><td>Last modified</td><td>Size</td><td class=key>SHA-1 key</td><td class=actions></td></tr></thead>
            <tbody>
              ${state.saves.map(s => `
                <tr>
                  <td>${s.mtimeISO8601.replace('T',' ').replace(/\\..+/, '')}</td>
                  <td>${(s.bytes/1024).toFixed(1)} KB</td>
                  <td class=key>${s.key.slice(0,12)}…</td>
                  <td class=actions><button class="ghost" onclick="deleteSave('${s.key}')">Delete</button></td>
                </tr>
              `).join('')}
            </tbody>
          </table>
        `}
      </div>

      <h2>Controllers</h2>
      ${state.controllers.length === 0 ? '<div class=card><div class=empty>No controllers detected. Plug one in and refresh.</div></div>' : ''}
      ${state.controllers.map(c => `
        <div class=card>
          <strong>Port ${c.port}: ${escape(c.productName)}</strong>
          <span class="badge ${c.hasCustomProfile ? 'custom' : ''}">
            ${c.hasCustomProfile ? 'custom mapping' : 'default mapping'}
          </span>
          <table>
            <tr><td>Vendor / Product</td><td>0x${c.vendorID.toString(16).padStart(4,'0').toUpperCase()} / 0x${c.productID.toString(16).padStart(4,'0').toUpperCase()}</td></tr>
            <tr><td>USB Location</td><td>0x${c.locationID.toString(16).padStart(8,'0').toUpperCase()}</td></tr>
          </table>
          <div style="margin-top:12px">
            <button onclick="startWizard(${c.port})">Calibrate</button>
            ${c.hasCustomProfile ? `<button class=danger onclick="resetProfile(${c.port})" style="margin-left:8px">Reset to defaults</button>` : ''}
          </div>
        </div>
      `).join('')}
      <p style="margin-top:24px"><button class=ghost onclick=refresh()>Refresh</button></p>
    `;
  } else if (state.phase === 'wizard') {
    const idx = state.step;
    const btn = BUTTONS[idx];
    const skippable = idx >= 8;
    root.innerHTML = `
      <h2>Calibrating port ${state.port}</h2>
      <div class=progress>Button ${idx+1} of ${BUTTONS.length} &middot; ${state.captured.length} captured</div>
      <div class=prompt>${PROMPTS[btn]}</div>
      ${retropadSVG(btn)}
      <p style="text-align:center;color:#666;font-size:12px;max-width:520px;margin:8px auto 0">
        You're calibrating against the abstract <strong>RetroPad</strong> layout —
        each emulator core (NES, SNES, Genesis, …) maps from this layout to its
        own console buttons. Calibrate ONCE per controller; works for every console.
      </p>
      <div style="text-align:center;margin-top:16px">
        ${skippable ? `<span class=skip-link onclick="skipButton()">Skip — controller doesn't have this button</span>` : ''}
        <span class=skip-link style="margin-left:24px" onclick="cancelWizard()">Cancel</span>
      </div>
      <h2 style="margin-top:32px">Captured so far</h2>
      <table>${state.captured.map(([n,u]) => `<tr><td>${n}</td><td>${u == null ? 'auto (HAT / axis)' : 'HID usage ' + u}</td></tr>`).join('')}</table>
    `;
  } else if (state.phase === 'done') {
    root.innerHTML = `
      <h2>✓ Saved</h2>
      <p>Mapping saved for port ${state.port}. Try the game now.</p>
      <p><button onclick="state={phase:'list',controllers:[],saves:[]};refresh();">Back to admin</button></p>
    `;
  }
}

async function resetGame() {
  if (!confirm('Wipe save state and reset the current game?')) return;
  const r = await fetch('/player/emulator/reset', {method:'POST'});
  const j = await r.json();
  if (j.ok) { toast('Game reset'); await refresh(); }
  else toast('No emulator channel currently tuned');
}

async function deleteSave(key) {
  if (!confirm('Delete this save state? This cannot be undone.')) return;
  const r = await fetch(`/player/emulator/savestate/${key}`, {method:'DELETE'});
  const j = await r.json();
  if (j.ok) { toast('Save state deleted'); await refresh(); }
  else toast('Failed to delete');
}

async function startWizard(port) {
  // captured = list of [name, usage|null]. usage is the HID button-page
  // usage if the user pressed a button, OR null if the d-pad direction
  // was driven by HAT/axis (handled universally — nothing to persist).
  // dpadCaptured = subset for d-pad steps where usage IS a button (rare
  // d-pad-as-buttons controllers); sent as dpadButtons in finishWizard.
  state = { phase: 'wizard', port, step: 0, captured: [], dpadCaptured: {} };
  await fetch(`/player/emulator/controllers/${port}/calibrate`, {
    method: 'POST', headers: {'content-type':'application/json'},
    body: JSON.stringify({active: true}),
  });
  await fetch(`/player/emulator/controllers/${port}/consume`, {method:'POST'});
  render();
  pollPress();
}

let pollTimer = null;
async function pollPress() {
  if (state.phase !== 'wizard') return;
  try {
    const r = await fetch(`/player/emulator/controllers/${state.port}/last-press`);
    const j = await r.json();
    const fresh = (j.ageMs != null && j.ageMs < 3000);
    const btn = BUTTONS[state.step];
    const isDirStep = DIRECTION_STEPS.has(btn);
    const isTriggerStep = TRIGGER_STEPS.has(btn);

    if (fresh && isDirStep && j.direction === btn) {
      // D-pad step driven by HAT or stick axis — nothing to persist
      // (universal handler in handleValue takes care of it). If the
      // SAME action also fired a button-page event (d-pad-as-buttons
      // controller), record THAT under dpadCaptured so we send it as
      // dpadButtons in saveMapping.
      if (j.usage != null) state.dpadCaptured[btn] = j.usage;
      state.captured.push([btn, j.usage]);  // usage may be null for HAT/axis
      state.step += 1;
      await fetch(`/player/emulator/controllers/${state.port}/consume`, {method:'POST'});
      if (state.step >= BUTTONS.length) { await finishWizard(); return; }
      render();
    } else if (fresh && isTriggerStep && (j.direction === btn || j.usage != null)) {
      // L2/R2 step. Two valid sources:
      //   * Analog trigger axis fired (j.direction === "L2" or "R2") —
      //     universal Rx/Ry handler covers runtime, no persist needed.
      //   * Plain HID button on a legacy controller (j.usage != null) —
      //     persist to mapping like any other face/shoulder button.
      // Skip dup check when only `direction` fires (j.usage may be null).
      if (j.usage != null) {
        const dup = state.captured.find(([n,u]) => u != null && u === j.usage);
        if (dup) {
          await fetch(`/player/emulator/controllers/${state.port}/consume`, {method:'POST'});
          return;
        }
      }
      state.captured.push([btn, j.usage]);  // usage null = axis-driven, runtime handles
      state.step += 1;
      await fetch(`/player/emulator/controllers/${state.port}/consume`, {method:'POST'});
      if (state.step >= BUTTONS.length) { await finishWizard(); return; }
      render();
    } else if (fresh && !isDirStep && !isTriggerStep && j.usage != null) {
      // Non-direction, non-trigger step (face/shoulder/stick-click button).
      const dup = state.captured.find(([n,u]) => u != null && u === j.usage);
      if (!dup) {
        state.captured.push([btn, j.usage]);
        state.step += 1;
        await fetch(`/player/emulator/controllers/${state.port}/consume`, {method:'POST'});
        if (state.step >= BUTTONS.length) { await finishWizard(); return; }
        render();
      } else {
        await fetch(`/player/emulator/controllers/${state.port}/consume`, {method:'POST'});
      }
    } else if (fresh) {
      // Stale/wrong-direction event — clear so we don't re-trip on it.
      await fetch(`/player/emulator/controllers/${state.port}/consume`, {method:'POST'});
    }
  } catch (e) {}
  pollTimer = setTimeout(pollPress, 200);
}

function skipButton() {
  state.step += 1;
  if (state.step >= BUTTONS.length) { finishWizard(); return; }
  render();
}

async function cancelWizard() {
  if (pollTimer) clearTimeout(pollTimer);
  await fetch(`/player/emulator/controllers/${state.port}/calibrate`, {
    method: 'POST', headers: {'content-type':'application/json'},
    body: JSON.stringify({active: false}),
  });
  state = { phase: 'list', controllers: [], saves: [] };
  await refresh();
}

async function finishWizard() {
  if (pollTimer) clearTimeout(pollTimer);
  // mapping = button-name → HID usage for button-page entries only.
  // d-pad steps captured via HAT/axis come back with usage=null and
  // are filtered out (universal handler takes care of them at runtime).
  const mapping = {};
  for (const [n, u] of state.captured) {
    if (u != null && !DIRECTION_STEPS.has(n)) mapping[n] = u;
  }
  const dpadButtons = state.dpadCaptured;
  const body = Object.keys(dpadButtons).length > 0
    ? { mapping, dpadButtons }
    : { mapping };
  await fetch(`/player/emulator/controllers/${state.port}/mapping`, {
    method: 'PUT', headers: {'content-type':'application/json'},
    body: JSON.stringify(body),
  });
  state.phase = 'done';
  render();
}

async function resetProfile(port) {
  if (!confirm(`Wipe custom mapping for port ${port}? It will revert to defaults.`)) return;
  await fetch(`/player/emulator/controllers/${port}/mapping`, {method:'DELETE'});
  await refresh();
}

function escape(s) { return String(s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])); }

refresh();
</script>
</body>
</html>
"""
