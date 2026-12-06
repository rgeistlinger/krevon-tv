//
//  IdleCursor.swift
//  KrevonPlayer
//
//  Full screen (not kiosk): the pointer hides while the mouse is
//  still and comes back the moment it moves, the way a video player
//  behaves (2026-11-29).
//
//  - Going full screen hides it at once.
//  - After that it hides after 3 seconds without moving.
//  - It stays hidden when the video changes (a commercial ending, the
//    next show starting). The first version asked AppKit to hide it
//    "until the mouse moves", and AppKit cancels that whenever the
//    view under the pointer changes, so it blinked back at every
//    video change (2026-11-29). This holds a real hide
//    (NSCursor.hide) instead and lets it go itself.
//  - It shows again within a tenth of a second of any mouse movement
//    or click, when the window leaves full screen, when another
//    window comes in front, or when the app is no longer in front.
//
//  NSCursor.hide() is counted: every hide here is matched by exactly
//  one unhide (the `hidden` flag). Kiosk mode keeps its own hide
//  (KioskMode.hideCursor) and its own window, which is never full
//  screen in this sense, so the two never meet.
//

import AppKit

@MainActor
enum IdleCursor {
    /// Seconds without moving before the pointer hides.
    static let idleSeconds: TimeInterval = 3

    private static var timer: Timer?
    private static var lastLocation = NSPoint(x: -1, y: -1)
    private static var lastMove = Date()
    private static var hidden = false

    static func start() {
        guard timer == nil else { return }
        // A tenth of a second, so the pointer is back as soon as the
        // mouse moves; reading the pointer position costs nothing.
        timer = Timer.scheduledTimer(withTimeInterval: 0.1, repeats: true) { _ in
            MainActor.assumeIsolated { tick() }
        }
        // Clicks without movement bring it back too.
        NSEvent.addLocalMonitorForEvents(matching: [.leftMouseDown, .rightMouseDown, .otherMouseDown, .scrollWheel]) { event in
            MainActor.assumeIsolated { moved() }
            return event
        }
        let center = NotificationCenter.default
        // Going full screen: the pointer has not moved, so it counts
        // as idle from the start and hides at once.
        center.addObserver(forName: NSWindow.didEnterFullScreenNotification, object: nil, queue: .main) { _ in
            MainActor.assumeIsolated {
                lastLocation = NSEvent.mouseLocation
                lastMove = .distantPast
                tick()
            }
        }
        center.addObserver(forName: NSWindow.willExitFullScreenNotification, object: nil, queue: .main) { _ in
            MainActor.assumeIsolated { show() }
        }
        center.addObserver(forName: NSApplication.didResignActiveNotification, object: nil, queue: .main) { _ in
            MainActor.assumeIsolated { show() }
        }
    }

    private static func moved() {
        lastMove = Date()
        show()
    }

    private static func tick() {
        let here = NSEvent.mouseLocation
        if here != lastLocation {
            lastLocation = here
            moved()
            return
        }
        guard NSApp.isActive,
              let window = NSApp.keyWindow,
              window.styleMask.contains(.fullScreen),
              window.frame.contains(here)
        else {
            show()
            return
        }
        if !hidden, Date().timeIntervalSince(lastMove) >= idleSeconds {
            NSCursor.hide()
            hidden = true
        }
    }

    private static func show() {
        guard hidden else { return }
        NSCursor.unhide()
        hidden = false
    }
}
