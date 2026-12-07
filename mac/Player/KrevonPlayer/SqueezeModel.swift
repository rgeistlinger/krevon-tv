//
//  SqueezeModel.swift
//  KrevonPlayer — shared with the Apple TV / iPhone app (TV/)
//
//  Squeezed end credits: what the promo around the shrunken picture says
//  (SqueezePanelView) and where the picture goes. The Mac player and the
//  Apple TV app compile this same file.
//

import Foundation

struct SqueezeModel: Equatable {
    struct LaterItem: Equatable, Hashable {
        var time: String
        var title: String
        var episodeLine: String
    }
    var showTitle: String
    var episodeLine: String
    var stillURL: URL?
    var startsAt: String
    var networkName: String
    var channelLogoURL: URL?
    var channelNumber: Int
    var later: [LaterItem]

    /// The credits box, as screen fractions (left, right, top, bottom
    /// margins) — it fills the right column from the promo's divider to
    /// the screen edge, top level with the promo header. Same numbers as
    /// the Linux tuner's _SQUEEZE_BOX and krevon/squeeze_info.py BOX.
    static let box = (left: 0.53, right: 0.0, top: 0.08, bottom: 0.45)
}
