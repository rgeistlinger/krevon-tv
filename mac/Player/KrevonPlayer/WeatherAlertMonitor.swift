//
//  WeatherAlertMonitor.swift
//  KrevonPlayer
//
//  Cross-channel severe-weather interrupt banner — Mac counterpart of
//  the Linux player's OverlayBridge weather_alert path.
//
//  Polls master's lean GET /weather/active-alerts (master itself
//  5-min-caches the underlying snapshot, so a 60s client poll is
//  doubly gentle) and pushes the top Severe/Extreme alert into
//  PlayerState.setWeatherAlert. ContentView renders the bottom strip;
//  the remote Back dismisses it (AppDelegate → dismissWeatherAlert).
//
//  Same Task-loop + X-Krevon-Player-Host shape as MasterCommandPoller.
//

import Foundation

@MainActor
final class WeatherAlertMonitor {
    static let shared = WeatherAlertMonitor()

    private var task: Task<Void, Never>?
    private let pollIntervalSeconds: TimeInterval = 60.0
    // One log line when polls start failing, one when they work again
    // (not one per minute for as long as the server is away). The 60 s
    // interval is slow enough already — no extra backoff.
    private let outage = MasterOutageLog("WeatherAlertMonitor")

    private let session: URLSession = {
        let cfg = URLSessionConfiguration.ephemeral
        cfg.timeoutIntervalForRequest = 10
        cfg.waitsForConnectivity = false
        let host = ProcessInfo.processInfo.hostName
        var headers: [AnyHashable: Any] = [:]
        if !host.isEmpty { headers["X-Krevon-Player-Host"] = host }
        let ver = (Bundle.main.infoDictionary?["CFBundleShortVersionString"] as? String) ?? "?"
        headers["User-Agent"] = "KrevonPlayer/\(ver) (macOS; \(host))"
        cfg.httpAdditionalHeaders = headers
        return URLSession(configuration: cfg)
    }()

    private struct Feed: Decodable {
        struct Alert: Decodable {
            let id: String
            let event: String
            let headline: String
            let severity: String
        }
        let alerts: [Alert]
    }

    private init() {}

    func start() {
        if task != nil { return }
        task = Task { [weak self] in
            try? await Task.sleep(nanoseconds: UInt64(4.0 * 1_000_000_000))
            while let self, !Task.isCancelled {
                await self.tickOnce()
                try? await Task.sleep(
                    nanoseconds: UInt64(self.pollIntervalSeconds * 1_000_000_000))
            }
        }
    }

    func stop() {
        task?.cancel()
        task = nil
    }

    private func tickOnce() async {
        guard let raw = SettingsStore.shared.current.masterURL,
              !raw.isEmpty,
              let url = URL(string: raw + "/weather/active-alerts") else {
            return
        }
        do {
            let (data, resp) = try await session.masterData(from: url)
            guard let http = resp as? HTTPURLResponse,
                  200..<300 ~= http.statusCode else { return }
            let feed = try JSONDecoder().decode(Feed.self, from: data)
            outage.succeeded()
            let top = feed.alerts.first
            let alert = top.map {
                PlayerState.WeatherAlert(id: $0.id, event: $0.event,
                                         headline: $0.headline,
                                         severity: $0.severity)
            }
            PlayerState.shared.setWeatherAlert(alert)
        } catch {
            // Network blip / master down — leave the last state as-is
            // (don't clear a real alert just because one poll failed).
            outage.failed("poll failed: \(error.localizedDescription)")
        }
    }
}
