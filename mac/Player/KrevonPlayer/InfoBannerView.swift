//
//  InfoBannerView.swift
//  KrevonPlayer
//
//  Cable-TV-style "now showing" banner that fires on every tune-in
//  (and on the Info button). Modeled on the on-TV guide channel's
//  now-showing top-half + the Linux Qt player's ChannelInfoBanner
//  QML component, so all three surfaces share visual language.
//
//  Layout:
//    - Top ~20% of viewport, ~6.5% horizontal margins from the edges
//    - Image (16:9) on the left — the station's channel_logo,
//      cropped to fit
//    - Big show title + S?E? + episode title + NEW pill stacked
//      vertically and centered in the right column
//    - Channel-number badge layered above the banner content in
//      the top-right corner (z-order analogue: rendered after the
//      Column so it draws on top in SwiftUI's painter's-algorithm)
//
//  Quick fade in/out (180ms each) — matches the Linux QML cadence.
//  The view is driven by PlayerState.infoBanner; ContentView shows
//  it when non-nil. The Apple TV / iPhone app (TV/) compiles this same
//  file, so its banner looks the same.
//

import SwiftUI
#if os(macOS)
import AppKit
#else
import UIKit
#endif

struct InfoBannerView: View {
    let banner: InfoBannerModel
    let screenHeight: CGFloat

    private var s: CGFloat { max(0.85, screenHeight / 1080) }
    private var bannerHeight: CGFloat { screenHeight * 0.20 }
    private var imageInset: CGFloat { 24 * s }
    private var columnGap: CGFloat { 36 * s }
    private var badgeRightInset: CGFloat { 36 * s }

    var body: some View {
        ZStack(alignment: .topTrailing) {
            // Background blue card — matches the Linux QML
            // #dd0a1a3a (Qt's ARGB ordering means alpha=dd, RGB=0a1a3a)
            // = Color(red: 10/255, green: 26/255, blue: 58/255) at
            // 0.866 alpha.
            RoundedRectangle(cornerRadius: 14 * s, style: .continuous)
                .fill(Color(red: 10/255, green: 26/255, blue: 58/255).opacity(0.866))
                .overlay(
                    RoundedRectangle(cornerRadius: 14 * s, style: .continuous)
                        .stroke(Color.white.opacity(0.20), lineWidth: 1)
                )

            // Main content (image + text). Inset for the badge on
            // the right so the show title doesn't run under it.
            HStack(alignment: .center, spacing: columnGap) {
                if let url = banner.imageURL {
                    AsyncImage(url: url) { phase in
                        switch phase {
                        case .success(let image):
                            image
                                .resizable()
                                .aspectRatio(contentMode: .fill)
                        default:
                            // Empty / loading / error: show nothing
                            // so the column slides left to fill.
                            Color.clear
                        }
                    }
                    .frame(width: (bannerHeight - 2 * imageInset) * (16.0 / 9.0),
                           height: bannerHeight - 2 * imageInset)
                    .clipped()
                    .clipShape(RoundedRectangle(cornerRadius: 6 * s, style: .continuous))
                }

                VStack(alignment: .leading, spacing: 4 * s) {
                    Text(banner.showTitle)
                        .font(.system(size: bannerHeight * 0.32, weight: .bold))
                        .foregroundStyle(.white)
                        .lineLimit(1)
                        .truncationMode(.tail)

                    HStack(spacing: 10 * s) {
                        if let line = episodeLine {
                            Text(line)
                                .font(.system(size: bannerHeight * 0.14))
                                .foregroundStyle(Color(red: 0.87, green: 0.89, blue: 0.93))
                                .lineLimit(1)
                                .truncationMode(.tail)
                        }
                        if banner.isNew {
                            Text("NEW")
                                .font(.system(size: bannerHeight * 0.10, weight: .heavy, design: .monospaced))
                                .tracking(1.6)
                                .foregroundStyle(Color(red: 17/255, green: 17/255, blue: 17/255))
                                .padding(.vertical, 3 * s)
                                .padding(.horizontal, 7 * s)
                                .background(
                                    RoundedRectangle(cornerRadius: 4 * s, style: .continuous)
                                        .fill(Color(red: 240/255, green: 180/255, blue: 41/255))
                                )
                        }
                    }

                    // Episode description (TV Shows on-demand Info).
                    // Live-TV fires pass nil — layout unchanged there.
                    if let ov = banner.overview?.trimmingCharacters(in: .whitespacesAndNewlines),
                       !ov.isEmpty {
                        Text(ov)
                            .font(.system(size: bannerHeight * 0.105))
                            .foregroundStyle(Color(red: 0.72, green: 0.76, blue: 0.84))
                            .lineLimit(2)
                            .truncationMode(.tail)
                            .padding(.top, 2 * s)
                    }
                }
                .frame(maxWidth: .infinity, alignment: .leading)
            }
            .padding(.leading, imageInset)
            .padding(.trailing, imageInset + badgeWidth + badgeRightInset)
            .frame(maxWidth: .infinity, maxHeight: .infinity)

            // Channel-number badge layered on top of the content, centred
            // in the card by what the eye sees: from the top of the digits
            // to the foot of the network's name (the number's line keeps
            // room above its digits, the name's room below its letters,
            // and the first is far bigger, so centring the text boxes sat
            // the pair low, the name on the card's edge).
            VStack(alignment: .trailing, spacing: 2 * s) {
                Text(banner.channelNumber > 0 ? "\(banner.channelNumber)" : "")
                    .font(.system(size: numberSize, weight: .bold))
                    .foregroundStyle(.white)
                Text(banner.networkName)
                    .font(.system(size: nameSize, weight: .bold))
                    .tracking(1.0)
                    .foregroundStyle(Color(red: 0.74, green: 0.81, blue: 1.0))
            }
            .offset(y: -opticalLift)
            .frame(maxHeight: .infinity, alignment: .center)
            .padding(.trailing, badgeRightInset)
        }
        .frame(height: bannerHeight)
        .padding(.horizontal, screenHeight * 0.0656)  // ~ same as Linux 6.5% of width baseline
        .padding(.top, screenHeight * 0.025)
        .frame(maxWidth: .infinity, alignment: .top)
        .id(banner.id)  // re-fires fade animation on each new banner
        .transition(.opacity)
    }

    private var episodeLine: String? {
        let s = banner.seasonNumber
        let e = banner.episodeNumber
        let t = banner.episodeTitle.trimmingCharacters(in: .whitespaces)
        var prefix = ""
        if s > 0 && e > 0 {
            prefix = "S\(s) E\(e)"
        }
        if !prefix.isEmpty && !t.isEmpty {
            return "\(prefix) — \"\(t)\""
        }
        if !prefix.isEmpty { return prefix }
        if !t.isEmpty { return t }
        return nil
    }

    private var numberSize: CGFloat { bannerHeight * 0.45 }
    private var nameSize: CGFloat { bannerHeight * 0.13 }

    /// How far to raise the badge so the ink, not the text boxes, is
    /// centred: half of (the room above the number's digits − the room
    /// below the name's letters).
    private var opticalLift: CGFloat {
        let big = Self.metrics(numberSize), small = Self.metrics(nameSize)
        let above = big.ascender - big.capHeight
        let below = -small.descender
        return max(0, (above - below) / 2)
    }

    private static func metrics(_ size: CGFloat) -> (ascender: CGFloat, capHeight: CGFloat, descender: CGFloat) {
        #if os(macOS)
        let f = NSFont.systemFont(ofSize: size, weight: .bold)
        #else
        let f = UIFont.systemFont(ofSize: size, weight: .bold)
        #endif
        return (f.ascender, f.capHeight, f.descender)
    }

    /// Approximate width of the channel-number badge so the main
    /// HStack can leave room for it. The big channel number is sized
    /// at 45% of the banner height; for typical 1-3 digit channels
    /// the width is ~0.6× that. Network-name caption underneath is
    /// shorter so it doesn't expand the reservation. Slight overshoot
    /// is fine — we'd rather leave too much room than have the
    /// title bleed under the channel number.
    private var badgeWidth: CGFloat {
        // Pessimistic: assume "999" + a long network name.
        max(bannerHeight * 0.45 * 1.8, bannerHeight * 0.7)
    }
}
