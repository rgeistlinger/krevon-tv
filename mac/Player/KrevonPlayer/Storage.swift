//
//  Storage.swift
//  KrevonPlayer
//
//  Central filesystem layout for the player. All paths live under
//  ~/Library/Application Support/KrevonPlayer/ so they survive app
//  updates, are easy to find in Finder for debugging, and don't
//  litter the user's home directory.
//
//  Mirrors the Python player's `runtime/` layout for mental parity:
//
//      ~/Library/Application Support/KrevonPlayer/
//      ├── settings.json          (master_url, port, bonjour name, etc)
//      ├── confs/                 (synced station configs from master)
//      └── runtime/
//          ├── krevon_fluid.db      (synced read-only mirror of master DB)
//          ├── signoff.mp4        (synced runtime asset)
//          ├── standby.png        (synced runtime asset)
//          └── ...                (other runtime assets)
//
//  Bootstrap is idempotent — calling `Storage.ensureDirectories()`
//  twice does nothing on the second call. First call creates the tree.
//

import Foundation

enum Storage {

    // MARK: - Roots

    /// `~/Library/Application Support/KrevonPlayer/` — the per-user data
    /// directory. macOS guarantees this exists for the bundle if we
    /// pass `create: true`, but we still avoid `try!`: under a future
    /// sandboxed build (or weird permission corner cases) the call
    /// could fail and crashing on a path lookup is over-reaction.
    /// Cached so we resolve + log the fallback message at most once.
    private static let cachedRoot: URL = {
        // An Apple TV app keeps its data in Caches (tvOS gives an app no
        // other lasting local storage; the system may clear it, and the
        // next sync from the master fills it again).
        #if os(tvOS)
        let place: FileManager.SearchPathDirectory = .cachesDirectory
        #else
        let place: FileManager.SearchPathDirectory = .applicationSupportDirectory
        #endif
        if let appSupport = try? FileManager.default.url(
            for: place,
            in: .userDomainMask,
            appropriateFor: nil,
            create: true
        ) {
            return appSupport.appendingPathComponent("KrevonPlayer", isDirectory: true)
        }
        #if os(macOS)
        // Fallback: ~/KrevonPlayer. Not where macOS conventions say data
        // should live, but at least the app keeps running and the user
        // can find the files. Surfaced in the log so it's debuggable.
        let home = FileManager.default.homeDirectoryForCurrentUser
        #else
        let home = FileManager.default.temporaryDirectory
        #endif
        let fallback = home.appendingPathComponent("KrevonPlayer", isDirectory: true)
        NSLog("%@", "[Storage] WARNING: Application Support unavailable, falling back to \(fallback.path)")
        return fallback
    }()

    static var root: URL { cachedRoot }

    /// `~/Library/Application Support/KrevonPlayer/confs/` — synced
    /// station configs. Mirror of the master's `confs/` (minus the
    /// master's own main_config.json — the player has its own settings).
    static var confsDir: URL {
        root.appendingPathComponent("confs", isDirectory: true)
    }

    /// `~/Library/Application Support/KrevonPlayer/runtime/` — synced
    /// runtime assets + the local DB mirror. Same role as the Python
    /// player's `runtime/`.
    static var runtimeDir: URL {
        root.appendingPathComponent("runtime", isDirectory: true)
    }

    // (hlsDir property removed 2026-04-29 with the per-player
    // ScreenCaptureKit livetv. New master-side broadcaster owns its
    // own runtime/livetv/ tree on master; players don't host HLS.)

    // MARK: - Specific files

    /// `~/Library/Application Support/KrevonPlayer/settings.json` — the
    /// player's own config (master URL, port, bonjour name, etc).
    /// Equivalent to the Python player's `confs/main_config.json` but
    /// stored centrally rather than alongside synced station configs.
    static var settingsFile: URL {
        root.appendingPathComponent("settings.json", isDirectory: false)
    }

    /// `~/Library/Application Support/KrevonPlayer/runtime/krevon_fluid.db`
    /// — the local synced DB. Read-only from the player's perspective;
    /// writes go to master via HTTP forwarding.
    static var databaseFile: URL {
        runtimeDir.appendingPathComponent("krevon_fluid.db", isDirectory: false)
    }

    /// `~/Library/Application Support/KrevonPlayer/state.json` — runtime
    /// state that should persist across app restarts (currently just
    /// the last-tuned channel so the player resumes where it was, like
    /// a real TV). Distinct from settings.json (user config) — this is
    /// machine-state, not preferences.
    static var stateFile: URL {
        root.appendingPathComponent("state.json", isDirectory: false)
    }

    /// `~/Library/Application Support/KrevonPlayer/pending_finalizes.json`
    /// — PPV finalize-watch calls that failed to reach master at end-of-
    /// watch (master unreachable). Drained on app start and after each
    /// successful finalize so credit refunds eventually land. Mac-side
    /// equivalent of Linux's `ppv_pending_finalizes` SQLite table.
    static var pendingFinalizesFile: URL {
        root.appendingPathComponent("pending_finalizes.json", isDirectory: false)
    }

    /// `~/Library/Application Support/KrevonPlayer/master_pairing.json`
    /// — this TV's pairing with its Krevon server (token, the server
    /// URL it belongs to, player id). Its own 0600 file, NOT a field
    /// in settings.json: settings get shared and backed up, the token
    /// must not travel with them (2026-11-28). See MasterPairing.swift.
    static var masterPairingFile: URL {
        root.appendingPathComponent("master_pairing.json", isDirectory: false)
    }

    // MARK: - Bootstrap

    /// Create the directory tree if it doesn't exist. Safe to call
    /// repeatedly. Logs (NSLog) the root path on first creation so
    /// it's visible in Console for debugging.
    static func ensureDirectories() throws {
        let fm = FileManager.default
        let alreadyExisted = fm.fileExists(atPath: root.path)

        for dir in [root, confsDir, runtimeDir] {
            try fm.createDirectory(at: dir, withIntermediateDirectories: true)
        }

        // runtime/ppv_tmdb_cache/ was created by every build up to
        // 1.1.15 for a sync category that no longer exists (nothing
        // ever read it). Take the leftover folder away.
        try? fm.removeItem(
            at: runtimeDir.appendingPathComponent("ppv_tmdb_cache", isDirectory: true))

        if !alreadyExisted {
            NSLog("%@", "[Storage] initialized data directory at \(root.path)")
        }
    }

    /// True when settings.json doesn't exist yet — computed live
    /// from disk. Most callers want `bootIsFirstRun` (below) so the
    /// answer doesn't flip mid-launch when SettingsStore writes its
    /// default file.
    static var isFirstRun: Bool {
        !FileManager.default.fileExists(atPath: settingsFile.path)
    }

    /// True iff settings.json was missing AT APP LAUNCH. Captured
    /// once on first read and frozen for the rest of the process.
    ///
    /// Why this exists: `SettingsStore.init` writes a default
    /// settings.json on first access of `SettingsStore.shared`.
    /// Anything in `applicationDidFinishLaunching` that touches the
    /// store (e.g. `refreshMediaCredentialsIfNeeded`) materializes
    /// the file before `ContentView.onAppear` ever runs — so a
    /// later `Storage.isFirstRun` check would return false on a
    /// genuinely-fresh install and the wizard would never auto-
    /// present. AppDelegate seeds this property at the top of
    /// `applicationDidFinishLaunching` BEFORE touching the store;
    /// every later first-run gate uses `bootIsFirstRun`.
    static let bootIsFirstRun: Bool = {
        !FileManager.default.fileExists(atPath: settingsFile.path)
    }()

    // MARK: - Content path resolution

    enum ContentResolutionError: Error, CustomStringConvertible {
        case notACatalogPath(String)
        case noMasterURL

        var description: String {
            switch self {
            case .notACatalogPath(let p):
                return "Path '\(p)' could not be resolved into a master HTTP URL."
            case .noMasterURL:
                return "No master URL configured. Open Settings and set a master URL " +
                    "(e.g. http://192.168.1.10:7979), or run the first-run wizard."
            }
        }
    }

    /// Translate a master-relative content path (as stored in the Krevon
    /// DB) into a URL playable by mpv / libretro / our HTTP fetchers.
    ///
    /// `runtime/...` paths reference the synced runtime asset tree on
    /// disk (standby.png, signoff.mp4 etc) and resolve to local file
    /// URLs. Everything else resolves to an HTTP URL pointing at
    /// master's /media/stream/{path:path} endpoint. NFS/SMB mount
    /// mode was retired 2026-04-29 — this is now the only path.
    ///
    /// Throws `ContentResolutionError` with a human-readable message
    /// when the path can't be resolved — surface to logs/UI.
    static func resolveContentPath(_ masterPath: String) throws -> URL {
        let trimmed = masterPath.trimmingCharacters(in: .whitespacesAndNewlines)

        // `runtime/...` paths reference the synced runtime asset tree
        // (standby.png, signoff.mp4, off_air_pattern.mp4, etc). These
        // live under our own Application Support, not on master, so
        // resolve directly to a file URL.
        if trimmed.hasPrefix("runtime/") {
            let rel = String(trimmed.dropFirst("runtime/".count))
            return Storage.runtimeDir.appendingPathComponent(rel)
        }

        // Master-Direct Streaming — resolve to an http(s) URL pointing
        // at master's /media/stream/{path} endpoint. mpv + libretro
        // consume URLs directly (libretro via the in-process HTTP-fetch
        // + cache layer).
        let settings = SettingsStore.shared.current
        return try resolveAsHTTP(trimmed, settings: settings)
    }

    /// HTTP-mode path resolution. Translates a master-relative path
    /// into an http(s) URL pointing at master's
    /// /media/stream/{path:path} endpoint. Path normalization is
    /// LIGHT — strip the catalog/ or media/ prefix; let master's
    /// resolve_library_path handle the rest (it already knows about
    /// library_roots, the media/ wire form, the lowercase symlinks,
    /// and cross-category navigation).
    ///
    /// We percent-encode each path segment individually so spaces +
    /// special chars in filenames work (a SNES ROM like
    /// "Star Trek - Deep Space Nine - Crossroads of Time.zip" needs
    /// every word boundary encoded).
    private static func resolveAsHTTP(_ trimmed: String, settings: Settings) throws -> URL {
        guard let masterURL = settings.masterURL,
              let baseURL = URL(string: masterURL) else {
            throw ContentResolutionError.noMasterURL
        }
        // Pass the path through verbatim — master's
        // media_path.resolve_library_path() recognizes BOTH the
        // canonical "media/<root>/..." form AND the "/app/media/..."
        // container realpath form, then maps either to the master's
        // library_roots[<root>] absolute path. Stripping prefixes on
        // the player side broke that lookup (master saw "shows/..."
        // without a "media/" prefix and bailed → 404).
        //
        // Legacy "catalog/..." prefixed paths (pre-universal-library)
        // get translated to "media/..." form here so master's resolver
        // works; that lets HTTP mode work for both schedulers.
        var rel = trimmed
        if rel.hasPrefix("catalog/") {
            rel = "media/" + String(rel.dropFirst("catalog/".count))
        }
        // Percent-encode each segment so spaces + Unicode survive.
        let segments = rel.split(separator: "/", omittingEmptySubsequences: true).map { seg -> String in
            String(seg).addingPercentEncoding(withAllowedCharacters: .urlPathAllowed)
                ?? String(seg)
        }
        let path = "/media/stream/" + segments.joined(separator: "/")
        guard let url = URL(string: baseURL.absoluteString + path) else {
            throw ContentResolutionError.notACatalogPath(trimmed)
        }
        return url
    }
}
