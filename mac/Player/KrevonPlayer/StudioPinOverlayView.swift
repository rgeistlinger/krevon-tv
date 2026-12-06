//
//  StudioPinOverlayView.swift
//
//  Studio PIN entry overlay — sibling of PinOverlayView (adult), bound
//  to StudioPinGate. Adds the first-run CREATE → CONFIRM flow (master
//  /studio/status says no PIN yet). Digits arrive from the focused
//  window keyboard here AND from the /channels/digit route (TV remote,
//  web remote, iOS remote) via the shared gate buffer.
//

import SwiftUI

struct StudioPinOverlayView: View {
    @State private var gate = StudioPinGate.shared

    private let pinLength: Int = 4

    private var buffer: String { gate.pinBuffer }
    private var submitting: Bool {
        buffer.count == pinLength && gate.mode != .create
    }

    private var title: String {
        switch gate.mode {
        case .unlock:  return "Studio PIN"
        case .create:  return "Create a Studio PIN"
        case .confirm: return "Confirm the PIN"
        }
    }

    private var subtitle: String {
        switch gate.mode {
        case .unlock:  return "Channel 99 · station manager"
        case .create:  return "First visit — pick 4 digits to guard Studio"
        case .confirm: return "Enter the same 4 digits again"
        }
    }

    var body: some View {
        ZStack {
            Color.black.opacity(0.85).ignoresSafeArea()
            VStack(spacing: 24) {
                Text(title)
                    .font(.system(size: 28, weight: .semibold, design: .default))
                    .foregroundColor(.white)

                Text(subtitle)
                    .font(.system(size: 15, design: .monospaced))
                    .foregroundColor(.white.opacity(0.6))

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
                    Text("Use the remote's number keys. Esc to cancel.")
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
                            // House web-channel accent (#79b8ff) — the
                            // amber trim predates the Studio restyle.
                            .stroke(Color(red: 0.47, green: 0.72, blue: 1.0).opacity(0.5),
                                    lineWidth: 1)
                    )
            )
        }
        .focusable()
        .focusEffectDisabled()
        .onKeyPress(phases: .down) { press in
            handleKey(press)
            return .handled
        }
    }

    private func handleKey(_ press: KeyPress) {
        if submitting { return }
        if press.key == .escape {
            gate.cancelPrompt()
            return
        }
        if press.key == .delete || press.key == .deleteForward {
            gate.popPinDigit()
            return
        }
        if let scalar = press.characters.unicodeScalars.first,
           CharacterSet.decimalDigits.contains(scalar),
           let digit = Int(String(scalar)) {
            gate.appendPinDigit(digit)
        }
    }
}
