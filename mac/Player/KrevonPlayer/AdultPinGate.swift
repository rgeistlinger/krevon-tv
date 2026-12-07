//
//  AdultPinGate.swift
//
//  TV-side PIN gate for adult-loop channels. Per the Adult Channels
//  v2 plan (docs/Krevon-Adult-Channels-Kickoff.md):
//
//  * Master tells the player which channel numbers are "adult-gated"
//    via /system/adult/gated-channels (refreshed on sync + at startup).
//  * Tune-to a gated channel without an active unlock window → player
//    shows a PIN overlay, holds the tune.
//  * PIN entry → POST master /system/adult/unlock for validation.
//  * Successful unlock opens a 15-minute window during which any
//    adult channel can be tuned without re-prompting.
//  * No idle re-lock — the window is purely wall-clock.
//  * "Lock now" button clears the window immediately.
//
//  Called from PlaybackController.tuneAndPlay (intercept before
//  dispatch) and from PinOverlayView (the SwiftUI capture).
//

import Foundation

@Observable
@MainActor
final class AdultPinGate {
    static let shared = AdultPinGate()

    /// Set of channel numbers flagged by master as adult-gated.
    /// Refreshed on sync; consulted at every tune.
    private(set) var gatedChannels: Set<Int> = []

    /// True once we have an AUTHORITATIVE gated list — either
    /// preloaded from the persisted cache in init() or fetched
    /// successfully from master this session. Until this is true,
    /// `gate()` decisions would be made against a possibly-empty
    /// set, which fails OPEN (adult plays with no PIN). Every tune
    /// awaits `ensureGatedListLoaded()` first so the gate is never
    /// evaluated against an unknown list — closing the window where
    /// the first few switches got through with no PIN before the gate
    /// engaged (2026-05-18).
    private(set) var hasAuthoritativeList: Bool = false

    /// Wall-clock expiry of the current unlock window. nil → no
    /// window active. Set when PIN succeeds; cleared on lockNow().
    private(set) var unlockedUntil: Date? = nil

    /// PIN prompt visibility state — drives the SwiftUI overlay.
    var pinPromptActive: Bool = false

    /// Channel that triggered the prompt. Tune resumes to this on
    /// successful unlock, then clears.
    var pendingChannel: Int? = nil

    /// Per-window length, hardwired to match the spec: 15 minutes.
    private let windowSeconds: TimeInterval = 15 * 60

    /// UserDefaults key for the persisted gated-channels cache. We
    /// persist on every successful refresh and reload it in init()
    /// so a COLD or OFFLINE launch already knows which channels are
    /// adult-gated — BEFORE the first MasterSync completes. Without
    /// this the launch auto-tune (AppDelegate, ~1.5s after boot)
    /// could resume a previously-tuned adult channel against an
    /// empty gatedChannels set → isGated() false → PIN bypassed.
    /// (The "hit or miss" report, 2026-05-18 — a race between the
    /// launch auto-tune and the sync's refreshGatedChannels.)
    private static let gatedDefaultsKey = "krevon.adult.gatedChannels"

    /// Most-recent failure message — surfaces in the overlay.
    var lastErrorMessage: String? = nil

    /// Live PIN-entry buffer. Single source of truth for both the
    /// SwiftUI overlay's keyboard handler AND the /channels/digit
    /// HTTP route — when the prompt is active and the U2 / web
    /// remote sends a digit, we route it here instead of the
    /// channel-entry buffer. SwiftUI's @Observable picks up
    /// changes for the overlay's bullet display.
    private(set) var pinBuffer: String = ""

    private init() {
        // Preload the last-known gated set so a cold/offline launch
        // gates correctly before the first sync's refresh lands.
        let saved = UserDefaults.standard.array(
            forKey: Self.gatedDefaultsKey
        ) as? [Int] ?? []
        if !saved.isEmpty {
            gatedChannels = Set(saved)
            hasAuthoritativeList = true
            NSLog("%@", "[AdultPinGate] preloaded \(gatedChannels.count) gated channel(s) from cache")
        }
    }

    // MARK: - Public state inspection

    /// True if this channel needs PIN gating.
    func isGated(channel: Int) -> Bool {
        gatedChannels.contains(channel)
    }

    /// True if the current unlock window is still valid.
    func isUnlocked() -> Bool {
        guard let until = unlockedUntil else { return false }
        return Date() < until
    }

    // MARK: - Master communication

    /// Refresh the gated-channels cache from master. Best-effort —
    /// failures leave the existing cache intact so a transient
    /// network blip doesn't accidentally bypass the gate. Call
    /// from app launch + after every sync.
    func refreshGatedChannels() async {
        let settings = SettingsStore.shared.current
        let masterStr = (settings.masterURL ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        let base = (masterStr.isEmpty
                    ? URL(string: "http://127.0.0.1:\(settings.serverPort)")
                    : URL(string: masterStr)) ?? URL(string: "http://127.0.0.1:7979")!
        let url = base.appendingPathComponent("system/adult/gated-channels")
        do {
            var req = URLRequest(url: url, timeoutInterval: 8)
            req.setValue("1", forHTTPHeaderField: "X-Krevon-API-Version")
            let (data, resp) = try await URLSession.shared.masterData(for: req)
            guard let http = resp as? HTTPURLResponse, http.statusCode == 200 else {
                NSLog("%@", "[AdultPinGate] gated-channels HTTP \((resp as? HTTPURLResponse)?.statusCode ?? -1) — keeping cache")
                return
            }
            let json = try JSONSerialization.jsonObject(with: data) as? [String: Any]
            let arr = (json?["channels"] as? [Int]) ?? []
            self.gatedChannels = Set(arr)
            self.hasAuthoritativeList = true
            // Persist so the NEXT cold/offline launch gates before
            // its first sync (closes the launch-race PIN bypass).
            UserDefaults.standard.set(
                Array(self.gatedChannels), forKey: Self.gatedDefaultsKey
            )
            NSLog("%@", "[AdultPinGate] gated channels refreshed — \(self.gatedChannels.count) channel(s)")
        } catch {
            NSLog("%@", "[AdultPinGate] gated-channels fetch failed: \(error.localizedDescription) — keeping cache")
        }
    }

    /// Submit the user-entered PIN to master for validation. On
    /// success: open the 15-minute unlock window. Returns the result
    /// so the caller (the overlay) can show success/error.
    @discardableResult
    func submitPin(_ pin: String) async -> Bool {
        let settings = SettingsStore.shared.current
        let masterStr = (settings.masterURL ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        let base = (masterStr.isEmpty
                    ? URL(string: "http://127.0.0.1:\(settings.serverPort)")
                    : URL(string: masterStr)) ?? URL(string: "http://127.0.0.1:7979")!
        let url = base.appendingPathComponent("system/adult/unlock")
        var req = URLRequest(url: url, timeoutInterval: 10)
        req.httpMethod = "POST"
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.setValue("1", forHTTPHeaderField: "X-Krevon-API-Version")
        let body = try? JSONSerialization.data(withJSONObject: ["pin": pin])
        req.httpBody = body
        do {
            let (data, resp) = try await URLSession.shared.masterData(for: req)
            let code = (resp as? HTTPURLResponse)?.statusCode ?? -1
            if code == 200 {
                self.unlockedUntil = Date().addingTimeInterval(windowSeconds)
                self.lastErrorMessage = nil
                NSLog("%@", "[AdultPinGate] unlock succeeded — window open for \(Int(windowSeconds))s")
                return true
            }
            // Surface master's error message when present.
            let detail = (try? JSONSerialization.jsonObject(with: data) as? [String: Any])?["detail"] as? String
            self.lastErrorMessage = detail ?? "PIN check failed (HTTP \(code))"
            NSLog("%@", "[AdultPinGate] unlock failed: HTTP \(code) — \(self.lastErrorMessage ?? "")")
            return false
        } catch {
            self.lastErrorMessage = "Could not reach server: \(error.localizedDescription)"
            NSLog("%@", "[AdultPinGate] unlock fetch failed: \(error.localizedDescription)")
            return false
        }
    }

    // MARK: - Tune-time orchestration

    /// Called by PlaybackController.tuneAndPlay BEFORE dispatching.
    /// Returns:
    ///   .ok           → caller should proceed with normal tune
    ///   .needsPin     → caller should NOT tune; overlay is now active
    ///                    and will resume tune on success
    enum GateDecision {
        case ok
        case needsPin
    }

    /// Guarantee an authoritative gated list before a gate decision
    /// is made. No-op (instant) once preloaded-from-cache or a
    /// refresh has succeeded — so the common path adds zero latency.
    /// Only a box that has NEVER successfully reached master (hence
    /// has no station confs to tune anyway) would actually block
    /// here, and only for the one-time ≤8s refresh. This is what
    /// makes "never show adult content without PIN verification"
    /// hold even in the seconds right after launch / before the
    /// first MasterSync. Call from tuneAndPlay before gate().
    func ensureGatedListLoaded() async {
        if hasAuthoritativeList { return }
        await refreshGatedChannels()
    }

    func gate(forChannel channel: Int) -> GateDecision {
        if !isGated(channel: channel) { return .ok }
        if isUnlocked() { return .ok }
        // Trigger overlay + remember which channel to resume.
        pendingChannel = channel
        lastErrorMessage = nil
        pinBuffer = ""
        pinPromptActive = true
        return .needsPin
    }

    // MARK: - PIN buffer (shared between overlay keyboard + HTTP route)

    /// Append a digit. When the buffer reaches 4 digits, kicks off
    /// submitPin in a background Task and returns. Returns the
    /// post-append buffer for the caller's response shape.
    @discardableResult
    func appendPinDigit(_ digit: Int) -> String {
        guard (0...9).contains(digit) else { return pinBuffer }
        guard pinBuffer.count < 4 else { return pinBuffer }
        pinBuffer.append(String(digit))
        let snapshot = pinBuffer
        if pinBuffer.count == 4 {
            // Auto-submit. Don't clear the buffer here — let the
            // submitPin success/failure path decide so the bullets
            // stay visible while master roundtrips.
            Task { [weak self] in
                let ok = await (self?.submitPin(snapshot) ?? false)
                await MainActor.run {
                    if ok {
                        self?.pinBuffer = ""
                        self?.resumePendingTune()
                    } else {
                        // Wrong PIN — clear so the user starts fresh.
                        self?.pinBuffer = ""
                    }
                }
            }
        }
        return snapshot
    }

    /// Backspace.
    func popPinDigit() {
        if !pinBuffer.isEmpty {
            pinBuffer.removeLast()
        }
    }

    /// Reset to empty.
    func clearPinBuffer() {
        pinBuffer = ""
    }

    /// Tune a channel after the PIN prompt (the Mac and the Apple TV share
    /// PlaybackController).
    private static func tune(_ channel: Int) async throws {
        _ = try await PlaybackController.shared.tuneAndPlay(channel: channel)
    }

    /// Called by PinOverlayView after a successful PIN entry. Resumes
    /// the held tune.
    func resumePendingTune() {
        guard let ch = pendingChannel else {
            pinPromptActive = false
            return
        }
        pendingChannel = nil
        pinPromptActive = false
        Task {
            do {
                try await Self.tune(ch)
            } catch {
                NSLog("%@", "[AdultPinGate] resumed tune to \(ch) failed: \(error.localizedDescription)")
            }
        }
    }

    /// Cancel the pending tune (user dismissed the prompt — remote
    /// Back / Esc). The held tune never dispatched, so on a launch
    /// resume there'd be nothing playing (blank screen); even
    /// mid-session we don't want to silently sit on the gated
    /// channel's slot. Drop the prompt and tune to the lowest
    /// non-gated, non-hidden channel so Back always lands somewhere
    /// safe and never on adult content.
    func cancelPrompt() {
        pendingChannel = nil
        lastErrorMessage = nil
        pinBuffer = ""
        pinPromptActive = false
        let gated = gatedChannels
        Task {
            let safe: Int? = {
                guard let cat = try? StationsCatalog.all() else { return nil }
                return cat
                    .filter { !$0.isHidden && !gated.contains($0.channelNumber) }
                    .map { $0.channelNumber }
                    .min()
            }()
            guard let ch = safe else {
                NSLog("[AdultPinGate] cancel: no safe non-gated channel to fall back to")
                return
            }
            do {
                try await Self.tune(ch)
                NSLog("%@", "[AdultPinGate] prompt cancelled — fell back to safe channel \(ch)")
            } catch {
                NSLog("%@", "[AdultPinGate] cancel fallback tune to \(ch) failed: \(error.localizedDescription)")
            }
        }
    }

    /// Manual lock — clears the unlock window so the next adult tune
    /// re-prompts. Wired to the "Lock now" remote affordance / API.
    func lockNow() {
        unlockedUntil = nil
        NSLog("[AdultPinGate] lock now — unlock window cleared")
    }
}
