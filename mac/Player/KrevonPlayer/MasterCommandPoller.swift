//
//  MasterCommandPoller.swift
//  KrevonPlayer
//
//  Mac counterpart to krevon/master_command_poller.py on the Linux
//  side. Long-running Task that polls master for operator-issued
//  commands targeting this host (Sync Now, etc.) and dispatches them
//  to local handlers.
//
//  Why a poller (not push):
//    Master can't make outbound HTTP calls to a Mac behind NAT —
//    laptop on a coffee-shop Wi-Fi, mini at the office that only
//    tunnels OUT to its server's public address via CF Tunnel. Operator commands
//    fired from the master portal would just disappear. Instead the
//    player polls master every ~5s asking "anything queued for me?";
//    master returns claimed commands on demand. Works from anywhere
//    the operator can reach master.
//
//    Same shape GitHub Actions runners, JetBrains Toolbox, etc.
//    use. The Linux player runs the equivalent inside its API
//    process; this one runs as a long-lived Task off AppDelegate.
//
//  Architecture (full write-up in krevon/player_command_queue.py
//  on the master side):
//    1. GET /player/cmd/poll?host=<our-hostname>
//    2. Master returns any pending commands matching the host,
//       marks them `claimed` atomically.
//    3. Dispatch each one to a handler. Currently `sync_from_master`
//       is the only verb. New verbs (tune, refresh metadata,
//       log-tail) drop in as additional case branches.
//    4. POST /player/cmd/<id>/result with {result, error}.
//       Operator's portal sees ✓ / ✗ feedback on the originating
//       button via the Clients page refresh tick.

import Foundation

@MainActor
final class MasterCommandPoller {
    static let shared = MasterCommandPoller()

    private var task: Task<Void, Never>?
    private let pollIntervalSeconds: TimeInterval = 5.0
    private let httpTimeoutSeconds: TimeInterval = 8.0

    private init() {}

    /// Stable hostname the master matches commands against. Picked
    /// up from settings.json if the operator named the box during
    /// setup; falls back to the kernel hostname. Same value
    /// MasterClient sends as X-Krevon-Player-Host on its other
    /// master requests so /system/clients and /player/cmd/poll
    /// see the same identifier.
    private var hostname: String {
        let configured = SettingsStore.shared.current.bonjourName.trimmingCharacters(in: .whitespacesAndNewlines)
        if !configured.isEmpty { return configured }
        return ProcessInfo.processInfo.hostName
    }

    func start() {
        // Single-instance guard. AppDelegate calls start() from
        // applicationDidFinishLaunching after settings load.
        if task != nil { return }
        guard let masterURL = SettingsStore.shared.current.masterURL,
              !masterURL.isEmpty,
              URL(string: masterURL) != nil else {
            NSLog("[CmdPoller] no master URL set — not starting")
            return
        }
        NSLog("[CmdPoller] starting (master=%@, host=%@, interval=%.1fs)",
              masterURL, hostname, pollIntervalSeconds)
        task = Task { [weak self] in
            // Small initial delay so the player finishes boot before
            // the first poll fires.
            try? await Task.sleep(nanoseconds: UInt64(3.0 * 1_000_000_000))
            while let self, !Task.isCancelled {
                await self.tickOnce()
                try? await Task.sleep(
                    nanoseconds: UInt64(self.pollIntervalSeconds * 1_000_000_000)
                )
            }
        }
    }

    func stop() {
        task?.cancel()
        task = nil
    }

    // MARK: - Poll cycle

    private struct PollResponse: Decodable {
        struct Cmd: Decodable {
            let id: String
            let command: String
            // params + target_host are present in the master payload
            // but the MVP handlers don't need them. Skip decoding to
            // keep this struct cheap; add fields here as new verbs
            // start needing structured params.
        }
        let commands: [Cmd]
    }

    private func tickOnce() async {
        guard let masterURL = SettingsStore.shared.current.masterURL,
              !masterURL.isEmpty,
              let base = URL(string: masterURL) else {
            return
        }
        var comps = URLComponents(
            url: base.appendingPathComponent("player/cmd/poll"),
            resolvingAgainstBaseURL: false
        )
        comps?.queryItems = [URLQueryItem(name: "host", value: hostname)]
        guard let pollURL = comps?.url else { return }

        var req = URLRequest(url: pollURL, timeoutInterval: httpTimeoutSeconds)
        req.httpMethod = "GET"
        req.setValue(hostname, forHTTPHeaderField: "X-Krevon-Player-Host")

        let data: Data
        let response: URLResponse
        do {
            (data, response) = try await URLSession.shared.masterData(for: req)
        } catch {
            // Master temporarily unreachable — silent, retry next tick.
            return
        }
        guard let http = response as? HTTPURLResponse,
              (200...299).contains(http.statusCode) else { return }
        guard let decoded = try? JSONDecoder().decode(PollResponse.self, from: data) else { return }
        guard !decoded.commands.isEmpty else { return }

        NSLog("[CmdPoller] dispatching %d queued command(s)", decoded.commands.count)
        for cmd in decoded.commands {
            await dispatch(id: cmd.id, command: cmd.command)
        }
    }

    // MARK: - Dispatch

    private func dispatch(id: String, command: String) async {
        NSLog("[CmdPoller] running %@ (id=%@)", command, id)
        switch command {
        case "sync_from_master":
            let result = await MasterSync.syncAll()
            // Build a JSON-safe summary the operator can see on the
            // Clients page's recent_commands hover state.
            let summary: [String: AnyJSONValue] = [
                "ok": .bool(result.ok),
                "duration_ms": .int(result.durationMs),
                "db_bytes": .int(result.dbBytes),
                "confs_added": .int(result.confs.added.count),
                "confs_updated": .int(result.confs.updated.count),
                "confs_removed": .int(result.confs.removed.count),
            ]
            let errorMsg: String? = {
                if result.ok { return nil }
                return result.dbError ?? "sync reported not-ok (see player logs)"
            }()
            await postResult(cmdID: id, result: summary, error: errorMsg)
        default:
            await postResult(
                cmdID: id,
                result: nil,
                error: "unknown command: \(command)"
            )
        }
    }

    // MARK: - Report

    private struct ResultBody: Encodable {
        let result: [String: AnyJSONValue]?
        let error: String?
    }

    private func postResult(cmdID: String,
                            result: [String: AnyJSONValue]?,
                            error: String?) async {
        guard let masterURL = SettingsStore.shared.current.masterURL,
              !masterURL.isEmpty,
              let base = URL(string: masterURL) else { return }
        let url = base.appendingPathComponent("player/cmd/\(cmdID)/result")
        var req = URLRequest(url: url, timeoutInterval: httpTimeoutSeconds)
        req.httpMethod = "POST"
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.setValue(hostname, forHTTPHeaderField: "X-Krevon-Player-Host")
        do {
            req.httpBody = try JSONEncoder().encode(
                ResultBody(result: result, error: error)
            )
        } catch {
            NSLog("[CmdPoller] result body encode failed: %@", String(describing: error))
            return
        }
        do {
            _ = try await URLSession.shared.masterData(for: req)
            NSLog("[CmdPoller] posted result for %@ (error=%@)",
                  cmdID, error ?? "nil")
        } catch {
            NSLog("[CmdPoller] result POST for %@ failed: %@",
                  cmdID, String(describing: error))
        }
    }
}

// MARK: - JSON helper

/// JSON value type so result payloads can include heterogeneous
/// keys (bool, int, string) without needing a custom Codable struct
/// per command verb.
enum AnyJSONValue: Codable {
    case string(String)
    case int(Int)
    case double(Double)
    case bool(Bool)
    case null
    case array([AnyJSONValue])
    case object([String: AnyJSONValue])

    init(from decoder: Decoder) throws {
        let c = try decoder.singleValueContainer()
        if c.decodeNil() { self = .null; return }
        if let b = try? c.decode(Bool.self) { self = .bool(b); return }
        if let i = try? c.decode(Int.self) { self = .int(i); return }
        if let d = try? c.decode(Double.self) { self = .double(d); return }
        if let s = try? c.decode(String.self) { self = .string(s); return }
        if let a = try? c.decode([AnyJSONValue].self) { self = .array(a); return }
        if let o = try? c.decode([String: AnyJSONValue].self) { self = .object(o); return }
        self = .null
    }

    func encode(to encoder: Encoder) throws {
        var c = encoder.singleValueContainer()
        switch self {
        case .string(let s): try c.encode(s)
        case .int(let i): try c.encode(i)
        case .double(let d): try c.encode(d)
        case .bool(let b): try c.encode(b)
        case .null: try c.encodeNil()
        case .array(let a): try c.encode(a)
        case .object(let o): try c.encode(o)
        }
    }
}
