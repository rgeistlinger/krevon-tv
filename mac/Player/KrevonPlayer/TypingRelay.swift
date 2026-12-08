import Foundation

/// Typing from the phone on the Mac player (2026-12-07), as the Linux
/// player's krevon/typing_relay.py: the Krevon keyboard on a web screen
/// (the server's static/krevon_keyboard.js) says what it asks for and
/// what is typed (POST /player/typing), /player/status tells the phone
/// remotes (they show a typing box), and the phone's words (POST
/// /player/text) wait here for the keyboard's poll (GET
/// /player/typing/inbox). In memory; a keyboard that stops polling is
/// forgotten after a few seconds.
final class TypingRelay: @unchecked Sendable {
    static let shared = TypingRelay()
    private let lock = NSLock()
    private var current: TypingState?
    private var seen = Date.distantPast
    private var seq = 0
    private var words = ""
    private var done = false
    private static let stale: TimeInterval = 5

    func set(_ body: [String: Any]?) {
        lock.lock(); defer { lock.unlock() }
        guard let body, let kind = body["kind"] as? String, kind == "search" || kind == "name" else {
            current = nil
            return
        }
        let secure = body["secure"] as? Bool ?? false
        let text = secure ? "" : String((body["text"] as? String ?? "").prefix(200))
        current = TypingState(kind: kind, prompt: String((body["prompt"] as? String ?? "").prefix(80)),
                              text: text, secure: secure, length: body["length"] as? Int ?? text.count)
        seen = Date()
    }

    func state() -> TypingState? {
        lock.lock(); defer { lock.unlock() }
        guard let current, Date().timeIntervalSince(seen) <= Self.stale else { return nil }
        return current
    }

    /// The phone's words; false when no keyboard is open.
    func send(_ text: String, done: Bool) -> Bool {
        guard state() != nil else { return false }
        lock.lock(); defer { lock.unlock() }
        seq += 1
        words = String(text.prefix(200))
        self.done = done
        return true
    }

    /// The keyboard's poll (keeps it alive): the phone's latest words when
    /// newer than `after`.
    func inbox(after: Int?) -> [String: Any] {
        lock.lock(); defer { lock.unlock() }
        if current != nil { seen = Date() }
        guard let after, seq > after else { return ["seq": seq] }
        return ["seq": seq, "text": words, "done": done]
    }
}

/// The Settings overlay's keyboard (the player name, the server address,
/// the channel-lock PIN) is typing too: while it is up it is reported to
/// TypingRelay (so the phone remotes show their typing box) and the phone's
/// words go into it; the phone's Done is the keyboard's Done.
@MainActor
enum SettingsTyping {
    private static var task: Task<Void, Never>?
    private static var reporting = false
    private static var lastSeq = 0

    static func start() {
        guard task == nil else { return }
        task = Task { @MainActor in
            while !Task.isCancelled {
                tick()
                try? await Task.sleep(for: .milliseconds(400))
            }
        }
    }

    private static func tick() {
        let ps = PlayerState.shared
        let relay = TypingRelay.shared
        guard ps.keyboardVisible else {
            if reporting {
                reporting = false
                relay.set(nil)
            }
            return
        }
        if !reporting {
            // Words the phone sent before this keyboard opened aren't its.
            lastSeq = relay.inbox(after: nil)["seq"] as? Int ?? 0
            reporting = true
        }
        let text = ps.keyboardBuffer
        relay.set(["kind": "name", "prompt": ps.keyboardTitle, "text": text, "length": text.count,
                   "secure": ps.keyboardTitle.localizedCaseInsensitiveContains("pin")])
        let box = relay.inbox(after: lastSeq)
        guard let seq = box["seq"] as? Int, seq > lastSeq else { return }
        lastSeq = seq
        if let words = box["text"] as? String { ps.setKeyboardText(words) }
        if box["done"] as? Bool == true { ps.applyKeyboardKey(.done) }
    }
}
