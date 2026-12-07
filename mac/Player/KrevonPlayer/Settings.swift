//
//  Settings.swift
//  KrevonPlayer
//
//  The player's own configuration (NOT station configs — those come
//  from master). Persisted as JSON at `Storage.settingsFile`. Same
//  conceptual shape as the Python player's `confs/main_config.json`
//  so anyone familiar with the Linux player can read it instantly.
//
//  Schema (settings.json):
//      {
//          "serverPort":     7978,                            // HTTP port we listen on (7979 before 2026-11-30)
//          "bonjourName":    "M4 MBP Test",                   // friendly name advertised over mDNS
//          "bonjourEnabled": true,                            // advertise discoverably?
//          "masterURL":      "http://192.168.1.10:7979",     // Krevon headless master (null until set)
//          "cachedMediaSecret": "<X-Krevon-Media-Auth value>"   // pulled from master at launch
//      }
//
//  All library media (movies, shows, music, PPV, ROMs) streams from
//  master via /media/stream/<path>. NFS-mode + per-category
//  contentMappings was retired 2026-04-29 — the player no longer
//  resolves any path to local disk except runtime/* assets.
//  Resolver lives in `Storage.resolveContentPath(_:)`.
//
//  Mutations go through `SettingsStore.update { ... }` so the file
//  write happens atomically and the @Observable change ripples to
//  any SwiftUI views bound to it.
//

import Foundation
import Observation

/// Pure-data model. Persistence lives in `SettingsStore`; this struct
/// just describes the shape on disk. Custom `Encodable` so Optional
/// fields serialize as explicit `null` rather than being omitted —
/// keeps the JSON discoverable for hand-editing.
struct Settings: Equatable {
    var serverPort: Int = 7978          // a new install: the players' port
    var bonjourName: String = DeviceName.current.isEmpty ? "Krevon Player" : DeviceName.current
    var bonjourEnabled: Bool = true
    var masterURL: String? = nil

    /// Auto-launch at login. When true, AppDelegate registers with
    /// SMAppService at boot so macOS spawns the app whenever the user
    /// logs in (i.e. when the Mac mini powers on and auto-logs the
    /// player user). Default true since an installed KrevonPlayer on a
    /// dedicated TV-attached Mac should come up automatically; users
    /// can flip off in Settings for ad-hoc / dev installs.
    var launchAtLogin: Bool = false

    /// Kiosk mode toggle. When true, the app hides the menu bar +
    /// dock + cursor and disables process switching at launch — the
    /// "this Mac is a TV" mode. Defaults to true so an installed app
    /// behaves like a TV out of the box; users can flip it off via
    /// Settings to use the player in a regular window (useful for
    /// dev or for occasional debug). DEBUG builds still honor the
    /// `-kiosk` launch arg as an override path.
    var kioskMode: Bool = false

    /// First-Run Wizard project marker (decision 5 — strict-on-marker).
    /// True iff the wizard (SwiftUI or browser) has completed at least
    /// once. Two different defaults intentionally:
    ///   * Struct default = `false` — applied when SettingsStore.init
    ///     creates a brand-new `Settings()` because settings.json
    ///     doesn't exist yet (genuine fresh install). The wizard
    ///     needs `setupComplete=false` so SetupRoutes' /setup/save
    ///     accepts the POST and Bonjour advertises setup_required.
    ///   * Decode default = `true` (see decoder below) — applied
    ///     when settings.json exists but predates this field.
    ///     Treats those existing rigs as "already configured" so
    ///     an upgrade doesn't kick the user back into the wizard.
    var setupComplete: Bool = false

    /// One-time PIN required by /system/setup/save before the master
    /// URL can be claimed via the web wizard. Closes the review P1-03
    /// pre-setup auth bypass: previously any device on the LAN could
    /// race to claim a freshly-installed Mac mini before its operator
    /// reached it. Generated at server start when setupComplete=false
    /// and setupClaimToken=nil. Written to the system log only (never
    /// the served log file): Console.app or `log show`. Cleared on successful
    /// claim.
    /// Nil after setup completes; nil before first server boot. Six
    /// numeric digits — short enough to type, long enough to make
    /// brute force impractical against the rate limiter.
    var setupClaimToken: String? = nil

    /// System-Setup wizard marker. Distinct from `setupComplete`,
    /// which gates "the player has its master URL configured." This
    /// gates "the player has been through the permissions / remote /
    /// emulator-cores prep wizard." We split them so a player that
    /// upgraded mid-rebrand and still has setupComplete=true gets
    /// nudged through System Setup the next time it launches —
    /// without that, an upgraded player would silently lack the
    /// permissions or cores its newer features need.
    ///
    /// True iff the System Setup wizard finished at least once.
    /// Empty/older settings.json files default to false so existing
    /// rigs DO get walked through the new wizard the first time
    /// they pick up a build that includes it.
    var systemSetupCompleted: Bool = false

    /// Per-player channel hide list. Channels in this set are:
    ///   * Skipped by tune-up / tune-down navigation
    ///   * Filtered out of the channel guide rendered in the WKWebView
    ///   * Still reachable by direct digit tune (so an admin /
    ///     debugger can poke them without re-enabling)
    /// Doesn't change anything master-side — different players can
    /// hide different channels independently.
    /// Stored as a sorted array on disk; converted to Set in memory
    /// for O(1) membership checks.
    var disabledChannels: [Int] = []

    /// Channel-lock PIN — a SEPARATE PIN from the adult-PIN (decided
    /// 2026-05-15). Empty = no gate (config is open, back-compat).
    /// When set, changing the per-box channel hide list (Settings →
    /// Channels on-TV, or the Player Channels portal page) requires
    /// this PIN, so a kid can't un-hide a channel an adult hid. It
    /// does NOT gate tuning — hidden channels are flat-out blocked
    /// from tuning regardless; this only protects the CONFIG surface.
    var channelLockPin: String = ""

    /// How many of SettingsStore's one-time migrations this file has
    /// been through. Persisted so each migration runs exactly once —
    /// a later choice by the user (e.g. hiding a channel again) is
    /// never undone. Fresh installs start at the latest version (no
    /// old state to migrate); a settings.json without the key is 0.
    var migrationVersion: Int = Settings.latestMigrationVersion
    static let latestMigrationVersion = 2

    /// On-TV Settings → Playback. When true, the player auto-enables
    /// subtitles on every tune-in (for content that has a sub track)
    /// instead of the default subs-OFF behavior. Per-box. Read by
    /// VideoPlayer when it resets the sticky-subs state on channel
    /// change. Default false — subs stay off unless the viewer opts
    /// in, matching the design that subtitles shouldn't auto-pop.
    var subtitlesDefaultOn: Bool = false

    /// On-TV Settings → Software Update. When true (the default), an
    /// update the server offers is installed by itself between 3 and 5
    /// AM, the Mac's clock, and Krevon restarts (2026-11-30: "we should
    /// probably make mac install on its own at night like this too").
    /// Off: updates wait for OK, as before.
    var installUpdatesAtNight: Bool = true

    /// On-TV Settings → Software Update → Server update notices. When
    /// the server this Mac plays from has a newer Krevon available, the
    /// Guide and Settings show a notice until it is dismissed (once per
    /// version; ServerUpdateNotice.swift, 2026-11-30). Off: never shown.
    var serverUpdateNotices: Bool = true

    /// Cached shared secret pulled from master's
    /// /system/credentials/media. Sent in X-Krevon-Media-Auth on every
    /// HTTP media request (and as an mpv http-header-fields option so
    /// mpv passes it on Range requests). Refreshed lazily — if a 401
    /// comes back from a /media/stream/* request, the player re-pulls
    /// + retries.
    var cachedMediaSecret: String = ""

    /// The master_url that issued ``cachedMediaSecret``. Recorded so a
    /// player pointed at a NEW master (e.g. its old master died and
    /// got replaced) discards the now-wrong cached secret instead of
    /// using it indefinitely against the new master and 401-ing every
    /// /media/stream/* request with no UI signal pointing at the
    /// cause. Two-line cache file format on Linux; this Swift field
    /// is the same idea bound to settings.json.
    ///
    /// Empty string means "unbound" — either pre-binding-feature
    /// settings.json that predates this field, or a wizard save that
    /// hasn't yet run a successful refresh. Treated as
    /// "secret-cannot-be-trusted-across-master-change" by the launch
    /// refresh path.
    var cachedMediaSecretBoundMasterURL: String = ""

    /// Cosmetic / safety: trim whitespace; drop trailing slashes from
    /// URLs and content paths so equality checks and resolution behave
    /// predictably.
    func normalized() -> Settings {
        var copy = self
        copy.bonjourName = bonjourName.trimmingCharacters(in: .whitespacesAndNewlines)
        if let url = masterURL?.trimmingCharacters(in: .whitespacesAndNewlines), !url.isEmpty {
            copy.masterURL = url.hasSuffix("/") ? String(url.dropLast()) : url
        } else {
            copy.masterURL = nil
        }
        return copy
    }
}

extension Settings: Codable {
    private enum CodingKeys: String, CodingKey {
        case serverPort, bonjourName, bonjourEnabled, masterURL, launchAtLogin, kioskMode, cachedMediaSecret, cachedMediaSecretBoundMasterURL, setupComplete, setupClaimToken, systemSetupCompleted, disabledChannels, subtitlesDefaultOn, channelLockPin, migrationVersion, installUpdatesAtNight, serverUpdateNotices
    }

    /// Custom encode so `masterURL: nil` shows as `"masterURL": null`
    /// (default Codable behavior would omit the key entirely, hiding
    /// the schema from anyone hand-reading settings.json).
    func encode(to encoder: Encoder) throws {
        var c = encoder.container(keyedBy: CodingKeys.self)
        try c.encode(serverPort, forKey: .serverPort)
        try c.encode(bonjourName, forKey: .bonjourName)
        try c.encode(bonjourEnabled, forKey: .bonjourEnabled)
        // encodeIfPresent skips nil; we want nil → null explicitly.
        if let url = masterURL {
            try c.encode(url, forKey: .masterURL)
        } else {
            try c.encodeNil(forKey: .masterURL)
        }
        try c.encode(launchAtLogin, forKey: .launchAtLogin)
        try c.encode(kioskMode, forKey: .kioskMode)
        try c.encode(cachedMediaSecret, forKey: .cachedMediaSecret)
        try c.encode(cachedMediaSecretBoundMasterURL, forKey: .cachedMediaSecretBoundMasterURL)
        try c.encode(setupComplete, forKey: .setupComplete)
        // setupClaimToken: encode nil-as-null so settings.json reflects
        // the consumed-after-setup state explicitly.
        if let t = setupClaimToken {
            try c.encode(t, forKey: .setupClaimToken)
        } else {
            try c.encodeNil(forKey: .setupClaimToken)
        }
        try c.encode(systemSetupCompleted, forKey: .systemSetupCompleted)
        // Encode sorted so settings.json diffs are deterministic.
        try c.encode(disabledChannels.sorted(), forKey: .disabledChannels)
        try c.encode(subtitlesDefaultOn, forKey: .subtitlesDefaultOn)
        try c.encode(installUpdatesAtNight, forKey: .installUpdatesAtNight)
        try c.encode(serverUpdateNotices, forKey: .serverUpdateNotices)
        try c.encode(channelLockPin, forKey: .channelLockPin)
        try c.encode(migrationVersion, forKey: .migrationVersion)
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        // A settings file without the port is a Mac set up before the
        // players moved to 7978 (2026-11-30): it stays where it was.
        self.serverPort = try c.decodeIfPresent(Int.self, forKey: .serverPort) ?? 7979
        self.bonjourName = try c.decodeIfPresent(String.self, forKey: .bonjourName)
            ?? (DeviceName.current.isEmpty ? "Krevon Player" : DeviceName.current)
        self.bonjourEnabled = try c.decodeIfPresent(Bool.self, forKey: .bonjourEnabled) ?? true
        self.masterURL = try c.decodeIfPresent(String.self, forKey: .masterURL)
        self.launchAtLogin = try c.decodeIfPresent(Bool.self, forKey: .launchAtLogin) ?? false
        self.kioskMode = try c.decodeIfPresent(Bool.self, forKey: .kioskMode) ?? false
        self.cachedMediaSecret = try c.decodeIfPresent(String.self, forKey: .cachedMediaSecret) ?? ""
        self.cachedMediaSecretBoundMasterURL = try c.decodeIfPresent(String.self, forKey: .cachedMediaSecretBoundMasterURL) ?? ""
        // Default `true` for back-compat: existing settings.json files
        // that predate this field belong to fully-configured players —
        // we don't want to kick them into setup mode on upgrade. Truly
        // fresh installs (no settings.json) take the Storage.isFirstRun
        // path and the wizard writes `true` on completion.
        self.setupComplete = try c.decodeIfPresent(Bool.self, forKey: .setupComplete) ?? true
        // setupClaimToken: nil if absent (older settings.json), nil if
        // setup already completed and the token was consumed. Server
        // start regenerates one when setupComplete=false and this is nil.
        self.setupClaimToken = try c.decodeIfPresent(String.self, forKey: .setupClaimToken)
        // Default `false` (NOT true like setupComplete): existing
        // settings.json files predate the System Setup wizard, so
        // we DO want them walked through it on next launch — the
        // permissions / cores / remote steps need to happen even
        // for already-configured upgrades. The cost is one extra
        // sheet on first launch after upgrade; the value is a
        // properly-permissioned player with cores in place.
        self.systemSetupCompleted = try c.decodeIfPresent(Bool.self, forKey: .systemSetupCompleted) ?? false
        let raw = try c.decodeIfPresent([Int].self, forKey: .disabledChannels) ?? []
        // Dedup + sort on decode to normalize hand-edited settings.json
        // and preserve a stable round-trip.
        self.disabledChannels = Array(Set(raw)).sorted()
        self.subtitlesDefaultOn = try c.decodeIfPresent(Bool.self, forKey: .subtitlesDefaultOn) ?? false
        self.installUpdatesAtNight = try c.decodeIfPresent(Bool.self, forKey: .installUpdatesAtNight) ?? true
        self.serverUpdateNotices = try c.decodeIfPresent(Bool.self, forKey: .serverUpdateNotices) ?? true
        self.channelLockPin = try c.decodeIfPresent(String.self, forKey: .channelLockPin) ?? ""
        // Absent = a file from before migrations existed: run them all.
        self.migrationVersion = try c.decodeIfPresent(Int.self, forKey: .migrationVersion) ?? 0
    }
}

/// Singleton-ish observable store. Loads settings from disk at app
/// start, writes back atomically on mutation. Use the `shared` instance
/// from anywhere; bind `.current` in SwiftUI views via @Bindable.
@Observable
final class SettingsStore {
    static let shared = SettingsStore()

    /// The current settings. Mutated only via `update(_:)` — direct
    /// assignment would skip the persistence write.
    private(set) var current: Settings

    private let encoder: JSONEncoder = {
        let e = JSONEncoder()
        e.outputFormatting = [.prettyPrinted, .sortedKeys]
        return e
    }()

    private let decoder = JSONDecoder()

    private init() {
        // Best-effort load. If the file doesn't exist yet (first run)
        // or fails to decode (corrupted), fall back to defaults and
        // overwrite with a clean copy on next save.
        if let data = try? Data(contentsOf: Storage.settingsFile),
           let loaded = try? JSONDecoder().decode(Settings.self, from: data) {
            self.current = Self.migrated(loaded.normalized())
            NSLog("%@", "[Settings] loaded from \(Storage.settingsFile.path)")
        } else {
            self.current = Settings().normalized()
            NSLog("[Settings] no settings.json yet — using defaults")
        }
        // Always re-save: brings on-disk shape forward when the schema
        // gains new fields, and creates the file on first run. Atomic
        // write so partial schema can't appear.
        try? save()
    }

    /// One-time migrations of a loaded settings.json, oldest first.
    /// Each bumps `migrationVersion`; the re-save in init persists it,
    /// so none runs twice.
    private static func migrated(_ loaded: Settings) -> Settings {
        var s = loaded
        if s.migrationVersion < 1 {
            // 2026-11-28: the DVD channel (ch 5) was removed and TV
            // Shows moved from 96 to 5. Boxes that hid the DVD channel
            // would now hide TV Shows, so drop 5 from the hide list
            // once. Hiding 5 again later is respected.
            if s.disabledChannels.contains(5) {
                s.disabledChannels.removeAll { $0 == 5 }
                NSLog("[Settings] migration 1: un-hid channel 5 (was the DVD channel, now TV Shows)")
            }
            s.migrationVersion = 1
        }
        if s.migrationVersion < 2 {
            // Nothing to do: the setting this used to clear was removed the same day (2026-11-28).
            s.migrationVersion = 2
        }
        return s
    }

    /// Apply a mutation, normalize, persist. Throws if the file write
    /// fails (e.g. disk full, permission denied) — caller decides
    /// whether to surface to UI.
    func update(_ mutate: (inout Settings) -> Void) throws {
        var draft = current
        mutate(&draft)
        let normalized = draft.normalized()
        guard normalized != current else { return }
        current = normalized
        try save()
    }

    /// Atomic write: write to a temp file, then rename into place.
    /// Prevents a power-loss-mid-write from corrupting settings.json.
    /// Permissions clamped to 0600 (owner read/write only) so other
    /// users on a shared Mac can't read this box's masterURL or any
    /// auth token we might add to settings later. Best-effort —
    /// chmod failure is logged but not fatal (the data is written).
    private func save() throws {
        let data = try encoder.encode(current)
        try data.write(to: Storage.settingsFile, options: .atomic)
        do {
            try FileManager.default.setAttributes(
                [.posixPermissions: 0o600],
                ofItemAtPath: Storage.settingsFile.path
            )
        } catch {
            NSLog("%@", "[Settings] WARNING: chmod 600 on settings.json failed: \(error)")
        }
        NSLog("%@", "[Settings] saved to \(Storage.settingsFile.path)")
    }
}
