//
//  ScreenAwake.swift
//  KrevonPlayer
//
//  Keeps the display awake while something is being watched
//  (2026-11-29: the display went to sleep in the middle of a video).
//  The engine's own stop-screensaver only
//  works in its own window, not inside this app, so nothing asked
//  macOS before.
//
//  Watching: a channel is tuned and the video is not paused, or a web
//  channel's page is up (the video is paused under it on purpose).
//  The request is let go only after 2 minutes of not watching: macOS
//  counts idle time from the last key or mouse move, so after a long
//  show with no input, letting go on a brief pause (a block-boundary
//  hold, a pause from the phone remote) would darken the screen at
//  once.
//

import AppKit
import IOKit.pwr_mgt

@MainActor
enum ScreenAwake {
    /// How long not watching lasts before the display may sleep again.
    static let graceSeconds: TimeInterval = 120

    private static var timer: Timer?
    private static var assertion: IOPMAssertionID = 0
    private static var held = false
    private static var lastWatching = Date.distantPast

    static func start() {
        guard timer == nil else { return }
        tick()
        timer = Timer.scheduledTimer(withTimeInterval: 5, repeats: true) { _ in
            MainActor.assumeIsolated { tick() }
        }
    }

    private static func watching() -> Bool {
        let state = PlayerState.shared
        if state.currentWebURL != nil { return true }
        guard state.currentChannel != nil else { return false }
        return !VideoPlayer.shared.currentlyPaused()
    }

    private static func tick() {
        if watching() {
            lastWatching = Date()
            if !held { hold() }
        } else if held, Date().timeIntervalSince(lastWatching) >= graceSeconds {
            release()
        }
    }

    private static func hold() {
        var id: IOPMAssertionID = 0
        let result = IOPMAssertionCreateWithName(
            kIOPMAssertPreventUserIdleDisplaySleep as CFString,
            IOPMAssertionLevel(kIOPMAssertionLevelOn),
            "Krevon is playing" as CFString,
            &id)
        guard result == kIOReturnSuccess else {
            NSLog("[ScreenAwake] could not keep the display awake (IOKit %d)", result)
            return
        }
        assertion = id
        held = true
        NSLog("[ScreenAwake] display kept awake while watching")
    }

    private static func release() {
        IOPMAssertionRelease(assertion)
        assertion = 0
        held = false
        NSLog("[ScreenAwake] display may sleep again (not watching for %d s)", Int(graceSeconds))
    }
}
