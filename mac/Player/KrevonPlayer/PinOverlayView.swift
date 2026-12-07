//
//  PinOverlayView.swift
//
//  Adult PIN entry overlay. Shown over whatever's playing when
//  AdultPinGate.shared.pinPromptActive == true. Captures number-key
//  input from the focused player window (physical TV remote / G20S
//  Pro Bluetooth keyboard / Mac keyboard) into a 4-digit buffer, then
//  validates against master.
//
//  Web-remote PIN entry uses a different flow: the web remote shows
//  its own dialog and POSTs the PIN through a player-side endpoint
//  (Server.swift) that calls AdultPinGate.shared.submitPin in turn.
//

import SwiftUI

struct PinOverlayView: View {
    @State private var gate = AdultPinGate.shared

    private let pinLength: Int = 4

    /// Read-through to the gate's shared buffer. Single source of
    /// truth — the U2 evdev bridge / web remote / iOS remote write
    /// to gate.pinBuffer via the /channels/digit route while the
    /// prompt is active, and so does this overlay's keyboard
    /// handler. Bullet display reflects whichever input arrives.
    private var buffer: String { gate.pinBuffer }
    private var submitting: Bool { buffer.count == pinLength }

    var body: some View {
        ZStack {
            Color.black.opacity(0.85).ignoresSafeArea()
            VStack(spacing: 24) {
                Text("Enter PIN")
                    .font(.system(size: 28, weight: .semibold, design: .default))
                    .foregroundColor(.white)

                if let ch = gate.pendingChannel {
                    Text("Channel \(ch)")
                        .font(.system(size: 16, design: .monospaced))
                        .foregroundColor(.white.opacity(0.6))
                }

                HStack(spacing: 20) {
                    ForEach(0..<pinLength, id: \.self) { i in
                        Circle()
                            .fill(i < buffer.count ? Color.white : Color.white.opacity(0.15))
                            .frame(width: 24, height: 24)
                            .overlay(
                                Circle()
                                    .stroke(Color.white.opacity(0.6), lineWidth: 2)
                            )
                    }
                }
                .padding(.vertical, 8)

                if let err = gate.lastErrorMessage {
                    Text(err)
                        .font(.system(size: 14))
                        .foregroundColor(.red)
                } else if submitting {
                    Text("Checking…")
                        .font(.system(size: 14))
                        .foregroundColor(.white.opacity(0.7))
                } else {
                    Text(Self.hint)
                        .font(.system(size: 13))
                        .foregroundColor(.white.opacity(0.5))
                }
            }
            .padding(48)
            .background(
                RoundedRectangle(cornerRadius: 16)
                    .fill(Color(white: 0.08))
                    .overlay(
                        RoundedRectangle(cornerRadius: 16)
                            .stroke(Color.white.opacity(0.18), lineWidth: 1)
                    )
            )
        }
        #if os(macOS)
        // Make the whole overlay focusable so .onKeyPress fires.
        .focusable()
        .focusEffectDisabled()
        .onKeyPress(phases: .down) { press in
            handleKey(press)
            return .handled
        }
        #endif
    }

    // The Apple TV: digits come from a paired keyboard remote (KeyboardRemote)
    // or the phone remote (the /player/channels/digit route), both through
    // ChannelInputBuffer; Back (either remote) cancels. The Siri Remote has
    // no number keys.
    #if os(macOS)
    private static let hint = "Use the remote's number keys. Esc to cancel."
    #else
    private static let hint = "Type the PIN with a remote's number keys or the phone remote. Back to cancel."
    #endif

    #if os(macOS)
    private func handleKey(_ press: KeyPress) {
        if submitting { return }
        // Esc cancels.
        if press.key == .escape {
            gate.cancelPrompt()
            return
        }
        // Backspace / delete edits the buffer.
        if press.key == .delete || press.key == .deleteForward {
            gate.popPinDigit()
            return
        }
        // Digit input — route through the gate so keyboard input
        // shares state with the /channels/digit (PIN-active) path
        // for TV remote / web remote / iOS remote. Auto-submits at
        // 4 digits, success/failure handled inside appendPinDigit.
        if let scalar = press.characters.unicodeScalars.first,
           CharacterSet.decimalDigits.contains(scalar),
           let digit = Int(String(scalar)) {
            gate.appendPinDigit(digit)
        }
    }
    #endif
}
