//
//  PlaybackRules.swift
//  KrevonPlayer
//
//  Small rules the playback code relies on, kept free of mpv, AppKit
//  and the database so they can be checked on their own:
//  tools/test-playback-rules.sh compiles this file with
//  Player/Tests/PlaybackRulesCheck.swift and runs the checks.
//

import Foundation

/// Decides whether mpv going idle means the list VideoPlayer.loadBlock
/// loaded has really ended.
///
/// loadBlock stops the old playlist and loads the new one in one go,
/// but mpv's events arrive later: the `stop` of the old file can still
/// put mpv through "idle" after the new list's end callback is
/// installed. Taken at face value, that idle ended the new list before
/// it began — an on-demand episode started from another one was
/// reported as a dropped stream at 0 s and reloaded (2026-11-28; the
/// MacPorts engine did the same). The list can only end after one of
/// its own files has started, so an idle counts only then. A file that
/// starts and fails (a real drop) still ends the list as before.
struct ListEndGate {
    /// mpv playlist entry id of the first entry of the current list,
    /// when known (ids grow: every later entry has a larger one).
    private(set) var firstEntryId: Int64?
    /// A file of the current list has started.
    private(set) var started = false

    /// A new list was just queued.
    mutating func begin(firstEntryId: Int64?) {
        self.firstEntryId = firstEntryId
        started = false
    }

    /// mpv started playing the playlist entry with this id.
    mutating func fileStarted(entryId: Int64) {
        if let first = firstEntryId {
            if entryId >= first { started = true }
        } else {
            // Id unknown: any start after begin() is ours (the old
            // list was cleared before the new one was queued).
            started = true
        }
    }

    /// Whether an idle event now means the end of the current list.
    var idleEndsList: Bool { started }
}

enum MediaPaths {
    /// The library path of a clip mpv is playing, the way
    /// library_entries stores it, for per-show lookups such as the
    /// preferred subtitle language.
    ///
    /// Clips stream from the master as
    /// `http(s)://host[:port]/media/stream/<percent-encoded path>`;
    /// library_entries.path is that path decoded ("media/TV Shows/…"),
    /// realpath the container's absolute one ("/app/media/TV Shows/…").
    /// The stream URL itself matches neither, so before 2026-11-28 a
    /// show's preferred subtitle language never applied on the Mac.
    /// Anything else (a local file, an /app/ path) is returned as is.
    static func libraryPath(forClip clip: String) -> String? {
        guard !clip.isEmpty else { return nil }
        let marker = "/media/stream/"
        guard let range = clip.range(of: marker) else { return clip }
        var rest = String(clip[range.upperBound...])
        if let cut = rest.firstIndex(where: { $0 == "?" || $0 == "#" }) {
            rest = String(rest[..<cut])
        }
        let decoded = rest.removingPercentEncoding ?? rest
        return decoded.isEmpty ? nil : decoded
    }
}

/// When the off-air screen asks the schedule again, and what it does
/// with the answer (PlaybackController.watchOffAir).
///
/// The off-air sequence is a ten-hour playlist, so nothing ended it when
/// the off-air block did: the screen stayed up until a channel change
/// (2026-12-02, Test TV on the Intel test server: "will return at
/// 12:00 PM" still on at 12:50, and a programme added for 10:30 never
/// started). It asks again just after the block ends, and at least every
/// `recheck` seconds, because a sync can put a programme into the gap.
enum OffAirWatch {
    static let recheck: TimeInterval = 60

    enum Step: Equatable {
        /// The viewer tuned (another channel, or the same one again):
        /// this watch is over.
        case stop
        /// A programme is on: load it at the current airtime.
        case loadProgramme
        /// Still off air: ask again later.
        case keepWaiting
    }

    /// Seconds until the next look: just past the end of the off-air
    /// block, never more than `recheck`, never less than a second.
    static func delay(blockEnd: Date?, now: Date) -> TimeInterval {
        guard let end = blockEnd else { return recheck }
        return min(recheck, max(1, end.timeIntervalSince(now) + 0.5))
    }

    static func step(stillShowing: Bool, programmeOn: Bool) -> Step {
        if !stillShowing { return .stop }
        return programmeOn ? .loadProgramme : .keepWaiting
    }
}
