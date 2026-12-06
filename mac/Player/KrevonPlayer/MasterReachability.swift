//
//  MasterReachability.swift
//  KrevonPlayer
//
//  Tiny background poller that keeps an Observable flag in sync with
//  whether master is reachable. Drives the ConnectionOverlay (so the
//  user sees a clear "master down" message instead of staring at a
//  black screen) and the diagnostics row in SettingsView.
//
//  Strategy: hit GET /system/health every 10s with a 5s timeout. Any
//  2xx counts as reachable. Network errors / non-2xx → unreachable.
//  Cheap on home LAN, doesn't touch master often enough to matter.
//
//  We poll continuously rather than reacting only to actual sync
//  failures because:
//   - The user can be staring at the screen without anything happening
//     (mid-show pause between schedule items) — we still want them
//     to know if master died in the background
//   - The signal needs to recover quickly when master comes back so the
//     overlay clears without waiting for the next sync interval
//

import Foundation
import Observation

extension Notification.Name {
    /// Fired when the reachability poller observes a transition from
    /// "unreachable (or never-probed)" → "reachable". Subscribers
    /// (notably `PlaybackController.recoverAfterMasterReconnect`)
    /// use it to re-sync state that may have drifted while master
    /// was unreachable — e.g. the mpv prefetched playlist burning
    /// through positions on each connection-refused fetch and landing
    /// on the wrong show when master returns (the bug seen
    /// on 2026-05-05). See backlog/mac_player_master_reconnect_drift.md.
    static let krevonMasterDidReconnect = Notification.Name("KrevonMasterDidReconnect")
}

@Observable
final class MasterReachability {
    static let shared = MasterReachability()

    /// True if the most recent /system/health probe got a 2xx. nil
    /// before the first probe completes (so the overlay doesn't flash
    /// "Master down!" during the first second after launch).
    private(set) var isReachable: Bool? = nil

    /// Timestamp of the most recent probe (success or failure). The
    /// settings/diagnostics view uses this for the "checked Ns ago"
    /// label.
    private(set) var lastChecked: Date? = nil

    /// Last network/HTTP error message. Useful in the diagnostics view
    /// so the user can tell apart "wrong URL" from "master process
    /// crashed" from "network unplugged".
    private(set) var lastError: String? = nil

    private var pollTask: Task<Void, Never>?

    /// /system/ping answers from the server's event loop and touches
    /// nothing; /system/health measures disk, logs and backups first and
    /// was slow to answer while the server filed a new show (2026-12-05).
    /// A server older than that answers ping with 404: health then.
    private var probePath = "/system/ping"

    private init() {}

    /// Kick the recurring poll. Called from AppDelegate after the server
    /// starts. Idempotent — repeated calls re-arm the loop without
    /// piling up tasks.
    func start() {
        pollTask?.cancel()
        pollTask = Task { [weak self] in
            // Initial probe immediately so first overlay decision lands
            // within seconds of launch, then poll on interval.
            await self?.probe()
            while !Task.isCancelled {
                try? await Task.sleep(nanoseconds: 10_000_000_000)  // 10s
                if Task.isCancelled { return }
                await self?.probe()
            }
        }
    }

    func stop() {
        pollTask?.cancel()
        pollTask = nil
    }

    /// One-shot probe used by the "Sync Now" button to refresh status
    /// immediately after a manual sync.
    func probeNow() async {
        await probe()
    }

    @MainActor
    private func probe() async {
        let masterURL = SettingsStore.shared.current.masterURL
        guard let base = masterURL,
              !base.isEmpty,
              let url = URL(string: "\(base)\(probePath)") else {
            isReachable = false
            lastChecked = Date()
            lastError = "no server URL configured"
            return
        }

        var req = URLRequest(url: url)
        req.httpMethod = "GET"
        req.timeoutInterval = 5

        // Snapshot the previous state before probing so we can detect
        // the unreachable→reachable transition. nil (never probed) is not
        // "unreachable": the first successful probe after launch must
        // NOT fire a recovery — playback hasn't started and tune events
        // load for themselves. Counting nil as unreachable did fire one
        // (release review 2026-12-04).
        let wasReachable = isReachable

        do {
            let (_, resp) = try await URLSession.shared.masterData(for: req)
            let code = (resp as? HTTPURLResponse)?.statusCode ?? 0
            if code == 404 && probePath != "/system/health" {
                probePath = "/system/health"
                NSLog("[MasterReachability] server has no /system/ping; checking /system/health")
                await probe()
                return
            }
            if (200..<300).contains(code) {
                isReachable = true
                lastError = nil
            } else {
                isReachable = false
                lastError = "server returned HTTP \(code)"
            }
        } catch {
            isReachable = false
            lastError = error.localizedDescription
        }
        lastChecked = Date()

        // Post the reconnect notification on the false→true edge AFTER
        // the visible state has been updated. Posted on the main
        // queue (this method is @MainActor) so observers run there.
        if isReachable == true && wasReachable == false {
            NSLog("[MasterReachability] reconnect detected — posting "
                  + "krevonMasterDidReconnect (recovery for "
                  + "PlaybackController's prefetched-playlist drift bug)")
            NotificationCenter.default.post(
                name: .krevonMasterDidReconnect, object: nil,
            )
        }
    }
}

// MARK: - Quiet outages for the server pollers

/// Keeps a poller's log to two lines per outage: one when its requests
/// to the server start failing, one when they work again. Before
/// 2026-11-28 MusicVideoStrapMonitor wrote the same "poll failed: Could
/// not connect to the server." line every 1.5 s for as long as the
/// server was away — dozens of identical lines for a 30 s restart —
/// and the weather and watch-progress loops repeated theirs on every
/// tick too.
///
/// `pause` is the poller's sleep between polls: the normal interval
/// while things work, a stretched one while they don't, cut short the
/// moment MasterReachability sees the server come back.
final class MasterOutageLog: @unchecked Sendable {
    private let tag: String
    private let what: String
    private let lock = NSLock()
    private var failures = 0
    private var failingSince: Date?

    /// `tag` is the log prefix ("MusicVideoStrapMonitor"); `what` names
    /// the thing that recovers ("poll", "progress recording").
    init(_ tag: String, what: String = "poll") {
        self.tag = tag
        self.what = what
    }

    /// A request failed. Logs `message` for the first failure of an
    /// outage only.
    func failed(_ message: String) {
        lock.lock()
        failures += 1
        let first = failures == 1
        if first { failingSince = Date() }
        lock.unlock()
        if first {
            NSLog("%@", "[\(tag)] \(message) — not repeating this until the \(what) works again")
        }
    }

    /// A request worked. Logs once if it ends an outage.
    func succeeded() {
        lock.lock()
        let n = failures
        let since = failingSince
        failures = 0
        failingSince = nil
        lock.unlock()
        guard n > 0 else { return }
        let secs = Int(Date().timeIntervalSince(since ?? Date()))
        NSLog("%@", "[\(tag)] \(what) works again after \(secs)s (\(n) failed)")
    }

    private var failureCount: Int {
        lock.lock(); defer { lock.unlock() }
        return failures
    }

    /// Sleep until the next poll is due: `normal` seconds while the
    /// last poll worked; while polls are failing, twice as long per
    /// failure in a row, up to `cap`. A failing poller is let go early
    /// when MasterReachability (which keeps probing every 10 s) sees
    /// the server go from unreachable to reachable, so recovery is not
    /// held back by the stretched wait.
    @MainActor
    func pause(normal: TimeInterval, cap: TimeInterval) async {
        let n = failureCount
        guard n > 0 else {
            try? await Task.sleep(nanoseconds: UInt64(normal * 1_000_000_000))
            return
        }
        let total = min(cap, normal * pow(2, Double(min(n, 16))))
        var waited: TimeInterval = 0
        var sawDown = MasterReachability.shared.isReachable != true
        while waited < total, !Task.isCancelled {
            let step = min(2.0, normal, total - waited)
            try? await Task.sleep(nanoseconds: UInt64(step * 1_000_000_000))
            waited += step
            if MasterReachability.shared.isReachable == true {
                if sawDown { return }
            } else {
                sawDown = true
            }
        }
    }
}
