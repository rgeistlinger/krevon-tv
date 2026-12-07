//
//  InfoBannerModel.swift
//  KrevonPlayer — shared with the Apple TV / iPhone app (TV/)
//
//  What the "now showing" banner (InfoBannerView) says. The Mac player
//  and the Apple TV app compile this same file, so the banner looks the
//  same on every TV.
//

import Foundation

struct InfoBannerModel: Equatable {
    var channelNumber: Int
    var networkName: String
    var imageURL: URL?
    var showTitle: String
    var seasonNumber: Int       // 0 = no season prefix
    var episodeNumber: Int      // 0 = no episode prefix
    var episodeTitle: String    // sits next to S?E? OR doubles as "subtitle" for non-standard
    var overview: String?       // episode description (TV Shows on-demand); nil = no line
    var isNew: Bool
    var id: UUID                // changes per fire so the SwiftUI animation can replay
}
