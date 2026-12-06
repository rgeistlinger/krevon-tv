//
//  KeepAwake.swift
//  Krevon Server
//
//  Holds a "prevent idle sleep" assertion while the server runs, so the
//  TVs playing from it don't stop when nobody touches the Mac. The
//  display may still sleep; the Mac doesn't.
//

import Foundation
import IOKit.pwr_mgt

@MainActor
final class KeepAwake {

    static let shared = KeepAwake()

    private var assertion: IOPMAssertionID = 0
    private var held = false

    func set(_ on: Bool) {
        if on && !held {
            let reason = "Krevon Server is playing to your TVs" as CFString
            let rc = IOPMAssertionCreateWithName(
                kIOPMAssertionTypePreventUserIdleSystemSleep as CFString,
                IOPMAssertionLevel(kIOPMAssertionLevelOn), reason, &assertion)
            held = (rc == kIOReturnSuccess)
        } else if !on && held {
            IOPMAssertionRelease(assertion)
            held = false
        }
    }
}
