//
//  OnScreenKeyboard.swift
//  KrevonPlayer
//
//  The Krevon keyboard in the on-TV Settings overlay (the player name, the
//  server address, the channel-lock PIN): one row of keys across the
//  screen, the words above it — the same keyboard as every Krevon screen
//  (the Apple TV's KrevonKeyboard.swift, the web screens'
//  krevon_keyboard.js), 2026-12-07. It replaced the five-row grid.
//
//  The keys are plain data (KeyboardLayout.keys) so PlayerState can
//  resolve the highlighted key without importing SwiftUI. The remote
//  (RemoteKeyHandler, the AppDelegate key monitor) moves along the row
//  and presses keys through PlayerState; Back cancels.
//

import SwiftUI

// MARK: - Keys (plain data — shared with PlayerState)

enum KeyCap: Equatable {
    case char(Character)   // lowercase canonical; view applies shift
    case backspace
    case shift
    case space
    case mode              // letters ⇄ 123
    case done

    func resolved(shift: Bool) -> PlayerState.KeyboardKey {
        switch self {
        case .char(let c):
            // Uppercasing a non-letter (digit / "." / "/" …) is a
            // no-op, so this is safe for the sign keys too.
            let s = shift ? String(c).uppercased() : String(c)
            return .char(s)
        case .backspace: return .backspace
        case .shift:     return .shift
        case .space:     return .space
        case .mode:      return .mode
        case .done:      return .done
        }
    }

    func label(shift: Bool, symbols: Bool) -> String {
        switch self {
        case .char(let c): return shift ? String(c).uppercased() : String(c)
        case .backspace:   return "⌫"
        case .shift:       return "⇧"
        case .space:       return "space"
        case .mode:        return symbols ? "abc" : "123"
        case .done:        return "Done"
        }
    }

    var isWide: Bool {
        if case .char = self { return false }
        return true
    }
}

enum KeyboardLayout {
    private static let letters = "abcdefghijklmnopqrstuvwxyz".map { KeyCap.char($0) }
    /// Numbers and the signs a name or a server address needs (. : / -).
    private static let signs = "1234567890.,'-&:!?/@#+".map { KeyCap.char($0) }

    /// The row: the letters (or 123), then ⇧ (letters only), space, ⌫,
    /// the switch, Done.
    static func keys(symbols: Bool) -> [KeyCap] {
        (symbols ? signs : letters + [.shift]) + [.space, .backspace, .mode, .done]
    }
}

// MARK: - PlayerState bridge

extension PlayerState {
    /// The highlighted key, pressed. Called by the remote on OK while the
    /// keyboard is up.
    @MainActor
    func pressFocusedKeyboardKey() {
        guard keyboardVisible else { return }
        let keys = KeyboardLayout.keys(symbols: keyboardSymbols)
        guard keys.indices.contains(keyboardCol) else { return }
        applyKeyboardKey(keys[keyboardCol].resolved(shift: keyboardShift))
    }
}

// MARK: - View

struct OnScreenKeyboard: View {
    let m: SettingsOverlay.Metrics

    @State private var playerState = PlayerState.shared

    private var secure: Bool { playerState.keyboardTitle.localizedCaseInsensitiveContains("pin") }

    var body: some View {
        GeometryReader { geo in
            // One unit: a hundredth of the screen's height, or less when
            // the row would not fit the width (a small window).
            let u = min(m.height / 100, geo.size.width / 175)
            VStack(spacing: u * 3) {
                Text(playerState.keyboardTitle)
                    .font(.custom("Inter", size: u * 3.2).weight(.semibold))
                    .foregroundStyle(.white.opacity(0.7))
                field(u)
                row(u)
                Text("Done keeps it · Back cancels")
                    .font(.custom("Inter", size: u * 2))
                    .foregroundStyle(.white.opacity(0.45))
            }
            .padding(.vertical, u * 5)
            .frame(maxWidth: .infinity)
            .background(Color(red: 11 / 255, green: 18 / 255, blue: 32 / 255))
            .clipShape(.rect(cornerRadius: u * 2.2))
            .overlay(RoundedRectangle(cornerRadius: u * 2.2).stroke(Color.white.opacity(0.12), lineWidth: 1))
            .frame(maxHeight: .infinity, alignment: .center)
        }
    }

    private func field(_ u: CGFloat) -> some View {
        let text = playerState.keyboardBuffer
        let shown = secure ? String(repeating: "•", count: text.count) : text
        return HStack(spacing: u * 0.3) {
            if !shown.isEmpty {
                Text(shown).lineLimit(1).truncationMode(.head)
            }
            Rectangle().fill(Color.white).frame(width: max(2, u * 0.28), height: u * 4.4)
        }
        .font(.custom("Inter", size: u * 4.4).weight(.semibold))
        .foregroundStyle(.white)
        .frame(height: u * 6.5)
    }

    private func row(_ u: CGFloat) -> some View {
        let keys = KeyboardLayout.keys(symbols: playerState.keyboardSymbols)
        return HStack(spacing: u * 0.37) {
            ForEach(Array(keys.enumerated()), id: \.offset) { i, cap in
                let on = i == playerState.keyboardCol
                Text(cap.label(shift: playerState.keyboardShift, symbols: playerState.keyboardSymbols))
                    .font(.custom("Inter", size: u * (cap.isWide ? 2.4 : 3.15)).weight(on ? .bold : .medium))
                    .foregroundStyle(on ? Color.black : Color.white.opacity(0.9))
                    .padding(.horizontal, cap.isWide ? u * 1.6 : u * 0.4)
                    .frame(minWidth: u * 4.26, minHeight: u * 5.9)
                    .background(RoundedRectangle(cornerRadius: u * 0.93)
                        .fill(on ? Color.white : Color.white.opacity(cap.isWide ? 0.10 : 0)))
                    .scaleEffect(on ? 1.3 : 1)
                    .shadow(color: .black.opacity(on ? 0.5 : 0), radius: u, y: u * 0.6)
                    .zIndex(on ? 1 : 0)
                    .contentShape(Rectangle())
                    .onTapGesture {
                        playerState.applyKeyboardKey(cap.resolved(shift: playerState.keyboardShift))
                    }
            }
        }
        .animation(.easeOut(duration: 0.12), value: playerState.keyboardCol)
    }
}

#Preview {
    let m = SettingsOverlay.Metrics(height: 1080)
    return OnScreenKeyboard(m: m)
        .frame(width: 1900, height: 560)
        .background(Color.gray)
        .onAppear {
            PlayerState.shared.presentKeyboard(title: "Player name",
                                               initial: "Living Room")
        }
}
