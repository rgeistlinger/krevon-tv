// LibretroCore.swift
//
// M-LR-1 skeleton: dlopen a libretro core, resolve its entry-point
// function pointers, install a minimum-viable environment callback,
// and log core info. No game loading, no rendering, no audio, no
// input yet — those are M-LR-2 through M-LR-4. Integration into
// PlaybackController happens in M-LR-5.
//
// Why a singleton: there is exactly one running core per KrevonPlayer
// process. Tuning between emulator channels means unload + reload,
// not multiple concurrent cores.
//
// Apple-platform note: RETRO_CALLCONV is empty on macOS (no
// __cdecl), so the imported typedefs map cleanly to Swift
// @convention(c) function types.

import Foundation
import CommonCrypto
import Vapor  // for Content conformance on SaveStateSummary

// MARK: - C function-type aliases for dlsym
//
// The libretro typedefs in libretro.h give us *callback* types
// (retro_environment_t etc.). The frontend-side entry points are
// declared as plain `RETRO_API <ret> retro_<name>(...)` with no
// typedef, so we have to spell them out here for unsafeBitCast.

private typealias RetroSetEnvironmentFn        = @convention(c) (retro_environment_t?) -> Void
private typealias RetroSetVideoRefreshFn       = @convention(c) (retro_video_refresh_t?) -> Void
private typealias RetroSetAudioSampleFn        = @convention(c) (retro_audio_sample_t?) -> Void
private typealias RetroSetAudioSampleBatchFn   = @convention(c) (retro_audio_sample_batch_t?) -> Void
private typealias RetroSetInputPollFn          = @convention(c) (retro_input_poll_t?) -> Void
private typealias RetroSetInputStateFn         = @convention(c) (retro_input_state_t?) -> Void
private typealias RetroInitFn                  = @convention(c) () -> Void
private typealias RetroDeinitFn                = @convention(c) () -> Void
private typealias RetroRunFn                   = @convention(c) () -> Void
private typealias RetroGetSystemInfoFn         = @convention(c) (UnsafeMutablePointer<retro_system_info>) -> Void
private typealias RetroGetSystemAVInfoFn       = @convention(c) (UnsafeMutablePointer<retro_system_av_info>) -> Void
private typealias RetroLoadGameFn              = @convention(c) (UnsafePointer<retro_game_info>?) -> Bool
private typealias RetroUnloadGameFn            = @convention(c) () -> Void
private typealias RetroSerializeSizeFn         = @convention(c) () -> Int
private typealias RetroSerializeFn             = @convention(c) (UnsafeMutableRawPointer?, Int) -> Bool
private typealias RetroUnserializeFn           = @convention(c) (UnsafeRawPointer?, Int) -> Bool
private typealias RetroSetControllerPortDeviceFn = @convention(c) (UInt32, UInt32) -> Void
// Battery-backed in-game save persistence — RETRO_MEMORY_SAVE_RAM
// is the cartridge's SRAM (Final Fantasy save slots, Zelda save
// files, etc). Distinct from libretro save STATES (full machine
// snapshots) which we don't auto-restore.
private typealias RetroGetMemoryDataFn = @convention(c) (UInt32) -> UnsafeMutableRawPointer?
private typealias RetroGetMemorySizeFn = @convention(c) (UInt32) -> Int
private let RETRO_MEMORY_SAVE_RAM: UInt32 = 0

// MARK: - Singleton

final class LibretroCore {
    static let shared = LibretroCore()
    private init() {}

    // Loaded core state. nil between tunes.
    private var coreHandle: UnsafeMutableRawPointer?
    private var corePath: String?

    // Resolved entry points (populated on loadCore, cleared on unload).
    private var fnSetEnvironment:      RetroSetEnvironmentFn?
    private var fnSetVideoRefresh:     RetroSetVideoRefreshFn?
    private var fnSetAudioSample:      RetroSetAudioSampleFn?
    private var fnSetAudioSampleBatch: RetroSetAudioSampleBatchFn?
    private var fnSetInputPoll:        RetroSetInputPollFn?
    private var fnSetInputState:       RetroSetInputStateFn?
    private var fnInit:                RetroInitFn?
    private var fnDeinit:              RetroDeinitFn?
    private var fnRun:                 RetroRunFn?
    private var fnGetSystemInfo:       RetroGetSystemInfoFn?
    private var fnGetSystemAVInfo:     RetroGetSystemAVInfoFn?
    private var fnLoadGame:            RetroLoadGameFn?
    private var fnUnloadGame:          RetroUnloadGameFn?
    private var fnSerializeSize:       RetroSerializeSizeFn?
    private var fnSerialize:           RetroSerializeFn?
    private var fnUnserialize:         RetroUnserializeFn?
    private var fnSetControllerPortDevice: RetroSetControllerPortDeviceFn?
    private var fnGetMemoryData:       RetroGetMemoryDataFn?
    private var fnGetMemorySize:       RetroGetMemorySizeFn?

    // Pixel format negotiated via SET_PIXEL_FORMAT. Defaults per spec
    // to 0RGB1555 if the core never sets one. Nestopia sets RGB565.
    private(set) var pixelFormat: retro_pixel_format = RETRO_PIXEL_FORMAT_0RGB1555

    // Backing storage for system / save dir C strings — must outlive
    // the env callback's return because the core retains the pointer.
    private var systemDirCString: UnsafeMutablePointer<CChar>?
    private var saveDirCString:   UnsafeMutablePointer<CChar>?

    // Game state.
    private(set) var isGameLoaded = false
    // Backing buffer for the ROM bytes we pass to retro_load_game —
    // libretro spec says the data pointer must remain valid for the
    // entire duration the game is loaded (some cores mmap directly
    // into it instead of copying). Don't free until unloadGame.
    private var romData: Data?

    // C-string buffer for the ROM path we hand to retro_load_game.
    // Some cores hold the pointer for the whole load duration; we
    // strdup at load time and free in unloadGame() to avoid leaking
    // one path string per channel tune. (Pre-2026-04-26 the string
    // was strdup'd-and-forgotten — accumulated quietly.)
    private var loadedPathCString: UnsafeMutablePointer<CChar>?

    // AV info captured at load_game time. Renderer + audio engine
    // read this to size their pipelines.
    private(set) var avInfo: retro_system_av_info?

    // Game-tick timer. Drives retro_run at the core's native fps,
    // independent of the screen's draw loop. M-LR-3 lesson: when the
    // MTKView's draw() drove retro_run, slight per-frame slippage
    // (CPU-side pixel conversion) dropped the effective tick rate to
    // ~59.15Hz, which made 48kHz audio production undershoot and pitch
    // up by ~1.4% after AVAudioEngine resampled. Decoupling fixes it.
    private var tickTimer: DispatchSourceTimer?
    private let tickQueue = DispatchQueue(label: "tv.krevon.player.libretro-tick",
                                          qos: .userInteractive)

    // Latest video frame. Updated from the video_refresh callback on
    // every retro_run; renderer pulls it on each MTKView draw. Held
    // as raw bytes so the renderer can pick its own pixel-format
    // conversion strategy. nil until first frame.
    final class VideoFrame {
        let width: Int
        let height: Int
        let pitch: Int          // bytes per row
        let pixelFormat: retro_pixel_format
        let data: Data          // copy of the frame bytes
        init(width: Int, height: Int, pitch: Int, pixelFormat: retro_pixel_format, data: Data) {
            self.width = width; self.height = height; self.pitch = pitch
            self.pixelFormat = pixelFormat; self.data = data
        }
    }
    private let frameLock = NSLock()
    private var _latestFrame: VideoFrame?
    var latestFrame: VideoFrame? {
        frameLock.lock(); defer { frameLock.unlock() }
        return _latestFrame
    }

    // MARK: - Public API (M-LR-1 surface)

    /// Load a libretro core dylib by path. Returns true on success.
    /// Resolves entry points, calls retro_set_environment with our
    /// callback, calls retro_init, logs system info. Does NOT load a
    /// game yet.
    @discardableResult
    func loadCore(at path: String) -> Bool {
        if coreHandle != nil {
            NSLog("[Libretro] loadCore called while a core is already loaded — unloading first")
            unloadCore()
        }

        guard let handle = dlopen(path, RTLD_LAZY | RTLD_LOCAL) else {
            let err = dlerror().map { String(cString: $0) } ?? "(unknown)"
            NSLog("%@", "[Libretro] dlopen failed for \(path): \(err)")
            return false
        }
        coreHandle = handle
        corePath = path

        guard resolveEntryPoints(handle: handle) else {
            NSLog("[Libretro] entry-point resolution failed; closing core")
            unloadCore()
            return false
        }

        // Prepare system + save dir C strings (kept alive for core lifetime).
        prepareDirectoryStrings()

        // Wire the environment callback BEFORE retro_init — cores set
        // up logger/pixel-format/etc during init via env calls.
        fnSetEnvironment?(LibretroCore_environmentCallback)

        fnInit?()

        // Log what we just loaded.
        var info = retro_system_info()
        fnGetSystemInfo?(&info)
        let name = info.library_name.map { String(cString: $0) } ?? "(unknown)"
        let version = info.library_version.map { String(cString: $0) } ?? "(unknown)"
        NSLog("%@", "[Libretro] core loaded: \(name) v\(version) — pixel_format=\(pixelFormat.rawValue)")
        return true
    }

    /// Unload the current core: retro_deinit, dlclose, clear state.
    func unloadCore() {
        unloadGame()
        fnDeinit?()
        clearEntryPoints()
        if let handle = coreHandle {
            dlclose(handle)
        }
        coreHandle = nil
        corePath = nil

        if let s = systemDirCString { free(s); systemDirCString = nil }
        if let s = saveDirCString   { free(s); saveDirCString   = nil }
        pixelFormat = RETRO_PIXEL_FORMAT_0RGB1555
    }

    var isLoaded: Bool { coreHandle != nil }

    /// Load a ROM into the currently-loaded core. Pass the path to a
    /// game file on disk (NAS mount or otherwise). Returns true on
    /// success. Wires the video / audio / input callbacks (retro_set_*)
    /// before calling retro_load_game so the core can publish data on
    /// its very first retro_run. Captures retro_get_system_av_info into
    /// `avInfo` so the renderer + audio engine can size pipelines.
    @discardableResult
    func loadGame(at originalPath: String) -> Bool {
        guard isLoaded else {
            NSLog("[Libretro] loadGame called but no core is loaded")
            return false
        }
        // HTTP-mode ROM fetch. retro_load_game requires a real local
        // file — libretro cores can't consume URLs. When the resolver
        // hands us an http(s) URL (Master-Direct Streaming Phase 4),
        // download it to a SHA-keyed cache + use that path. Idempotent
        // on cache hits (same ROM across stations dedupes). Krevon
        // Master-Direct Streaming, Phase 4 (2026-04-26).
        let postFetchPath: String
        if originalPath.hasPrefix("http://") || originalPath.hasPrefix("https://") {
            guard let fetched = Self.fetchedROMPath(forURL: originalPath) else {
                NSLog("%@", "[Libretro] HTTP fetch failed for \(originalPath)")
                return false
            }
            NSLog("%@", "[Libretro] fetched \(originalPath) → \(fetched)")
            postFetchPath = fetched
        } else {
            postFetchPath = originalPath
        }

        // Transparent ZIP extraction. Libretro convention: frontend
        // extracts archives, cores receive the inner ROM's path. Cores
        // that say need_fullpath=true expect a real ROM file at that
        // path — they don't know how to unzip. Without this we hand
        // .zip paths to cores and they "load" successfully but render
        // empty frames — verified 2026-04-25 with mesen-s + a SNES .zip).
        let path: String
        if postFetchPath.lowercased().hasSuffix(".zip") {
            guard let extracted = Self.extractedROMPath(forZip: postFetchPath) else {
                NSLog("%@", "[Libretro] failed to extract \(postFetchPath)")
                return false
            }
            NSLog("%@", "[Libretro] extracted \(postFetchPath) → \(extracted)")
            path = extracted
        } else {
            path = postFetchPath
        }

        // Stash the resolved local path so save state SHA1 reads from
        // the local file (not the original HTTP URL). tuneIn copies
        // this into currentRomPath after loadGame returns true.
        currentRomPath = path
        // need_fullpath = true means the core wants to open the file
        // ITSELF (so it can do internal decompression / multi-file
        // formats / streamed reads). Common for cores that handle
        // .zip / .chd / .iso. When true, retro_game_info.data MUST be
        // NULL or the core may try to interpret the ZIP magic bytes
        // as raw ROM data and silently render black (seen
        // 2026-04-25 with mesen-s + a SNES .zip — game "loaded" but
        // never produced video frames).
        var sysInfo = retro_system_info()
        fnGetSystemInfo?(&sysInfo)
        let needsFullPath = sysInfo.need_fullpath
        let data: Data?
        if needsFullPath {
            data = nil
            NSLog("[Libretro] loadGame: core needs full path — passing path only")
        } else {
            guard let bytes = try? Data(contentsOf: URL(fileURLWithPath: path)) else {
                NSLog("%@", "[Libretro] failed to read ROM bytes from \(path)")
                return false
            }
            data = bytes
        }
        // Wire callbacks before retro_load_game (cores can publish data
        // during load — Nestopia for example sets pixel_format here).
        fnSetVideoRefresh?(LibretroCore_videoRefreshCallback)
        fnSetAudioSample?(LibretroCore_audioSampleCallback)
        fnSetAudioSampleBatch?(LibretroCore_audioSampleBatchCallback)
        fnSetInputPoll?(LibretroCore_inputPollCallback)
        fnSetInputState?(LibretroCore_inputStateCallback)

        // Tell the core there's a JOYPAD on every port BEFORE load_game.
        // Some cores (Nestopia included) cache the controller device map
        // when the game loads and ignore subsequent calls — without
        // this, port 1 stays "disconnected" even with a player 2
        // controller attached. We also call again after loadGame as
        // belt-and-suspenders for cores that read from there.
        if let setDev = fnSetControllerPortDevice {
            for portNum: UInt32 in 0..<2 {
                setDev(portNum, UInt32(RETRO_DEVICE_JOYPAD))
            }
            NSLog("[Libretro] retro_set_controller_port_device(0..1, JOYPAD) — pre-load")
        } else {
            NSLog("[Libretro] WARNING: retro_set_controller_port_device symbol not resolved — 2-player support may not work")
        }

        // Hold the ROM bytes for the lifetime of the loaded game; the
        // libretro spec lets cores keep the pointer alive without copying.
        // (nil for need_fullpath cores — they read the file themselves.)
        romData = data

        var loaded = false
        // Track the strdup'd C-string so unloadGame() can free it.
        // Previously the comment said "leaked intentionally for the
        // lifetime of the load" but no path actually freed it on
        // unload — accumulated one strdup per game tune. Now lifecycle:
        // alloc here, free in unloadGame().
        if let prior = loadedPathCString {
            free(prior)
            loadedPathCString = nil
        }
        let pathCString = strdup(path)
        loadedPathCString = pathCString
        var info = retro_game_info()
        info.path = UnsafePointer(pathCString)
        info.meta = nil
        if let data = data {
            data.withUnsafeBytes { (raw: UnsafeRawBufferPointer) in
                info.data = raw.baseAddress
                info.size = data.count
                loaded = withUnsafePointer(to: &info) { ptr in
                    fnLoadGame?(ptr) ?? false
                }
            }
        } else {
            // need_fullpath: data MUST be NULL.
            info.data = nil
            info.size = 0
            loaded = withUnsafePointer(to: &info) { ptr in
                fnLoadGame?(ptr) ?? false
            }
        }
        if !loaded {
            NSLog("%@", "[Libretro] retro_load_game failed for \(path)")
            romData = nil
            return false
        }
        isGameLoaded = true

        var av = retro_system_av_info()
        fnGetSystemAVInfo?(&av)
        avInfo = av
        NSLog("%@", "[Libretro] game loaded: \(path) — geometry=\(av.geometry.base_width)x\(av.geometry.base_height) fps=\(av.timing.fps) sample_rate=\(av.timing.sample_rate)")

        // Tell the core there's a JOYPAD on every port we support.
        // Spec says default is JOYPAD-on-all-ports, but Nestopia (and
        // a few other cores) treat port 1+ as disconnected unless this
        // is explicitly called. Without it, 2-player NES games like
        // SMB1 / Contra ignore controller 2's input even though our
        // snapshot[1] is updating correctly. Verified 2026-04-24.
        for portNum: UInt32 in 0..<2 {
            fnSetControllerPortDevice?(portNum, UInt32(RETRO_DEVICE_JOYPAD))
        }

        // Spin up audio at the core's native sample rate. The engine
        // does sample-rate conversion to the device's preferred rate
        // automatically.
        LibretroAudio.shared.start(sampleRate: av.timing.sample_rate)

        // Start the game tick at the core's native fps (60.0988 for NTSC NES).
        startTicker(fps: av.timing.fps)
        return true
    }

    func unloadGame() {
        guard isGameLoaded else { return }
        stopTicker()
        LibretroAudio.shared.stop()
        fnUnloadGame?()
        isGameLoaded = false
        avInfo = nil
        romData = nil
        if let p = loadedPathCString {
            free(p)
            loadedPathCString = nil
        }
        frameLock.lock()
        _latestFrame = nil
        frameLock.unlock()
    }

    /// Drive one frame of the core. Call at the core's native FPS
    /// (typically 60Hz for NES; check avInfo.timing.fps). Triggers
    /// video_refresh, input_poll, audio_sample_batch callbacks
    /// internally.
    func runFrame() {
        guard isGameLoaded else { return }
        fnRun?()
    }

    // MARK: - Tune lifecycle (M-LR-5)
    //
    // The PlaybackController calls tuneIn(station:) when an emulator
    // station becomes the active channel, and tuneOut() before the
    // user moves on (or the app quits). tuneIn does:
    //   1. Resolve core dylib path (station.emulatorCore + system default)
    //   2. Resolve ROM URL via master /media/stream/, fetch to local
    //      cache, hand cached path to retro_load_game
    //   3. dlopen the core + retro_load_game + start audio + start ticker
    //   4. Restore save state from disk if one exists for this ROM
    // tuneOut does the reverse: serialize state to disk, unload game,
    // unload core. Net effect across two emulator-channel tunes is
    // resume-where-you-left-off.

    /// Tune to an emulator station. If the same ROM is already loaded,
    /// keeps it running (re-tuning to the current emulator channel is
    /// a no-op). Otherwise unloads any prior core, loads the new one,
    /// and tries to restore a save state.
    func tuneIn(station: Station) {
        guard let romURL = Self.resolveRomURL(for: station) else {
            NSLog("%@", "[Libretro] tuneIn: cannot resolve ROM for station '\(station.networkName)'")
            return
        }
        // Same-ROM short-circuit — leave everything running. Compare
        // using the same form we'd pass to loadGame (path for local,
        // absoluteString for http URLs).
        let romTargetForCompare = (romURL.scheme == "http" || romURL.scheme == "https")
            ? romURL.absoluteString
            : romURL.path
        if isGameLoaded, let prev = currentRomTarget, prev == romTargetForCompare {
            NSLog("%@", "[Libretro] tuneIn: already running ROM \(romURL.lastPathComponent) — staying put")
            return
        }

        let system = (station.emulatorSystem ?? "nes").lowercased()
        let coreName = station.emulatorCore ?? Self.defaultCoreName(for: system)
        guard let coreName else {
            NSLog("%@", "[Libretro] tuneIn: no core configured + no default for system=\(system)")
            return
        }
        guard let coreURL = Self.resolveCoreURL(named: coreName) else {
            NSLog("%@", "[Libretro] tuneIn: core '\(coreName).dylib' not found. Install it via RetroArch's Online Updater → Core Downloader.")
            return
        }

        // If a different game is loaded, tear it down first so we boot
        // the new core cleanly.
        if isLoaded {
            tuneOut()
        }
        guard loadCore(at: coreURL.path) else { return }
        // For HTTP URLs use absoluteString — URL.path strips scheme +
        // host. NFS URLs (file://) get .path which is the local
        // filesystem path libretro wants.
        let romTarget = (romURL.scheme == "http" || romURL.scheme == "https")
            ? romURL.absoluteString
            : romURL.path
        guard loadGame(at: romTarget) else {
            unloadCore()
            return
        }
        // currentRomTarget = original input (URL or local path) used
        // for "same channel, no-op" dedup at next tuneIn.
        // currentRomPath was already set inside loadGame to the
        // resolved local file path used for retro_load_game; that's
        // what save state SHA1 reads from.
        currentRomTarget = romTarget
        currentPersistState = station.persistEmulatorState

        // Resume from save state ONLY if the station opts in (default
        // false as of 2026-05-01). Authentic console behavior is no
        // save-state restore; SRAM (cartridge battery save) IS always
        // restored below — that's how a real console with a battery
        // cart works. Use the resolved LOCAL path (currentRomPath)
        // for SHA1 keying — in HTTP mode the original romURL is
        // master's URL and Data(contentsOf:) would re-fetch without
        // auth.
        if currentPersistState, let localPath = currentRomPath {
            restoreSaveState(forRomAt: URL(fileURLWithPath: localPath))
        }
        // Restore SRAM unconditionally — battery-backed in-game save
        // data should always survive tune-away (matches a real
        // console). No-op for cartridges that have no SRAM and for
        // ROMs that have never been saved.
        if let localPath = currentRomPath {
            restoreSRAM(forRomAt: URL(fileURLWithPath: localPath))
        }
    }

    /// Tune away from an emulator station. Persists state (if the
    /// station opts in) then unloads. Idempotent — safe to call on
    /// every tune even when not on an emulator channel (no-op when
    /// nothing's loaded).
    func tuneOut() {
        guard isGameLoaded, let romPath = currentRomPath else {
            unloadCore()  // belt-and-suspenders
            return
        }
        // Persist SRAM unconditionally — battery-backed cartridge
        // saves should always survive tune-away (authentic-console
        // behavior). No-op for ROMs without SRAM.
        persistSRAM(forRomAt: URL(fileURLWithPath: romPath))
        if currentPersistState {
            persistSaveState(forRomAt: URL(fileURLWithPath: romPath))
        }
        unloadCore()
        currentRomPath = nil; currentRomTarget = nil
        currentPersistState = true
    }

    /// Soft reset the running game: wipe its save state and reload the
    /// ROM from scratch. Used by the START+SELECT combo, the player
    /// HTTP /player/emulator/reset endpoint, and the web portal Reset
    /// Game button. No-op if no game is loaded.
    func resetGame() {
        guard isGameLoaded, let romPath = currentRomPath else {
            NSLog("[Libretro] resetGame: no game loaded — ignoring")
            return
        }
        let romURL = URL(fileURLWithPath: romPath)
        NSLog("%@", "[Libretro] resetGame: \(romURL.lastPathComponent)")
        // Tear down audio + ticker + game (NOT the core — core stays
        // loaded for fast re-boot of the same ROM).
        stopTicker()
        LibretroAudio.shared.stop()
        fnUnloadGame?()
        isGameLoaded = false
        avInfo = nil
        romData = nil
        frameLock.lock(); _latestFrame = nil; frameLock.unlock()

        // Wipe save state on disk so when this ROM next tunes in (or
        // the resetGame caller falls into a re-load below), the boot
        // is genuinely fresh.
        Self.wipeSaveStateFile(forRomAt: romURL)

        // Reload the same ROM from the still-loaded core.
        if loadGame(at: romPath) {
            // Don't restore state — that's the whole point of reset.
            // currentRomPath is already set; persist flag stays.
        } else {
            NSLog("[Libretro] resetGame: re-load FAILED — unloading core")
            unloadCore()
            currentRomPath = nil; currentRomTarget = nil
        }
    }

    // MARK: - Save-state file management

    /// Delete the save-state file for the given ROM URL. Used by
    /// resetGame() and the player HTTP delete-savestate endpoints.
    /// Safe to call when the file doesn't exist.
    static func wipeSaveStateFile(forRomAt romURL: URL) {
        let path = saveStatePath(forRomAt: romURL)
        if FileManager.default.fileExists(atPath: path.path) {
            try? FileManager.default.removeItem(at: path)
            NSLog("%@", "[Libretro] save state wiped: \(path.lastPathComponent)")
        }
    }

    /// Delete a save-state file by its SHA1 key (filename minus
    /// extension). Used by the bulk save-state browser in Settings.
    static func wipeSaveStateFile(byKey key: String) -> Bool {
        let dir = saveStateDir()
        let url = dir.appendingPathComponent("\(key).state")
        guard FileManager.default.fileExists(atPath: url.path) else { return false }
        do {
            try FileManager.default.removeItem(at: url)
            NSLog("%@", "[Libretro] save state wiped (by key): \(url.lastPathComponent)")
            return true
        } catch {
            NSLog("%@", "[Libretro] wipeSaveStateFile(byKey) failed: \(error)")
            return false
        }
    }

    /// Cleanup result for a checked-in rental. Returned to master so
    /// fan-out summaries can log what each box wiped.
    struct CleanupSummary: Codable, Content {
        let library_path: String
        let fetched: [String]
        let extracted: [String]
        let savestates: [String]
        let total_wiped: Int
    }

    /// Wipe ALL artifacts associated with a checked-in rental:
    ///   - fetched ROM cache entry (HTTP mode only, by SHA1 of URL)
    ///   - extracted ROM cache directory (ZIP'd ROMs, by basename stem)
    ///   - save state file (by SHA1 of the file libretro actually loaded)
    ///
    /// `libraryPath` is master's library path form, e.g.
    /// "media/games/snes/Foo.zip". Player reconstructs everything else
    /// from it. Idempotent — missing entries are no-ops, not errors.
    /// Returns a summary listing every file/dir wiped.
    /// Krevon Master-Direct Streaming, Phase 4 cleanup (2026-04-26).
    static func cleanupRentalArtifacts(libraryPath: String) -> CleanupSummary {
        var wiped: [String: [String]] = ["fetched": [], "extracted": [], "savestates": []]

        // Derive: basename ("Foo.zip") + stem ("Foo") + extension ("zip")
        let basename = libraryPath.components(separatedBy: "/").last ?? ""
        let stem = (basename as NSString).deletingPathExtension
        let ext  = (basename as NSString).pathExtension.lowercased()
        let isZip = (ext == "zip")

        // Collect candidate save-state SHAs as we go. Save states are
        // keyed by SHA1 of the file libretro loaded. For zips that's
        // the inner extracted ROM; for raw ROMs that's the ROM itself.
        var stateSHAs: Set<String> = []

        let appSupport = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask).first!
            .appendingPathComponent("KrevonPlayer", isDirectory: true)

        // ----- 1. Extracted cache + harvest inner-ROM SHAs -----
        if isZip {
            let extractDir = appSupport
                .appendingPathComponent("libretro/extracted", isDirectory: true)
                .appendingPathComponent(stem.replacingOccurrences(of: "/", with: "_"))
            if FileManager.default.fileExists(atPath: extractDir.path) {
                if let inners = try? FileManager.default.contentsOfDirectory(at: extractDir, includingPropertiesForKeys: nil) {
                    for inner in inners {
                        if let sha = sha1OfFile(at: inner) { stateSHAs.insert(sha) }
                    }
                }
                try? FileManager.default.removeItem(at: extractDir)
                wiped["extracted"]!.append(extractDir.lastPathComponent)
            }
        }

        // ----- 2. Fetched cache (HTTP mode only) -----
        let settings = SettingsStore.shared.current
        if let masterURL = settings.masterURL {
            let segs = libraryPath.split(separator: "/", omittingEmptySubsequences: true).map { seg -> String in
                String(seg).addingPercentEncoding(withAllowedCharacters: .urlPathAllowed) ?? String(seg)
            }
            let urlString = "\(masterURL)/media/stream/" + segs.joined(separator: "/")
            let urlHash = sha1Hex(urlString)
            let cacheFile = appSupport
                .appendingPathComponent("libretro/fetched", isDirectory: true)
                .appendingPathComponent("\(urlHash).\(ext)")
            if FileManager.default.fileExists(atPath: cacheFile.path) {
                // For non-zip ROMs, the fetched file IS the file libretro
                // loaded — hash it before deletion to find its save state.
                if !isZip, let sha = sha1OfFile(at: cacheFile) {
                    stateSHAs.insert(sha)
                }
                try? FileManager.default.removeItem(at: cacheFile)
                wiped["fetched"]!.append(cacheFile.lastPathComponent)
            }
        }

        // (NFS-mode local-path fallback was retired 2026-04-29 with
        // the broader NFS retirement — fetched + extracted SHAs are
        // the only paths now.)

        // ----- 3. Save state files for every candidate SHA -----
        let saveDir = saveStateDir()
        for sha in stateSHAs {
            let stateFile = saveDir.appendingPathComponent("\(sha).state")
            if FileManager.default.fileExists(atPath: stateFile.path) {
                try? FileManager.default.removeItem(at: stateFile)
                wiped["savestates"]!.append(stateFile.lastPathComponent)
            }
        }

        let totalWiped = wiped.values.reduce(0) { $0 + $1.count }
        NSLog("%@", "[Libretro] cleanupRentalArtifacts(\(libraryPath)) — wiped \(totalWiped) artifacts: \(wiped)")
        return CleanupSummary(
            library_path: libraryPath,
            fetched: wiped["fetched"] ?? [],
            extracted: wiped["extracted"] ?? [],
            savestates: wiped["savestates"] ?? [],
            total_wiped: totalWiped
        )
    }

    /// SHA1 of a file's contents (matches saveStatePath's keying logic).
    /// Returns nil if the file doesn't exist or can't be read.
    ///
    /// Streams the file in 256 KB chunks via FileHandle so a multi-MB
    /// SRAM blob (or a future bigger artifact) doesn't load whole
    /// into memory. Pre-2026-05-05 used `Data(contentsOf:)` which
    /// resident-set-spiked across the whole hash pass (code review
    /// P2).
    private static func sha1OfFile(at url: URL) -> String? {
        guard let handle = try? FileHandle(forReadingFrom: url) else {
            return nil
        }
        defer { try? handle.close() }

        var ctx = CC_SHA1_CTX()
        CC_SHA1_Init(&ctx)

        let chunkSize = 256 * 1024  // 256 KB
        while true {
            let chunk: Data
            do {
                if #available(macOS 10.15.4, *) {
                    guard let next = try handle.read(upToCount: chunkSize) else { break }
                    chunk = next
                } else {
                    let next = handle.readData(ofLength: chunkSize)
                    if next.isEmpty { break }
                    chunk = next
                }
            } catch {
                NSLog("%@", "[LibretroCore] sha1OfFile read error on \(url.lastPathComponent): \(error)")
                return nil
            }
            if chunk.isEmpty { break }
            chunk.withUnsafeBytes { ptr in
                _ = CC_SHA1_Update(&ctx, ptr.baseAddress, CC_LONG(chunk.count))
            }
        }

        var digest = [UInt8](repeating: 0, count: Int(CC_SHA1_DIGEST_LENGTH))
        CC_SHA1_Final(&digest, &ctx)
        return digest.map { String(format: "%02x", $0) }.joined()
    }

    /// One save-state-file summary for the bulk browser.
    struct SaveStateSummary: Codable, Content {
        let key: String        // SHA1 hex
        let bytes: Int
        let mtimeISO8601: String
    }

    static func listSaveStates() -> [SaveStateSummary] {
        let dir = saveStateDir()
        guard let names = try? FileManager.default.contentsOfDirectory(atPath: dir.path) else { return [] }
        let fmt = ISO8601DateFormatter()
        return names.compactMap { name -> SaveStateSummary? in
            guard name.hasSuffix(".state") else { return nil }
            let url = dir.appendingPathComponent(name)
            guard let attrs = try? FileManager.default.attributesOfItem(atPath: url.path) else { return nil }
            let bytes = (attrs[.size] as? Int) ?? 0
            let mtime = (attrs[.modificationDate] as? Date) ?? Date(timeIntervalSince1970: 0)
            let key = String(name.dropLast(".state".count))
            return SaveStateSummary(key: key, bytes: bytes, mtimeISO8601: fmt.string(from: mtime))
        }.sorted { $0.mtimeISO8601 > $1.mtimeISO8601 }
    }

    private static func saveStateDir() -> URL {
        FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask).first!
            .appendingPathComponent("KrevonPlayer", isDirectory: true)
            .appendingPathComponent("savestates", isDirectory: true)
    }

    // MARK: - Save state

    private func persistSaveState(forRomAt romURL: URL) {
        guard let size = fnSerializeSize?(), size > 0 else { return }
        var buffer = Data(count: size)
        let ok = buffer.withUnsafeMutableBytes { (bp: UnsafeMutableRawBufferPointer) -> Bool in
            return fnSerialize?(bp.baseAddress, size) ?? false
        }
        guard ok else {
            NSLog("%@", "[Libretro] retro_serialize failed for \(romURL.lastPathComponent)")
            return
        }
        let path = Self.saveStatePath(forRomAt: romURL)
        try? FileManager.default.createDirectory(at: path.deletingLastPathComponent(), withIntermediateDirectories: true)
        do {
            try buffer.write(to: path)
            NSLog("%@", "[Libretro] save state written: \(path.lastPathComponent) (\(size) bytes)")
        } catch {
            NSLog("%@", "[Libretro] save state write failed: \(error)")
        }
    }

    private func restoreSaveState(forRomAt romURL: URL) {
        let path = Self.saveStatePath(forRomAt: romURL)
        guard let data = try? Data(contentsOf: path) else { return }
        let ok = data.withUnsafeBytes { (bp: UnsafeRawBufferPointer) -> Bool in
            return fnUnserialize?(bp.baseAddress, data.count) ?? false
        }
        if ok {
            NSLog("%@", "[Libretro] save state restored: \(path.lastPathComponent) (\(data.count) bytes)")
        } else {
            NSLog("%@", "[Libretro] retro_unserialize REJECTED save state — discarding (\(data.count) bytes). Common cause: ROM mismatch or core version drift; fresh boot will overwrite on next tune-out.")
        }
    }

    // MARK: - SRAM (battery-backed cartridge save) persistence
    //
    // RETRO_MEMORY_SAVE_RAM is the buffer the libretro core uses for
    // anything the cartridge would have battery-backed: Final Fantasy
    // save slots, Zelda save files, Dragon Quest, Pokemon, Metroid II,
    // etc. On a real console these survive power-off because the cart
    // has a battery. In libretro the buffer lives in core memory and
    // dies the moment the core unloads, which on Krevon happens every
    // time the user tunes away from an emulator channel.
    //
    // We mirror real-cartridge behavior by writing the SRAM buffer to
    // disk on tuneOut and copying it back on tuneIn (after
    // retro_load_game has allocated the buffer but before the first
    // retro_run frame). Distinct from libretro save STATES — we don't
    // persist or auto-restore those (decision 2026-05-01:
    // authentic in-game saves only).
    //
    // SRAM file is sidecar-keyed by the same SHA-1-of-ROM hash as the
    // (now-disabled) save state path so renaming the ROM doesn't lose
    // the player's progress.

    private static func sramPath(forRomAt romURL: URL) -> URL {
        return saveStatePath(forRomAt: romURL).deletingPathExtension().appendingPathExtension("sram")
    }

    private func persistSRAM(forRomAt romURL: URL) {
        guard let getSize = fnGetMemorySize, let getData = fnGetMemoryData else {
            // Core doesn't expose memory accessors — older libretro API
            // version. Nothing to save. (Mesen, snes9x, gambatte all
            // expose them; we can revisit if a non-conforming core
            // appears.)
            return
        }
        let size = getSize(RETRO_MEMORY_SAVE_RAM)
        guard size > 0, let ptr = getData(RETRO_MEMORY_SAVE_RAM) else {
            // Cartridge has no SRAM (Donkey Kong, Mario Bros, most
            // arcade-style ROMs). Nothing to write.
            return
        }
        let buffer = Data(bytes: ptr, count: size)
        let path = Self.sramPath(forRomAt: romURL)
        try? FileManager.default.createDirectory(at: path.deletingLastPathComponent(), withIntermediateDirectories: true)
        do {
            try buffer.write(to: path)
            NSLog("%@", "[Libretro] SRAM persisted: \(path.lastPathComponent) (\(size) bytes)")
        } catch {
            NSLog("%@", "[Libretro] SRAM write failed: \(error)")
        }
    }

    private func restoreSRAM(forRomAt romURL: URL) {
        guard let getSize = fnGetMemorySize, let getData = fnGetMemoryData else { return }
        let size = getSize(RETRO_MEMORY_SAVE_RAM)
        guard size > 0, let ptr = getData(RETRO_MEMORY_SAVE_RAM) else { return }

        let path = Self.sramPath(forRomAt: romURL)
        guard let data = try? Data(contentsOf: path) else {
            // No saved SRAM — fresh game. Same as turning on a console
            // with a brand-new cartridge: nothing to restore.
            return
        }
        // Cores can grow / shrink SRAM size between builds; only copy
        // up to the smaller of the two so we don't overrun the
        // core-allocated buffer.
        let copyLen = min(size, data.count)
        data.withUnsafeBytes { (bp: UnsafeRawBufferPointer) in
            if let src = bp.baseAddress {
                memcpy(ptr, src, copyLen)
            }
        }
        NSLog("%@", "[Libretro] SRAM restored: \(path.lastPathComponent) (\(copyLen) bytes; on-disk=\(data.count), core=\(size))")
    }

    // MARK: - Path resolution

    /// Track the ROM that's currently loaded.
    ///   currentRomTarget — the raw string passed to loadGame (HTTP
    ///     URL in HTTP mode, local file path in NFS mode). Used for
    ///     "same channel, no-op" dedup at tuneIn time so we don't
    ///     re-fetch over HTTP just to discover we're already running it.
    ///   currentRomPath  — the resolved LOCAL file path post-fetch +
    ///     post-extract. This is what we hand to retro_load_game and
    ///     what save-state SHA1 reads from. Stable across cache hits
    ///     because the bytes are identical.
    private var currentRomTarget: String?
    private var currentRomPath: String?
    /// Read-only accessor for the HTTP layer (e.g. DELETE
    /// /player/emulator/savestate uses this to know which save file
    /// to wipe).
    var currentRomPathPublic: String? { currentRomPath }
    /// Persist flag from the currently-tuned station. Captured at
    /// tuneIn time. Determines whether tuneOut writes save state and
    /// whether tuneIn restores save state.
    private var currentPersistState: Bool = true

    private static func saveStatePath(forRomAt romURL: URL) -> URL {
        // SHA-1 of the ROM contents — survives renames + moves better
        // than basename-keyed naming. NES ROMs are <4MB so the hash is
        // cheap; we read once on save/restore.
        let key: String = {
            if let data = try? Data(contentsOf: romURL) {
                var digest = [UInt8](repeating: 0, count: Int(CC_SHA1_DIGEST_LENGTH))
                data.withUnsafeBytes { (bp: UnsafeRawBufferPointer) in
                    _ = CC_SHA1(bp.baseAddress, CC_LONG(data.count), &digest)
                }
                return digest.map { String(format: "%02x", $0) }.joined()
            } else {
                // Fallback when the ROM file is unreadable at save
                // time. STRIP the ROM's extension before using the
                // basename — otherwise we end up with files like
                // `<sha>.nes.state` (cached HTTP-mode ROMs are named
                // <sha>.<ext>) and the bulk-delete UI's hex-only
                // key validation refuses to remove them, leaving
                // orphan saves the user can't clean up. (Bug hit
                // 2026-04-27 with a stuck SAFFUN save state.)
                return romURL.deletingPathExtension().lastPathComponent
            }
        }()
        return saveStateDir().appendingPathComponent("\(key).state")
    }

    /// Extract a single-ROM .zip to a stable per-zip cache dir under
    /// app support and return the inner ROM's path. Idempotent — re-
    /// loads of the same zip reuse the existing extraction. Returns
    /// nil on any failure (corrupt zip, no ROM-extension file inside,
    /// /usr/bin/unzip missing).
    private static func extractedROMPath(forZip zipPath: String) -> String? {
        let zipURL = URL(fileURLWithPath: zipPath)
        // Cache key: stem of the zip (no extension). Different zips
        // with the same inner-ROM name still get separate dirs because
        // the dir name comes from the zip basename.
        let cacheKey = zipURL.deletingPathExtension().lastPathComponent
            .replacingOccurrences(of: "/", with: "_")
        let appSupport = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask).first!
            .appendingPathComponent("KrevonPlayer", isDirectory: true)
            .appendingPathComponent("libretro/extracted", isDirectory: true)
        let extractDir = appSupport.appendingPathComponent(cacheKey, isDirectory: true)

        // If we already extracted this zip, just find the ROM inside.
        // Touch its mtime first so the LRU prune below treats it as
        // recently-used (otherwise frequently-replayed games could be
        // evicted while one-time experiments stick around).
        if let existing = findROMFile(in: extractDir) {
            try? FileManager.default.setAttributes(
                [.modificationDate: Date()],
                ofItemAtPath: extractDir.path)
            return existing.path
        }

        try? FileManager.default.createDirectory(at: extractDir, withIntermediateDirectories: true)

        let p = Process()
        p.executableURL = URL(fileURLWithPath: "/usr/bin/unzip")
        p.arguments = ["-o", "-q", zipPath, "-d", extractDir.path]
        p.standardOutput = FileHandle.nullDevice
        p.standardError  = FileHandle.nullDevice
        do { try p.run() } catch {
            NSLog("%@", "[Libretro] /usr/bin/unzip failed to spawn: \(error)")
            return nil
        }
        p.waitUntilExit()
        if p.terminationStatus != 0 {
            NSLog("%@", "[Libretro] unzip exited \(p.terminationStatus) for \(zipPath)")
            return nil
        }
        // Best-effort LRU prune so this cache doesn't grow without
        // bound on a system with thousands of zipped ROMs.
        pruneExtractedCache(rootDir: appSupport)
        return findROMFile(in: extractDir)?.path
    }

    /// Cap on how many extracted-ROM directories we keep. Each dir is
    /// typically 1-4MB (uncompressed SNES) so 64 ≈ ~150-250MB worst
    /// case. Tuned for "user replays a bunch of games this session,
    /// don't pay the unzip cost twice" vs "don't fill the disk."
    private static let extractedCacheMaxEntries = 64

    /// Drop the oldest cached-extraction directories (by modification
    /// time, which loadGame touches on cache hit) until the directory
    /// count is back under the cap. Idempotent + best-effort: any
    /// errors removing a stale dir are swallowed.
    private static func pruneExtractedCache(rootDir: URL) {
        guard let entries = try? FileManager.default.contentsOfDirectory(
            at: rootDir,
            includingPropertiesForKeys: [.contentModificationDateKey, .isDirectoryKey]
        ) else { return }
        let dirs = entries.filter {
            (try? $0.resourceValues(forKeys: [.isDirectoryKey]).isDirectory) == true
        }
        guard dirs.count > extractedCacheMaxEntries else { return }
        let sorted = dirs.sorted {
            let a = (try? $0.resourceValues(forKeys: [.contentModificationDateKey]).contentModificationDate) ?? .distantPast
            let b = (try? $1.resourceValues(forKeys: [.contentModificationDateKey]).contentModificationDate) ?? .distantPast
            return a < b   // oldest first
        }
        let toDelete = sorted.prefix(dirs.count - extractedCacheMaxEntries)
        for url in toDelete {
            try? FileManager.default.removeItem(at: url)
        }
        if !toDelete.isEmpty {
            NSLog("%@", "[Libretro] extracted-ROM cache: pruned \(toDelete.count) old entries (cap=\(extractedCacheMaxEntries))")
        }
    }

    // ===== HTTP-fetched ROM cache (Phase 4: Master-Direct Streaming) =====
    //
    // libretro cores require a real local file path for retro_load_game.
    // In HTTP mode the resolver returns a URL like
    //   http://master:7979/media/stream/media/games/snes/Foo.zip
    // which we fetch synchronously to a SHA-keyed local cache and use
    // the cached path the rest of the way (existing ZIP extraction
    // applies if the inner file is a .zip). LRU-pruned at the same
    // cap as the extraction cache. Cache hits skip the network round
    // trip entirely.

    private static let fetchedCacheMaxEntries = 64

    /// SHA-keyed local cache path for an HTTP ROM URL. Returns the
    /// cached file's path on success (downloading if necessary), nil
    /// on any failure (network error, master 401/404, write failure).
    /// Synchronous — call from off the main thread (libretro init
    /// already happens on a background queue per LibretroCore.tuneIn).
    private static func fetchedROMPath(forURL urlString: String) -> String? {
        guard let url = URL(string: urlString) else { return nil }

        let appSupport = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask).first!
            .appendingPathComponent("KrevonPlayer", isDirectory: true)
            .appendingPathComponent("libretro/fetched", isDirectory: true)
        try? FileManager.default.createDirectory(at: appSupport, withIntermediateDirectories: true)

        // Cache key: SHA1 of the full URL string (collision-safe across
        // stations + handles URL-encoded spaces). Preserve the original
        // file extension so downstream .zip detection still works.
        let key = sha1Hex(urlString)
        let ext = (url.path as NSString).pathExtension
        let cacheFile = appSupport.appendingPathComponent("\(key).\(ext)")

        // Cache hit: touch mtime for LRU + return.
        if FileManager.default.fileExists(atPath: cacheFile.path) {
            try? FileManager.default.setAttributes(
                [.modificationDate: Date()],
                ofItemAtPath: cacheFile.path)
            return cacheFile.path
        }

        // Build the request with the auth header so master accepts it.
        var req = URLRequest(url: url)
        req.timeoutInterval = 60
        let secret = SettingsStore.shared.current.cachedMediaSecret
        if !secret.isEmpty {
            req.setValue(secret, forHTTPHeaderField: "X-Krevon-Media-Auth")
        }

        // Synchronous fetch via a semaphore (we're already on a worker
        // queue, this won't deadlock the main runloop).
        let sema = DispatchSemaphore(value: 0)
        var fetchedData: Data? = nil
        var statusCode: Int = 0
        // Pairing token for the server (2026-11-28) — same choke point
        // as URLSession.masterData, spelled out because this fetch is
        // a completion-handler task.
        MasterPairing.stamp(&req)
        let task = URLSession.shared.dataTask(with: req) { data, response, _ in
            defer { sema.signal() }
            if let http = response as? HTTPURLResponse {
                statusCode = http.statusCode
            }
            fetchedData = data
        }
        task.delegate = MasterPairing.redirectGuard   // no token across a redirect to another host
        task.resume()
        if sema.wait(timeout: .now() + 90) == .timedOut {
            // Don't leave the request running in the background to
            // pile up under retries / poor network.
            task.cancel()
            NSLog("%@", "[Libretro] fetchedROMPath: timed out after 90s for \(urlString)")
            return nil
        }

        guard 200..<300 ~= statusCode, let data = fetchedData else {
            NSLog("%@", "[Libretro] fetchedROMPath: HTTP \(statusCode) for \(urlString)")
            return nil
        }
        do {
            try data.write(to: cacheFile, options: .atomic)
        } catch {
            NSLog("%@", "[Libretro] fetchedROMPath: write failed: \(error)")
            return nil
        }
        pruneFetchedCache(rootDir: appSupport)
        NSLog("%@", "[Libretro] cached \(data.count) bytes from \(urlString) → \(cacheFile.lastPathComponent)")
        return cacheFile.path
    }

    /// LRU prune by mtime. Same shape as pruneExtractedCache but
    /// operates on files (not dirs). Best-effort.
    private static func pruneFetchedCache(rootDir: URL) {
        guard let entries = try? FileManager.default.contentsOfDirectory(
            at: rootDir,
            includingPropertiesForKeys: [.contentModificationDateKey, .isRegularFileKey]
        ) else { return }
        let files = entries.filter {
            (try? $0.resourceValues(forKeys: [.isRegularFileKey]).isRegularFile) == true
        }
        guard files.count > fetchedCacheMaxEntries else { return }
        let sorted = files.sorted {
            let a = (try? $0.resourceValues(forKeys: [.contentModificationDateKey]).contentModificationDate) ?? .distantPast
            let b = (try? $1.resourceValues(forKeys: [.contentModificationDateKey]).contentModificationDate) ?? .distantPast
            return a < b
        }
        let toDelete = sorted.prefix(files.count - fetchedCacheMaxEntries)
        for url in toDelete { try? FileManager.default.removeItem(at: url) }
        if !toDelete.isEmpty {
            NSLog("%@", "[Libretro] fetched-ROM cache: pruned \(toDelete.count) old entries (cap=\(fetchedCacheMaxEntries))")
        }
    }

    /// SHA1 of a string — fine for cache keying (no security need).
    /// CommonCrypto already imported at file top for save-state hashing.
    private static func sha1Hex(_ s: String) -> String {
        let data = Data(s.utf8)
        var digest = [UInt8](repeating: 0, count: Int(CC_SHA1_DIGEST_LENGTH))
        data.withUnsafeBytes { ptr in
            _ = CC_SHA1(ptr.baseAddress, CC_LONG(data.count), &digest)
        }
        return digest.map { String(format: "%02x", $0) }.joined()
    }

    /// First file in `dir` whose extension matches a known ROM type.
    private static func findROMFile(in dir: URL) -> URL? {
        let exts: Set<String> = [
            "smc","sfc","fig",     // SNES
            "nes","fds","unf","unif",
            "gb","gbc","gba",
            "md","smd","gen","bin",
            "sms","gg","sg",
            "pce",
            "n64","z64","v64",
            "a26","a78","lnx",
            "ngp","ngc","ws","wsc","col","int","vec","o2",
        ]
        let contents = (try? FileManager.default.contentsOfDirectory(at: dir, includingPropertiesForKeys: nil)) ?? []
        // Sort by size descending so multi-file archives with a tiny
        // README.txt + the actual ROM pick the ROM.
        let sorted = contents.sorted { (a, b) in
            let sa = (try? FileManager.default.attributesOfItem(atPath: a.path)[.size] as? Int) ?? 0
            let sb = (try? FileManager.default.attributesOfItem(atPath: b.path)[.size] as? Int) ?? 0
            return sa > sb
        }
        return sorted.first { exts.contains($0.pathExtension.lowercased()) }
    }

    /// Walk standard Mac install paths for a libretro core dylib by
    /// short name (e.g. "nestopia_libretro"). Returns nil if missing.
    /// The name comes from the station config, so it must be a bare
    /// core name ("nestopia_libretro"): an absolute path or "../" would
    /// let a config dlopen any library on the Mac. The file found must
    /// also really sit in a cores folder once links are resolved.
    static func resolveCoreURL(named core: String) -> URL? {
        guard core.range(of: "^[A-Za-z0-9_]+_libretro$", options: .regularExpression) != nil else {
            NSLog("%@", "[Libretro] refusing core name '\(core)' — not a plain <name>_libretro")
            return nil
        }
        let home = NSHomeDirectory()
        let folders = [
            "\(home)/Library/Application Support/RetroArch/cores",
            "/Applications/RetroArch.app/Contents/Resources/cores",
        ]
        for folder in folders {
            let path = "\(folder)/\(core).dylib"
            guard FileManager.default.fileExists(atPath: path) else { continue }
            let dir = URL(fileURLWithPath: folder, isDirectory: true)
                .resolvingSymlinksInPath().standardizedFileURL.path
            let file = URL(fileURLWithPath: path)
                .resolvingSymlinksInPath().standardizedFileURL
            guard file.deletingLastPathComponent().path == dir else {
                NSLog("%@", "[Libretro] refusing core '\(core)' — resolves outside \(folder)")
                continue
            }
            return file
        }
        return nil
    }

    /// Resolve the absolute master /media/stream URL for a station's
    /// ROM. Honors the operator's actual `library_roots.games` mapping
    /// by passing the station's rom_dir through verbatim (minus the
    /// /app/ prefix), instead of hardcoding `media/games/<sub>` —
    /// which broke when the wizard mapped `library_roots.games` to a
    /// non-lowercase folder like `/app/media/Games/`. The path that
    /// reaches master must match the library_roots-relative path the
    /// scanner indexed; case-mismatches 404 on case-sensitive
    /// filesystems.
    static func resolveRomURL(for station: Station) -> URL? {
        guard let romName = station.emulatorRom, !romName.isEmpty else { return nil }
        let settings = SettingsStore.shared.current
        let system = (station.emulatorSystem ?? "nes").lowercased()
        let raw = station.emulatorRomDir ?? "/app/media/games/\(system)"

        guard let masterURL = settings.masterURL,
              let baseURL = URL(string: masterURL) else {
            NSLog("[Libretro] no masterURL set — can't resolve ROM")
            return nil
        }

        // Strip the in-container `/app/` prefix to get the path master
        // serves under /media/stream/{path}. Anything that doesn't
        // start with /app/ falls back to the legacy lowercase
        // `media/games/<system>` shape so older non-wizard installs
        // still work.
        let prefix = "/app/"
        let romDirRel: String
        if raw.hasPrefix(prefix) {
            romDirRel = String(raw.dropFirst(prefix.count))
                .trimmingCharacters(in: CharacterSet(charactersIn: "/"))
        } else {
            // Pre-wizard / hand-rolled config — fall back to the old
            // hardcoded shape. system is already lowercased.
            romDirRel = "media/games/\(system)"
        }

        let cleanRom = romName.hasPrefix("/") ? String(romName.dropFirst()) : romName
        let segs = (romDirRel.split(separator: "/").map(String.init) + [cleanRom])
            .filter { !$0.isEmpty }
            .map { $0.addingPercentEncoding(withAllowedCharacters: .urlPathAllowed) ?? $0 }
        return URL(string: baseURL.absoluteString + "/media/stream/" + segs.joined(separator: "/"))
    }

    // MARK: - Core option overrides
    //
    // Cores ask the frontend for option values via GET_VARIABLE. We
    // own the strings the core caches (it stores the pointer, not a
    // copy), so we keep a permanent allocation per (key, value) pair.
    // If we ever change a value at runtime, free the old allocation
    // before replacing.

    private static var _coreOptionStrings: [String: UnsafeMutablePointer<CChar>] = [:]
    private static var _loggedVarKeys: Set<String> = []

    /// Return the value we want a given core option to take. Returning
    /// nil means "let the core use its hardcoded default".
    static func coreOptionValue(forKey key: String) -> String? {
        switch key {
        // ----- Mesen (unified NES + SNES + GB/GBC + PCE) -----
        // Lock NES region to NTSC so PAL ROMs don't auto-fall into
        // 50Hz mode (which would also break our 60Hz tick driver
        // assumption in startTicker). For NES-region ROMs this is a
        // no-op; for ambiguous ROMs it forces the right behavior.
        case "mesen_region":     return "NTSC"
        // Pixel-perfect output (no smoothing) — matches CRT-era
        // expectations + saves a smidge of CPU.
        case "mesen_ntsc_filter": return "Disabled"
        // Don't auto-overscan — we crop in our composite layer if
        // we ever want to. Show the full picture by default.
        case "mesen_overscan_vertical":   return "0"
        case "mesen_overscan_horizontal": return "0"
        // ----- Mesen-S (SNES core) -----
        // Force NTSC. Without this, Mesen-S auto-detected SMW (US ROM)
        // as PAL — 50fps + 239px height — which on a US-region game
        // can result in the game refusing to boot past a black screen.
        case "mesen-s_region": return "NTSC"
        // Random RAM at boot. Some SNES games (and most homebrew)
        // depend on uninitialized-RAM being random; all-zero RAM can
        // wedge them at the title screen.
        case "mesen-s_ramstate": return "Random Values"
        // No NTSC filter (pixel-perfect output, saves CPU).
        case "mesen-s_ntsc_filter": return "Disabled"
        // No overscan crop — show the full frame; we letterbox in
        // our compositor.
        case "mesen-s_overscan_horizontal": return "None"
        case "mesen-s_overscan_vertical":   return "None"
        // (Nestopia options removed — NES uses Mesen since 2026-04-25.
        // If we ever pin NES back to nestopia, restore the
        // 'nestopia_favored_system' = 'ntsc' + 'nestopia_select_adapter'
        // = 'ntsc' overrides for SMB1-style 2-player port polling.)
        default: return nil
        }
    }

    /// Get a stable C-string pointer for a (key, value). Cached so the
    /// core can hold the pointer indefinitely without it dangling.
    static func cString(forKey key: String, value: String) -> UnsafePointer<CChar>? {
        let cacheKey = "\(key)=\(value)"
        if let existing = _coreOptionStrings[cacheKey] {
            return UnsafePointer(existing)
        }
        guard let buf = strdup(value) else { return nil }
        _coreOptionStrings[cacheKey] = buf
        return UnsafePointer(buf)
    }

    private static func defaultCoreName(for system: String) -> String? {
        switch system {
        // Mesen family on libretro is split into TWO cores (the
        // unified Mesen 2 standalone hasn't been ported yet):
        //   mesen_libretro    = NES only  (Mesen v0.9.x)
        //   mesen-s_libretro  = SNES only (Mesen-S)
        // Both GPLv3, both small (~3MB), both user-installed via the
        // RetroArch Online Updater or libretro buildbot. Same legal
        // story for commercial release as a single unified core.
        case "nes":     return "mesen_libretro"
        // SNES: trying bsnes_mercury_performance — different PPU
        // implementation than mercury_balanced, may dodge the crash
        // we hit on _balanced (2026-04-25: re-attempting bsnes after
        // snes9x also produced black frames).
        case "snes":    return "bsnes_mercury_performance_libretro"
        // GB/GBC/PCE will need their own cores when added — Mesen-S
        // doesn't cover them. Common picks:
        //   gb/gbc → gambatte_libretro (GPLv2+)
        //   pce    → mednafen_pce_fast_libretro (GPLv2+)
        // Genesis Plus GX has a non-commercial license incompatible
        // with the commercial Mac product (same rule that ruled out
        // snes9x for SNES). Picodrive is LGPL/GPL, fully
        // dlopen-safe, and CoreInstaller fetches it from the libretro
        // buildbot. Slightly less accurate than Genesis Plus GX on a
        // few hard titles (32X, SVP) but covers the vast majority of
        // the Genesis library cleanly.
        case "genesis": return "picodrive_libretro"
        case "n64":     return "mupen64plus_next_libretro"
        case "ps1":     return "pcsx_rearmed_libretro"
        default:        return nil
        }
    }

    // MARK: - Game tick driver

    private func startTicker(fps: Double) {
        stopTicker()
        let interval = 1.0 / fps
        let timer = DispatchSource.makeTimerSource(queue: tickQueue)
        timer.schedule(deadline: .now(), repeating: interval, leeway: .milliseconds(0))
        timer.setEventHandler { [weak self] in
            self?.fnRun?()
        }
        timer.resume()
        tickTimer = timer
        NSLog(String(format: "[Libretro] tick driver started at %.4fHz (interval %.3fms)", fps, interval * 1000))
    }

    private func stopTicker() {
        tickTimer?.cancel()
        tickTimer = nil
    }

    // Called from the C trampoline.
    fileprivate func handleVideoRefresh(data: UnsafeRawPointer?, width: UInt32, height: UInt32, pitch: Int) {
        // A NULL data pointer is libretro's "use previous frame, just
        // increment the frame counter" signal (dupe frame, eg. NES on
        // skip-frame). Leave _latestFrame alone in that case.
        guard let src = data else { return }
        let h = Int(height)
        let byteCount = pitch * h
        let bytes = UnsafeBufferPointer(start: src.assumingMemoryBound(to: UInt8.self), count: byteCount)
        let copy = Data(buffer: bytes)
        let frame = VideoFrame(width: Int(width), height: h, pitch: pitch,
                               pixelFormat: pixelFormat, data: copy)
        frameLock.lock()
        let wasFirst = (_latestFrame == nil)
        _latestFrame = frame
        frameLock.unlock()
        // First frame post-tune-in — clear the channel-transition
        // black overlay. Subsequent frames during the same channel
        // session find the flag already cleared (idempotent).
        if wasFirst {
            Task { @MainActor in PlayerState.shared.endChannelTransition() }
        }
    }

    // MARK: - Internal: entry-point resolution

    private func resolveEntryPoints(handle: UnsafeMutableRawPointer) -> Bool {
        func sym<T>(_ name: String, _ type: T.Type) -> T? {
            guard let p = dlsym(handle, name) else {
                NSLog("%@", "[Libretro] missing symbol: \(name)")
                return nil
            }
            return unsafeBitCast(p, to: T.self)
        }
        fnSetEnvironment      = sym("retro_set_environment",        RetroSetEnvironmentFn.self)
        fnSetVideoRefresh     = sym("retro_set_video_refresh",      RetroSetVideoRefreshFn.self)
        fnSetAudioSample      = sym("retro_set_audio_sample",       RetroSetAudioSampleFn.self)
        fnSetAudioSampleBatch = sym("retro_set_audio_sample_batch", RetroSetAudioSampleBatchFn.self)
        fnSetInputPoll        = sym("retro_set_input_poll",         RetroSetInputPollFn.self)
        fnSetInputState       = sym("retro_set_input_state",        RetroSetInputStateFn.self)
        fnInit                = sym("retro_init",                   RetroInitFn.self)
        fnDeinit              = sym("retro_deinit",                 RetroDeinitFn.self)
        fnRun                 = sym("retro_run",                    RetroRunFn.self)
        fnGetSystemInfo       = sym("retro_get_system_info",        RetroGetSystemInfoFn.self)
        fnGetSystemAVInfo     = sym("retro_get_system_av_info",     RetroGetSystemAVInfoFn.self)
        fnLoadGame            = sym("retro_load_game",              RetroLoadGameFn.self)
        fnUnloadGame          = sym("retro_unload_game",            RetroUnloadGameFn.self)
        fnSerializeSize       = sym("retro_serialize_size",         RetroSerializeSizeFn.self)
        fnSerialize           = sym("retro_serialize",              RetroSerializeFn.self)
        fnUnserialize         = sym("retro_unserialize",            RetroUnserializeFn.self)
        fnSetControllerPortDevice = sym("retro_set_controller_port_device", RetroSetControllerPortDeviceFn.self)
        fnGetMemoryData       = sym("retro_get_memory_data",        RetroGetMemoryDataFn.self)
        fnGetMemorySize       = sym("retro_get_memory_size",        RetroGetMemorySizeFn.self)

        // The bare minimum we need to even claim a core "loaded".
        return fnSetEnvironment != nil && fnInit != nil && fnDeinit != nil
            && fnRun != nil && fnGetSystemInfo != nil && fnLoadGame != nil
    }

    private func clearEntryPoints() {
        fnSetEnvironment = nil; fnSetVideoRefresh = nil
        fnSetAudioSample = nil; fnSetAudioSampleBatch = nil
        fnSetInputPoll = nil; fnSetInputState = nil
        fnInit = nil; fnDeinit = nil; fnRun = nil
        fnGetSystemInfo = nil; fnGetSystemAVInfo = nil
        fnLoadGame = nil; fnUnloadGame = nil
        fnSerializeSize = nil; fnSerialize = nil; fnUnserialize = nil
        fnSetControllerPortDevice = nil
        fnGetMemoryData = nil; fnGetMemorySize = nil
    }

    // MARK: - Environment + directories

    private func prepareDirectoryStrings() {
        let appSupport = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask).first!
            .appendingPathComponent("KrevonPlayer", isDirectory: true)
        let systemDir = appSupport.appendingPathComponent("libretro/system", isDirectory: true)
        let saveDir   = appSupport.appendingPathComponent("savestates",      isDirectory: true)
        try? FileManager.default.createDirectory(at: systemDir, withIntermediateDirectories: true)
        try? FileManager.default.createDirectory(at: saveDir,   withIntermediateDirectories: true)

        systemDirCString = strdup(systemDir.path)
        saveDirCString   = strdup(saveDir.path)
    }

    // Called from the C trampoline below.
    fileprivate func handleEnvironment(cmd: UInt32, data: UnsafeMutableRawPointer?) -> Bool {
        switch Int32(cmd) {
        case Int32(RETRO_ENVIRONMENT_GET_SYSTEM_DIRECTORY):
            guard let data = data else { return false }
            data.assumingMemoryBound(to: UnsafePointer<CChar>?.self).pointee =
                UnsafePointer(systemDirCString)
            return true

        case Int32(RETRO_ENVIRONMENT_GET_SAVE_DIRECTORY):
            guard let data = data else { return false }
            data.assumingMemoryBound(to: UnsafePointer<CChar>?.self).pointee =
                UnsafePointer(saveDirCString)
            return true

        case Int32(RETRO_ENVIRONMENT_SET_PIXEL_FORMAT):
            guard let data = data else { return false }
            let fmt = data.load(as: retro_pixel_format.self)
            pixelFormat = fmt
            NSLog("%@", "[Libretro] core requested pixel_format=\(fmt.rawValue)")
            return true

        case Int32(RETRO_ENVIRONMENT_GET_VARIABLE):
            // Provide explicit values for known core options that
            // affect emulation correctness (notably 2-player port
            // polling on Nestopia for SMB1-style alternating games).
            // Unknown keys log once and return false so the core
            // uses its hardcoded default.
            guard let data = data else { return false }
            let varPtr = data.assumingMemoryBound(to: retro_variable.self)
            let key = varPtr.pointee.key.map { String(cString: $0) } ?? ""
            if let value = Self.coreOptionValue(forKey: key) {
                varPtr.pointee.value = Self.cString(forKey: key, value: value)
                return true
            }
            // Log once per unknown key so we can see what the core asked for.
            if !Self._loggedVarKeys.contains(key) {
                Self._loggedVarKeys.insert(key)
                NSLog("%@", "[Libretro] core asked for unknown option '\(key)' — using core default")
            }
            // CRITICAL: must NOT leave value as NULL even when returning
            // false. Spec says "if value is NULL, use default" — but
            // some cores (bsnes_mercury verified 2026-04-25) call
            // strcmp() on the value pointer unconditionally and SIGSEGV
            // on NULL. Hand back an empty string sentinel instead;
            // any sensible core treats "" as "no override" and falls
            // through to its built-in default.
            varPtr.pointee.value = Self.cString(forKey: "__empty__", value: "")
            return false

        case Int32(RETRO_ENVIRONMENT_GET_VARIABLE_UPDATE):
            guard let data = data else { return false }
            data.assumingMemoryBound(to: Bool.self).pointee = false
            return true

        case Int32(RETRO_ENVIRONMENT_GET_LANGUAGE):
            guard let data = data else { return false }
            data.assumingMemoryBound(to: UInt32.self).pointee = RETRO_LANGUAGE_ENGLISH.rawValue
            return true

        case Int32(RETRO_ENVIRONMENT_GET_LOG_INTERFACE):
            // retro_log_printf_t is a variadic C function pointer, which
            // Swift can't represent as a @convention(c) closure (variadics
            // aren't expressible). Return false so the core falls back to
            // its built-in stderr logger — adequate for a player that
            // ships logs to Console.app via stderr capture anyway.
            return false

        case Int32(RETRO_ENVIRONMENT_GET_RUMBLE_INTERFACE),
             Int32(RETRO_ENVIRONMENT_GET_LED_INTERFACE),
             Int32(RETRO_ENVIRONMENT_GET_INPUT_BITMASKS),
             Int32(RETRO_ENVIRONMENT_GET_PERF_INTERFACE):
            return false

        case Int32(RETRO_ENVIRONMENT_SET_INPUT_DESCRIPTORS),
             Int32(RETRO_ENVIRONMENT_SET_CONTROLLER_INFO),
             Int32(RETRO_ENVIRONMENT_SET_GEOMETRY),
             Int32(RETRO_ENVIRONMENT_SET_VARIABLES),
             Int32(RETRO_ENVIRONMENT_SET_CORE_OPTIONS),
             Int32(RETRO_ENVIRONMENT_SET_CORE_OPTIONS_V2),
             Int32(RETRO_ENVIRONMENT_SET_MEMORY_MAPS),
             Int32(RETRO_ENVIRONMENT_SET_SUPPORT_NO_GAME):
            // Acknowledged but not acted on at M-LR-1.
            return true

        default:
            // Silent on unknown — every libretro frontend gets dozens of
            // these per init for features it doesn't support.
            return false
        }
    }
}

// MARK: - C trampolines
//
// @convention(c) closures cannot capture context, so the C-callable
// environment + log functions are file-scope and forward into the
// singleton.

private let LibretroCore_environmentCallback: retro_environment_t = { cmd, data in
    return LibretroCore.shared.handleEnvironment(cmd: cmd, data: data)
}

// (No log-callback trampoline — see GET_LOG_INTERFACE handler above
// for why; cores fall back to stderr logging.)

private let LibretroCore_videoRefreshCallback: retro_video_refresh_t = { data, width, height, pitch in
    LibretroCore.shared.handleVideoRefresh(data: data, width: width, height: height, pitch: pitch)
}

// Audio + input callbacks: stubbed for M-LR-2 (video only). M-LR-3
// fills in audio, M-LR-4 fills in input. They're wired now so the
// core doesn't see NULL function pointers at retro_load_game time.

private let LibretroCore_audioSampleCallback: retro_audio_sample_t = { _, _ in
    // Per-sample variant (rarely used by NES cores; batch is preferred).
}

private let LibretroCore_audioSampleBatchCallback: retro_audio_sample_batch_t = { data, frames in
    if let data = data {
        LibretroAudio.shared.pushSamples(data, frames: Int(frames))
    }
    return Int(frames)
}

private let LibretroCore_inputPollCallback: retro_input_poll_t = {
    LibretroInput.shared.poll()
}

private let LibretroCore_inputStateCallback: retro_input_state_t = { port, device, index, id in
    return LibretroInput.shared.state(port: port, device: device, index: index, id: id)
}
