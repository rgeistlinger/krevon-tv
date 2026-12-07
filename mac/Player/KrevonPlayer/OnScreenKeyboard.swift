//
//  OnScreenKeyboard.swift
//  KrevonPlayer
//
//  D-pad-navigable QWERTY on-screen keyboard for the on-TV Settings
//  overlay (M3b). The whole point of the on-TV settings project is
//  zero keyboard/mouse on the box — this is how free-text fields
//  (player name, server URL) get entered with just the remote.
//
//  Layout: every key is sized off a single `unit` = contentWidth/10,
//  multiplied by the key's width weight. Every row sums to ≤10 units
//  so letters never shrink to make room for space/shift/backspace
//  (the M3b-review bug). Shorter rows center.
//
//  The GRID is plain data (KeyboardLayout.grid) so PlayerState can
//  resolve (row,col) → action without importing SwiftUI — same
//  view-decoupled pattern as the section focus engine. The
//  AppDelegate key monitor routes the d-pad here whenever
//  PlayerState.keyboardVisible is true (priority over the section
//  focus engine). Commit/cancel are tick-based; the presenting
//  section observes keyboardCommitTick and applies keyboardBuffer.
//

import SwiftUI

// MARK: - Grid model (plain data — shared with PlayerState)

enum KeyCap: Equatable {
    case char(Character)   // lowercase canonical; view applies shift
    case backspace
    case shift
    case space
    case done
    case cancel

    func resolved(shift: Bool) -> PlayerState.KeyboardKey {
        switch self {
        case .char(let c):
            // Uppercasing a non-letter (digit / "." / "/" …) is a
            // no-op, so this is safe for the symbol keys too.
            let s = shift ? String(c).uppercased() : String(c)
            return .char(s)
        case .backspace: return .backspace
        case .shift:     return .shift
        case .space:     return .space
        case .done:      return .done
        case .cancel:    return .cancel
        }
    }

    func label(shift: Bool) -> String {
        switch self {
        case .char(let c): return shift ? String(c).uppercased() : String(c)
        case .backspace:   return "⌫"
        case .shift:       return "⇧"
        case .space:       return "space"
        case .done:        return "Done"
        case .cancel:      return "Cancel"
        }
    }

    /// Width in grid units. Rows are designed so every row's weights
    /// sum to ≤ 10 (the digit row = 10 single-unit keys).
    var widthWeight: CGFloat {
        switch self {
        case .space:            return 3
        case .cancel, .done:    return 2
        case .shift, .backspace: return 1.5
        default:                return 1
        }
    }
}

enum KeyboardLayout {
    /// 5 fixed rows. Row 4 carries the URL symbols (. : / -) so the
    /// Server field is editable without a separate symbol page.
    /// Weight sums: r0=10, r1=10, r2=9, r3=1.5+7+1.5=10,
    /// r4=2+1+1+1+1+3+2=11 → unit is taken off the max (11) so even
    /// the action row fits; shorter rows just center.
    static let grid: [[KeyCap]] = [
        "1234567890".map { KeyCap.char($0) },
        "qwertyuiop".map { KeyCap.char($0) },
        "asdfghjkl".map { KeyCap.char($0) },
        [.shift] + "zxcvbnm".map { KeyCap.char($0) } + [.backspace],
        [.cancel, .char("."), .char(":"), .char("/"), .char("-"), .space, .done],
    ]

    /// Largest single-row weight sum — the divisor for the key unit
    /// so the widest row exactly fills the content width.
    static let maxRowUnits: CGFloat = grid
        .map { $0.reduce(0) { $0 + $1.widthWeight } }
        .max() ?? 10
}

// MARK: - PlayerState bridge

extension PlayerState {
    /// Resolve the focused grid cell and apply it. Called by the
    /// AppDelegate monitor on OK while the keyboard is visible.
    @MainActor
    func pressFocusedKeyboardKey() {
        guard keyboardVisible else { return }
        let grid = KeyboardLayout.grid
        guard keyboardRow >= 0, keyboardRow < grid.count else { return }
        let row = grid[keyboardRow]
        guard keyboardCol >= 0, keyboardCol < row.count else { return }
        applyKeyboardKey(row[keyboardCol].resolved(shift: keyboardShift))
    }
}

// MARK: - View

struct OnScreenKeyboard: View {
    let m: SettingsOverlay.Metrics

    @State private var playerState = PlayerState.shared

    private var grid: [[KeyCap]] { KeyboardLayout.grid }

    var body: some View {
        VStack(spacing: m.height * 0.018) {
            // Title + live buffer
            VStack(spacing: m.height * 0.008) {
                Text(playerState.keyboardTitle)
                    .font(.custom("Inter", size: m.bodySmall))
                    .foregroundStyle(.white.opacity(0.6))
                Text(playerState.keyboardBuffer.isEmpty ? " "
                                                        : playerState.keyboardBuffer)
                    .font(.custom("Inter", size: m.heading).weight(.semibold))
                    .foregroundStyle(.white)
                    .lineLimit(1)
                    .truncationMode(.head)
                    .frame(maxWidth: .infinity)
                    .padding(.vertical, m.height * 0.012)
                    .background(Color.white.opacity(0.06))
                    .clipShape(.rect(cornerRadius: m.cornerRadius * 0.5))
            }

            // Key grid — unit derived from the rendered width so the
            // widest row fills it and all keys share one base size.
            GeometryReader { geo in
                let spacing = m.height * 0.010
                let unit = (geo.size.width
                            - spacing * (KeyboardLayout.maxRowUnits - 1))
                           / KeyboardLayout.maxRowUnits
                VStack(spacing: spacing) {
                    ForEach(Array(grid.enumerated()), id: \.offset) { r, row in
                        HStack(spacing: spacing) {
                            ForEach(Array(row.enumerated()), id: \.offset) { c, cap in
                                keyView(cap: cap, r: r, c: c,
                                        unit: unit, spacing: spacing)
                            }
                        }
                        .frame(maxWidth: .infinity)   // center shorter rows
                    }
                }
            }
            .frame(height: m.height * 0.34)
        }
        .padding(m.height * 0.026)
        .background(Color(red: 0.04, green: 0.06, blue: 0.11).opacity(0.99))
        .clipShape(.rect(cornerRadius: m.cornerRadius))
        .overlay(
            RoundedRectangle(cornerRadius: m.cornerRadius)
                .stroke(Color.white.opacity(0.08), lineWidth: 1)
        )
        .shadow(color: .black.opacity(0.6), radius: m.height * 0.03, y: 8)
        .onAppear { playerState.keyboardRowLengths = grid.map(\.count) }
    }

    @ViewBuilder
    private func keyView(cap: KeyCap, r: Int, c: Int,
                         unit: CGFloat, spacing: CGFloat) -> some View {
        let focused = (r == playerState.keyboardRow && c == playerState.keyboardCol)
        let isShiftActive = (cap == .shift && playerState.keyboardShift)
        // width = weight units + the inter-key gaps the span absorbs
        let w = unit * cap.widthWeight + spacing * (cap.widthWeight - 1)
        Text(cap.label(shift: playerState.keyboardShift))
            .font(.custom("Inter", size: m.body).weight(focused ? .bold : .medium))
            .foregroundStyle(focused ? .black : .white.opacity(0.9))
            .frame(width: w, height: m.height * 0.058)
            .background(
                RoundedRectangle(cornerRadius: m.cornerRadius * 0.4)
                    .fill(focused
                          ? Color(red: 0.27, green: 0.6, blue: 1.0)
                          : Color.white.opacity(isShiftActive ? 0.22 : 0.08))
            )
            .contentShape(Rectangle())
            .onTapGesture {
                playerState.applyKeyboardKey(cap.resolved(shift: playerState.keyboardShift))
            }
    }
}

#Preview {
    let m = SettingsOverlay.Metrics(height: 1080)
    return OnScreenKeyboard(m: m)
        .frame(width: 1100, height: 560)
        .background(Color.gray)
        .onAppear {
            PlayerState.shared.presentKeyboard(title: "Player name",
                                               initial: "Living Room")
        }
}

#if os(tvOS)
import UIKit

/// The Apple TV's own keyboard for a Settings field, in place of the
/// on-screen grid: a text field that asks for the keyboard as soon as it is
/// on screen, so the iPhone's "Keyboard" notification and dictation work
/// (2026-12-06). Done commits; Menu cancels.
struct SystemKeyboardEntry: UIViewRepresentable {
    let title: String
    let initial: String

    func makeCoordinator() -> Coordinator { Coordinator() }

    func makeUIView(context: Context) -> UITextField {
        let field = EagerField()
        field.text = initial
        field.placeholder = title
        field.delegate = context.coordinator
        let lower = title.lowercased()
        if lower.contains("address") {
            field.keyboardType = .URL
            field.autocapitalizationType = .none
            field.autocorrectionType = .no
        } else if lower.contains("pin") {
            field.keyboardType = .numberPad
            field.isSecureTextEntry = true
        }
        field.alpha = 0.02   // the keyboard screen is the system's; the field only asks for it
        return field
    }

    func updateUIView(_ field: UITextField, context: Context) {}

    final class EagerField: UITextField {
        override func didMoveToWindow() {
            super.didMoveToWindow()
            guard window != nil else { return }
            RemoteRouter.shared.systemUI = true
            DispatchQueue.main.async { _ = self.becomeFirstResponder() }
        }
    }

    final class Coordinator: NSObject, UITextFieldDelegate {
        func textFieldDidEndEditing(_ field: UITextField, reason: UITextField.DidEndEditingReason) {
            RemoteRouter.shared.systemUI = false
            if reason == .cancelled {
                PlayerState.shared.applyKeyboardKey(.cancel)
            } else {
                PlayerState.shared.commitKeyboardText(field.text ?? "")
            }
        }
    }
}
#endif
