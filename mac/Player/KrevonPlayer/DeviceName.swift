//
//  DeviceName.swift
//  KrevonPlayer — shared with the Apple TV / iPhone app (TV/)
//
//  This device's own name, for the default display (Bonjour) name and
//  the name the server lists the TV under. The Mac's computer name;
//  tvOS and iOS have no Host, and their device name is the model.
//

import Foundation

enum DeviceName {
    static var current: String {
        #if os(macOS)
        return Host.current().localizedName ?? ""
        #elseif os(tvOS)
        return "Apple TV"
        #else
        return isPad ? "iPad" : "iPhone"
        #endif
    }

    #if os(iOS)
    /// An iPad, from the model identifier ("iPad16,3"; the simulator
    /// reports its own in SIMULATOR_MODEL_IDENTIFIER). Read without UIKit
    /// so it answers off the main thread too.
    static let isPad: Bool = {
        if let sim = ProcessInfo.processInfo.environment["SIMULATOR_MODEL_IDENTIFIER"] {
            return sim.hasPrefix("iPad")
        }
        var size = 0
        sysctlbyname("hw.machine", nil, &size, nil, 0)
        var machine = [CChar](repeating: 0, count: max(size, 1))
        sysctlbyname("hw.machine", &machine, &size, nil, 0)
        return String(cString: machine).hasPrefix("iPad")
    }()
    #endif
}
