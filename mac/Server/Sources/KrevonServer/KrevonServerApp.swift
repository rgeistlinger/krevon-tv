//
//  KrevonServerApp.swift
//  Krevon Server
//
//  A menu-bar app (no Dock icon): the server starts with the app, and
//  the menu says how it is, opens the portal, picks the media folder
//  and holds the app's two switches.
//

import AppKit
import SwiftUI

@main
struct KrevonServerApp: App {

    @NSApplicationDelegateAdaptor(AppDelegate.self) private var delegate
    @StateObject private var server = AppDelegate.server
    @StateObject private var settings = Settings.shared

    var body: some Scene {
        MenuBarExtra {
            MenuContent(server: server, settings: settings)
        } label: {
            Image(systemName: server.state == .running ? "tv.fill" : "tv")
        }
    }
}

@MainActor
final class AppDelegate: NSObject, NSApplicationDelegate {

    static let server = ServerSupervisor()

    func applicationDidFinishLaunching(_ notification: Notification) {
        let settings = Settings.shared
        LoginItem.sync(settings.startAtLogin)
        KeepAwake.shared.set(settings.keepAwake)
        if !settings.askedForMediaFolder && settings.mediaFolder == nil {
            settings.askedForMediaFolder = true
            MediaFolder.choose(settings: settings, firstTime: true)
        }
        Self.server.start()
    }

    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        // Let the server finish what it's writing before the app goes.
        Self.server.stop {
            KeepAwake.shared.set(false)
            NSApp.reply(toApplicationShouldTerminate: true)
        }
        return .terminateLater
    }
}

struct MenuContent: View {

    @ObservedObject var server: ServerSupervisor
    @ObservedObject var settings: Settings

    var body: some View {
        Text(statusLine)
        if server.state == .running {
            Text(verbatim: "Port \(server.port)")  // verbatim: a port is not a quantity ("Port 7,979")
        }
        Divider()
        // Always enabled: a menu-bar menu does not reliably refresh a
        // button's disabled state when the server's state changes, so Open
        // Krevon stayed greyed out after the server had started (build 26,
        // screenshot for the setup page). Until the server answers, it beeps.
        Button(server.needsSetup ? "Set Up Krevon…" : "Open Krevon") {
            if server.state == .running {
                NSWorkspace.shared.open(server.portalURL)
            } else {
                NSSound.beep()
            }
        }
        Divider()
        Button("Media Folder: \(mediaFolderName)…") {
            MediaFolder.choose(settings: settings, firstTime: false)
        }
        Toggle("Start at Login", isOn: $settings.startAtLogin)
        Toggle("Keep This Mac Awake", isOn: $settings.keepAwake)
        Divider()
        Button("Show Log") {
            NSWorkspace.shared.activateFileViewerSelecting([Places.log])
        }
        Button("Restart Server") { server.restart() }
        Divider()
        Button("Quit Krevon Server") { NSApp.terminate(nil) }
            .keyboardShortcut("q")
    }

    private var statusLine: String {
        switch server.state {
        case .stopped: return "Krevon Server is stopped"
        case .starting: return "Krevon Server is starting…"
        case .running: return server.needsSetup ? "Krevon Server needs setting up" : "Krevon Server is running"
        case .waiting(let why): return why
        }
    }

    private var mediaFolderName: String {
        guard let path = settings.mediaFolder else { return "not chosen" }
        return (path as NSString).lastPathComponent
    }
}

@MainActor
enum MediaFolder {

    /// Ask for the folder the media folders are in. A change restarts the
    /// server so it sees the new folder.
    static func choose(settings: Settings, firstTime: Bool) {
        NSApp.activate()
        let panel = NSOpenPanel()
        panel.canChooseDirectories = true
        panel.canChooseFiles = false
        panel.allowsMultipleSelection = false
        panel.prompt = "Choose"
        panel.message = firstTime
            ? "Choose the folder your TV shows, movies, commercials and bumps are in. Setup lets you say which of its folders is which."
            : "Choose the folder your TV shows, movies, commercials and bumps are in."
        if let current = settings.mediaFolder {
            panel.directoryURL = URL(fileURLWithPath: current)
        }
        guard panel.runModal() == .OK, let url = panel.url else { return }
        let changed = settings.mediaFolder != url.path
        settings.mediaFolder = url.path
        if changed && !firstTime {
            AppDelegate.server.restart()
        }
    }
}
