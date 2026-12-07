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
        return "iPhone"
        #endif
    }
}
