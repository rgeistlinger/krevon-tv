//
//  ServerSupervisor.swift
//  Krevon Server
//
//  Runs the server (headless_server.py) and keeps it running.
//
//  - The server asks to be started again by exiting with 75, after its
//    first setup (krevon/install_kind.py RESTART_EXIT_CODE): started
//    again at once.
//  - Any other exit the app didn't ask for is a crash: started again
//    after 2 s, then 4, 8... up to a minute while it keeps failing; a
//    run of five minutes resets the wait.
//  - Stopping (Quit, Restart) sends SIGTERM and waits up to 15 s for
//    the server to finish what it's writing, then SIGKILL — for the
//    server and every process it started (encoders and the like), which
//    a killed server can no longer stop itself.
//  - An exit is acted on only when it is the current server's: after a
//    restart, the old server's late "exited" must not discard the new
//    one (the same bug the Windows tray app had).
//  - The server is given this app's process id (KREVON_SUPERVISOR_PID)
//    and stops itself when the app is gone. A server left running by an
//    earlier start of the app (older servers didn't stop by themselves)
//    is stopped before this one starts: 2026-12-02, the Intel test
//    server: WindowServer crashed, macOS ended the session and quit the
//    app but not the server; the app, started again, found the port
//    taken every minute, and nothing kept the Mac awake for the server.
//
//  Its output (the server's whole log) goes to
//  ~/Library/Logs/Krevon Server/server.log, rotated at 20 MB.
//

import AppKit
import Foundation

@MainActor
final class ServerSupervisor: ObservableObject {

    enum State: Equatable {
        case stopped
        case starting
        case running
        case waiting(String)    // after a crash, before starting again
    }

    static let restartExitCode: Int32 = 75
    static let portTakenExitCode: Int32 = 76   // another program has the port

    @Published private(set) var state: State = .stopped
    @Published private(set) var port: Int = 7979
    @Published private(set) var needsSetup = false

    private var process: Process?
    private var wantRunning = false
    private var stopping = false
    private var startedAt: Date?
    private var crashWait: TimeInterval = 0
    private var pending: Task<Void, Never>?
    private var openedSetup = false

    var portalURL: URL { URL(string: "http://localhost:\(port)/")! }

    // MARK: - Control

    func start() {
        wantRunning = true
        guard process == nil else { return }
        pending?.cancel()
        pending = Task { [weak self] in
            let stopped = await Self.stopOrphanedServers()
            guard let self, !Task.isCancelled, self.wantRunning, self.process == nil else { return }
            self.logStopped(stopped)
            self.launch()
        }
    }

    func stop(then: (@MainActor () -> Void)? = nil) {
        wantRunning = false
        pending?.cancel()
        terminate { [weak self] in
            self?.state = .stopped
            then?()
        }
    }

    func restart() {
        pending?.cancel()
        crashWait = 0
        terminate { [weak self] in
            guard let self else { return }
            self.wantRunning = true
            self.launch()
        }
    }

    // MARK: - Launching

    private func launch() {
        Places.makeFolders()
        rotateLog()
        port = Places.configuredPort()
        state = .starting

        let p = Process()
        p.executableURL = Places.python
        p.arguments = [Places.code.appendingPathComponent("headless_server.py").path]
        p.currentDirectoryURL = Places.data
        p.environment = environment()

        if let log = try? FileHandle(forWritingTo: logURL()) {
            log.seekToEndOfFile()
            p.standardOutput = log
            p.standardError = log
        }
        p.terminationHandler = { [weak self] done in
            let status = done.terminationStatus
            let signalled = done.terminationReason == .uncaughtSignal
            let pid = done.processIdentifier
            Task { @MainActor in self?.exited(pid: pid, status: status, signalled: signalled) }
        }
        do {
            try p.run()
        } catch {
            appendToLog("Krevon Server: could not start the server: \(error.localizedDescription)")
            process = nil
            scheduleAfterCrash(reason: "could not start")
            return
        }
        process = p
        startedAt = Date()
        watchUntilUp(p)
    }

    private func environment() -> [String: String] {
        let home = FileManager.default.homeDirectoryForCurrentUser.path
        var env: [String: String] = [
            "HOME": home,
            "USER": NSUserName(),
            "LANG": "en_US.UTF-8",
            "PATH": [Places.tools.path, "/usr/bin", "/bin", "/usr/sbin", "/sbin"].joined(separator: ":"),
            "PYTHONUTF8": "1",
            "PYTHONNOUSERSITE": "1",
            "PYTHONPYCACHEPREFIX": Places.pycache.path,
            "KREVON_INSTALL": "mac-app",
            // The server stops itself when this app is gone.
            "KREVON_SUPERVISOR_PID": String(ProcessInfo.processInfo.processIdentifier),
            "KREVON_TOOLS_DIR": Places.tools.path,
            "KREVON_VIDEO_ENCODER": "auto",
            "TESSDATA_PREFIX": Places.tessdata.path,
        ]
        if let media = Settings.shared.mediaFolder, !media.isEmpty {
            env["KREVON_MEDIA_ROOT"] = media
        }
        // Always the user's own temp folder: tesseract's Leptonica turns
        // a /tmp/... path into that folder on macOS, so a picture written
        // to the real /tmp (Python's choice without TMPDIR) can't be read
        // back (2026-12-02, picture subtitles).
        env["TMPDIR"] = ProcessInfo.processInfo.environment["TMPDIR"] ?? NSTemporaryDirectory()
        return env
    }

    /// "Running" once the portal answers; opens the setup wizard in the
    /// browser the first time a new server comes up.
    private func watchUntilUp(_ p: Process) {
        let url = URL(string: "http://127.0.0.1:\(port)/system/setup/status")!
        pending = Task { [weak self] in
            for _ in 0..<180 {
                try? await Task.sleep(for: .seconds(1))
                if Task.isCancelled { return }
                guard let self, self.process === p else { return }
                guard let (data, resp) = try? await URLSession.shared.data(from: url),
                      (resp as? HTTPURLResponse)?.statusCode == 200 else { continue }
                let obj = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any]
                self.needsSetup = (obj?["setup_required"] as? Bool) ?? false
                self.state = .running
                if self.needsSetup && !self.openedSetup {
                    self.openedSetup = true
                    NSWorkspace.shared.open(self.portalURL)
                }
                return
            }
        }
    }

    // MARK: - Exits

    private func exited(pid: pid_t, status: Int32, signalled: Bool) {
        // Not the server running now (an earlier one, stopped for a
        // restart, reporting late): nothing to do.
        guard let current = process, current.processIdentifier == pid else { return }
        process = nil
        if stopping { return }
        guard wantRunning else {
            state = .stopped
            return
        }
        if status == Self.restartExitCode && !signalled {
            appendToLog("Krevon Server: the server asked to be started again")
            crashWait = 0
            launch()
            return
        }
        if status == Self.portTakenExitCode && !signalled {
            pending = Task { [weak self] in
                // Our own server left running from before has the port:
                // stop it and start at once.
                let stopped = await Self.stopOrphanedServers()
                guard !Task.isCancelled, let self, self.wantRunning, self.process == nil else { return }
                if !stopped.isEmpty {
                    self.logStopped(stopped)
                    self.launch()
                    return
                }
                self.appendToLog("Krevon Server: port \(self.port) is taken by another program")
                self.state = .waiting("Port \(self.port) is taken by another program (a Krevon player?); trying again in a minute")
                try? await Task.sleep(for: .seconds(60))
                guard !Task.isCancelled, self.wantRunning, self.process == nil else { return }
                self.launch()
            }
            return
        }
        if let started = startedAt, Date().timeIntervalSince(started) > 300 {
            crashWait = 0
        }
        let how = signalled ? "was stopped by signal \(status)" : "stopped unexpectedly (exit \(status))"
        appendToLog("Krevon Server: the server \(how)")
        scheduleAfterCrash(reason: how)
    }

    private func scheduleAfterCrash(reason: String) {
        crashWait = crashWait == 0 ? 2 : min(60, crashWait * 2)
        let wait = crashWait
        state = .waiting("The server \(reason); starting it again in \(Int(wait)) s")
        pending = Task { [weak self] in
            try? await Task.sleep(for: .seconds(wait))
            guard !Task.isCancelled, let self, self.wantRunning, self.process == nil else { return }
            self.launch()
        }
    }

    // MARK: - Servers left running

    private func logStopped(_ pids: [pid_t]) {
        for pid in pids {
            appendToLog("Krevon Server: stopped a server left running by an earlier start of this app (process \(pid))")
        }
    }

    /// Servers from this app (its Python running its headless_server.py)
    /// whose app is gone: their parent is launchd.
    nonisolated static func orphanedServers(python: String, script: String) -> [pid_t] {
        let ps = Process()
        ps.executableURL = URL(fileURLWithPath: "/bin/ps")
        ps.arguments = ["-ww", "-A", "-o", "pid=,ppid=,command="]
        let pipe = Pipe()
        ps.standardOutput = pipe
        ps.standardError = FileHandle.nullDevice
        do { try ps.run() } catch { return [] }
        let data = pipe.fileHandleForReading.readDataToEndOfFile()
        ps.waitUntilExit()
        return orphans(inPsOutput: String(decoding: data, as: UTF8.self),
                       python: python, script: script)
    }

    nonisolated static func orphans(inPsOutput text: String, python: String, script: String) -> [pid_t] {
        var found: [pid_t] = []
        for line in text.split(separator: "\n") {
            let parts = line.split(separator: " ", maxSplits: 2, omittingEmptySubsequences: true)
            guard parts.count == 3, let pid = pid_t(parts[0]), let ppid = pid_t(parts[1]) else { continue }
            let command = String(parts[2])
            if ppid == 1 && command.hasPrefix(python + " ") && command.contains(script) {
                found.append(pid)
            }
        }
        return found
    }

    /// SIGTERM each (the server finishes what it's writing and stops its
    /// helpers), SIGKILL after 15 s. Returns the ones stopped.
    nonisolated static func stopOrphanedServers() async -> [pid_t] {
        let pids = orphanedServers(python: Places.python.path,
                                   script: Places.code.appendingPathComponent("headless_server.py").path)
        for pid in pids { kill(pid, SIGTERM) }
        for pid in pids {
            for _ in 0..<150 where kill(pid, 0) == 0 {
                try? await Task.sleep(for: .milliseconds(100))
            }
            if kill(pid, 0) == 0 { killWithChildren(pid) }
        }
        return pids
    }

    /// Every process below `root` (children, grandchildren…).
    nonisolated static func descendants(of root: pid_t) -> [pid_t] {
        let ps = Process()
        ps.executableURL = URL(fileURLWithPath: "/bin/ps")
        ps.arguments = ["-A", "-o", "pid=,ppid="]
        let pipe = Pipe()
        ps.standardOutput = pipe
        ps.standardError = FileHandle.nullDevice
        do { try ps.run() } catch { return [] }
        let data = pipe.fileHandleForReading.readDataToEndOfFile()
        ps.waitUntilExit()
        return descendants(of: root, inPsOutput: String(decoding: data, as: UTF8.self))
    }

    nonisolated static func descendants(of root: pid_t, inPsOutput text: String) -> [pid_t] {
        var children: [pid_t: [pid_t]] = [:]
        for line in text.split(separator: "\n") {
            let parts = line.split(separator: " ", omittingEmptySubsequences: true)
            guard parts.count >= 2, let pid = pid_t(parts[0]), let ppid = pid_t(parts[1]) else { continue }
            children[ppid, default: []].append(pid)
        }
        var out: [pid_t] = []
        var queue = children[root] ?? []
        var seen: Set<pid_t> = [root]
        while let pid = queue.popLast() {
            guard seen.insert(pid).inserted else { continue }
            out.append(pid)
            queue += children[pid] ?? []
        }
        return out
    }

    /// SIGKILL a server that didn't stop, and everything it started. The
    /// list is taken first: once the server is gone its children belong
    /// to launchd and can no longer be told apart.
    nonisolated static func killWithChildren(_ pid: pid_t) {
        let below = descendants(of: pid)
        kill(pid, SIGKILL)
        for child in below { kill(child, SIGKILL) }
    }

    // MARK: - Stopping

    private func terminate(then done: @escaping @MainActor () -> Void) {
        guard let p = process, p.isRunning else {
            process = nil
            done()
            return
        }
        stopping = true
        p.terminate()   // SIGTERM: the server finishes what it's writing
        let pid = p.processIdentifier
        Task { [weak self] in
            for _ in 0..<150 {
                if !p.isRunning { break }
                try? await Task.sleep(for: .milliseconds(100))
            }
            if p.isRunning {
                await Task.detached { Self.killWithChildren(pid) }.value
                for _ in 0..<50 where p.isRunning {
                    try? await Task.sleep(for: .milliseconds(100))
                }
            }
            guard let self else { return }
            self.process = nil
            self.stopping = false
            done()
        }
    }

    // MARK: - Log

    private func logURL() -> URL {
        let url = Places.log
        if !FileManager.default.fileExists(atPath: url.path) {
            FileManager.default.createFile(atPath: url.path, contents: nil)
        }
        return url
    }

    private func rotateLog() {
        let url = Places.log
        guard let size = (try? FileManager.default.attributesOfItem(atPath: url.path))?[.size] as? Int,
              size > 20_000_000 else { return }
        let old = url.appendingPathExtension("1")
        try? FileManager.default.removeItem(at: old)
        try? FileManager.default.moveItem(at: url, to: old)
    }

    private func appendToLog(_ line: String) {
        let stamp = ISO8601DateFormatter().string(from: Date())
        guard let data = "\(stamp) \(line)\n".data(using: .utf8),
              let h = try? FileHandle(forWritingTo: logURL()) else { return }
        h.seekToEndOfFile()
        h.write(data)
        try? h.close()
    }
}
