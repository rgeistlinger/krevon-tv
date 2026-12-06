//
//  CoreInstaller.swift
//  KrevonPlayer
//
//  Detects + downloads the libretro emulator cores Krevon uses for
//  game rentals. Cores can't be bundled inside the app (GPLv2 / v3
//  licensing makes redistribution complicated), so the First-Run
//  wizard offers a one-click install that fetches each core's dylib
//  directly from the libretro buildbot.
//
//  Currently supported systems:
//    NES     → mesen_libretro                      (~4 MB)
//    SNES    → bsnes_mercury_performance_libretro  (~7 MB)
//    Genesis → picodrive_libretro                  (~2 MB)
//
//  Licences (corrected 2026-11-28): Mesen and bsnes Mercury are GPL-3.0.
//  Picodrive is NOT LGPL/GPL as this comment used to say: its licence
//  allows non-commercial use only ("may not be sold, nor used in a
//  commercial product"). Genesis Plus GX has the same restriction.
//  Decision 2026-11-28: games are an optional add-on and Krevon is
//  given away, so the cores stay something the USER installs from the
//  libretro project — Krevon neither ships nor hosts them — and the
//  label says Picodrive is non-commercial. If Krevon were ever sold,
//  Picodrive would have to go first (BlastEm, GPL-3.0, is the freely
//  licensed Genesis core). The Linux core list follows the same
//  thinking (see krevon/qt/tuner.py).
//
//  Install layout:
//    ~/Library/Application Support/RetroArch/cores/
//        mesen_libretro.dylib
//        bsnes_mercury_performance_libretro.dylib
//        picodrive_libretro.dylib
//
//  This is one of the canonical paths LibretroCore.resolveCoreURL
//  walks at tune-time, so cores dropped here are immediately usable
//  with no additional configuration.

import Foundation

struct LibretroCoreSpec {
    let id: String          // stable wizard key (e.g. "mesen")
    let displayName: String // user-facing label
    let system: String      // "nes" / "snes"
    let dylibName: String   // expected on-disk filename
    let downloadURL: URL    // libretro buildbot zip URL
}

enum CoreInstaller {

    /// The buildbot folder for the architecture this app runs as. A core
    /// is loaded into the app, so it must match it: arm64 on Apple
    /// Silicon, x86_64 on Intel (the app is universal since 2026-11-28).
    static let buildbotArch: String = {
        #if arch(x86_64)
        return "x86_64"
        #else
        return "arm64"
        #endif
    }()

    private static func buildbot(_ file: String) -> URL {
        URL(string: "https://buildbot.libretro.com/nightly/apple/osx/\(buildbotArch)/latest/\(file)")!
    }

    static let supported: [LibretroCoreSpec] = [
        LibretroCoreSpec(
            id: "mesen",
            displayName: "Mesen (NES)",
            system: "nes",
            dylibName: "mesen_libretro.dylib",
            // Official libretro buildbot, for this Mac's architecture.
            downloadURL: buildbot("mesen_libretro.dylib.zip")
        ),
        LibretroCoreSpec(
            id: "bsnes_mercury_performance",
            displayName: "bsnes Mercury (SNES)",
            system: "snes",
            dylibName: "bsnes_mercury_performance_libretro.dylib",
            downloadURL: buildbot("bsnes_mercury_performance_libretro.dylib.zip")
        ),
        LibretroCoreSpec(
            id: "picodrive",
            displayName: "Picodrive (Genesis / Mega Drive) — non-commercial licence",
            system: "genesis",
            dylibName: "picodrive_libretro.dylib",
            // Picodrive (LGPL/GPL). Runtime-dlopen — same legal
            // posture as our SNES + NES picks. Genesis Plus GX would
            // be more accurate on a few hard titles (SVP Virtua Racing,
            // 32X) but its non-commercial license is incompatible with
            // the commercial Mac product, so we use picodrive on both
            // platforms.
            downloadURL: buildbot("picodrive_libretro.dylib.zip")
        ),
    ]

    /// Standard install dir under the user's Application Support.
    /// Created on first install if missing. Mirrors what RetroArch
    /// uses, so a user who already has cores there gets ✓ instantly.
    static var installDirectory: URL {
        let appSupport = FileManager.default.urls(
            for: .applicationSupportDirectory, in: .userDomainMask
        ).first!
        return appSupport
            .appendingPathComponent("RetroArch")
            .appendingPathComponent("cores")
    }

    static func installedPath(for spec: LibretroCoreSpec) -> URL {
        installDirectory.appendingPathComponent(spec.dylibName)
    }

    static func isInstalled(_ spec: LibretroCoreSpec) -> Bool {
        FileManager.default.fileExists(atPath: installedPath(for: spec).path)
    }

    /// Download + unzip a core into installDirectory. Returns the
    /// final on-disk URL on success; throws on any I/O failure.
    static func install(_ spec: LibretroCoreSpec) async throws -> URL {
        let dest = installedPath(for: spec)
        try FileManager.default.createDirectory(
            at: installDirectory,
            withIntermediateDirectories: true,
        )

        // Download the .zip to a temp path.
        NSLog("%@", "[CoreInstaller] downloading \(spec.id) from \(spec.downloadURL.absoluteString)")
        let (tempZipURL, response) = try await URLSession.shared.download(from: spec.downloadURL)
        defer { try? FileManager.default.removeItem(at: tempZipURL) }
        if let http = response as? HTTPURLResponse, http.statusCode != 200 {
            throw NSError(
                domain: "CoreInstaller", code: http.statusCode,
                userInfo: [NSLocalizedDescriptionKey: "buildbot returned HTTP \(http.statusCode)"])
        }

        // Unzip via /usr/bin/unzip — Foundation has no built-in zip
        // reader and bringing in a third-party dependency for one
        // tiny inflate is overkill. /usr/bin/unzip is on every Mac.
        let scratchDir = FileManager.default.temporaryDirectory
            .appendingPathComponent("krevon-core-unzip-\(UUID().uuidString)")
        try FileManager.default.createDirectory(
            at: scratchDir, withIntermediateDirectories: true,
        )
        defer { try? FileManager.default.removeItem(at: scratchDir) }

        let unzip = Process()
        unzip.executableURL = URL(fileURLWithPath: "/usr/bin/unzip")
        unzip.arguments = ["-o", "-q", tempZipURL.path, "-d", scratchDir.path]
        unzip.standardOutput = Pipe()
        unzip.standardError = Pipe()
        try unzip.run()
        unzip.waitUntilExit()
        guard unzip.terminationStatus == 0 else {
            throw NSError(
                domain: "CoreInstaller", code: Int(unzip.terminationStatus),
                userInfo: [NSLocalizedDescriptionKey: "unzip failed (exit \(unzip.terminationStatus))"])
        }

        // Find the .dylib inside (zips usually contain a single file
        // matching dylibName, but be defensive in case the buildbot
        // ever wraps in a subdir).
        let extracted = try FileManager.default
            .contentsOfDirectory(at: scratchDir, includingPropertiesForKeys: nil)
        let dylib = extracted.first {
            $0.lastPathComponent == spec.dylibName
        } ?? extracted.first { $0.pathExtension == "dylib" }
        guard let dylib else {
            throw NSError(
                domain: "CoreInstaller", code: 1,
                userInfo: [NSLocalizedDescriptionKey: "no .dylib found in zip"])
        }

        if FileManager.default.fileExists(atPath: dest.path) {
            try FileManager.default.removeItem(at: dest)
        }
        try FileManager.default.moveItem(at: dylib, to: dest)

        // Strip the quarantine attribute the downloaded file inherits
        // from URLSession. Without this, dlopen rejects the dylib
        // with the "from internet" GateKeeper error on first load.
        let xattr = Process()
        xattr.executableURL = URL(fileURLWithPath: "/usr/bin/xattr")
        xattr.arguments = ["-d", "com.apple.quarantine", dest.path]
        xattr.standardOutput = Pipe()
        xattr.standardError = Pipe()
        try? xattr.run()
        xattr.waitUntilExit()
        // xattr returns non-zero if the attr wasn't there — that's
        // fine, just means we got a clean download. Don't surface.

        NSLog("%@", "[CoreInstaller] installed \(spec.dylibName) at \(dest.path)")
        return dest
    }
}
