//
//  ChannelInputBuffer.swift
//  KrevonPlayer
//
//  Server-side digit buffer for TV-remote channel entry. Each digit
//  press appends; pressing E (commit) or 1.5s of silence flushes
//  the buffer and tunes.
//
//  History tracking for the dash button ("previous channel") lives
//  in PlaybackController.recallPreviousTune so EVERY tune path
//  participates — direct /channels/{N}, up/down, guide, ppv, AND
//  digit-commits — not just the digit path. This file used to own
//  that history but it was a single-source-of-truth bug: tunes
//  through other routes silently failed to update prev.
//

import Foundation

@MainActor
final class ChannelInputBuffer {
    static let shared = ChannelInputBuffer()
    private init() {}

    private var buffer: String = ""
    private var flushTimer: Timer?
    private static let flushTimeout: TimeInterval = 1.5

    /// Append a digit to the buffer and (re)arm the flush timer.
    /// Returns the buffer state for diagnostics.
    ///
    /// Adult-PIN intercept: when the gate's prompt is active, the
    /// user is typing a PIN — not a channel. Route to the gate's
    /// shared buffer so the overlay's bullets fill and the gate
    /// auto-submits at 4 digits.
    func appendDigit(_ digit: Int) -> String {
        guard (0...9).contains(digit) else { return buffer }
        if AdultPinGate.shared.pinPromptActive {
            return AdultPinGate.shared.appendPinDigit(digit)
        }
        if StudioPinGate.shared.pinPromptActive {
            return StudioPinGate.shared.appendPinDigit(digit)
        }
        buffer.append(String(digit))
        armFlushTimer()
        // Mirror the buffer to the on-screen overlay so the user
        // sees their digits as they type, classic TV-remote style.
        PlayerState.shared.showChannelDigits(buffer)
        return buffer
    }

    /// Flush the buffer and tune to the assembled channel. Called by
    /// the E button (immediate) and by the timer (auto-flush after
    /// 1.5s silence). Safe to call with an empty buffer — no-ops.
    /// Returns the channel that was actually tuned to, or nil on any
    /// failure (empty buffer, non-numeric, station doesn't exist,
    /// PlaybackController rejects). Callers should treat nil as
    /// "no tune happened" so they don't lie to clients about success.
    @discardableResult
    func commit() async -> Int? {
        flushTimer?.invalidate()
        flushTimer = nil
        let raw = buffer
        buffer = ""
        // Hide the digit overlay synchronously so it disappears at
        // the same moment the channel changes — avoids colliding
        // with the ChannelFlashBanner in the top-right corner.
        PlayerState.shared.hideChannelDigits()
        guard let channel = Int(raw), channel > 0 else { return nil }
        do {
            // Only return the channel as "committed" if PlaybackController
            // actually applied it. Returns nil for unknown channels;
            // throws on lower-level failures (network, etc.).
            guard try await PlaybackController.shared.tuneAndPlay(channel: channel) != nil else {
                NSLog("%@", "[ChannelInputBuffer] commit \(channel) — no station on that channel")
                return nil
            }
            return channel
        } catch {
            NSLog("%@", "[ChannelInputBuffer] commit \(channel) failed: \(error)")
            return nil
        }
    }

    private func armFlushTimer() {
        flushTimer?.invalidate()
        flushTimer = Timer.scheduledTimer(withTimeInterval: Self.flushTimeout, repeats: false) { [weak self] _ in
            Task { @MainActor [weak self] in
                await self?.commit()
            }
        }
    }
}
