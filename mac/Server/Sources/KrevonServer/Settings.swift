//
//  Settings.swift
//  Krevon Server
//
//  The app's own few choices, kept in its defaults: the media folder,
//  starting at login and keeping the Mac awake. Everything about the
//  server itself is the server's, set in the portal.
//

import Foundation

@MainActor
final class Settings: ObservableObject {

    static let shared = Settings()

    private let defaults = UserDefaults.standard

    /// The folder the media folders are in (KREVON_MEDIA_ROOT): the setup
    /// wizard offers its subfolders for TV shows, movies, commercials...
    @Published var mediaFolder: String? {
        didSet { defaults.set(mediaFolder, forKey: "mediaFolder") }
    }

    @Published var startAtLogin: Bool {
        didSet {
            defaults.set(startAtLogin, forKey: "startAtLogin")
            LoginItem.sync(startAtLogin)
        }
    }

    /// A server that sleeps is a TV that stops: on by default.
    @Published var keepAwake: Bool {
        didSet {
            defaults.set(keepAwake, forKey: "keepAwake")
            KeepAwake.shared.set(keepAwake)
        }
    }

    /// True once the owner has been asked for the media folder.
    var askedForMediaFolder: Bool {
        get { defaults.bool(forKey: "askedForMediaFolder") }
        set { defaults.set(newValue, forKey: "askedForMediaFolder") }
    }

    private init() {
        defaults.register(defaults: ["startAtLogin": true, "keepAwake": true])
        mediaFolder = defaults.string(forKey: "mediaFolder")
        startAtLogin = defaults.bool(forKey: "startAtLogin")
        keepAwake = defaults.bool(forKey: "keepAwake")
    }
}
