//
//  KioskMode.swift
//  KrevonPlayer
//
//  Hides menu bar, dock, Apple menu, and disables process switching for
//  the lifetime of the app. Equivalent to krevon/macos_kiosk.py from the
//  Python player but ~10x smaller because we skip the cross-platform
//  guards and PyObjC bridging.
//
//  Single-process means no Phase A "child Python process leaks menu bar"
//  problem — there are no children.
//

import AppKit
import Foundation

/// File-based diagnostic logger — writes to ~/Library/Logs/KrevonPlayer/
/// kiosk-debug.log so we can see what kiosk setup actually did even
/// in scenarios where NSLog doesn't reach the unified log (login-item
/// launches sometimes route stderr/log output strangely). Append-only,
/// timestamped, no rotation (file stays small — kiosk events are rare).
enum KioskLog {
    private static let url: URL = {
        let logs = FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Library/Logs/KrevonPlayer", isDirectory: true)
        try? FileManager.default.createDirectory(at: logs, withIntermediateDirectories: true)
        return logs.appendingPathComponent("kiosk-debug.log")
    }()
    private static let formatter: ISO8601DateFormatter = {
        let f = ISO8601DateFormatter()
        f.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        return f
    }()
    static func write(_ msg: String) {
        let line = "\(formatter.string(from: Date())) \(msg)\n"
        if let data = line.data(using: .utf8) {
            if let handle = try? FileHandle(forWritingTo: url) {
                _ = try? handle.seekToEnd()
                try? handle.write(contentsOf: data)
                try? handle.close()
            } else {
                try? data.write(to: url, options: .atomic)
            }
        }
        NSLog("%@", msg)  // also try NSLog in case it does land
    }
}

enum KioskMode {

    /// Presentation options that were active before we entered kiosk mode.
    /// Restored on exit so the system returns to its prior state cleanly.
    private static var savedOptions: NSApplication.PresentationOptions?

    /// Hide menu bar, dock, Apple menu app-wide. Also hides the mouse
    /// cursor — a TV player has no mouse interaction, the cursor parked
    /// in the middle of the screen looks junk.
    /// Idempotent — safe to call multiple times.
    static func enter() {
        guard savedOptions == nil else { return }
        savedOptions = NSApp.presentationOptions
        NSApp.presentationOptions = [
            .hideMenuBar,
            .hideDock,
            .disableAppleMenu,
            .disableProcessSwitching,
        ]
        hideCursor()
        KioskLog.write("[KioskMode] enter() — pid=\(ProcessInfo.processInfo.processIdentifier) parentPid=\(getppid()) policy=\(NSApp.activationPolicy().rawValue)")
    }

    /// Detects login-item-direct-from-launchd launch context (parent
    /// pid 1) and self-relaunches via LaunchServices so we land in
    /// the user's GUI session instead of launchd's window-server
    /// limbo. Without this, login-item launches produce a window
    /// that Cocoa reports as visible but the display server never
    /// composites — app runs invisibly, only audio + HTTP server
    /// are usable.
    ///
    /// Idempotent guard: a marker file in NSTemporaryDirectory()
    /// prevents an infinite relaunch loop if `open` somehow ALSO
    /// produces ppid=1 (shouldn't, but belt + suspenders).
    /// Marker is cleared on every successful user-context launch
    /// so the guard can re-arm for the next boot.
    static func relaunchIfLaunchdSpawned() -> Bool {
        // Only act on direct-launchd-spawn (login item context).
        // Manual launches (Finder, `open`, terminal exec) have a
        // different parent pid.
        guard getppid() == 1 else {
            // Clear marker on a healthy launch so the next boot's
            // guard can re-arm.
            try? FileManager.default.removeItem(at: relaunchMarkerURL)
            return false
        }
        // If we ALREADY attempted a relaunch this session, give up
        // — something other than parent context is broken and
        // looping won't help.
        if FileManager.default.fileExists(atPath: relaunchMarkerURL.path) {
            KioskLog.write("[KioskMode] launchd-spawn detected but relaunch marker present — already tried, giving up")
            return false
        }
        // Plant the marker BEFORE spawning the helper so a crash
        // can't loop us.
        try? Data().write(to: relaunchMarkerURL)
        KioskLog.write("[KioskMode] launchd-spawn detected (ppid=1) — self-relaunching via LaunchServices to escape window-server limbo")

        let appPath = Bundle.main.bundleURL.path
        let escaped = appPath.replacingOccurrences(of: "'", with: #"'\''"#)
        let pid = ProcessInfo.processInfo.processIdentifier
        // Wait for THIS process to exit before opening the new one
        // (otherwise LaunchServices may detect us as "already
        // running" and just activate the broken instance).
        let cmd = """
        ( for i in $(seq 1 20); do \
            kill -0 \(pid) 2>/dev/null || break; \
            sleep 0.5; \
          done; \
          open '\(escaped)' \
        ) >/dev/null 2>&1 &
        """
        let task = Process()
        task.executableURL = URL(fileURLWithPath: "/bin/sh")
        task.arguments = ["-c", cmd]
        try? task.run()

        // Terminate cleanly on a 1s delay. The shell helper above
        // will detect our exit and `open` the app, which routes
        // through LaunchServices into the user GUI session.
        DispatchQueue.main.asyncAfter(deadline: .now() + 1.0) {
            NSApplication.shared.terminate(nil)
        }
        return true
    }

    private static let relaunchMarkerURL: URL =
        URL(fileURLWithPath: NSTemporaryDirectory())
            .appendingPathComponent("KrevonPlayer.relaunched")

    /// Restore the presentation options that were active before `enter()`.
    /// Safe to call without a prior enter (no-op).
    static func exit() {
        guard let saved = savedOptions else { return }
        NSApp.presentationOptions = saved
        savedOptions = nil
        showCursor()
        NSLog("[KioskMode] exited — presentation options restored, cursor shown")
    }

    // MARK: - Cursor

    /// `NSCursor.hide()` is reference-counted; we use a flag to guarantee
    /// hide/show stay balanced even if `enter()` is called multiple times.
    private static var cursorHidden = false

    private static func hideCursor() {
        guard !cursorHidden else { return }
        NSCursor.hide()
        cursorHidden = true
    }

    private static func showCursor() {
        guard cursorHidden else { return }
        NSCursor.unhide()
        cursorHidden = false
    }

    /// Temporarily reveal the cursor while a UI surface that needs
    /// pointer interaction is presented (Settings sheet, NSOpenPanel,
    /// etc). Pair every call to `borrowCursor()` with `returnCursor()`
    /// — they're balanced, not idempotent. Safe to call when kiosk
    /// mode isn't active (no-op since the cursor is already shown).
    static func borrowCursor() {
        // No-op outside kiosk mode (cursor is already visible).
        guard cursorHidden else { return }
        NSCursor.unhide()
        cursorBorrowCount += 1
    }

    static func returnCursor() {
        guard cursorBorrowCount > 0 else { return }
        cursorBorrowCount -= 1
        // Only re-hide once all borrowers have returned. Lets nested
        // sheets (e.g. Settings → NSOpenPanel) interleave without
        // racing the cursor visibility.
        if cursorBorrowCount == 0 {
            NSCursor.hide()
        }
    }

    private static var cursorBorrowCount: Int = 0

    /// Make a window cover the entire screen with no chrome, sit above the
    /// menu bar level, and skip the slide-in animation that briefly shows
    /// the desktop.
    ///
    /// We don't use `toggleFullScreen()` because that uses macOS native
    /// fullscreen which moves us into a Spaces transition — exactly what
    /// we don't want for kiosk use.
    static func makeKioskWindow(_ window: NSWindow) {
        kioskWindow = window
        window.styleMask = [.borderless]
        window.level = .statusBar          // one above menu bar level
        window.isOpaque = true
        window.backgroundColor = .black
        window.collectionBehavior = [.fullScreenNone, .canJoinAllSpaces]
        window.animationBehavior = .none
        window.hasShadow = false

        // NSScreen.main returns the screen with key window focus —
        // can be nil at cold boot (login-item launch before any
        // window exists). NSScreen.screens.first is more reliable
        // for "any attached display." Fall back to a sane 1920×1080
        // frame at origin if even that's empty (e.g. headless boot)
        // so we never leave the window at SwiftUI's tiny default
        // and end up with an invisible-but-audible app.
        let frame: NSRect
        if let screen = NSScreen.main ?? NSScreen.screens.first {
            frame = screen.frame
        } else {
            NSLog("[KioskMode] WARNING: no NSScreen at kiosk-window setup — falling back to 1920x1080 origin frame")
            frame = NSRect(x: 0, y: 0, width: 1920, height: 1080)
        }
        window.setFrame(frame, display: true)
        KioskLog.write("[KioskMode] kiosk window sized to \(Int(frame.width))×\(Int(frame.height)) at (\(Int(frame.origin.x)), \(Int(frame.origin.y))) screensCount=\(NSScreen.screens.count) policy=\(NSApp.activationPolicy().rawValue)")

        // Login-item launches sometimes come up with .accessory or
        // .prohibited activation policy if SwiftUI hasn't fully
        // initialized the app's foreground state. Force .regular
        // explicitly so the system treats us as a normal foreground
        // app entitled to a visible window.
        if NSApp.activationPolicy() != .regular {
            NSLog("%@", "[KioskMode] forcing activation policy from \(NSApp.activationPolicy().rawValue) to .regular")
            NSApp.setActivationPolicy(.regular)
        }

        window.alphaValue = 1.0
        window.makeKeyAndOrderFront(nil)
        // orderFrontRegardless bypasses some macOS focus rules that
        // can keep an app's window behind everything else when
        // launched as a login item. Belt + suspenders alongside
        // makeKeyAndOrderFront.
        window.orderFrontRegardless()
        NSApp.activate(ignoringOtherApps: true)

        // Log the actual visible state a tick later so we can see
        // whether the window is real and sized correctly. If
        // isVisible is true but you still see nothing, the issue is
        // upstream of NSWindow (display sleep, Spaces, etc).
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.5) {
            KioskLog.write("[KioskMode] post-show 0.5s: isVisible=\(window.isVisible) isKey=\(window.isKeyWindow) frame=\(NSStringFromRect(window.frame)) alpha=\(window.alphaValue) level=\(window.level.rawValue) onActiveSpace=\(window.isOnActiveSpace) screensCount=\(NSScreen.screens.count) policy=\(NSApp.activationPolicy().rawValue)")
        }
        // Re-check at 5s and 15s — captures whether the broken state
        // is "never visible" or "visible briefly then hidden", and
        // whether display configuration becomes available later.
        DispatchQueue.main.asyncAfter(deadline: .now() + 5.0) {
            KioskLog.write("[KioskMode] post-show 5s:   isVisible=\(window.isVisible) isKey=\(window.isKeyWindow) frame=\(NSStringFromRect(window.frame)) screensCount=\(NSScreen.screens.count)")
        }
        DispatchQueue.main.asyncAfter(deadline: .now() + 15.0) {
            KioskLog.write("[KioskMode] post-show 15s:  isVisible=\(window.isVisible) isKey=\(window.isKeyWindow) frame=\(NSStringFromRect(window.frame)) screensCount=\(NSScreen.screens.count)")
            // Last-resort: if window is invisible at the 15s mark,
            // assume the boot-launch context wedged us. Try one more
            // makeKeyAndOrderFront + activate. Cheap; can't make it
            // worse.
            if !window.isVisible {
                KioskLog.write("[KioskMode] post-show 15s: window invisible, attempting recovery (orderFront + activate)")
                window.makeKeyAndOrderFront(nil)
                window.orderFrontRegardless()
                NSApp.activate(ignoringOtherApps: true)
            }
        }

        // Re-apply frame on display configuration changes (display
        // sleep wake, resolution change, monitor hot-plug). Without
        // this, an early-boot apply against fallback geometry stays
        // wrong even after the real display becomes available.
        observeScreenChanges(for: window)
    }

    /// The kiosk window, once styled — for stepAside.
    private static weak var kioskWindow: NSWindow?

    /// For channel add-ons (AddOns.swift): a window that another
    /// program puts up sits UNDER the kiosk window (.statusBar). Going
    /// fully transparent shows it without giving up being the active
    /// app — the remote's keys keep reaching Krevon (they arrive
    /// through local NSEvent monitors), so Channel Up still leaves.
    /// Re-activates shortly after, in case the other window took focus.
    /// `stepAside(false)` puts the kiosk window back; it does nothing
    /// when the window never stepped aside.
    @MainActor
    static func stepAside(_ aside: Bool) {
        guard let window = kioskWindow ?? NSApp.windows.first else { return }
        if aside {
            window.isOpaque = false
            window.alphaValue = 0
            window.ignoresMouseEvents = true
            for delay in [1.0, 3.0] {
                DispatchQueue.main.asyncAfter(deadline: .now() + delay) { [weak window] in
                    guard let window, window.alphaValue == 0 else { return }
                    NSApp.activate(ignoringOtherApps: true)
                    window.makeKey()
                }
            }
        } else if window.alphaValue < 1 {
            window.alphaValue = 1
            window.isOpaque = true
            window.ignoresMouseEvents = false
            window.orderFrontRegardless()
            NSApp.activate(ignoringOtherApps: true)
            window.makeKey()
        }
    }

    /// Watch for NSApplication.didChangeScreenParameters and re-snap
    /// the kiosk window to the (now-available) main screen. Called
    /// once from makeKioskWindow; idempotent — second call is no-op.
    private static var screenChangeObserver: Any?
    private static func observeScreenChanges(for window: NSWindow) {
        guard screenChangeObserver == nil else { return }
        screenChangeObserver = NotificationCenter.default.addObserver(
            forName: NSApplication.didChangeScreenParametersNotification,
            object: nil,
            queue: .main
        ) { [weak window] _ in
            guard let window = window else { return }
            if let screen = NSScreen.main ?? NSScreen.screens.first {
                window.setFrame(screen.frame, display: true)
                NSLog("%@", "[KioskMode] re-applied kiosk frame after screen change → \(Int(screen.frame.width))×\(Int(screen.frame.height))")
            }
        }
    }
}
