//
//  LoginItem.swift
//  Krevon Server
//
//  Starts the app when its owner logs in (SMAppService.mainApp). The
//  server runs as the logged-in user, so it sees the same drives and
//  network shares the owner does.
//

import Foundation
import ServiceManagement

enum LoginItem {

    static func sync(_ want: Bool) {
        let service = SMAppService.mainApp
        do {
            if want && service.status != .enabled {
                try service.register()
            } else if !want && service.status == .enabled {
                try service.unregister()
            }
        } catch {
            NSLog("%@", "[LoginItem] \(want ? "register" : "unregister") failed: \(error.localizedDescription)")
        }
    }

    /// macOS wants the owner's OK in System Settings first.
    static var needsApproval: Bool {
        SMAppService.mainApp.status == .requiresApproval
    }
}
