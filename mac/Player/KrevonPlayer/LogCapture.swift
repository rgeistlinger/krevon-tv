// LogCapture.swift
//
// Captures the player's NSLog / stderr output to a real file so the
// portal's Logs page can tail it. Without this, NSLog only goes to
// the macOS unified log, which is queryable via `log show` but not
// via a simple file-tail HTTP endpoint.
//
// Approach: at app launch, redirect file-descriptor 2 (stderr) to an
// append-mode file. NSLog writes to stderr internally, so all our
// logging immediately starts landing in the file with no per-call-
// site change.
//
// Trade-off: terminal launches lose live stderr in the terminal
// (NSLog output now goes to the file instead). To follow logs live
// from terminal: `tail -f ~/Library/Application Support/KrevonPlayer/logs/krevonplayer.log`
//
// Rotation: by size, at launch and while running. When the live file
// passes `maxBytes` it becomes krevonplayer.log.1 (.1 → .2, … up to
// `keepRotated` old files; the oldest is dropped), so a TV that runs
// for weeks keeps at most (keepRotated + 1) × maxBytes of log.
//
// Rotating under a running process is safe here because the redirect
// is at file-descriptor level: the old file is renamed (fd 2 keeps
// writing to it, under its new name), a fresh krevonplayer.log is
// opened, and dup2() swaps it onto fd 2 atomically. Every write lands
// in one file or the other; nothing is buffered across the swap
// (stderr is line-buffered, NSLog writes whole lines).

import Foundation

enum LogCapture {

    /// `~/Library/Application Support/KrevonPlayer/logs/`
    static var logsDir: URL {
        Storage.root.appendingPathComponent("logs", isDirectory: true)
    }

    private static let liveName = "krevonplayer.log"

    /// `~/Library/Application Support/KrevonPlayer/logs/krevonplayer.log`
    static var liveLogFile: URL {
        logsDir.appendingPathComponent(liveName, isDirectory: false)
    }

    /// Cap before rotation. 8 MB matches the master player's
    /// RotatingFileHandler defaults (5 MB × 5 backups), generous
    /// for our single-user case.
    private static let maxBytes: Int64 = 8 * 1024 * 1024

    /// How many rotated files to keep (krevonplayer.log.1 … .N).
    private static let keepRotated = 3

    /// How often the running app checks the live file's size.
    private static let checkIntervalSeconds = 60

    /// `krevonplayer.log.<n>` — n = 1 is the most recent old file.
    private static func rotatedFile(_ n: Int) -> URL {
        logsDir.appendingPathComponent("\(liveName).\(n)", isDirectory: false)
    }

    /// Allowlist of file basenames the /system/logs endpoint may serve.
    /// Anything outside this list is rejected — same defense-in-depth
    /// posture as master's logs.py.
    static let allowedNames: Set<String> = Set(
        [liveName] + (1...keepRotated).map { "\(liveName).\($0)" })

    /// Idempotent: safe to call multiple times. First call sets up file
    /// logging; subsequent calls no-op.
    private static var didStart = false

    /// Size check while running. Held for the life of the process.
    private static var rotateTimer: DispatchSourceTimer?
    private static let rotateQueue = DispatchQueue(
        label: "org.krevon.player.log-rotate", qos: .utility)

    static func start() {
        guard !didStart else { return }
        didStart = true

        let fm = FileManager.default
        try? fm.createDirectory(at: logsDir, withIntermediateDirectories: true)

        // Rotate at launch if the live file is too large.
        if let attrs = try? fm.attributesOfItem(atPath: liveLogFile.path),
           let size = attrs[.size] as? NSNumber,
           size.int64Value > maxBytes {
            shiftRotatedFiles()
        }

        // Open the live file in append mode and dup2 it onto stderr.
        // C-level open + dup2 — we want fd-level redirection so every
        // write to fd 2 (NSLog, fputs(stderr), os_log fallback, etc.)
        // lands here without per-call-site involvement.
        let fd = open(liveLogFile.path, O_WRONLY | O_APPEND | O_CREAT, 0o644)
        guard fd >= 0 else {
            NSLog("%@", "[LogCapture] WARNING: could not open log file at \(liveLogFile.path)")
            return
        }
        // Line-buffer stderr so the file gets each NSLog as it happens
        // (default fully-buffered would mean entries don't appear in
        // tail -f until the buffer fills).
        setvbuf(stderr, nil, _IOLBF, 0)
        if dup2(fd, STDERR_FILENO) < 0 {
            NSLog("[LogCapture] WARNING: dup2 failed redirecting stderr")
            close(fd)
            return
        }
        close(fd)

        // First write hits the file via the redirected stderr.
        NSLog("%@", "[LogCapture] file logging started → \(liveLogFile.path)")

        // Keep the file bounded while the app runs (a TV stays up for
        // weeks between launches).
        let timer = DispatchSource.makeTimerSource(queue: rotateQueue)
        timer.schedule(deadline: .now() + .seconds(checkIntervalSeconds),
                       repeating: .seconds(checkIntervalSeconds),
                       leeway: .seconds(5))
        timer.setEventHandler { rotateIfNeeded() }
        timer.resume()
        rotateTimer = timer
    }

    // MARK: - Rotation

    /// krevonplayer.log → .1, .1 → .2, …; the oldest is dropped. The
    /// caller opens a fresh live file afterwards.
    private static func shiftRotatedFiles() {
        let fm = FileManager.default
        try? fm.removeItem(at: rotatedFile(keepRotated))
        for n in stride(from: keepRotated - 1, through: 1, by: -1) {
            try? fm.moveItem(at: rotatedFile(n), to: rotatedFile(n + 1))
        }
        try? fm.moveItem(at: liveLogFile, to: rotatedFile(1))
    }

    /// Runs on `rotateQueue`. Rotates when what stderr is writing to
    /// has grown past `maxBytes`.
    private static func rotateIfNeeded() {
        // Ask the descriptor, not the path: it is what grows, whatever
        // has happened to the name since.
        var st = stat()
        guard fstat(STDERR_FILENO, &st) == 0,
              (st.st_mode & S_IFMT) == S_IFREG,
              Int64(st.st_size) > maxBytes else { return }

        // Open the replacement first, under a temporary name. If that
        // fails (disk full, permissions) nothing has been renamed and
        // logging carries on in the current file.
        let fresh = logsDir.appendingPathComponent("\(liveName).new", isDirectory: false)
        let fd = open(fresh.path, O_WRONLY | O_APPEND | O_CREAT | O_TRUNC, 0o644)
        guard fd >= 0 else { return }

        shiftRotatedFiles()
        if rename(fresh.path, liveLogFile.path) != 0 {
            // The new file could not be put in place: keep writing
            // where stderr already points (that file is now
            // krevonplayer.log.1) and try again at the next check.
            close(fd)
            unlink(fresh.path)
            return
        }
        // Atomic swap: writes before this line are in the old file
        // (now krevonplayer.log.1), writes after it in the new one.
        let swapped = dup2(fd, STDERR_FILENO) >= 0
        close(fd)
        if swapped {
            NSLog("%@", "[LogCapture] log rotated at \(maxBytes / (1024 * 1024)) MB — previous log is \(liveName).1 (keeping \(keepRotated))")
        }
    }

    // MARK: - Read-side helpers (used by /system/logs endpoint)

    struct AvailableFile: Codable {
        let name: String
        let sizeBytes: Int64
        let modified: Double  // unix epoch seconds, master's shape
    }

    static func availableFiles() -> [AvailableFile] {
        let fm = FileManager.default
        guard let entries = try? fm.contentsOfDirectory(atPath: logsDir.path) else { return [] }
        var out: [AvailableFile] = []
        for name in entries where allowedNames.contains(name) {
            let url = logsDir.appendingPathComponent(name)
            if let attrs = try? fm.attributesOfItem(atPath: url.path) {
                let bytes = (attrs[.size] as? NSNumber)?.int64Value ?? 0
                let mtime = (attrs[.modificationDate] as? Date)?.timeIntervalSince1970 ?? 0
                out.append(AvailableFile(name: name, sizeBytes: bytes, modified: mtime))
            }
        }
        // Live file first, then rotated by name (.1 = newest old file).
        return out.sorted {
            if $0.name == liveName { return true }
            if $1.name == liveName { return false }
            return $0.name < $1.name
        }
    }

    /// Resolve a `?file=` parameter to an absolute path. Validates
    /// against the allowlist; returns nil for invalid names.
    static func resolveFile(_ name: String?) -> URL? {
        let effective = (name?.isEmpty ?? true || name == "current") ? liveName : name!
        guard allowedNames.contains(effective) else { return nil }
        return logsDir.appendingPathComponent(effective)
    }

    static func readLastLines(_ url: URL, count: Int) -> [String] {
        guard let data = try? String(contentsOf: url, encoding: .utf8) else { return [] }
        let lines = data.split(separator: "\n", omittingEmptySubsequences: false).map(String.init)
        if count >= lines.count { return lines.map(redactSecrets) }
        return Array(lines.suffix(count)).map(redactSecrets)
    }

    /// The whole file as served by /system/logs/download, redacted.
    static func readRedacted(_ url: URL) -> Data? {
        guard let raw = try? Data(contentsOf: url) else { return nil }
        return Data(redactSecrets(String(decoding: raw, as: UTF8.self)).utf8)
    }

    /// The setup PIN is written to the system log only, but log files
    /// from earlier versions carry it in plain text ("setup PIN …
    /// 123456"). Whatever the served log holds, those digits never
    /// leave this Mac.
    private static let pinPattern = try? NSRegularExpression(
        pattern: "(setup PIN[^0-9\\n]{0,24})[0-9]{6}", options: [.caseInsensitive])

    static func redactSecrets(_ text: String) -> String {
        guard let re = pinPattern, text.range(of: "setup PIN", options: .caseInsensitive) != nil
        else { return text }
        let range = NSRange(text.startIndex..., in: text)
        return re.stringByReplacingMatches(in: text, range: range, withTemplate: "$1******")
    }
}
