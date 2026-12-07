//
//  SyncTimer.swift
//  KrevonPlayer
//
//  Background timer that pulls fresh data from master on a schedule.
//  Replaces the "user has to remember to curl /system/sync-from-master"
//  manual workflow with set-and-forget behavior — same role as the
//  hourly cron job on the Linux NUC players.
//
//  Lifecycle: started by AppDelegate after PlayerServer binds. Fires
//  one sync immediately so a fresh launch gets up-to-date data, then
//  every hour after. Stopped on app shutdown.
//
//  Failure handling: each sync logs success/failure but never throws.
//  A failed sync just means we keep using the last-known data until
//  the next attempt.
//

import Foundation
import Foundation

@MainActor
final class SyncTimer {
    static let shared = SyncTimer()

    /// Interval between automatic syncs. 1 hour matches bedroom's
    /// cron frequency. Could become a Settings value later if anyone
    /// wants tighter or looser sync cadence.
    private let interval: TimeInterval = 3600

    private var timer: Timer?

    private init() {}

    /// Start the recurring sync. Fires one sync immediately to ensure
    /// fresh data on app launch, then every `interval` seconds after.
    /// Idempotent — calling start() while already running is a no-op.
    func start() {
        guard timer == nil else { return }

        // Immediate sync so a freshly-launched app is current with
        // master before the user touches anything.
        Task { await Self.runSync(reason: "startup") }

        // Recurring hourly sync.
        timer = Timer.scheduledTimer(withTimeInterval: interval, repeats: true) { _ in
            Task { @MainActor in
                await Self.runSync(reason: "hourly")
            }
        }
        NSLog("%@", "[SyncTimer] started — sync every \(Int(interval))s")
    }

    /// Stop the recurring sync. Used on app shutdown.
    func stop() {
        timer?.invalidate()
        timer = nil
    }

    private static func runSync(reason: String) async {
        NSLog("%@", "[SyncTimer] running sync (\(reason))")
        let result = await MasterSync.syncAll()
        if result.ok {
            NSLog("%@", "[SyncTimer] sync ok in \(result.durationMs)ms (DB=\(result.dbBytes) bytes)")
        } else if result.awaitingPairing {
            // Not paired with the server yet — expected, already said
            // once by PairingAgent. No error line every hour (2026-11-28).
        } else {
            NSLog("%@", "[SyncTimer] sync had errors in \(result.durationMs)ms — see MasterSync logs above")
        }
    }
}
