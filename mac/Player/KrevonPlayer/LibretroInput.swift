// LibretroInput.swift
//
// M-LR-4: bridge raw HID gamepads into the libretro RetroPad device.
//
// Why IOHIDManager and not GameController:
//  GameController framework only auto-recognizes a small allowlist of
//  pads (Apple MFi, Sony DualShock/DualSense, Xbox One/S, real Switch
//  Pro Controllers). Generic 2.4GHz USB pads — even ones that claim
//  Vendor=Hori/Product=Pro Controller in their USB descriptor, like
//  the SAFFUN pads tested here — fall through to IOKit HID and never
//  show up in GCController.controllers(). RetroArch hits the exact
//  same wall on macOS and falls back to its own raw-HID driver. We do
//  the same thing here, in our own process.
//
// What we read:
//  - UsagePage 0x09 (Button) usages 1..N → buttons
//  - UsagePage 0x01 (Generic Desktop):
//      Usage 0x30 / 0x31 (X / Y axis) → left thumbstick
//      Usage 0x32 / 0x35 (Z / Rz axis) → right thumbstick
//      Usage 0x39 (Hat Switch) → D-pad (8-position rotary)
//
// HID button → RetroPad mapping:
//  Most generic gamepads (and the SAFFUN specifically) report buttons
//  in roughly this order, matching the Switch / SNES face layout:
//    1 = B (south, NES B / SNES B)
//    2 = A (east, NES A / SNES A)
//    3 = Y (west, SNES Y)
//    4 = X (north, SNES X)
//    5 = L (left shoulder)
//    6 = R (right shoulder)
//    7 = ZL (left trigger / L2)
//    8 = ZR (right trigger / R2)
//    9 = SELECT (Minus)
//   10 = START  (Plus)
//   11 = L3 (left stick click)
//   12 = R3 (right stick click)
//   13 = HOME    (ignored)
//   14 = CAPTURE (ignored)
//  If the SAFFUN turns out to deviate, the [LibretroInput] log
//  prints every unmapped HID button as "btn=N usage=0xNN" so we can
//  tweak the mapping without guessing.

import Foundation
import IOKit.hid
import GameController
import Vapor

// MARK: - Controller profile (per-device button remap)
//
// Button-name keys: "A", "B", "X", "Y", "SELECT", "START", "L", "R",
// "L2", "R2", "L3", "R3". Values are HID Button-page usages (1-indexed)
// captured during calibration. Devices without a profile fall back to
// the hardcoded default mapping in LibretroInput.defaultMapping.
struct ControllerProfile: Codable, Content {
    let vendorID: Int
    let productID: Int
    let locationID: Int
    let productName: String
    var mapping: [String: Int]  // RetroPad button name → HID usage
    /// Sticky port assignment (0 = player 1, 1 = player 2, …).
    /// Persisted on first attach. Restored on subsequent attaches so
    /// macOS HID enumeration order doesn't shuffle who's player 1
    /// across app launches. Optional for back-compat with profiles
    /// written before this field existed.
    var preferredPort: Int? = nil
    /// D-pad-as-buttons fallback. Most controllers report d-pad as a
    /// HAT switch (HID 0x01:0x39) or as the X/Y stick axes — both
    /// are handled universally in handleValue without per-device
    /// calibration. A small minority of controllers report d-pad as
    /// 4 discrete buttons; for those, calibration captures the HID
    /// button usages here under "UP" / "DOWN" / "LEFT" / "RIGHT".
    /// nil means "this controller's d-pad goes through the universal
    /// HAT/axis path." Optional for back-compat with profiles written
    /// before this field existed.
    var dpadButtons: [String: Int]? = nil
    /// Transport recorded at last attach ("USB", "Bluetooth", etc).
    /// Used to drive the lookup-key strategy (BT keys ignore
    /// locationID since it changes every reconnect). Optional for
    /// back-compat.
    var transport: String? = nil
}

private struct ControllersConfig: Codable {
    var profiles: [ControllerProfile] = []
}

private let kControllerKeys: [String] = [
    "A", "B", "X", "Y",
    "SELECT", "START",
    "L", "R", "L2", "R2", "L3", "R3",
    "UP", "DOWN", "LEFT", "RIGHT",
]

private func retroPadID(forName name: String) -> Int {
    switch name {
    case "B":      return Int(RETRO_DEVICE_ID_JOYPAD_B)
    case "Y":      return Int(RETRO_DEVICE_ID_JOYPAD_Y)
    case "SELECT": return Int(RETRO_DEVICE_ID_JOYPAD_SELECT)
    case "START":  return Int(RETRO_DEVICE_ID_JOYPAD_START)
    case "UP":     return Int(RETRO_DEVICE_ID_JOYPAD_UP)
    case "DOWN":   return Int(RETRO_DEVICE_ID_JOYPAD_DOWN)
    case "LEFT":   return Int(RETRO_DEVICE_ID_JOYPAD_LEFT)
    case "RIGHT":  return Int(RETRO_DEVICE_ID_JOYPAD_RIGHT)
    case "A":      return Int(RETRO_DEVICE_ID_JOYPAD_A)
    case "X":      return Int(RETRO_DEVICE_ID_JOYPAD_X)
    case "L":      return Int(RETRO_DEVICE_ID_JOYPAD_L)
    case "R":      return Int(RETRO_DEVICE_ID_JOYPAD_R)
    case "L2":     return Int(RETRO_DEVICE_ID_JOYPAD_L2)
    case "R2":     return Int(RETRO_DEVICE_ID_JOYPAD_R2)
    case "L3":     return Int(RETRO_DEVICE_ID_JOYPAD_L3)
    case "R3":     return Int(RETRO_DEVICE_ID_JOYPAD_R3)
    default:       return -1
    }
}

final class LibretroInput {
    static let shared = LibretroInput()

    /// Number of RetroPad button IDs we snapshot per port.
    /// Indexes match RETRO_DEVICE_ID_JOYPAD_*.
    private static let buttonCount = 16
    /// Up to two players for now.
    private static let maxPorts = 2

    /// snapshot[port][buttonId] — the lookup table input_state reads.
    private var snapshot: [[Bool]] = Array(
        repeating: Array(repeating: false, count: buttonCount),
        count: maxPorts)
    private let snapshotLock = NSLock()

    /// Previous-frame snapshot, used to detect rising edges of
    /// logical buttons for the WebController bridge. Mirrors snapshot
    /// in shape; updated INSIDE the snapshot lock at the bottom of
    /// handleValue, after the new state is committed.
    private var prevSnapshot: [[Bool]] = Array(
        repeating: Array(repeating: false, count: buttonCount),
        count: maxPorts)

    /// Rising-edge callback for the WebController bridge. Fires on
    /// the main runloop (HID events are scheduled there) so the
    /// subscriber can directly call WKWebView.evaluateJavaScript
    /// without dispatch hopping. Args: (port 0-based, retro button
    /// id from RETRO_DEVICE_ID_JOYPAD_*).
    ///
    /// Lives on the input layer (vs higher up) because we already
    /// have the per-controller calibrated snapshot here — anything
    /// downstream would be re-implementing the same HID parsing.
    /// When a libretro session is playing this is mostly noise; the
    /// bridge filters by "is the WKWebView the active channel?"
    /// rather than gating here.
    var onLogicalButtonDown: ((_ port: Int, _ retroId: Int) -> Void)?

    /// Logical buttons we surface to the bridge. L/R shoulders added
    /// 2026-04-25 evening so the games TV browse page can map them
    /// to letter-jump (D-pad UP/DOWN are now row-nav).
    private static let bridgeButtons: [Int] = [
        Int(RETRO_DEVICE_ID_JOYPAD_UP),
        Int(RETRO_DEVICE_ID_JOYPAD_DOWN),
        Int(RETRO_DEVICE_ID_JOYPAD_LEFT),
        Int(RETRO_DEVICE_ID_JOYPAD_RIGHT),
        Int(RETRO_DEVICE_ID_JOYPAD_A),
        Int(RETRO_DEVICE_ID_JOYPAD_B),
        // X / Y added 2026-04-26 evening — without these, an
        // uncalibrated controller whose face buttons happen to land
        // on JOYPAD_X / JOYPAD_Y under the default mapping table
        // would have those presses silently dropped (no rising edge
        // → no bridge callback → no krevonHandleControllerInput on
        // the page). That breaks the bootstrap path: brand-new
        // user can't reach the calibration wizard with their pad.
        Int(RETRO_DEVICE_ID_JOYPAD_X),
        Int(RETRO_DEVICE_ID_JOYPAD_Y),
        Int(RETRO_DEVICE_ID_JOYPAD_L),
        Int(RETRO_DEVICE_ID_JOYPAD_R),
        Int(RETRO_DEVICE_ID_JOYPAD_START),
        Int(RETRO_DEVICE_ID_JOYPAD_SELECT),
    ]

    /// Subset that auto-repeats while held. Hold-to-repeat exists for
    /// the games-browse page so users can scroll through 858 NES titles
    /// without 858 button presses (added 2026-04-25).
    /// A/B/START/SELECT intentionally NOT in this set — re-firing
    /// CONFIRM while the user holds A on the rent screen would
    /// double-rent. Only nav-class inputs auto-repeat.
    private static let repeatableBridgeButtons: Set<Int> = [
        Int(RETRO_DEVICE_ID_JOYPAD_UP),
        Int(RETRO_DEVICE_ID_JOYPAD_DOWN),
        Int(RETRO_DEVICE_ID_JOYPAD_LEFT),
        Int(RETRO_DEVICE_ID_JOYPAD_RIGHT),
        Int(RETRO_DEVICE_ID_JOYPAD_L),
        Int(RETRO_DEVICE_ID_JOYPAD_R),
    ]
    /// Initial delay before auto-repeat kicks in. Matches macOS's
    /// "Key repeat delay" feel — long enough that single taps don't
    /// accidentally repeat, short enough that holding feels responsive.
    private static let repeatInitialDelay: DispatchTimeInterval = .milliseconds(380)
    /// Interval between repeats once auto-repeat is active. ~11 Hz —
    /// quick enough to feel snappy paging through 100+ pages, slow
    /// enough that single-tile nav is still controllable.
    private static let repeatInterval: DispatchTimeInterval = .milliseconds(90)

    /// Active hold-to-repeat timers, keyed "port:retroId".
    private var repeatTimers: [String: DispatchSourceTimer] = [:]

    /// Set of "port:usage" keys we've already logged as unmapped, so
    /// the diagnostic NSLog in handleValue fires once per pair instead
    /// of every press. See LibretroInput.swift:~496.
    static var loggedUnmappedKeys: Set<String> = []
    private let repeatTimerQueue = DispatchQueue(label: "krevon.libretroinput.repeat")

    /// IOHIDManager + per-port device assignment.
    private var manager: IOHIDManager?
    private var portDevices: [IOHIDDevice?] = Array(repeating: nil, count: maxPorts)

    /// GameController.framework fallback for trigger axes AND for the
    /// View / Menu / Home buttons on Xbox-class wireless controllers.
    /// Apple's GC framework reserves both: trigger axes (Rx/Ry) AND
    /// the system buttons (View, Menu, Home) for GCExtendedGamepad on
    /// macOS — when this happens raw IOHID never sees those events.
    /// IOHID still owns face / shoulder / stick / d-pad; GC bridges
    /// only what IOHID can't. See attachGC for the full handler set.
    private var portGCControllers: [GCController?] = Array(repeating: nil, count: maxPorts)

    /// Synthetic HID usage codes assigned to GameController-framework-
    /// only buttons (View, Menu, Home on Xbox / Series controllers).
    /// Real HID button-page (0x09) usages are 1..255, so values >= 0xF0
    /// are unambiguous synthetics. The calibration wizard captures these
    /// as if they were real button-page indices (lastCapturedPress
    /// stores the synthetic), the per-device profile stores
    /// `synthetic → role` like any other button, and the GC handlers in
    /// attachGC look up `portMaps[port][synthetic]` to drive the
    /// snapshot at play time. Same pipeline as triggers — they use the
    /// `lastCapturedDirection` channel ("L2"/"R2") instead of raw
    /// usages because triggers are captured by direction-name; system
    /// buttons aren't directional, so they ride the usage channel.
    static let GC_USAGE_OPTIONS: UInt32 = 0xF0   // Xbox View / PS Share
    static let GC_USAGE_MENU:    UInt32 = 0xF1   // Xbox Menu / PS Options
    static let GC_USAGE_HOME:    UInt32 = 0xF2   // Xbox Guide / PS PS-button
    static let GC_USAGE_LTRIG:   UInt32 = 0xF3   // Left analog trigger via GC
    static let GC_USAGE_RTRIG:   UInt32 = 0xF4   // Right analog trigger via GC
    static let GC_USAGE_LSTICK:  UInt32 = 0xF5   // Left thumbstick click via GC
    static let GC_USAGE_RSTICK:  UInt32 = 0xF6   // Right thumbstick click via GC
    private var gcConnectObs: NSObjectProtocol?
    private var gcDisconnectObs: NSObjectProtocol?

    // MARK: - Calibration / per-device mapping

    /// Persisted per-device button maps, keyed by VID:PID:LocationID.
    private var profiles: [String: ControllerProfile] = [:]

    /// Cached per-port "active" usage→retroId table, computed when a
    /// device attaches (uses its profile if present, else defaults).
    private var portMaps: [[UInt32: Int]] = Array(repeating: [:], count: maxPorts)

    /// Calibration capture state per port. When .active for port N,
    /// every press (intVal != 0) on that port records (usage, time)
    /// into lastCapturedPress[port] without updating snapshot[port].
    /// The wizard polls /player/emulator/controllers/{port}/last-press
    /// to read these.
    private var captureActive: [Bool] = Array(repeating: false, count: maxPorts)

    /// True when any port has calibration active. Cached for cheap
    /// per-event lookup in handleValue / handleGCTrigger / the rising-
    /// edge bridge — we touch it on every input event, so don't want
    /// to scan the captureActive array each time. Used to decide
    /// whether to suppress snapshot updates entirely (so the bridge
    /// doesn't fire and the underlying carousel stays still during
    /// calibration). Capture itself is still per-port — only the
    /// controller bound to the calibrating port produces mapping data.
    private var anyCaptureActive: Bool = false
    private var lastCapturedPress: [(usage: Int, time: Date)?] = Array(repeating: nil, count: maxPorts)
    /// Per-port edge-detection state for GC-framework triggers. Apple
    /// dispatches ~100 value-change events during a single trigger
    /// pull; without rising-edge detection each one rewrote
    /// lastCapturedPress and the user couldn't get out of the dedup
    /// race during calibration. We capture only on the false→true
    /// transition (left, right). Reset to false on release so a
    /// second pull captures again.
    private var gcLeftTriggerDown: [Bool] = Array(repeating: false, count: maxPorts)
    private var gcRightTriggerDown: [Bool] = Array(repeating: false, count: maxPorts)
    /// Direction captured during calibration via HAT switch (0x39) or
    /// stick X/Y (0x30/0x31) deflection past 50% threshold. Wizard
    /// uses this to advance the d-pad UP/DOWN/LEFT/RIGHT prompts even
    /// for controllers whose d-pad never sends button-page events.
    /// Always one of "UP" / "DOWN" / "LEFT" / "RIGHT".
    private var lastCapturedDirection: [String?] = Array(repeating: nil, count: maxPorts)
    private var lastCapturedDirectionTime: [Date?] = Array(repeating: nil, count: maxPorts)

    private init() { loadProfiles() }

    // MARK: - Profile persistence

    private static var profilesURL: URL {
        FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask).first!
            .appendingPathComponent("KrevonPlayer", isDirectory: true)
            .appendingPathComponent("controllers.json")
    }

    private func loadProfiles() {
        guard let data = try? Data(contentsOf: Self.profilesURL),
              let cfg = try? JSONDecoder().decode(ControllersConfig.self, from: data)
        else { return }
        var dict: [String: ControllerProfile] = [:]
        for p in cfg.profiles {
            dict[Self.profileKey(vid: p.vendorID, pid: p.productID, loc: p.locationID)] = p
        }
        profiles = dict
        NSLog("%@", "[LibretroInput] loaded \(cfg.profiles.count) controller profile(s)")
    }

    private func saveProfiles() {
        let cfg = ControllersConfig(profiles: Array(profiles.values))
        do {
            try FileManager.default.createDirectory(at: Self.profilesURL.deletingLastPathComponent(), withIntermediateDirectories: true)
            let data = try JSONEncoder().encode(cfg)
            try data.write(to: Self.profilesURL)
            NSLog("%@", "[LibretroInput] saved \(cfg.profiles.count) controller profile(s)")
        } catch {
            NSLog("%@", "[LibretroInput] saveProfiles failed: \(error)")
        }
    }

    static func profileKey(vid: Int, pid: Int, loc: Int) -> String {
        return String(format: "%04X:%04X:%08X", vid, pid, loc)
    }

    private static func deviceMeta(_ d: IOHIDDevice) -> (vid: Int, pid: Int, loc: Int, name: String, transport: String) {
        let vid  = (IOHIDDeviceGetProperty(d, kIOHIDVendorIDKey  as CFString) as? Int) ?? 0
        let pid  = (IOHIDDeviceGetProperty(d, kIOHIDProductIDKey as CFString) as? Int) ?? 0
        let loc  = (IOHIDDeviceGetProperty(d, kIOHIDLocationIDKey as CFString) as? Int) ?? 0
        let name = (IOHIDDeviceGetProperty(d, kIOHIDProductKey   as CFString) as? String) ?? "?"
        let transport = (IOHIDDeviceGetProperty(d, kIOHIDTransportKey as CFString) as? String) ?? ""
        return (vid, pid, loc, name, transport)
    }

    /// Bluetooth devices get a fresh locationID on every pairing, so a
    /// strict VID:PID:LOC profile key would treat each reconnect as a
    /// brand-new device and lose the calibration. Solve it by clamping
    /// locationID to 0 for Bluetooth, so the BT profile key reduces to
    /// VID:PID:00000000 and is stable across reconnects. USB devices
    /// keep their real locationID — that lets two physically identical
    /// USB pads on different ports each have their own profile.
    private static func stableLocation(loc: Int, transport: String) -> Int {
        return transport.lowercased().contains("blue") ? 0 : loc
    }

    /// Compute the active usage→retroId table for a device. Uses its
    /// persisted profile if one exists, else the default table.
    private func buildMap(for device: IOHIDDevice) -> [UInt32: Int] {
        let m = Self.deviceMeta(device)
        let stableLoc = Self.stableLocation(loc: m.loc, transport: m.transport)
        let key = Self.profileKey(vid: m.vid, pid: m.pid, loc: stableLoc)
        if let profile = profiles[key] {
            var out: [UInt32: Int] = [:]
            for (name, usage) in profile.mapping {
                let retroId = retroPadID(forName: name)
                if retroId >= 0 { out[UInt32(usage)] = retroId }
            }
            // Also fold in d-pad-as-buttons fallback for the rare
            // controllers that don't use a HAT or stick X/Y for d-pad.
            if let dpad = profile.dpadButtons {
                for (name, usage) in dpad {
                    let retroId = retroPadID(forName: name)
                    if retroId >= 0 { out[UInt32(usage)] = retroId }
                }
            }
            return out
        }
        return Self.defaultMappingTable()
    }

    /// The hardcoded fallback table — used when a controller has no
    /// persisted profile yet. Tuned for SAFFUN-style Switch-Pro-clones
    /// (verified empirically against SAFFUN pads + SMB2). Other pads
    /// in the wild may need to run the calibration wizard, which
    /// produces a per-device profile that overrides this table.
    ///
    /// The 0xF0..0xF2 entries are synthetic usages assigned to the
    /// GameController-framework-only system buttons (View / Menu /
    /// Home on Xbox + Series controllers). See attachGC for why those
    /// can't ride the IOHID button-page path. Mapping View → SELECT
    /// and Menu → START makes a stock Xbox pad work out-of-box; Home
    /// is intentionally unmapped (libretro cores have no HOME button,
    /// and the user can re-target it from the calibration wizard if
    /// they want it as a non-default role).
    static func defaultMappingTable() -> [UInt32: Int] {
        return [
            1:  Int(RETRO_DEVICE_ID_JOYPAD_A),
            2:  Int(RETRO_DEVICE_ID_JOYPAD_B),
            3:  Int(RETRO_DEVICE_ID_JOYPAD_X),
            4:  Int(RETRO_DEVICE_ID_JOYPAD_Y),
            9:  Int(RETRO_DEVICE_ID_JOYPAD_SELECT),
            10: Int(RETRO_DEVICE_ID_JOYPAD_START),
            11: Int(RETRO_DEVICE_ID_JOYPAD_L),
            12: Int(RETRO_DEVICE_ID_JOYPAD_R),
            5:  Int(RETRO_DEVICE_ID_JOYPAD_L2),
            6:  Int(RETRO_DEVICE_ID_JOYPAD_R2),
            13: Int(RETRO_DEVICE_ID_JOYPAD_L3),
            14: Int(RETRO_DEVICE_ID_JOYPAD_R3),
            // Xbox / Series wireless system buttons via GameController.framework.
            GC_USAGE_OPTIONS: Int(RETRO_DEVICE_ID_JOYPAD_SELECT),
            GC_USAGE_MENU:    Int(RETRO_DEVICE_ID_JOYPAD_START),
            // Xbox-class analog triggers + thumbstick clicks ride GC
            // framework synthetic usages so the same default works
            // out-of-box without requiring calibration to bake them
            // into a per-device profile.
            GC_USAGE_LTRIG:   Int(RETRO_DEVICE_ID_JOYPAD_L2),
            GC_USAGE_RTRIG:   Int(RETRO_DEVICE_ID_JOYPAD_R2),
            GC_USAGE_LSTICK:  Int(RETRO_DEVICE_ID_JOYPAD_L3),
            GC_USAGE_RSTICK:  Int(RETRO_DEVICE_ID_JOYPAD_R3),
        ]
    }

    // MARK: - Public

    /// Start listening for HID gamepads. Idempotent.
    func start() {
        if manager != nil { return }
        let m = IOHIDManagerCreate(kCFAllocatorDefault, IOOptionBits(kIOHIDOptionsTypeNone))
        manager = m

        // Match anything on the Generic Desktop page that's a Joystick
        // (usage 4) or Game Pad (usage 5). Two dictionaries OR'd via
        // IOHIDManagerSetDeviceMatchingMultiple.
        let matchJoystick: [String: Any] = [
            kIOHIDDeviceUsagePageKey as String: 0x01,  // Generic Desktop
            kIOHIDDeviceUsageKey     as String: 0x04,  // Joystick
        ]
        let matchGamepad: [String: Any] = [
            kIOHIDDeviceUsagePageKey as String: 0x01,
            kIOHIDDeviceUsageKey     as String: 0x05,  // Game Pad
        ]
        IOHIDManagerSetDeviceMatchingMultiple(m, [matchJoystick, matchGamepad] as CFArray)

        // Self-context for callbacks.
        let ctx = Unmanaged.passUnretained(self).toOpaque()

        IOHIDManagerRegisterDeviceMatchingCallback(m, { ctx, _, _, device in
            guard let ctx = ctx else { return }
            let me = Unmanaged<LibretroInput>.fromOpaque(ctx).takeUnretainedValue()
            me.attach(device)
        }, ctx)

        IOHIDManagerRegisterDeviceRemovalCallback(m, { ctx, _, _, device in
            guard let ctx = ctx else { return }
            let me = Unmanaged<LibretroInput>.fromOpaque(ctx).takeUnretainedValue()
            me.detach(device)
        }, ctx)

        IOHIDManagerRegisterInputValueCallback(m, { ctx, _, _, value in
            guard let ctx = ctx else { return }
            let me = Unmanaged<LibretroInput>.fromOpaque(ctx).takeUnretainedValue()
            me.handleValue(value)
        }, ctx)

        IOHIDManagerScheduleWithRunLoop(m, CFRunLoopGetMain(), CFRunLoopMode.defaultMode.rawValue)
        let openResult = IOHIDManagerOpen(m, IOOptionBits(kIOHIDOptionsTypeNone))
        if openResult != kIOReturnSuccess {
            NSLog(String(format: "[LibretroInput] IOHIDManagerOpen failed: 0x%X", openResult))
        }
        NSLog("[LibretroInput] HID manager started")

        // GameController.framework fallback (triggers only). See
        // portGCControllers comment for rationale.
        startGameControllerBridge()
    }

    private func startGameControllerBridge() {
        // Opt into background event delivery — without this, GC framework
        // only fires handlers while our app is the frontmost / key window.
        // The user's calibration wizard is in a browser, and during normal
        // play the KrevonPlayer window is full-screen but might not be "key"
        // by AppKit's reckoning. shouldMonitorBackgroundEvents=true lets
        // us receive trigger events regardless.
        GCController.shouldMonitorBackgroundEvents = true

        gcConnectObs = NotificationCenter.default.addObserver(
            forName: .GCControllerDidConnect, object: nil, queue: .main
        ) { [weak self] note in
            if let gc = note.object as? GCController { self?.attachGC(gc) }
        }
        gcDisconnectObs = NotificationCenter.default.addObserver(
            forName: .GCControllerDidDisconnect, object: nil, queue: .main
        ) { [weak self] note in
            if let gc = note.object as? GCController { self?.detachGC(gc) }
        }
        // Pick up controllers already connected at start.
        for gc in GCController.controllers() { attachGC(gc) }
    }

    private func attachGC(_ gc: GCController) {
        guard let ext = gc.extendedGamepad else {
            NSLog("%@", "[LibretroInput-GC] \(gc.vendorName ?? "?") has no extendedGamepad — skipping")
            return
        }
        // Try to align with the IOHID port for the same physical device.
        // GCController doesn't expose VID/PID directly so we match by
        // vendorName loose-contains against the IOHIDDevice's product
        // name. If no match, take the first free GC port.
        var port: Int? = nil
        for i in 0..<portDevices.count where portGCControllers[i] == nil {
            if let dev = portDevices[i] {
                let m = Self.deviceMeta(dev)
                if let gcName = gc.vendorName,
                   m.name.contains(gcName) || gcName.contains(m.name) {
                    port = i; break
                }
            }
        }
        if port == nil {
            for i in 0..<portGCControllers.count where portGCControllers[i] == nil {
                port = i; break
            }
        }
        guard let p = port else {
            NSLog("%@", "[LibretroInput-GC] no free port for \(gc.vendorName ?? "?")")
            return
        }
        portGCControllers[p] = gc
        NSLog("%@", "[LibretroInput-GC] port \(p + 1) ← \(gc.vendorName ?? "?") (trigger axes via GameController.framework)")

        ext.leftTrigger.valueChangedHandler = { [weak self] _, value, pressed in
            self?.handleGCTrigger(port: p, isLeft: true, value: value, pressed: pressed)
        }
        ext.rightTrigger.valueChangedHandler = { [weak self] _, value, pressed in
            self?.handleGCTrigger(port: p, isLeft: false, value: value, pressed: pressed)
        }

        // System buttons that GameController.framework reserves on
        // Xbox / Xbox Series wireless controllers (and similar on
        // PlayStation pads). Without these handlers IOHID never sees
        // a press of the View button, so calibration gets stuck on
        // the SELECT prompt for an Xbox controller. Same shape as the
        // trigger handlers — fire into lastCapturedPress during
        // calibration so the wizard advances, drive the snapshot via
        // portMaps lookup during normal play.
        ext.buttonOptions?.pressedChangedHandler = { [weak self] _, _, pressed in
            self?.handleGCSystemButton(port: p, usage: Self.GC_USAGE_OPTIONS,
                                       label: "OPTIONS/VIEW", pressed: pressed)
        }
        ext.buttonMenu.pressedChangedHandler = { [weak self] _, _, pressed in
            self?.handleGCSystemButton(port: p, usage: Self.GC_USAGE_MENU,
                                       label: "MENU/START", pressed: pressed)
        }
        if #available(macOS 11.0, *) {
            ext.buttonHome?.pressedChangedHandler = { [weak self] _, _, pressed in
                self?.handleGCSystemButton(port: p, usage: Self.GC_USAGE_HOME,
                                           label: "HOME/GUIDE", pressed: pressed)
            }
        }

        // Thumbstick-click buttons (L3 / R3). On Xbox-class wireless
        // pads, GC framework grabs these and IOHID never sees the
        // clicks — so the calibration wizard would otherwise hang at
        // the L3 / R3 prompt forever. Same synthetic-usage bridge as
        // View / Menu so the wizard's usage-only poll picks them up.
        // Note: thumbstick clicks are exposed at the GAMEPAD level
        // (`ext.leftThumbstickButton`, not `ext.leftThumbstick.button`)
        // and are optional — older controllers may not have them.
        ext.leftThumbstickButton?.pressedChangedHandler = { [weak self] _, _, pressed in
            self?.handleGCSystemButton(port: p, usage: Self.GC_USAGE_LSTICK,
                                       label: "L3 (left stick click)", pressed: pressed)
        }
        ext.rightThumbstickButton?.pressedChangedHandler = { [weak self] _, _, pressed in
            self?.handleGCSystemButton(port: p, usage: Self.GC_USAGE_RSTICK,
                                       label: "R3 (right stick click)", pressed: pressed)
        }
        // Gamepad-level handler that fires on ANY input — used as the
        // diagnostic confirming GC framework is delivering events
        // AND as a fallback bridge for elements whose per-element
        // handler doesn't fire reliably. Empirically observed on
        // Xbox Wireless Controller (2026-05-05): the
        // `ext.leftTrigger.valueChangedHandler` and
        // `ext.rightTrigger.valueChangedHandler` registrations above
        // never fire, but Apple still delivers the trigger events to
        // THIS handler. Routing trigger events from here as well so
        // the calibration wizard's L2 / R2 prompts can advance on
        // Xbox pads.
        let leftTriggerObj = ext.leftTrigger
        let rightTriggerObj = ext.rightTrigger
        ext.valueChangedHandler = { [weak self] _, element in
            let key = "gcAny:\(p):\(ObjectIdentifier(element).hashValue)"
            if !Self.loggedUnmappedKeys.contains(key) {
                Self.loggedUnmappedKeys.insert(key)
                NSLog("%@", "[LibretroInput-GC] port \(p + 1) ANY input fired (\(element)) — GC pipeline is alive")
            }
            // Trigger fallback: per-element handlers don't fire on
            // Xbox controllers, so we have to bridge here. Identity
            // comparison against the cached trigger objects from
            // attach time so we don't create per-event closures.
            if element === leftTriggerObj {
                let btn = leftTriggerObj as GCControllerButtonInput
                self?.handleGCTrigger(port: p, isLeft: true,
                                      value: btn.value, pressed: btn.isPressed)
            } else if element === rightTriggerObj {
                let btn = rightTriggerObj as GCControllerButtonInput
                self?.handleGCTrigger(port: p, isLeft: false,
                                      value: btn.value, pressed: btn.isPressed)
            }
        }
    }

    private func detachGC(_ gc: GCController) {
        for i in 0..<portGCControllers.count where portGCControllers[i] === gc {
            portGCControllers[i] = nil
            NSLog("%@", "[LibretroInput-GC] port \(i + 1) GC disconnected")
            return
        }
    }

    private func handleGCTrigger(port: Int, isLeft: Bool, value: Float, pressed: Bool) {
        // Threshold mirrors the Rx/Ry IOHID branch: 25% of full deflection
        // counts as a press. `pressed` from GC framework is its own
        // hysteresis decision; we OR with our threshold check so light
        // touches don't bounce.
        let isDown = pressed || value > 0.25
        let retroId = isLeft
            ? Int(RETRO_DEVICE_ID_JOYPAD_L2)
            : Int(RETRO_DEVICE_ID_JOYPAD_R2)
        let dirName = isLeft ? "L2" : "R2"

        // Diagnostic: log first time per port+side, AND every time during
        // calibration so wizard behavior is visible.
        let key = "gctrig:\(port):\(isLeft ? "L" : "R")"
        let firstSeen = !Self.loggedUnmappedKeys.contains(key)
        if firstSeen { Self.loggedUnmappedKeys.insert(key) }
        if firstSeen || captureActive[port] {
            NSLog(String(format: "[LibretroInput-GC] port %d %@ trigger value=%.3f pressed=%@ captureActive=%@",
                         port + 1, isLeft ? "left" : "right", Double(value),
                         isDown ? "YES" : "no",
                         captureActive[port] ? "YES" : "no"))
        }

        snapshotLock.lock()
        if anyCaptureActive {
            if captureActive[port] {
                // Rising-edge detection: Apple's GC framework fires
                // ~100 value-change events during a single trigger
                // pull (one per HID poll while held). Without this
                // gate every event rewrote lastCapturedPress and the
                // wizard's 200ms poll cadence couldn't get out of
                // the captured-set dedup race — by the time a user
                // moved on to the next prompt, stale 0xF3 was still
                // arriving and either kept hitting dup-skip OR
                // (worse) leaked forward to a step where it wasn't a
                // dup anymore. Only capture on the false→true edge.
                let prevDown = isLeft ? gcLeftTriggerDown[port] : gcRightTriggerDown[port]
                if isDown && !prevDown {
                    // Two channels: lastCapturedDirection ("L2"/"R2")
                    // for any consumer that thinks of triggers as
                    // named directions, AND lastCapturedPress with a
                    // synthetic usage code so the wizard's usage-only
                    // poll (controllers.html:417 reads j.usage but
                    // ignores j.direction) advances on the trigger
                    // step.
                    lastCapturedDirection[port] = dirName
                    lastCapturedDirectionTime[port] = Date()
                    let synthetic = isLeft ? Self.GC_USAGE_LTRIG : Self.GC_USAGE_RTRIG
                    lastCapturedPress[port] = (Int(synthetic), Date())
                }
                if isLeft { gcLeftTriggerDown[port] = isDown }
                else      { gcRightTriggerDown[port] = isDown }
            }
            // Skip snapshot update during calibration so the bridge
            // doesn't fire and the background carousel stays put,
            // regardless of which controller fires.
        } else {
            snapshot[port][retroId] = isDown
            // Reset edge-state when not in calibration too so a
            // post-calibration session starts clean.
            if isLeft { gcLeftTriggerDown[port] = isDown }
            else      { gcRightTriggerDown[port] = isDown }
        }
        snapshotLock.unlock()
    }

    /// Bridge a GameController-framework system-button press (View /
    /// Menu / Home on Xbox-class wireless controllers) into the same
    /// pipeline raw IOHID button-page events use. macOS reserves
    /// these on Xbox / Series controllers — without this bridge the
    /// View button never fires through IOHID, so calibration on an
    /// Xbox pad gets stuck at the SELECT prompt forever.
    ///
    /// The synthetic usage codes (0xF0..0xF2) ride the same
    /// lastCapturedPress channel as real button-page usages — the
    /// calibration wizard sees a press and advances; the per-device
    /// profile stores `0xF0 → SELECT` (etc); at play time the
    /// portMaps lookup turns the synthetic into a retro ID and sets
    /// the snapshot bit.
    private func handleGCSystemButton(port: Int, usage: UInt32,
                                      label: String, pressed: Bool) {
        // First-seen + during-calibration logging mirrors the trigger
        // bridge so behavior is visible in player logs.
        let key = "gcbtn:\(port):\(usage)"
        let firstSeen = !Self.loggedUnmappedKeys.contains(key)
        if firstSeen { Self.loggedUnmappedKeys.insert(key) }
        if firstSeen || captureActive[port] {
            NSLog(String(format: "[LibretroInput-GC] port %d %@ button (synthetic usage=0x%02x) pressed=%@ captureActive=%@",
                         port + 1, label, usage,
                         pressed ? "YES" : "no",
                         captureActive[port] ? "YES" : "no"))
        }

        snapshotLock.lock()
        if anyCaptureActive {
            if captureActive[port], pressed {
                lastCapturedPress[port] = (Int(usage), Date())
            }
            // Same calibration-mode skip as IOHID button + trigger paths.
        } else if let retroId = portMaps[port][usage] {
            snapshot[port][retroId] = pressed
        }
        snapshotLock.unlock()
    }

    /// Called from retro_input_poll once per frame (60Hz). The HID
    /// snapshot is already kept current by handleValue, so we don't
    /// need to refresh it — but combo-hold detection MUST run here.
    /// handleValue only fires on button state *changes*, so a perfectly
    /// still hold of START+SELECT for 2s wouldn't otherwise be detected
    /// (no events, no timer). Polling at frame rate guarantees the
    /// combo-elapsed check runs as long as the core is ticking.
    func poll() {
        for port in 0..<portDevices.count where portDevices[port] != nil {
            checkResetCombo(port: port)
        }
    }

    /// Track first state() query per (port, device) so we can prove
    /// whether the core is actually polling port 1 at all.
    private var stateQueryLogged: [String: Bool] = [:]

    /// Read state — called from retro_input_state_t.
    func state(port: UInt32, device: UInt32, index: UInt32, id: UInt32) -> Int16 {
        let key = "\(port)/\(device)"
        if stateQueryLogged[key] == nil {
            stateQueryLogged[key] = true
            NSLog("%@", "[LibretroInput] core asked state(): port=\(port) device=\(device) — first time we've seen this combination")
        }
        guard device == UInt32(RETRO_DEVICE_JOYPAD) else { return 0 }
        let p = Int(port), b = Int(id)
        snapshotLock.lock(); defer { snapshotLock.unlock() }
        guard p < snapshot.count, b < snapshot[p].count else { return 0 }
        return snapshot[p][b] ? 1 : 0
    }

    // MARK: - Device lifecycle

    private func attach(_ device: IOHIDDevice) {
        let m = Self.deviceMeta(device)
        let stableLoc = Self.stableLocation(loc: m.loc, transport: m.transport)
        let key = Self.profileKey(vid: m.vid, pid: m.pid, loc: stableLoc)
        let savedProfile = profiles[key]
        // Element fingerprint — log every HID input element this device
        // exposes the FIRST time we see it. Hard data when calibration
        // misbehaves on a new controller in the wild ("does it even
        // expose a HAT switch? does d-pad live in some weird usage?").
        Self.logElementFingerprint(device, vid: m.vid, pid: m.pid, name: m.name)

        // Sticky port assignment: if this device has a saved
        // preferredPort AND that port is currently free, use it.
        // Otherwise fall back to first-free + persist that as the
        // new preferred port. Means macOS HID enumeration order
        // stops shuffling player 1 vs player 2 across app launches.
        var assigned: Int? = nil
        if let pref = savedProfile?.preferredPort,
           pref >= 0, pref < Self.maxPorts,
           portDevices[pref] == nil {
            assigned = pref
        } else {
            for i in 0..<Self.maxPorts {
                if portDevices[i] == nil { assigned = i; break }
            }
        }
        guard let port = assigned else {
            NSLog(String(format: "[LibretroInput] no free port for %@ (VID=0x%04X PID=0x%04X loc=0x%08X transport=%@) — ignoring",
                         m.name, m.vid, m.pid, m.loc, m.transport))
            return
        }

        portDevices[port] = device
        portMaps[port] = buildMap(for: device)

        // Persist the assignment if this is the first time we've
        // seen this device, OR if our saved preference differs
        // from where we landed (= preferred port was busy, fell
        // back). The "differs" branch overwrites the preference
        // ONLY when we actually got a different port; we never
        // bump a sticky preference unilaterally.
        let prefKnown = savedProfile?.preferredPort != nil
        let prefMatches = savedProfile?.preferredPort == port
        if !prefKnown || !prefMatches {
            var newProfile = savedProfile ?? ControllerProfile(
                vendorID: m.vid, productID: m.pid, locationID: stableLoc,
                productName: m.name, mapping: [:]
            )
            newProfile.transport = m.transport
            // Only WRITE the preference when none was saved before —
            // first-attach assignment becomes sticky. If a preference
            // existed but we couldn't honor it (preferred port busy),
            // leave the preference alone so it sticks for next time
            // when conditions are different.
            if !prefKnown {
                newProfile.preferredPort = port
                profiles[key] = newProfile
                saveProfiles()
            }
        }

        NSLog(String(format: "[LibretroInput] port %d ← %@ (VID=0x%04X PID=0x%04X loc=0x%08X transport=%@ key=%@) profile=%@ pref=%@",
                     port + 1, m.name, m.vid, m.pid, m.loc, m.transport, key,
                     savedProfile != nil ? "custom" : "default",
                     savedProfile?.preferredPort.map { "\($0 + 1)" } ?? "none"))
    }

    /// Log every HID input element the device exposes — buttons,
    /// generic-desktop axes, HAT switch, etc. Fires once per device
    /// per session so the noise stays bounded but we always have
    /// fresh diagnostic data when a new controller is attached.
    private static func logElementFingerprint(_ device: IOHIDDevice,
                                              vid: Int, pid: Int,
                                              name: String) {
        guard let elements = IOHIDDeviceCopyMatchingElements(device, nil, IOOptionBits(kIOHIDOptionsTypeNone))
                as? [IOHIDElement] else { return }
        var lines: [String] = []
        for el in elements {
            let page = IOHIDElementGetUsagePage(el)
            let usage = IOHIDElementGetUsage(el)
            let lmin = IOHIDElementGetLogicalMin(el)
            let lmax = IOHIDElementGetLogicalMax(el)
            // Only log input elements (buttons + generic desktop axes /
            // HAT). Skip output/feature collections — too noisy.
            switch page {
            case 0x09:
                lines.append(String(format: "  button page=0x09 usage=%d range=[%d,%d]", usage, lmin, lmax))
            case 0x01:
                let label: String
                switch usage {
                case 0x30: label = "X (lstick X / d-pad X axis)"
                case 0x31: label = "Y (lstick Y / d-pad Y axis)"
                case 0x32: label = "Z (rstick X)"
                case 0x33: label = "Rx (l-trigger axis on Xbox layout)"
                case 0x34: label = "Ry (r-trigger axis on Xbox layout)"
                case 0x35: label = "Rz (rstick Y)"
                case 0x39: label = "HAT switch (d-pad)"
                default:    label = "generic-desktop usage=0x\(String(usage, radix:16))"
                }
                lines.append(String(format: "  generic-desktop usage=0x%02x range=[%d,%d] — %@", usage, lmin, lmax, label))
            default:
                break
            }
        }
        NSLog(String(format: "[LibretroInput] HID fingerprint for %@ (VID=0x%04X PID=0x%04X) — %d input element(s):", name, vid, pid, lines.count))
        for l in lines { NSLog("[LibretroInput]%@", l) }
    }

    private func detach(_ device: IOHIDDevice) {
        for i in 0..<portDevices.count {
            if portDevices[i] === device {
                portDevices[i] = nil
                snapshotLock.lock()
                snapshot[i] = Array(repeating: false, count: Self.buttonCount)
                snapshotLock.unlock()
                NSLog("%@", "[LibretroInput] port \(i + 1) disconnected")
                return
            }
        }
    }

    // MARK: - Input handling

    private func portIndex(of device: IOHIDDevice) -> Int? {
        for i in 0..<portDevices.count where portDevices[i] === device {
            return i
        }
        return nil
    }

    /// Track whether we've already logged "first input from port N" so
    /// the welcome log line fires once per attach.
    private var firstInputLogged = Array(repeating: false, count: maxPorts)

    /// Reset combo: when START + SELECT are held simultaneously for
    /// `resetHoldDuration` seconds on ANY port, fire LibretroCore.
    /// resetGame(). Tracks the start time of the current
    /// continuously-held combo per port (nil = not currently held).
    private var resetComboHoldStart: [CFAbsoluteTime?] = Array(repeating: nil, count: maxPorts)
    private static let resetHoldDuration: CFAbsoluteTime = 2.0
    private var resetFiredForCurrentHold = Array(repeating: false, count: maxPorts)

    private func handleValue(_ value: IOHIDValue) {
        let element = IOHIDValueGetElement(value)
        let device = IOHIDElementGetDevice(element)
        guard let port = portIndex(of: device) else { return }
        let usagePage = IOHIDElementGetUsagePage(element)
        let usage = IOHIDElementGetUsage(element)
        let intVal = IOHIDValueGetIntegerValue(value)

        if !firstInputLogged[port] {
            firstInputLogged[port] = true
            NSLog("%@", "[LibretroInput] port \(port + 1) first input received — controller live")
        }

        // Update one cell of snapshot[port] based on (usagePage, usage).
        // Explicit lock/unlock (not defer) because checkResetCombo at
        // the bottom needs to acquire the same lock, and NSLock isn't
        // reentrant — re-locking under a held lock deadlocks the HID
        // event thread, which freezes the main runloop, which freezes
        // the game. Verified the hard way 2026-04-24.
        snapshotLock.lock()

        switch usagePage {
        case 0x09:
            // Button page. Two-mode behavior during calibration:
            //   * Capture press IF this event is from the calibrating
            //     port — the user said "calibrate THIS controller" so
            //     only that controller's HID usages are valid mapping
            //     data. Pressing a DIFFERENT physical pad would
            //     cross-pollute the profile (different controllers
            //     have different button-to-usage assignments).
            //   * For ALL ports while ANY calibration is active: skip
            //     snapshot update so the WebChannelController bridge
            //     doesn't fire and the underlying carousel page stays
            //     put. Otherwise pressing the wrong pad would scroll
            //     the games carousel under the wizard popup.
            if anyCaptureActive {
                // Diagnostic: log every button-page event during cal so
                // we can see which physical controllers IOHID is even
                // delivering button events for. Suspect Apple's GC
                // framework intercepts SN30 / Xbox-class buttons and
                // hides them from raw IOHID, like it does for triggers.
                NSLog("%@", "[LibretroInput] CAL port=\(port + 1) button page=0x09 usage=\(usage) val=\(intVal) captureActive[port]=\(captureActive[port])")
                if captureActive[port], intVal != 0 {
                    lastCapturedPress[port] = (Int(usage), Date())
                }
                break  // don't update snapshot during calibration
            }
            // Normal play: look up retro ID via the per-port map (which
            // is the device's profile if calibrated, else defaults).
            if let retroId = portMaps[port][usage] {
                snapshot[port][retroId] = (intVal != 0)
            } else {
                // Unmapped — useful diagnostic for new pads, but log
                // ONCE per (port, usage) pair instead of every press,
                // otherwise an unmapped Home/Capture button on a Pro
                // Controller can spam dozens of identical lines per
                // second. Once a user runs the wizard the profile
                // fills in the gaps.
                let key = "\(port):\(usage)"
                if !Self.loggedUnmappedKeys.contains(key) {
                    Self.loggedUnmappedKeys.insert(key)
                    NSLog(String(format: "[LibretroInput] port %d unmapped HID button: usage=%d (val=%d) — first seen, suppressing further",
                                 port + 1, usage, intVal))
                }
            }

        case 0x01:
            // Generic Desktop. We care about hat (D-pad) and the X/Y stick.
            // Diagnostic: log first-time-seen for EVERY generic-desktop
            // usage so we can prove which axes the OS is actually
            // delivering for this controller. Helps debug "trigger
            // doesn't fire" — if usage 0x33/0x34 never log, we know
            // macOS is intercepting them.
            let gdKey = "gd:\(port):\(usage)"
            if !Self.loggedUnmappedKeys.contains(gdKey) {
                Self.loggedUnmappedKeys.insert(gdKey)
                NSLog(String(format: "[LibretroInput] port %d generic-desktop event usage=0x%02x intVal=%d (first time)",
                             port + 1, usage, intVal))
            }
            switch usage {
            case 0x39:
                // Hat switch. Different controllers encode this two ways:
                //   * 0-indexed ([0,7]): 0=N, 1=NE, ..., 7=NW. Neutral
                //     reported as 8 (out of range).
                //   * 1-indexed ([1,8]): 1=N, 2=NE, ..., 8=NW. Neutral
                //     reported as 0 (out of range).
                // Originally we just normalized intVal-lmin and tested
                // 0...7, which works for the 0-indexed case but for the
                // 1-indexed case (8BitDo SN30 Pro Xbox/Bluetooth mode)
                // would incorrectly treat the OUT-OF-RANGE 0 value as
                // "logical -1 → neutral" (correct) but ALSO treat the
                // valid 8=NW press as logical 7 (correct as NW). So the
                // direction logic actually works for both. The bug we
                // were going to fix doesn't exist for [1,8] hats whose
                // neutral state is the 0 value — verified by testing.
                // Keep this comment so the next person doesn't trip
                // on it.
                let lmin = Int(IOHIDElementGetLogicalMin(element))
                let lmax = Int(IOHIDElementGetLogicalMax(element))
                let logical = intVal - lmin
                let up    = (logical == 0 || logical == 1 || logical == 7)
                let right = (logical == 1 || logical == 2 || logical == 3)
                let down  = (logical == 3 || logical == 4 || logical == 5)
                let left  = (logical == 5 || logical == 6 || logical == 7)
                _ = lmax  // currently unused; kept for future ambiguous-encoding handling
                // Neutral if outside [0,7] after normalization. Per HID
                // 8-way HAT convention this covers both styles: 0-indexed
                // (0..7 directions, 8 = neutral) and 1-indexed (1..8 dirs,
                // 0 = neutral). Don't add a "high-boundary == neutral"
                // hack speculatively — would break controllers where the
                // top value really is a direction.
                let neutral = !(0...7 ~= logical)
                // Calibration capture: surface a single cardinal direction
                // when the user pushes the d-pad. The wizard polls this
                // to advance UP/DOWN/LEFT/RIGHT prompts even though the
                // d-pad never sends button-page events on a HAT-style
                // controller. We pick the FIRST cardinal hit (clockwise
                // from N) to disambiguate diagonals.
                if anyCaptureActive {
                    if captureActive[port], !neutral {
                        let dir: String?
                        if up         { dir = "UP" }
                        else if right { dir = "RIGHT" }
                        else if down  { dir = "DOWN" }
                        else if left  { dir = "LEFT" }
                        else          { dir = nil }
                        if let d = dir {
                            lastCapturedDirection[port] = d
                            lastCapturedDirectionTime[port] = Date()
                        }
                    }
                    break  // don't update snapshot during calibration
                }
                snapshot[port][Int(RETRO_DEVICE_ID_JOYPAD_UP)]    = neutral ? false : up
                snapshot[port][Int(RETRO_DEVICE_ID_JOYPAD_RIGHT)] = neutral ? false : right
                snapshot[port][Int(RETRO_DEVICE_ID_JOYPAD_DOWN)]  = neutral ? false : down
                snapshot[port][Int(RETRO_DEVICE_ID_JOYPAD_LEFT)]  = neutral ? false : left

            case 0x30, 0x31:
                // X / Y axis = left thumbstick. Some controllers use
                // X/Y *instead of* a hat switch for the d-pad. We OR
                // stick deflection into the d-pad bits so either path
                // works without the user noticing. Half-deflection
                // threshold from the element's logical range.
                let lmin = Int(IOHIDElementGetLogicalMin(element))
                let lmax = Int(IOHIDElementGetLogicalMax(element))
                let center = (lmin + lmax) / 2
                let halfRange = (lmax - lmin) / 4  // 50% of half-range
                let lo = intVal < center - halfRange
                let hi = intVal > center + halfRange
                // Calibration capture: same idea as the HAT branch —
                // surface the direction so the wizard advances on a
                // stick-as-d-pad controller too.
                if anyCaptureActive {
                    if captureActive[port], (lo || hi) {
                        let dir: String?
                        if usage == 0x30 {
                            dir = lo ? "LEFT" : (hi ? "RIGHT" : nil)
                        } else {
                            dir = lo ? "UP"   : (hi ? "DOWN"  : nil)
                        }
                        if let d = dir {
                            lastCapturedDirection[port] = d
                            lastCapturedDirectionTime[port] = Date()
                        }
                    }
                    break  // don't update snapshot during calibration
                }
                if usage == 0x30 {
                    // X axis: left/right.
                    snapshot[port][Int(RETRO_DEVICE_ID_JOYPAD_LEFT)]  = lo
                    snapshot[port][Int(RETRO_DEVICE_ID_JOYPAD_RIGHT)] = hi
                } else {
                    // Y axis: up (low) / down (high). HID Y usually
                    // goes positive = down.
                    snapshot[port][Int(RETRO_DEVICE_ID_JOYPAD_UP)]   = lo
                    snapshot[port][Int(RETRO_DEVICE_ID_JOYPAD_DOWN)] = hi
                }

            case 0x33, 0x34:
                // Rx (0x33) / Ry (0x34) = analog triggers on Xbox-style
                // controllers (incl. 8BitDo SN30 Pro in Bluetooth/Xbox
                // mode). Most older controllers send L2/R2 as plain HID
                // buttons (page 0x09 usages 11/12 etc.) — those still
                // work via the calibrated `mapping` table. This branch
                // covers the analog-axis case so trigger pulls register
                // as L2/R2 button presses without the user needing
                // per-device calibration. Threshold at 25% of full
                // range — triggers idle near 0 and rest at low values
                // due to drift, so a higher bar than the d-pad axes.
                let lmin = Int(IOHIDElementGetLogicalMin(element))
                let lmax = Int(IOHIDElementGetLogicalMax(element))
                let threshold = lmin + (lmax - lmin) / 4
                let pressed = intVal > threshold
                // Diagnostic: log first time we see EACH trigger axis fire
                // (proves event delivery), AND log every event while
                // calibration is active (so the wizard's behavior is
                // visible). Outside calibration we suppress to keep the
                // log clean during gameplay.
                let trigKey = "trig:\(port):\(usage)"
                let firstSeen = !Self.loggedUnmappedKeys.contains(trigKey)
                if firstSeen { Self.loggedUnmappedKeys.insert(trigKey) }
                if firstSeen || captureActive[port] {
                    NSLog(String(format: "[LibretroInput] port %d trigger axis usage=0x%02x intVal=%d range=[%d,%d] threshold=%d pressed=%@ captureActive=%@",
                                 port + 1, usage, intVal, lmin, lmax, threshold,
                                 pressed ? "YES" : "no",
                                 captureActive[port] ? "YES" : "no"))
                }
                // Capture during calibration: advance L2/R2 wizard steps
                // when the corresponding trigger is pulled. Persist as
                // direction-style "L2"/"R2" on the calibration target
                // port (any controller's trigger advances the wizard).
                if anyCaptureActive {
                    if captureActive[port], pressed {
                        lastCapturedDirection[port] = (usage == 0x33) ? "L2" : "R2"
                        lastCapturedDirectionTime[port] = Date()
                    }
                    break  // don't update snapshot during calibration
                }
                let retroId = (usage == 0x33)
                    ? Int(RETRO_DEVICE_ID_JOYPAD_L2)
                    : Int(RETRO_DEVICE_ID_JOYPAD_R2)
                snapshot[port][retroId] = pressed

            default:
                break
            }
        default:
            break
        }
        // Detect rising AND falling edges on bridge-relevant logical
        // buttons BEFORE releasing the lock so we have a coherent
        // view, but fire callbacks / start-stop repeat timers AFTER
        // unlocking so the callback can do anything (incl. calls
        // back into LibretroInput) without deadlocking.
        var risingEdges: [(port: Int, id: Int)] = []
        var fallingEdges: [(port: Int, id: Int)] = []
        for id in Self.bridgeButtons {
            let now = snapshot[port][id]
            let was = prevSnapshot[port][id]
            if  now && !was { risingEdges.append((port, id))  }
            if !now &&  was { fallingEdges.append((port, id)) }
            prevSnapshot[port][id] = now
        }

        snapshotLock.unlock()

        // Fire rising-edge callbacks (post-unlock, on the main
        // runloop). Bridge decides whether to relay to a webview
        // based on the active channel type.
        if let cb = onLogicalButtonDown {
            for edge in risingEdges {
                cb(edge.port, edge.id)
            }
        }

        // Hold-to-repeat: nav-class buttons that just went down get a
        // repeat timer; nav-class buttons that just went up have any
        // active repeat cancelled. A/B/START/SELECT skipped (not in
        // the repeatable set).
        for edge in risingEdges where Self.repeatableBridgeButtons.contains(edge.id) {
            startRepeat(port: edge.port, retroId: edge.id)
        }
        for edge in fallingEdges where Self.repeatableBridgeButtons.contains(edge.id) {
            cancelRepeat(port: edge.port, retroId: edge.id)
        }

        // After updating snapshot AND releasing the lock, check the
        // reset combo (it acquires the lock itself for its read).
        checkResetCombo(port: port)
    }

    // MARK: - Hold-to-repeat for nav buttons

    /// Start (or restart) the auto-repeat timer for a nav button on
    /// a given port. Fires the bridge callback every `repeatInterval`
    /// after an initial `repeatInitialDelay` while the button stays
    /// held. Self-cancels if the button releases without a falling
    /// edge ever firing (defensive — protects against missed events
    /// on device disconnect).
    private func startRepeat(port: Int, retroId: Int) {
        let key = "\(port):\(retroId)"
        // Cancel any prior timer for this port+button. Belt-and-
        // suspenders — shouldn't happen since we only get here on a
        // genuine rising edge.
        if let existing = repeatTimers.removeValue(forKey: key) {
            existing.cancel()
        }
        let t = DispatchSource.makeTimerSource(queue: repeatTimerQueue)
        t.schedule(deadline: .now() + Self.repeatInitialDelay,
                   repeating: Self.repeatInterval)
        t.setEventHandler { [weak self] in
            guard let self = self else { return }
            // Defensive self-cancel: if the snapshot says the button
            // is no longer pressed (we missed the falling edge for
            // any reason — hot-unplug, etc.), tear down the timer.
            self.snapshotLock.lock()
            let stillHeld = self.snapshot[port][retroId]
            self.snapshotLock.unlock()
            if !stillHeld {
                DispatchQueue.main.async {
                    self.cancelRepeat(port: port, retroId: retroId)
                }
                return
            }
            // Fire on main runloop where the rising-edge path also
            // fires; subscribers (WebChannelController) hop into
            // WKWebView.evaluateJavaScript on main, so this saves
            // them a queue switch.
            DispatchQueue.main.async {
                self.onLogicalButtonDown?(port, retroId)
            }
        }
        t.resume()
        repeatTimers[key] = t
    }

    private func cancelRepeat(port: Int, retroId: Int) {
        let key = "\(port):\(retroId)"
        if let t = repeatTimers.removeValue(forKey: key) {
            t.cancel()
        }
    }

    private func checkResetCombo(port: Int) {
        snapshotLock.lock()
        let row = snapshot[port]
        snapshotLock.unlock()
        let comboHeld = row[Int(RETRO_DEVICE_ID_JOYPAD_START)]
                     && row[Int(RETRO_DEVICE_ID_JOYPAD_SELECT)]
        let now = CFAbsoluteTimeGetCurrent()
        if comboHeld {
            if resetComboHoldStart[port] == nil {
                resetComboHoldStart[port] = now
                resetFiredForCurrentHold[port] = false
            } else if !resetFiredForCurrentHold[port],
                      let started = resetComboHoldStart[port],
                      now - started >= Self.resetHoldDuration {
                resetFiredForCurrentHold[port] = true
                NSLog("%@", "[LibretroInput] reset combo (START+SELECT 2s) on port \(port + 1) — firing")
                DispatchQueue.main.async {
                    LibretroCore.shared.resetGame()
                }
            }
        } else {
            resetComboHoldStart[port] = nil
            resetFiredForCurrentHold[port] = false
        }
    }

    /// Map HID button usage (1..N from UsagePage=0x09) to
    /// RetroPad ID. Returns -1 for "unmapped".
    // MARK: - Wizard API (called from Server.swift)

    struct ConnectedController: Codable, Content {
        let port: Int
        let vendorID: Int
        let productID: Int
        let locationID: Int
        let productName: String
        let profileKey: String
        let hasCustomProfile: Bool
        let mapping: [String: Int]  // RetroPad button name → HID usage (current effective)
    }

    func listControllers() -> [ConnectedController] {
        var out: [ConnectedController] = []
        for p in 0..<portDevices.count {
            guard let d = portDevices[p] else { continue }
            let m = Self.deviceMeta(d)
            let stableLoc = Self.stableLocation(loc: m.loc, transport: m.transport)
            let key = Self.profileKey(vid: m.vid, pid: m.pid, loc: stableLoc)
            let custom = profiles[key]
            // Effective mapping: invert portMaps[p] back to name→usage.
            var nameToUsage: [String: Int] = [:]
            for (usage, retroId) in portMaps[p] {
                if let name = retroPadName(forID: retroId) {
                    nameToUsage[name] = Int(usage)
                }
            }
            // hasCustomProfile means "user has actually calibrated this
            // controller's BUTTONS", not "we've written any disk record
            // for it". attach() writes a stub profile with just the
            // preferredPort + transport when a new pad is first seen,
            // so `custom != nil` was over-reporting. Empty mapping
            // means no calibration captured yet — page should still
            // auto-launch the wizard for it.
            let actuallyCalibrated = (custom?.mapping.isEmpty == false)
            out.append(ConnectedController(
                port: p + 1,
                vendorID: m.vid,
                productID: m.pid,
                locationID: m.loc,
                productName: m.name,
                profileKey: key,
                hasCustomProfile: actuallyCalibrated,
                mapping: custom?.mapping ?? nameToUsage
            ))
        }
        return out
    }

    func setCalibration(port: Int, active: Bool) {
        let idx = port - 1
        guard idx >= 0, idx < captureActive.count else { return }
        captureActive[idx] = active
        if active {
            lastCapturedPress[idx] = nil
            lastCapturedDirection[idx] = nil
            // Clear any held buttons across ALL ports — we're about
            // to suppress snapshot updates for the duration of
            // calibration and don't want a held button to fire a
            // stale rising edge when calibration ends.
            snapshotLock.lock()
            for i in 0..<snapshot.count {
                snapshot[i] = Array(repeating: false, count: Self.buttonCount)
            }
            snapshotLock.unlock()
        }
        anyCaptureActive = captureActive.contains(true)
    }

    /// Read the most recent calibration press for a port. Returns
    /// usage (HID button-page 0x09 usage if a button was pressed),
    /// direction (one of "UP"/"DOWN"/"LEFT"/"RIGHT" if a HAT switch
    /// or stick axis fired past threshold), and age-in-seconds.
    /// Both can be nil if nothing captured yet; either or both can
    /// be non-nil (e.g. a controller with d-pad-as-buttons fires
    /// both — wizard prefers `direction` for d-pad steps).
    func lastCapture(port: Int) -> (usage: Int?, direction: String?, ageSeconds: Double)? {
        let idx = port - 1
        guard idx >= 0, idx < lastCapturedPress.count else { return nil }
        let pressed = lastCapturedPress[idx]
        let dir = lastCapturedDirection[idx]
        guard pressed != nil || dir != nil else { return nil }
        // Use the more recent of the two timestamps for age.
        let pressTime = pressed?.time
        let dirTime = lastCapturedDirectionTime[idx]
        let when: Date
        switch (pressTime, dirTime) {
        case let (a?, b?): when = max(a, b)
        case let (a?, nil): when = a
        case let (nil, b?): when = b
        default: when = Date()
        }
        return (pressed?.usage, dir, Date().timeIntervalSince(when))
    }

    /// Clear the last captured press — wizard calls this after
    /// consuming a press so the next poll waits for the next button.
    func consumeCapture(port: Int) {
        let idx = port - 1
        guard idx >= 0, idx < lastCapturedPress.count else { return }
        lastCapturedPress[idx] = nil
        lastCapturedDirection[idx] = nil
        lastCapturedDirectionTime[idx] = nil
    }

    /// Persist a wizard-produced mapping for the device at `port`.
    /// Caller passes the full button-name → HID-usage table; we
    /// rebuild the live portMaps[port] immediately so play resumes
    /// with the new mapping without a relaunch.
    /// `dpadButtons` is optional — only set for controllers that
    /// report d-pad as 4 discrete HID buttons (rare). For HAT- or
    /// axis-driven d-pads, pass nil and the universal handleValue
    /// path covers it.
    func saveMapping(port: Int, mapping: [String: Int], dpadButtons: [String: Int]? = nil) -> Bool {
        let idx = port - 1
        guard idx >= 0, idx < portDevices.count, let device = portDevices[idx] else { return false }
        let m = Self.deviceMeta(device)
        let stableLoc = Self.stableLocation(loc: m.loc, transport: m.transport)
        let key = Self.profileKey(vid: m.vid, pid: m.pid, loc: stableLoc)
        var profile = ControllerProfile(
            vendorID: m.vid, productID: m.pid, locationID: stableLoc,
            productName: m.name, mapping: mapping)
        profile.transport = m.transport
        profile.dpadButtons = (dpadButtons?.isEmpty == false) ? dpadButtons : nil
        // Preserve preferredPort if there was one already.
        if let existing = profiles[key] {
            profile.preferredPort = existing.preferredPort
        }
        profiles[key] = profile
        portMaps[idx] = buildMap(for: device)
        saveProfiles()
        // Stop calibration mode if it was on; user is done. Mirror the
        // bookkeeping in setCalibration() so the cached anyCaptureActive
        // flag and the captureTargetPort routing stay coherent.
        captureActive[idx] = false
        anyCaptureActive = captureActive.contains(true)
        return true
    }

    /// Persist a port preference for the controller currently
    /// attached at `port`. Used by the manual "swap players" UI
    /// when the auto-sticky assignment landed on the wrong pad.
    /// Caller passes the 1-indexed port the user wants this
    /// device to be (1 or 2). We rewrite the profile's
    /// preferredPort so the next attach (or app relaunch) lands
    /// the controller in the desired slot.
    ///
    /// Note: this DOESN'T immediately swap currently-attached
    /// devices around — that'd require a tear-down + re-attach
    /// dance and risks dropping inputs mid-session. Effective on
    /// next replug / next app launch.
    func setPreferredPort(currentPort: Int, desiredPort: Int) -> Bool {
        let curIdx = currentPort - 1
        let desIdx = desiredPort - 1
        guard curIdx >= 0, curIdx < portDevices.count,
              desIdx >= 0, desIdx < Self.maxPorts,
              let device = portDevices[curIdx] else { return false }
        let m = Self.deviceMeta(device)
        let stableLoc = Self.stableLocation(loc: m.loc, transport: m.transport)
        let key = Self.profileKey(vid: m.vid, pid: m.pid, loc: stableLoc)
        var profile = profiles[key] ?? ControllerProfile(
            vendorID: m.vid, productID: m.pid, locationID: stableLoc,
            productName: m.name, mapping: [:]
        )
        profile.transport = m.transport
        profile.preferredPort = desIdx
        profiles[key] = profile

        // ALSO immediately swap the live port assignment so the change
        // takes effect without needing a reconnect. If something is
        // currently in the desired port, swap them; otherwise just move.
        let otherDevice = portDevices[desIdx]
        snapshotLock.lock()
        portDevices[desIdx] = device
        portDevices[curIdx] = otherDevice
        // Carry the rest of the per-port state with the device.
        let savedMap = portMaps[curIdx]
        portMaps[curIdx] = portMaps[desIdx]
        portMaps[desIdx] = savedMap
        let savedSnap = snapshot[curIdx]
        snapshot[curIdx] = snapshot[desIdx]
        snapshot[desIdx] = savedSnap
        // GC framework binding moves with the device too.
        let savedGC = portGCControllers[curIdx]
        portGCControllers[curIdx] = portGCControllers[desIdx]
        portGCControllers[desIdx] = savedGC
        // If we displaced another device, persist its preference too —
        // it implicitly wants the slot it just got bumped to.
        if let other = otherDevice {
            let om = Self.deviceMeta(other)
            let oStableLoc = Self.stableLocation(loc: om.loc, transport: om.transport)
            let oKey = Self.profileKey(vid: om.vid, pid: om.pid, loc: oStableLoc)
            var oProfile = profiles[oKey] ?? ControllerProfile(
                vendorID: om.vid, productID: om.pid, locationID: oStableLoc,
                productName: om.name, mapping: [:]
            )
            oProfile.transport = om.transport
            oProfile.preferredPort = curIdx
            profiles[oKey] = oProfile
        }
        snapshotLock.unlock()
        saveProfiles()

        NSLog("%@", "[LibretroInput] preferred port for \(m.name) (key=\(key)) set to \(desiredPort) — swapped immediately")
        return true
    }

    /// Wipe the persisted mapping for the device at `port`. Reverts
    /// to the default table.
    func deleteMapping(port: Int) -> Bool {
        let idx = port - 1
        guard idx >= 0, idx < portDevices.count, let device = portDevices[idx] else { return false }
        let m = Self.deviceMeta(device)
        let stableLoc = Self.stableLocation(loc: m.loc, transport: m.transport)
        let key = Self.profileKey(vid: m.vid, pid: m.pid, loc: stableLoc)
        guard profiles.removeValue(forKey: key) != nil else { return false }
        portMaps[idx] = buildMap(for: device)
        saveProfiles()
        return true
    }
}

private func retroPadName(forID id: Int) -> String? {
    switch id {
    case Int(RETRO_DEVICE_ID_JOYPAD_B):      return "B"
    case Int(RETRO_DEVICE_ID_JOYPAD_Y):      return "Y"
    case Int(RETRO_DEVICE_ID_JOYPAD_SELECT): return "SELECT"
    case Int(RETRO_DEVICE_ID_JOYPAD_START):  return "START"
    case Int(RETRO_DEVICE_ID_JOYPAD_A):      return "A"
    case Int(RETRO_DEVICE_ID_JOYPAD_X):      return "X"
    case Int(RETRO_DEVICE_ID_JOYPAD_L):      return "L"
    case Int(RETRO_DEVICE_ID_JOYPAD_R):      return "R"
    case Int(RETRO_DEVICE_ID_JOYPAD_L2):     return "L2"
    case Int(RETRO_DEVICE_ID_JOYPAD_R2):     return "R2"
    case Int(RETRO_DEVICE_ID_JOYPAD_L3):     return "L3"
    case Int(RETRO_DEVICE_ID_JOYPAD_R3):     return "R3"
    default: return nil
    }
}
