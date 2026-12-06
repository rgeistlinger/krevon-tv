//
//  KrevonPlayerApp.swift
//  KrevonPlayer
//

import SwiftUI

@main
struct KrevonPlayerApp: App {
    @NSApplicationDelegateAdaptor(AppDelegate.self) private var appDelegate

    var body: some Scene {
        WindowGroup {
            ContentView()
                .background(Color.black)
        }
        // Default title bar in windowed mode — gives us a draggable
        // chrome and the standard traffic-light controls so users can
        // move/resize the window naturally. KioskMode.makeKioskWindow
        // strips chrome via styleMask = [.borderless] at launch, so
        // kiosk mode is unaffected by re-enabling the title bar here.
        // No .frame(minWidth/minHeight) and no .windowResizability —
        // both fought KioskMode.makeKioskWindow's setFrame(screen.frame).
        // SwiftUI would recompute content size after our setFrame and
        // squish the window back to 800x600, producing a "windowed
        // kiosk" — borderless but tiny in the corner of the screen.
        // Letting the system manage size gives our setFrame the final
        // word in kiosk mode and a sensible default in windowed mode.
        .commands {
            // Replace the default "Preferences..." item that SwiftUI
            // would otherwise wire to a no-op handler. Bound to ⌘,
            // the macOS-standard shortcut. Posts the same notification
            // ContentView listens for, so menu and keyboard go through
            // one path. Kiosk mode hides the menu bar, but the
            // keyboard shortcut still works there because AppDelegate
            // also installs an NSEvent monitor as a backup.
            CommandGroup(replacing: .appSettings) {
                Button("Settings…") {
                    NotificationCenter.default.post(name: .openSettingsRequested, object: nil)
                }
                .keyboardShortcut(",", modifiers: [.command])
            }
        }
    }
}
