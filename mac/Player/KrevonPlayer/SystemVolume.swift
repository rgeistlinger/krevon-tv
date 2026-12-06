//
//  SystemVolume.swift
//  KrevonPlayer
//
//  System-level audio control for the player. Replaces the mpv-only
//  volume routing that used to back /player/volume/* — that worked
//  on standard video channels (where mpv is playing) but silently
//  no-op'd on guide / web / music channels (where audio plays
//  through the WKWebView's HTMLAudioElement, not mpv).
//
//  This module adjusts the macOS system output volume directly via
//  AppleScript, which affects EVERY audio source the player can
//  produce — mpv playback, the guide channel's background music,
//  PPV browse-page music, web channel sounds. Same shape as the
//  Linux player's pactl/wpctl/amixer volume handler in
//  krevon/server/api/player.py.
//
//  AppleScript chosen over CoreAudio because:
//    - No entitlements needed (system volume control is allowed
//      from any app via AppleScript)
//    - One-line implementations vs. the verbose AudioObject*
//      property API
//    - Hardened Runtime + sandbox-friendly
//
//  Caveat: AppleScript adds a ~30-50ms launch overhead per call.
//  For TV-remote volume keys at human cadence (rarely faster than
//  one press per 100ms) this is invisible. If we ever bind a
//  long-press repeat we'd want CoreAudio for tighter latency.
//

import Foundation

enum SystemVolume {

    /// Get current system output volume (0-100). Returns 0 if the
    /// AppleScript fails for any reason (no console alerting; the
    /// /player/status surface gives the operator a way to see it).
    static func current() -> Int {
        let out = runAppleScript("output volume of (get volume settings)")
        return Int(out.trimmingCharacters(in: .whitespacesAndNewlines)) ?? 0
    }

    /// Get current system mute state. Returns false on parse failure.
    static func isMuted() -> Bool {
        let out = runAppleScript("output muted of (get volume settings)")
        return out.trimmingCharacters(in: .whitespacesAndNewlines) == "true"
    }

    /// Set absolute volume (0-100). Clamps to that range.
    @discardableResult
    static func set(_ vol: Int) -> Int {
        let clamped = max(0, min(100, vol))
        _ = runAppleScript("set volume output volume \(clamped)")
        return clamped
    }

    /// Adjust volume by `delta` (typically ±5). Clamped to 0-100.
    /// Returns the new effective volume.
    @discardableResult
    static func adjust(by delta: Int) -> Int {
        return set(current() + delta)
    }

    /// Set explicit mute state. Idempotent.
    static func setMute(_ muted: Bool) {
        let arg = muted ? "with output muted" : "without output muted"
        _ = runAppleScript("set volume \(arg)")
    }

    /// Toggle mute. Returns the NEW mute state.
    @discardableResult
    static func toggleMute() -> Bool {
        let now = !isMuted()
        setMute(now)
        return now
    }

    /// Run a one-line AppleScript via `osascript -e`. Returns stdout.
    /// Failure cases (osascript missing, permission denied, etc.)
    /// return an empty string — callers degrade gracefully via the
    /// Int(...) parses returning nil.
    private static func runAppleScript(_ script: String) -> String {
        let process = Process()
        process.executableURL = URL(fileURLWithPath: "/usr/bin/osascript")
        process.arguments = ["-e", script]
        let pipe = Pipe()
        process.standardOutput = pipe
        process.standardError = Pipe()  // discard stderr
        do {
            try process.run()
            process.waitUntilExit()
        } catch {
            return ""
        }
        let data = pipe.fileHandleForReading.readDataToEndOfFile()
        return String(data: data, encoding: .utf8) ?? ""
    }
}
