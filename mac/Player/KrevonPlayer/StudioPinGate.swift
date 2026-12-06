//
//  StudioPinGate.swift
//
//  TV-side PIN gate for the Studio channel (ch 99) — sibling of
//  AdultPinGate (2026-09-25). Tuning the Studio web channel holds the
//  tune and pops a native PIN overlay; remote number keys work exactly
//  like the adult channels (ChannelInputBuffer routes digits here
//  while the prompt is active).
//
//  Differences from the adult gate:
//   * Identified by STATION (web_url contains studio_tv.html), not a
//     synced channel-number list.
//   * Validates against master /studio/unlock, which returns a
//     short-lived TOKEN. PlaybackController appends it to the web
//     channel URL (?token=...) so the page skips its own on-screen
//     PIN pad and the /studio action APIs authenticate.
//   * First run: master /studio/status reports no PIN yet → the
//     overlay runs CREATE → CONFIRM and calls /studio/setup-pin.
//

import Foundation

@Observable
@MainActor
final class StudioPinGate {
    static let shared = StudioPinGate()

    enum Mode { case unlock, create, confirm }

    var pinPromptActive: Bool = false
    var pendingChannel: Int? = nil
    private(set) var pinBuffer: String = ""
    var lastErrorMessage: String? = nil
    private(set) var mode: Mode = .unlock
    private var firstPin: String = ""

    /// Master-issued studio token; rides into the page URL.
    private(set) var token: String? = nil
    private var unlockedUntil: Date? = nil
    /// Local re-prompt window (master's token slides on use anyway).
    private let windowSeconds: TimeInterval = 15 * 60

    private init() {}

    /// The Studio station is recognized by its bundled page URL —
    /// no channel-number hardcode, survives a renumber.
    nonisolated static func isStudioStation(_ station: Station) -> Bool {
        return (station.webUrl ?? "").lowercased().contains("studio_tv.html")
    }

    func isUnlocked() -> Bool {
        if let until = unlockedUntil, until > Date(), token != nil { return true }
        return false
    }

    /// True → proceed with the tune. False → the overlay is up and
    /// the tune is held; resumePendingTune() re-tunes on success.
    func gate(forChannel channel: Int) -> Bool {
        if isUnlocked() {
            // The unlock window is a LOCAL cache — a master restart
            // wipes the in-memory token store and leaves us holding a
            // dead token (2026-09-25: dumped the viewer on the digit-deaf
            // in-page pad). Validate in the background; if the master
            // says 401, drop the cache so the page's re-tune summons
            // a fresh native prompt instead of looping the dead token.
            validateTokenSoon()
            return true
        }
        pendingChannel = channel
        pinBuffer = ""
        firstPin = ""
        lastErrorMessage = nil
        mode = .unlock
        pinPromptActive = true
        // First-run detection is async — flip to CREATE mode when the
        // master says no PIN exists yet.
        Task { [weak self] in
            let pinSet = await StudioPinGate.fetchPinSet()
            await MainActor.run {
                guard let self, self.pinPromptActive else { return }
                if !pinSet { self.mode = .create }
            }
        }
        return false
    }

    // MARK: - PIN buffer (overlay keyboard + /channels/digit route)

    @discardableResult
    func appendPinDigit(_ digit: Int) -> String {
        guard (0...9).contains(digit), pinBuffer.count < 4 else { return pinBuffer }
        pinBuffer.append(String(digit))
        if pinBuffer.count == 4 { handleFullBuffer() }
        return pinBuffer
    }

    func popPinDigit() {
        if !pinBuffer.isEmpty { pinBuffer.removeLast() }
    }

    func cancelPrompt() {
        pinPromptActive = false
        pendingChannel = nil
        pinBuffer = ""
        firstPin = ""
        lastErrorMessage = nil
        mode = .unlock
    }

    private func handleFullBuffer() {
        let snapshot = pinBuffer
        switch mode {
        case .create:
            firstPin = snapshot
            pinBuffer = ""
            mode = .confirm
            lastErrorMessage = nil
        case .confirm:
            if snapshot != firstPin {
                pinBuffer = ""
                firstPin = ""
                mode = .create
                lastErrorMessage = "PINs didn't match — start over"
            } else {
                Task { [weak self] in
                    await self?.submit(path: "/studio/setup-pin", pin: snapshot)
                }
            }
        case .unlock:
            Task { [weak self] in
                await self?.submit(path: "/studio/unlock", pin: snapshot)
            }
        }
    }

    // MARK: - Master roundtrips

    private func submit(path: String, pin: String) async {
        guard let base = SettingsStore.shared.current.masterURL, !base.isEmpty,
              let url = URL(string: base + path) else {
            lastErrorMessage = "Master URL not set"
            pinBuffer = ""
            return
        }
        var req = URLRequest(url: url)
        req.httpMethod = "POST"
        req.timeoutInterval = 8
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.httpBody = try? JSONSerialization.data(withJSONObject: ["pin": pin])
        do {
            let (data, resp) = try await URLSession.shared.masterData(for: req)
            let code = (resp as? HTTPURLResponse)?.statusCode ?? 0
            let obj = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any]
            if code == 200, let tok = obj?["token"] as? String {
                token = tok
                unlockedUntil = Date().addingTimeInterval(windowSeconds)
                pinBuffer = ""
                lastErrorMessage = nil
                NSLog("%@", "[StudioPinGate] unlocked (mode=\(mode))")
                resumePendingTune()
            } else {
                pinBuffer = ""
                lastErrorMessage = (obj?["detail"] as? String) ?? "Wrong PIN"
                if mode == .confirm { mode = .create; firstPin = "" }
            }
        } catch {
            pinBuffer = ""
            lastErrorMessage = "Master unreachable"
        }
    }

    private static func fetchPinSet() async -> Bool {
        guard let base = SettingsStore.shared.current.masterURL, !base.isEmpty,
              let url = URL(string: base + "/studio/status") else { return true }
        do {
            let (data, _) = try await URLSession.shared.masterData(from: url)
            let obj = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any]
            return (obj?["pin_set"] as? Bool) ?? true
        } catch {
            return true
        }
    }

    func resumePendingTune() {
        guard let ch = pendingChannel else {
            pinPromptActive = false
            return
        }
        pendingChannel = nil
        pinPromptActive = false
        Task {
            do {
                _ = try await PlaybackController.shared.tuneAndPlay(channel: ch)
            } catch {
                NSLog("%@", "[StudioPinGate] resumed tune to \(ch) failed: \(error.localizedDescription)")
            }
        }
    }

    /// Drop the unlock window (used if we ever add a "Lock now").
    func lockNow() {
        token = nil
        unlockedUntil = nil
    }

    private func validateTokenSoon() {
        guard let tok = token else { return }
        Task {
            guard let base = SettingsStore.shared.current.masterURL,
                  !base.isEmpty,
                  let url = URL(string: base + "/studio/overview") else { return }
            var req = URLRequest(url: url)
            req.timeoutInterval = 5
            req.setValue(tok, forHTTPHeaderField: "X-Studio-Token")
            guard let (_, resp) = try? await URLSession.shared.masterData(for: req)
            else { return }   // unreachable ≠ invalid; keep the cache
            if (resp as? HTTPURLResponse)?.statusCode == 401,
               self.token == tok {
                NSLog("%@", "[StudioPinGate] cached token rejected by master — relocking")
                self.lockNow()
            }
        }
    }
}
