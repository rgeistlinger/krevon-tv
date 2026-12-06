//
//  MusicVideoStrapMonitor.swift
//  KrevonPlayer
//
//  MTV-style music-video info strap — Mac counterpart of the Linux
//  player's OverlayBridge mv_strap path.
//
//  Krevon is a broadcast model: every viewer of a channel sees the same
//  item at the same wall-clock instant, so master computes "show strap X
//  now" for the current channel and we just render it. This polls master's
//  GET /system/now-showing/strap?network_name=<cur>&lag=0 (the on-device
//  player is wall-clock-synced, so lag=0) and pushes the absolute strap
//  PNG URL into PlayerState.setMvStrap while the channel is in the first/
//  last seconds of a classified music video. ContentView composites it.
//
//  Same Task-loop + X-Krevon-Player-Host shape as WeatherAlertMonitor.
//

import Foundation

@MainActor
final class MusicVideoStrapMonitor {
    static let shared = MusicVideoStrapMonitor()

    private var task: Task<Void, Never>?
    // 1.5s: tight enough that a 12s window's edges land within ~1 poll,
    // cheap enough for a continuous loop (master caches per channel).
    private let pollIntervalSeconds: TimeInterval = 1.5
    // While the server can't be reached the wait doubles per failed
    // poll up to this, and the failure is logged once, not per poll.
    private let maxBackoffSeconds: TimeInterval = 15
    private let outage = MasterOutageLog("MusicVideoStrapMonitor")

    private let session: URLSession = {
        let cfg = URLSessionConfiguration.ephemeral
        cfg.timeoutIntervalForRequest = 8
        cfg.waitsForConnectivity = false
        let host = ProcessInfo.processInfo.hostName
        var headers: [AnyHashable: Any] = [:]
        if !host.isEmpty { headers["X-Krevon-Player-Host"] = host }
        let ver = (Bundle.main.infoDictionary?["CFBundleShortVersionString"] as? String) ?? "?"
        headers["User-Agent"] = "KrevonPlayer/\(ver) (macOS; \(host))"
        cfg.httpAdditionalHeaders = headers
        return URLSession(configuration: cfg)
    }()

    private struct StrapState: Decodable {
        let show: Bool
        let strap_url: String?
    }

    private init() {}

    func start() {
        if task != nil { return }
        task = Task { [weak self] in
            try? await Task.sleep(nanoseconds: UInt64(4.0 * 1_000_000_000))
            while let self, !Task.isCancelled {
                await self.tickOnce()
                await self.outage.pause(normal: self.pollIntervalSeconds,
                                        cap: self.maxBackoffSeconds)
            }
        }
    }

    func stop() {
        task?.cancel()
        task = nil
    }

    private func tickOnce() async {
        // Current channel's network (broadcast key). No channel → no strap.
        guard PlayerState.shared.currentChannel != nil,
              let net = PlayerState.shared.currentStation?.networkName,
              !net.isEmpty else {
            PlayerState.shared.setMvStrap(nil)
            return
        }
        guard let raw = SettingsStore.shared.current.masterURL, !raw.isEmpty else {
            return
        }
        let base = raw.hasSuffix("/") ? String(raw.dropLast()) : raw
        var comps = URLComponents(string: base + "/system/now-showing/strap")
        comps?.queryItems = [
            URLQueryItem(name: "network_name", value: net),
            URLQueryItem(name: "lag", value: "0"),
        ]
        guard let url = comps?.url else { return }
        do {
            let (data, resp) = try await session.masterData(from: url)
            guard let http = resp as? HTTPURLResponse,
                  200..<300 ~= http.statusCode else { return }
            let st = try JSONDecoder().decode(StrapState.self, from: data)
            outage.succeeded()
            if st.show, let path = st.strap_url, !path.isEmpty,
               let strapURL = URL(string: base + path) {
                PlayerState.shared.setMvStrap(PlayerState.MvStrap(url: strapURL))
            } else {
                PlayerState.shared.setMvStrap(nil)
            }
        } catch {
            // Network blip — leave the last state as-is (don't flicker
            // the strap off on a single failed poll). One log line per
            // outage (MasterOutageLog), and the loop backs off.
            outage.failed("poll failed: \(error.localizedDescription)")
        }
    }
}
